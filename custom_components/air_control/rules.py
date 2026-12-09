"""What speed should a room's purifier run at? Pure: no clock reads, no I/O, no Home Assistant.

`decide(snapshot, state, cfg)` returns (decision or None, new state). The integration calls it on every reading,
every 15 minutes and on start, applies the decision, and persists the state. Rule order (first match wins):

0. purifier unavailable -> nothing; switched off for fan_off_s -> back on (at the current target; not in `active`
   rooms, where the executor holds a person's off for 30 min)
1. room sensor unknown or stale -> back to Winix Auto (fail toward quiet and safe)
2. PM2.5 alert active (1-hour mean, see alerts.py) -> Turbo at once, no step-down while it lasts
3. target band from the 1-minute reading: Medium >= 15, High >= 25, Turbo >= 37.5
3b. floor (floors.py): at least Medium for a VOC burst (rooms where it's on; daylight too unless the room is set to dark only),
   at most 45 min; a VOC-entered Medium returns to Auto regardless of the outdoor gate (it was never about particles)
4. bedroom at night: High capped to Medium (Turbo stays allowed for spikes)
4c. no effect: raised into High, and PM2.5 hasn't fallen 20 % within 10 min -> a source in the room; no climb to
   Turbo for that reason (an alert still raises), advice "source_in_room"; ends when the speed leaves High
5. target above current for raise_after_s -> raise at once (may skip speeds)
6. reading below the current speed's exit (Turbo 25, High 15, Medium 10) for the hold
   (= time at that speed before it cleared, clamped 2-10 min) -> down one step;
   to Auto only if outdoor PM2.5 is below the gate (15 by day, 37.5 for bedrooms at night) or unknown
7. otherwise no change
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, time

from .levels import DEFAULT, Config, Level
from .floors import FLOORS, FloorConfig, bedroom_night, co2_advice, dark_lately, update_dark_night, voc_burst
from .model import Decision, Reason, RoomState, Snapshot, Speed

_ENTRY = {Speed.MEDIUM: "medium", Speed.HIGH: "high", Speed.TURBO: "turbo"}


def band(pm25: float, cfg: Config = DEFAULT) -> Speed:
    """The speed a reading calls for."""
    if pm25 >= cfg.turbo.value:
        return Speed.TURBO
    if pm25 >= cfg.high.value:
        return Speed.HIGH
    if pm25 >= cfg.medium.value:
        return Speed.MEDIUM
    return Speed.AUTO


def exit_level(speed: Speed, cfg: Config = DEFAULT) -> Level:
    """A speed is left only below the NEXT-LOWER threshold (hysteresis that keeps steady smoke from flapping)."""
    return {Speed.TURBO: cfg.high, Speed.HIGH: cfg.medium, Speed.MEDIUM: cfg.auto}[speed]


def entry_level(speed: Speed, cfg: Config = DEFAULT) -> Level | None:
    return getattr(cfg, _ENTRY[speed]) if speed in _ENTRY else None


def is_night(now: datetime, cfg: Config = DEFAULT) -> bool:
    start, end = cfg.night
    t: time = now.timetz().replace(tzinfo=None)
    return (t >= start or t < end) if start > end else (start <= t < end)


def _quiet(snap: Snapshot, cfg: Config) -> bool:
    return snap.room.is_bedroom and is_night(snap.now, cfg) and not snap.alert_active


def _cap(target: Speed, snap: Snapshot, cfg: Config) -> Speed:
    return Speed.MEDIUM if target == Speed.HIGH and _quiet(snap, cfg) else target


def _gate(snap: Snapshot, cfg: Config) -> tuple[bool, Level]:
    gate = cfg.outdoor_gate_bedroom_night if snap.room.is_bedroom and is_night(snap.now, cfg) else cfg.outdoor_gate_day
    known = snap.outdoor_pm25 is not None and snap.outdoor_age_s <= cfg.outdoor_stale_s
    return ((not known) or snap.outdoor_pm25 < gate.value), gate  # type: ignore[operator]


def _secs(a: datetime | None, b: datetime) -> float:
    return (b - a).total_seconds() if a is not None else 0.0


def decide(snap: Snapshot, state: RoomState, cfg: Config = DEFAULT, fl: FloorConfig = FLOORS) -> tuple[Decision | None, RoomState]:
    d, new = _decide(snap, state, cfg, fl)
    # 4c bookkeeping: armed only by a raise into High (not a step down from Turbo); cleared whenever we leave High
    if new.speed != Speed.HIGH:
        new = replace(new, high_from_pm=None, no_effect=False)
    elif d is not None and d.target == Speed.HIGH and state.speed < Speed.HIGH and d.reason.code == "raise":
        new = replace(new, high_from_pm=snap.room.pm25, no_effect=False)
    return d, new


def advice_of(state: RoomState) -> str:
    """The advice to show: "source_in_room" while High has no effect, else the ventilation advice."""
    return "source_in_room" if state.no_effect else state.advice


def _decide(snap: Snapshot, state: RoomState, cfg: Config, fl: FloorConfig) -> tuple[Decision | None, RoomState]:
    room, now = snap.room, snap.now

    # 0. purifier unreachable: nothing to do (the device-offline alert covers it)
    if not room.fan_available:
        return None, state

    # 1. room sensor offline -> Winix Auto
    if room.pm25 is None or room.pm25_age_s > cfg.sensor_stale_s:
        new = RoomState(fresh=True).at(Speed.AUTO, now)
        if state.speed != Speed.AUTO or not room.fan_on or state.fresh:
            return Decision(Speed.AUTO, Reason("sensor_offline"), turn_on=not room.fan_on), new
        return None, new
    pm = room.pm25

    # a person changed the speed (after our last command had time to land): adopt it as the current speed
    if (
        room.fan_speed is not None
        and room.fan_speed != state.speed
        and not state.fresh
        and _secs(state.last_cmd_at, now) >= cfg.command_settle_s
    ):
        state = state.at(room.fan_speed, now, commanded=False)

    # restart / first run: take the purifier's reported speed as current, with a fresh hold (no instant drop)
    if state.fresh:
        state = state.at(room.fan_speed if room.fan_speed is not None else Speed.AUTO, now, commanded=False)
        state = replace(state, fresh=True)
    current = state.speed

    # 4c. no effect: judged once, 10 min after the raise into High
    if current == Speed.HIGH and state.high_from_pm is not None and not state.no_effect and _secs(state.entered_at, now) >= cfg.no_effect_s:
        if pm > state.high_from_pm * (1 - cfg.no_effect_fall):
            state = replace(state, no_effect=True)
        else:
            state = replace(state, high_from_pm=None)  # it's working: disarm

    # 2-4. the target
    target = Speed.TURBO if snap.alert_active else _cap(band(pm, cfg), snap, cfg)
    # 3b. floor: a VOC burst asks for at least Medium (never more)
    # bedrooms: night is when the room is dark (owner, 2026-12-08), the clock's night only without a light reading;
    # the PM2.5 night cap and outdoor gate keep the clock's night
    state = update_dark_night(snap, state, fl)
    night_b = bedroom_night(room.is_bedroom, state, is_night(now, cfg), now, fl)
    state, voc_end = voc_burst(snap, state, night_b, fl, no_start=dark_lately(room.is_bedroom, state, now, fl))
    state = co2_advice(snap, state, fl)
    if voc_end:
        state = replace(state, floor_end=voc_end)
    floor_why = "voc" if state.voc_on else ""
    floor = Speed.MEDIUM if floor_why else Speed.AUTO
    floor_raise = floor > target
    if floor_why and current == floor and target < floor:
        state = replace(state, entered_for=floor_why)  # the floor is now what holds this speed (e.g. after PM2.5 cleared)
    target = max(target, floor)

    # 0b. switched off -> back on at the target (purifiers are kept on). Not in `active` rooms: there the executor
    # respects a person's off for 30 min (executor.py), and this rule would repeat "turned back on" plans meanwhile
    if not room.fan_on and room.keep_on:
        if room.fan_off_age_s < cfg.fan_off_s:
            return None, state
        return Decision(target, Reason("fan_off"), turn_on=True), state.at(target, now)

    # 4b. night began while above the cap
    if current == Speed.HIGH and _quiet(snap, cfg) and target <= Speed.HIGH:
        return Decision(Speed.MEDIUM, Reason("night_cap", pm, cfg.high)), state.at(Speed.MEDIUM, now)

    # 2/5. raise
    if target > current:
        if snap.alert_active:
            return Decision(Speed.TURBO, Reason("alert", pm)), state.at(Speed.TURBO, now)
        if state.no_effect and current == Speed.HIGH and target == Speed.TURBO:  # 4c: faster won't help
            return None, replace(state, rise_since=None, fresh=False)
        if floor_raise:
            why = Reason("voc_burst", snap.room.voc, None, state.voc_b0)
        else:
            why = Reason("raise", pm, entry_level(target, cfg))
        tag = floor_why if floor_raise else ""
        if state.fresh:  # on start the reading has presumably been high already
            return Decision(target, why), state.at(target, now, why=tag)
        rise_since = state.rise_since or now
        if _secs(rise_since, now) >= cfg.raise_after_s:
            return Decision(target, why), state.at(target, now, why=tag)
        return None, replace(state, rise_since=rise_since, below_since=None, fresh=False)
    state = replace(state, rise_since=None, fresh=False)

    # 6. step down (never while an alert is active)
    if current > floor and not snap.alert_active and pm < exit_level(current, cfg).value:
        below_since = state.below_since or now
        time_at_speed = _secs(state.entered_at, below_since)
        hold = min(max(time_at_speed, cfg.hold_min_s), cfg.hold_max_s)
        if _secs(below_since, now) < hold:
            return None, replace(state, below_since=below_since)
        nxt = Speed.MEDIUM if current == Speed.TURBO and _quiet(snap, cfg) else Speed(current - 1)
        if nxt == Speed.AUTO:
            if state.entered_for == "voc":  # the floor ended (PM2.5 never asked for Medium): no outdoor gate
                end = state.floor_end or "voc_clear"
                return Decision(Speed.AUTO, Reason(end, snap.room.voc)), state.at(Speed.AUTO, now)
            ok, gate = _gate(snap, cfg)
            if not ok:
                return None, replace(state, below_since=below_since)
            return Decision(Speed.AUTO, Reason("step_down", pm, cfg.auto)), state.at(Speed.AUTO, now)
        return Decision(nxt, Reason("step_down", pm, exit_level(current, cfg))), state.at(nxt, now)

    # 7. no change
    return None, replace(state, below_since=None)
