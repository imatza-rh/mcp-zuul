"""Task ownership for parallel diagnosis and test report reads."""

import asyncio
from collections.abc import Coroutine
from typing import Any

from ._cleanup import cancel_and_drain


async def _gather_diagnosis(*coros: Coroutine[Any, Any, Any]) -> list[Any]:
    """Keep input order and finish sibling cleanup before releasing a diagnosis slot."""
    tasks = [asyncio.create_task(coro) for coro in coros]
    group = asyncio.gather(*tasks)
    try:
        return await asyncio.shield(group)
    except BaseException as cause:
        await cancel_and_drain(tasks, cause, group=group)
        raise  # Preserve the original exception for handle_errors.
