"""entries.py: decisions become short log entries of codes and numbers (the dashboard card words them)."""

from __future__ import annotations

import json

import pytest

from custom_components.air_control.alerts import Clear, Notify
from custom_components.air_control.entries import MAX_LEN, alert_plan_entry, plan_entry, why
from custom_components.air_control.levels import DEFAULT
from custom_components.air_control.model import Decision, Reason, Speed


@pytest.mark.parametrize(
    "reason, text",
    [
        (Reason("raise", 105, DEFAULT.turbo), "PM2.5 105 µg/m³ ≥ 37.5"),
        (Reason("step_down", 8.04, DEFAULT.auto), "PM2.5 8 µg/m³ < 10"),
        (Reason("night_cap", 30, DEFAULT.high), "night: bedrooms quiet"),
        (Reason("sensor_offline"), "room sensor offline"),
    ],
)
def test_sensor_attribute_sentence(reason, text):
    assert why(reason) == text


@pytest.mark.parametrize(
    "decision, data",
    [
        (Decision(Speed.TURBO, Reason("raise", 105, DEFAULT.turbo)), {"req": "turbo", "pm": 105, "op": "ge", "lim": 37.5, "ref": "WHO-IT3"}),
        (Decision(Speed.HIGH, Reason("raise", 26.04, DEFAULT.high)), {"req": "high", "pm": 26.0, "op": "ge", "lim": 25, "ref": "EU"}),
        (Decision(Speed.MEDIUM, Reason("raise", 16, DEFAULT.medium)), {"req": "medium", "pm": 16, "op": "ge", "lim": 15, "ref": "WHO"}),
        (Decision(Speed.AUTO, Reason("step_down", 8.04, DEFAULT.auto)), {"req": "auto", "pm": 8.0, "op": "lt", "lim": 10}),
        (Decision(Speed.MEDIUM, Reason("night_cap", 30, DEFAULT.high)), {"req": "medium", "why": "night_cap", "pm": 30}),
        (Decision(Speed.AUTO, Reason("sensor_offline")), {"req": "auto", "why": "sensor_offline"}),
        (Decision(Speed.AUTO, Reason("fan_off"), turn_on=True), {"req": "auto", "on": 1, "why": "fan_off"}),
    ],
)
def test_plan_entries_are_data(decision, data):
    e = json.loads(plan_entry(decision, 1796250010))
    assert e == {"t": "plan", **data, "by": "air_control", "mode": "shadow", "at": 1796250010}


def test_alert_entries_are_data():
    n = json.loads(alert_plan_entry(Notify("Very high", "critical", everyone=True), 123.44, 1))
    assert n == {"t": "plan", "req": "notify", "tier": "Very high", "lvl": "critical", "all": 1, "pm": 123.4, "avg": "1h", "by": "air_control", "mode": "shadow", "at": 1}
    c = json.loads(alert_plan_entry(Clear(), None, 1))
    assert c == {"t": "plan", "req": "clear", "why": "normal", "by": "air_control", "mode": "shadow", "at": 1}


def test_no_sentences_in_entries():
    for r in [Reason("raise", 105, DEFAULT.turbo), Reason("night_cap", 30), Reason("alert", 20)]:
        e = json.loads(plan_entry(Decision(Speed.TURBO, r), 1))
        assert all(" " not in str(v) for k, v in e.items() if k not in ("tier",))


def test_every_entry_fits_the_helper():
    reasons = [Reason("raise", 9999.9, DEFAULT.turbo), Reason("step_down", 0.04, DEFAULT.auto), Reason("x" * 400)]
    for r in reasons:
        for s in Speed:
            for on in (False, True):
                assert len(plan_entry(Decision(s, r, turn_on=on), 1796250010)) <= MAX_LEN
    assert len(alert_plan_entry(Notify("Very high", "time-sensitive", everyone=True), 99999.9, 1796250010)) <= MAX_LEN


def test_floor_entries_carry_the_readings():
    e = json.loads(plan_entry(Decision(Speed.MEDIUM, Reason("voc_burst", 262.4, None, 88.6)), 1))
    assert e == {"t": "plan", "req": "medium", "why": "voc_burst", "voc": 262, "base": 89, "by": "air_control", "mode": "shadow", "at": 1}
    c = json.loads(plan_entry(Decision(Speed.AUTO, Reason("voc_clear", 105)), 1))
    assert c["why"] == "voc_clear" and c["voc"] == 105 and "pm" not in c
    v = json.loads(plan_entry(Decision(Speed.AUTO, Reason("voc_vent", 240)), 1))
    assert v["why"] == "voc_vent"
    o = json.loads(plan_entry(Decision(Speed.MEDIUM, Reason("odor", 2)), 1))
    assert o["why"] == "odor" and o["odor"] == 2 and "voc" not in o
