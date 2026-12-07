"""Configure → Add a purifier: a room joins later without re-adding Air control (Home Assistant's test harness)."""

from __future__ import annotations

import pytest
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

DOMAIN = "air_control"
LR = {"name": "Living Room", "fan": "fan.winix_living_room", "pm25": "sensor.airgradient_living_room_pm2_5", "log": "input_text.winix_living_room_log", "bedroom": False}


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    yield


def _entry(hass, options=None):
    e = MockConfigEntry(domain=DOMAIN, title="Air control", data={"bedrooms": [], "outdoor_pm25": None, "mode": "shadow", "rooms": [LR]}, options=options or {})
    e.add_to_hass(hass)
    return e


def _kitchen_fan(hass):
    """A purifier in the Kitchen area, like the Winix integration makes it."""
    area = ar.async_get(hass).async_create("Kitchen")
    cfg = MockConfigEntry(domain="winix")
    cfg.add_to_hass(hass)
    dev = dr.async_get(hass).async_get_or_create(config_entry_id=cfg.entry_id, identifiers={("winix", "k")}, name="Winix Kitchen")
    dr.async_get(hass).async_update_device(dev.id, area_id=area.id)
    er.async_get(hass).async_get_or_create("fan", "winix", "k", device_id=dev.id, suggested_object_id="winix_kitchen")
    hass.states.async_set("fan.winix_kitchen", "on", {"friendly_name": "Winix Kitchen"})


async def _to_add_room(hass, entry, bedroom=False):
    r = await hass.config_entries.options.async_init(entry.entry_id)
    assert r["type"] is FlowResultType.MENU and r["menu_options"] == ["rules", "add_purifier", "notifications"]
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "add_purifier"})
    assert r["step_id"] == "add_purifier"
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"purifier": "fan.winix_kitchen", "bedroom": bedroom})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "add_room"
    return r


async def test_add_purifier_appends_room_and_keeps_the_others(hass):
    _kitchen_fan(hass)
    entry = _entry(hass)
    r = await _to_add_room(hass, entry)
    name_default = next(k.default() for k in r["data_schema"].schema if k == "name")
    assert name_default == "Kitchen"  # the area's name, not "Winix Kitchen"
    r = await hass.config_entries.options.async_configure(
        r["flow_id"], {"name": "Kitchen", "pm25": "sensor.airgradient_living_room_pm2_5", "log": "input_text.winix_kitchen_log"}
    )
    assert r["type"] is FlowResultType.CREATE_ENTRY
    rooms = entry.data["rooms"]
    assert rooms[0] == LR
    assert rooms[1] == {"name": "Kitchen", "fan": "fan.winix_kitchen", "pm25": "sensor.airgradient_living_room_pm2_5", "log": "input_text.winix_kitchen_log", "bedroom": False}
    assert entry.data["bedrooms"] == [] and entry.data["mode"] == "shadow"
    assert entry.options == {}  # no explicit rule list: every room uses VOC burst (the default)


async def test_add_purifier_joins_an_explicit_voc_list_and_keeps_other_options(hass):
    _kitchen_fan(hass)
    entry = _entry(hass, {"voc_rooms": ["fan.winix_living_room"], "voc_dark_rooms": ["fan.winix_living_room"]})
    r = await _to_add_room(hass, entry, bedroom=True)
    await hass.config_entries.options.async_configure(r["flow_id"], {"name": "Kitchen", "pm25": "sensor.airgradient_living_room_pm2_5"})
    assert entry.options == {"voc_rooms": ["fan.winix_living_room", "fan.winix_kitchen"], "voc_dark_rooms": ["fan.winix_living_room"]}
    assert entry.data["bedrooms"] == ["fan.winix_kitchen"] and entry.data["rooms"][1]["bedroom"] is True


async def test_add_purifier_rejects_one_already_added(hass):
    entry = _entry(hass)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "add_purifier"})
    with pytest.raises(InvalidData):  # the selector doesn't offer purifiers already in Air control
        await hass.config_entries.options.async_configure(r["flow_id"], {"purifier": "fan.winix_living_room"})
    assert len(entry.data["rooms"]) == 1


async def test_rules_step_keeps_working(hass):
    entry = _entry(hass)
    r = await hass.config_entries.options.async_init(entry.entry_id)
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "rules"})
    assert r["step_id"] == "rules"
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"voc_rooms": [], "voc_dark_rooms": []})
    assert entry.options == {"voc_rooms": [], "voc_dark_rooms": []}


async def test_notifications_pick_a_notify_action_or_none(hass):
    hass.services.async_register("notify", "mobile_app_phone", lambda call: None)
    entry = _entry(hass, options={"voc_rooms": [LR["fan"]]})

    async def pick(value: str):
        r = await hass.config_entries.options.async_init(entry.entry_id)
        r = await hass.config_entries.options.async_configure(r["flow_id"], {"next_step_id": "notifications"})
        assert r["step_id"] == "notifications"
        values = [o["value"] for o in r["data_schema"].schema["notify"].config["options"]]
        assert values[0] == "none" and "notify.mobile_app_phone" in values
        return await hass.config_entries.options.async_configure(r["flow_id"], {"notify": value})

    r = await pick("notify.mobile_app_phone")
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {"voc_rooms": [LR["fan"]], "notify": "notify.mobile_app_phone"}  # other options kept
    await pick("none")
    assert entry.options["notify"] == ""  # none: only the plan sensor shows it
