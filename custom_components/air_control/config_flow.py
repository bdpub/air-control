"""Set-up in the UI: pick the purifiers, then confirm each room's PM2.5 sensor and activity-log helper.
Configure (options): per-room rules, or add a purifier later (same room questions; learned state is kept)."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.selector import (
    BooleanSelector, EntitySelector, EntitySelectorConfig, SelectOptionDict, SelectSelector, SelectSelectorConfig,
    SelectSelectorMode, TextSelector,
)

from . import DOMAIN

NO_NOTIFY = "none"


def _area(hass, entity_id: str) -> str | None:
    ent = er.async_get(hass).async_get(entity_id)
    if ent is None:
        return None
    if ent.area_id:
        return ent.area_id
    dev = dr.async_get(hass).async_get(ent.device_id) if ent.device_id else None
    return dev.area_id if dev else None


def _suggest_name(hass, fan: str) -> str:
    """The purifier's area name ("Kitchen"), else its friendly name."""
    area = _area(hass, fan)
    a = ar.async_get(hass).async_get_area(area) if area else None
    if a:
        return a.name
    st = hass.states.get(fan)
    return (st.attributes.get("friendly_name") if st else None) or fan


def _room_schema(hass, fan: str) -> vol.Schema:
    pm = _suggest_pm25(hass, fan)
    return vol.Schema(
        {
            vol.Required("name", default=_suggest_name(hass, fan)): TextSelector(),
            (vol.Required("pm25", default=pm) if pm else vol.Required("pm25")): EntitySelector(
                EntitySelectorConfig(domain="sensor", device_class="pm25")
            ),
            vol.Optional("log"): EntitySelector(EntitySelectorConfig(domain="input_text")),
        }
    )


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

        return self.async_show_form(
            step_id="room", data_schema=_room_schema(self.hass, fan), description_placeholders={"purifier": _suggest_name(self.hass, fan)}
        )


class AirControlOptionsFlow(OptionsFlow):
    """Configure: the per-room rules, or add a purifier (its room joins with the same questions as at set-up)."""

    def __init__(self) -> None:
        self._fan: str = ""
        self._bedroom: bool = False

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["rules", "add_purifier", "notifications"])

    async def async_step_notifications(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Where Air control's own notes go (today: one when a purifier keeps changing back and it stops trying for
        an hour). A notify action, or none (the plan sensor still shows it)."""
        if user_input is not None:
            pick = user_input.get("notify", NO_NOTIFY)
            return self.async_create_entry(data={**self.config_entry.options, "notify": "" if pick == NO_NOTIFY else pick})
        # notify.send_message needs notify entities as targets (it fails quietly without them): not offered
        targets = sorted(f"notify.{s}" for s in self.hass.services.async_services_for_domain("notify") if s != "send_message")
        current = self.config_entry.options.get("notify") or NO_NOTIFY
        options = [SelectOptionDict(value=NO_NOTIFY, label="None (only the plan sensor shows it)")]
        options += [SelectOptionDict(value=t, label=t) for t in targets]
        if current != NO_NOTIFY and current not in targets:  # keep a target that isn't registered right now
            options.append(SelectOptionDict(value=current, label=current))
        schema = vol.Schema({
            vol.Required("notify", default=current): SelectSelector(SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)),
        })
        return self.async_show_form(step_id="notifications", data_schema=schema)

    async def async_step_rules(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Which rooms use "VOC burst" (Medium, at most 45 min), and which start it only in the dark (owner, 2026-12-07,
        issue #37: daylight too is the default now; the old "daylight too" list, voc_day_rooms, is dropped)."""
        rooms = self.config_entry.data.get("rooms", [])
        fans = [r["fan"] for r in rooms]
        if user_input is not None:
            pick = lambda k: [f for f in user_input.get(k, []) if f in fans]  # noqa: E731
            kept = {k: v for k, v in self.config_entry.options.items() if k != "voc_day_rooms"}
            return self.async_create_entry(data={**kept, "voc_rooms": pick("voc_rooms"), "voc_dark_rooms": pick("voc_dark_rooms")})
        opts = self.config_entry.options
        voc = opts.get("voc_rooms", fans)
        sel = EntitySelector(EntitySelectorConfig(domain="fan", multiple=True, include_entities=fans))
        dark = opts.get("voc_dark_rooms", [])
        schema = vol.Schema(
            {
                vol.Optional("voc_rooms", default=voc): sel,
                vol.Optional("voc_dark_rooms", default=dark): sel,
            }
        )
        return self.async_show_form(step_id="rules", data_schema=schema)

    async def async_step_add_purifier(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        have = [r["fan"] for r in self.config_entry.data.get("rooms", [])]  # not offered (the selector excludes them)
        if user_input is not None:
            self._fan, self._bedroom = user_input["purifier"], bool(user_input.get("bedroom", False))
            return await self.async_step_add_room()
        schema = vol.Schema(
            {
                vol.Required("purifier"): EntitySelector(EntitySelectorConfig(domain="fan", exclude_entities=have)),
                vol.Optional("bedroom", default=False): BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="add_purifier", data_schema=schema)

    async def async_step_add_room(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry, fan = self.config_entry, self._fan
        if user_input is not None:
            room = {"name": user_input["name"], "fan": fan, "pm25": user_input["pm25"], "log": user_input.get("log"), "bedroom": self._bedroom}
            data = {**entry.data, "rooms": [*entry.data.get("rooms", []), room]}
            if self._bedroom:
                data["bedrooms"] = [*entry.data.get("bedrooms", []), fan]
            opts = dict(entry.options)
            if "voc_rooms" in opts:  # rooms use VOC burst by default, as at set-up; untick it under per-room rules
                opts["voc_rooms"] = [*opts["voc_rooms"], fan]
            # one update (data and options together), so Air control reloads once with the new room
            self.hass.config_entries.async_update_entry(entry, data=data, options=opts)
            return self.async_create_entry(data=opts)
        return self.async_show_form(
            step_id="add_room", data_schema=_room_schema(self.hass, fan), description_placeholders={"purifier": _suggest_name(self.hass, fan)}
        )
