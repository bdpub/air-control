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
                "voc_samples": len(r.voc_samples),
                "voc_warm_until": str(r.voc_warm_until) if r.voc_warm_until else None,
                "sensors": {"pm25": r.conf.pm25, "voc": r.conf.voc, "light": r.conf.light, "co2": r.conf.co2},
                "rules": {"voc_burst": fan in coord.voc_rooms, "daylight_too": fan in coord.voc_day_rooms},
            }
            for fan, r in coord.rooms.items()
        },
        "monitors": {
            pm25: {
                "room": m.room.conf.name,
                "samples": {k: len(v) for k, v in m.samples.items()},
                "voc_warm_until": str(m.voc_warm_until) if m.voc_warm_until else None,
                "changes": coord.changes_of(m),
            }
            for pm25, m in coord.monitors.items()
        },
    }
