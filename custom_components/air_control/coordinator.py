"""The only module with timing and I/O: observe Home Assistant, call the pure modules, record the outcome.

The plan evolves on its own (the purifier's real speed is not fed back; only the executor compares with the purifier).
Each decision updates the room's plan sensor and appends a "plan" entry to the room's activity log (mode "shadow" or
"active"; none in `off` and `fallback` rooms, where Air control commands nothing). Once a minute each monitor (a distinct PM2.5 sensor; rooms may share one) is
sampled for air changes (changes.py): its change sensor shows them and each one appends an "obs" entry, once, to the log
of the first room using that monitor (and a "down" one when it returns to normal). PM2.5 alerts are evaluated on the rolling 1-hour mean of readings this
integration has collected (persisted across restarts); until it has ~50 minutes of readings it does not evaluate them.

The executor (executor.py) runs in every room whose mode helper (`input_select.air_control_<room>`; missing = shadow)
is `shadow` or `active`, on every step and on every report of the purifier (a new `last_reported`, even when nothing
changed). In `shadow` it records what it would send, holds and budget hits on the plan sensor and in diagnostics. In
`active` it sends: decided under the room's lock, then carried out outside it (a slow call never holds up the room's
next step; one send per room at a time): the mode is re-checked, a "cmd" row is appended, the mode is re-checked once
more right before winix.set_state, and the result is recorded under the lock again. In `active` rooms the rules take
their alert from the room's `*_alert` sensor and leave "switched off" to the executor.
Each send has one Home Assistant context: the cmd row (its `cid`) and winix.set_state carry it, so the Winix fork's
command trace (keyed by the call's context id) joins the row. The executor's decisions per room (the last 300, repeats
skipped; the last 50 persisted) are kept for diagnostics. After start, daily and when a dashboard resource's version changes (checked hourly), a "start" row in
every room's log records which versions are running (Home Assistant, Air control, the Winix fork, the card,
swipe-navigation).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import deque
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta
from typing import Any, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN, __version__ as HA_VERSION
from homeassistant.core import CALLBACK_TYPE, Context, Event, HomeAssistant, State, callback
from homeassistant.helpers.event import (
    async_track_state_change_event, async_track_state_report_event, async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .alerts import PM25_TIERS, AlertState, active, evaluate
from .changes import (
    READINGS, Change, ReadingState, add_sample, add_voc_sample, also_in, back_to_normal, mark_down_logged, recovery, rounded,
    state_from_dict,
    state_to_dict, step as change_step, unit_of as change_unit,
)
from .floors import baseline as voc_baseline, update_history
from .entries import (
    REQ, SPEED_NAME, alert_plan_entry, at_ms, cmd_entry, obs_down_entry, obs_entry, plan_entry, start_entry,
)
from .executor import (
    ACTIVE, MODES, SHADOW, Action, ExecState, FanObs, LegacyCmd, from_dict as exec_from_dict, legacy_from_row,
    AIRFLOW, OFF, FALLBACK, MAX_COMMANDS_PER_HOUR, RELEASE_TRIES, mark_sent, parse_preset, restarted, send_done, step as exec_step, to_dict as exec_to_dict,
)
from .levels import DEFAULT, Config
from .model import Decision, Reason, RoomObs, RoomState, Snapshot, Speed
from .rules import decide, is_night
from .stats import time_weighted_mean

_LOGGER = logging.getLogger(__name__)
STORE_VERSION = 1
SAMPLE_WINDOW = timedelta(minutes=65)
MIN_COVERAGE = timedelta(minutes=50)
STATE_MAX_AGE = timedelta(minutes=30)  # older remembered timers are rebuilt from observation
DEDUPE = timedelta(minutes=10)  # don't log the same plan again within this time
_BAD = (STATE_UNAVAILABLE, STATE_UNKNOWN)
# Migration step 3 (executor in shadow): the executor computes and records what it would send, and never sends.
# Only the release that makes rooms `active` turns this on (with the cmd row and the budget notification).
EXECUTOR_SENDS = True  # the room's mode is the only gate: nothing is sent unless the owner sets a room to `active`
# A send still in flight after this long stops the room's heartbeat, so the watchdog takes the room over (a Winix
# sequence is bounded at about 3 minutes, its device lock included; there is no call timeout: cancelling doesn't stop
# the fork's sequence, and a second send must never overlap the first).
SEND_STUCK = timedelta(minutes=5)
EXEC_DAYS = 7  # per-day executor counters kept for diagnostics
ALERT_ON = ("High", "Very high")  # the room's *_alert sensor: urgent (and, in active rooms, the rules' alert)
LEGACY_KEEP = timedelta(minutes=10)  # legacy cmd rows kept for matching changes (within 3 min, executor.py)
# The watchdog (an HA automation) takes an `active` room over when its plan sensor's `heartbeat` is 10 min old. Stamped
# at the end of every room step that didn't raise, but moved on at most once a minute (steps also run on every sensor
# change and purifier report; each attribute change is a recorder row, unrecorded attributes included). Seeded when
# the coordinator starts, so a room whose step never completes after a restart still goes stale.
HEARTBEAT_EVERY = timedelta(minutes=1)
COUNTERS = ("would_send", "holds", "budget_hits", "persons", "legacy", "reports", "sent", "send_failed", "not_applied")
RING = 300  # the executor's decisions per room for diagnostics; repeats skipped, so >= 2 h even with a change every
# 30 s poll (240 in 2 h); only the last RING_KEEP are persisted (the store is written every step: flash wear)
RING_KEEP = 50
# Start rows (which versions were running): after start, then re-stamped daily (the recorder keeps 10 days) and when
# a dashboard resource's version changes (a card update needs no restart), checked hourly.
VERSION_CHECK = timedelta(hours=1)
RESTAMP = timedelta(hours=24)
# the dashboard's resources whose version a start row carries, by file name; the version is the `-v<version>` at the
# end of the resource's `?v=` tag (/local/community/home-glass-card/home-glass-card.js?v=1479988533-v0.25.0-beta.3)
RESOURCES = {"card": "home-glass-card", "swipe": "swipe-navigation"}
RESOURCE_VERSION = re.compile(r"[?&]v=[^&#]*?-v(\d[^&#]*)")


@dataclass
class RoomConf:
    name: str
    fan: str
    pm25: str
    log: str | None = None
    bedroom: bool = False
    # VOC burst inputs; when not set, found by naming convention (see _related)
    voc: str | None = None
    odor: str | None = None  # unused since v0.6 (kept so older saved set-ups still load)
    light: str | None = None
    co2: str | None = None
    nox: str | None = None


@dataclass
class Room:
    conf: RoomConf
    state: RoomState = field(default_factory=RoomState)
    alert: AlertState = field(default_factory=AlertState)
    samples: list[tuple[datetime, float]] = field(default_factory=list)
    voc_samples: list[tuple[datetime, float]] = field(default_factory=list)  # minute readings for the VOC baseline
    voc_warm_until: datetime | None = None  # the VOC monitor is re-learning until then (after a gap or restart)
    plan: Speed = Speed.AUTO
    reason: Reason | None = None
    decided_at: datetime | None = None
    last_logged: tuple[str, datetime] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # the executor (persisted): its state, the last step's reason, the last request it would send, per-day counters
    exec: ExecState = field(default_factory=ExecState)
    exec_reason: str | None = None
    would_send: dict[str, Any] | None = None
    would_send_at: datetime | None = None
    exec_days: dict[str, dict[str, int]] = field(default_factory=dict)
    legacy: list[LegacyCmd] = field(default_factory=list)  # recent cmd rows of the legacy writers (shadow), not persisted
    sending: bool = False  # a send is in flight for this room (no second one meanwhile)
    release_for: dict[str, Any] | None = None  # the speed the budget stopped, while Winix's Auto stands in for it
    ring_last: dict[str, Any] | None = None  # the last decision kept in the ring, without its time (repeats are skipped)
    sending_since: datetime | None = None
    budget_noted: str | None = None  # the request a budget note was sent for, until the purifier holds the target again
    sent_at: datetime | None = None  # the last call that returned ok
    send_error: str | None = None  # the last call's error code, until a call succeeds
    heartbeat: datetime | None = None  # the end of the last room step that completed (see HEARTBEAT_EVERY)
    ring: deque = field(default_factory=lambda: deque(maxlen=RING))  # the executor's last decisions (persisted)


@dataclass
class Monitor:
    """One air monitor (a distinct PM2.5 sensor) and its air changes; named after the first room that uses it."""

    room: Room
    samples: dict[str, list[tuple[datetime, float]]] = field(default_factory=lambda: {r: [] for r in READINGS})
    states: dict[str, ReadingState] = field(default_factory=lambda: {r: ReadingState() for r in READINGS})
    voc_warm_until: datetime | None = None
    sampled_at: datetime | None = None

    @property
    def pm25(self) -> str:
        return self.room.conf.pm25

    @property
    def slug(self) -> str:
        return monitor_slug(self.pm25)

    def entity(self, reading: str) -> str | None:
        c = self.room.conf
        return {"pm25": c.pm25, "voc": c.voc, "co2": c.co2, "nox": c.nox}[reading]


def _held(room: Room, act: Action | None) -> tuple[str | None, int | None]:
    """Why an active room's plan wasn't sent at this step, as data for its plan row: person (a person's hold, until),
    budget (until), spacing, satisfied (the purifier already does it), unavailable, or waiting (reports to come, a
    change being checked, a send in flight). None when it was sent."""
    if act is None:
        return "waiting", None
    if act.kind == "send":
        return None, None
    ts = lambda d: int(d.timestamp()) if d else None  # noqa: E731
    if act.kind == "hold_started" or act.reason == "hold":
        return "person", ts(room.exec.hold_until)
    if act.kind == "budget_hit" or act.reason == "budget":
        return "budget", ts(room.exec.budget_until)
    if act.reason in ("spacing", "satisfied", "unavailable"):
        return act.reason, None
    return "waiting", None


def decision_entry(now: datetime, target: Speed, fan: FanObs, act: Action, cid: str | None) -> dict[str, Any]:
    """One executor decision for diagnostics (the ring): when (epoch seconds with ms, as in the rows), the rules'
    target, the report seen (the purifier's mode, airflow, state_source, reports_since_command; None while it's
    unavailable), the action, its reason and the send's context id (when it sent); `verdict: not_applied` and
    `person` when this report was judged so."""
    report = None
    if fan.available:
        report = {"mode": fan.preset, "airflow": fan.airflow, "state_source": fan.source, "reports_since_command": fan.rsc,
                  "command_state": fan.cmd_state, "command_outcome": fan.cmd_outcome, "command_id": fan.cmd_id}
        if not fan.on:
            report["on"] = False
    e: dict[str, Any] = {"at": at_ms(now.timestamp()), "target": REQ[target], "report": report, "action": act.kind,
                         "reason": act.reason, "cid": cid}
    if act.not_applied:
        e["verdict"] = "not_applied"
    if act.person:
        e["person"] = True
    return e


def monitor_slug(pm25: str) -> str:
    """sensor.airgradient_living_room_pm2_5 -> living_room"""
    s = pm25.split(".", 1)[-1]
    for suffix in ("_pm2_5", "_pm25"):
        s = s.removesuffix(suffix)
    return s.removeprefix("airgradient_")


def mode_entity(fan: str) -> str:
    """fan.winix_living_room -> input_select.air_control_living_room (the room's mode helper)"""
    return f"input_select.air_control_{fan.split('.', 1)[-1].removeprefix('winix_')}"


def alert_entity(pm25: str) -> str:
    """The PM2.5 alert sensor of the room's monitor: sensor.airgradient_living_room_pm2_5 -> sensor.living_room_pm2_5_alert"""
    return f"sensor.{monitor_slug(pm25)}_pm2_5_alert"


def _text(v: Any) -> str | None:
    return v if isinstance(v, str) and v else None


def fan_obs(st: State | None) -> FanObs:
    """The purifier as the executor sees it (Winix fork: preset_mode carries PlasmaWave, `airflow` the speed,
    `state_source` poll | optimistic, `reports_since_command` None | 0 | 1 | 2; anything else counts as unknown)."""
    if st is None or st.state in _BAD:
        return FanObs(available=False)
    preset, plasma = parse_preset(st.attributes.get("preset_mode"))
    rsc = st.attributes.get("reports_since_command")
    source = st.attributes.get("state_source")
    return FanObs(
        available=True,
        reported_at=getattr(st, "last_reported", None) or st.last_updated,
        on=st.state == STATE_ON,
        preset=preset,
        airflow=st.attributes.get("airflow"),
        plasmawave=plasma,
        source=source if isinstance(source, str) else None,
        rsc=rsc if isinstance(rsc, int) and not isinstance(rsc, bool) else None,
        # the Winix fork's command state machine (2.0.3-bd.7+); an older fork has no such attributes
        cmd_state=_text(st.attributes.get("command_state")),
        cmd_outcome=_text(st.attributes.get("command_outcome")),
        cmd_id=_text(st.attributes.get("command_id")),
        fork_ok="command_state" in st.attributes,
    )


def _float(st: State | None) -> float | None:
    if st is None or st.state in _BAD:
        return None
    try:
        return float(st.state)
    except ValueError:
        return None


def _fresh(st: State | None, now: datetime, max_age_s: float) -> float | None:
    """A numeric reading, or None when unknown or older than max_age_s."""
    v = _float(st)
    return v if v is not None and _age(st, now) <= max_age_s else None


def _int(v: float | None) -> int | None:
    return int(v) if v is not None else None


def _age(st: State | None, now: datetime) -> float:
    if st is None:
        return float("inf")
    seen = getattr(st, "last_reported", None) or st.last_updated
    return (now - seen).total_seconds()


# ---- (de)serialising the pure state for the Store ----
def _enc(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, Speed):
        return int(v)
    return v


def _dec_state(cls, d: dict[str, Any]):
    out = {}
    for f in fields(cls):
        if f.name not in d:
            continue
        v = d[f.name]
        if isinstance(v, str) and "datetime" in str(f.type):  # every timestamp field is typed datetime | None
            v = dt_util.parse_datetime(v)
        if f.name == "speed":
            v = Speed(v)
        out[f.name] = v
    return cls(**out)


def _related(hass: HomeAssistant, conf: RoomConf) -> RoomConf:
    """Fill in the VOC, light and CO₂ sensors from naming conventions when set-up didn't name them:
    sensor.airgradient_<room>_pm2_5 -> ..._voc_index / ..._carbon_dioxide / ..._nox_index; fan.winix_<room> -> sensor.winix_<room>
    _ambient_brightness. Only entities that exist are used."""
    def pick(current: str | None, guess: str) -> str | None:
        if current:
            return current
        return guess if hass.states.get(guess) is not None else None

    base = conf.fan.split(".", 1)[1]
    return RoomConf(
        **{
            **conf.__dict__,
            "voc": pick(conf.voc, conf.pm25.replace("_pm2_5", "_voc_index")),
            "light": pick(conf.light, f"sensor.{base}_ambient_brightness"),
            "co2": pick(conf.co2, conf.pm25.replace("_pm2_5", "_carbon_dioxide")),
            "nox": pick(conf.nox, conf.pm25.replace("_pm2_5", "_nox_index")),
        }
    )


class AirControl:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, cfg: Config = DEFAULT) -> None:
        self.hass = hass
        self.entry = entry
        self.cfg = cfg
        self.mode: str = entry.data.get("mode", "shadow")
        self.outdoor: str | None = entry.data.get("outdoor_pm25")
        self.rooms: dict[str, Room] = {r["fan"]: Room(RoomConf(**r)) for r in entry.data.get("rooms", [])}
        self.monitors: dict[str, Monitor] = {}  # by PM2.5 sensor, in set-up order
        for room in self.rooms.values():
            self.monitors.setdefault(room.conf.pm25, Monitor(room))
        self._monitor_lock = asyncio.Lock()
        # per-room rules (Settings → Air control → Configure). Default: VOC bursts in every room
        self.voc_rooms: set[str] = set(entry.options.get("voc_rooms", list(self.rooms)))
        # VOC bursts start in daylight too (owner, 2026-12-07, issue #37), except in rooms listed here (dark only);
        # the old opt-in list "voc_day_rooms" (daylight too, default none) is ignored
        self.voc_dark_rooms: set[str] = set(entry.options.get("voc_dark_rooms", []))
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"air_control.{entry.entry_id}")
        self._unsubs: list[CALLBACK_TYPE] = []
        self._listeners: list[Callable[[], None]] = []
        started = dt_util.now()
        for room in self.rooms.values():  # the watchdog's sign of life exists from the start (see HEARTBEAT_EVERY)
            room.heartbeat = started
        self.versions: dict[str, str] = {}  # what the last start rows carried (see _version_check)
        self.fork_missing: set[str] = set()  # purifiers whose Winix fork has no command state machine (a repair)
        self.stamped_at: datetime | None = None

    # ---------- lifecycle ----------
    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        saved_at = dt_util.parse_datetime(data.get("saved_at", "")) if data.get("saved_at") else None
        fresh = saved_at is None or dt_util.now() - saved_at > STATE_MAX_AGE
        for fan, d in (data.get("rooms") or {}).items():
            room = self.rooms.get(fan)
            if room is None:
                continue
            try:
                room.alert = _dec_state(AlertState, d.get("alert", {}))  # alert state is kept (no repeat, no lost clear)
                room.samples = [(dt_util.parse_datetime(t), v) for t, v in d.get("samples", [])]
                room.voc_samples = [(dt_util.parse_datetime(t), v) for t, v in d.get("voc_samples", [])]
                room.voc_warm_until = dt_util.parse_datetime(d["voc_warm_until"]) if d.get("voc_warm_until") else None
                if not fresh:
                    room.state = _dec_state(RoomState, d.get("state", {}))
                    room.plan = room.state.speed
            except (TypeError, ValueError, KeyError) as err:  # never let a bad file stop the integration
                _LOGGER.warning("Ignoring saved state for %s: %s", fan, err)
            try:  # the executor's own: kept at any age (holds, the last request, the budget); a bad one drops only it
                if (ex := d.get("exec")) is not None:
                    room.exec = restarted(exec_from_dict(ex.get("state") or {}))
                    room.would_send = ex.get("would_send")
                    room.would_send_at = dt_util.parse_datetime(ex["would_send_at"]) if ex.get("would_send_at") else None
                    room.exec_days = {k: dict(v) for k, v in (ex.get("days") or {}).items()}
                    room.sent_at = dt_util.parse_datetime(ex["sent_at"]) if ex.get("sent_at") else None
                    room.send_error = ex.get("send_error")
                    room.ring = deque((e for e in ex.get("ring") or [] if isinstance(e, dict)), maxlen=RING)
            except (TypeError, ValueError, KeyError, AttributeError) as err:
                room.exec, room.would_send, room.would_send_at, room.exec_days = ExecState(), None, None, {}
                _LOGGER.warning("Ignoring the executor's saved state for %s: %s", fan, err)
        for pm25, d in (data.get("monitors") or {}).items():
            mon = self.monitors.get(pm25)
            if mon is None:
                continue
            try:  # samples and changes are kept: a gap since (Home Assistant was down) clears them on the next sample
                for r in READINGS:
                    mon.samples[r] = [(dt_util.parse_datetime(t), v) for t, v in (d.get("samples") or {}).get(r, [])]
                    if (st := (d.get("states") or {}).get(r)) is not None:
                        mon.states[r] = state_from_dict(st)
                mon.voc_warm_until = dt_util.parse_datetime(d["voc_warm_until"]) if d.get("voc_warm_until") else None
            except (TypeError, ValueError, KeyError) as err:
                _LOGGER.warning("Ignoring saved air changes for %s: %s", pm25, err)

    def _data(self) -> dict[str, Any]:
        return {
            "saved_at": dt_util.now().isoformat(),
            "rooms": {
                fan: {
                    "state": {k: _enc(v) for k, v in asdict(r.state).items()},
                    "alert": {k: _enc(v) for k, v in asdict(r.alert).items()},
                    "samples": [[t.isoformat(), v] for t, v in r.samples],
                    "voc_samples": [[t.isoformat(), v] for t, v in r.voc_samples],
                    "voc_warm_until": r.voc_warm_until.isoformat() if r.voc_warm_until else None,
                    "exec": {
                        "state": exec_to_dict(r.exec),
                        "would_send": r.would_send,
                        "would_send_at": r.would_send_at.isoformat() if r.would_send_at else None,
                        "sent_at": r.sent_at.isoformat() if r.sent_at else None,
                        "send_error": r.send_error,
                        "days": r.exec_days,
                        "ring": list(r.ring)[-RING_KEEP:],
                    },
                }
                for fan, r in self.rooms.items()
            },
            "monitors": {
                pm25: {
                    "samples": {r: [[t.isoformat(), v] for t, v in m.samples[r]] for r in READINGS},
                    "states": {r: state_to_dict(m.states[r]) for r in READINGS},
                    "voc_warm_until": m.voc_warm_until.isoformat() if m.voc_warm_until else None,
                }
                for pm25, m in self.monitors.items()
            },
        }

    @callback
    def start(self) -> None:
        @callback
        def _go(_hass: HomeAssistant | None = None) -> None:
            for r in self.rooms.values():
                r.conf = _related(self.hass, r.conf)
            watched = [e for r in self.rooms.values() for e in self._inputs(r) if e]
            watched += [self.outdoor] if self.outdoor else []
            self._unsubs.append(async_track_state_change_event(self.hass, watched, self._on_change))
            # a purifier's poll that changed nothing fires no state change, only a report: the executor counts those
            fans = [r.conf.fan for r in self.rooms.values()]
            self._unsubs.append(async_track_state_report_event(self.hass, fans, self._on_report))
            # shadow: the legacy writers' cmd rows, so their changes aren't taken for a person's
            logs = [r.conf.log for r in self.rooms.values() if r.conf.log]
            if logs:
                self._unsubs.append(async_track_state_change_event(self.hass, logs, self._on_log))
            for r in self.rooms.values():
                if r.conf.log:
                    self._legacy_row(r, self.hass.states.get(r.conf.log))
            self._unsubs.append(async_track_time_interval(self.hass, self._on_tick, timedelta(seconds=60)))
            self._on_tick(None)
            # which versions are running: a start row in every room's log now, then hourly checks (see RESTAMP)
            self._unsubs.append(async_track_time_interval(self.hass, self._on_hour, VERSION_CHECK))
            self._on_hour(None)

        self._unsubs.append(async_at_started(self.hass, _go))

    @callback
    def stop(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs.clear()
        ir.async_delete_issue(self.hass, "air_control", "winix_fork_required")  # raised again on the next start if needed

    # ---------- triggers ----------
    @staticmethod
    def _inputs(room: Room) -> tuple[str | None, ...]:
        c = room.conf
        return (c.pm25, c.fan, c.voc, c.light, c.co2, mode_entity(c.fan), alert_entity(c.pm25))

    @callback
    def _on_change(self, event: Event) -> None:
        eid = event.data["entity_id"]
        for room in self.rooms.values():
            if eid in self._inputs(room) or eid == self.outdoor:
                self.hass.async_create_task(self._evaluate(room))

    @callback
    def _on_log(self, event: Event) -> None:
        for room in self.rooms.values():
            if event.data["entity_id"] == room.conf.log:
                self._legacy_row(room, event.data.get("new_state"))

    @callback
    def _legacy_row(self, room: Room, st: State | None) -> None:
        if st is not None and (cmd := legacy_from_row(st.state)) is not None and cmd not in room.legacy:
            room.legacy.append(cmd)

    @callback
    def _on_report(self, event: Event) -> None:
        eid = event.data["entity_id"]
        for room in self.rooms.values():
            if eid == room.conf.fan:
                self.hass.async_create_task(self._evaluate(room))

    @callback
    def _on_tick(self, _now: datetime | None) -> None:
        for room in self.rooms.values():
            self.hass.async_create_task(self._evaluate(room))
        self.hass.async_create_task(self._sample_monitors())

    # ---------- which versions are running (start rows) ----------
    @callback
    def _on_hour(self, _now: datetime | None) -> None:
        self.hass.async_create_task(self._version_check())

    async def _version_check(self) -> None:
        """A start row in every room's log after start (the first check), daily (the recorder keeps 10 days) and when
        a version changed (a dashboard resource: no restart needed). Never raises."""
        try:
            versions = await self.read_versions()
            now = dt_util.now()
            if versions != self.versions or self.stamped_at is None or now - self.stamped_at >= RESTAMP:
                row = start_entry(versions, at_ms(now.timestamp()))
                written = True
                for room in self.rooms.values():
                    try:
                        await self._log(room, row, key="start", now=now, dedupe=False)
                    except Exception as err:  # noqa: BLE001 - a missing log helper must not stop the others
                        written = False
                        _LOGGER.warning("Air control: couldn't write the start row for %s: %s", room.conf.name, err)
                if written:  # a failed write is tried again at the next hourly check, not in 24 h (review)
                    self.versions, self.stamped_at = versions, now
        except Exception:  # noqa: BLE001 - versions are a record, never a reason to stop
            _LOGGER.exception("Air control: reading versions failed")

    @callback
    def _check_fork(self, room: Room, fan: FanObs) -> None:
        """The Winix fork's command state machine is required (owner, 2026-12-07; no path for older forks): a purifier
        without its attributes gets a repair, and its room sends nothing while active (executor: `fork_required`)."""
        if not fan.available:
            return
        old = set(self.fork_missing)
        if fan.fork_ok:
            self.fork_missing.discard(room.conf.fan)
        else:
            self.fork_missing.add(room.conf.fan)
        if self.fork_missing == old:
            return
        if self.fork_missing:
            ir.async_create_issue(
                self.hass, "air_control", "winix_fork_required", is_fixable=False, severity=ir.IssueSeverity.ERROR,
                translation_key="winix_fork_required",
                translation_placeholders={"purifiers": ", ".join(sorted(self.fork_missing))},
            )
        else:
            ir.async_delete_issue(self.hass, "air_control", "winix_fork_required")

    async def read_versions(self) -> dict[str, str]:
        """Home Assistant's own version; Air control's and the Winix fork's from their manifests (as loaded: the running
        ones); the dashboard card's and swipe-navigation's from their resources. A part that can't be read is left out."""
        out = {"ha": HA_VERSION}
        for key, domain in (("air_control", "air_control"), ("winix", "winix")):
            try:
                integration = await async_get_integration(self.hass, domain)
                if integration.version:
                    out[key] = str(integration.version)
            except Exception:  # noqa: BLE001 - e.g. Winix not installed
                _LOGGER.debug("Air control: no version for %s", domain)
        out.update(await self._resource_versions())
        return out

    async def _resource_versions(self) -> dict[str, str]:
        """card / swipe from the `?v=…-v<version>` tag of the dashboard's resources. Home Assistant's resource
        collection is internal and loaded lazily (review M6): any failure (missing, renamed, a timeout) leaves them
        out and never affects anything else."""
        out: dict[str, str] = {}
        try:
            async with asyncio.timeout(10):
                resources = getattr(self.hass.data.get("lovelace"), "resources", None)
                if resources is None:
                    return out
                await resources.async_get_info()  # loads a stored collection if nothing has yet (read only)
                items = list(resources.async_items() or [])
            for item in items:
                url = str(item.get("url", "")) if isinstance(item, dict) else ""
                name = url.split("?", 1)[0].rsplit("/", 1)[-1]
                if (m := RESOURCE_VERSION.search(url)) is None:
                    continue
                for key, file in RESOURCES.items():
                    if name.startswith(file):
                        out.setdefault(key, m.group(1))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Air control: dashboard resources not readable; card/swipe versions left out", exc_info=True)
            return {}
        return out

    # ---------- air changes (one sample a minute per monitor) ----------
    async def _sample_monitors(self) -> None:
        async with self._monitor_lock:
            try:
                await self._monitor_step(dt_util.now())
            except Exception:  # noqa: BLE001 - never let it stop the purifier plans
                _LOGGER.exception("Air control: air changes failed")

    async def _monitor_step(self, now: datetime) -> None:
        started: list[tuple[Monitor, Change]] = []
        normal: list[tuple[Monitor, Change]] = []
        for m in self.monitors.values():
            if m.sampled_at and (now - m.sampled_at).total_seconds() < 55:
                continue
            m.sampled_at = now
            for r in READINGS:
                eid = m.entity(r)
                v = _fresh(self.hass.states.get(eid) if eid else None, now, self.cfg.sensor_stale_s)
                if r == "voc":
                    m.samples[r], m.voc_warm_until = add_voc_sample(m.samples[r], now, v, m.voc_warm_until)
                else:
                    m.samples[r] = add_sample(m.samples[r], now, v)
            warming = m.voc_warm_until is not None and now < m.voc_warm_until
            for r in READINGS:
                m.states[r], c = change_step(r, m.samples[r], m.states[r], now, warming)
                if c is not None:
                    started.append((m, c))
                if (d := back_to_normal(m.states[r])) is not None:  # marked first: at most once, even if the write fails
                    m.states[r] = mark_down_logged(m.states[r])
                    normal.append((m, d))
        for m, c in started:  # after every monitor has stepped: changes starting in the same minute see each other
            await self._log(m.room, obs_entry(c, self.also_in(m, c), at_ms(now.timestamp())), key="obs", now=now, dedupe=False)
        for m, c in normal:
            await self._log(m.room, obs_down_entry(c, at_ms(now.timestamp())), key="obs", now=now, dedupe=False)
        self._store.async_delay_save(self._data, 10)
        self._notify()

    def also_in(self, mon: Monitor, c: Change) -> list[str]:
        return also_in(c, [(m.room.conf.name, m.states[c.reading]) for m in self.monitors.values() if m is not mon])

    def changes_of(self, mon: Monitor, now: datetime | None = None) -> list[dict[str, Any]]:
        """The changes shown now at this monitor (the change sensor's `changes` attribute): rises, main reading first,
        then recoveries (a rise that decayed within the last 10 min: from the peak, back down to `now` since the end)."""
        now = now or dt_util.now()
        out = []
        for r in READINGS:
            st = mon.states[r]
            if not st.active or st.change is None:
                continue
            c = st.change
            out.append({
                "reading": r, "dir": "up", "from": rounded(r, c.from_value), "from_at": c.from_at.isoformat(),
                "now": rounded(r, c.now), "peak": rounded(r, c.peak), "peak_at": c.peak_at.isoformat(),
                "also_in": self.also_in(mon, c), "unit": change_unit(r),
            })
        for r in READINGS:
            if (c := recovery(mon.states[r], now)) is None:
                continue
            out.append({
                "reading": r, "dir": "down", "from": rounded(r, c.peak), "now": rounded(r, c.now),
                "since": c.ended_at.isoformat(), "rose_from": rounded(r, c.from_value), "rose_at": c.from_at.isoformat(),
                "unit": change_unit(r),
            })
        return out

    # ---------- one room ----------
    def room_mode(self, room: Room) -> str:
        """The room's mode helper; missing, unknown or unavailable counts as shadow (as for the legacy writers)."""
        st = self.hass.states.get(mode_entity(room.conf.fan))
        return st.state if st is not None and st.state in MODES else SHADOW

    def _sensor_alert(self, room: Room) -> bool | None:
        """The room's PM2.5 alert sensor: High or Very high; None when there is no such sensor."""
        st = self.hass.states.get(alert_entity(room.conf.pm25))
        return None if st is None else st.state in ALERT_ON

    def _observe(self, room: Room, now: datetime, mode: str = SHADOW) -> RoomObs:
        pm = self.hass.states.get(room.conf.pm25)
        fan = self.hass.states.get(room.conf.fan)
        available = fan is not None and fan.state not in _BAD
        on = available and fan.state == STATE_ON
        return RoomObs(
            pm25=_float(pm),
            pm25_age_s=_age(pm, now),
            is_bedroom=room.conf.bedroom,
            fan_available=available,
            fan_on=on,
            fan_off_age_s=(now - fan.last_changed).total_seconds() if available and not on else 0,
            keep_on=mode != ACTIVE,  # active: the executor holds a person's off, rule 0b stays out of it
            # shadow: the plan evolves on its own; the real speed is set by the existing automation. active: the same
            # (the target follows the rules' own speed; only the executor compares with the purifier)
            fan_speed=None,
            voc=_fresh(self.hass.states.get(room.conf.voc) if room.conf.voc else None, now, self.cfg.sensor_stale_s),
            brightness=_fresh(self.hass.states.get(room.conf.light) if room.conf.light else None, now, 3600),
            voc_rule=room.conf.fan in self.voc_rooms,
            voc_dark_only=room.conf.fan in self.voc_dark_rooms,
            voc_base=voc_baseline(room.voc_samples, now),
            voc_warming=room.voc_warm_until is not None and now < room.voc_warm_until,
            co2=_fresh(self.hass.states.get(room.conf.co2) if room.conf.co2 else None, now, self.cfg.sensor_stale_s),
        )

    async def _evaluate(self, room: Room) -> None:
        async with room.lock:
            try:
                await self._step(room)
            except Exception:  # noqa: BLE001 - one room's error must not stop the others
                _LOGGER.exception("Air control: evaluating %s failed", room.conf.name)

    async def _step(self, room: Room) -> None:
        now = dt_util.now()
        # the VOC baseline: one reading a minute (state changes come more often; the 1-minute tick fills quiet spells)
        if not room.voc_samples or (now - room.voc_samples[-1][0]).total_seconds() >= 55:
            voc_now = _fresh(self.hass.states.get(room.conf.voc) if room.conf.voc else None, now, self.cfg.sensor_stale_s)
            room.voc_samples, room.voc_warm_until = update_history(room.voc_samples, now, voc_now, room.voc_warm_until)
        mode = self.room_mode(room)
        obs = self._observe(room, now, mode)

        # readings for the 1-hour mean
        if obs.pm25 is not None and obs.pm25_age_s <= self.cfg.sensor_stale_s:
            room.samples.append((now, obs.pm25))
        room.samples = [(t, v) for t, v in room.samples if now - t <= SAMPLE_WINDOW]
        covered = room.samples and now - room.samples[0][0] >= MIN_COVERAGE
        mean = time_weighted_mean(room.samples, now) if covered else None

        actions, room.alert = evaluate(mean, now, room.alert, PM25_TIERS)
        for action in actions:
            await self._log(room, alert_plan_entry(action, mean, at_ms(now.timestamp())), key=f"alert:{action}", now=now)

        out = self.hass.states.get(self.outdoor) if self.outdoor else None
        # the alert: Air control's own 1-hour mean; in active rooms the room's *_alert sensor (the one that sends the
        # push), which is also `urgent` for the executor in every mode (without that sensor: the own mean)
        sensor_alert = self._sensor_alert(room)
        own_alert = active(room.alert)
        urgent = own_alert if sensor_alert is None else sensor_alert
        snap = Snapshot(
            now=now,
            room=obs,
            outdoor_pm25=_float(out),
            outdoor_age_s=_age(out, now),
            alert_active=urgent if mode == ACTIVE else own_alert,
        )
        decision, room.state = decide(snap, room.state, self.cfg)
        if decision is not None:
            self._record(room, decision, now)

        # the executor: the rules' target vs what the purifier reports. In active rooms a send is decided here (under
        # the room's lock) and carried out by _carry_out, outside it
        act: Action | None = None
        sends = mode == ACTIVE and EXECUTOR_SENDS
        try:
            fan = fan_obs(self.hass.states.get(room.conf.fan))
            self._check_fork(room, fan)
            room.legacy = [c for c in room.legacy if abs(now - c.at) <= LEGACY_KEEP]
            room.exec, act = exec_step(
                room.exec, room.state.speed, urgent, fan, mode, now, legacy=tuple(room.legacy), defer=sends, busy=room.sending,
                night_until=self._night_until(room, now),
            )
            ctx: Context | None = None
            if sends and act.kind == "send" and act.payload is not None:
                # one context per send (M2): the cmd row and winix.set_state carry it, so the row's `cid`, the call and
                # the Winix fork's command trace share one id
                ctx = Context()
                room.sending, room.sending_since = True, now  # cleared by _carry_out, whatever happens there
                # Auto standing in for a speed the budget stopped: its cmd row says why: budget
                code = "budget" if act.reason == "budget" else None
                if act.refused is not None:
                    room.release_for = act.refused  # the note waits for the release call's outcome (review M2)
                self.hass.async_create_background_task(
                    self._carry_out(room, act.payload, urgent, ctx, code), f"air_control send {room.conf.fan}"
                )
            self._exec_record(room, act, now, fan, ctx.id if ctx else None)
            if sends and act.kind == "budget_hit" and act.refused is not None:
                self._note_budget(room, act.refused)
            if sends and act.note:
                self.hass.async_create_task(self._notify_note(room, act.note, urgent, act.until))
        except Exception:  # noqa: BLE001 - never let it stop the plans
            _LOGGER.exception("Air control: the executor failed for %s", room.conf.name)

        # the decision is its own fact (who decided and why), even when an automation carries it out; the card folds
        # it into the command's event row and shows it in the event's details. Written after the executor's step, so an
        # active room's plan that wasn't sent says why (`held`); none in off/fallback rooms (Air control commands nothing)
        if decision is not None and mode not in (OFF, FALLBACK):
            held, until = _held(room, act) if mode == ACTIVE else (None, None)
            entry = plan_entry(decision, at_ms(now.timestamp()), mode=ACTIVE if mode == ACTIVE else SHADOW, held=held, until=until)
            await self._log(room, entry, key=f"{decision.target}:{decision.reason.code}", now=now)
        self._store.async_delay_save(self._data, 10)
        # the step completed (the executor's own errors are caught above and don't stop this; a failed step never
        # gets here): the watchdog's sign of life
        stuck = room.sending and room.sending_since is not None and now - room.sending_since > SEND_STUCK
        if stuck:  # a send hung: no sign of life, so the watchdog takes this room over (and says so)
            _LOGGER.warning("Air control: a send to %s has been in flight since %s", room.conf.name, room.sending_since)
        elif room.heartbeat is None or now - room.heartbeat >= HEARTBEAT_EVERY:
            room.heartbeat = now
        self._notify()  # every evaluation: the plan sensors show the current floor, baseline, warm-up and advice

    @callback
    def _record(self, room: Room, d: Decision, now: datetime) -> None:
        room.plan, room.reason, room.decided_at = d.target, d.reason, now

    def _count(self, room: Room, now: datetime, *keys: str) -> None:
        counts = room.exec_days.setdefault(now.date().isoformat(), {})
        for k in COUNTERS:
            counts.setdefault(k, 0)
        for k in keys:
            counts[k] = counts.get(k, 0) + 1
        for old in sorted(room.exec_days)[:-EXEC_DAYS]:
            del room.exec_days[old]

    @callback
    def _exec_record(self, room: Room, act: Action, now: datetime, fan: FanObs, cid: str | None = None) -> None:
        """What the executor decided: the plan sensor's attributes, the per-day counters and the decision ring (no
        log rows)."""
        room.exec_reason = act.reason
        if act.reason == "satisfied":
            room.budget_noted = None  # the purifier holds the target: a budget incident is over
        keys: list[str] = []

        def count(k: str) -> None:
            keys.append(k)

        if act.kind == "send":
            room.would_send, room.would_send_at = act.payload, now
            count("would_send")
        elif act.kind == "hold_started":
            count("holds")
        if act.kind == "budget_hit" or act.refused is not None:
            count("budget_hits")
        if act.person:
            count("persons")
        if act.legacy:
            count("legacy")
        if act.report:
            count("reports")
        if act.not_applied:
            count("not_applied")
        self._count(room, now, *keys)
        # repeats (the same target, report and outcome as the last decision kept) are skipped, so the ring covers hours
        # (review: every 30 s poll is a report); actions, verdicts and people are always kept
        entry = decision_entry(now, room.state.speed, fan, act, cid)
        same = {k: entry[k] for k in ("target", "report", "action", "reason")}
        if act.kind != "none" or act.not_applied or act.person or same != room.ring_last:
            room.ring.append(entry)
            room.ring_last = same

    async def _carry_out(
        self, room: Room, req: dict[str, Any], urgent: bool, ctx: Context | None = None, code: str | None = None
    ) -> None:
        """An active room's send, outside the room's lock (room.sending is set; later steps wait, they don't stack).
        1. the mode checked; 2. the cmd row appended (no dedupe; if writing it fails, that's logged and the send goes
        ahead: the command matters more than its record, and a broken log helper must not stop every send);
        3. under the room's lock, the last check (still `active`; no person's hold started meanwhile, unless urgent:
        so the watchdog's fallback, a switch to shadow or a new hold always wins), the send recorded (last_request
        only now) and the call started; 4. the result recorded under the lock again. ok: false or an error →
        `send_failed` and its code; the next reports retry. `ctx`: the send's one context (the cmd row's `cid`, the
        call's context); `code`: the cmd row's `why` in place of the rules' reason (budget: the Auto release)."""
        ctx = ctx or Context()
        dropped: str | None = "mode_changed"  # why nothing was sent (a local: exec_reason is only what's shown)
        marked, ok, err = False, False, "error"
        try:
            if self.room_mode(room) == ACTIVE:
                now = dt_util.now()
                try:
                    row = cmd_entry(req, room.reason, at_ms(now.timestamp()), cid=ctx.id, code=code)
                    await self._log(room, row, key="cmd", now=now, dedupe=False, context=ctx)
                except Exception as e:  # noqa: BLE001
                    _LOGGER.warning("Air control: couldn't log the command for %s (sending it anyway): %s", room.conf.name, e)
                call = None
                async with room.lock:
                    now = dt_util.now()
                    held = room.exec.hold_until is not None and room.exec.hold_until > now and "mode" in req and not urgent
                    if self.room_mode(room) != ACTIVE:
                        dropped = "mode_changed"
                    elif held:
                        dropped = "held"
                    else:
                        dropped = None
                        room.exec = mark_sent(room.exec, req, now, urgent=urgent, cid=ctx.id)
                        marked = True
                        # started under the lock: it runs before any step waiting for the lock
                        call = self.hass.async_create_background_task(
                            self._call(room, req, ctx), f"air_control winix.set_state {room.conf.fan}"
                        )
                if call is not None:
                    ok, err = await call
        except Exception:  # noqa: BLE001 - a failed send must not leave the room stuck "sending"
            _LOGGER.exception("Air control: sending to %s failed", room.conf.name)
        finally:
            async with room.lock:
                room.sending, room.sending_since = False, None
                now = dt_util.now()
                if dropped is not None and not marked:
                    room.exec_reason = dropped
                    outcome, why = "dropped", dropped
                else:
                    room.exec = send_done(room.exec, req, ok, now)
                    if ok:
                        room.sent_at, room.send_error = now, None
                        self._count(room, now, "sent")
                        outcome, why = "sent", None
                    else:
                        room.exec_reason, room.send_error = "send_failed", err
                        self._count(room, now, "send_failed")
                        outcome, why = "send_failed", err
                    # the budget's note, after the Auto release's outcome (review M2): "back on Winix Auto" only once a
                    # call returned ok; "can't reach" once its retries are used up
                    if code == "budget" and room.release_for is not None and room.exec.released:
                        if ok or room.exec.release_tries >= RELEASE_TRIES:
                            self._note_budget(room, room.release_for, released=ok)
                room.ring.append({"at": at_ms(now.timestamp()), "action": outcome, "reason": why, "cid": ctx.id})
                self._store.async_delay_save(self._data, 10)
                self._notify()

    async def _call(self, room: Room, req: dict[str, Any], ctx: Context | None = None) -> tuple[bool, str | None]:
        """winix.set_state with the whole target, in the send's context; (ok, error code). Its response: {entity_id:
        {ok, steps, error}}."""
        try:
            resp = await self.hass.services.async_call(
                "winix", "set_state", {"entity_id": room.conf.fan, **req}, blocking=True, return_response=True,
                context=ctx,
            )
        except Exception as err:  # noqa: BLE001 - e.g. the purifier is unavailable (nothing was sent)
            _LOGGER.warning("Air control: winix.set_state for %s failed: %s", room.conf.name, err)
            return False, type(err).__name__
        r = (resp or {}).get(room.conf.fan) or {}
        if r.get("ok"):
            return True, None
        return False, str(r.get("error") or "not_ok")

    def _night_until(self, room: Room, now: datetime) -> datetime | None:
        """A bedroom during the night window: when it ends (a person's turn-down holds until then)."""
        if not room.conf.bedroom or not is_night(now, self.cfg):
            return None
        end = now.replace(hour=self.cfg.night[1].hour, minute=self.cfg.night[1].minute, second=0, microsecond=0)
        return end if end > now else end + timedelta(days=1)

    async def _notify_note(self, room: Room, note: str, urgent: bool, until: datetime | None) -> None:
        """One note (Configure → Notifications), passive; time-sensitive while an alert is on. silent: the purifier
        can't be reached (Air control has stopped sending to it until it reports again); ceiling: the hourly ceiling."""
        target = self.entry.options.get("notify") or ""
        if not target.startswith("notify."):
            return
        if note == "silent":
            msg = (f"Can't reach the {room.conf.name} purifier: it hasn't reported since Air control's commands. "
                   "Air control stops sending to it until it reports again.")
        else:
            msg = (f"Air control has sent the {room.conf.name} purifier {MAX_COMMANDS_PER_HOUR} commands this hour. "
                   "It stops (alerts excepted) until the hour is over.")
        data: dict[str, Any] = {"title": "Air control", "message": msg}
        if target.startswith("notify.mobile_app_"):
            data["data"] = {"push": {"interruption-level": "time-sensitive" if urgent else "passive"}}
        try:
            await self.hass.services.async_call("notify", target.split(".", 1)[1], data, blocking=True)
        except Exception as err:  # noqa: BLE001 - a notification must never affect the purifier
            _LOGGER.warning("Air control: the %s note for %s failed: %s", note, room.conf.name, err)

    @callback
    def _note_budget(self, room: Room, req: dict[str, Any], released: bool | None = None) -> None:
        """One note per budget incident (it ends when the purifier holds the target again)."""
        key = json.dumps(req, sort_keys=True)
        if room.budget_noted != key:
            room.budget_noted = key
            self.hass.async_create_task(self._notify_budget(room, req, released))

    async def _notify_budget(self, room: Room, req: dict[str, Any], released: bool | None = None) -> None:
        """One passive note per budget incident (`req`: the refused request; `released`: True once the Auto release
        call returned ok, False when its retries were used up, None for Auto or PlasmaWave off itself), if a target is
        set in Configure → Notifications; otherwise only the plan sensor shows it."""
        target = self.entry.options.get("notify") or ""
        if not target.startswith("notify."):
            return
        if "mode" in req:
            name = "Auto" if req["mode"] == "auto" else SPEED_NAME[next(s for s in Speed if s and AIRFLOW.get(s) == req["airflow"])]
            what = f"the {room.conf.name} purifier at {name}"
        else:
            name, what = "PlasmaWave off", f"PlasmaWave off on the {room.conf.name} purifier"
        if released is True:
            msg = (f"Air control can't keep {what}: it keeps changing back. It's back on Winix Auto; Air control won't "
                   f"send {name} again for an hour.")
        elif released is False:
            msg = (f"Air control can't keep {what}: it keeps changing back, and couldn't put it back on Winix Auto "
                   f"(Winix {room.send_error or 'error'}). It stops sending {name} for an hour.")
        elif room.send_error:  # the last call failed: say that, not "changing back"
            msg = f"Air control can't reach the {room.conf.name} purifier (Winix {room.send_error}). It stops sending {name} for an hour."
        else:
            msg = f"Air control can't keep {what}: it keeps changing back. It stops trying for an hour."
        data: dict[str, Any] = {"title": "Air control", "message": msg}
        if target.startswith("notify.mobile_app_"):
            data["data"] = {"push": {"interruption-level": "passive"}}
        try:
            await self.hass.services.async_call("notify", target.split(".", 1)[1], data, blocking=True)
        except Exception as err:  # noqa: BLE001 - a notification must never affect the purifier
            _LOGGER.warning("Air control: the budget notification for %s failed: %s", room.conf.name, err)

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    async def _log(
        self, room: Room, entry: str, *, key: str, now: datetime, dedupe: bool = True, context: Context | None = None
    ) -> None:
        """Append one entry to the room's activity log (skipping an identical plan logged moments ago; observations,
        which happen once each, skip that check and leave the plans' memory alone). `context`: the send's, for a cmd
        row (so the row's own state carries the same context as the call)."""
        if not room.conf.log:
            return
        if dedupe:
            if room.last_logged and room.last_logged[0] == key and now - room.last_logged[1] < DEDUPE:
                return
            room.last_logged = (key, now)
        await self.hass.services.async_call(
            "input_text", "set_value", {"entity_id": room.conf.log, "value": entry}, blocking=True, context=context
        )

    # ---------- for entities ----------
    @callback
    def add_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)
