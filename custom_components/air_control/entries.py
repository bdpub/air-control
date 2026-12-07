"""Decisions -> append-only log entries: DATA only (codes and numbers). Pure: no clock, no I/O, no Home Assistant.

The dashboard card (home-glass-card) words every entry; nothing here is a sentence meant for people:
  {"t":"plan","req":"turbo","pm":105,"op":"ge","lim":37.5,"ref":"WHO-IT3","by":"air_control","mode":"shadow","at":…}
  {"t":"plan","req":"medium","why":"night_cap","pm":30,"by":"air_control","mode":"shadow","at":…}
  {"t":"plan","req":"notify","tier":"Very high","lvl":"critical","all":1,"pm":123.4,"avg":"1h",…}
req: auto | medium | high | turbo | notify | clear ("on":1 = turn the purifier on too); a reason is a reading
(pm, op ge|lt, lim, ref) or a code (why: night_cap | sensor_offline | fan_off | alert | normal | voc_burst (+ voc,
base) | voc_clear | voc_vent (+ voc)).
An observed air change (changes.py), written once, when it starts:
  {"t":"obs","what":"voc","dir":"up","from":130,"to":402,"since":…,"also":["Living Room"],"at":…}
what: pm25 | co2 | nox | voc; from: the lowest reading in the window before it (VOC, CO₂, NOx whole numbers, PM2.5
one decimal), since: when that was; to: the reading when the change started; also: rooms where the same reading
changed within 15 min (left out when none); at: when the change started (epoch seconds). Entries are never rewritten:
a room that changes later carries the earlier room in its `also`.
Back to normal, once, when a change ends by decaying (not when it is still high at 60 min: no entry then):
  {"t":"obs","what":"voc","dir":"down","from":485,"to":190,"since":…,"at":…}
from: the peak; to: the reading then; since: the rise's `since` (the entry it closes); at: when it ended.
A command Air control sent (active rooms; written before the call, through no dedupe), in the legacy rows' format:
  {"t":"cmd","req":"medium","pm":18.2,"op":"ge","lim":15,"ref":"WHO","by":"air_control","cid":"01KC…","at":…}
  {"t":"cmd","req":"plasmawave_off","why":"plasmawave","by":"air_control","cid":"01KC…","at":…}
req: auto | medium | high | turbo | plasmawave_off ("on":1 = turn the purifier on too); the reason is the rules' last
decision (a reading or a code), as in its plan row, or why: budget (Winix's Auto standing in for a speed the resend
budget stopped: the purifier won't hold it). cid: the Home Assistant context id of the send (the same for this row and its
winix.set_state call, so the Winix fork's command trace joins on it). Plan rows carry the room's mode: "shadow", or "active". In an
active room a plan the executor didn't send at that step ("Not sent") says why, as data:
  {"t":"plan","req":"medium",…,"held":"person","until":1796443800,"by":"air_control","mode":"active","at":…}
held: person (a person's change: held `until`) | budget (the hourly resend limit: `until`) | spacing (too soon after
the last send) | satisfied (the purifier already does it, e.g. Winix Auto at a higher airflow) | unavailable |
waiting (reports still to come, a change being checked, a send in flight). No `held` when it was sent (a cmd row
follows). off/fallback rooms write no plan rows.
Which versions were running (0.10.0-beta.4), after Air control starts, daily, and when a dashboard resource's version
changes; rows after it were written while these ran (a part that couldn't be read is left out):
  {"t":"start","by":"air_control","v":{"ha":"2026.12.0","air_control":"0.10.0-beta.4","winix":"2.0.3-bd.6-beta.2",
   "card":"0.25.0-beta.3","swipe":"1.16.3-bd.4"},"at":…}
`at` is epoch seconds with milliseconds (a decimal, e.g. 1796441910.123) on every entry since 0.10.0-beta.4.
An input_text holds at most 255 characters, so every entry is checked against that limit.

`why()` below is the one human sentence, for the plan sensor's attribute in Home Assistant (not for the log).
"""

from __future__ import annotations

import json

from .alerts import Clear, Notify
from .changes import Change, rounded
from .model import Decision, Reason, Speed

MAX_LEN = 255
VERSION_LEN = 24  # a version longer than this (never expected) is cut, so a start row always fits
VERSION_KEYS = ("ha", "air_control", "winix", "card", "swipe")
SPEED_NAME = {Speed.AUTO: "Auto", Speed.MEDIUM: "Medium", Speed.HIGH: "High", Speed.TURBO: "Turbo"}
REQ = {Speed.AUTO: "auto", Speed.MEDIUM: "medium", Speed.HIGH: "high", Speed.TURBO: "turbo"}
BY = "air_control"

_WHY = {
    "night_cap": "night: bedrooms quiet",
    "sensor_offline": "room sensor offline",
    "fan_off": "was switched off; purifiers are kept on",
    "alert": "PM2.5 alert active (1-hour mean)",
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
    if reason.code.startswith("voc"):  # the value is the VOC index, not PM2.5
        if reason.value is not None:
            out["voc"] = round(reason.value)
        if reason.base is not None:
            out["base"] = round(reason.base)
        return out
    if reason.value is not None:
        out["pm"] = round(reason.value, 1)
    return out


# what an over-long entry keeps (never expected: codes and numbers): who, what, which versions, which send, when
KEEP = ("t", "req", "on", "held", "until", "by", "mode", "v", "cid", "at")


def at_ms(ts: float) -> float:
    """Epoch seconds with milliseconds, for an entry's `at` (readers doing `at * 1000` keep working)."""
    return round(ts, 3)


def _dump(entry: dict) -> str:
    s = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    if len(s) > MAX_LEN:  # drop optional detail rather than lose the entry
        entry = {k: v for k, v in entry.items() if k in KEEP}
        s = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    return s


def plan_entry(d: Decision, at: float, mode: str = "shadow", held: str | None = None, until: int | None = None) -> str:
    """A rules decision. `mode`: the room's ("shadow" | "active"). In active rooms, a plan the executor didn't send at
    that step says why: `held` person | budget (with `until`, epoch seconds) | spacing | satisfied | unavailable |
    waiting."""
    e: dict = {"t": "plan", "req": REQ[d.target]}
    if d.turn_on:
        e["on"] = 1
    e.update(reason_data(d.reason))
    if held:
        e["held"] = held
        if until is not None:
            e["until"] = until
    e.update({"by": BY, "mode": mode, "at": at})
    return _dump(e)


def cmd_entry(req: dict, reason: Reason | None, at: float, cid: str | None = None, code: str | None = None) -> str:
    """The command Air control is about to send (winix.set_state's fields), with the rules' reason (or `code`, written as
    `why`, replacing it: budget), and `cid`, the context id of the send (the cmd row and the call share it)."""
    if "mode" not in req:
        e: dict = {"t": "cmd", "req": "plasmawave_off", "why": "plasmawave"}
    else:
        e = {"t": "cmd", "req": req["mode"] if req["mode"] == "auto" else req["airflow"]}
        if req.get("on"):
            e["on"] = 1
        if code is not None:
            e["why"] = code
        elif reason is not None:
            e.update(reason_data(reason))
    e["by"] = BY
    if cid:
        e["cid"] = cid
    e["at"] = at
    return _dump(e)


def start_entry(versions: dict[str, str], at: float) -> str:
    """Which versions were running (see the module docstring): the known parts in VERSION_KEYS order; one that
    couldn't be read is left out; each cut to VERSION_LEN."""
    v = {k: str(versions[k])[:VERSION_LEN] for k in VERSION_KEYS if versions.get(k)}
    return _dump({"t": "start", "by": BY, "v": v, "at": at})


def alert_plan_entry(action: Notify | Clear, mean_1h: float | None, at: float, mode: str = "shadow") -> str:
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


def obs_down_entry(c: Change, at: float) -> str:
    """Back to normal, once, when a change ends by decaying: from the peak to the reading now, `since` the rise's
    `from` (the entry it closes); `at` when it ended."""
    e = {"t": "obs", "what": c.reading, "dir": "down", "from": rounded(c.reading, c.peak), "to": rounded(c.reading, c.now),
         "since": int(c.from_at.timestamp()), "at": at}
    return json.dumps(e, ensure_ascii=False, separators=(",", ":"))


def obs_entry(c: Change, also: list[str], at: float) -> str:
    """An air change, once, when it starts (see the module docstring)."""
    e: dict = {
        "t": "obs", "what": c.reading, "dir": "up", "from": rounded(c.reading, c.from_value),
        "to": rounded(c.reading, c.now), "since": int(c.from_at.timestamp()),
    }
    if also:
        e["also"] = list(also)
    e["at"] = at
    s = json.dumps(e, ensure_ascii=False, separators=(",", ":"))
    if len(s) > MAX_LEN:  # many rooms with long names: keep the change, drop the list
        e.pop("also", None)
        s = json.dumps(e, ensure_ascii=False, separators=(",", ":"))
    return s
