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
from surepcio.devices.entities import SurePetcareResponse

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


async def api_parallel(
    client: SurePetcareClient,
    command: Any,
    *,
    use_list_status: bool = False,
    list_entries: list[Any] | None = None,
) -> Any:
    """client.api(), with a command's list of follow-ups sent concurrently.

    use_list_status: for get_pets(), whose list entries already hold what each
    follow-up would fetch. Entries with a status are processed without a request.

    list_entries: if given, receives the list as the API returned it.
    """
    if not isinstance(command, Command) or command.chain is None:
        return await client.api(command)

    unchained = copy.copy(command)
    unchained.chain = None
    response = await client.api(unchained)
    if list_entries is not None:
        list_entries.extend(response.data["data"])
    follow_ups = command.chain(response)
    if isinstance(follow_ups, list):
        if not use_list_status:
            return await gather_or_cancel(*(client.api(cmd) for cmd in follow_ups))
        return await gather_or_cancel(
            *(
                _from_list_entry(client, cmd, entry, response)
                for cmd, entry in zip(follow_ups, response.data["data"], strict=True)
            )
        )
    return await client.api(follow_ups) if follow_ups else []


async def _from_list_entry(
    client: SurePetcareClient,
    command: Command,
    entry: dict[str, Any],
    response: SurePetcareResponse,
) -> Any:
    """Run a list entry through the follow-up's own parser, if it has a status."""
    if command.parse is None or not isinstance(entry.get("status"), dict):
        return await client.api(command)
    return command.parse(
        SurePetcareResponse(
            data={"data": entry}, status=response.status, reason=response.reason
        )
    )
