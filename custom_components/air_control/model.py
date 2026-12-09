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
    keep_on: bool = True  # rule 0b (switched off -> back on); False in `active` rooms, where the executor holds off 30 min
    fan_speed: Speed | None = None  # what the purifier reports (AUTO when in its own Auto mode)
    voc: float | None = None  # VOC index in the room (AirGradient), None if unknown
    brightness: float | None = None  # the purifier's light sensor; None if unknown
    voc_rule: bool = False  # this room uses "VOC burst" (per-room setting)
    voc_dark_only: bool = False  # ... and a burst may only START in the dark (a per-room option; default off since 0.10.0-beta.6)
    voc_base: float | None = None  # the room's recent VOC baseline (floors.baseline), None until known
    voc_warming: bool = False  # the VOC monitor is re-learning after a gap or restart: no new bursts
    co2: float | None = None  # ppm, for ventilation advice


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
    entered_for: str = ""  # why the current speed was chosen ("voc": the step-down says the VOC cleared)
    floor_end: str = ""  # why the last floor ended: voc_clear, voc_vent
    # VOC burst (floors.voc_burst)
    voc_on: bool = False
    voc_b0: float | None = None
    voc_peak: float | None = None
    voc_started_at: datetime | None = None
    voc_above_since: datetime | None = None
    voc_quiet_at: datetime | None = None
    # ventilation advice (no speed change): air_room, range_hood, keep_closed
    advice: str = ""
    advice_until: datetime | None = None
    co2_high_since: datetime | None = None
    # "no effect" (rules.py): PM2.5 when we raised into High (armed), and whether High proved to have no effect
    high_from_pm: float | None = None
    no_effect: bool = False
    # a bedroom's night, as its purifier's light sensor sees it (floors.update_dark_night): None without a reading
    dark_night: bool | None = None
    dark_flip_since: datetime | None = None  # the reading has disagreed with dark_night since (DARK_NIGHT_HOLD_S)
    dark_seen_at: datetime | None = None  # the last dark reading (no new burst for DARK_NIGHT_HOLD_S after it)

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
    code: str  # e.g. "raise", "step_down", "night_cap", "sensor_offline", "voc_burst", "voc_clear", "voc_vent"
    value: float | None = None
    limit: Level | None = None
    base: float | None = None  # VOC burst: the baseline it rose from


@dataclass(frozen=True)
class Decision:
    """A change to make now. `turn_on` also switches a purifier that was off back on."""

    target: Speed
    reason: Reason
    turn_on: bool = False
