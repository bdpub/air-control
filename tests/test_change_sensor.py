"""The air change sensor and its "obs" log entry, in Home Assistant's test harness: one sensor per monitor (a room
sharing another room's monitor gets none), the state and attributes, the entry written once (also across a reload),
and the "down" entry when it returns to normal (once; none when it is still high at the 60-min cap)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed, async_mock_service

import custom_components.air_control  # noqa: F401 - this repo's custom_components, not the test package's (run alone)
from homeassistant.util import dt as dt_util

DOMAIN = "air_control"
LR = {"name": "Living Room", "fan": "fan.winix_living_room", "pm25": "sensor.airgradient_living_room_pm2_5", "log": "input_text.winix_living_room_log", "bedroom": False}
KITCHEN = {"name": "Kitchen", "fan": "fan.winix_kitchen", "pm25": "sensor.airgradient_living_room_pm2_5", "log": "input_text.winix_kitchen_log", "bedroom": False}
BED = {"name": "Bedroom", "fan": "fan.winix_bedroom", "pm25": "sensor.airgradient_bedroom_pm2_5", "log": "input_text.winix_bedroom_log", "bedroom": True}


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    yield


def _air(hass, monitor: str, pm25: float, voc: float = 100, co2: float = 500, nox: float = 1) -> None:
    for key, v in (("pm2_5", pm25), ("voc_index", voc), ("carbon_dioxide", co2), ("nox_index", nox)):
        hass.states.async_set(f"sensor.airgradient_{monitor}_{key}", str(v))


async def _minutes(hass, freezer, n: int, lr_pm25: float) -> None:
    for _ in range(n):
        _air(hass, "living_room", lr_pm25)
        _air(hass, "bedroom", 2)
        freezer.tick(60)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


def _obs(calls) -> list[dict]:
    rows = [(c.data["entity_id"], json.loads(c.data["value"])) for c in calls]
    return [{"log": log, **e} for log, e in rows if e["t"] == "obs"]


async def test_change_sensor_and_one_obs_entry(hass, freezer):
    freezer.move_to("2026-12-04T18:00:00+00:00")
    calls = async_mock_service(hass, "input_text", "set_value")
    for fan in ("fan.winix_living_room", "fan.winix_kitchen", "fan.winix_bedroom"):
        hass.states.async_set(fan, "on")
    _air(hass, "living_room", 2)
    _air(hass, "bedroom", 2)
    entry = MockConfigEntry(domain=DOMAIN, title="Air control", data={"bedrooms": [BED["fan"]], "outdoor_pm25": None, "mode": "shadow", "rooms": [LR, KITCHEN, BED]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # one sensor per monitor, named after the first room using it; Kitchen shares the Living Room monitor
    assert hass.states.get("sensor.living_room_air_change").state == "none"
    assert hass.states.get("sensor.bedroom_air_change").state == "none"
    assert hass.states.get("sensor.kitchen_air_change") is None

    await _minutes(hass, freezer, 50, 2)  # past the VOC warm-up (45 min) with a full window
    assert _obs(calls) == []
    await _minutes(hass, freezer, 6, 30)  # PM2.5 2 -> 30

    st = hass.states.get("sensor.living_room_air_change")
    assert st.state == "pm25"
    assert st.attributes["room"] == "Living Room" and st.attributes["monitor"] == LR["pm25"]
    (c,) = st.attributes["changes"]
    assert {k: c[k] for k in ("reading", "dir", "from", "now", "peak", "also_in", "unit")} == {
        "reading": "pm25", "dir": "up", "from": 2, "now": 30, "peak": 30, "also_in": [], "unit": "µg/m³"}
    assert c["from_at"] < c["peak_at"]
    assert hass.states.get("sensor.bedroom_air_change").state == "none"

    (row,) = _obs(calls)  # once, in the monitor room's log (not Kitchen's), not held back by the plans' dedupe
    assert row["log"] == LR["log"]
    assert {k: row[k] for k in ("what", "dir", "from", "to")} == {"what": "pm25", "dir": "up", "from": 2, "to": 30}
    assert "also" not in row and row["since"] < row["at"]

    # still once while it lasts, and after a reload mid-change (the change is remembered)
    await _minutes(hass, freezer, 2, 30)
    await _reload(hass, entry)
    await _minutes(hass, freezer, 5, 30)
    assert len(_obs(calls)) == 1
    assert hass.states.get("sensor.living_room_air_change").state == "pm25"

    # back to normal: one "down" entry, from the peak to now, since the rise's `from`; not again after a reload
    await _minutes(hass, freezer, 4, 2)
    assert hass.states.get("sensor.living_room_air_change").state == "none"
    up, down = _obs(calls)
    assert down["log"] == LR["log"]
    assert {k: down[k] for k in ("what", "dir", "from", "to", "since")} == {"what": "pm25", "dir": "down", "from": 30, "to": 2, "since": up["since"]}
    assert "also" not in down and down["at"] > up["at"]
    # the sensor closes the loop: a recovery entry for 10 min after the end (the state stays none: nothing is rising)
    (rec,) = hass.states.get("sensor.living_room_air_change").attributes["changes"]
    assert {k: rec[k] for k in ("reading", "dir", "from", "now", "rose_from", "unit")} == {
        "reading": "pm25", "dir": "down", "from": 30, "now": 2, "rose_from": 2, "unit": "µg/m³"}
    ended = datetime.fromisoformat(rec["since"])
    assert int(ended.timestamp()) == down["at"] and int(datetime.fromisoformat(rec["rose_at"]).timestamp()) == up["since"]
    await _reload(hass, entry)  # a restart within the 10 min keeps it
    await _minutes(hass, freezer, 5, 2)
    assert len(_obs(calls)) == 2
    assert dt_util.utcnow() - ended < timedelta(minutes=10)
    assert [c["dir"] for c in hass.states.get("sensor.living_room_air_change").attributes["changes"]] == ["down"]
    while dt_util.utcnow() - ended < timedelta(minutes=10):
        await _minutes(hass, freezer, 1, 2)
    st = hass.states.get("sensor.living_room_air_change")
    assert st.state == "none" and st.attributes["changes"] == []


async def test_still_high_at_sixty_minutes_writes_no_down_entry(hass, freezer):
    freezer.move_to("2026-12-04T18:00:00+00:00")
    calls = async_mock_service(hass, "input_text", "set_value")
    hass.states.async_set("fan.winix_living_room", "on")
    hass.states.async_set("fan.winix_bedroom", "on")
    entry = MockConfigEntry(domain=DOMAIN, title="Air control", data={"bedrooms": [], "outdoor_pm25": None, "mode": "shadow", "rooms": [LR, BED]})
    entry.add_to_hass(hass)
    await _minutes(hass, freezer, 0, 2)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _minutes(hass, freezer, 50, 2)
    await _minutes(hass, freezer, 70, 30)  # stays high: ends at the 60-min cap, which isn't back to normal
    assert hass.states.get("sensor.living_room_air_change").state == "none"
    assert [e["dir"] for e in _obs(calls)] == ["up"]
    assert hass.states.get("sensor.living_room_air_change").attributes["changes"] == []  # no recovery after a cap end


async def _reload(hass, entry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
