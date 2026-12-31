"""Tests for sending setup requests concurrently."""

import asyncio
from unittest.mock import patch

import pytest
from surepcio import Household, SurePetcareClient
from surepcio.devices.entities import SurePetcareResponse
from surepcio.security.exceptions import ApiError

from custom_components.surepcha.parallel import (
    MAX_CONCURRENT,
    api_parallel,
    gather_or_cancel,
)

from .support import load_json_value_fixture


async def test_api_parallel_sends_follow_ups_concurrently() -> None:
    """The real client and real get_pets() chain, with only HTTP faked."""
    pet = load_json_value_fixture("pet.json")
    pet = pet[0] if isinstance(pet, list) else pet
    infos = [{**pet["entity_info"], "id": pet_id} for pet_id in (1, 2, 3)]
    all_started = asyncio.Event()
    started: list[str] = []

    async def request(self, method, endpoint, **kwargs):
        if endpoint.endswith("/pet"):
            data = infos
        else:
            started.append(endpoint)
            if len(started) == len(infos):
                all_started.set()
            # Times out if the requests are sent one at a time.
            await asyncio.wait_for(all_started.wait(), 1)
            data = {"status": {}}
        return SurePetcareResponse(data={"data": data}, status=200, reason="OK")

    client = SurePetcareClient()
    client._token, client._device_id = "token", "device"
    household = Household({"id": 1})
    with patch.object(SurePetcareClient, "_request", request):
        pets = await api_parallel(client, household.get_pets())

    assert [p.id for p in pets] == [1, 2, 3]
    assert household.data["pets"] == pets


async def test_gather_or_cancel_cancels_the_rest() -> None:
    """A failed request must not leave others running."""
    cancelled = asyncio.Event()

    async def fail():
        raise ApiError("get", "pet", 500, "Server error")

    async def hang():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with pytest.raises(ApiError):
        await gather_or_cancel(hang(), fail())

    assert cancelled.is_set()


async def test_gather_or_cancel_limits_concurrency() -> None:
    """Large households must not send every request at once."""
    running = peak = 0

    async def request(number: int) -> int:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        running -= 1
        return number

    numbers = list(range(MAX_CONCURRENT * 3))

    assert await gather_or_cancel(*(request(n) for n in numbers)) == numbers
    assert peak == MAX_CONCURRENT


async def test_api_parallel_builds_pets_from_the_list() -> None:
    """Pets with a status in the list need no request of their own, and end up
    the same as if they had been fetched. The one without is still fetched."""
    pet = load_json_value_fixture("pet.json")
    pet = pet[0] if isinstance(pet, list) else pet
    status = {"feeding": {"device_id": 5, "at": "2026-08-27T10:00:00+00:00"}}
    infos = [{**pet["entity_info"], "id": pet_id} for pet_id in (1, 2, 3)]
    listed = [{**infos[0], "status": status}, {**infos[1], "status": status}, infos[2]]
    requested: list[str] = []

    async def request(self, method, endpoint, **kwargs):
        requested.append(endpoint.rsplit("/api/", 1)[-1])
        data = listed if endpoint.endswith("/pet") else {"status": status}
        return SurePetcareResponse(data={"data": data}, status=200, reason="OK")

    client = SurePetcareClient()
    client._token, client._device_id = "token", "device"
    with patch.object(SurePetcareClient, "_request", request):
        pets = await api_parallel(
            client, Household({"id": 1}).get_pets(), use_list_status=True
        )

    assert requested == ["pet", "pet/3"]
    assert [p.id for p in pets] == [1, 2, 3]
    assert pets[0].status.last_activity.device_id == 5
    assert pets[0].status.model_dump() == pets[2].status.model_dump()
