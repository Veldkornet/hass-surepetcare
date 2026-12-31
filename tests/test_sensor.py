import asyncio
from unittest.mock import patch

import pytest
from freezegun import freeze_time
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from syrupy.assertion import SnapshotAssertion

from custom_components.surepcha.feeding_timeline import (
    fetch_household_timeline_today,
)

from . import initialize_entry
from .support import MockConfigEntry, snapshot_platform


@patch("custom_components.surepcha.PLATFORMS", [Platform.SENSOR])
@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.usefixtures("entity_registry_enabled_default")
@pytest.mark.asyncio
async def test_platform_setup_and_discovery(
    hass: HomeAssistant,
    mock_client,
    mock_config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    mock_devices,
    mock_pets,
) -> None:
    # feeding_timeline_frames.json's events carry fixed calendar dates,
    # which the feeding sensors filter against "today" - freeze time so
    # this snapshot doesn't drift/expire as real time moves past that date.
    await hass.config.async_set_time_zone("UTC")
    with freeze_time("2026-08-27T12:00:00+00:00"):
        await initialize_entry(
            hass, mock_client, mock_config_entry, mock_devices, mock_pets
        )
        await snapshot_platform(
            hass, entity_registry, snapshot, mock_config_entry.entry_id
        )


@patch("custom_components.surepcha.PLATFORMS", [Platform.SENSOR])
@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.usefixtures("entity_registry_enabled_default")
@pytest.mark.asyncio
async def test_platform_setup_and_discovery_missing_entities(
    hass: HomeAssistant,
    mock_client,
    mock_config_entry_missing_entities: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    mock_devices,
    mock_pets,
) -> None:
    await hass.config.async_set_time_zone("UTC")
    with freeze_time("2026-08-27T12:00:00+00:00"):
        await initialize_entry(
            hass,
            mock_client,
            mock_config_entry_missing_entities,
            mock_devices,
            mock_pets,
        )
        await snapshot_platform(
            hass,
            entity_registry,
            snapshot,
            mock_config_entry_missing_entities.entry_id,
        )


@patch("custom_components.surepcha.PLATFORMS", [Platform.SENSOR])
@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.usefixtures("entity_registry_enabled_default")
@pytest.mark.asyncio
async def test_feeding_sensors_reflect_real_timeline_events(
    hass: HomeAssistant,
    mock_client,
    mock_config_entry: MockConfigEntry,
    mock_devices,
    mock_pets,
) -> None:
    """Feeding sensors populate real state/attributes through the actual
    config-entry/entity/coordinator setup, not a mocked client directly
    (that's what test_feeding_timeline.py covers)."""
    await hass.config.async_set_time_zone("UTC")
    with freeze_time("2026-08-27T12:00:00+00:00"):
        await initialize_entry(
            hass, mock_client, mock_config_entry, mock_devices, mock_pets
        )

        # Maui (household 222527): one feeding event, 12g wet + 1g dry.
        maui_feedings = hass.states.get("sensor.maui_feedings_today")
        assert maui_feedings.state == "1"
        assert maui_feedings.attributes["total_grams"] == 13.0

        maui_food = hass.states.get("sensor.maui_food_today")
        assert maui_food.state == "13.0"
        assert maui_food.attributes["total_wet_grams"] == 12.0
        assert maui_food.attributes["total_dry_grams"] == 1.0

        # Ajax (household 245684): one feeding event, 3g wet + 2g dry.
        ajax_feedings = hass.states.get("sensor.ajax_feedings_today")
        assert ajax_feedings.state == "1"

        ajax_food = hass.states.get("sensor.ajax_food_today")
        assert ajax_food.state == "5.0"

        # Household 222527's activity feed: Maui's feeding + a bowl refill,
        # oldest first.
        activity_222527 = hass.states.get(
            "sensor.test_household_222527_household_activity_today"
        )
        assert activity_222527.state == "2"
        assert [
            event["activity_type"] for event in activity_222527.attributes["events"]
        ] == ["bowl_filled", "feeding"]
        assert "472721" in activity_222527.attributes["pet_photos"]  # Maui
        # Regression for the household's own feeder/hub devices: surepcio
        # gives FeederConnect/Hub a real stock product photo (unlike the base
        # DeviceBase.photo, which is always None), so this must be populated.
        assert any(
            "surepetcare.io/assets/assets/products" in url
            for url in activity_222527.attributes["device_photos"].values()
        )

        # Household 245684's activity feed: just Ajax's feeding.
        activity_245684 = hass.states.get(
            "sensor.test_household_245684_household_activity_today"
        )
        assert activity_245684.state == "1"


@patch("custom_components.surepcha.PLATFORMS", [Platform.SENSOR])
@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.usefixtures("entity_registry_enabled_default")
@pytest.mark.asyncio
async def test_setup_does_not_wait_for_feeding_history(
    hass: HomeAssistant,
    mock_client,
    mock_config_entry: MockConfigEntry,
    mock_devices,
    mock_pets,
) -> None:
    """Setup finishes while the timeline walk is still running, and the feeding
    sensors stay unavailable (not 0) until it completes."""
    release = asyncio.Event()

    async def slow_fetch(client, household_id):
        await release.wait()
        return await fetch_household_timeline_today(client, household_id)

    entity_ids = (
        "sensor.maui_feedings_today",
        "sensor.maui_food_today",
        "sensor.test_household_222527_household_activity_today",
    )
    await hass.config.async_set_time_zone("UTC")
    with (
        freeze_time("2026-08-27T12:00:00+00:00"),
        patch(
            "custom_components.surepcha.coordinator.fetch_household_timeline_today",
            slow_fetch,
        ),
    ):
        await initialize_entry(
            hass, mock_client, mock_config_entry, mock_devices, mock_pets
        )

        assert mock_config_entry.state is ConfigEntryState.LOADED
        for entity_id in entity_ids:
            assert hass.states.get(entity_id).state == STATE_UNAVAILABLE

        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)

        assert [hass.states.get(entity_id).state for entity_id in entity_ids] == [
            "1",
            "13.0",
            "2",
        ]


@patch("custom_components.surepcha.PLATFORMS", [Platform.SENSOR])
@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.asyncio
async def test_setup_does_not_refetch_devices(
    hass: HomeAssistant,
    mock_client,
    mock_config_entry: MockConfigEntry,
    mock_devices,
    mock_pets,
) -> None:
    """Devices and pets already fetched by setup_devices() are not fetched again."""
    with patch(
        "custom_components.surepcha.coordinator."
        "SurePetCareDeviceDataUpdateCoordinator._async_update_data"
    ) as update:
        await initialize_entry(
            hass, mock_client, mock_config_entry, mock_devices, mock_pets
        )

    update.assert_not_awaited()
    coordinators = mock_config_entry.runtime_data.device_coordinators
    assert coordinators
    assert all(c.data is c._device and c.last_update_success for c in coordinators)
