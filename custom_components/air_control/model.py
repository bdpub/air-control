"""Types shared by the pure modules: what the rules see (a snapshot), remember (state) and decide."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import IntEnum

from .levels import Level


class Speed(IntEnum):
    """Purifier speeds the rules choose between; AUTO hands control back to the purifier's own Auto mode."""

    AUTO = 0
    MEDIUM = 1
    HIGH = 2
    TURBO = 3


@dataclass(frozen=True)
class RoomObs:
    """One room as observed now. Ages are seconds since the value was last updated."""

    pm25: float | None
    pm25_age_s: float = 0
    is_bedroom: bool = False
    fan_available: bool = True
    fan_on: bool = True
    fan_off_age_s: float = 0  # how long it has been off (when fan_on is False)
    fan_speed: Speed | None = None  # what the purifier reports (AUTO when in its own Auto mode)
    voc: float | None = None  # VOC index in the room (AirGradient), None if unknown
    odor: int | None = None  # the purifier's own odor sensor: 1 Good, 2 Fair, 3 Poor; None if unknown
    brightness: float | None = None  # the purifier's light sensor; None if unknown
    smell_rule: bool = False  # this room uses "smell in a dark room" (a per-room setting; default: not bedrooms)


@dataclass(frozen=True)
class Snapshot:
    now: datetime  # timezone-aware, local time (the night window is local)
    room: RoomObs
    outdoor_pm25: float | None = None
    outdoor_age_s: float = 0
    alert_active: bool = False  # a PM2.5 push alert is active for this room (see alerts.py)


@dataclass(frozen=True)
class RoomState:
    """What the rules remember between runs (persisted by the integration). All timers are timestamps."""

    speed: Speed = Speed.AUTO  # what we last commanded (or adopted from a person's change)
    entered_at: datetime | None = None  # when that speed started
    rise_since: datetime | None = None  # a higher band has been seen continuously since
    below_since: datetime | None = None  # the reading has been below the current speed's exit since
    last_cmd_at: datetime | None = None
    fresh: bool = True  # no history yet (first run, or after a restart with stale state)
    odor: bool = False  # the smell-in-a-dark-room floor is active (hysteresis: on at voc_enter, off below voc_exit)
    entered_for: str = ""  # why the current speed was chosen ("odor" lets the step-down say the smell cleared)

    def at(self, speed: Speed, now: datetime, commanded: bool = True, why: str = "") -> RoomState:
        return replace(
            self,
            speed=speed,
            entered_at=now,
            rise_since=None,
            below_since=None,
            last_cmd_at=now if commanded else self.last_cmd_at,
            fresh=False,
            entered_for=why,
        )


@dataclass(frozen=True)
class Reason:
    code: str  # e.g. "raise", "step_down", "night_cap", "sensor_offline", "outdoor_gate"
    value: float | None = None
    limit: Level | None = None


@dataclass(frozen=True)
class Decision:
    """A change to make now. `turn_on` also switches a purifier that was off back on."""

    target: Speed
    reason: Reason
    turn_on: bool = False
