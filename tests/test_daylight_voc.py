"""0.10.0-beta.6 (owner, 2026-12-07): a VOC burst starts in daylight too, in every room by default. A midday cooking
burst seen by one monitor that two purifier rooms share brings both to Medium (before, dark-only kept both in Auto);
a room set to "dark only" still waits for the dark."""

from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed, async_mock_service


DOMAIN = "air_control"
PM = "sensor.airgradient_room_a_pm2_5"  # one monitor, two purifier rooms (room B has none of its own)
VOC = "sensor.airgradient_room_a_voc_index"
A = {"name": "Room A", "fan": "fan.winix_room_a", "pm25": PM, "log": "input_text.winix_room_a_log", "bedroom": False}
B = {"name": "Room B", "fan": "fan.winix_room_b", "pm25": PM, "log": "input_text.winix_room_b_log", "bedroom": False}


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    yield


def _readings(hass, voc: float) -> None:
    hass.states.async_set(PM, "3")
    hass.states.async_set(VOC, str(voc))
    for room in ("room_a", "room_b"):
        hass.states.async_set(f"sensor.winix_{room}_ambient_brightness", "28")  # lit: daytime
        hass.states.async_set(f"fan.winix_{room}", "on", {"preset_mode": "Auto (PlasmaWave off)", "airflow": "sleep",
                                                          "command_state": None, "command_outcome": None, "command_id": None})


@pytest.mark.parametrize("dark_rooms, medium", [([], {"room_a", "room_b"}), (["fan.winix_room_b"], {"room_a"})])
async def test_a_midday_cooking_burst_brings_both_rooms_sharing_a_monitor_to_medium(hass, freezer, dark_rooms, medium):
    freezer.move_to("2026-12-07T19:00:00+00:00")  # midday
    async_mock_service(hass, "input_text", "set_value")
    sends = async_mock_service(hass, "winix", "set_state")
    _readings(hass, 212)
    entry = MockConfigEntry(domain=DOMAIN, title="Air control", options={"voc_dark_rooms": dark_rooms} if dark_rooms else {},
                            data={"bedrooms": [], "outdoor_pm25": None, "mode": "shadow", "rooms": [A, B]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for minute in range(120):  # an hour of calm (212) for the baseline and the monitor's warm-up, then cooking: 311
        freezer.tick(60)
        _readings(hass, 212 if minute < 110 else 311)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    floors = {room for room in ("room_a", "room_b")
              if hass.states.get(f"sensor.{room}_air_control_plan").attributes.get("floor") == "medium"}
    assert floors == medium
    for room in ("room_a", "room_b"):
        attrs = hass.states.get(f"sensor.{room}_air_control_plan").attributes
        assert attrs["voc_dark_only"] is (f"fan.winix_{room}" in dark_rooms)
    assert sends == []  # shadow: nothing sent
