"""Settings and live state for Settings → Devices & services → Air control → Download diagnostics."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    coord = entry.runtime_data
    return {
        "settings": dict(entry.data),
        "rooms": {
            fan: {
                "plan": r.plan.name,
                "reason": r.reason.code if r.reason else None,
                "state": {k: str(v) for k, v in asdict(r.state).items()},
                "alert_level": r.alert.level,
                "samples": len(r.samples),
            }
            for fan, r in coord.rooms.items()
        },
    }
