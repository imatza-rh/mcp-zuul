"""Pending reads must settle before a caller releases its slot."""

import asyncio

import pytest

from mcp_zuul.tools._cleanup import cancel_and_drain


async def test_drain_preserves_a_close_that_is_already_in_progress():
    closing = asyncio.Event()
    closed = asyncio.Event()

    async def read():
        async with asyncio.timeout(0):
            try:
                await asyncio.Event().wait()
            finally:
                closing.set()
                await asyncio.sleep(0)
                closed.set()

    async with asyncio.timeout(2):
        task = asyncio.create_task(read())
        group = asyncio.gather(task)
        await closing.wait()
        await cancel_and_drain([task], asyncio.CancelledError(), group=group)
    assert closed.is_set()
    assert isinstance(group.exception(), TimeoutError)


async def test_drain_propagates_caller_cancellation_after_cleanup():
    ready = asyncio.Event()
    closed = asyncio.Event()
    parent = asyncio.current_task()

    async def read():
        ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            parent.cancel("caller")
            await asyncio.sleep(0)
            closed.set()

    async with asyncio.timeout(2):
        task = asyncio.create_task(read())
        await ready.wait()
        with pytest.raises(asyncio.CancelledError, match="caller"):
            await cancel_and_drain([task], ValueError("other request failed"))
    assert closed.is_set()
