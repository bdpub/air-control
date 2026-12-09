"""0.10.0-beta.4 in Home Assistant's test harness (home-assistant docs/attribution-and-versions.md, "As revised", step 2):
one context per send (M2: the cmd row's `cid`, its input_text call and winix.set_state share it; `at` with ms); "not
applied" after our send in an active room (M4/M5: resent, then Auto once on a budget stop, never a person's hold; a
person through Home Assistant is still a person); the decision ring in diagnostics; start rows with every version
that can be read (M6: dashboard resources fully guarded), re-stamped daily and when a resource's version changes."""

from __future__ import annotations

import json
from datetime import timedelta
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.air_control import coordinator
from custom_components.air_control.diagnostics import async_get_config_entry_diagnostics
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.util import dt as dt_util
from tests.test_executor_glue import ALERT, AUTO, FORK, LR, MAN, PLAN, _fan
from tests.test_send import MED, Fake, _poll, _room, _setup

MANIFEST = json.loads((Path(__file__).parent.parent / "custom_components/air_control/manifest.json").read_text())["version"]
CARD = "/local/community/home-glass-card/home-glass-card.js?v=1479988533-v0.25.0-beta.3"
SWIPE = "/local/community/hass-swipe-navigation/swipe-navigation.js?v=1479959395-v1.16.3-bd.4"


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    yield


async def _report(hass, freezer, preset: str, airflow: str, source: str = "poll", rsc: int | None = 1, seconds: int = 30) -> None:
    """A poll of the purifier with the Winix fork's attributes (state_source, reports_since_command)."""
    freezer.tick(seconds)
    _fan(hass, preset, airflow, state_source=source, reports_since_command=rsc)
    hass.states.async_set(LR["pm25"], hass.states.get(LR["pm25"]).state)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _attrs(hass) -> dict:
    return dict(hass.states.get(PLAN).attributes)


# ---------- M2: one context per send ----------
async def test_one_context_per_send_on_the_cmd_row_and_the_call(hass, freezer):
    fake = Fake(hass)
    await _setup(hass, freezer, fan=(AUTO, "sleep"))
    freezer.tick(0.25)  # the send at .250 s: `at` keeps the milliseconds
    await _poll(hass, freezer, fan=(AUTO, "sleep"))
    (cmd,) = fake.rows("cmd")
    calls = [c for w, c in fake.contexts if w == "call"]
    rows = [c for w, c in fake.contexts if w == "cmd"]
    assert len(cmd["cid"]) == 26 and calls == [cmd["cid"]] and rows == [cmd["cid"]]  # one id: row, its write, the call
    assert cmd["at"] == round(dt_util.now().timestamp(), 3) and cmd["at"] != int(cmd["at"])
    assert list(cmd)[-2:] == ["cid", "at"] and cmd["by"] == "air_control"
    plan = [c for w, c in fake.contexts if w == "plan"]
    assert plan and cmd["cid"] not in plan  # other rows aren't in the send's context
    for _ in range(4):  # not taken: the next send has its own context
        await _poll(hass, freezer, fan=(AUTO, "sleep"))
    second = fake.rows("cmd")[1]
    assert second["cid"] != cmd["cid"] and [c for w, c in fake.contexts if w == "call"][1] == second["cid"]


# ---------- M4 / M5: not applied after our send ----------
async def test_issue_30_in_an_active_room_resent_then_auto_never_a_hold(hass, freezer):
    fake = Fake(hass)
    entry = await _setup(hass, freezer, fan=(AUTO, "sleep"), options={"notify": "notify.mobile_app_phone"})
    await _poll(hass, freezer, fan=(AUTO, "sleep"))
    assert fake.calls() == [{"entity_id": LR["fan"], **MED}]
    await _report(hass, freezer, MAN, "low")  # the firmware lands at Manual · Low: our mode, another speed
    room = _room(entry)
    assert not room.exec.not_applied and room.exec.cand is None  # the fork verifies and resends first: fork_busy
    assert room.exec.own == "busy"
    await _report(hass, freezer, MAN, "low")  # the fork settles: not applied (its own resend didn't help); resent
    assert room.exec_days["2026-12-04"]["not_applied"] == 1
    assert len(fake.calls()) == 2 and fake.calls()[1] == {"entity_id": LR["fan"], **MED} and room.exec_days["2026-12-04"]["not_applied"] == 1
    for _ in range(30):
        await _report(hass, freezer, AUTO if room.exec.released else MAN, "sleep" if room.exec.released else "low")
    calls = fake.calls()
    assert calls[:5] == [{"entity_id": LR["fan"], **MED}] * 5 and calls[5] == {"entity_id": LR["fan"], "mode": "auto", "plasmawave": False}
    assert len(calls) == 6 and _attrs(hass)["hold_until"] is None and _attrs(hass)["exec_reason"] == "budget"
    day = room.exec_days["2026-12-04"]
    assert day["holds"] == 0 and day["persons"] == 0 and day["not_applied"] >= 4 and day["budget_hits"] == 1
    assert fake.rows("cmd")[-1]["why"] == "budget" and len(fake.notes) == 1


async def test_a_persons_change_through_home_assistant_right_after_our_send_is_still_a_person(hass, freezer):
    fake = Fake(hass)
    await _setup(hass, freezer, fan=(AUTO, "sleep"))
    await _poll(hass, freezer, fan=(AUTO, "sleep"))
    assert len(fake.calls()) == 1
    await _report(hass, freezer, MAN, "high", source="optimistic", rsc=None, seconds=10)  # someone picks High (dashboard)
    await _report(hass, freezer, MAN, "high", source="poll", rsc=1, seconds=20)  # the poll confirms it
    assert _attrs(hass)["hold_until"] is not None and len(fake.calls()) == 1


# ---------- the decision ring ----------
async def test_the_decision_ring_keeps_hours_skipping_repeats_with_the_report_and_the_send(hass, freezer):
    fake = Fake(hass)
    entry = await _setup(hass, freezer, fan=(AUTO, "sleep"))
    await _poll(hass, freezer, fan=(AUTO, "sleep"))
    ring = (await async_get_config_entry_diagnostics(hass, entry))["rooms"][LR["fan"]]["executor"]["decisions"]
    (send,) = [e for e in ring if e["action"] == "send"]
    (sent,) = [e for e in ring if e["action"] == "sent"]
    cid = fake.rows("cmd")[0]["cid"]
    assert send["cid"] == cid and sent["cid"] == cid and send["reason"] == "two_reports" and send["target"] == "medium"
    assert send["report"] == {"mode": "auto", "airflow": "sleep", "state_source": None, "reports_since_command": None,
                              "command_state": None, "command_outcome": None, "command_id": None}
    assert isinstance(send["at"], float)
    for _ in range(3):  # the verdict comes once the fork's own verify has had its chance
        await _report(hass, freezer, MAN, "low")
    ring = (await async_get_config_entry_diagnostics(hass, entry))["rooms"][LR["fan"]]["executor"]["decisions"]
    (na,) = [e for e in ring if e.get("verdict") == "not_applied"]
    assert na["report"]["reports_since_command"] == 1 and na["report"]["airflow"] == "low"
    before = len(ring)
    for _ in range(240):  # 2 h of polls with nothing new (the purifier holds Medium): repeats aren't kept
        await _report(hass, freezer, MAN, "medium")
    diag = await async_get_config_entry_diagnostics(hass, entry)
    ring = diag["rooms"][LR["fan"]]["executor"]["decisions"]
    assert send in ring and len(ring) - before < 10  # the send 2 h ago is still there
    room = _room(entry)
    for i in range(400):  # bounded: a report that changes every time
        room.ring.append({"at": i})
    assert len(room.ring) == coordinator.RING == 300
    assert len(entry.runtime_data._data()["rooms"][LR["fan"]]["exec"]["ring"]) == coordinator.RING_KEEP  # persisted: 50
    assert diag["verdict"] == {"fork_busy_max_s": 240.0, "window_s": 360.0}


# ---------- M6: start rows ----------
class Resources:
    """Home Assistant's Lovelace resource collection, as far as Air control reads it."""

    def __init__(self, urls: list[str], fail: bool = False) -> None:
        self.urls, self.fail = urls, fail

    async def async_get_info(self) -> dict:
        if self.fail:
            raise AttributeError("internal API changed")
        return {"resources": len(self.urls)}

    def async_items(self) -> list[dict]:
        return [{"id": str(i), "type": "module", "url": u} for i, u in enumerate(self.urls)]


@pytest.fixture
def winix(monkeypatch):
    real = coordinator.async_get_integration

    async def get(hass, domain):
        if domain == "winix":
            return SimpleNamespace(version="2.0.3-bd.6-beta.2")
        return await real(hass, domain)

    monkeypatch.setattr(coordinator, "async_get_integration", get)


async def test_a_start_row_after_start_with_every_version(hass, freezer, winix):
    fake = Fake(hass)
    hass.data["lovelace"] = SimpleNamespace(resources=Resources(["/local/other.js", SWIPE, CARD]))
    entry = await _setup(hass, freezer, mode="shadow", pm=2)
    (row,) = fake.rows("start")
    assert row == {"t": "start", "by": "air_control", "v": {"ha": HA_VERSION, "air_control": MANIFEST, "winix": "2.0.3-bd.6-beta.2",
                   "card": "0.25.0-beta.3", "swipe": "1.16.3-bd.4"}, "at": round(dt_util.now().timestamp(), 3)}
    assert len(json.dumps(row, ensure_ascii=False, separators=(",", ":"))) <= 255
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["versions"] == row["v"] and diag["versions_stamped_at"] is not None


@pytest.mark.parametrize("lovelace", [None, SimpleNamespace(), SimpleNamespace(resources=Resources([CARD], fail=True)),
                                      SimpleNamespace(resources=SimpleNamespace(async_get_info=None))])
async def test_unreadable_parts_are_left_out_and_never_stop_air_control(hass, freezer, lovelace):
    fake = Fake(hass)
    if lovelace is not None:
        hass.data["lovelace"] = lovelace
    await _setup(hass, freezer, mode="active", pm=20, fan=(AUTO, "sleep"))  # no Winix integration installed here
    (row,) = fake.rows("start")
    assert row["v"] == {"ha": HA_VERSION, "air_control": MANIFEST}
    await _poll(hass, freezer, fan=(AUTO, "sleep"))
    assert len(fake.calls()) == 1 and fake.rows("plan")  # everything else runs


async def test_a_failing_log_write_doesnt_stop_the_other_rooms_start_rows(hass, freezer, monkeypatch):
    fake = Fake(hass)
    calls = {"n": 0}
    real = coordinator.AirControl._log

    async def flaky(self, room, entry, **kw):
        if json.loads(entry)["t"] == "start" and calls["n"] == 0:
            calls["n"] += 1
            raise RuntimeError("input_text unavailable")
        return await real(self, room, entry, **kw)

    monkeypatch.setattr(coordinator.AirControl, "_log", flaky)
    await _setup(hass, freezer, mode="shadow", pm=20)
    assert calls["n"] == 1 and fake.rows("start") == []  # one room here: its row failed, logged, nothing raised
    assert fake.rows("plan")


async def test_restamped_daily_and_when_a_resource_version_changes(hass, freezer, winix):
    fake = Fake(hass)
    res = Resources([CARD, SWIPE])
    hass.data["lovelace"] = SimpleNamespace(resources=res)
    await _setup(hass, freezer, mode="shadow", pm=2)
    assert len(fake.rows("start")) == 1
    for _ in range(3):  # hourly checks, nothing changed: no new row
        freezer.tick(3600)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert len(fake.rows("start")) == 1
    res.urls = [CARD.replace("0.25.0-beta.3", "0.25.0-beta.4"), SWIPE]  # the card updated (no restart)
    freezer.tick(3600)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    rows = fake.rows("start")
    assert len(rows) == 2 and rows[-1]["v"]["card"] == "0.25.0-beta.4" and rows[-1]["v"]["swipe"] == "1.16.3-bd.4"
    for _ in range(24):  # a day later, nothing changed: stamped again (the recorder keeps 10 days)
        freezer.tick(3600)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert len(fake.rows("start")) == 3 and fake.rows("start")[-1]["v"] == rows[-1]["v"]


# ---------- review of beta.4: M1 (a budget stop blocks only the stopped speed), M2 (the release is retried) ----------
async def _stop_medium(hass, freezer, fake) -> None:
    """A purifier that never takes Medium: the first send, 4 resends, then Winix's Auto stands in for Medium."""
    for _ in range(40):
        await _poll(hass, freezer)
        if len(fake.calls()) == 6:
            break
    assert fake.calls()[-1] == {"entity_id": LR["fan"], "mode": "auto", "plasmawave": False}


async def test_after_a_budget_stop_an_alerts_turbo_and_plasmawave_off_still_go_out(hass, freezer):  # M1, owner
    fake = Fake(hass)
    entry = await _setup(hass, freezer, options={"notify": "notify.mobile_app_phone"})
    await _stop_medium(hass, freezer, fake)
    for _ in range(4):  # Auto holds; Medium stays stopped
        await _poll(hass, freezer)
    assert len(fake.calls()) == 6 and _attrs(hass)["exec_reason"] == "budget"
    await _poll(hass, freezer, fan=("Auto", "low"))  # PlasmaWave came on (Winix's cloud, or a power blip)
    await _poll(hass, freezer, fan=("Auto", "low"))
    await _poll(hass, freezer, fan=("Auto", "low"))
    assert fake.calls()[-1] == {"entity_id": LR["fan"], "mode": "auto", "plasmawave": False}  # still sent
    hass.states.async_set(ALERT, "Very high")  # an alert: Turbo is another request
    for _ in range(3):
        await _poll(hass, freezer)
    assert fake.calls()[-1] == {"entity_id": LR["fan"], "mode": "manual", "airflow": "turbo", "plasmawave": False}
    assert _room(entry).exec.budget_key == "manual:medium"


@pytest.mark.parametrize("recovers", [True, False])
async def test_a_failed_auto_release_is_retried_and_noted_only_after_its_outcome(hass, freezer, recovers):  # M2
    fake = Fake(hass)  # a purifier stuck at Manual · Low: it takes neither Medium nor (while Winix fails) Auto
    await _setup(hass, freezer, fan=(MAN, "low"), options={"notify": "notify.mobile_app_phone"})
    for _ in range(40):
        await _poll(hass, freezer, fan=(MAN, "low"))
        if len(fake.calls()) == 5:  # the 4th resend went out; the release is next
            break
    fake.ok, fake.error = False, "timeout"
    for _ in range(40):
        await _poll(hass, freezer, fan=(MAN, "low"))
        autos = [c for c in fake.calls() if c.get("mode") == "auto"]
        if recovers and len(autos) == 2:
            fake.ok, fake.error = True, None  # Winix is back for the third try
        if len(autos) == 3:
            break
    await _poll(hass, freezer, fan=(AUTO, "low") if recovers else (MAN, "low"))
    autos = [c for c in fake.calls() if c.get("mode") == "auto"]
    assert len(autos) == 3 and all(c.get("airflow") is None for c in fake.calls()[5:])  # never Medium meanwhile
    for _ in range(6):  # nothing more: the release held, or its tries are used up
        await _poll(hass, freezer, fan=(AUTO, "low") if recovers else (MAN, "low"))
    assert len([c for c in fake.calls() if c.get("mode") == "auto"]) == 3
    (note,) = fake.notes
    if recovers:
        assert "It's back on Winix Auto" in note["message"]
    else:
        assert "couldn't put it back on Winix Auto (Winix timeout)" in note["message"]


# ---------- 0.10.0-beta.7: the Winix fork's command state machine is required, and read under our own id ----------
async def test_an_older_winix_fork_raises_a_repair_and_sends_nothing(hass, freezer):
    from homeassistant.helpers import issue_registry as ir

    fake = Fake(hass)
    await _setup(hass, freezer, fan=(AUTO, "sleep"))
    for _ in range(3):  # a fork without command_state / command_outcome / command_id
        freezer.tick(30)
        hass.states.async_set(LR["fan"], "on", {"preset_mode": AUTO, "airflow": "sleep"})
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    issue = ir.async_get(hass).async_get_issue("air_control", "winix_fork_required")
    assert issue is not None and issue.translation_placeholders == {"purifiers": LR["fan"]}
    assert fake.calls() == [] and _attrs(hass)["exec_reason"] == "fork_required"
    await _poll(hass, freezer, fan=(AUTO, "sleep"))  # the fork is updated: the attributes appear
    assert ir.async_get(hass).async_get_issue("air_control", "winix_fork_required") is None


async def test_the_forks_verdict_is_read_under_our_own_context_id(hass, freezer):
    fake = Fake(hass)
    entry = await _setup(hass, freezer, fan=(AUTO, "sleep"))
    await _poll(hass, freezer, fan=(AUTO, "sleep"))
    (cmd,) = fake.rows("cmd")
    assert _room(entry).exec.send_id == cmd["cid"] == FORK.cmd[LR["fan"]][0]  # the fork's command_id is our send's
    FORK.override = ("settled", "changed", cmd["cid"])  # a later wrong report: someone set High
    await _report(hass, freezer, MAN, "high")
    assert _attrs(hass)["hold_until"] is not None and len(fake.calls()) == 1


async def test_a_changed_verdict_showing_the_state_before_our_send_is_a_dropped_command(hass, freezer):
    fake = Fake(hass)
    entry = await _setup(hass, freezer, fan=(AUTO, "sleep"))
    await _poll(hass, freezer, fan=(AUTO, "sleep"))
    FORK.override = ("settled", "changed", fake.rows("cmd")[0]["cid"])  # the routine report came late: still Auto · Sleep
    await _report(hass, freezer, AUTO, "sleep")
    await _report(hass, freezer, AUTO, "sleep")
    assert _attrs(hass)["hold_until"] is None and _room(entry).exec_days["2026-12-04"]["not_applied"] == 1
    assert len(fake.calls()) == 2  # not applied: resent


# ---------- beta.7, owner decisions: a silent purifier's note, the hourly ceiling's note, the night window ----------
async def test_a_silent_purifier_gets_a_quick_resend_two_more_then_one_note(hass, freezer):
    fake = Fake(hass)
    FORK.miss = "no_report"  # the purifier makes no report at all
    entry = await _setup(hass, freezer, fan=(AUTO, "sleep"), options={"notify": "notify.mobile_app_phone"})
    for _ in range(40):  # 20 min of polls showing the same old state
        await _poll(hass, freezer, fan=(AUTO, "sleep"))
    assert fake.calls() == [{"entity_id": LR["fan"], **MED}] * 4  # ours, a quick resend, then two more 6 min apart
    (note,) = fake.notes
    assert note["message"].startswith("Can't reach the Living Room purifier") and _attrs(hass)["exec_reason"] == "silent"
    day = _room(entry).exec_days["2026-12-04"]
    assert day["budget_hits"] == 0 and _room(entry).exec.resends == ()


async def test_the_hourly_ceiling_notes_once(hass, freezer):
    fake = Fake(hass)
    entry = await _setup(hass, freezer, fan=(AUTO, "sleep"), options={"notify": "notify.mobile_app_phone"})
    room = _room(entry)
    now = dt_util.now()
    room.exec = replace(room.exec, sends_hour=tuple(now - timedelta(minutes=30) for _ in range(20)))
    for _ in range(4):
        await _poll(hass, freezer, fan=(AUTO, "sleep"))
    assert fake.calls() == [] and _attrs(hass)["exec_reason"] == "ceiling"
    (note,) = fake.notes
    assert "20 commands this hour" in note["message"]


async def test_a_bedrooms_night_is_dark_by_its_light_sensor_else_the_clock(hass, freezer):
    Fake(hass)
    entry = await _setup(hass, freezer, mode="shadow", pm=2)
    coord, room = entry.runtime_data, _room(entry)
    evening = dt_util.as_local(dt_util.parse_datetime("2026-12-05T04:55:00+00:00"))  # 20:55 local
    late = evening.replace(hour=23, minute=30)
    assert not coord._bedroom_night(room, late)  # not a bedroom
    room.conf.bedroom = True
    room.state = replace(room.state, dark_night=None)  # no light reading: the clock
    assert not coord._bedroom_night(room, evening) and coord._bedroom_night(room, late)
    room.state = replace(room.state, dark_night=True)  # dark at 20:55: night
    assert coord._bedroom_night(room, evening)
    assert not coord._bedroom_night(room, evening.replace(hour=14))  # dark at 14:00: day (night hours 19:00-09:00)
    room.state = replace(room.state, dark_night=False)  # lit at 23:30: not night
    assert not coord._bedroom_night(room, late)


async def test_the_fork_repair_is_removed_on_unload(hass, freezer):
    from homeassistant.helpers import issue_registry as ir

    Fake(hass)
    entry = await _setup(hass, freezer, fan=(AUTO, "sleep"))
    freezer.tick(30)
    hass.states.async_set(LR["fan"], "on", {"preset_mode": AUTO, "airflow": "sleep"})  # an older fork
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ir.async_get(hass).async_get_issue("air_control", "winix_fork_required") is not None
    await hass.config_entries.async_unload(entry.entry_id)
    assert ir.async_get(hass).async_get_issue("air_control", "winix_fork_required") is None


async def test_the_rules_reason_and_the_bedroom_night_reach_the_executor(hass, freezer, monkeypatch):
    seen = {}
    real = coordinator.exec_step

    def spy(*a, **kw):
        seen.update(kw)
        return real(*a, **kw)

    monkeypatch.setattr(coordinator, "exec_step", spy)
    Fake(hass)
    await _setup(hass, freezer, pm=20)
    assert seen["target_why"] == "raise" and seen["night"] is False
    assert _attrs(hass)["quiet"] is False


async def test_an_unreachable_purifier_gets_nothing_sent_and_no_note_until_it_reports(hass, freezer):  # #47, review M1
    fake = Fake(hass, ok=True)
    await _setup(hass, freezer, fan=(AUTO, "sleep"), options={"notify": "notify.mobile_app_phone"})
    for _ in range(6):  # 3 min: the cloud says connected: false, so the fork makes the fan unavailable
        freezer.tick(30)
        hass.states.async_set(LR["fan"], "unavailable", {})
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert fake.notes == [] and fake.calls() == []  # offline-alerts (30 min) is the only offline note
    await _poll(hass, freezer, fan=(AUTO, "sleep"))  # back
    await _poll(hass, freezer, fan=(AUTO, "sleep"))
    assert len(fake.calls()) == 1 and fake.notes == []  # sending again
