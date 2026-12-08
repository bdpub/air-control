"""Active rooms send (0.10.0-beta.3), in Home Assistant's test harness: exactly one winix.set_state after two
unsatisfied reports, its cmd row first; ok: false recorded and retried; the mode re-checked right before the call;
never two sends at once for a room (and the room's steps don't wait for a slow call); one budget notification per
incident; shadow / off / fallback rooms never call; plan rows carry the room's mode and, in active rooms, why a plan
wasn't sent; and the rules' inputs in active rooms (the alert sensor; rule 0b left to the executor)."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

from dataclasses import replace

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.air_control import coordinator
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from tests.test_executor_glue import ALERT, AUTO, DOMAIN, FORK, LR, MAN, MODE, PLAN, _attrs, _fan

MED = {"mode": "manual", "airflow": "medium", "plasmawave": False}


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    yield


class Fake:
    """winix.set_state and input_text.set_value, recording what happened in order."""

    def __init__(self, hass, ok: bool = True, error: str | None = None) -> None:
        self.events: list[tuple[str, dict]] = []
        self.ok, self.error = ok, error
        self.gate: asyncio.Event | None = None
        self.notes: list[dict] = []
        self.raise_call = self.raise_row = False
        self.on_cmd_row = None  # an async hook run when a cmd row is written
        self.contexts: list[tuple[str, str]] = []  # (what, the call's context id): "call" or a row's t
        FORK.reset()

        async def set_state(call):
            self.events.append(("call", dict(call.data)))
            self.contexts.append(("call", call.context.id))
            req = {k: v for k, v in call.data.items() if k != "entity_id"}
            FORK.sent(call.data["entity_id"], call.context.id, req)  # the fork shows this command on the next polls
            if self.gate is not None:
                await self.gate.wait()
            if self.raise_call:
                raise HomeAssistantError("winix.set_state: fan.winix_living_room is unavailable; nothing was sent")
            return {call.data["entity_id"]: {"ok": self.ok, "steps": 3 if self.ok else 1, "error": self.error}}

        async def set_value(call):
            row = json.loads(call.data["value"])
            if self.raise_row and row["t"] == "cmd":
                raise HomeAssistantError("input_text: value too long")
            self.events.append(("row", row))
            self.contexts.append((row["t"], call.context.id))
            if self.on_cmd_row is not None and row["t"] == "cmd":
                await self.on_cmd_row()

        async def note(call):
            self.notes.append(dict(call.data))

        hass.services.async_register("winix", "set_state", set_state, supports_response=SupportsResponse.OPTIONAL)
        hass.services.async_register("input_text", "set_value", set_value)
        hass.services.async_register("notify", "mobile_app_phone", note)
        hass.services.async_register("notify", "family", note)

    def calls(self) -> list[dict]:
        return [d for k, d in self.events if k == "call"]

    def rows(self, t: str) -> list[dict]:
        return [d for k, d in self.events if k == "row" and d["t"] == t]


async def _setup(hass, freezer, mode: str = "active", pm: float = 20, fan=(AUTO, "low"), options=None):
    freezer.move_to("2026-12-04T18:00:00+00:00")
    hass.states.async_set(MODE, mode)
    hass.states.async_set(LR["pm25"], str(pm))
    _fan(hass, *fan)
    entry = MockConfigEntry(domain=DOMAIN, title="Air control", options=options or {},
                            data={"bedrooms": [], "outdoor_pm25": None, "mode": "shadow", "rooms": [LR]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def _poll(hass, freezer, seconds: int = 30, fan=(AUTO, "low"), wait: bool = True) -> None:
    """`seconds` later, a poll of the purifier (a report), the minute tick if due, and any send carried out."""
    freezer.tick(seconds)
    _fan(hass, *fan)
    hass.states.async_set(LR["pm25"], hass.states.get(LR["pm25"]).state)  # the monitor reports too (stays fresh)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=wait)


def _room(entry):
    return entry.runtime_data.rooms[LR["fan"]]


async def test_an_active_room_sends_once_after_two_reports_cmd_row_first(hass, freezer):
    fake = Fake(hass)
    entry = await _setup(hass, freezer)  # PM2.5 20: the rules raise to Medium at once (start); the purifier in Auto, low
    assert fake.calls() == [] and _attrs(hass)["exec_reason"] == "waiting"  # one report so far
    (plan,) = fake.rows("plan")
    assert plan["req"] == "medium" and plan["mode"] == "active" and plan["held"] == "waiting"  # not sent yet, and why

    await _poll(hass, freezer)  # the second unsatisfied report: send
    assert fake.calls() == [{"entity_id": LR["fan"], **MED}]
    kinds = [k for k, _ in fake.events]
    assert kinds.index("call") > max(i for i, (k, d) in enumerate(fake.events) if k == "row" and d["t"] == "cmd")
    (cmd,) = fake.rows("cmd")
    assert {k: cmd[k] for k in ("req", "pm", "op", "lim", "ref", "by")} == {
        "req": "medium", "pm": 20, "op": "ge", "lim": 15, "ref": "WHO", "by": "air_control"}
    a = _attrs(hass)
    assert a["sent_at"] == dt_util.now().isoformat() and a["send_error"] is None and a["would_send"] == MED
    assert _room(entry).exec.last_request == MED and _room(entry).exec.pending

    for _ in range(6):  # the purifier takes it (a half-updated report first); nothing more is sent
        await _poll(hass, freezer, fan=(MAN, "low") if _ == 0 else (MAN, "medium"))
    assert len(fake.calls()) == 1 and _attrs(hass)["exec_reason"] == "satisfied"
    day = _room(entry).exec_days["2026-12-04"]
    assert (day["would_send"], day["sent"], day["send_failed"]) == (1, 1, 0)


async def test_ok_false_is_recorded_and_the_next_reports_retry(hass, freezer):
    fake = Fake(hass, ok=False, error="timeout")
    entry = await _setup(hass, freezer)
    await _poll(hass, freezer)
    assert len(fake.calls()) == 1
    a = _attrs(hass)
    assert a["exec_reason"] == "send_failed" and a["send_error"] == "timeout" and a["sent_at"] is None
    fake.ok, fake.error = True, None
    for _ in range(3):  # two more unsatisfied reports, >= 60 s after the send: sent again
        await _poll(hass, freezer)
    assert len(fake.calls()) == 2 and len(fake.rows("cmd")) == 2
    assert _attrs(hass)["send_error"] is None and _attrs(hass)["sent_at"] is not None
    day = _room(entry).exec_days["2026-12-04"]
    assert (day["sent"], day["send_failed"]) == (1, 1)


async def test_the_mode_is_rechecked_right_before_the_call(hass, freezer, monkeypatch):
    fake = Fake(hass)
    entry = await _setup(hass, freezer)
    real = coordinator.AirControl.room_mode
    seen = {"n": 0}

    def mode(self, room):  # active for the step and the check before the cmd row; shadow right before the call
        if room.sending:
            seen["n"] += 1
            if seen["n"] >= 2:
                return "shadow"
        return real(self, room)

    monkeypatch.setattr(coordinator.AirControl, "room_mode", mode)
    await _poll(hass, freezer)
    assert fake.calls() == [] and len(fake.rows("cmd")) == 1
    assert _attrs(hass)["exec_reason"] == "mode_changed"
    assert _room(entry).exec.last_request is None  # last_request only after the re-check
    assert not _room(entry).sending


async def test_a_slow_send_doesnt_hold_up_the_room_and_sends_never_stack(hass, freezer):
    fake = Fake(hass)
    fake.gate = asyncio.Event()
    entry = await _setup(hass, freezer)
    await _poll(hass, freezer, wait=False)  # the send starts and hangs
    await asyncio.sleep(0)
    assert len(fake.calls()) == 1 and _room(entry).sending
    beat = _attrs(hass)["heartbeat"]
    for _ in range(4):  # 2 min of unsatisfied reports while the call hangs: steps run, nothing more is sent
        await _poll(hass, freezer, wait=False)
    assert len(fake.calls()) == 1 and _attrs(hass)["exec_reason"] == "sending"
    assert _attrs(hass)["heartbeat"] != beat  # the room's steps went on (the call is outside the room's lock)
    fake.gate.set()  # the call ends (ok)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not _room(entry).sending and _attrs(hass)["sent_at"] is not None and _attrs(hass)["send_error"] is None


async def test_a_send_hung_for_5_minutes_stops_the_heartbeat_for_the_watchdog(hass, freezer):  # review: backstop
    fake = Fake(hass)
    fake.gate = asyncio.Event()
    entry = await _setup(hass, freezer)
    await _poll(hass, freezer, wait=False)
    started = dt_util.now()
    for _ in range(8):  # 4 min: still beating
        await _poll(hass, freezer, wait=False)
    assert dt_util.now() - dt_util.parse_datetime(_attrs(hass)["heartbeat"]) <= timedelta(minutes=1)
    for _ in range(24):  # to 16 min: no sign of life since ~5 min in, so the watchdog's 10 min run out
        await _poll(hass, freezer, wait=False)
    beat = dt_util.parse_datetime(_attrs(hass)["heartbeat"])
    assert beat - started <= timedelta(minutes=5, seconds=30) and dt_util.now() - beat > timedelta(minutes=10)
    assert len(fake.calls()) == 1  # still never a second send
    fake.gate.set()
    await _poll(hass, freezer)
    await _poll(hass, freezer)
    assert not _room(entry).sending and dt_util.now() - dt_util.parse_datetime(_attrs(hass)["heartbeat"]) <= timedelta(minutes=1)


@pytest.mark.parametrize("change", ["fallback", "shadow", "hold"])
async def test_the_last_check_is_under_the_rooms_lock(hass, freezer, change):  # review M1
    """A step holds the room's lock while the watchdog sets fallback (or the owner picks shadow, or a person's hold
    starts); our send, waiting for the lock, must not go out after that."""
    fake = Fake(hass)
    entry = await _setup(hass, freezer)
    room = _room(entry)

    async def a_step_holds_the_lock():
        await room.lock.acquire()

        async def meanwhile():
            while not getattr(room.lock, "_waiters", None):  # until our send waits for the lock
                await asyncio.sleep(0)
            if change == "hold":
                room.exec = replace(room.exec, hold_until=dt_util.now() + timedelta(minutes=30))
            else:
                hass.states.async_set(MODE, change)
            room.lock.release()

        hass.async_create_task(meanwhile())

    fake.on_cmd_row = a_step_holds_the_lock
    await _poll(hass, freezer)
    assert len(fake.rows("cmd")) == 1 and fake.calls() == []
    assert not room.sending
    if change == "hold":
        assert room.exec_reason in ("held", "hold") and room.exec.last_request is None


async def test_a_winix_outage_uses_no_budget_and_the_alert_still_sends(hass, freezer):  # review M2
    fake = Fake(hass, ok=False, error="timeout")
    entry = await _setup(hass, freezer, options={"notify": "notify.mobile_app_phone"})
    for _ in range(14):  # 7 minutes of a failing Winix cloud
        await _poll(hass, freezer)
    calls = len(fake.calls())
    assert calls >= 5 and _room(entry).exec_days["2026-12-04"]["budget_hits"] == 0 and fake.notes == []
    assert _attrs(hass)["send_error"] == "timeout"
    fake.ok, fake.error = True, None  # the cloud is back, and an alert starts
    hass.states.async_set(ALERT, "Very high")
    for _ in range(3):
        await _poll(hass, freezer)
    assert fake.calls()[-1] == {"entity_id": LR["fan"], "mode": "manual", "airflow": "turbo", "plasmawave": False}
    assert _attrs(hass)["send_error"] is None and _room(entry).exec.budget_key == ""


async def test_an_exception_from_the_call_is_a_failed_send(hass, freezer):
    fake = Fake(hass)
    fake.raise_call = True
    entry = await _setup(hass, freezer)
    await _poll(hass, freezer)
    assert len(fake.calls()) == 1 and not _room(entry).sending
    assert _attrs(hass)["exec_reason"] == "send_failed" and _attrs(hass)["send_error"] == "HomeAssistantError"


async def test_a_failing_cmd_row_doesnt_stop_the_send(hass, freezer):  # review S5
    fake = Fake(hass)
    fake.raise_row = True
    await _setup(hass, freezer)
    await _poll(hass, freezer)
    assert fake.rows("cmd") == [] and fake.calls() == [{"entity_id": LR["fan"], **MED}]
    assert _attrs(hass)["sent_at"] is not None


async def test_budget_hit_notifies_once_per_incident(hass, freezer):
    fake = Fake(hass)
    entry = await _setup(hass, freezer, options={"notify": "notify.mobile_app_phone"})
    for _ in range(40):  # 20 min: a purifier that never takes Medium (every call returns ok)
        await _poll(hass, freezer)
    assert len(fake.calls()) == 6  # the first, 4 resends, then Auto once (owner, 2026-12-06)
    assert fake.calls()[-1] == {"entity_id": LR["fan"], "mode": "auto", "plasmawave": False}
    rel = fake.rows("cmd")[-1]
    assert (rel["req"], rel["why"], rel["by"]) == ("auto", "budget", "air_control") and "pm" not in rel
    assert _room(entry).exec_days["2026-12-04"]["budget_hits"] == 1
    (note,) = fake.notes
    assert note["message"] == ("Air control can't keep the Living Room purifier at Medium: it keeps changing back. "
                               "It's back on Winix Auto; Air control won't send Medium again for an hour.")
    assert note["title"] == "Air control" and note["data"] == {"push": {"interruption-level": "passive"}}
    assert _attrs(hass)["exec_reason"] == "budget"
    for _ in range(120):  # another hour: the budget opens, resends, hits again; still the same incident: no new note
        await _poll(hass, freezer)
    assert _room(entry).exec_days["2026-12-04"]["budget_hits"] == 2 and len(fake.notes) == 1


async def test_budget_hit_without_a_target_only_shows_on_the_plan_sensor(hass, freezer):
    fake = Fake(hass)
    entry = await _setup(hass, freezer)
    for _ in range(40):
        await _poll(hass, freezer)
    assert fake.notes == [] and _room(entry).exec_days["2026-12-04"]["budget_hits"] == 1


@pytest.mark.parametrize("mode", ["shadow", "off", "fallback"])
async def test_shadow_off_and_fallback_rooms_never_call(hass, freezer, mode):
    fake = Fake(hass)
    await _setup(hass, freezer, mode=mode)
    for _ in range(10):
        await _poll(hass, freezer)
    assert fake.calls() == [] and fake.rows("cmd") == []
    plans = fake.rows("plan")
    if mode == "shadow":  # unchanged: mode shadow, no held
        assert plans and all(p["mode"] == "shadow" and "held" not in p for p in plans)
    else:  # off / fallback: Air control commands nothing, so it plans nothing in the log
        assert plans == []


async def test_a_plan_held_by_a_persons_change_says_so_with_until(hass, freezer):
    fake = Fake(hass)
    await _setup(hass, freezer, pm=2)  # Auto, satisfied
    await _poll(hass, freezer)
    await _poll(hass, freezer, fan=(MAN, "high"))  # someone sets High
    await _poll(hass, freezer, fan=(MAN, "high"))
    until = _attrs(hass)["hold_until"]
    assert until is not None
    hass.states.async_set(LR["pm25"], "30")
    for _ in range(3):  # the rules raise to High after a minute; the purifier is held
        await _poll(hass, freezer, fan=(MAN, "high"))
    (plan,) = [p for p in fake.rows("plan") if p["req"] == "high"]
    assert plan["mode"] == "active" and plan["held"] == "person"
    assert plan["until"] == int(dt_util.parse_datetime(until).timestamp())
    assert fake.calls() == []


async def test_a_plan_the_purifier_already_meets_is_held_satisfied(hass, freezer):
    fake = Fake(hass)
    await _setup(hass, freezer, pm=20, fan=(AUTO, "high"))  # Medium wanted; Winix's Auto is at High ("at least")
    (plan,) = fake.rows("plan")
    assert plan["req"] == "medium" and plan["held"] == "satisfied"  # met already: nothing to send (one report is enough)
    hass.states.async_set(LR["pm25"], "30")
    for _ in range(4):
        await _poll(hass, freezer, fan=(AUTO, "high"))
    high = [p for p in fake.rows("plan") if p["req"] == "high"]
    assert high and high[0]["held"] == "satisfied" and fake.calls() == []


async def test_active_rules_take_the_alert_sensor(hass, freezer):
    fake = Fake(hass)
    hass.states.async_set(ALERT, "Very high")
    await _setup(hass, freezer, mode="shadow", pm=5)
    await _poll(hass, freezer)
    assert hass.states.get(PLAN).state == "Auto"  # shadow: Air control's own 1-hour mean (no alert yet)
    hass.states.async_set(MODE, "active")
    await _poll(hass, freezer)
    assert hass.states.get(PLAN).state == "Turbo" and _attrs(hass)["reason"] == "alert"
    await _poll(hass, freezer)  # the second report after the switch
    assert fake.calls() == [{"entity_id": LR["fan"], "mode": "manual", "airflow": "turbo", "plasmawave": False}]
    assert fake.rows("cmd")[0]["why"] == "alert"


@pytest.mark.parametrize("mode, turned_on", [("shadow", True), ("active", False)])
async def test_switched_off_rule_0b_is_left_to_the_executor_in_active_rooms(hass, freezer, mode, turned_on):
    fake = Fake(hass)
    entry = await _setup(hass, freezer, mode=mode, pm=2)
    _fan(hass, AUTO, "low", state="off")
    await hass.async_block_till_done(wait_background_tasks=True)
    for _ in range(4):
        freezer.tick(30)
        _fan(hass, AUTO, "low", state="off")
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert any(p.get("why") == "fan_off" for p in fake.rows("plan")) is turned_on
    if mode == "active":  # switched off by someone: held 30 min by the executor, not turned back on
        assert _attrs(hass)["hold_until"] is not None and fake.calls() == []
        assert _room(entry).exec.hold_until - dt_util.now() > timedelta(minutes=25)
