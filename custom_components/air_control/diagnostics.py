"""Settings and live state for Settings → Devices & services → Air control → Download diagnostics."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .coordinator import EXECUTOR_SENDS
from .executor import to_dict as exec_to_dict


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
                "executor": {
                    "mode": coord.room_mode(r),
                    "sends": EXECUTOR_SENDS,
                    "reason": r.exec_reason,
                    "sending": r.sending,
                    "sent_at": str(r.sent_at) if r.sent_at else None,
                    "send_error": r.send_error,
                    "notify": entry.options.get("notify") or None,
                    "would_send": r.would_send,
                    "would_send_at": str(r.would_send_at) if r.would_send_at else None,
                    "state": exec_to_dict(r.exec),
                    "days": r.exec_days,  # per day: would_send, holds, budget_hits, persons (the last 7 days)
                },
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
