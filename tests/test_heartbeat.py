"""The plan sensor's `heartbeat` (the watchdog's sign of life), in Home Assistant's test harness: stamped at the end of
a room step that completed (seeded at start), moved on at most once a minute, not stamped while the room's step
raises (also from the start), not stopped by an executor error, and left out of the recorder's stored attributes while
the state object carries it."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.air_control import coordinator
from custom_components.air_control.sensor import PlanSensor
from homeassistant.util import dt as dt_util
from tests.test_executor_glue import LR, MAN, PLAN, _fan, _later, _setup


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    yield


async def _start(hass, freezer):
    freezer.move_to("2026-12-04T18:00:00+00:00")
    async_mock_service(hass, "input_text", "set_value")
    async_mock_service(hass, "winix", "set_state")
    hass.states.async_set(LR["pm25"], "2")
    _fan(hass)
    return await _setup(hass)


def _hb(hass):
    v = hass.states.get(PLAN).attributes["heartbeat"]
    return dt_util.parse_datetime(v) if v else None


async def test_stamped_after_a_step_at_most_once_a_minute(hass, freezer):
    await _start(hass, freezer)
    t0 = dt_util.now()
    assert _hb(hass) == t0  # at start
    await _later(hass, freezer, 30, preset=MAN, airflow="medium")  # a purifier report: a step, but within the minute
    assert _hb(hass) == t0
    await _later(hass, freezer, 30, preset=MAN, airflow="medium")
    assert _hb(hass) == t0 + timedelta(minutes=1)
    for _ in range(3):
        await _later(hass, freezer, 60, preset=MAN, airflow="medium")
    assert _hb(hass) == t0 + timedelta(minutes=4)


async def test_seeded_at_start_even_when_no_step_ever_completes(hass, freezer, monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError("rules failed")

    monkeypatch.setattr(coordinator, "decide", broken)
    await _start(hass, freezer)  # every step raises, from the first one after a restart or upgrade
    t0 = dt_util.now()
    assert _hb(hass) == t0  # there, so the watchdog sees it age
    for _ in range(11):
        await _later(hass, freezer, 60, preset=MAN, airflow="medium")
    assert _hb(hass) == t0 and dt_util.now() - t0 > timedelta(minutes=10)


async def test_not_stamped_while_the_rooms_step_raises(hass, freezer, monkeypatch):
    await _start(hass, freezer)
    t0 = _hb(hass)

    def broken(*_a, **_k):
        raise RuntimeError("rules failed")

    monkeypatch.setattr(coordinator, "decide", broken)
    for _ in range(12):
        await _later(hass, freezer, 60, preset=MAN, airflow="medium")
    assert _hb(hass) == t0  # 12 min without a completed step: the watchdog's 10 min have passed
    monkeypatch.undo()
    await _later(hass, freezer, 60, preset=MAN, airflow="medium")
    assert _hb(hass) == dt_util.now()


async def test_an_executor_error_doesnt_stop_the_heartbeat(hass, freezer, monkeypatch):
    await _start(hass, freezer)

    def broken(*_a, **_k):
        raise RuntimeError("executor failed")

    monkeypatch.setattr(coordinator, "exec_step", broken)
    for _ in range(6):
        await _later(hass, freezer, 60, preset=MAN, airflow="medium")
    assert _hb(hass) == dt_util.now()  # still moving on, once a minute


def test_heartbeat_is_unrecorded():
    assert "heartbeat" in PlanSensor._unrecorded_attributes
