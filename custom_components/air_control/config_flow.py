"""Set-up in the UI: pick the purifiers, then confirm each room's PM2.5 sensor and activity-log helper."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.selector import EntitySelector, EntitySelectorConfig, TextSelector

from . import DOMAIN


def _area(hass, entity_id: str) -> str | None:
    ent = er.async_get(hass).async_get(entity_id)
    if ent is None:
        return None
    if ent.area_id:
        return ent.area_id
    dev = dr.async_get(hass).async_get(ent.device_id) if ent.device_id else None
    return dev.area_id if dev else None


def _suggest_pm25(hass, fan: str) -> str | None:
    """A PM2.5 sensor in the purifier's area, if there is exactly one obvious choice."""
    area = _area(hass, fan)
    if not area:
        return None
    for st in hass.states.async_all("sensor"):
        if st.attributes.get("device_class") == "pm25" and _area(hass, st.entity_id) == area:
            return st.entity_id
    return None


class AirControlConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return AirControlOptionsFlow()

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._pending: list[str] = []
        self._rooms: list[dict[str, Any]] = []

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        if user_input is not None:
            self._data = {
                "bedrooms": list(user_input.get("bedrooms", [])),
                "outdoor_pm25": user_input.get("outdoor_pm25"),
                "mode": "shadow",
            }
            self._pending = list(user_input["purifiers"])
            return await self.async_step_room()
        schema = vol.Schema(
            {
                vol.Required("purifiers"): EntitySelector(EntitySelectorConfig(domain="fan", multiple=True)),
                vol.Optional("bedrooms", default=[]): EntitySelector(EntitySelectorConfig(domain="fan", multiple=True)),
                vol.Optional("outdoor_pm25"): EntitySelector(EntitySelectorConfig(domain="sensor", device_class="pm25")),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_room(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        fan = self._pending[0]
        if user_input is not None:
            self._rooms.append(
                {
                    "name": user_input["name"],
                    "fan": fan,
                    "pm25": user_input["pm25"],
                    "log": user_input.get("log"),
                    "bedroom": fan in self._data["bedrooms"],
                }
            )
            self._pending.pop(0)
            if self._pending:
                return await self.async_step_room()
            return self.async_create_entry(title="Air control", data={**self._data, "rooms": self._rooms})

        st = self.hass.states.get(fan)
        name = (st.attributes.get("friendly_name") if st else None) or fan
        pm = _suggest_pm25(self.hass, fan)
        schema = vol.Schema(
            {
                vol.Required("name", default=name): TextSelector(),
                (vol.Required("pm25", default=pm) if pm else vol.Required("pm25")): EntitySelector(
                    EntitySelectorConfig(domain="sensor", device_class="pm25")
                ),
                vol.Optional("log"): EntitySelector(EntitySelectorConfig(domain="input_text")),
            }
        )
        return self.async_show_form(step_id="room", data_schema=schema, description_placeholders={"purifier": name})


class AirControlOptionsFlow(OptionsFlow):
    """Per-room rules: which rooms use "VOC burst" and "smell in a dark room" (both: Medium, at most 45 min)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        rooms = self.config_entry.data.get("rooms", [])
        fans = [r["fan"] for r in rooms]
        if user_input is not None:
            pick = lambda k: [f for f in user_input.get(k, []) if f in fans]  # noqa: E731
            return self.async_create_entry(data={"voc_rooms": pick("voc_rooms"), "voc_day_rooms": pick("voc_day_rooms"), "smell_rooms": pick("smell_rooms")})
        opts = self.config_entry.options
        voc = opts.get("voc_rooms", fans)
        smell = opts.get("smell_rooms", [r["fan"] for r in rooms if not r.get("bedroom")])
        sel = EntitySelector(EntitySelectorConfig(domain="fan", multiple=True, include_entities=fans))
        day = opts.get("voc_day_rooms", [])
        schema = vol.Schema(
            {
                vol.Optional("voc_rooms", default=voc): sel,
                vol.Optional("voc_day_rooms", default=day): sel,
                vol.Optional("smell_rooms", default=smell): sel,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
