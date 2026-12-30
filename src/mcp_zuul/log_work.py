"""Lifespan-wide admission and cancellation for large log reads."""

import asyncio
import functools
import logging
import threading
from collections import deque
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from concurrent.futures import Executor
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from typing import Any, ParamSpec, TypeVar

import httpx

from .config import Config

log = logging.getLogger("zuul-mcp")
_QUEUE_TIMEOUT = 15
_BUSY = "Log service busy, retry later"
_P = ParamSpec("_P")
_R = TypeVar("_R")

# Payload allowances in MiB, not RSS limits. Reserve the whole fan-out once.
TEXT = 10
STRUCTURED = 20
DIAGNOSIS = STRUCTURED + TEXT
JUNIT = 25  # A 20 MiB manifest, then up to five 5 MiB XML files.
BROWSE = 2


class LogCapacity:
    """FIFO admission. State changes are synchronous on the owning event loop."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.active = self.used_mib = self.workers = 0
        self._waiters: deque[tuple[int, asyncio.Event]] = deque()

    @property
    def queued(self) -> int:
        return len(self._waiters)

    @contextmanager
    def request(self) -> Iterator["_Request"]:
        # Batch children inherit time, never their parent's reservation.
        parent = _current.get()
        start = asyncio.get_running_loop().time()
        deadline = parent.deadline if parent else start + self.config.log_deadline
        request = _Request(self, deadline, start)
        token = _current.set(request)
        try:
            yield request
        finally:
            _current.reset(token)
            request.drop_reference()

    def _fits(self, mib: int) -> bool:
        return (
            self.active < self.config.log_max_active
            and self.used_mib + mib <= self.config.log_budget_mib
        )

    def _wake(self) -> None:
        if self._waiters:
            mib, event = self._waiters[0]
            if self._fits(mib):
                event.set()

    def record(self, event: str, start: float) -> None:
        log.debug(
            "log_work event=%s active=%d used_mib=%d queued=%d workers=%d elapsed_ms=%.1f",
            event,
            self.active,
            self.used_mib,
            self.queued,
            self.workers,
            (asyncio.get_running_loop().time() - start) * 1000,
        )

    async def acquire(self, mib: int, deadline: float) -> None:
        loop = asyncio.get_running_loop()
        start = loop.time()
        if mib > self.config.log_budget_mib:
            raise ValueError("Log operation exceeds the configured memory budget")
        try:
            if self.queued or not self._fits(mib):
                if self.queued >= self.config.log_max_queue:
                    self.record("busy", start)
                    raise ValueError(_BUSY)
                waiter = (mib, asyncio.Event())
                self._waiters.append(waiter)
                self.record("queued", start)
                try:
                    async with asyncio.timeout_at(min(deadline, start + _QUEUE_TIMEOUT)):
                        await waiter[1].wait()
                except TimeoutError:
                    self.record("timeout", start)
                    if loop.time() < deadline:
                        raise ValueError(_BUSY) from None
                finally:
                    self._waiters.remove(waiter)
            if loop.time() >= deadline:
                raise httpx.TimeoutException("Log request timed out")
            self.active += 1
            self.used_mib += mib
            self.record("admitted", start)
        finally:
            # A cancelled/timed-out head may have been the only waiter woken.
            self._wake()


@dataclass
class _Request:
    capacity: LogCapacity
    deadline: float
    start: float
    mib: int = 0
    references: int = 1

    def drop_reference(self) -> None:
        self.references -= 1
        if self.mib and not self.references:
            self.capacity.active -= 1
            self.capacity.used_mib -= self.mib
            self.capacity.record("released", self.start)
            self.capacity._wake()


_current: ContextVar[_Request | None] = ContextVar("log_request", default=None)
_stop: ContextVar[threading.Event | None] = ContextVar("log_worker_stop", default=None)


async def reserve(mib: int) -> None:
    """Charge after metadata/validation fast paths, before starting any children."""
    request = _current.get()
    if request is None or request.mib:
        raise RuntimeError("Expected one reservation per log operation")
    await request.capacity.acquire(mib, request.deadline)
    request.mib = mib


def remaining_log_time() -> float:
    """Budget left for each transport attempt, even for streams that never suspend."""
    request = _current.get()
    if request is None:
        return float("inf")
    remaining = request.deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise httpx.TimeoutException("Log request timed out")
    return remaining


@asynccontextmanager
async def read_timeout(deadline: float) -> AsyncIterator[None]:
    """Enforce a monotonic deadline without re-cancelling an ongoing close."""
    task = asyncio.current_task()
    previous = task.cancelling() if task else 0
    timeout = asyncio.timeout(None)

    def expire() -> None:
        # Another cancellation may have already started response teardown.
        if task is not None and task.cancelling() == previous:
            timeout.reschedule(deadline)

    timer = asyncio.get_running_loop().call_at(deadline, expire)
    try:
        async with timeout:
            yield
    except TimeoutError:
        if not timeout.expired():
            raise
        raise httpx.TimeoutException("Read deadline exceeded") from None
    finally:
        timer.cancel()


def log_step(
    func: Callable[_P, Coroutine[Any, Any, _R]],
) -> Callable[_P, Coroutine[Any, Any, _R]]:
    """Apply one inherited deadline per read/worker so optional failures stay partial."""

    @functools.wraps(func)
    async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        request = _current.get()
        if request is None:
            return await func(*args, **kwargs)
        remaining_log_time()
        async with read_timeout(request.deadline):
            return await func(*args, **kwargs)

    return wrapper


def check_cancelled() -> None:
    """Worker checkpoint for long scans and work cancelled before it starts."""
    stop = _stop.get()
    if stop is not None and stop.is_set():
        raise asyncio.CancelledError


@log_step
async def run_log_worker(
    func: Callable[..., _R], *args: Any, executor: Executor | None = None, **kwargs: Any
) -> _R:
    """Keep capacity charged until the underlying executor job has actually settled."""
    loop = asyncio.get_running_loop()
    start = loop.time()
    request = _current.get()
    stop = threading.Event()

    def run() -> _R:
        _stop.set(stop)
        check_cancelled()
        return func(*args, **kwargs)

    def settled(future: asyncio.Future[_R]) -> None:
        if not future.cancelled():
            future.exception()  # Observe late exceptions even after caller cancellation.
        if request:
            request.capacity.workers -= 1
            request.capacity.record("stopped" if stop.is_set() else "finished", start)
            request.drop_reference()

    future = loop.run_in_executor(executor, copy_context().run, run)
    if request:
        request.references += 1
        request.capacity.workers += 1
        request.capacity.record("submitted", start)
    try:
        # Cancelling an asyncio future would hide a still-running thread.
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        stop.set()
        raise
    finally:
        # An executor can finish before shield() suspends, especially on 3.14.
        # Settle synchronously in that case, otherwise retain the reservation.
        if future.done():
            settled(future)
        else:
            future.add_done_callback(settled)
