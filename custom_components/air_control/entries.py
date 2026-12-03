"""Decisions -> append-only log entries: DATA only (codes and numbers). Pure: no clock, no I/O, no Home Assistant.

The dashboard card (home-glass-card) words every entry; nothing here is a sentence meant for people:
  {"t":"plan","req":"turbo","pm":105,"op":"ge","lim":37.5,"ref":"WHO-IT3","by":"air_control","mode":"shadow","at":…}
  {"t":"plan","req":"medium","why":"night_cap","pm":30,"by":"air_control","mode":"shadow","at":…}
  {"t":"plan","req":"notify","tier":"Very high","lvl":"critical","all":1,"pm":123.4,"avg":"1h",…}
req: auto | medium | high | turbo | notify | clear ("on":1 = turn the purifier on too); a reason is a reading
(pm, op ge|lt, lim, ref) or a code (why: night_cap | sensor_offline | fan_off | alert | normal | voc_burst (+ voc,
base) | voc_clear | voc_vent (+ voc) | odor (+ odor) | odor_clear | odor_cap).
An input_text holds at most 255 characters, so every entry is checked against that limit.

`why()` below is the one human sentence, for the plan sensor's attribute in Home Assistant (not for the log).
"""

from __future__ import annotations

import json

from .alerts import Clear, Notify
from .model import Decision, Reason, Speed

MAX_LEN = 255
SPEED_NAME = {Speed.AUTO: "Auto", Speed.MEDIUM: "Medium", Speed.HIGH: "High", Speed.TURBO: "Turbo"}
REQ = {Speed.AUTO: "auto", Speed.MEDIUM: "medium", Speed.HIGH: "high", Speed.TURBO: "turbo"}
BY = "air_control"

_WHY = {
    "night_cap": "night: bedrooms quiet",
    "sensor_offline": "room sensor offline",
    "fan_off": "was switched off; purifiers are kept on",
    "alert": "PM2.5 alert active (1-hour mean)",
    "odor": "smell in a dark room",
    "odor_clear": "smell cleared",
    "odor_cap": "smell in a dark room: 45 min limit",
    "voc_burst": "VOC burst",
    "voc_clear": "VOC back to usual",
    "voc_vent": "VOC still high after 45 min: ventilate",
}


def _num(v: float) -> str:
    return f"{v:.0f}" if abs(v) >= 10 else f"{v:.1f}".rstrip("0").rstrip(".")


def why(reason: Reason) -> str:
    """A sentence for the plan sensor's attribute: the reading, the comparison and the limit, or the reason."""
    if reason.code in ("raise", "step_down") and reason.value is not None and reason.limit is not None:
        op = "≥" if reason.code == "raise" else "<"
        return f"PM2.5 {_num(reason.value)} µg/m³ {op} {reason.limit.value:g}"
    return _WHY.get(reason.code, reason.code)


def reason_data(reason: Reason) -> dict:
    """The reason as data: a reading against a limit, or a code (with the reading, if any)."""
    out: dict = {}
    if reason.code in ("raise", "step_down") and reason.value is not None and reason.limit is not None:
        out = {"pm": round(reason.value, 1), "op": "ge" if reason.code == "raise" else "lt", "lim": reason.limit.value}
        if reason.limit.ref:
            out["ref"] = reason.limit.ref
        return out
    out["why"] = reason.code
    if reason.code in ("odor", "odor_cap"):  # the purifier's own odor reading (1 Good, 2 Fair, 3 Poor)
        if reason.value:
            out["odor"] = int(reason.value)
        return out
    if reason.code.startswith("voc") or reason.code == "odor_clear":  # the value is the VOC index, not PM2.5
        if reason.value is not None:
            out["voc"] = round(reason.value)
        if reason.base is not None:
            out["base"] = round(reason.base)
        return out
    if reason.value is not None:
        out["pm"] = round(reason.value, 1)
    return out


def _dump(entry: dict) -> str:
    s = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    if len(s) > MAX_LEN:  # never expected (codes and numbers); drop optional detail rather than lose the entry
        entry = {k: v for k, v in entry.items() if k in ("t", "req", "on", "by", "mode", "at")}
        s = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    return s


def plan_entry(d: Decision, at: int, mode: str = "shadow") -> str:
    e: dict = {"t": "plan", "req": REQ[d.target]}
    if d.turn_on:
        e["on"] = 1
    e.update(reason_data(d.reason))
    e.update({"by": BY, "mode": mode, "at": at})
    return _dump(e)


def alert_plan_entry(action: Notify | Clear, mean_1h: float | None, at: int, mode: str = "shadow") -> str:
    if isinstance(action, Clear):
        e: dict = {"t": "plan", "req": "clear", "why": "normal"}
    else:
        e = {"t": "plan", "req": "notify", "tier": action.tier, "lvl": action.interruption}
        if action.everyone:
            e["all"] = 1
        if mean_1h is not None:
            e.update({"pm": round(mean_1h, 1), "avg": "1h"})
    e.update({"by": BY, "mode": mode, "at": at})
    return _dump(e)
