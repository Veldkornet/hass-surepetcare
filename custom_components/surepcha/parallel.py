"""Send independent Sure Petcare requests concurrently.

SurePetcareClient.api() runs a list of commands one at a time, which makes
setup wait for every pet and device in turn.
"""

import asyncio
import copy
from collections.abc import Awaitable
from typing import Any

from surepcio import SurePetcareClient
from surepcio.command import Command

# Per list of requests. The API's rate limit is unknown, so don't burst.
MAX_CONCURRENT = 4


async def gather_or_cancel(*awaitables: Awaitable[Any]) -> list[Any]:
    """Like asyncio.gather, but limited, and cancels the rest if one fails.

    A request left running would reopen the session the caller closes.
    """
    limit = asyncio.Semaphore(MAX_CONCURRENT)

    async def limited(awaitable: Awaitable[Any]) -> Any:
        try:
            async with limit:
                return await awaitable
        finally:
            # No-op once awaited; avoids a warning if cancelled while queued.
            if asyncio.iscoroutine(awaitable):
                awaitable.close()

    tasks = [asyncio.create_task(limited(awaitable)) for awaitable in awaitables]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def api_parallel(client: SurePetcareClient, command: Any) -> Any:
    """client.api(), with a command's list of follow-ups sent concurrently."""
    if not isinstance(command, Command) or command.chain is None:
        return await client.api(command)

    unchained = copy.copy(command)
    unchained.chain = None
    response = await client.api(unchained)
    follow_ups = command.chain(response)
    if isinstance(follow_ups, list):
        return await gather_or_cancel(*(client.api(cmd) for cmd in follow_ups))
    return await client.api(follow_ups) if follow_ups else []
