"""entries.py: decisions become short, factual log entries the dashboard card can read."""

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
        (Reason("step_down", 12, DEFAULT.medium), "PM2.5 12 µg/m³ < 15"),
        (Reason("night_cap", 30, DEFAULT.high), "night: bedrooms quiet"),
        (Reason("sensor_offline"), "room sensor offline"),
        (Reason("fan_off"), "was switched off; purifiers are kept on"),
        (Reason("alert", 20), "PM2.5 alert active (1-hour mean)"),
    ],
)
def test_why_is_facts_only(reason, text):
    assert why(reason) == text


def test_plan_entry_format_matches_the_card():
    e = json.loads(plan_entry(Decision(Speed.TURBO, Reason("raise", 105, DEFAULT.turbo)), 1796250010))
    assert e == {"t": "plan", "req": "Turbo", "why": "PM2.5 105 µg/m³ ≥ 37.5", "by": "Air control (shadow)", "at": 1796250010}


def test_turn_on_is_part_of_the_request():
    e = json.loads(plan_entry(Decision(Speed.AUTO, Reason("fan_off"), turn_on=True), 1))
    assert e["req"] == "Auto (turn on)"


def test_alert_entries():
    n = json.loads(alert_plan_entry(Notify("Very high", "critical", everyone=True), 123.4, 1))
    assert n["req"] == "Notify: Very high (critical, everyone)" and n["why"] == "PM2.5 1-hour mean 123 µg/m³"
    c = json.loads(alert_plan_entry(Clear(), None, 1))
    assert c["req"] == "Clear alert" and c["why"] == "back to normal"


def test_every_entry_fits_the_helper():
    reasons = [Reason("raise", 9999.9, DEFAULT.turbo), Reason("step_down", 0.04, DEFAULT.auto), Reason("x" * 400)]
    for r in reasons:
        for s in Speed:
            for on in (False, True):
                assert len(plan_entry(Decision(s, r, turn_on=on), 1796250010, by="Air control (shadow)")) <= MAX_LEN
    assert len(alert_plan_entry(Notify("Very high", "time-sensitive", everyone=True), 99999.9, 1796250010)) <= MAX_LEN
