"""The only module with timing and I/O: observe Home Assistant, call the pure modules, record the outcome.

Shadow mode: the plan evolves on its own (the purifier's real speed is not fed back, since the existing automation
is still in charge) and nothing is sent to a purifier. Each decision updates the room's plan sensor and appends a
"plan" entry to the room's activity log. PM2.5 alerts are evaluated on the rolling 1-hour mean of readings this
integration has collected (persisted across restarts); until it has ~50 minutes of readings it does not evaluate them.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta
from typing import Any, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .alerts import PM25_TIERS, AlertState, active, evaluate
from .floors import baseline as voc_baseline, update_history
from .entries import alert_plan_entry, plan_entry
from .levels import DEFAULT, Config
from .model import Decision, Reason, RoomObs, RoomState, Snapshot, Speed
from .rules import decide
from .stats import time_weighted_mean

_LOGGER = logging.getLogger(__name__)
STORE_VERSION = 1
SAMPLE_WINDOW = timedelta(minutes=65)
MIN_COVERAGE = timedelta(minutes=50)
STATE_MAX_AGE = timedelta(minutes=30)  # older remembered timers are rebuilt from observation
DEDUPE = timedelta(minutes=10)  # don't log the same plan again within this time
_BAD = (STATE_UNAVAILABLE, STATE_UNKNOWN)


@dataclass
class RoomConf:
    name: str
    fan: str
    pm25: str
    log: str | None = None
    bedroom: bool = False
    # smell-in-a-dark-room inputs; when not set, found by naming convention (see _related)
    voc: str | None = None
    odor: str | None = None
    light: str | None = None
    co2: str | None = None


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
    """Fill in the VOC, odor and light sensors from naming conventions when set-up didn't name them:
    sensor.airgradient_<room>_pm2_5 -> ..._voc_index; fan.winix_<room> -> sensor.winix_<room>_air_quality /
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
            "odor": pick(conf.odor, f"sensor.{base}_air_quality"),
            "light": pick(conf.light, f"sensor.{base}_ambient_brightness"),
            "co2": pick(conf.co2, conf.pm25.replace("_pm2_5", "_carbon_dioxide")),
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
        # per-room rules (Settings → Air control → Configure). Defaults: VOC bursts everywhere; smell in a dark room
        # outside bedrooms
        self.smell_rooms: set[str] = set(entry.options.get("smell_rooms", [f for f, r in self.rooms.items() if not r.conf.bedroom]))
        self.voc_rooms: set[str] = set(entry.options.get("voc_rooms", list(self.rooms)))
        # VOC bursts start only in the dark, except in rooms listed here (daylight too)
        self.voc_day_rooms: set[str] = set(entry.options.get("voc_day_rooms", []))
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"air_control.{entry.entry_id}")
        self._unsubs: list[CALLBACK_TYPE] = []
        self._listeners: list[Callable[[], None]] = []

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
            except (TypeError, ValueError) as err:  # never let a bad file stop the integration
                _LOGGER.warning("Ignoring saved state for %s: %s", fan, err)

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
                }
                for fan, r in self.rooms.items()
            },
        }

    @callback
    def start(self) -> None:
        @callback
        def _go(_hass: HomeAssistant | None = None) -> None:
            for r in self.rooms.values():
                r.conf = _related(self.hass, r.conf)
            watched = [e for r in self.rooms.values() for e in (r.conf.pm25, r.conf.fan, r.conf.voc, r.conf.odor, r.conf.light, r.conf.co2) if e]
            watched += [self.outdoor] if self.outdoor else []
            self._unsubs.append(async_track_state_change_event(self.hass, watched, self._on_change))
            self._unsubs.append(async_track_time_interval(self.hass, self._on_tick, timedelta(seconds=60)))
            self._on_tick(None)

        self._unsubs.append(async_at_started(self.hass, _go))

    @callback
    def stop(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs.clear()

    # ---------- triggers ----------
    @callback
    def _on_change(self, event: Event) -> None:
        eid = event.data["entity_id"]
        for room in self.rooms.values():
            if eid in (room.conf.pm25, room.conf.fan, room.conf.voc, room.conf.odor, room.conf.light) or eid == self.outdoor:
                self.hass.async_create_task(self._evaluate(room))

    @callback
    def _on_tick(self, _now: datetime | None) -> None:
        for room in self.rooms.values():
            self.hass.async_create_task(self._evaluate(room))

    # ---------- one room ----------
    def _observe(self, room: Room, now: datetime) -> RoomObs:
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
            fan_speed=None,  # shadow: the plan evolves on its own; the real speed is set by the existing automation
            voc=_fresh(self.hass.states.get(room.conf.voc) if room.conf.voc else None, now, self.cfg.sensor_stale_s),
            odor=_int(_fresh(self.hass.states.get(room.conf.odor) if room.conf.odor else None, now, self.cfg.sensor_stale_s)),
            brightness=_fresh(self.hass.states.get(room.conf.light) if room.conf.light else None, now, 3600),
            smell_rule=room.conf.fan in self.smell_rooms,
            voc_rule=room.conf.fan in self.voc_rooms,
            voc_dark_only=room.conf.fan not in self.voc_day_rooms,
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
        obs = self._observe(room, now)

        # readings for the 1-hour mean
        if obs.pm25 is not None and obs.pm25_age_s <= self.cfg.sensor_stale_s:
            room.samples.append((now, obs.pm25))
        room.samples = [(t, v) for t, v in room.samples if now - t <= SAMPLE_WINDOW]
        covered = room.samples and now - room.samples[0][0] >= MIN_COVERAGE
        mean = time_weighted_mean(room.samples, now) if covered else None

        actions, room.alert = evaluate(mean, now, room.alert, PM25_TIERS)
        for action in actions:
            await self._log(room, alert_plan_entry(action, mean, int(now.timestamp())), key=f"alert:{action}", now=now)

        out = self.hass.states.get(self.outdoor) if self.outdoor else None
        snap = Snapshot(
            now=now,
            room=obs,
            outdoor_pm25=_float(out),
            outdoor_age_s=_age(out, now),
            alert_active=active(room.alert),
        )
        decision, room.state = decide(snap, room.state, self.cfg)
        if decision is not None:
            self._record(room, decision, now)
            await self._log(room, plan_entry(decision, int(now.timestamp())), key=f"{decision.target}:{decision.reason.code}", now=now)
        self._store.async_delay_save(self._data, 10)

    @callback
    def _record(self, room: Room, d: Decision, now: datetime) -> None:
        room.plan, room.reason, room.decided_at = d.target, d.reason, now
        for cb in list(self._listeners):
            cb()

    async def _log(self, room: Room, entry: str, *, key: str, now: datetime) -> None:
        """Append one entry to the room's activity log (skipping an identical plan logged moments ago)."""
        if not room.conf.log:
            return
        if room.last_logged and room.last_logged[0] == key and now - room.last_logged[1] < DEDUPE:
            return
        room.last_logged = (key, now)
        await self.hass.services.async_call("input_text", "set_value", {"entity_id": room.conf.log, "value": entry}, blocking=True)

    # ---------- for entities ----------
    @callback
    def add_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)
