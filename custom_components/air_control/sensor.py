"""One plan sensor per room: what air control would set the purifier to, and why (shadow mode)."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .alerts import PM25_TIERS
from .coordinator import AirControl, Room
from .entries import SPEED_NAME, why

OPTIONS = list(SPEED_NAME.values())


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    coord: AirControl = entry.runtime_data
    add(PlanSensor(coord, room) for room in coord.rooms.values())


class PlanSensor(SensorEntity):
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = OPTIONS
    _attr_icon = "mdi:air-purifier"

    def __init__(self, coord: AirControl, room: Room) -> None:
        self._coord, self._room = coord, room
        self._attr_unique_id = f"{coord.entry.entry_id}_{room.conf.fan}_plan"
        self._attr_name = f"{room.conf.name} air control plan"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._coord.add_listener(self._updated))

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()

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
            "odor_sensor": r.conf.odor,
            "light_sensor": r.conf.light,
            "smell_rule": r.conf.fan in self._coord.smell_rooms,  # the rule is turned on for this room
            "smell_in_dark_room": r.state.odor,  # ... and is active now (automations act on this)
        }
