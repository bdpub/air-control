"""executor.py: table tests for "satisfied", then one test per rule of the v4.1 design (§3–§4, §6, §8), and the
"not applied" rule after our send with the Auto release on a budget stop (0.10.0-beta.4: M4, M5, issue #30).

A `Drive` steps the executor like the coordinator does: `report(s, …)` is a new poll of the purifier at T0 + s
seconds (a new `last_reported`, the fan possibly changed), `tick(s)` a step without a new report (a sensor change or
the minute tick)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.air_control.executor import (
    ACTIVE, FALLBACK, FORK_VERIFY_S, OFF, RELEASE_TRIES, SHADOW, URGENT_SILENT_S, VERDICT_WINDOW_S, Action, ExecState, FanObs, LegacyCmd, Report,
    fresh, from_dict, legacy_from_row, mark_sent, mismatch, parse_preset, request_for, restarted, satisfied, send_done,
    step, to_dict,
)
from custom_components.air_control.model import RoomObs, RoomState, Snapshot, Speed
from custom_components.air_control.rules import decide

A, M, H, T = Speed.AUTO, Speed.MEDIUM, Speed.HIGH, Speed.TURBO
TZ = timezone(timedelta(hours=-8))
T0 = datetime(2026, 12, 4, 21, 0, tzinfo=TZ)
HOLD = 30 * 60


def r(preset: str | None = "manual", airflow: str | None = "medium", plasma: bool | None = False, on: bool = True) -> Report:
    return Report(on, preset, airflow, plasma)


AUTO_LOW, AUTO_HIGH, AUTO_SLEEP = r("auto", "low"), r("auto", "high"), r("auto", "sleep")
MAN_MED, MAN_HIGH, MAN_TURBO, MAN_LOW = r(airflow="medium"), r(airflow="high"), r(airflow="turbo"), r(airflow="low")
OFF_MED = r(airflow="medium", on=False)
REQ_AUTO = {"mode": "auto", "plasmawave": False}
REQ_MED = {"mode": "manual", "airflow": "medium", "plasmawave": False}
REQ_HIGH = {"mode": "manual", "airflow": "high", "plasmawave": False}
REQ_TURBO = {"mode": "manual", "airflow": "turbo", "plasmawave": False}


class Drive:
    def __init__(self, fan: Report, target: Speed = A, mode: str = ACTIVE, st: ExecState | None = None) -> None:
        self.st = st or ExecState(mode=mode)
        self.fan, self.target, self.mode, self.urgent, self.available = fan, target, mode, False, True
        self.reported: datetime | None = None
        self.log: list[tuple[int, Action]] = []
        self.legacy: tuple[LegacyCmd, ...] = ()
        self.source: str | None = None  # the fork's state_source (poll | optimistic)
        self.rsc: int | None = None  # the fork's reports_since_command

    def _step(self, s: int) -> Action:
        f = self.fan
        obs = (FanObs(self.available, self.reported, f.on, f.preset, f.airflow, f.plasmawave, self.source, self.rsc)
               if self.available else FanObs(False))
        self.st, a = step(self.st, self.target, self.urgent, obs, self.mode, T0 + timedelta(seconds=s), legacy=self.legacy)
        self.log.append((s, a))
        return a

    def report(self, s: int, fan: Report | None = None, **kw) -> Action:
        self.fan = fan or self.fan
        self.reported = T0 + timedelta(seconds=s)
        self.__dict__.update(kw)
        return self._step(s)

    def tick(self, s: int, **kw) -> Action:
        self.__dict__.update(kw)
        return self._step(s)

    def sends(self) -> list[tuple[int, dict]]:
        return [(s, a.payload) for s, a in self.log if a.kind == "send"]

    def kinds(self) -> list[str]:
        return [a.kind for _, a in self.log if a.kind != "none"]


def settled(fan: Report, target: Speed, req: dict | None = None, mode: str = ACTIVE) -> Drive:
    """A room whose last request (sent long ago) is `req` and whose purifier has reported `fan` twice (the last at
    T0 - 30 s), judged against nothing yet: the next step decides."""
    st = ExecState(mode=mode, last_reported=T0 - timedelta(seconds=30), prev=fan, recent=(fan, fan), last_request=req,
                   sent_at=T0 - timedelta(hours=2) if req else None)
    d = Drive(fan, target, mode=mode, st=st)
    d.reported = st.last_reported
    return d


# ---------- reading the purifier ----------
@pytest.mark.parametrize("preset_mode, out", [
    ("Auto", ("auto", True)), ("Auto (PlasmaWave off)", ("auto", False)), ("Manual", ("manual", True)),
    ("Manual (PlasmaWave off)", ("manual", False)), ("Sleep", ("sleep", None)), (None, (None, None)), ("", (None, None)),
])
def test_parse_preset(preset_mode, out):
    assert parse_preset(preset_mode) == out


# ---------- satisfied: target x Auto/Manual/Sleep x airflow x PlasmaWave x on ----------
@pytest.mark.parametrize("target, rep, ok", [
    (A, AUTO_LOW, True), (A, AUTO_SLEEP, True), (A, AUTO_HIGH, True),  # Auto: any airflow
    (A, MAN_MED, False), (A, r("sleep", "sleep", None), False),
    (A, r("auto", "low", True), False), (A, r("auto", "low", on=False), False),
    (M, MAN_MED, True), (M, MAN_HIGH, False), (M, MAN_LOW, False),  # Manual: exactly
    (M, r("auto", "medium"), True), (M, AUTO_HIGH, True), (M, r("auto", "turbo"), True),  # Winix Auto: at least
    (M, AUTO_LOW, False), (M, AUTO_SLEEP, False), (M, r("sleep", "sleep", None), False),
    (H, AUTO_HIGH, True), (H, r("auto", "medium"), False), (H, MAN_HIGH, True), (H, MAN_TURBO, False),
    (T, r("auto", "turbo"), True), (T, AUTO_HIGH, False), (T, MAN_TURBO, True),
    (M, r(airflow="medium", plasma=True), False), (M, OFF_MED, False), (T, r("auto", "turbo", True), False),
    (M, r(None, None, None), False),
])
def test_satisfied(target, rep, ok):
    assert satisfied(target, rep) is ok


def test_request_is_the_whole_target():
    assert request_for(A, MAN_MED) == REQ_AUTO
    assert request_for(H, AUTO_LOW) == REQ_HIGH
    assert request_for(M, OFF_MED) == {"on": True, **REQ_MED}
    assert list(request_for(M, OFF_MED))[0] == "on"


# ---------- reports ----------
def test_two_reports_before_sending_and_a_sensor_step_is_not_a_report():
    d = Drive(MAN_MED, A)
    assert d.report(0).reason == "waiting"  # one unsatisfied report
    assert d.tick(10).reason == "waiting"  # a PM2.5 change: no new last_reported
    assert d.tick(20).reason == "waiting"
    a = d.report(30)
    assert (a.kind, a.reason, a.payload) == ("send", "two_reports", REQ_AUTO)


def test_first_report_is_a_baseline_even_when_it_differs():
    d = Drive(MAN_HIGH, M)
    assert d.report(0).reason == "waiting"  # nothing to compare with: not a change, not a person
    assert d.st.cand is None


def test_a_new_target_sends_at_once_when_two_reports_already_disagree():
    d = settled(AUTO_LOW, A)
    assert d.tick(0).reason == "satisfied"
    a = d.tick(5, target=M)  # the rules raise between two polls
    assert (a.kind, a.payload) == ("send", REQ_MED)


def test_a_half_updated_report_is_not_applied_never_a_person_and_pending_ends_at_the_first_full_match():
    d = settled(AUTO_LOW, M)
    assert d.tick(0).kind == "send" and d.st.pending
    a = d.report(30, r("manual", "low"))  # mode new, airflow old, 30 s after the call: never a person; not judged yet
    assert (a.kind, a.reason, a.not_applied) == ("none", "waiting", False) and d.st.cand is None and d.st.pending
    a = d.report(60, MAN_MED)  # the next poll shows it after all: no resend
    assert a.reason == "satisfied" and not d.st.pending and not d.st.not_applied
    assert d.kinds() == ["send"]  # no resend, no hold


def test_a_persons_manual_change_while_our_auto_is_pending_is_not_ours():
    d = settled(MAN_MED, A)
    assert d.tick(0).payload == REQ_AUTO
    assert d.report(30, r("auto", "medium")).reason == "satisfied"  # ours: Auto (Winix picks the airflow)
    d2 = settled(MAN_MED, A)
    d2.tick(0)
    assert d2.report(30, MAN_HIGH).reason == "checking"  # Manual at a new airflow: neither ours nor what it was


def test_unchanged_reports_after_a_send_resend_once_spacing_allows():
    d = settled(AUTO_LOW, M)
    d.tick(0)
    assert d.report(20).reason == "waiting"
    assert d.report(50).reason == "spacing"  # two unsatisfied reports, but only 50 s since the send
    assert d.tick(60).reason == "fork_verify"  # 60 s since the send; a speed: the fork verifies it first (beta.5)
    assert d.report(80).reason == "fork_verify"
    a = d.report(90)
    assert (a.kind, a.reason, a.payload) == ("send", "resend", REQ_MED)


def test_no_resend_from_a_sensor_step_just_before_the_poll_that_shows_it():  # review S3
    d = settled(AUTO_LOW, M)
    d.reported = T0 - timedelta(seconds=2)
    d.st = replace(d.st, last_reported=d.reported)
    d.tick(58)  # sent at 58 s
    assert d.report(60).reason == "waiting"  # the old state, polled 2 s after the send
    assert d.report(90, r("manual", "low")).reason == "spacing"  # half-updated, 32 s after the send
    assert d.tick(118).reason == "fork_verify"  # a sensor step 60 s after the send: the fork's verify comes first
    assert d.report(120, MAN_MED).reason == "satisfied"
    assert len(d.sends()) == 1


# ---------- people ----------
def test_a_person_reverting_our_command_starts_a_hold():
    d = settled(AUTO_LOW, T)
    d.tick(0)  # Turbo sent
    d.report(30, MAN_TURBO)  # reported: pending ends
    assert not d.st.pending
    a = d.report(60, AUTO_LOW)  # someone pressed Auto (Apple Home, the app, the unit)
    assert a.reason == "checking"  # a change that isn't ours, seen once: no send either
    a = d.report(90)
    assert (a.kind, a.reason, a.person, a.until) == ("hold_started", "person", True, T0 + timedelta(seconds=90 + HOLD))
    assert d.report(120).reason == "hold" and d.tick(150).reason == "hold"
    assert d.sends() == [(0, REQ_TURBO)]


def test_one_odd_report_is_not_a_person():
    d = settled(MAN_MED, M, REQ_MED)
    assert d.report(0, MAN_HIGH).reason == "checking"
    assert d.report(30, MAN_MED).reason == "satisfied"  # back: equal to our request
    assert d.st.hold_until is None and d.kinds() == []


def test_winix_auto_moving_its_airflow_is_not_a_person():
    d = settled(AUTO_HIGH, M)  # Winix's Auto at High satisfies Medium ("at least")
    assert d.report(0).reason == "satisfied"
    assert d.report(30, AUTO_LOW).reason == "waiting"  # it dropped: not a change a person made
    a = d.report(60)
    assert (a.kind, a.payload) == ("send", REQ_MED) and d.st.hold_until is None
    d2 = settled(AUTO_LOW, A)
    for i, f in enumerate([r("auto", "medium"), AUTO_SLEEP, AUTO_HIGH, AUTO_LOW]):
        assert d2.report(30 * i, f).reason == "satisfied"
    assert d2.kinds() == []


def test_airflow_while_manual_is_a_persons_change():
    d = settled(MAN_MED, M, REQ_MED)
    d.report(0, MAN_HIGH)
    assert d.report(30).kind == "hold_started"


def test_a_report_equal_to_the_last_request_is_ours_at_any_age():
    d = settled(MAN_HIGH, M, REQ_MED)  # sent hours ago; the purifier is elsewhere
    assert d.report(0, MAN_MED).reason == "satisfied"  # a late poll showing our request: not a person
    assert d.report(30).reason == "satisfied" and d.kinds() == []


def test_unavailable_then_available_is_a_baseline():
    d = settled(MAN_MED, M, REQ_MED)
    assert d.tick(0, available=False).reason == "unavailable"
    assert d.report(30, MAN_HIGH, available=True).reason == "waiting"  # changed while away: a baseline, not a person
    assert d.st.cand is None
    a = d.report(60)
    assert (a.kind, a.reason, a.payload) == ("send", "resend", REQ_MED)
    assert d.st.hold_until is None


def test_nothing_while_unavailable():
    d = Drive(MAN_MED, A)
    d.available = False
    assert [d.tick(s).reason for s in (0, 30, 60)] == ["unavailable"] * 3


def test_the_hold_expires_then_the_target_is_sent():
    d = settled(MAN_MED, M, REQ_MED)
    d.report(0, MAN_HIGH)
    d.report(30)
    assert d.st.hold_until == T0 + timedelta(seconds=30 + HOLD)
    for s in range(60, 30 + HOLD, 30):
        assert d.report(s).reason == "hold"
    a = d.tick(30 + HOLD)
    assert (a.kind, a.reason, a.payload) == ("send", "hold_ended", REQ_MED)
    assert d.st.hold_until is None


def test_urgent_overrides_a_hold():
    d = settled(MAN_MED, M, REQ_MED)
    d.report(0, MAN_LOW)
    d.report(30)
    assert d.st.hold_until is not None
    d.target = T
    assert d.report(60).reason == "hold"
    a = d.tick(70, urgent=True)
    assert (a.kind, a.reason, a.payload) == ("send", "urgent", REQ_TURBO)


def test_a_person_during_an_alert_starts_no_hold():
    d = settled(MAN_TURBO, T, REQ_TURBO)
    d.urgent = True
    d.report(0, AUTO_LOW)
    a = d.report(30)
    assert a.person and a.kind == "send" and a.payload == REQ_TURBO  # the person is seen; the alert wins
    assert d.st.hold_until is None


def test_off_is_held_30_minutes_then_on_true():
    d = settled(MAN_MED, M, REQ_MED)
    d.report(0, OFF_MED)
    assert d.report(30).kind == "hold_started"
    for s in range(60, 30 + HOLD, 60):
        assert d.report(s).reason == "hold"  # off and quiet: no PlasmaWave send either
    a = d.tick(30 + HOLD)
    assert (a.kind, a.payload) == ("send", {"on": True, **REQ_MED})


def test_a_plasmawave_only_change_starts_no_hold():
    d = settled(MAN_MED, M, REQ_MED)
    d.report(0, r(airflow="medium", plasma=True))
    a = d.report(30)
    assert not a.person and d.st.hold_until is None
    assert (a.kind, a.payload) == ("send", REQ_MED)  # the whole target, PlasmaWave off included


def test_during_a_hold_plasmawave_on_gets_plasmawave_off_alone():
    d = settled(OFF_MED, M, REQ_MED)
    d.st = replace(d.st, hold_until=T0 + timedelta(minutes=20))  # a person switched it off
    powered = r("auto", "low", True)  # a person's power-on turns PlasmaWave on
    d.report(0, powered)
    assert d.report(30).kind == "hold_started"  # the power-on is a person's change too: the hold starts again
    a = d.tick(40)
    assert (a.kind, a.reason, a.payload) == ("send", "plasmawave", {"plasmawave": False})
    assert d.report(70, AUTO_LOW).reason == "hold"  # PlasmaWave off came from us: no new hold, the person's Auto stays
    assert d.report(100).reason == "hold" and d.kinds() == ["hold_started", "send"]


def test_after_a_plasmawave_only_send_a_persons_change_is_not_ours():  # review M2 (S4)
    d = settled(OFF_MED, M, REQ_MED)
    d.report(0, r("auto", "low", True))  # a person switches it on: PlasmaWave on
    assert d.report(30).kind == "hold_started"
    assert d.tick(40).payload == {"plasmawave": False}
    d.report(70, AUTO_LOW)  # PlasmaWave off reported: ours
    d.report(100)
    for s in range(130, 2470, 30):  # the hold ends; Medium is sent and applied
        d.report(s, MAN_MED if d.st.last_request == REQ_MED else AUTO_LOW)
    assert d.st.last_request == REQ_MED and d.st.hold_until is None
    d.st = replace(d.st, last_request={"plasmawave": False}, pending=False)  # the last request: PlasmaWave alone
    d.report(2500, MAN_HIGH)  # 40 min later someone sets High
    a = d.report(2530)
    assert a.kind == "hold_started" and a.person  # not "ours": no Auto/Medium sent over it


def test_person_needs_two_reports_and_nothing_is_sent_meanwhile():
    d = settled(MAN_MED, M, REQ_MED)
    a = d.report(0, AUTO_LOW)
    assert a.kind == "none" and a.reason == "checking"


# ---------- spacing and budget ----------
def test_sends_are_at_least_60_s_apart():
    d = settled(AUTO_LOW, M)
    d.tick(0)
    d.target = A  # the rules change their mind 30 s later; the purifier hasn't moved yet
    d.report(10)
    d.report(40)
    assert d.tick(50).reason == "satisfied"  # Auto: still satisfied, nothing to send
    d.target = H
    assert d.tick(55).reason == "spacing"
    assert d.tick(60).kind == "send"


def test_budget_counts_only_resends_of_the_same_target():
    d = settled(AUTO_LOW, T)  # a purifier that never takes the command
    s = 0
    while s < 500:
        d.report(s)
        s += 30
    sends = d.sends()
    assert [x for x, _ in sends] == [0, 90, 180, 270, 360, 450]  # the first, 4 resends, then Auto once
    assert [a.reason for _, a in d.log if a.kind == "send"] == ["two_reports"] + ["resend"] * 4 + ["budget"]
    (rel,) = [(x, a) for x, a in d.log if a.reason == "budget" and a.kind == "send"]
    assert rel[0] == 450 and rel[1].payload == REQ_AUTO and rel[1].refused == REQ_TURBO
    assert rel[1].until == T0 + timedelta(seconds=90 + 3600) and "budget_hit" not in d.kinds()
    assert d.report(600).reason == "budget" and d.report(3660).reason == "budget"  # Winix's Auto stands in
    a = d.report(3690)  # the hour since the first resend is over: the target again (after Auto: not a resend)
    assert a.kind == "send" and a.reason == "two_reports" and a.payload == REQ_TURBO


def test_ladder_steps_never_use_the_budget():
    d = settled(AUTO_LOW, M)
    for i in range(12):
        d.target = [M, H, T][i % 3]
        d.report(60 * i)
        d.report(60 * i + 30)
    assert len(d.sends()) == 12 and "budget_hit" not in d.kinds()


# ---------- modes, restart ----------
def test_a_mode_change_is_a_baseline():
    d = settled(MAN_MED, M, REQ_MED)
    d.mode = SHADOW
    d.st = replace(d.st, mode=SHADOW, hold_until=T0 + timedelta(minutes=20), pending=True)
    a = d.report(0, AUTO_LOW, mode=ACTIVE)  # the owner switches the room to active; the legacy automation's last write
    assert a.reason == "waiting" and d.st.hold_until is None and not d.st.pending and d.st.last_request is None
    assert d.st.cand is None  # not a person
    assert d.report(30).kind == "send"  # two reports after the switch


@pytest.mark.parametrize("mode", [OFF, FALLBACK])
def test_off_and_fallback_rooms_do_nothing(mode):
    d = Drive(MAN_HIGH, A, mode=mode)
    assert [d.report(s).reason for s in (0, 30, 60, 90)] == [mode] * 4
    a = d.report(120, mode=ACTIVE)  # leaving fallback: a baseline
    assert a.reason == "waiting"
    assert d.report(150).kind == "send"


def test_restart_keeps_the_request_hold_and_budget():
    d = settled(MAN_TURBO, T, REQ_TURBO)
    d.st = replace(d.st, hold_until=T0 + timedelta(minutes=10), resends=((T0, "manual:turbo"),), budget_key="x", person_at=T0,
                   budget_until=T0 + timedelta(minutes=50), pending=True, before=AUTO_LOW, cand=MAN_HIGH, cand_from=MAN_TURBO)
    assert from_dict(to_dict(d.st)) == d.st
    st = restarted(from_dict(to_dict(d.st)))
    assert (st.last_request, st.hold_until, st.resends, st.budget_key) == (REQ_TURBO, d.st.hold_until, d.st.resends, "x")
    assert st.prev is None and st.recent == () and st.cand is None and st.last_reported == d.st.last_reported
    d2 = Drive(MAN_TURBO, T, st=replace(st, hold_until=None))
    assert d2.report(0).reason == "satisfied"  # a report equal to our request, after the restart: ours
    assert not d2.st.pending and d2.st.cand is None


def test_restart_waits_for_two_reports():
    d = Drive(MAN_HIGH, M, st=restarted(ExecState(mode=ACTIVE, last_request=REQ_MED, sent_at=T0 - timedelta(hours=1))))
    assert d.report(0).reason == "waiting"
    assert d.report(30).kind == "send"


def test_an_empty_saved_state_loads():
    assert from_dict({}) == ExecState()


# ---------- shadow: the legacy writers and no repeats (review M1) ----------
@pytest.mark.parametrize("row, out", [
    ('{"t":"cmd","req":"high","pm":21.0,"op":"ge","lim":15,"ref":"WHO","by":"pm25_auto","at":1796442300}', ("high", 1796442300)),
    ('{"t":"cmd","req":"Turbo","why":"PM2.5 very high alert, 114 µg/m³","by":"Air quality alerts","at":1796441729}', ("turbo", 1796441729)),
    ('{"t":"cmd","req":"plasmawave_off","why":"plasmawave","by":"pm25_auto","at":1796356208}', ("plasmawave_off", 1796356208)),
    ('{"t":"cmd","req":"medium","by":"air_control","at":1}', None),
    ('{"t":"cmd","req":"auto","by":"watchdog","at":1}', None),
    ('{"t":"plan","req":"turbo","by":"air_control","mode":"shadow","at":1}', None),
    ('{"t":"chg","from":"Auto","to":"Manual","src":"","at":1}', None),
    ('{"t":"cmd","req":"high","by":"pm25_auto"}', None), ("not json", None), ("", None), (None, None),
])
def test_legacy_from_row(row, out):
    c = legacy_from_row(row)
    assert (c.req, int(c.at.timestamp())) == out if out else c is None


def test_a_legacy_change_is_neither_a_person_nor_a_hold():
    d = settled(AUTO_LOW, M, mode=SHADOW)
    assert d.tick(0).payload == REQ_MED  # would-send Medium
    d.legacy = (LegacyCmd("high", T0 + timedelta(seconds=20)),)  # the legacy automation: High (its own thresholds)
    assert d.report(20, MAN_HIGH).reason == "checking"
    a = d.report(50)
    assert a.legacy and not a.person and a.kind == "none" and d.st.hold_until is None
    assert d.report(80).reason == "legacy"  # nothing recorded against the legacy write while the target is the same
    d.target = H
    assert d.tick(90).reason == "satisfied"  # the rules now want High: what the legacy automation did
    d.target = M
    assert d.tick(100).kind == "send"  # the target changed back: recorded again
    assert d.st.legacy_target is None and d.kinds() == ["send", "send"]


def test_shadow_doesnt_repeat_an_unapplied_would_send():
    d = settled(AUTO_LOW, M, mode=SHADOW)
    assert d.tick(0).kind == "send"
    assert [d.report(s).reason for s in (30, 60, 90, 120, 150)] == ["waiting"] + ["would_repeat"] * 4
    assert len(d.sends()) == 1 and d.st.resends == () and "budget_hit" not in d.kinds()


def test_the_alert_scripts_row_is_logged_after_the_change():
    d = settled(AUTO_LOW, T, REQ_TURBO, mode=SHADOW)
    d.report(0, MAN_TURBO)
    d.legacy = (LegacyCmd("turbo", T0 + timedelta(seconds=40)),)  # 'Turbo', logged 40 s after the change
    assert d.report(30).reason == "satisfied"  # equal to our request: ours anyway
    d2 = settled(AUTO_LOW, A, mode=SHADOW)
    d2.report(0, MAN_TURBO)
    d2.legacy = (LegacyCmd("turbo", T0 + timedelta(seconds=40)),)
    assert d2.report(30).legacy and d2.st.hold_until is None


@pytest.mark.parametrize("mode, when_s, legacy", [(SHADOW, 200, False), (SHADOW, -170, True), (ACTIVE, 0, False)])
def test_legacy_needs_a_row_within_3_minutes_and_shadow(mode, when_s, legacy):
    d = settled(MAN_MED, M, REQ_MED, mode=mode)
    d.legacy = (LegacyCmd("high", T0 + timedelta(seconds=when_s)),)
    d.report(0, MAN_HIGH)
    a = d.report(30)
    assert a.legacy is legacy and (a.kind == "hold_started") is (not legacy)


def test_shadow_records_a_target_again_after_a_report_satisfied_it():
    d = settled(AUTO_LOW, M, mode=SHADOW)
    assert d.tick(0).kind == "send"
    d.report(30, r("auto", "high"))  # Winix's own Auto climbs: satisfied ("at least")
    d.report(60)
    d.report(90, AUTO_LOW)  # and drops again
    a = d.report(120)
    assert (a.kind, a.reason) == ("send", "two_reports")  # recorded again, as a new would-send (no budget in shadow)
    assert d.st.resends == ()


def _event(shadow_legacy: bool, mode: str) -> tuple[dict[str, int], list[tuple[int, str]]]:
    """Review S1: PM2.5 3 for 5 min, 18 for 70 min, 3 for 30 min; a reading a minute, a poll every 30 s. With
    `shadow_legacy`, the legacy automation writes as it does today (High >= 15, Turbo >= 25, Auto < 10: a cmd row, then
    the change, reported at once by its optimistic write); otherwise the purifier takes each would-send at its next
    poll (the executor as the only writer)."""
    readings = [3.0] * 5 + [18.0] * 70 + [3.0] * 30
    fan, reported, apply = AUTO_LOW, T0, None
    rs = RoomState(fresh=False, entered_at=T0 - timedelta(hours=1))
    ex = ExecState(mode=mode, last_reported=T0, prev=fan, recent=(fan, fan))
    rows: list[LegacyCmd] = []
    counts = dict.fromkeys(("would_send", "holds", "budget_hits", "persons", "legacy"), 0)
    sends = []
    for sec in range(0, len(readings) * 60, 15):
        now = T0 + timedelta(seconds=sec)
        pm = readings[sec // 60]
        if sec % 60 == 0 and shadow_legacy:
            want = "turbo" if pm >= 25 else "high" if pm >= 15 else "auto" if pm < 10 else None
            if want and want != ("auto" if fan.preset == "auto" else fan.airflow):
                rows.append(LegacyCmd(want, now))
                fan, reported = (AUTO_LOW if want == "auto" else r(airflow=want)), now
        if sec % 30 == 15:
            if apply is not None:
                fan, apply = apply, None
            reported = now
        _, rs = decide(Snapshot(now=now, room=RoomObs(pm25=pm)), rs)
        obs = FanObs(True, reported, fan.on, fan.preset, fan.airflow, fan.plasmawave)
        ex, a = step(ex, rs.speed, False, obs, mode, now, legacy=tuple(rows))
        counts["would_send"] += a.kind == "send"
        counts["holds"] += a.kind == "hold_started"
        counts["budget_hits"] += a.kind == "budget_hit"
        counts["persons"] += a.person
        counts["legacy"] += a.legacy
        if a.kind == "send":
            sends.append((sec, a.payload.get("airflow") or a.payload["mode"]))
            if not shadow_legacy:
                apply = AUTO_LOW if a.payload["mode"] == "auto" else r(airflow=a.payload["airflow"])
    return counts, sends


def test_review_s1_shadow_counters_match_the_executor_alone():
    alone, alone_sends = _event(shadow_legacy=False, mode=ACTIVE)
    assert alone == {"would_send": 2, "holds": 0, "budget_hits": 0, "persons": 0, "legacy": 0}
    assert [w for _, w in alone_sends] == ["medium", "auto"]
    shadow, shadow_sends = _event(shadow_legacy=True, mode=SHADOW)
    # the legacy writer's High and Auto are recognised (2), nothing is a person or a hold, Medium is recorded once.
    # The difference: no Auto would-send, because the legacy automation had already put the purifier in Auto
    # (at PM2.5 < 10) by the time the rules stepped down, so there was nothing left to send. (Without the
    # "nothing against a legacy write" rule there'd be a spurious Auto in the minute the legacy automation raises
    # before the rules do.)
    assert shadow == {"would_send": 1, "holds": 0, "budget_hits": 0, "persons": 0, "legacy": 2}
    assert [w for _, w in shadow_sends] == ["medium"]
    assert shadow_sends[0][0] - alone_sends[0][0] <= 60


# ---------- active rooms: the send carried out by the coordinator (defer, busy, mark_sent) ----------
def _obs(rep: Report, at: datetime) -> FanObs:
    return FanObs(True, at, rep.on, rep.preset, rep.airflow, rep.plasmawave)


def test_defer_returns_the_send_without_recording_it():
    d = settled(AUTO_LOW, M)
    st, a = step(d.st, M, False, _obs(AUTO_LOW, d.reported), ACTIVE, T0, defer=True)
    assert (a.kind, a.payload) == ("send", REQ_MED) and st == d.st  # last_request only once the coordinator records it
    st2 = mark_sent(st, REQ_MED, T0)
    assert st2.last_request == REQ_MED and st2.pending and st2.recent == () and st2.before == AUTO_LOW and st2.unmet


def test_busy_waits_instead_of_stacking_and_still_takes_reports_in():
    d = settled(AUTO_LOW, M)
    st, a = step(d.st, M, False, _obs(AUTO_LOW, T0), ACTIVE, T0, busy=True)
    assert (a.kind, a.reason, a.report) == ("none", "sending", True) and st.last_reported == T0 and st.last_request is None


def test_only_a_resend_whose_call_returned_ok_uses_the_budget():  # send review M2
    st = replace(settled(AUTO_LOW, M, REQ_MED).st, sent_at=T0 - timedelta(minutes=5), last_ok="manual:medium")
    assert mark_sent(st, REQ_MED, T0).counting and mark_sent(st, REQ_MED, T0).resends == ()  # not before it returns
    assert send_done(mark_sent(st, REQ_MED, T0), REQ_MED, True, T0).resends == ((T0, "manual:medium"),)
    failed = send_done(mark_sent(st, REQ_MED, T0), REQ_MED, False, T0)
    assert failed.resends == () and failed.failed and failed.last_ok == ""
    again = send_done(mark_sent(failed, REQ_MED, T0), REQ_MED, True, T0)
    assert again.resends == ()  # after a failure the purifier never got it: not "changing back"
    assert mark_sent(st, REQ_MED, T0, shadow=True).counting is False
    assert mark_sent(st, REQ_HIGH, T0).counting is False  # a different request: a ladder step


def test_send_done_spaces_from_the_calls_end_and_drops_reports_from_during_it():  # send review S2
    st = mark_sent(settled(AUTO_LOW, M).st, REQ_MED, T0)
    st = replace(st, recent=(AUTO_LOW, AUTO_LOW))  # two reports came in during an 80 s call
    done = send_done(st, REQ_MED, True, T0 + timedelta(seconds=80))
    assert done.sent_at == T0 + timedelta(seconds=80) and done.recent == ()


def test_a_success_after_failures_clears_the_budget():
    st = replace(settled(AUTO_LOW, M).st, failed=True, budget_key="manual:high", budget_until=T0 + timedelta(minutes=30))
    done = send_done(mark_sent(st, REQ_MED, T0), REQ_MED, True, T0)
    assert (done.budget_key, done.budget_until, done.failed) == ("", None, False)


def test_an_urgent_send_ends_a_persons_hold():  # send review S1
    st = replace(settled(MAN_LOW, T).st, hold_until=T0 + timedelta(minutes=25))
    assert mark_sent(st, REQ_TURBO, T0, urgent=True).hold_until is None
    assert mark_sent(st, {"plasmawave": False}, T0).hold_until == st.hold_until
    d = settled(MAN_LOW, T)
    d.st = replace(d.st, hold_until=T0 + timedelta(minutes=25))
    assert d.tick(0, urgent=True).reason == "urgent" and d.st.hold_until is None
    d.urgent, d.target = False, M  # the alert ends: back to the rules' target, not Turbo until the hold would end
    d.report(30, MAN_TURBO)
    d.report(60)
    assert d.sends()[-1] == (60, REQ_MED)


def test_budget_hit_on_auto_itself_carries_the_refused_request_and_stops_only_it():
    d = settled(MAN_MED, A)  # a purifier that never takes Auto: no Auto release to fall back to
    s = 0
    while s < 400:
        d.report(s)
        s += 30
    (hit,) = [a for _, a in d.log if a.kind == "budget_hit"]
    assert hit.payload == REQ_AUTO and hit.refused == REQ_AUTO and d.st.budget_key == "auto"
    d.target = M  # another target is not stopped
    assert d.report(420).reason == "satisfied"


# ---------- not applied after our send (0.10.0-beta.4: M4 owner decision, M5; issue #30) ----------
@pytest.mark.parametrize("req, rep, out", [
    (REQ_MED, MAN_LOW, True), (REQ_HIGH, MAN_LOW, True), (REQ_TURBO, MAN_HIGH, True), (REQ_HIGH, MAN_MED, True),
    (REQ_MED, MAN_MED, False),  # applied
    (REQ_MED, AUTO_LOW, False), (REQ_MED, r("sleep", "sleep", None), False), (REQ_MED, r(airflow="low", on=False), False),
    (REQ_AUTO, MAN_LOW, False), (REQ_AUTO, AUTO_LOW, False),  # Auto: any airflow is Winix's own
    ({"plasmawave": False}, MAN_LOW, False), (None, MAN_LOW, False), (REQ_MED, r(airflow=None), False),
])
def test_mismatch_is_our_mode_at_another_speed(req, rep, out):
    assert mismatch(req, rep) is out


@pytest.mark.parametrize("before, rep, after_s, rsc, out", [
    (AUTO_SLEEP, MAN_LOW, 30, None, True),  # no count (restart, rollback): a change since the send is fresh
    (AUTO_SLEEP, MAN_LOW, 1.5, None, True),  # ... at any time after the call returned (no fixed margin, beta.5)
    (AUTO_SLEEP, MAN_LOW, 1.5, 1, True),  # counted by Winix: fresh at once (first reports reached HA 1.5-32 s after)
    (AUTO_SLEEP, MAN_LOW, 30, 0, False),  # counted 0 (fork beta.3 counts from the request's start): no report yet
    (AUTO_SLEEP, MAN_LOW, 2, 1, True),
    (MAN_LOW, MAN_LOW, 30, None, False),  # no change since the send and not counted: not judged
    (MAN_LOW, MAN_LOW, 30, 0, False),
    (MAN_LOW, MAN_LOW, 30, 2, True),
    (AUTO_SLEEP, MAN_LOW, -5, 2, False),  # before the call returned (its count is the previous command's)
])
def test_fresh_is_time_and_change_after_the_call_confirmed_by_reports_since_command(before, rep, after_s, rsc, out):
    st = ExecState(mode=ACTIVE, before=before, last_request=REQ_HIGH, pending=True, done_at=T0)
    assert fresh(st, rep, T0 + timedelta(seconds=after_s), rsc) is out
    assert fresh(replace(st, in_flight=True, done_at=None), rep, T0 + timedelta(seconds=after_s), 2) is False


@pytest.mark.parametrize("target, landed", [(M, MAN_LOW), (H, MAN_LOW), (T, MAN_LOW), (H, MAN_MED), (T, MAN_HIGH)])
def test_issue_30_a_speed_landing_elsewhere_is_resent_then_auto_never_a_hold(target, landed):
    """From Winix's dark-room Auto at sleep airflow, a speed command lands at Manual · Low (8 of 30 since Dec 4): not
    applied, resent within the budget, then Auto once and the room left alone; never a person, never a hold."""
    d = settled(AUTO_SLEEP, target)
    d.rsc = 1  # Winix counts a fresh report after each command
    assert d.tick(0).kind == "send"
    a = d.report(30, landed)  # the first poll after the call: our mode, another speed; the fork verifies first
    assert not a.not_applied and not a.person and d.st.cand is None and a.reason == "waiting"
    assert d.report(60).reason == "fork_verify"  # two reports, but the fork's own resend comes first
    a = d.report(90)  # FORK_VERIFY_S after the call: not applied, resent
    assert a.not_applied and (a.kind, a.reason) == ("send", "not_applied") and d.st.hold_until is None
    for s in range(120, 3800, 30):
        d.report(s, AUTO_SLEEP if d.st.released else landed)
    assert "hold_started" not in d.kinds() and not any(a.person for _, a in d.log)
    sends = [(s, a) for s, a in d.log if a.kind == "send" and s < 3690]
    assert [a.reason for _, a in sends] == ["two_reports"] + ["not_applied"] * 4 + ["budget"]
    s_rel, rel = sends[-1]
    assert [s for s, _ in sends] == [0, 90, 180, 270, 360, 450]  # one cycle per FORK_VERIFY_S
    assert s_rel == 450 and rel.payload == REQ_AUTO and rel.refused == request_for(target, AUTO_SLEEP)
    assert d.st.budget_until is None  # freed at 90 + 3600 s, and the target was sent again
    assert [s for s, a in d.log if a.kind == "send"][6] == 3690


def test_without_a_change_or_winix_counting_the_two_report_resend_still_applies():  # review answer 2
    d = settled(MAN_LOW, M)  # already Manual · Low; Medium sent; nothing changes and nothing is counted
    d.tick(0)
    assert not d.report(30).not_applied
    assert d.report(60).reason == "fork_verify"
    a = d.report(90)
    assert (a.kind, a.reason) == ("send", "resend")


@pytest.mark.parametrize("rsc, judged", [(None, False), (0, False), (1, True), (2, True)])
def test_reports_since_command_confirms_an_unchanged_report(rsc, judged):
    d = settled(MAN_LOW, M)
    d.tick(0)
    a = d.report(int(FORK_VERIFY_S) + 5, rsc=rsc)  # after the fork's verify, unchanged
    assert a.not_applied is judged and d.st.cand is None and d.st.hold_until is None


def test_while_the_fork_verifies_a_mismatch_is_not_judged_nor_resent_then_is():  # beta.5
    d = settled(AUTO_SLEEP, H)
    d.rsc = 1
    d.tick(0)
    a = d.report(2, MAN_LOW)  # a fresh report 1.5-2 s after the send: counted, but the fork verifies first
    assert not a.not_applied and d.st.cand is None and a.reason == "waiting"
    assert d.report(62).reason == "fork_verify" and d.sends() == [(0, REQ_HIGH)]
    a = d.report(int(FORK_VERIFY_S))
    assert a.not_applied and (a.kind, a.reason) == ("send", "not_applied")


def test_the_fork_verify_wait_is_only_for_speeds():  # Auto isn't verified by the fork: the usual resend
    d = settled(MAN_MED, A)
    d.tick(0)
    d.report(30)
    assert d.report(60).reason == "resend"


def test_reports_during_our_call_are_never_judged_nor_a_person():
    d = settled(AUTO_SLEEP, H)
    st, a = step(d.st, H, False, _obs(AUTO_SLEEP, d.reported), ACTIVE, T0, defer=True)
    st = mark_sent(st, a.payload, T0)  # the coordinator's call starts
    assert st.in_flight and st.done_at is None
    for s in (20, 50):  # mid-sequence Manual · Low, with the previous command's count
        obs = FanObs(True, T0 + timedelta(seconds=s), True, "manual", "low", False, "poll", 2)
        st, a = step(st, H, False, obs, ACTIVE, T0 + timedelta(seconds=s), defer=True, busy=True)
        assert a.reason in ("waiting", "sending") and (a.not_applied, a.person, st.cand) == (False, False, None)
    st = send_done(st, REQ_HIGH, True, T0 + timedelta(seconds=60))
    assert not st.in_flight and st.done_at == T0 + timedelta(seconds=60)
    later = T0 + timedelta(seconds=60 + FORK_VERIFY_S + 10)
    obs = FanObs(True, later, True, "manual", "low", False, "poll", 1)
    st, a = step(st, H, False, obs, ACTIVE, later, defer=True)
    assert a.not_applied and st.not_applied and st.hold_until is None


def test_a_failed_call_opens_no_verdict_window():
    st = send_done(mark_sent(settled(AUTO_SLEEP, H).st, REQ_HIGH, T0), REQ_HIGH, False, T0)
    assert st.done_at is None and not st.in_flight
    assert not fresh(st, MAN_LOW, T0 + timedelta(seconds=30), 1)


def test_a_persons_change_through_home_assistant_after_our_send_is_still_a_person():
    d = settled(AUTO_SLEEP, M)
    d.tick(0)
    a = d.report(20, MAN_HIGH, source="optimistic")  # someone picks High in the dashboard or Apple Home
    assert a.reason == "checking" and d.st.cand_ev
    a = d.report(50, source="poll")  # the poll confirms it (our mode, another speed, but with evidence)
    assert a.kind == "hold_started" and a.person and not a.not_applied


def test_after_the_verdict_window_our_mode_at_another_speed_is_judged_as_usual():
    d = settled(AUTO_SLEEP, M)
    d.tick(0)
    assert d.report(30, MAN_MED).reason == "satisfied"
    s = int(VERDICT_WINDOW_S) + 30
    assert d.report(s, MAN_LOW).reason == "checking"  # a button press 6.5 min later
    assert d.report(s + 30).kind == "hold_started"


def stopped(fan: Report, target: Speed, last: dict | None = None, ok: str = "auto") -> Drive:
    """A room whose Medium the budget stopped (Winix's Auto stands in for it for 30 more minutes)."""
    d = settled(fan, target, last or REQ_AUTO)
    d.st = replace(d.st, budget_key="manual:medium", budget_until=T0 + timedelta(minutes=30), released=True, last_ok=ok)
    return d


def test_a_budget_stop_blocks_only_the_stopped_speed_an_alerts_turbo_still_goes_out():  # review M1, owner
    d = stopped(AUTO_LOW, M)
    assert d.tick(0).reason == "budget"  # Medium stopped; Winix's Auto stands in and holds
    d.target = T  # an alert: Turbo is another request
    a = d.tick(10, urgent=True)
    assert (a.kind, a.payload) == ("send", REQ_TURBO)


def test_a_budget_stop_lets_plasmawave_off_through_during_a_hold():  # review M1, owner
    d = stopped(r("auto", "low", True), M)
    d.st = replace(d.st, hold_until=T0 + timedelta(minutes=20))
    a = d.tick(0)
    assert (a.kind, a.reason, a.payload) == ("send", "plasmawave", {"plasmawave": False})


def test_a_budget_stop_still_turns_a_switched_off_purifier_back_on_in_auto():  # review M1, owner
    d = stopped(OFF_MED, M)
    a = d.tick(0)
    assert (a.kind, a.reason, a.payload) == ("send", "budget", {"on": True, **REQ_AUTO})


def test_while_stopped_the_speed_is_never_sent_auto_stands_in_then_the_target_returns():
    d = stopped(MAN_LOW, M, last=REQ_MED, ok="manual:medium")
    a = d.tick(0)
    assert (a.kind, a.reason, a.payload) == ("send", "budget", REQ_AUTO)
    for s in range(30, 1800, 30):
        assert d.report(s, AUTO_SLEEP).reason == "budget"
    a = d.report(1800)  # the budget frees: the target again
    assert (a.kind, a.payload) == ("send", REQ_MED) and not d.st.released


def test_a_failed_auto_release_is_retried_up_to_release_tries():  # review M2
    d = stopped(MAN_LOW, M, last=REQ_MED, ok="manual:medium")
    st, calls = d.st, []
    for s in range(0, 900, 30):
        now = T0 + timedelta(seconds=s)
        st, a = step(st, M, False, _obs(MAN_LOW, now), ACTIVE, now, defer=True)
        if a.kind == "send":
            calls.append((s, a.reason, a.payload))
            st = send_done(mark_sent(st, a.payload, now), a.payload, False, now + timedelta(seconds=5))  # Winix fails
    assert [c[2] for c in calls] == [REQ_AUTO] * RELEASE_TRIES and {c[1] for c in calls} == {"budget"}
    assert st.release_tries == RELEASE_TRIES and st.budget_key == "manual:medium" and a.reason == "budget"


def test_when_auto_itself_wont_hold_the_release_stops_and_the_speed_stays_stopped():
    d = stopped(MAN_LOW, M, last=REQ_MED, ok="manual:medium")
    for s in range(0, 900, 30):
        d.report(s, MAN_LOW)  # takes neither Medium nor Auto (every call ok)
    autos = [a for _, a in d.log if a.kind == "send"]
    assert all(a.payload == REQ_AUTO for a in autos) and len(autos) == 5  # the release, then its 4 resends
    assert d.st.release_tries == RELEASE_TRIES and d.st.budget_key == "manual:medium" and d.log[-1][1].reason == "budget"


def test_not_applied_is_reported_once_per_incident_not_per_poll():  # review: counters
    d = settled(AUTO_SLEEP, H)
    d.rsc = 1
    d.tick(0)
    assert not d.report(30, MAN_LOW).not_applied  # the fork verifies first
    st = d.st
    for i, s in enumerate((int(FORK_VERIFY_S) + 5, int(FORK_VERIFY_S) + 20)):  # busy: nothing resent in between
        at = T0 + timedelta(seconds=s)
        st, act = step(st, H, False, FanObs(True, at, True, "manual", "low", False, "poll", 1), ACTIVE, at, busy=True)
        assert act.not_applied is (i == 0) and st.not_applied  # the same verdict, still standing: not counted again  # the same verdict, still standing: not counted again


def test_shadow_unchanged_polls_of_a_purifier_already_elsewhere_are_no_verdict():  # review: false positives
    d = settled(MAN_MED, A, mode=SHADOW)
    d.legacy = (LegacyCmd("high", T0),)  # the legacy automation asks High; Medium keeps being reported
    acts = [d.report(s) for s in (10, 40, 70)]
    assert not any(a.not_applied or a.legacy for a in acts)



def test_shadow_a_legacy_speed_that_lands_elsewhere_is_not_applied_not_a_person():  # issue #30, in shadow
    d = settled(AUTO_SLEEP, A, mode=SHADOW)
    d.legacy = (LegacyCmd("high", T0),)
    a = d.report(1, MAN_HIGH, source="optimistic")  # the legacy automation's fan action: its optimistic state
    assert a.reason == "checking"
    a = d.report(6, MAN_LOW, source="poll")  # the first poll 5.5 s later already says Low
    assert a.not_applied and a.legacy and not a.person and d.st.hold_until is None and d.st.cand is None
    assert not d.report(36).person and d.st.hold_until is None and "hold_started" not in d.kinds()
    d2 = settled(AUTO_SLEEP, A, mode=SHADOW)
    d2.legacy = (LegacyCmd("high", T0 - timedelta(minutes=10)),)  # an old row: the usual rules
    d2.report(0, MAN_LOW)
    assert d2.report(30).kind == "hold_started"


def test_the_new_state_round_trips_and_a_restart_ends_the_call():
    st = replace(settled(MAN_LOW, H, REQ_HIGH).st, in_flight=True, done_at=T0, not_applied=True, cand_ev=True,
                 budget_key="manual:high", budget_until=T0 + timedelta(minutes=40), released=True, release_tries=2)
    assert from_dict(to_dict(st)) == st
    back = restarted(from_dict(to_dict(st)))
    assert not back.in_flight and back.done_at == T0 and (back.budget_key, back.released, back.release_tries) == ("manual:high", True, 2) and not back.cand_ev


def test_issue_30_with_reports_since_command_none_throughout():  # live fans read None until the fork's first command
    d = settled(AUTO_SLEEP, H)  # d.rsc stays None
    d.tick(0)
    assert not d.report(30, MAN_LOW).not_applied and d.st.cand is None  # the fork verifies first
    assert d.report(60).reason == "fork_verify"
    a = d.report(90)
    assert a.not_applied and d.st.cand is None  # by change and time alone (no count)
    for s in range(120, 1800, 30):
        d.report(s, AUTO_SLEEP if d.st.released else MAN_LOW)
    reasons = [a.reason for _, a in d.log if a.kind == "send"]
    assert reasons[0] == "two_reports" and reasons[1] == "not_applied" and reasons[-1] == "budget"
    assert set(reasons[2:-1]) <= {"resend", "not_applied"} and "hold_started" not in d.kinds()


# ---------- beta.5: real overnight timings (home-assistant research/winix-traces, Room B,/07) ----------
def _replay(target: Speed, start: str, done: str, reports: list[tuple[str, Report, int | None]]):
    """Our send's call from `start` to `done` (the trace's first request and the end of its last), then the fan's
    reports as Home Assistant got them (time, report, reports_since_command as the fixed fork counts it). Returns
    [(seconds after the call returned, action)]."""
    utc = lambda s: datetime.fromisoformat(s + "+00:00")  # noqa: E731
    t0, t1 = utc(start), utc(done)
    d = settled(AUTO_SLEEP, target)
    st, a = step(d.st, target, False, _obs(AUTO_SLEEP, d.reported), ACTIVE, t0, defer=True)
    assert a.kind == "send"
    st = send_done(mark_sent(st, a.payload, t0), a.payload, True, t1)
    out = []
    for when, rep, rsc in reports:
        at = utc(when)
        st, a = step(st, target, False, FanObs(True, at, rep.on, rep.preset, rep.airflow, rep.plasmawave, "poll", rsc),
                     ACTIVE, at, defer=True)
        out.append(((at - t1).total_seconds(), a))
        if a.kind == "send":
            st = send_done(mark_sent(st, a.payload, at), a.payload, True, at + timedelta(seconds=1))
    return out


def test_real_failure_room_b_22_20_53_medium():
    # the first report (made 0.5 s after the switch to Manual, while the speed request was in flight) says Manual ·
    # Low; it reaches HA 31 s later. The fork (beta.3) verifies and resends first; if that fails too, Air control
    # judges it not applied at the first report >= FORK_VERIFY_S after the call, and resends. Never a hold.
    out = _replay(M, "2026-12-07T06:20:53.578", "2026-12-07T06:20:54.144", [
        ("2026-12-07T06:20:54.240", AUTO_SLEEP, 0),  # a report from before the command, served again
        ("2026-12-07T06:21:25.458", MAN_LOW, 1),
        ("2026-12-07T06:21:56.876", MAN_LOW, 1),
        ("2026-12-07T06:22:28.835", MAN_LOW, 1),
        ("2026-12-07T06:23:00.442", MAN_LOW, 1),
    ])
    before = [a for s, a in out if s < FORK_VERIFY_S]
    assert all(a.kind == "none" and not a.not_applied and not a.person for a in before)  # nobody but the fork resends
    (first,) = [(s, a) for s, a in out if a.not_applied]
    assert first[0] >= FORK_VERIFY_S and first[1].kind == "send" and first[1].payload == REQ_MED
    assert not any(a.kind == "hold_started" for _, a in out)


def test_real_failure_room_b_06_13_55_high():
    out = _replay(H, "2026-12-07T14:13:55.288", "2026-12-07T14:13:55.745", [
        ("2026-12-07T14:14:17.617", MAN_LOW, 1),  # the first report, 22 s after the send: Manual · Low
        ("2026-12-07T14:14:48.535", MAN_LOW, 1),
        ("2026-12-07T14:15:19.392", MAN_LOW, 1),  # 84 s: the fork may still be verifying
        ("2026-12-07T14:15:50.526", MAN_LOW, 1),  # 115 s: not applied, resent
    ])
    assert [a.reason for _, a in out] == ["waiting", "spacing", "fork_verify", "not_applied"]
    assert out[-1][1].not_applied and out[-1][1].payload == REQ_HIGH and not any(a.person for _, a in out)


def test_a_fresh_report_1_5_s_after_the_send_confirms_it():  # overnight: first reports reached HA 1.5-32 s after
    out = _replay(M, "2026-12-07T07:24:59.000", "2026-12-07T07:24:59.600", [
        ("2026-12-07T07:25:00.500", MAN_MED, 1),
        ("2026-12-07T07:25:31.000", MAN_MED, 1),
    ])
    assert [a.reason for _, a in out] == ["satisfied", "satisfied"] and not any(a.kind != "none" for _, a in out)
    st = ExecState(mode=ACTIVE, before=AUTO_SLEEP, last_request=REQ_MED, pending=True, done_at=T0)
    assert fresh(st, MAN_LOW, T0 + timedelta(seconds=1.5), 1) and fresh(st, MAN_LOW, T0 + timedelta(seconds=1.5), None)


def test_fork_resent_at_59_s_air_control_waits_for_the_report_after_it():  # fork 2.0.3-bd.6-beta.3 figures
    """Our Medium lands at Low; the fork's verify resends it 59 s after our call returned and reads 0 until a report
    made after that resend arrives. Air control neither judges nor resends meanwhile; the report after the fork's
    resend decides: Medium (applied: nothing more) or Low again (not applied: Air control resends)."""
    assert FORK_VERIFY_S > 81  # the fork's worst case: its resend's request finished ~81 s after our call returned
    for after, sends in ((MAN_MED, 1), (MAN_LOW, 2)):
        d = settled(AUTO_SLEEP, M)
        d.tick(0)
        d.report(30, MAN_LOW, rsc=1)  # the first fresh report: Low (the fork checks it and resends at 59 s)
        acts = [d.report(s, MAN_LOW, rsc=0) for s in (60, 90, 120, 150)]  # its resend in flight / not yet reported
        assert all(a.kind == "none" and not a.not_applied and not a.person for a in acts)
        assert [a.reason for a in acts][1:] == ["no_report"] * 3  # two reports and > FORK_VERIFY_S: still no resend
        a = d.report(170, after, rsc=1)  # the purifier's report made after the fork's resend
        assert len(d.sends()) == sends and (a.kind == "send") is (sends == 2) and a.not_applied is (sends == 2)
        assert d.st.hold_until is None


def test_a_silent_purifier_with_a_count_of_0_is_resent_after_the_verdict_window():
    d = settled(MAN_LOW, M)  # already Low: Medium never reported, nothing new reported at all
    d.tick(0)
    reasons = [(s, d.report(s, rsc=0).reason) for s in range(30, 391, 30)]
    assert ("no_report" in dict(reasons).values()) and [s for s, why in reasons if why == "resend"] == [int(VERDICT_WINDOW_S)]
    assert len(d.sends()) == 2


@pytest.mark.parametrize("urgent, at_s", [(True, int(URGENT_SILENT_S)), (False, int(VERDICT_WINDOW_S))])
def test_a_silent_purifier_an_alerts_turbo_is_resent_after_2_min_others_after_6(urgent, at_s):  # review of beta.5
    assert FORK_VERIFY_S <= URGENT_SILENT_S < VERDICT_WINDOW_S  # the fork's own resend still comes first
    d = settled(AUTO_SLEEP, T)  # an alert's Turbo; the purifier then says nothing new (the fork's count stays 0)
    d.urgent = urgent
    d.tick(0)
    reasons = [(s, d.report(s, rsc=0).reason) for s in range(30, 391, 30)]
    resends = [s for s, why in reasons if why == "resend"]
    assert resends[0] == at_s and all(why in ("waiting", "fork_verify", "no_report") for s, why in reasons if s < at_s)
