"""Setup from the device cache, with the real library client and only HTTP faked."""

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from surepcio import SurePetcareClient
from surepcio.devices.entities import SurePetcareResponse
from surepcio.security.exceptions import ApiError

from custom_components.surepcha.const import DOMAIN

from .support import MockConfigEntry

HUB = {"id": 11, "household_id": 12345, "product_id": 1, "name": "Hall hub"}
PET = {"id": 22, "household_id": 12345, "name": "Tom", "tag_id": 7}


class FakeApi:
    """Answers the client's HTTP requests; can be held back or made to fail."""

    def __init__(self) -> None:
        self.devices = [HUB]
        self.battery = 50.0
        self.release = asyncio.Event()
        self.release.set()
        self.error: int | None = None
        self.failures = 0
        self.households = [{"id": 12345, "name": "Home"}]
        self.household_requests = 0

    async def request(self, client, method, endpoint, **kwargs):
        await self.release.wait()
        path = endpoint.rsplit("/api/", 1)[-1]
        if self.failures:
            self.failures -= 1
            raise ApiError(method, endpoint, 500, "failed")
        if self.error:
            raise ApiError(method, endpoint, self.error, "failed")
        status = {"online": True, "battery": self.battery}
        if path == "household":
            self.household_requests += 1
            data = self.households
        elif path == "pet":
            data = [{**PET, "status": {}}]
        elif path == "device":
            data = self.devices
        elif path.startswith("device/"):
            data = {"status": status}
        elif path.startswith("timeline/"):
            data = []
        else:
            data = {"id": 12345, "name": "Home"}
        return SurePetcareResponse(data={"data": data}, status=200, reason="OK")


@pytest.fixture
def api():
    api = FakeApi()

    async def request(self, method, endpoint, **kwargs):
        return await api.request(self, method, endpoint, **kwargs)

    with (
        patch.object(SurePetcareClient, "_request", request),
        patch(
            "custom_components.surepcha.PLATFORMS",
            [Platform.BINARY_SENSOR, Platform.SELECT],
        ),
    ):
        yield api


@pytest.fixture
def mock_coordinator_update_data():
    """Override conftest's autouse stub: these tests poll for real."""


async def _set_up(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def _select_states(hass: HomeAssistant) -> set[str]:
    return {state.state for state in hass.states.async_all("select")}


def _hub_state(hass: HomeAssistant) -> str:
    return hass.states.get("binary_sensor.hall_hub_connectivity").state


async def _reload_while_api_is_slow(
    hass: HomeAssistant, entry: MockConfigEntry, api: FakeApi
) -> None:
    api.release.clear()
    async with asyncio.timeout(5):  # fails if setup waits for the API
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_cached_setup_does_not_wait_and_shows_no_old_values(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api: FakeApi
) -> None:
    await _set_up(hass, mock_config_entry)
    assert _hub_state(hass) == "on"

    await _reload_while_api_is_slow(hass, mock_config_entry, api)

    assert mock_config_entry.state is ConfigEntryState.LOADED
    assert _hub_state(hass) == STATE_UNAVAILABLE
    assert _select_states(hass) == {STATE_UNAVAILABLE}

    entry_id = mock_config_entry.entry_id
    device_id = dr.async_get_device_id_by_identifier(
        hass, (DOMAIN, "11"), config_entry_id=entry_id
    )
    with pytest.raises(HomeAssistantError, match="still loading"):
        await hass.services.async_call(
            DOMAIN, "set_control", {"device_id": device_id}, blocking=True
        )

    api.release.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _hub_state(hass) == "on"
    assert STATE_UNAVAILABLE not in _select_states(hass)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_changed_devices_reload_the_entry(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api: FakeApi
) -> None:
    await _set_up(hass, mock_config_entry)
    api.devices = [HUB, {**HUB, "id": 33, "name": "Shed hub"}]

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get("binary_sensor.shed_hub_connectivity").state == "on"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_expired_login_after_cached_setup_starts_reauth(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api: FakeApi
) -> None:
    await _set_up(hass, mock_config_entry)
    api.error = 401

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _hub_state(hass) == STATE_UNAVAILABLE
    assert any(
        flow["context"]["source"] == SOURCE_REAUTH
        for flow in hass.config_entries.flow.async_progress()
    )


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_unreadable_cache_falls_back_to_fetching(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api: FakeApi
) -> None:
    with patch(
        "homeassistant.helpers.storage.Store.async_load",
        return_value={"households": "nonsense"},
    ):
        await _set_up(hass, mock_config_entry)

    assert _hub_state(hass) == "on"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_vanished_household_does_not_reload_forever(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api: FakeApi
) -> None:
    await _set_up(hass, mock_config_entry)
    api.households = []
    api.household_requests = 0

    async with asyncio.timeout(5):
        assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    # The background refresh, then the one reload it causes.
    assert api.household_requests == 2


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_renamed_device_updates_the_registry(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api: FakeApi
) -> None:
    await _set_up(hass, mock_config_entry)
    api.devices = [{**HUB, "name": "Porch hub"}]

    assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    registry = dr.async_get(hass)
    device_id = dr.async_get_device_id_by_identifier(
        hass, (DOMAIN, "11"), config_entry_id=mock_config_entry.entry_id
    )
    assert registry.async_get(device_id).name == "Porch hub"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_failed_refresh_is_retried_and_single_polls_wait(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api: FakeApi
) -> None:
    await _set_up(hass, mock_config_entry)

    api.failures = 1
    with patch("custom_components.surepcha.REFRESH_RETRY_SECONDS", 0.5):
        assert await hass.config_entries.async_reload(mock_config_entry.entry_id)
        await hass.async_block_till_done()

        for coordinator in mock_config_entry.runtime_data.device_coordinators:
            await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert _hub_state(hass) == STATE_UNAVAILABLE
        assert _select_states(hass) == {STATE_UNAVAILABLE}

        async with asyncio.timeout(5):
            await hass.async_block_till_done(wait_background_tasks=True)

    assert _hub_state(hass) == "on"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_fresh_data_is_not_held_up_by_slow_platforms(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api: FakeApi
) -> None:
    """The fetch runs while platforms are still setting up, and entities added
    after it finished come up with the fresh data."""
    await _set_up(hass, mock_config_entry)
    platforms = asyncio.Event()
    forward = hass.config_entries.async_forward_entry_setups

    async def slow_forward(entry, names):
        await platforms.wait()
        await forward(entry, names)

    api.household_requests = 0
    with patch.object(hass.config_entries, "async_forward_entry_setups", slow_forward):
        reload = hass.async_create_task(
            hass.config_entries.async_reload(mock_config_entry.entry_id)
        )
        async with asyncio.timeout(5):
            while not api.household_requests:
                await asyncio.sleep(0.01)

            platforms.set()
            assert await reload
            await hass.async_block_till_done(wait_background_tasks=True)

    assert _hub_state(hass) == "on"
    assert STATE_UNAVAILABLE not in _select_states(hass)
