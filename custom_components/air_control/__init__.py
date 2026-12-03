"""Air control: purifier speeds and air alerts for Home Assistant.

Decisions live in pure modules (levels, model, rules, alerts, stats, entries) with table-driven tests.
This file and coordinator.py / sensor.py / config_flow.py are the thin Home Assistant glue.
Mode today: **shadow** — it observes, decides, shows its plan (a sensor per room) and appends "plan" entries to each
room's activity log, but never sends a command. Home Assistant modules are imported lazily so the pure modules can
be tested without Home Assistant installed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

DOMAIN = "air_control"
PLATFORMS = ["sensor"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from .coordinator import AirControl

    coord = AirControl(hass, entry)
    await coord.async_load()
    entry.runtime_data = coord
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coord.start()
    entry.async_on_unload(coord.stop)
    entry.async_on_unload(entry.add_update_listener(_reload))  # per-room settings changed: start again with them
    return True


async def _reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
