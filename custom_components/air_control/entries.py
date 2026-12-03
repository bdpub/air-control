"""Decisions -> append-only log entries (data, not sentences). Pure: no clock, no I/O, no Home Assistant.

Entry format shared with the dashboard card (home-glass-card `layout: history`); an `input_text` holds at most 255
characters, so every entry is checked against that limit.
"""

from __future__ import annotations

import json

from .alerts import Clear, Notify
from .model import Decision, Reason, Speed

MAX_LEN = 255
SPEED_NAME = {Speed.AUTO: "Auto", Speed.MEDIUM: "Medium", Speed.HIGH: "High", Speed.TURBO: "Turbo"}

_WHY = {
    "night_cap": "night: bedrooms quiet",
    "sensor_offline": "room sensor offline",
    "fan_off": "was switched off; purifiers are kept on",
    "alert": "PM2.5 alert active (1-hour mean)",
}


def _num(v: float) -> str:
    return f"{v:.0f}" if abs(v) >= 10 else f"{v:.1f}".rstrip("0").rstrip(".")


def why(reason: Reason) -> str:
    """Facts only: the reading, the comparison and the limit; the card formats everything else."""
    if reason.code in ("raise", "step_down") and reason.value is not None and reason.limit is not None:
        op = "≥" if reason.code == "raise" else "<"
        return f"PM2.5 {_num(reason.value)} µg/m³ {op} {reason.limit.value:g}"
    return _WHY.get(reason.code, reason.code)


def _dump(entry: dict) -> str:
    s = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    if len(s) > MAX_LEN:  # trim the free-text part rather than lose the entry
        entry = {**entry, "why": entry.get("why", "")[: max(0, len(entry.get("why", "")) - (len(s) - MAX_LEN))]}
        s = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    return s


def plan_entry(d: Decision, at: int, by: str = "Air control (shadow)") -> str:
    req = SPEED_NAME[d.target] + (" (turn on)" if d.turn_on else "")
    return _dump({"t": "plan", "req": req, "why": why(d.reason), "by": by, "at": at})


def alert_plan_entry(action: Notify | Clear, mean_1h: float | None, at: int, by: str = "Air control (shadow)") -> str:
    if isinstance(action, Clear):
        req, why_ = "Clear alert", "back to normal"
    else:
        req = f"Notify: {action.tier} ({action.interruption}{', everyone' if action.everyone else ''})"
        why_ = f"PM2.5 1-hour mean {_num(mean_1h)} µg/m³" if mean_1h is not None else ""
    return _dump({"t": "plan", "req": req, "why": why_, "by": by, "at": at})
