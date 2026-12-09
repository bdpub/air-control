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
    ACTIVE, FALLBACK, FORK_BUSY_MAX_S, OFF, RELEASE_TRIES, SHADOW, VERDICT_WINDOW_S, Action, ExecState, FanObs, LegacyCmd, Report,
    fallback, fork_busy, fresh, from_dict, legacy_from_row, mark_sent, matches, mismatch, parse_preset, request_for, restarted, satisfied, send_done,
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
        # the fork's command state machine (2.0.3-bd.7). Emulated by default: after our send, each report carries our
        # command_id: confirmed when it shows the request; a wrong first report makes it resend (verifying), and a wrong
        # report after that settles not_applied (its resend didn't help). `cmd` = (state, outcome, id) overrides it;
        # `fork` = False: an older fork (no attributes)
        self.cmd: tuple[str | None, str | None, str | None] | None = None
        self.fork = True
        self.n = 0
        self.seen: dict[str, int] = {}  # reports seen per command id (the emulation's)
        self.final: dict[str, str] = {}  # its settled outcome per command id
        self.miss = "not_applied"  # the emulated outcome of a command the purifier doesn't show (or "no_report")
        self.night = False  # a bedroom's night now (dark, or the clock's night without a light reading)
        self.why = ""  # the rules' reason for the target (raise, step_down, voc_burst, voc_clear, ...)

    def _fork_view(self, f: Report) -> tuple[str | None, str | None, str | None]:
        if self.cmd is not None:
            return self.cmd
        st = self.st
        if st.send_id is None or st.last_request is None or "mode" not in st.last_request:
            return None, None, None
        if st.send_id in self.final:  # an outcome is final for its command
            return "settled", self.final[st.send_id], st.send_id
        if matches(st.last_request, f):
            self.final[st.send_id] = "confirmed"
            return "settled", "confirmed", st.send_id
        n = self.seen[st.send_id] = self.seen.get(st.send_id, 0) + (self.reported is not None)
        if n <= 1:
            return "verifying", None, st.send_id
        self.final[st.send_id] = self.miss
        return "settled", self.miss, st.send_id

    def _step(self, s: int) -> Action:
        f = self.fan
        state, outcome, cid = self._fork_view(f)
        obs = (FanObs(self.available, self.reported, f.on, f.preset, f.airflow, f.plasmawave, self.source, self.rsc,
                      state, outcome, cid, self.fork) if self.available else FanObs(False))
        self.n += 1
        self.st, a = step(self.st, self.target, self.urgent, obs, self.mode, T0 + timedelta(seconds=s), legacy=self.legacy,
                          cid=f"cmd{self.n}", night=self.night, target_why=self.why)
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
    assert d.report(20).reason == "waiting"  # the fork verifies (and resends) first
    assert d.report(50).reason == "spacing"  # the fork: not applied; but only 50 s since the send
    assert d.tick(60).reason == "spacing"  # 60 s since the send, but no report yet that could show it
    a = d.report(80)
    assert (a.kind, a.reason, a.payload) == ("send", "not_applied", REQ_MED)


def test_no_resend_from_a_sensor_step_just_before_the_poll_that_shows_it():  # review S3
    d = settled(AUTO_LOW, M)
    d.reported = T0 - timedelta(seconds=2)
    d.st = replace(d.st, last_reported=d.reported)
    d.tick(58)  # sent at 58 s
    assert d.report(60).reason == "waiting"  # the old state, polled 2 s after the send
    assert d.report(90, r("manual", "low")).reason == "spacing"  # half-updated, 32 s after the send
    assert d.tick(118).reason == "spacing"  # a sensor step: 60 s since the send, but the last report was at 32 s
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
    while s < 400:
        d.report(s)
        s += 30
    sends = d.sends()
    assert [x for x, _ in sends] == [0, 60, 120, 180, 240, 300]  # the first, 4 resends, then Auto once
    assert [a.reason for _, a in d.log if a.kind == "send"] == ["two_reports"] + ["not_applied"] * 4 + ["budget"]
    (rel,) = [(x, a) for x, a in d.log if a.reason == "budget" and a.kind == "send"]
    assert rel[0] == 300 and rel[1].payload == REQ_AUTO and rel[1].refused == REQ_TURBO
    assert rel[1].until == T0 + timedelta(seconds=60 + 3600) and "budget_hit" not in d.kinds()
    assert d.report(600).reason == "budget" and d.report(3630).reason == "budget"  # Winix's Auto stands in
    a = d.report(3660)  # the hour since the first resend is over: the target again (after Auto: not a resend)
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


def test_a_failed_call_opens_no_verdict_window():
    st = send_done(mark_sent(settled(AUTO_SLEEP, H).st, REQ_HIGH, T0), REQ_HIGH, False, T0)
    assert st.done_at is None and not st.in_flight
    assert not fresh(st, MAN_LOW, T0 + timedelta(seconds=30))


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


# ---------- 0.10.0-beta.7: the fork's command state machine (Winix 2.0.3-bd.7; state-machine design §5) ----------
def sent(fan: Report, target: Speed) -> Drive:
    """A room that has just sent its target (call returned at T0): the next reports carry the fork's word."""
    d = settled(fan, target)
    assert d.tick(0).kind == "send" and d.st.send_id == "cmd1"
    return d


def test_the_removed_timers_are_gone():
    import custom_components.air_control.executor as ex

    for name in ("FORK_VERIFY_S", "URGENT_SILENT_S", "_fork_verifying", "_no_report_yet"):
        assert not hasattr(ex, name)
    assert ex.FORK_BUSY_MAX_S == 240 and "rsc" not in ExecState.__dataclass_fields__


@pytest.mark.parametrize("state", ["sending", "verifying", "resending"])
def test_while_the_fork_is_busy_with_our_command_nothing_is_judged_or_resent(state):
    d = sent(AUTO_SLEEP, M)
    d.cmd = (state, None, "cmd1")
    reasons = [d.report(s, MAN_LOW).reason for s in range(30, 240, 30)]
    assert set(reasons) <= {"waiting", "fork_busy"} and "fork_busy" in reasons
    assert d.sends() == [(0, REQ_MED)] and d.st.cand is None and d.st.hold_until is None and not d.st.not_applied


def test_before_the_fork_shows_our_id_nothing_is_judged():  # build review item 5: set_state writes no state
    d = sent(AUTO_SLEEP, M)
    d.cmd = ("settled", "sent", "plasmawave-cmd")  # the previous (another) command's state, until the next poll
    assert d.report(5, MAN_LOW).reason == "waiting" and d.st.cand is None
    assert d.report(65).reason == "fork_busy"  # two wrong reports, but no word from the fork on ours yet


def test_a_busy_fork_is_believed_for_fork_busy_max_s_then_the_fallback():
    d = sent(AUTO_SLEEP, M)
    d.cmd = ("verifying", None, "cmd1")
    acts = [(s, d.report(s, MAN_LOW)) for s in range(30, 330, 30)]
    (first,) = [(s, a) for s, a in acts if a.kind == "send"][:1]
    busy = [s for s, a in acts if a.reason == "fork_busy" and s < first[0]]
    assert busy and max(busy) < FORK_BUSY_MAX_S <= first[0]
    assert first[1].not_applied  # past the cap: the fallback (a change since the send) decides


@pytest.mark.parametrize("outcome, report, verdict", [
    ("confirmed", MAN_MED, "applied"),
    ("not_applied", MAN_LOW, "not_applied"),  # the fork's own resend didn't help
    ("changed", MAN_HIGH, "person"),  # a later wrong report: someone changed it
    ("changed", AUTO_SLEEP, "not_applied"),  # ... but it is the state before our send: a dropped command
    ("failed", AUTO_SLEEP, "failed"),
])
def test_the_forks_outcome_for_our_command(outcome, report, verdict):
    d = sent(AUTO_SLEEP, M)
    d.cmd = ("settled", outcome, "cmd1")
    a = d.report(30, report)
    if verdict == "applied":
        assert a.reason == "satisfied" and not d.st.pending and d.st.own == "confirmed"
    elif verdict == "not_applied":
        assert a.not_applied and not a.person and d.st.hold_until is None
        b = d.report(60)
        assert (b.kind, b.reason, b.payload) == ("send", "not_applied", REQ_MED)  # resent under spacing, as today
    elif verdict == "person":
        assert (a.kind, a.reason, a.person) == ("hold_started", "person", True)
        assert d.st.hold_until == T0 + timedelta(seconds=30 + HOLD)
    else:  # failed: as a failed call: retried, the budget unused
        assert d.st.failed and d.st.last_ok == ""
        b = d.report(60)  # two reports: retried, as after a failed call
        assert (b.kind, b.reason) == ("send", "resend") and d.st.resends == ()


def test_after_confirmed_any_later_change_is_a_persons():
    d = sent(AUTO_SLEEP, M)
    d.report(30, MAN_MED)  # confirmed
    assert d.report(60, MAN_LOW).reason == "checking"  # our mode at another speed, but after confirmation: a person
    assert d.report(90).kind == "hold_started"


def test_another_command_id_alone_is_not_a_person():  # e.g. a PlasmaWave-only command from the legacy automation
    d = sent(AUTO_SLEEP, M)
    d.report(30, MAN_MED)  # confirmed
    d.cmd = ("settled", "sent", "someone-elses")
    assert [d.report(s).reason for s in (60, 90, 120)] == ["satisfied"] * 3 and d.st.hold_until is None


def test_after_a_restart_the_fork_says_nothing_a_change_since_the_send_and_the_verdict_window_decide():
    d = sent(AUTO_SLEEP, M)
    d.cmd = (None, None, None)  # the fork restarted: no command since
    a = d.report(30, MAN_LOW)  # a change since our send: not applied
    assert a.not_applied and d.st.fork_none
    d2 = sent(MAN_LOW, M)  # the purifier was already at Low: no change to judge
    d2.cmd = (None, None, None)
    reasons = [(s, d2.report(s).reason) for s in range(30, 391, 30)]
    assert "verdict_wait" in dict(reasons).values()
    assert [s for s, why in reasons if why == "resend"] == [int(VERDICT_WINDOW_S)]


def test_an_older_fork_sends_nothing_in_an_active_room():
    d = settled(AUTO_LOW, M)
    d.fork = False
    assert [d.report(s).reason for s in (0, 30, 60)] == ["fork_required"] * 3 and d.sends() == []
    s = settled(AUTO_LOW, M, mode=SHADOW)
    s.fork = False
    assert s.tick(0).kind == "send"  # shadow only records: unchanged


def test_an_alert_still_goes_out_while_the_fork_verifies_another_speed():
    d = sent(AUTO_SLEEP, M)
    d.cmd = ("verifying", None, "cmd1")
    d.report(30, MAN_LOW)
    d.target = T  # an alert raises to Turbo: a new request, not a resend of ours
    a = d.report(60, urgent=True)
    assert (a.kind, a.payload) == ("send", REQ_TURBO)


def test_the_fork_state_round_trips_and_survives_a_restart():
    st = replace(sent(AUTO_SLEEP, M).st, own="busy", fork_none=False)
    assert from_dict(to_dict(st)) == st and restarted(st).send_id == "cmd1"


# ---------- beta.7, owner decisions (design §5, §9): a silent purifier, the hourly ceiling, the night turn-down hold ----------
def test_a_silent_purifier_a_quick_resend_then_two_6_min_apart_outside_the_budget_then_one_note():  # review M2
    d = sent(AUTO_SLEEP, M)
    d.miss = "no_report"  # the purifier makes no report at all; the fork settles no_report and doesn't resend
    acts = [(s, d.report(s)) for s in range(30, 1200, 30)]
    sends = [(s, a.reason) for s, a in acts if a.kind == "send"]
    assert sends == [(60, "no_report"), (420, "no_report"), (780, "no_report")]  # quick, then VERDICT_WINDOW_S apart
    notes = [(s, a.note) for s, a in acts if a.note]
    assert notes == [(840, "silent")] and d.st.silent and d.st.resends == ()  # outside the budget; one note
    assert all(a.reason == "silent" and a.kind == "none" for s, a in acts if s > 840)


def test_while_silent_an_alert_gets_through_once_per_6_min_and_a_probe_goes_out_hourly():  # review M1
    d = sent(AUTO_SLEEP, M)
    d.miss = "no_report"
    for s in range(30, 900, 30):
        d.report(s)
    assert d.st.silent and d.st.sent_at == T0 + timedelta(seconds=780)
    d.target, d.urgent = T, True  # an alert: Turbo
    assert d.report(900).reason == "silent"  # 120 s since the last send: an alert gets through once per 6 min
    a = d.report(1140)  # 360 s since the last send
    assert (a.kind, a.payload) == ("send", REQ_TURBO) and d.st.silent
    acts = [(s, d.report(s)) for s in range(1170, 1530, 30)]
    assert [s for s, a in acts if a.kind == "send"] == [1500] and not any(a.note for _, a in acts)  # no second note
    d.urgent, d.target = False, M  # the alert ends: one probe an hour after the last send
    acts = [(s, d.report(s)) for s in range(1530, 5130, 30)]
    assert [(s, a.reason) for s, a in acts if a.kind == "send"] == [(5100, "probe")]


def test_the_silent_stop_ends_on_a_fresh_report_a_fork_outcome_or_a_restart():
    def stopped() -> Drive:
        d = sent(AUTO_SLEEP, M)
        d.miss = "no_report"
        for s in range(30, 900, 30):
            d.report(s)
        assert d.st.silent
        return d

    d = stopped()
    d.report(900, MAN_LOW)  # it reports again (a change): the stop ends; that report is judged as it is
    assert not d.st.silent and d.st.silent_resends == 0 and d.st.own == "reported"
    d = stopped()
    d.cmd = ("settled", "confirmed", d.st.send_id)  # a fork outcome for our command
    d.report(900)
    assert not d.st.silent
    assert not restarted(stopped().st).silent  # a restart re-checks: the stop isn't kept



def test_the_hourly_ceiling_stops_sends_but_not_alerts():
    d = settled(AUTO_LOW, M)
    d.st = replace(d.st, sends_hour=tuple(T0 - timedelta(minutes=50) + timedelta(seconds=i) for i in range(20)))
    a = d.tick(0)
    assert (a.kind, a.reason, a.note) == ("none", "ceiling", "ceiling") and d.st.ceiling_until is not None
    b = d.report(30)
    assert (b.reason, b.note) == ("ceiling", "")  # one note
    d.target = T
    assert d.report(60, urgent=True).kind == "send"  # an alert is exempt
    d.urgent, d.target = False, M
    a = d.report(int(timedelta(minutes=10, seconds=30).total_seconds()))  # the hour since the oldest is over
    assert a.reason != "ceiling" and d.st.ceiling_until is None


@pytest.mark.parametrize("night, to, held_until_night", [
    (True, MAN_LOW, True), (True, OFF_MED, True), (True, r("sleep", "sleep", None), True),  # turn-downs at night
    (True, MAN_TURBO, False),  # a turn-up: 30 min
    (False, MAN_LOW, False),  # by day (or not a bedroom): 30 min
])
def test_a_persons_turn_down_in_a_bedroom_at_night_holds_until_the_night_ends(night, to, held_until_night):
    d = settled(MAN_MED, M, REQ_MED)
    d.night = night
    d.report(0, to)
    a = d.report(30)
    assert a.kind == "hold_started" and d.st.night_hold is held_until_night
    if held_until_night:  # still held hours later while the room is dark; ends once it is light again
        assert d.report(3 * 3600).reason == "hold"
        d.night = False
        assert d.report(3 * 3600 + 30).reason != "hold" and d.st.hold_until is None
        return
    assert d.st.hold_until == T0 + timedelta(seconds=30 + HOLD)
    if to != MAN_TURBO:
        d.target, d.urgent = T, True  # a PM2.5 alert still overrides
        assert d.report(60).kind == "send"


def test_the_ceiling_notes_once_per_episode_not_on_a_rolling_window():  # review should-fix
    d = settled(AUTO_LOW, M)
    d.st = replace(d.st, sends_hour=tuple(T0 - timedelta(minutes=59) + timedelta(seconds=10 * i) for i in range(20)))
    acts = [(s, d.report(s)) for s in range(0, 1200, 30)]
    assert [s for s, a in acts if a.note == "ceiling"] == [0]  # one note, though the oldest age out every 10 s
    until = T0 - timedelta(minutes=59) + timedelta(seconds=90) + timedelta(hours=1)  # half the ceiling aged out
    assert all(a.reason == "ceiling" for s, a in acts if T0 + timedelta(seconds=s) < until)


def test_a_night_hold_lasts_at_least_30_minutes_even_if_the_room_gets_light_at_once():  # review should-fix
    d = settled(MAN_MED, M, REQ_MED)
    d.night = True
    d.report(0, MAN_LOW)
    assert d.report(30).kind == "hold_started"
    d.night = False  # the light comes on 10 min later
    assert d.report(600).reason == "hold" and d.report(30 + HOLD - 30).reason == "hold"
    assert d.report(30 + HOLD).reason != "hold"


def test_an_alert_still_overrides_a_night_hold():
    d = settled(MAN_MED, M, REQ_MED)
    d.night = True
    d.report(0, MAN_LOW)
    d.report(30)
    d.target, d.urgent = T, True
    assert d.report(60).kind == "send"


@pytest.mark.parametrize("to, down", [
    (r("auto", "low"), False), (r("auto", "sleep"), False),  # choosing Auto is never a turn-down
    (MAN_LOW, True), (OFF_MED, True), (r("sleep", "sleep", None), True), (MAN_HIGH, False),
])
def test_choosing_auto_is_never_a_turn_down(to, down):
    from custom_components.air_control.executor import turned_down

    assert turned_down(to, M) is down


# ---------- beta.8 (owner, 2026-12-08): a dark bedroom at night is quiet: only PM2.5 rules and alerts send ----------
@pytest.mark.parametrize("why, sends", [
    ("voc_burst", False), ("voc_vent", False), ("sensor_offline", False),  # not PM2.5 rules: nothing (the light wakes people)
    ("raise", True), ("night_cap", True), ("step_down", True),  # PM2.5 rules still send
])
def test_a_dark_bedroom_sends_only_for_pm25_rules(why, sends):
    d = settled(AUTO_SLEEP, A if why == "step_down" else M)
    if why == "step_down":
        d = settled(MAN_MED, A, REQ_MED)
    d.night, d.why = True, why
    a = d.tick(0)
    assert (a.kind == "send") is sends and (sends or a.reason == "quiet")


@pytest.mark.parametrize("why", ["voc_clear", "voc_vent", "sensor_offline"])
def test_back_to_auto_in_a_dark_bedroom_goes_out_and_is_retried_once(why):  # review of beta.8 M2
    d = settled(MAN_MED, A, REQ_MED)  # Medium for a VOC burst; it ended (or the PM2.5 sensor went offline) in the dark
    d.night, d.why = True, why
    a = d.tick(0)
    assert (a.kind, a.payload) == ("send", REQ_AUTO)  # the command that quiets it
    reasons = [d.report(s).reason for s in range(30, 900, 30)]  # it doesn't take: one resend, then nothing more
    assert "quiet" in reasons and [p for _, p in d.sends()] == [REQ_AUTO, REQ_AUTO]


def test_the_quieting_tries_start_again_once_auto_took():
    d = settled(MAN_MED, A, REQ_MED)
    d.night, d.why = True, "voc_clear"
    d.tick(0)
    d.report(30, AUTO_SLEEP)
    assert d.st.quiet_tries == 0


def test_an_alert_still_sends_in_a_dark_bedroom():
    d = settled(AUTO_SLEEP, T)
    d.night, d.why, d.urgent = True, "alert", True
    assert d.tick(0).payload == REQ_TURBO


def test_a_dark_bedroom_gets_no_stand_in_auto_no_probe_no_silent_resends():
    d = settled(AUTO_LOW, T)  # a PM2.5 raise the purifier won't hold
    d.why = "raise"
    for s in range(0, 300, 30):
        d.report(s)
    assert len(d.sends()) == 5  # the first and 4 resends (by day)
    d.night = True  # the room goes dark: the budget stops Turbo, but no stand-in Auto in the dark
    a = d.report(300)
    assert a.kind == "budget_hit" and not d.st.released and len(d.sends()) == 5
    s2 = sent(AUTO_SLEEP, M)
    s2.why, s2.miss, s2.night = "raise", "no_report", True  # a silent purifier in a dark bedroom: no quick resend
    assert all(s2.report(s).kind == "none" for s in range(30, 900, 30))


def test_a_night_hold_runs_as_long_as_the_night_then_ends():  # review of beta.8 M1: no 12-hour cap while still night
    d = settled(MAN_MED, M, REQ_MED)
    d.night = True
    d.report(0, MAN_LOW)
    assert d.report(30).kind == "hold_started"
    assert d.report(14 * 3600).reason == "hold"  # 14 h later, still the night (e.g. 19:00 -> 09:00)
    d.night = False
    assert d.report(14 * 3600 + 30).reason != "hold"


def test_the_turn_down_hold_continues_while_a_lamp_is_on_at_night():  # the executor follows the night it is given
    d = settled(MAN_MED, M, REQ_MED)
    d.night = True
    d.report(0, MAN_LOW)
    d.report(30)
    assert all(d.report(s).reason == "hold" for s in range(3600, 3600 + 600, 60))  # a lamp: still night (floors)


# ---------- 0.10.0-beta.9 (#47): an unreachable purifier (connected: false, or unavailable) is silent at once ----------
def test_an_unavailable_purifier_is_silent_at_once_without_a_note_of_its_own():  # beta.9 review M1
    d = settled(AUTO_LOW, M)
    acts = [d.tick(s, available=False) for s in (0, 30, 60)]
    assert [a.note for a in acts] == ["", "", ""] and all(a.reason == "unavailable" for a in acts)  # offline-alerts notes
    assert d.st.silent and d.st.unreachable and d.sends() == []
    d.urgent, d.target = True, T  # an alert: nothing can reach it (Home Assistant refuses a call to an unavailable fan)
    assert d.tick(90).kind == "none"
    d.urgent, d.target = False, M
    a = d.report(120, AUTO_LOW, available=True)  # back: its first report ends the stop (a baseline)
    assert not d.st.silent and not d.st.unreachable and a.reason == "waiting"
    assert d.report(150).kind == "send"  # two reports: the target again


def test_a_shadow_room_gets_no_note_for_an_unavailable_purifier():
    d = settled(AUTO_LOW, M, mode=SHADOW)
    assert d.tick(0, available=False).note == "" and not d.st.silent


def test_an_unavailable_spell_during_a_silent_stop_adds_no_second_note():
    d = sent(AUTO_SLEEP, M)
    d.miss = "no_report"
    notes = [a.note for a in (d.report(s) for s in range(30, 900, 30)) if a.note]
    assert notes == ["silent"]
    assert d.tick(900, available=False).note == ""  # already silent: one note per incident
