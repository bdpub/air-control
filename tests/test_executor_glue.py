"""The executor in Home Assistant's test harness, in shadow: it never calls winix.set_state; the plan sensor shows
what it would send after two unsatisfied reports of the purifier; a person's change (e.g. from Apple Home) seen on two
reports sets `hold_until`; a missing mode helper counts as shadow; legacy writes; and a replay of an evening PM2.5
burst. Active rooms (sending): tests/test_send.py."""

from __future__ import annotations

import math
from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed, async_mock_service

import custom_components.air_control  # noqa: F401 - this repo's custom_components, not the test package's (run alone)
from custom_components.air_control import coordinator
from custom_components.air_control.diagnostics import async_get_config_entry_diagnostics
from custom_components.air_control.executor import Report, matches, parse_preset
from homeassistant.util import dt as dt_util

DOMAIN = "air_control"
LR = {"name": "Living Room", "fan": "fan.winix_living_room", "pm25": "sensor.airgradient_living_room_pm2_5", "log": "input_text.winix_living_room_log", "bedroom": False}
PLAN = "sensor.living_room_air_control_plan"
MODE = "input_select.air_control_living_room"
ALERT = "sensor.living_room_pm2_5_alert"
MAN, AUTO = "Manual (PlasmaWave off)", "Auto (PlasmaWave off)"
REQ_AUTO = {"mode": "auto", "plasmawave": False}


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    yield


class ForkEmulation:
    """The Winix fork's command state machine (2.0.3-bd.7), as each poll shows it on the fan: after a winix.set_state
    (registered by tests.test_send.Fake), its command_id; confirmed when a report shows the request; a wrong first report
    makes it resend (verifying), a wrong report after that settles not_applied. `override` = (state, outcome, id)."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.cmd: dict[str, tuple[str, dict]] = {}
        self.seen: dict[str, int] = {}
        self.final: dict[str, str] = {}
        self.override: tuple | None = None
        self.miss = "not_applied"  # the outcome when the purifier doesn't show the command (or "no_report")

    def sent(self, fan: str, cid: str, req: dict) -> None:
        self.cmd[fan] = (cid, req)

    def attrs(self, fan: str, preset: str, airflow: str, state: str) -> dict:
        if self.override is not None:
            s, o, i = self.override
            return {"command_state": s, "command_outcome": o, "command_id": i}
        if fan not in self.cmd:
            return {"command_state": None, "command_outcome": None, "command_id": None}
        cid, req = self.cmd[fan]
        if cid not in self.final:
            p, plasma = parse_preset(preset)
            if matches(req, Report(state == "on", p, airflow, plasma)):
                self.final[cid] = "confirmed"
            else:
                self.seen[cid] = self.seen.get(cid, 0) + 1
                if self.seen[cid] <= 1:
                    return {"command_state": "verifying", "command_outcome": None, "command_id": cid}
                self.final[cid] = self.miss
        return {"command_state": "settled", "command_outcome": self.final[cid], "command_id": cid}


FORK = ForkEmulation()


def _fan(hass, preset: str = MAN, airflow: str = "medium", state: str = "on", fan: str = LR["fan"], **extra) -> None:
    """A poll of the purifier: the same values again is a report (a new last_reported), different ones a change. Carries
    the fork's command attributes (FORK)."""
    hass.states.async_set(fan, state, {"preset_mode": preset, "airflow": airflow, **FORK.attrs(fan, preset, airflow, state), **extra})


async def _setup(hass, rooms=(LR,)):
    entry = MockConfigEntry(domain=DOMAIN, title="Air control", data={"bedrooms": [], "outdoor_pm25": None, "mode": "shadow", "rooms": list(rooms)})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _later(hass, freezer, seconds: int, **fan) -> None:
    freezer.tick(seconds)
    if fan:
        _fan(hass, **fan)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _attrs(hass, plan: str = PLAN) -> dict:
    return dict(hass.states.get(plan).attributes)


def test_sending_is_on_and_the_mode_is_the_only_gate():
    assert coordinator.EXECUTOR_SENDS is True  # every shadow test below still asserts no winix.set_state call


async def test_shadow_room_would_send_after_two_reports_and_a_person_starts_a_hold(hass, freezer):
    freezer.move_to("2026-12-04T18:00:00+00:00")
    sends = async_mock_service(hass, "winix", "set_state")
    async_mock_service(hass, "input_text", "set_value")
    hass.states.async_set(MODE, "shadow")
    hass.states.async_set(LR["pm25"], "2")
    _fan(hass)  # the legacy automation left it at Medium; the rules want Auto
    entry = await _setup(hass)

    a = _attrs(hass)
    assert hass.states.get(PLAN).state == "Auto"
    assert a["would_send"] is None and a["exec_reason"] == "waiting" and a["hold_until"] is None  # one report so far

    await _later(hass, freezer, 10)  # a PM2.5 step, no new report
    hass.states.async_set(LR["pm25"], "2.5")
    await hass.async_block_till_done()
    assert _attrs(hass)["would_send"] is None

    await _later(hass, freezer, 20, preset=MAN, airflow="medium")  # the next poll, nothing changed: a report
    a = _attrs(hass)
    assert a["would_send"] == REQ_AUTO and a["exec_reason"] == "two_reports"
    assert a["would_send_at"] == dt_util.now().isoformat()

    # someone sets High in Apple Home: seen on two reports -> a 30-minute hold
    await _later(hass, freezer, 30, preset=MAN, airflow="high")
    assert _attrs(hass)["exec_reason"] == "checking" and _attrs(hass)["hold_until"] is None
    await _later(hass, freezer, 30, preset=MAN, airflow="high")
    a = _attrs(hass)
    assert a["exec_reason"] == "person"
    assert a["hold_until"] == (dt_util.now() + timedelta(minutes=30)).isoformat()
    for _ in range(4):
        await _later(hass, freezer, 30, preset=MAN, airflow="high")
    assert _attrs(hass)["exec_reason"] == "hold" and _attrs(hass)["would_send"] == REQ_AUTO

    diag = await async_get_config_entry_diagnostics(hass, entry)
    ex = diag["rooms"][LR["fan"]]["executor"]
    assert ex["mode"] == "shadow" and ex["sends"] is True
    assert ex["days"] == {"2026-12-04": {"would_send": 1, "holds": 1, "budget_hits": 0, "persons": 1, "legacy": 0, "reports": 8, "sent": 0, "send_failed": 0, "not_applied": 0}}
    assert sends == []  # never sent

    # the hold survives a reload (after the store's delayed save: 10 s without another step)
    freezer.tick(11)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _attrs(hass)["hold_until"] == a["hold_until"] and _attrs(hass)["would_send"] == REQ_AUTO
    assert sends == []


async def test_missing_mode_helper_counts_as_shadow_and_off_does_nothing(hass, freezer):
    freezer.move_to("2026-12-04T18:00:00+00:00")
    sends = async_mock_service(hass, "winix", "set_state")
    async_mock_service(hass, "input_text", "set_value")
    hass.states.async_set(LR["pm25"], "2")
    _fan(hass)
    entry = await _setup(hass)  # no input_select.air_control_living_room at all
    await _later(hass, freezer, 30, preset=MAN, airflow="medium")
    assert _attrs(hass)["would_send"] == REQ_AUTO
    assert (await async_get_config_entry_diagnostics(hass, entry))["rooms"][LR["fan"]]["executor"]["mode"] == "shadow"

    hass.states.async_set(MODE, "off")  # nobody commands this purifier: the executor stops (a baseline when it returns)
    await hass.async_block_till_done()
    assert _attrs(hass)["exec_reason"] == "off"
    hass.states.async_set(MODE, "shadow")
    await _later(hass, freezer, 30, preset=MAN, airflow="medium")
    assert _attrs(hass)["exec_reason"] == "waiting"
    assert sends == []


async def test_a_legacy_write_from_the_activity_log_is_not_a_person(hass, freezer):
    freezer.move_to("2026-12-04T18:00:00+00:00")
    sends = async_mock_service(hass, "winix", "set_state")
    async_mock_service(hass, "input_text", "set_value")
    hass.states.async_set(LR["pm25"], "2")
    _fan(hass, AUTO, "low")
    entry = await _setup(hass)
    await _later(hass, freezer, 30, preset=AUTO, airflow="low")
    assert _attrs(hass)["exec_reason"] == "satisfied"
    # the legacy automation logs its command and sets High (its thresholds differ from the rules')
    freezer.tick(5)
    at = int(dt_util.utcnow().timestamp())
    hass.states.async_set(LR["log"], f'{{"t":"cmd","req":"high","pm":16.0,"op":"ge","lim":15,"ref":"WHO","by":"pm25_auto","at":{at}}}')
    _fan(hass, MAN, "high")
    await hass.async_block_till_done()
    await _later(hass, freezer, 30, preset=MAN, airflow="high")
    a = _attrs(hass)
    assert a["exec_reason"] == "legacy" and a["hold_until"] is None and a["would_send"] is None
    days = (await async_get_config_entry_diagnostics(hass, entry))["rooms"][LR["fan"]]["executor"]["days"]["2026-12-04"]
    assert (days["legacy"], days["persons"], days["holds"], days["would_send"]) == (1, 0, 0, 0)
    assert sends == []


def _burst(minute: int) -> float:
    """PM2.5 a minute at a time from 19:20, shaped like an evening burst in a bedroom: flat near 0, then 2 -> 25 ->
    150 -> a 185 peak at 19:34 -> ~45 eight minutes later -> back near 4 by 19:55."""
    rise = {11: 2, 12: 25, 13: 150}
    if minute in rise:
        return rise[minute]
    if minute < 11:
        return 0.5
    return round(4 + 181 * math.exp(-(minute - 14) / 4.6), 1)


async def test_replay_evening_burst(hass, freezer):
    """A bedroom, 19:20–20:20 (before the night cap), PM2.5 0 -> 150 -> 45 within ~8 minutes, the room's alert
    sensor Very high from 19:33, High from 19:38, OK from 19:40. The purifier is simulated as it would behave in an
    active room: it takes each would-send, and the next poll is half-updated (mode new, airflow old) before the
    following one shows it all. Polls every 30 s, readings every minute.

    What the legacy writers did in the real event this is shaped like (the room's log, 2026-12-04): Turbo three
    times (the speed automation and the alert script in the same second at 19:33:28, the alert script again at
    19:35:01, the purifier already at Turbo), then High at 19:47 (PM2.5 16) and Auto at 19:59, skipping Medium.
    The executor instead: one Turbo, as soon as the rules raise (the alert asks for the same target, already met: no
    duplicate), then one send per step down as the rules decide them (High, Medium, Auto), no hold (every change is
    its own), no budget use."""
    freezer.move_to("2026-12-05T03:20:00+00:00")  # 19:20 local (US/Pacific in the harness)
    sends = async_mock_service(hass, "winix", "set_state")
    log = async_mock_service(hass, "input_text", "set_value")
    room = {"name": "Second bedroom", "fan": "fan.winix_second_bedroom", "pm25": "sensor.airgradient_second_bedroom_pm2_5",
            "log": "input_text.winix_second_bedroom_log", "bedroom": True}
    plan, alert = "sensor.second_bedroom_air_control_plan", "sensor.second_bedroom_pm2_5_alert"
    hass.states.async_set(room["pm25"], "0.5")
    hass.states.async_set(alert, "OK")
    shown = [AUTO, "sleep"]  # what the purifier reports: (preset_mode, airflow)
    _fan(hass, *shown, fan=room["fan"])
    entry = await _setup(hass, [room])

    applied: list[str] | None = None  # the would-send the purifier is taking, until it is fully reported
    seen_at = None
    would: list[tuple[str, dict]] = []
    for i in range(1, 361):  # 10-second steps for an hour
        freezer.tick(10)
        sec = i * 10
        if sec % 60 == 30:  # a reading a minute (and the alert sensor's states)
            minute = sec // 60
            hass.states.async_set(room["pm25"], str(_burst(minute)))
            hass.states.async_set(alert, "Very high" if 13 <= minute < 18 else "High" if 18 <= minute < 20 else "OK")
        if sec % 30 == 20:  # a poll of the purifier
            if applied is not None:
                if applied[0] != shown[0]:
                    shown = [applied[0], shown[1]]  # half-updated: mode new, airflow old
                else:
                    shown, applied = applied, None
            _fan(hass, *shown, fan=room["fan"])
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        a = hass.states.get(plan).attributes
        if a["would_send_at"] != seen_at:
            seen_at = a["would_send_at"]
            req = a["would_send"]
            would.append((dt_util.as_local(dt_util.parse_datetime(seen_at)).strftime("%H:%M:%S"), req))
            applied = [MAN, req["airflow"]] if req["mode"] == "manual" else [AUTO, "low"]

    plans = [e for e in (c.data["value"] for c in log) if '"t":"plan"' in e]
    assert [p.split('"req":"')[1].split('"')[0] for p in plans] == ["turbo", "high", "medium", "auto"]
    assert [(req.get("airflow") or req["mode"]) for _, req in would] == ["turbo", "high", "medium", "auto"]
    assert all(req["plasmawave"] is False and "on" not in req for _, req in would)
    assert would[0][0].startswith("19:33")  # with the rules' raise, not a report later
    diag = await async_get_config_entry_diagnostics(hass, entry)
    day = diag["rooms"][room["fan"]]["executor"]["days"]["2026-12-04"]
    assert {k: day[k] for k in ("would_send", "holds", "budget_hits", "persons", "legacy")} == {
        "would_send": 4, "holds": 0, "budget_hits": 0, "persons": 0, "legacy": 0}
    assert day["reports"] == 121  # the one on hand at set-up, then a poll every 30 s for the hour
    assert sends == []
