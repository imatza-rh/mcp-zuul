"""Cancellation-safe teardown of parallel Zuul reads."""

import asyncio
from collections.abc import Sequence
from typing import Any

from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled


async def cancel_and_drain(
    tasks: Sequence[asyncio.Task[Any]],
    cause: BaseException,
    *,
    group: asyncio.Future[Any] | None = None,
) -> None:
    """Cancel each read once, leaving time for in-progress response closes."""
    for task in tasks:
        if not task.done() and not task.cancelling():
            task.cancel()
    # If caller cancellation won a race with gather, observe its error too.
    pending = (group, *tasks) if group is not None else tasks
    drain = asyncio.gather(*pending, return_exceptions=True)
    cancellation = None
    # MCP's AnyIO scope can cancel every await. Shield the waiter from
    # that loop and the drain itself from direct asyncio cancellation.
    with CancelScope(shield=True):
        while not drain.done():
            try:
                await asyncio.shield(drain)
            except asyncio.CancelledError as cancelled:
                cancellation = cancellation or cancelled
    # Callers re-raise the original cause unless cancellation overtook a failure.
    if not isinstance(cause, asyncio.CancelledError):
        if cancellation is not None:
            raise cancellation from cause
        await checkpoint_if_cancelled()
