"""TODO."""

import asyncio
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.typing import ConfigType
from surepcio import Household, SurePetcareClient
from surepcio.security.exceptions import ApiError, AuthenticationError

from .cache import async_load_cache, async_remove_cache, async_save_cache
from .const import (
    CLIENT_DEVICE_ID,
    DOMAIN,
    HOUSEHOLD_ID,
    TOKEN,
)
from .coordinator import (
    SurePetcareConfigEntry,
    SurePetCareDeviceDataUpdateCoordinator,
    SurePetCareHouseholdTimelineCoordinator,
    SurePetCareRuntimeData,
)
from .migration import migrate_household_split, migrate_legacy_manual_properties
from .parallel import api_parallel, gather_or_cancel
from .services import _service_registry

logger = logging.getLogger(__name__)

# Delays between attempts to replace cached data with fresh data.
REFRESH_RETRY_SECONDS = 15
REFRESH_RETRY_MAX_SECONDS = 300

# This integration is only configurable through config entries, not YAML.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.BUTTON,
    Platform.LOCK,
    Platform.SWITCH,
]


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate old config entry to ensure all required properties are present."""
    logger.debug(
        "Migrating configuration from version %s.%s",
        config_entry.version,
        config_entry.minor_version,
    )

    if config_entry.version > 1:
        # User downgraded from a future version
        return False

    if config_entry.version == 1:
        new_data = {**config_entry.data}
        new_options = {**config_entry.options}
        new_title = config_entry.title
        new_unique_id = config_entry.unique_id
        if config_entry.minor_version < 3:
            migrate_legacy_manual_properties(new_options)
        if config_entry.minor_version < 5:
            # Bumped to force re-migration of entries stuck on a prior version.
            new_title, new_unique_id = await migrate_household_split(
                hass, config_entry, new_data, new_options
            )
        hass.config_entries.async_update_entry(
            config_entry,
            data=new_data,
            options=new_options,
            title=new_title,
            unique_id=new_unique_id,
            minor_version=5,
            version=1,
        )

    logger.debug(
        "Migration to configuration version %s.%s successful",
        config_entry.version,
        config_entry.minor_version,
    )
    return True


async def login(hass, entry) -> SurePetcareClient:
    """Create the client for a config entry. Does not contact the API."""
    client: SurePetcareClient = SurePetcareClient()
    try:
        logged_in = await client.login(
            token=entry.data.get(TOKEN), device_id=entry.data.get(CLIENT_DEVICE_ID)
        )
        if not logged_in:
            raise AuthenticationError("Sure Petcare login failed")
    except AuthenticationError as exc:
        await client.close()
        raise ConfigEntryAuthFailed("Sure Petcare authentication failed") from exc
    except Exception as exc:
        await client.close()
        raise ConfigEntryNotReady("Unable to connect to Sure Petcare") from exc

    async def close_client(event: Event | None = None) -> None:
        """Close the client - on hass-stop, and again on entry unload/reload."""
        await client.close()

    # Both listeners are needed: hass-stop doesn't unload entries, and
    # unload/reload doesn't fire on a full hass stop.
    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, close_client)
    )
    entry.async_on_unload(close_client)
    return client


async def fetch_devices(
    client: SurePetcareClient, entry, raw: dict[str, Any]
) -> tuple[list[Any], list[Household]]:
    """Fetch the entry's pets, devices and households.

    raw receives the lists as the API returned them, for the cache.
    """
    raw.update(households=[], pets={}, devices={})
    household_id = entry.data.get(HOUSEHOLD_ID)
    if household_id:
        all_households: list[Household] = await client.api(Household.get_households())
        households = [h for h in all_households if h.id == household_id]
    else:
        # Legacy entries pre-dating per-household splits have no HOUSEHOLD_ID;
        # load all households so the entry keeps working until the user reconfigures.
        households = await client.api(Household.get_households())
    entities = []
    for household in households:
        # Copy now: the library adds its own objects to household.data below.
        raw["households"].append(dict(household.data))
        pet_entries: list[Any] = []
        device_entries: list[Any] = []
        pets, devices = await gather_or_cancel(
            api_parallel(
                client,
                household.get_pets(),
                use_list_status=True,
                list_entries=pet_entries,
            ),
            api_parallel(client, household.get_devices(), list_entries=device_entries),
        )
        entities.extend(pets)
        entities.extend(devices)
        # An empty capture for a non-empty result means nothing was captured.
        if len(pet_entries) >= len(pets) and len(device_entries) >= len(devices):
            raw["pets"][str(household.id)] = pet_entries
            raw["devices"][str(household.id)] = device_entries

        # Bind pet device assignments, which needs both of the above
        await gather_or_cancel(
            *(client.api(cmd) for cmd in household.fetch_pet_device_assignments())
        )
    return entities, households


async def setup_devices(
    hass, entry, raw: dict[str, Any] | None = None
) -> tuple[SurePetcareClient, list[Any], list[Household]]:
    """Setup devices for a config entry."""
    client = await login(hass, entry)
    # Fetch initial devices
    try:
        entities, households = await fetch_devices(
            client, entry, {} if raw is None else raw
        )
        await client.close()
    except AuthenticationError as exc:
        await client.close()
        raise ConfigEntryAuthFailed("Sure Petcare authentication expired") from exc
    except ApiError as exc:
        await client.close()
        if exc.status == 401:
            raise ConfigEntryAuthFailed("Sure Petcare authentication expired") from exc
        raise ConfigEntryNotReady("Configuration not finished") from exc
    except Exception as exc:
        await client.close()
        raise ConfigEntryNotReady("Configuration not finished") from exc
    return client, entities, households


def _registered_details(device: Any) -> tuple[Any, ...]:
    """What setup writes to the registries or captures from a device."""
    info = device.entity_info
    photo = info.photo.location if info.photo else None
    return (device.name, info.parent_device_id, photo)


async def refresh_from_api(
    hass: HomeAssistant,
    entry: SurePetcareConfigEntry,
    client: SurePetcareClient,
    coordinators: list[SurePetCareDeviceDataUpdateCoordinator],
) -> None:
    """Replace cached data with fresh data, retrying until it arrives."""
    delay = REFRESH_RETRY_SECONDS
    while True:
        raw: dict[str, Any] = {}
        try:
            entities, _ = await fetch_devices(client, entry, raw)
            break
        except Exception as exc:
            if isinstance(exc, AuthenticationError) or (
                isinstance(exc, ApiError) and exc.status == 401
            ):
                entry.async_start_reauth(hass)
                return
            logger.warning(
                "Could not refresh the cached devices, retrying in %s seconds",
                delay,
                exc_info=True,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, REFRESH_RETRY_MAX_SECONDS)

    fresh = {(device.product_id, device.id): device for device in entities}
    cached = {(c._device.product_id, c._device.id): c for c in coordinators}
    if fresh.keys() != cached.keys() or any(
        _registered_details(fresh[key]) != _registered_details(c._device)
        for key, c in cached.items()
    ):
        logger.info("Pets or devices changed, reloading")
        # Without a cache the reload has to fetch, so it cannot loop.
        await async_remove_cache(hass, entry)
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return

    await async_save_cache(hass, entry, raw)
    for key, coordinator in cached.items():
        coordinator.apply_fresh(fresh[key])


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SurePetcareConfigEntry,
) -> bool:
    """Set up surepetcare from a config entry."""
    logger.info("async_setup_entry called for entry_id=%s", entry.entry_id)

    cache = await async_load_cache(hass, entry)
    if cache is None:
        raw: dict[str, Any] = {}
        client, entities, households = await setup_devices(hass, entry, raw)
        await async_save_cache(hass, entry, raw)
    else:
        client = await login(hass, entry)
        entities, households = cache
    # Not sure if needed so disable for now
    # remove_stale_devices(hass, entry, entities)

    coordinators: list[SurePetCareDeviceDataUpdateCoordinator] = [
        SurePetCareDeviceDataUpdateCoordinator(hass, entry, client, device)
        for device in entities
    ]

    timeline_coordinators = [
        SurePetCareHouseholdTimelineCoordinator(hass, entry, client, household)
        for household in households
    ]

    for device_coordinator, device in zip(coordinators, entities, strict=True):
        if cache is None:
            # Just fetched, so seed with it instead of fetching it all again.
            device_coordinator.async_set_updated_data(device)
        else:
            device_coordinator.seed_from_cache()

    # Timeline coordinators are supplementary (bus events only, no entities
    # depend on them), so don't hold up setup for their first poll. A failed
    # one is retried on the coordinator's own update_interval.
    for coordinator in timeline_coordinators:
        entry.async_on_unload(coordinator.async_add_listener(lambda: None))
        entry.async_create_background_task(
            hass,
            coordinator.async_refresh(),
            f"{DOMAIN} timeline {coordinator.household.id}",
        )

    device_registry = dr.async_get(hass)
    for c in coordinators:
        device = c._device
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"{device.id}")},
            manufacturer="SurePetCare",
            model=device.product_name,
            model_id=str(device.product_id),
            name=device.name,
        )

    entry.runtime_data = SurePetCareRuntimeData(
        device_coordinators=coordinators, timeline_coordinators=timeline_coordinators
    )
    if cache is not None:
        # Start before the platforms: during a Home Assistant start they can
        # take seconds, which the fetch would otherwise be added to.
        entry.async_create_background_task(
            hass,
            refresh_from_api(hass, entry, client, coordinators),
            f"{DOMAIN} refresh {entry.entry_id}",
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_remove_entry(
    hass: HomeAssistant, entry: SurePetcareConfigEntry
) -> None:
    """Delete what the entry stored."""
    await async_remove_cache(hass, entry)


async def async_unload_entry(
    hass: HomeAssistant, entry: SurePetcareConfigEntry
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


@callback
def remove_stale_devices(
    hass: HomeAssistant, config_entry: ConfigEntry, devices: list[Any]
) -> None:
    """Remove stale devices from device registry. TODO: Work in progress and not functional yet"""

    device_registry = dr.async_get(hass)
    device_entries = dr.async_entries_for_config_entry(
        device_registry, config_entry.entry_id
    )
    all_device_ids = {str(device.id) for device in devices}
    for device_entry in device_entries:
        device_id: str | None = None  # Only define here
        # Check that device part of DOMAIN
        for identifier in device_entry.identifiers:
            if identifier[0] != DOMAIN:
                continue

            _id = identifier[1]
            device_id = str(_id)
        if device_id is None or device_id not in all_device_ids:
            logger.info(
                "Removing stale device entry %s for config entry %s",
                device_entry.id,
                config_entry.entry_id,
            )
            device_registry.async_remove_device(device_entry.id)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register integration services before config entries load."""
    for name, func, schema in _service_registry:
        hass.services.async_register(DOMAIN, name, func, schema=schema)
    return True
