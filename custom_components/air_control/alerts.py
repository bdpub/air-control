"""Whether and how to notify. Pure: no clock reads, no I/O, no Home Assistant.

Act fast, notify carefully: purifiers react to 1-minute readings (rules.py); pushes follow sustained levels.
PM2.5 tiers use the rolling 1-hour mean (Canada AQHI+ is defined on 1-hour PM2.5), so a short puff doesn't wake
anyone; CO2 tiers use the reading with their own hold times. Each tier has hysteresis (enter / exit levels).

`evaluate(value, now, state, tiers, night)` returns (actions, new state):
- Notify when a level is entered (after the tier's hold), and again every `repeat_s` for tiers that repeat
- nothing when a level is left downward (the higher alert stays on screen until replaced or cleared)
- Clear ("back to normal") once the value has been below every tier for clear_after_s, if an alert was sent
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from .levels import (
    CO2_DANGER,
    CO2_EMERGENCY,
    CO2_UNHEALTHY,
    PM25_ALERT_HIGH,
    PM25_ALERT_VERY_HIGH,
    Level,
)


@dataclass(frozen=True)
class Tier:
    name: str
    enter: Level
    exit: float  # stays at this tier while the value is above (or at, if inclusive) exit
    inclusive: bool = False  # ">=" (CO2) vs ">" (PM2.5 AQHI+)
    hold_s: float = 0  # value must stay in the tier this long before notifying
    critical: bool = False  # sounds even on silent, day or night; goes to everyone
    repeat_s: float | None = None  # re-notify while it lasts
    passive_at_night: bool = False  # e.g. stale air: tell, but don't wake

    def meets(self, value: float, threshold: float) -> bool:
        return value >= threshold if self.inclusive else value > threshold


PM25_TIERS: tuple[Tier, ...] = (
    Tier("High", PM25_ALERT_HIGH, exit=50),
    Tier("Very high", PM25_ALERT_VERY_HIGH, exit=90, critical=True, repeat_s=300),
)
CO2_TIERS: tuple[Tier, ...] = (
    Tier("Unhealthy", CO2_UNHEALTHY, exit=1800, inclusive=True, hold_s=120, passive_at_night=True),
    Tier("Danger", CO2_DANGER, exit=4500, inclusive=True, critical=True),
    Tier("Emergency", CO2_EMERGENCY, exit=13500, inclusive=True, critical=True, repeat_s=300),
)


@dataclass(frozen=True)
class AlertState:
    level: int = 0  # 0 = OK, else 1-based index into the tiers
    pending: int = 0  # a higher level seen but still within its hold
    pending_since: datetime | None = None
    sent_at: datetime | None = None
    ok_since: datetime | None = None
    alerted: bool = False  # an alert was sent since the last "back to normal"


@dataclass(frozen=True)
class Notify:
    tier: str
    interruption: str  # "critical" | "time-sensitive" | "passive"
    everyone: bool  # critical alerts go to everyone; others to the owner
    repeat: bool = False


@dataclass(frozen=True)
class Clear:
    pass


def _level(value: float, current: int, tiers: tuple[Tier, ...]) -> int:
    lvl = 0
    for i, t in enumerate(tiers, start=1):
        if t.meets(value, t.enter.value) or (i <= current and t.meets(value, t.exit)):
            lvl = i
    return lvl


def _notify(t: Tier, night: bool, repeat: bool = False) -> Notify:
    if t.critical:
        return Notify(t.name, "critical", everyone=True, repeat=repeat)
    return Notify(t.name, "passive" if (t.passive_at_night and night) else "time-sensitive", everyone=False, repeat=repeat)


def evaluate(
    value: float | None,
    now: datetime,
    state: AlertState,
    tiers: tuple[Tier, ...],
    night: bool = False,
    clear_after_s: float = 300,
) -> tuple[list[Notify | Clear], AlertState]:
    if value is None:  # no data: keep everything as it is (the offline alert covers missing sensors)
        return [], state
    lvl = _level(value, state.level, tiers)

    if lvl > state.level:  # rising: honour the tier's hold
        t = tiers[lvl - 1]
        since = state.pending_since if state.pending == lvl else now
        if (now - since).total_seconds() < t.hold_s:
            return [], replace(state, pending=lvl, pending_since=since)
        return [_notify(t, night)], AlertState(level=lvl, sent_at=now, alerted=True)

    state = replace(state, pending=0, pending_since=None)
    if lvl > 0:
        t = tiers[lvl - 1]
        if lvl < state.level:  # stepped down a tier: no new push
            return [], replace(state, level=lvl, ok_since=None)
        if t.repeat_s and state.sent_at and (now - state.sent_at).total_seconds() >= t.repeat_s:
            return [_notify(t, night, repeat=True)], replace(state, sent_at=now, ok_since=None)
        return [], replace(state, ok_since=None)

    # below every tier
    if not state.alerted:
        return [], AlertState()
    ok_since = state.ok_since or now
    if (now - ok_since).total_seconds() >= clear_after_s:
        return [Clear()], AlertState()
    return [], replace(state, level=0, ok_since=ok_since)


def active(state: AlertState) -> bool:
    """A PM2.5 alert is in effect (rules.py keeps the purifier at Turbo meanwhile)."""
    return state.level > 0
