"""Cache of the households, pets and devices an entry consists of.

It lets setup create entities without waiting for the Sure Petcare API. The
cached values are never shown: entities stay unavailable until fresh data
arrives.
"""

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from surepcio import Household
from surepcio.devices import load_device_class
from surepcio.devices.pet import Pet

from .const import DOMAIN, HOUSEHOLD_ID

logger = logging.getLogger(__name__)

STORAGE_VERSION = 1


def _store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict[str, Any]]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}", private=True)


async def async_load_cache(
    hass: HomeAssistant, entry: ConfigEntry
) -> tuple[list[Any], list[Household]] | None:
    """Rebuild (pets and devices, households), or None if there is no usable cache."""
    try:
        if not (data := await _store(hass, entry).async_load()):
            return None
        households = [Household(h) for h in data["households"]]
        wanted = entry.data.get(HOUSEHOLD_ID)
        if wanted and [h.id for h in households] != [wanted]:
            return None
        entities: list[Any] = []
        for household in households:
            key = str(household.id)
            entities.extend(
                Pet(item, timezone=household.timezone) for item in data["pets"][key]
            )
            for item in data["devices"][key]:
                if device_cls := load_device_class(item["product_id"]):
                    entities.append(device_cls(item, timezone=household.timezone))
    except Exception:
        logger.warning("Ignoring unreadable device cache", exc_info=True)
        return None
    return entities, households


async def async_save_cache(
    hass: HomeAssistant, entry: ConfigEntry, raw: dict[str, Any]
) -> None:
    """Save the lists as the API returned them, if all of them were captured."""
    keys = [str(household["id"]) for household in raw.get("households", [])]
    if not keys or any(k not in raw["pets"] or k not in raw["devices"] for k in keys):
        return
    try:
        await _store(hass, entry).async_save(raw)
    except Exception:
        logger.warning("Could not save the device cache", exc_info=True)


async def async_remove_cache(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the cache."""
    await _store(hass, entry).async_remove()
