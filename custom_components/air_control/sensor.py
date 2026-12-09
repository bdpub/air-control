"""One plan sensor per room: what air control would set the purifier to, and why (shadow), or sets it to (active). One air change sensor
per monitor: what has just risen there (changes.py)."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .alerts import PM25_TIERS
from .changes import NONE, READINGS, main_reading
from .coordinator import AirControl, Monitor, Room
from homeassistant.util import dt as dt_util

from .entries import SPEED_NAME, why
from .floors import baseline
from .model import Speed
from .rules import advice_of


def _base(r: Room) -> float:
    return baseline(r.voc_samples, dt_util.now()) or 0

OPTIONS = list(SPEED_NAME.values())


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    coord: AirControl = entry.runtime_data
    add(PlanSensor(coord, room) for room in coord.rooms.values())
    add(ChangeSensor(coord, mon) for mon in coord.monitors.values())


class PlanSensor(SensorEntity):
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = OPTIONS
    _attr_icon = "mdi:air-purifier"
    # the baseline moves every minute; keep it out of the recorder (it's for the live view and the log entries)
    # heartbeat: the watchdog's sign of life, also kept out of the stored attributes
    _unrecorded_attributes = frozenset({"voc_base", "voc_warming", "heartbeat"})

    def __init__(self, coord: AirControl, room: Room) -> None:
        self._coord, self._room = coord, room
        self._attr_unique_id = f"{coord.entry.entry_id}_{room.conf.fan}_plan"
        self._attr_name = f"{room.conf.name} air control plan"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._coord.add_listener(self._updated))

    @callback
    def _updated(self) -> None:
        # called after every evaluation; HA only records a new state when something shown actually changed
        self.async_write_ha_state()

    def _floor(self) -> str:
        st = self._room.state
        if st.voc_on or (st.speed == Speed.MEDIUM and st.entered_for == "voc"):  # incl. the hold before stepping down
            return "voc_burst"
        return ""

    @property
    def native_value(self) -> str:
        return SPEED_NAME[self._room.plan]

    @property
    def extra_state_attributes(self) -> dict:
        r = self._room
        level = r.alert.level
        return {
            "mode": self._coord.mode,
            "why": why(r.reason) if r.reason else None,
            "reason": r.reason.code if r.reason else None,
            "source": r.reason.limit.source if r.reason and r.reason.limit else None,
            "decided_at": r.decided_at.isoformat() if r.decided_at else None,
            "alert": PM25_TIERS[level - 1].name if level else None,
            # what it watches (set in the integration's set-up)
            "purifier": r.conf.fan,
            "pm25_sensor": r.conf.pm25,
            "bedroom": r.conf.bedroom,
            "activity_log": r.conf.log,
            "outdoor_pm25": self._coord.outdoor,
            "voc_sensor": r.conf.voc,
            "light_sensor": r.conf.light,
            # the floor (floors.py): automations act on `floor` ("medium" while a VOC burst holds this room at Medium,
            # including the step-down hold; None otherwise), `floor_reason` while on, `floor_end` after
            # (voc_clear | voc_vent), `voc_base` for the log, and `advice`
            "floor": "medium" if self._floor() else None,
            "floor_reason": self._floor() or None,
            "floor_end": r.state.floor_end or None,
            "voc_rule": r.conf.fan in self._coord.voc_rooms,
            "voc_dark_only": r.conf.fan in self._coord.voc_dark_rooms,
            # a bedroom at night (dark by its light sensor, or 22:00-07:00 without a reading): only PM2.5 rules and alerts
            # send there (owner, 2026-12-08); the legacy automation reads it too
            "quiet": self._coord._bedroom_night(r, dt_util.now()),
            "voc_base": round(r.voc_samples and _base(r) or 0) or None,
            "voc_warming": bool(r.voc_warm_until and r.voc_warm_until > dt_util.now()),
            "advice": advice_of(r.state) or None,
            "co2_sensor": r.conf.co2,
            # the executor (executor.py): the last request it decided ({on?, mode, airflow?, plasmawave} as for
            # winix.set_state, or None; in shadow it would have sent it) and when, a person's hold, the last step's reason
            # code; in active rooms also the last call that returned ok and the last call's error code (until one works)
            "would_send": r.would_send,
            "would_send_at": r.would_send_at.isoformat() if r.would_send_at else None,
            "hold_until": r.exec.hold_until.isoformat() if r.exec.hold_until else None,
            "exec_reason": r.exec_reason,
            "sent_at": r.sent_at.isoformat() if r.sent_at else None,
            "send_error": r.send_error,
            # the end of the last completed step (seeded at start), at most ~2 min old while Air control is healthy
            # (the watchdog automation takes an `active` room over at 10 min)
            "heartbeat": r.heartbeat.isoformat() if r.heartbeat else None,
        }


class ChangeSensor(SensorEntity):
    """sensor.<monitor>_air_change: `none`, or the main reading that has just risen (pm25 > co2 > nox > voc); the
    `changes` attribute has each one as data (from, since, now, peak, other rooms); the card words them. Recorded."""

    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [NONE, *READINGS]
    _attr_icon = "mdi:chart-line-variant"

    def __init__(self, coord: AirControl, mon: Monitor) -> None:
        self._coord, self._mon = coord, mon
        self._attr_unique_id = f"{coord.entry.entry_id}_{mon.pm25}_air_change"
        self._attr_name = f"{mon.room.conf.name} air change"
        self.entity_id = f"sensor.{mon.slug}_air_change"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._coord.add_listener(self._updated))

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> str:
        return main_reading(self._mon.states)

    @property
    def extra_state_attributes(self) -> dict:
        return {"changes": self._coord.changes_of(self._mon), "room": self._mon.room.conf.name, "monitor": self._mon.pm25}
