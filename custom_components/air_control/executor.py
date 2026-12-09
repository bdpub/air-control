"""The executor: the rules' target vs. what the purifier reports -> what to send. Pure: no clock, no I/O, no Home Assistant.

Design: home-assistant docs/air-control-executor-v4.md (v4.1 with the v4.2 amendments) §3–§4, §6. One `step(...)` per Air control step returns
(new state, action); the coordinator records the action (shadow) or carries it out (active, a later release).

- A **report** is a new `last_reported` on the fan entity (Home Assistant's poll, even when nothing changed). Steps
  run on sensor changes too; those aren't reports.
- **Satisfied:** target Auto = in Auto (any airflow; Winix's Auto is in charge). Target Medium/High/Turbo = in Manual
  at exactly that airflow, or in Winix's Auto at that airflow or more ("at least"). Always: on, PlasmaWave off.
- **Send** when the last two reports (since the last send or baseline) are both unsatisfied for the current target,
  no hold (or `urgent`), >= 60 s since the last send (a resend: also a report >= 60 s after the send, so a sensor
  step just before the poll that shows the command doesn't resend it), and the budget allows: the whole target
  (Auto -> {mode: auto, plasmawave: false}; X -> {mode: manual, airflow: x, plasmawave: false}; `on: true` when off).
- **Pending** ends at the first report that fully matches the request; until then a report is ours if every field
  equals the request or its value before the send (a half-updated report; airflow may differ only when the request
  and the report are both Auto). A report equal to the last whole-target request is ours at any age (a late poll;
  after a restart); not after a `{plasmawave: false}` alone, which almost every later report would match.
- **A person** = a change that isn't ours in on/off, preset or PlasmaWave, or in airflow while Manual (before or
  after), seen on two reports -> a 30-minute hold (no sends unless `urgent`; while urgent no hold is started).
  Switched off: held 30 min, then the target with `on: true`. A PlasmaWave-only change starts no hold; during a hold,
  PlasmaWave on gets `{plasmawave: false}` alone. Winix's own Auto moving its airflow is not a person.
- **Not applied** (0.10.0-beta.4; home-assistant docs/attribution-and-versions.md, "As revised", M4/M5): after our
  send, a report showing **our mode at another speed** (we asked Manual · Medium, it says Manual · Low) without
  evidence of a person (`state_source: optimistic` = a fan action through Home Assistant or Apple Home; our
  `winix.set_state` writes no state) is **never a person's change by itself**.
- **The fork's verdict** (0.10.0-beta.7; Winix fork 2.0.3-bd.7, home-assistant docs/winix-command-state-machine.md
  §5): the fork verifies our command itself (and resends it once) and says so on the fan: `command_state` (sending |
  verifying | resending | settled), `command_outcome` and `command_id`. Only a state carrying **our own** command_id
  (the context id of our last send) is read:
  - busy (sending, verifying, resending), or not yet showing our id: nothing judged or resent (`fork_busy`), for at most
    `FORK_BUSY_MAX_S` after our call returned;
  - `confirmed`: applied; pending ends, and any later change is judged by the person rule;
  - `not_applied` / `no_report`: not applied after the fork's own resend: resent (one report suffices; spacing,
    "a report >= 60 s after the send", the budget and its stand-in Auto apply);
  - `changed`: a person's change, a 30-minute hold at once; unless it shows the state before our send (a dropped
    command that made no report: the purifier's next routine one came late): not applied;
  - `failed`: as a failed call (retried, not counted in the budget).
  With no attributes (`None`: the fork restarted) or a busy state past `FORK_BUSY_MAX_S`: a change since the send
  (seen after our call returned) is the verdict, and with no change our request is resent only after
  `VERDICT_WINDOW_S` (`verdict_wait`). Another command_id alone (e.g. a PlasmaWave-only command) is not a person: a
  person's change needs a changed mode or speed (two reports, as below). An older fork (no `command_state` attribute)
  sends nothing in an active room (`fork_required`; the coordinator raises a repair).
  Our mode at another speed is judged this way for `VERDICT_WINDOW_S` after our call returned; later, the usual rule
  (two reports) decides. "Two reports" stays for a person's change and for baselines.
- **Budget:** at most 4 resends of the same request an hour (ordinary ladder steps don't count, nor the first send
  after a person's change). When a speed's resend is refused, the stop blocks **only that request** until the hour
  since the oldest of those resends is over (owner, 2026-12-06, review M1): while the rules still want it, the room
  gets Winix's **Auto instead** (`{mode: auto, plasmawave: false}`, plus `on: true` when off; reason `budget`; the
  first carries the refused request in `refused`), retried like any send when a call fails, at most `RELEASE_TRIES`
  failed calls (M2). Anything else still goes out: an alert's Turbo, PlasmaWave off, another target. For Auto or
  PlasmaWave off itself the refusal is a `budget_hit` and only that request waits.
- **Baselines:** after a restart, an unavailable spell, or a change of the room's mode, the first report is a
  baseline (no change is judged against what came before) and two reports are needed before acting. A mode change
  also starts from a clean state (no pending, hold, request or budget).
- Modes (`input_select.air_control_<room>`): `active` and `shadow` run the executor (shadow only records), `off` and
  `fallback` don't (nobody / the watchdog commands the purifier).
- **Shadow only** (the legacy automation still writes; a would-send never applies): a change that isn't ours, matching
  a legacy `cmd` row (`by` not air_control/watchdog; `req` compared lower-case) first reported within 3 min either
  side of the row, is the **legacy** writer's: no person, no hold, a baseline, and nothing recorded against it until
  the rules' target changes. The same would-send isn't recorded again (`would_repeat`) until the target changes, a
  person's change intervenes, or a report satisfies it; so resends and the budget go unused in shadow. A report in
  Manual at another speed than every legacy speed row from 3 min before to `VERDICT_WINDOW_S` after it (no
  `state_source: optimistic`) is that row **not applied** (issue #30: the legacy "High" landing at Low): no person,
  no hold, a baseline like a legacy change, counted as `not_applied`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .model import Speed

ACTIVE, SHADOW, OFF, FALLBACK = "active", "shadow", "off", "fallback"
MODES = (SHADOW, OFF, ACTIVE, FALLBACK)
AUTO, MANUAL, SLEEP = "auto", "manual", "sleep"
AIRFLOW = {Speed.MEDIUM: "medium", Speed.HIGH: "high", Speed.TURBO: "turbo"}
_RANK = {"sleep": 0, "low": 1, "medium": 2, "high": 3, "turbo": 4}


@dataclass(frozen=True)
class ExecConfig:
    spacing_s: float = 60  # at least this long between two sends
    hold_s: float = 30 * 60  # a person's change is respected this long (also "off")
    budget: int = 4  # resends of the same request ...
    budget_window_s: float = 3600  # ... per this window


EXEC = ExecConfig()

# The Winix fork (2.0.3-bd.7) settles every command within about 195 s (two verify windows of 60 s, each with its
# poll, plus the resend); a busy state, or no state with our own command_id, is believed this long after our call
# returned: 2 x (VERIFY_WINDOW_S + one poll) + 60 (docs/winix-command-state-machine.md §3). Past it: the fallback.
FORK_BUSY_MAX_S = 240.0
FORK_BUSY = ("sending", "verifying", "resending")
SETTLED = "settled"
OUTCOMES = ("sent", "confirmed", "changed", "not_applied", "no_report", "failed")
# How long after our call returned "our mode at another speed" is judged "not applied" rather than a person's change:
# Winix's cloud has reported a command's effect up to ~6 min late (Dec 2-3: max 368 s); the card pairs a command with
# its result within the same 6 min.
VERDICT_WINDOW_S = 360.0
OPTIMISTIC = "optimistic"  # the fork's state_source after a fan action through Home Assistant (a person, Apple Home)
# A purifier that can't be reached (owner, 2026-12-07; state-machine design §5, §9; beta.7 review M1/M2): the fork
# doesn't resend on `no_report`, so Air control does, outside the budget: one quick resend (as soon as spacing and a
# report >= 60 s after the send allow), then two more VERDICT_WINDOW_S apart; then it stops with one note. While stopped
# an alert still goes through, at most once per VERDICT_WINDOW_S, and one probe goes out an hour so the stop can end by
# itself; any fresh report or a fork outcome ends it, and a restart re-checks (the stop isn't kept).
SILENT_RESENDS = 3
PROBE_S = 3600.0
# A ceiling on all of Air control's commands to one purifier in an hour (design §3); alerts are exempt (owner,
# 2026-12-06: a stop never blocks an alert). Reaching it stops the room's sends for the rest of the hour, with one note.
MAX_COMMANDS_PER_HOUR = 20
# A person's turn-down in a bedroom at night holds until the night ends (the room is light again, 09:00 at the latest;
# 07:00 without a light reading; owner, 2026-12-07/08), at least hold_s. The night always ends by 09:00, so this is only
# a backstop (review of beta.8 M1: never end a hold while the night still holds).
NIGHT_HOLD_MAX_S = 24 * 3600.0
# A dark bedroom at night is quiet (owner, 2026-12-08: every command lights the Winix display and wakes people): only
# the PM2.5 rules (these reasons) and alerts may send there. No VOC Medium, no stand-in Auto, no PlasmaWave-only send,
# no probe or silent-purifier resend. Back to Auto when the rules ask for it (a VOC burst ending: voc_clear or
# voc_vent; the PM2.5 sensor offline) is let through: it quiets the purifier, so Medium never stays on all night; it is
# retried once if it doesn't take (QUIET_AUTO_TRIES in all; review of beta.8 M2).
PM25_REASONS = ("raise", "step_down", "night_cap", "alert")
QUIET_AUTO_REASONS = ("voc_clear", "voc_vent", "sensor_offline")
QUIET_AUTO_TRIES = 2
RELEASE_TRIES = 3  # failed calls of the Auto release before it, too, waits for the budget to free (review M2)


@dataclass(frozen=True)
class Report:
    """What one report of the purifier says (the fields the executor compares)."""

    on: bool
    preset: str | None  # auto | manual | sleep | None (unknown)
    airflow: str | None  # sleep | low | medium | high | turbo | None
    plasmawave: bool | None  # None: unknown (Sleep doesn't say)


@dataclass(frozen=True)
class FanObs:
    """The purifier as observed at this step. `reported_at` is the fan entity's `last_reported`; `source` and `rsc` the
    Winix fork's `state_source` (poll | optimistic) and `reports_since_command` (kept for diagnostics); `cmd_state`,
    `cmd_outcome`, `cmd_id` its command state machine (2.0.3-bd.7); `fork_ok`: the fan has those attributes."""

    available: bool
    reported_at: datetime | None = None
    on: bool = True
    preset: str | None = None
    airflow: str | None = None
    plasmawave: bool | None = None
    source: str | None = None
    rsc: int | None = None
    cmd_state: str | None = None
    cmd_outcome: str | None = None
    cmd_id: str | None = None
    fork_ok: bool = True

    def report(self) -> Report:
        return Report(self.on, self.preset, self.airflow, self.plasmawave)


def parse_preset(preset_mode: str | None) -> tuple[str | None, bool | None]:
    """The Winix fork's preset_mode -> (preset, PlasmaWave): "Auto (PlasmaWave off)" -> ("auto", False)."""
    p = (preset_mode or "").strip().lower()
    for preset in (AUTO, MANUAL, SLEEP):
        if p.startswith(preset):
            return preset, (None if preset == SLEEP else "plasmawave off" not in p)
    return None, None


@dataclass(frozen=True)
class ExecState:
    """What the executor remembers for one room (persisted with the room)."""

    mode: str = ""  # the room's mode at the last step ("" before the first)
    last_reported: datetime | None = None  # the last report seen
    prev: Report | None = None  # that report (None: the next report is a baseline)
    recent: tuple[Report, ...] = ()  # the last two reports since the last send or baseline
    cand: Report | None = None  # a change that isn't ours, seen on one report (a person's if the next confirms it)
    cand_from: Report | None = None  # what it changed from
    last_request: dict[str, Any] | None = None  # what we sent (or, in shadow, would have sent) last
    sent_at: datetime | None = None
    before: Report | None = None  # the report before that send (a half-updated report mixes the two)
    pending: bool = False
    hold_until: datetime | None = None
    resends: tuple[tuple[datetime, str], ...] = ()  # resends of the same request (for the budget)
    budget_key: str = ""  # the request the budget stopped, until budget_until
    budget_until: datetime | None = None
    released: bool = False  # the stopped request is a speed: Winix's Auto stands in for it until budget_until
    release_tries: int = 0  # failed calls of that Auto release (RELEASE_TRIES at most)
    person_at: datetime | None = None  # the last person's change (a send after it is not a resend)
    cand_at: datetime | None = None  # when the change in `cand` was first reported
    unmet: bool = False  # shadow: no report has satisfied the target since the last would-send (don't repeat it)
    legacy_target: int | None = None  # shadow: the target when the legacy automation last moved the purifier
    last_ok: str = ""  # the request whose last call returned ok ("" after a failed one): only its resends use the budget
    failed: bool = False  # the last call failed
    counting: bool = False  # the send in flight is a resend that uses the budget once it returns ok
    in_flight: bool = False  # our call is running (active rooms: from mark_sent to send_done)
    done_at: datetime | None = None  # when our last call returned ok: the verdict window starts here
    not_applied: bool = False  # a fresh report showed our mode at another speed (cleared by a match or a new send)
    cand_ev: bool = False  # the change in `cand` came with evidence of a person (state_source: optimistic)
    send_id: str | None = None  # the context id of our last send (the fork's command_id for it)
    own: str = ""  # what the fork has said about it: "" (nothing yet) | "busy" | an outcome
    fork_none: bool = False  # after our send the fork showed no command state (it restarted): the fallback
    silent_resends: int = 0  # Air control's resends after the fork's no_report (SILENT_RESENDS at most)
    silent: bool = False  # stopped: the purifier can't be reached; nothing is sent until it reports again
    sends_hour: tuple[datetime, ...] = ()  # our commands in the last hour (MAX_COMMANDS_PER_HOUR)
    ceiling_until: datetime | None = None  # the hourly ceiling was reached: no sends but alerts until then
    night_hold: bool = False  # the hold is a bedroom's night turn-down: it ends when the night ends (after hold_min)
    unreachable: bool = False  # the fan was unavailable (connected: false, or failing polls): silent until it's back
    quiet_tries: int = 0  # back-to-Auto commands sent in a quiet bedroom for the current request (QUIET_AUTO_TRIES)
    hold_min: datetime | None = None  # ... but not before this (hold_s after it started)


@dataclass(frozen=True)
class LegacyCmd:
    """A legacy writer's `cmd` row in the room's activity log (shadow only): `req` lower-case, `at` when logged."""

    req: str
    at: datetime


LEGACY_WINDOW_S = 180  # a change first reported within 3 min either side of a legacy cmd row is the legacy writer's
OWN_WRITERS = ("air_control", "watchdog")


def legacy_from_row(value: str | None) -> LegacyCmd | None:
    """A legacy writer's cmd row from an activity-log value, e.g. {"t":"cmd","req":"high",...,"by":"pm25_auto",
    "at":1796442300} or the alert script's {"t":"cmd","req":"Turbo",...,"by":"Air quality alerts",...}; else None."""
    try:
        e = json.loads(value or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(e, dict) or e.get("t") != "cmd" or not e.get("req") or not e.get("by") or e["by"] in OWN_WRITERS:
        return None
    if not isinstance(e.get("at"), (int, float)):
        return None
    return LegacyCmd(str(e["req"]).lower(), datetime.fromtimestamp(e["at"], tz=timezone.utc))


@dataclass(frozen=True)
class Action:
    """What the executor does now. kind: none | send | hold_started | budget_hit. reason: a code (see step()).
    `person`: a person's change was confirmed at this step (also when `urgent` started no hold); `legacy`: a change
    by the legacy automation was confirmed (shadow); `report`: this step took in a new report; `not_applied`: this
    report showed our mode at another speed after our send (in shadow: after a legacy writer's command); `refused`:
    the request the budget stopped (with the Auto release, or a budget_hit)."""

    kind: str
    reason: str
    payload: dict[str, Any] | None = None
    until: datetime | None = None
    person: bool = False
    legacy: bool = False
    report: bool = False
    not_applied: bool = False
    refused: dict[str, Any] | None = None
    note: str = ""  # a one-time note to send now: silent (can't reach the purifier) | ceiling (the hourly ceiling)


def satisfied(target: Speed, r: Report) -> bool:
    if not r.on or r.plasmawave is True:
        return False
    if target == Speed.AUTO:
        return r.preset == AUTO
    want = AIRFLOW[target]
    if r.preset == MANUAL:
        return r.airflow == want
    if r.preset == AUTO:
        return _RANK.get(r.airflow or "", -1) >= _RANK[want]
    return False


def request_for(target: Speed, r: Report) -> dict[str, Any]:
    req: dict[str, Any] = {"on": True} if not r.on else {}
    if target == Speed.AUTO:
        req.update({"mode": AUTO, "plasmawave": False})
    else:
        req.update({"mode": MANUAL, "airflow": AIRFLOW[target], "plasmawave": False})
    return req


def _key(req: dict[str, Any]) -> str:
    """The request, for "the same request again" (switching on doesn't make it a different one)."""
    if "mode" not in req:
        return "plasmawave_off"
    return req["mode"] if req["mode"] == AUTO else f"{req['mode']}:{req['airflow']}"


def matches(req: dict[str, Any], r: Report) -> bool:
    """The report shows the whole request (we never request off, so it must be on)."""
    if not r.on:
        return False
    if "mode" in req and r.preset != req["mode"]:
        return False
    if "airflow" in req and r.airflow != req["airflow"]:
        return False
    return "plasmawave" not in req or r.plasmawave == req["plasmawave"]


def legacy_matches(req: str, r: Report) -> bool:
    """The report shows what a legacy cmd row asked for (auto | low/medium/high/turbo | plasmawave_off)."""
    if not r.on:
        return False
    if req == AUTO:
        return r.preset == AUTO
    if req == "plasmawave_off":
        return r.plasmawave is False
    return req in _RANK and r.preset == MANUAL and r.airflow == req


def _by_legacy(r: Report, first_seen: datetime | None, legacy: tuple[LegacyCmd, ...]) -> bool:
    if first_seen is None:
        return False
    return any(legacy_matches(c.req, r) and abs((first_seen - c.at).total_seconds()) <= LEGACY_WINDOW_S for c in legacy)


def _ours(st: ExecState, r: Report) -> bool:
    # equal to the last request, at any age: only for a whole target (a {plasmawave: false} alone would match almost
    # every later report, a person's changes included)
    if st.last_request is not None and "mode" in st.last_request and matches(st.last_request, r):
        return True
    if not (st.pending and st.last_request is not None and st.before is not None):
        return False
    req, b = st.last_request, st.before
    return (
        r.on in (True, b.on)
        and r.preset in (req.get("mode", b.preset), b.preset)
        and (r.airflow in (req.get("airflow", b.airflow), b.airflow) or (req.get("mode") == AUTO and r.preset == AUTO))
        and r.plasmawave in (req.get("plasmawave", b.plasmawave), b.plasmawave)
    )


def changed(a: Report, b: Report) -> set[str]:
    """What a person could have changed: on/off, preset, PlasmaWave; airflow only while Manual (before or after)."""
    out = {f for f in ("on", "preset", "plasmawave") if getattr(a, f) != getattr(b, f)}
    if MANUAL in (a.preset, b.preset) and a.airflow != b.airflow:
        out.add("airflow")
    return out


def _forget_reports(st: ExecState) -> ExecState:
    """The next new report is a baseline (last_reported stays: the report already seen isn't counted again)."""
    return replace(st, prev=None, recent=(), cand=None, cand_from=None, cand_ev=False)


def restarted(st: ExecState) -> ExecState:
    """After Air control starts: the hold, the last request, the budget and the verdict window are kept; no call is in
    flight any more; the next new report is a baseline, and two reports are needed before acting."""
    return replace(_forget_reports(st), in_flight=False, silent=False, silent_resends=0, unreachable=False)  # re-checked


SPEEDS = ("low", "medium", "high", "turbo")


def mismatch(req: dict[str, Any] | None, r: Report) -> bool:
    """Our mode at another speed: we asked Manual at an airflow; the report is on, in Manual, at a different airflow."""
    return (
        req is not None and req.get("mode") == MANUAL and "airflow" in req
        and r.on and r.preset == MANUAL and r.airflow is not None and r.airflow != req["airflow"]
    )


def _in_window(st: ExecState, at: datetime) -> bool:
    """From our send until VERDICT_WINDOW_S after the call returned."""
    if st.in_flight:
        return True
    return st.done_at is not None and timedelta(0) <= at - st.done_at <= timedelta(seconds=VERDICT_WINDOW_S)


def fresh(st: ExecState, r: Report, at: datetime) -> bool:
    """The fallback's verdict (the fork said nothing about our send): a change since the send, seen after our call
    returned (Winix reports only on change; set_state writes no state)."""
    if st.in_flight or st.done_at is None or at < st.done_at:
        return False
    return not _same(r, st.before)


def _same(r: Report, b: Report | None) -> bool:
    return b is not None and (r.on, r.preset, r.airflow) == (b.on, b.preset, b.airflow)


def _watching(st: ExecState) -> bool:
    """Our last send was a whole target (a mode) and its call returned: the fork's verdict on it is wanted."""
    return st.send_id is not None and st.done_at is not None and st.last_request is not None and "mode" in st.last_request


def fork_busy(st: ExecState, at: datetime) -> bool:
    """The fork is still on our command (or hasn't shown our command_id yet), within FORK_BUSY_MAX_S."""
    return (
        _watching(st) and st.own in ("", "busy") and not st.fork_none
        and (at - st.done_at).total_seconds() < FORK_BUSY_MAX_S
    )


def fallback(st: ExecState, at: datetime) -> bool:
    """No verdict from the fork: it restarted (no attributes), or stayed busy past FORK_BUSY_MAX_S."""
    return _watching(st) and st.own in ("", "busy") and not fork_busy(st, at)


def _legacy_not_applied(r: Report, prev: Report | None, at: datetime, legacy: tuple[LegacyCmd, ...]) -> bool:
    """Shadow: a change (from the previous report) to Manual at another speed than every legacy speed row from
    LEGACY_WINDOW_S before to VERDICT_WINDOW_S after it (the legacy writer's command didn't take). Unchanged polls of a
    purifier already elsewhere are no verdict (review: false positives)."""
    if prev is None or (r.on, r.preset, r.airflow) == (prev.on, prev.preset, prev.airflow):
        return False
    if not (r.on and r.preset == MANUAL and r.airflow):
        return False
    rows = [c for c in legacy if c.req in SPEEDS and -LEGACY_WINDOW_S <= (at - c.at).total_seconds() <= VERDICT_WINDOW_S]
    return bool(rows) and all(c.req != r.airflow for c in rows)


def _on_report(
    st: ExecState, r: Report, at: datetime, mode: str, legacy: tuple[LegacyCmd, ...], fan: FanObs
) -> tuple[ExecState, str]:
    """Take in one report: end pending, judge our send (not applied), track a change that isn't ours.
    Returns "" | "person" | "plasmawave" | "legacy" (shadow: the change matches a legacy cmd row) | "not_applied" |
    "legacy_not_applied" (shadow: a legacy speed row that didn't take)."""
    kind = ""
    ours = _ours(st, r)
    if st.pending and st.last_request is not None and matches(st.last_request, r):
        st = replace(st, pending=False)
    newly = ""  # an outcome the fork has just settled on for our send
    if mode == ACTIVE and _watching(st) and at >= st.done_at and fan.fork_ok:
        if fan.cmd_id is not None and fan.cmd_id == st.send_id:
            if fan.cmd_state in FORK_BUSY and st.own in ("", "busy"):
                st = replace(st, own="busy")
            elif fan.cmd_state == SETTLED and fan.cmd_outcome in OUTCOMES and st.own != fan.cmd_outcome:
                newly = fan.cmd_outcome
                st = replace(st, own=newly)
        elif fan.cmd_state is None and fan.cmd_id is None:  # no command since the fork started: it restarted
            st = replace(st, fork_none=True)
    reported_again = st.prev is not None and not _same(r, st.prev) or newly not in ("", "no_report")
    if reported_again and (st.silent or st.silent_resends):  # the purifier reports again: the silent stop ends
        st = replace(st, silent=False, silent_resends=0)
    if reported_again and not newly and st.own == "no_report":
        # a fresh report after the fork's no_report (design §5): it is judged as it is: satisfied, or a person's change
        st = replace(st, own="reported")
    if newly == "confirmed":
        st = replace(st, pending=False)
    elif newly == "failed":  # as a failed call: retried, and not counted in the budget
        st = replace(st, failed=True, last_ok="")
    if newly == "changed" and st.prev is not None:
        recent = (*st.recent, r)[-2:]
        common = dict(last_reported=at, prev=r, recent=recent, cand=None, cand_from=None, cand_at=None, cand_ev=False)
        if _same(r, st.before):  # the state before our send: a dropped command, not a person
            return replace(st, not_applied=True, **common), ("" if st.not_applied else "not_applied")
        return replace(st, not_applied=False, **common), "person"  # by timing (the fork): a person's change
    evidence = fan.source == OPTIMISTIC  # a fan action through Home Assistant or Apple Home (ours writes no state)
    ours_window = (
        mode == ACTIVE and not evidence and st.own not in ("confirmed", "changed", "reported") and _in_window(st, at)
        and mismatch(st.last_request, r)
    )
    legacy_na = mode == SHADOW and not evidence and _legacy_not_applied(r, st.prev, at, legacy)
    cand, cand_from, cand_at, cand_ev = st.cand, st.cand_from, st.cand_at, st.cand_ev
    recent = (*st.recent, r)[-2:]
    not_applied = False
    if st.prev is None:  # a baseline: nothing to compare with
        cand = cand_from = cand_at = None
        cand_ev = False
    elif legacy_na or (ours_window and not (cand is not None and cand_ev)):
        # our mode at another speed after a send: not applied (once fresh) or not judged yet; never a person's change
        cand = cand_from = cand_at = None
        cand_ev = False
        if legacy_na:
            kind, recent = "legacy_not_applied", (r,)  # like a legacy change: no hold, no person; a baseline
        elif st.own == "not_applied" or (fallback(st, at) and fresh(st, r, at)):
            # not applied after the fork's own resend (or, without the fork's word, a change since the send); reported
            # once per incident, not on every poll that repeats it
            kind, not_applied = ("" if st.not_applied else "not_applied"), True
        else:
            not_applied = st.not_applied  # still our mode at another speed: a verdict already reached stands
    elif (
        newly == "not_applied" and not evidence and not matches(st.last_request or {}, r)
        and not (cand is not None and cand_ev)  # a change through Home Assistant seen first stays a person's
    ):
        # the fork's verdict on a report of another shape (Auto not taken, nothing reported at all): not applied
        cand = cand_from = cand_at = None
        cand_ev = False
        kind, not_applied = ("" if st.not_applied else "not_applied"), True
    elif cand is not None and cand_from is not None:  # second report after a change that wasn't ours
        diff = set() if ours else changed(cand_from, r)
        if diff and mode == SHADOW and _by_legacy(r, cand_at, legacy):
            kind, recent = "legacy", (r,)  # the legacy writer's: no hold, no person; a baseline
        elif diff:
            kind = "plasmawave" if diff == {"plasmawave"} else "person"
        cand = cand_from = cand_at = None
        cand_ev = False
    elif not ours and changed(st.prev, r):
        cand, cand_from, cand_at, cand_ev = r, st.prev, at, evidence
    if not not_applied and not kind and cand is None and st.not_applied and st.last_request is not None \
            and not matches(st.last_request, r):
        not_applied = True  # the fork's verdict stands while the purifier still doesn't show our request
    return replace(st, last_reported=at, prev=r, recent=recent, cand=cand, cand_from=cand_from, cand_at=cand_at,
                   cand_ev=cand_ev, not_applied=not_applied), kind


def step(
    st: ExecState,
    target: Speed,
    urgent: bool,
    fan: FanObs,
    mode: str,
    now: datetime,
    cfg: ExecConfig = EXEC,
    legacy: tuple[LegacyCmd, ...] = (),
    defer: bool = False,
    busy: bool = False,
    cid: str | None = None,
    night: bool = False,
    target_why: str = "",
) -> tuple[ExecState, Action]:
    """One executor step. `target_why`: the rules' reason for the target (a PM2.5 rule, a VOC code, ...): in a dark
    bedroom at night only PM2.5 rules and alerts send (`quiet`). `night`: a bedroom's night now (dark by its light sensor, or the clock's night without a
    reading; the coordinator's). `cid`: the context id a send made at this step will carry (when not deferred; the
    coordinator passes it to `mark_sent`). `defer`: a send is returned but not recorded in the state; the caller records it with
    `mark_sent` once it has re-checked the mode, right before the call (active rooms). `busy`: a send is in flight for
    this room: reports are still taken in, but nothing new is sent ("sending") until it is done.
    Reasons: Reasons: off | fallback (the mode) · unavailable · baseline (waiting for reports) ·
    checking (a change that isn't ours, waiting for the next report) · hold · satisfied · waiting (one unsatisfied
    report) · spacing · fork_busy (the fork is still on our command, FORK_BUSY_MAX_S at most) · verdict_wait (no word
    from the fork and no change: VERDICT_WINDOW_S) · fork_required (an older fork: no sends) · quiet (a dark bedroom at
    night: only PM2.5 rules and alerts send) · silent (the purifier
    can't be reached: no sends until it reports; `note` "silent" once) · ceiling (MAX_COMMANDS_PER_HOUR; alerts exempt;
    `note` "ceiling" once) · budget ·
    would_repeat (shadow: the same would-send again, not recorded) · legacy (shadow: the
    legacy automation moved the purifier; nothing recorded against that until the target changes); a send:
    two_reports · resend · not_applied (a resend after a fresh report showed our mode at another speed) · urgent
    (through a hold) · hold_ended · plasmawave (alone, during a hold) · budget (Winix's Auto standing in for a speed the
    budget stopped; the first carries that speed's request in `refused`); hold_started: person; budget_hit: budget (Auto or PlasmaWave off
    refused, as payload and `refused`); sending (busy). `legacy`: the legacy automation's cmd rows (shadow only)."""
    new = fan.available and fan.reported_at is not None and fan.reported_at != st.last_reported and mode not in (OFF, FALLBACK)
    st, act = _step(st, target, urgent, fan, mode, now, cfg, legacy, (defer, busy, cid, fan.fork_ok, urgent, night, target_why), night)
    return st, replace(act, report=new)


def _step(
    st: ExecState,
    target: Speed,
    urgent: bool,
    fan: FanObs,
    mode: str,
    now: datetime,
    cfg: ExecConfig,
    legacy: tuple[LegacyCmd, ...],
    how: tuple[bool, bool, str | None, bool, bool, bool, str],
    night: bool = False,
) -> tuple[ExecState, Action]:
    if mode != st.mode:  # entering active, leaving fallback, ...: a baseline from a clean state
        st = ExecState(mode=mode, last_reported=st.last_reported)
    if mode in (OFF, FALLBACK):
        return st, Action("none", mode)
    if not fan.available:  # nothing sent, nothing judged; the first report after it returns is a baseline
        # unreachable (#47): the Winix fork makes the fan unavailable as soon as the cloud says `connected: false`
        # (or its polls keep failing). In an active room that is the silent stop at once; nothing is sent meanwhile
        # (Home Assistant refuses a call to an unavailable fan: an alert or a probe could only fail), and the purifier's
        # first report when it's back ends it. No note of Air control's own (review of beta.9 M1: fans blip unavailable
        # for under a minute several times a week): the offline-alerts automation (30 min, then "back online") is the
        # only offline note
        st = _forget_reports(st)
        if mode == ACTIVE:
            return replace(st, silent=True, unreachable=True), Action("none", "unavailable")
        return st, Action("none", "unavailable")
    if st.unreachable:  # back: it reports again, so the silent stop ends (this first report is a baseline)
        st = replace(st, unreachable=False, silent=False, silent_resends=0)

    night_over = st.night_hold and not night and st.hold_min is not None and now >= st.hold_min
    hold_ended = st.hold_until is not None and (now >= st.hold_until or night_over)
    if hold_ended or st.hold_until is None:
        st = replace(st, hold_until=None, night_hold=False, hold_min=None)
    if st.budget_until is not None and now >= st.budget_until:
        st = replace(st, budget_key="", budget_until=None, released=False, release_tries=0)
    window = timedelta(seconds=cfg.budget_window_s)
    st = replace(st, resends=tuple(x for x in st.resends if now - x[0] < window),
                 sends_hour=tuple(t for t in st.sends_hour if now - t < timedelta(hours=1)))
    if st.ceiling_until is not None and now >= st.ceiling_until:
        st = replace(st, ceiling_until=None)

    person = was_legacy = not_applied = False
    if fan.reported_at is not None and fan.reported_at != st.last_reported:
        st, kind = _on_report(st, fan.report(), fan.reported_at, mode, legacy, fan)
        was_legacy = kind in ("legacy", "legacy_not_applied")
        not_applied = kind in ("not_applied", "legacy_not_applied")
        if was_legacy:
            st = replace(st, legacy_target=int(target))
        if kind == "person":
            person = True
            st = replace(st, person_at=now)
            if not urgent:
                # a bedroom's turn-down at night holds until the night ends (the room is light again; owner,
                # 2026-12-07/08), at least hold_s; otherwise hold_s
                lower = st.prev is not None and turned_down(st.prev, target)
                short = now + timedelta(seconds=cfg.hold_s)
                at_night = night and lower
                until = now + timedelta(seconds=NIGHT_HOLD_MAX_S) if at_night else short
                st = replace(st, hold_until=until, pending=False, night_hold=at_night, hold_min=short if at_night else None)
                return st, Action("hold_started", "person", until=until, person=True)
    st, act = _act(st, target, urgent, now, cfg, mode, person, hold_ended, how)
    if not night:
        st = replace(st, quiet_tries=0)
    elif act.kind == "send" and act.payload and not urgent and _quiet_auto(act.payload, act.reason, how[6]):
        st = replace(st, quiet_tries=st.quiet_tries + 1)  # a quieting Auto in a dark bedroom: QUIET_AUTO_TRIES in all
    return st, replace(act, legacy=was_legacy, not_applied=not_applied)


def _act(
    st: ExecState,
    target: Speed,
    urgent: bool,
    now: datetime,
    cfg: ExecConfig,
    mode: str,
    person: bool,
    hold_ended: bool,
    how: tuple[bool, bool, str | None, bool, bool, bool, str],
) -> tuple[ExecState, Action]:
    if st.cand is not None:
        return st, Action("none", "checking", person=person)
    if not st.recent:
        return st, Action("none", "baseline", person=person)
    cur = st.recent[-1]
    if st.legacy_target is not None:
        # shadow: as the only writer, the purifier would still be where the legacy automation took it from, so a
        # would-send against the legacy write says nothing; record again once the rules' target changes
        if mode == SHADOW and st.legacy_target == target and st.cand is None:
            return st, Action("none", "legacy", person=person)
        st = replace(st, legacy_target=None)

    if st.hold_until is not None and not urgent:
        if cur.on and cur.plasmawave:
            return _send(st, {"plasmawave": False}, lambda r: bool(r.on and r.plasmawave), now, cfg, "plasmawave", person, mode, how)
        return st, Action("none", "hold", person=person)
    if satisfied(target, cur):
        return replace(st, unmet=False, quiet_tries=0), Action("none", "satisfied", person=person)
    req = request_for(target, cur)
    if st.released and st.budget_key == _key(req):
        # the speed the budget stopped (owner, review M1): Winix's Auto stands in for it until the budget frees;
        # an alert's Turbo, PlasmaWave off or another target are other requests and still go out. A failed release is
        # retried like any send, up to RELEASE_TRIES failed calls (review M2)
        if satisfied(Speed.AUTO, cur) or st.release_tries >= RELEASE_TRIES:
            return st, Action("none", "budget", person=person)
        return _send(st, request_for(Speed.AUTO, cur), lambda r: not satisfied(Speed.AUTO, r), now, cfg, "budget", person, mode, how)
    why = "urgent" if st.hold_until is not None else "hold_ended" if hold_ended else "two_reports"
    return _send(st, req, lambda r: not satisfied(target, r), now, cfg, why, person, mode, how)


def _send(
    st: ExecState,
    req: dict[str, Any],
    unsatisfied: Callable[[Report], bool],
    now: datetime,
    cfg: ExecConfig,
    why: str,
    person: bool,
    mode: str,
    how: tuple[bool, bool, str | None, bool, bool, bool, str],
) -> tuple[ExecState, Action]:
    defer, busy, cid, fork_ok, urgent, quiet, target_why = how
    # not applied: one fresh report of our mode at another speed is enough (it is still the latest report)
    na = st.not_applied and bool(st.recent) and unsatisfied(st.recent[-1])
    if not na and (len(st.recent) < 2 or not all(unsatisfied(r) for r in st.recent)):
        return st, Action("none", "waiting", person=person)
    if busy:  # a send for this room is still in flight: wait for it, never stack a second one
        return st, Action("none", "sending", person=person)
    if mode == ACTIVE and not fork_ok:  # an older Winix fork: no command state machine, so nothing is sent
        return st, Action("none", "fork_required", person=person)
    through = ""  # a send through the silent stop: "alert" (once per VERDICT_WINDOW_S) or "probe" (once an hour)
    if mode == ACTIVE and st.silent:  # the purifier can't be reached
        since = (now - st.sent_at).total_seconds() if st.sent_at is not None else float("inf")
        if urgent and since >= VERDICT_WINDOW_S:
            through = "alert"
        elif since >= PROBE_S:
            through = "probe"
        else:
            return st, Action("none", "silent", person=person)
    if mode == ACTIVE and not urgent:  # the hourly ceiling; alerts are exempt
        if st.ceiling_until is not None:
            return st, Action("none", "ceiling", until=st.ceiling_until, person=person)
        if len(st.sends_hour) >= MAX_COMMANDS_PER_HOUR:
            # one episode, one note: stopped until half the ceiling has aged out of the hour
            ordered = sorted(st.sends_hour)
            until = ordered[len(ordered) - MAX_COMMANDS_PER_HOUR // 2 - 1] + timedelta(hours=1)
            return replace(st, ceiling_until=until), Action("none", "ceiling", until=until, person=person, note="ceiling")
    if st.sent_at is not None and (now - st.sent_at).total_seconds() < cfg.spacing_s:
        return st, Action("none", "spacing", person=person)
    key = _key(req)
    resend = _resend(st, key)
    if resend and mode == SHADOW:
        # a would-send never applies, so "still unsatisfied" says nothing about the purifier: record each target
        # once, until the target changes, a person's change intervenes, or a report satisfies it
        if st.unmet:
            return st, Action("none", "would_repeat", person=person)
        resend = False  # met since: a new would-send, not a resend (shadow leaves the budget unused)
    if mode == ACTIVE and quiet and not urgent:  # a dark bedroom at night: only PM2.5 rules, alerts, and quieting Auto
        if _quiet_auto(req, why, target_why):
            if st.quiet_tries >= QUIET_AUTO_TRIES:  # counted when sent (_step)
                return st, Action("none", "quiet", person=person)
        elif not _quiet_ok(st, req, why, target_why, resend, through):
            return st, Action("none", "quiet", person=person)
    if resend and "mode" in req and not na and not st.failed and mode == ACTIVE:
        if fork_busy(st, now):  # the fork is still verifying (or resending) our command: its verdict comes first
            return st, Action("none", "fork_busy", person=person)
        if fallback(st, now) and (now - st.done_at).total_seconds() < VERDICT_WINDOW_S:
            return st, Action("none", "verdict_wait", person=person)  # no word from the fork and no change yet
    if through:
        reason = "probe" if through == "probe" else why
        return _sent(st, req, Action("send", reason, payload=req, person=person), now, mode, defer, why == "urgent", cid)
    silent = resend and mode == ACTIVE and st.own == "no_report"
    if silent:
        # the fork's no_report (it doesn't resend on it): one quick resend, then two more VERDICT_WINDOW_S apart, all
        # outside the budget; then stop with one note (see SILENT_RESENDS)
        if st.silent_resends >= SILENT_RESENDS:
            return replace(st, silent=True), Action("none", "silent", person=person, note="" if st.silent else "silent")
        if st.silent_resends == 0:  # the quick one: as soon as a report >= 60 s after the send could have shown it
            if st.last_reported is None or (st.last_reported - st.sent_at).total_seconds() < cfg.spacing_s:
                return st, Action("none", "spacing", person=person)
        elif (now - st.done_at).total_seconds() < VERDICT_WINDOW_S:
            return st, Action("none", "verdict_wait", person=person)
        return _sent(st, req, Action("send", "no_report", payload=req, person=person), now, mode, defer, why == "urgent", cid)
    if resend:
        # the purifier must have had a report >= 60 s after the send to show it (not a step 2 s before that poll)
        if st.last_reported is None or st.sent_at is None or (st.last_reported - st.sent_at).total_seconds() < cfg.spacing_s:
            return st, Action("none", "spacing", person=person)
        if st.budget_key == key:
            return st, Action("none", "budget", person=person)
    if resend and st.last_ok == key:  # the last call of it returned ok and the purifier reports something else: budget
        same = [t for t, k in st.resends if k == key]
        if len(same) >= cfg.budget:
            if st.released and why == "budget":  # Auto itself won't hold either: stop releasing until the budget frees
                return replace(st, release_tries=RELEASE_TRIES), Action("none", "budget", person=person)
            until = min(same) + timedelta(seconds=cfg.budget_window_s)
            if "airflow" in req and not (quiet and not urgent):  # a dark bedroom gets no stand-in Auto (quiet)
                # a speed the purifier won't hold (owner, 2026-12-06): Winix's Auto instead (PlasmaWave off); only this
                # request is stopped (review M1), and the release is retried if its call fails (M2)
                release = request_for(Speed.AUTO, st.recent[-1])
                act = Action("send", "budget", payload=release, until=until, person=person, refused=req)
                st = replace(st, budget_key=key, budget_until=until, released=True, release_tries=0)
                return _sent(st, release, act, now, mode, defer, False, cid)
            act = Action("budget_hit", "budget", payload=req, until=until, person=person, refused=req)
            return replace(st, budget_key=key, budget_until=until), act
    reason = why if why == "budget" else ("not_applied" if na else "resend") if resend else why
    act = Action("send", reason, payload=req, person=person)
    return _sent(st, req, act, now, mode, defer, why == "urgent", cid)


def _sent(
    st: ExecState, req: dict[str, Any], act: Action, now: datetime, mode: str, defer: bool, urgent: bool,
    cid: str | None = None,
) -> tuple[ExecState, Action]:
    if defer:  # the coordinator records it (mark_sent) right before its call
        return st, act
    st = mark_sent(st, req, now, shadow=mode == SHADOW, urgent=urgent, cid=cid)
    return (st if mode == SHADOW else send_done(st, req, True, now)), act


def _quiet_auto(req: dict[str, Any], why: str, target_why: str) -> bool:
    """Back to Auto because the rules ask for it (QUIET_AUTO_REASONS): it quiets the purifier."""
    return req.get("mode") == AUTO and why != "budget" and target_why in QUIET_AUTO_REASONS


def _quiet_ok(st: ExecState, req: dict[str, Any], why: str, target_why: str, resend: bool, through: str) -> bool:
    """What else may send in a dark bedroom at night: the PM2.5 rules (PM25_REASONS), not probes, silent resends,
    the stand-in Auto or PlasmaWave alone."""
    if through == "probe" or why in ("budget", "plasmawave") or (resend and st.own == "no_report"):
        return False
    return target_why in PM25_REASONS


def _resend(st: ExecState, key: str) -> bool:
    """The same request again, with no person's change since the last send ("it keeps changing back")."""
    return (
        st.last_request is not None
        and _key(st.last_request) == key
        and not (st.person_at is not None and st.sent_at is not None and st.person_at > st.sent_at)
    )


def turned_down(r: Report, target: Speed) -> bool:
    """A change to less than the target: off, Sleep, or a lower speed (for an Auto target: Manual at Low or Sleep).
    Choosing Auto is never a turn-down (Winix's Auto may run it at Low for the moment)."""
    if not r.on or r.preset == SLEEP:
        return True
    if r.preset == AUTO:
        return False
    rank = _RANK.get(r.airflow or "", -1)
    if target == Speed.AUTO:
        return r.preset == MANUAL and rank <= _RANK["low"]
    return rank < _RANK[AIRFLOW[target]]


def mark_sent(
    st: ExecState, req: dict[str, Any], now: datetime, shadow: bool = False, urgent: bool = False, cid: str | None = None
) -> ExecState:
    """Record a send (in active rooms: under the room's lock, after the last mode check, right before the call): the
    last request, pending, the report before it. Two new reports are needed before judging (and sending) again. An
    urgent send (an alert through a person's hold) ends the hold: when the alert ends, the room returns to the rules'
    target instead of staying at our Turbo until the hold would have expired."""
    key = _key(req)
    # a resend after the fork's no_report: outside the budget, and counted toward SILENT_RESENDS
    silent = not shadow and st.own == "no_report" and st.last_request is not None and _key(st.last_request) == key
    return replace(
        st,
        silent_resends=st.silent_resends + 1 if silent else 0,
        sends_hour=st.sends_hour if shadow else (*st.sends_hour, now),
        last_request=req,
        sent_at=now,
        before=st.recent[-1] if st.recent else st.prev,
        pending=True,
        recent=(),
        unmet=True,
        counting=_resend(st, key) and st.last_ok == key and not shadow and not silent,
        hold_until=None if urgent else st.hold_until,
        in_flight=not shadow,
        done_at=None,
        not_applied=False,
        send_id=cid,
        own="",
        fork_none=False,
    )


def send_done(st: ExecState, req: dict[str, Any], ok: bool, now: datetime) -> ExecState:
    """The call's result (active rooms). Spacing runs from now (the call's end), and reports from during the call
    don't count toward the next send. Only a resend whose call returned ok uses the budget (a purifier that keeps
    changing back, not a Winix cloud that fails); a call that succeeds after failures clears the budget (not the
    release's stop; a failed release counts toward RELEASE_TRIES). An ok call opens the verdict window (`done_at`)."""
    key, was_failed, counted = _key(req), st.failed, st.counting
    st = replace(st, sent_at=now, recent=(), counting=False, in_flight=False, done_at=now if ok else None)
    if not ok:
        tries = st.release_tries + 1 if st.released and key == AUTO else st.release_tries
        return replace(st, last_ok="", failed=True, release_tries=tries)
    st = replace(st, last_ok=key, failed=False, resends=(*st.resends, (now, key)) if counted else st.resends)
    if was_failed and not st.released:
        st = replace(st, budget_key="", budget_until=None)
    return st


# ---- persistence (the coordinator stores this with the room) ----
def _r2d(r: Report | None) -> dict[str, Any] | None:
    return None if r is None else {"on": r.on, "preset": r.preset, "airflow": r.airflow, "plasmawave": r.plasmawave}


def _d2r(d: dict[str, Any] | None) -> Report | None:
    return None if d is None else Report(bool(d["on"]), d.get("preset"), d.get("airflow"), d.get("plasmawave"))


def _t(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


def _p(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v) if v else None


def to_dict(st: ExecState) -> dict[str, Any]:
    return {
        "mode": st.mode,
        "last_reported": _t(st.last_reported),
        "prev": _r2d(st.prev),
        "recent": [_r2d(r) for r in st.recent],
        "cand": _r2d(st.cand),
        "cand_from": _r2d(st.cand_from),
        "last_request": st.last_request,
        "sent_at": _t(st.sent_at),
        "before": _r2d(st.before),
        "pending": st.pending,
        "hold_until": _t(st.hold_until),
        "resends": [[_t(t), k] for t, k in st.resends],
        "budget_key": st.budget_key,
        "budget_until": _t(st.budget_until),
        "released": st.released,
        "release_tries": st.release_tries,
        "person_at": _t(st.person_at),
        "cand_at": _t(st.cand_at),
        "unmet": st.unmet,
        "legacy_target": st.legacy_target,
        "last_ok": st.last_ok,
        "failed": st.failed,
        "counting": st.counting,
        "in_flight": st.in_flight,
        "done_at": _t(st.done_at),
        "not_applied": st.not_applied,
        "cand_ev": st.cand_ev,
        "send_id": st.send_id,
        "silent_resends": st.silent_resends,
        "silent": st.silent,
        "sends_hour": [_t(t) for t in st.sends_hour],
        "ceiling_until": _t(st.ceiling_until),
        "night_hold": st.night_hold,
        "quiet_tries": st.quiet_tries,
        "unreachable": st.unreachable,
        "hold_min": _t(st.hold_min),
        "own": st.own,
        "fork_none": st.fork_none,
    }


def from_dict(d: dict[str, Any]) -> ExecState:
    return ExecState(
        mode=d.get("mode", ""),
        last_reported=_p(d.get("last_reported")),
        prev=_d2r(d.get("prev")),
        recent=tuple(r for r in (_d2r(x) for x in d.get("recent", [])) if r is not None),
        cand=_d2r(d.get("cand")),
        cand_from=_d2r(d.get("cand_from")),
        last_request=d.get("last_request"),
        sent_at=_p(d.get("sent_at")),
        before=_d2r(d.get("before")),
        pending=bool(d.get("pending", False)),
        hold_until=_p(d.get("hold_until")),
        resends=tuple((datetime.fromisoformat(t), k) for t, k in d.get("resends", [])),
        budget_key=d.get("budget_key", ""),
        budget_until=_p(d.get("budget_until")),
        released=bool(d.get("released", False)),
        release_tries=int(d.get("release_tries", 0) or 0),
        person_at=_p(d.get("person_at")),
        cand_at=_p(d.get("cand_at")),
        unmet=bool(d.get("unmet", False)),
        legacy_target=d.get("legacy_target"),
        last_ok=d.get("last_ok", ""),
        failed=bool(d.get("failed", False)),
        counting=bool(d.get("counting", False)),
        in_flight=bool(d.get("in_flight", False)),
        done_at=_p(d.get("done_at")),
        not_applied=bool(d.get("not_applied", False)),
        cand_ev=bool(d.get("cand_ev", False)),
        send_id=d.get("send_id"),
        silent_resends=int(d.get("silent_resends", 0) or 0),
        silent=bool(d.get("silent", False)),
        sends_hour=tuple(datetime.fromisoformat(t) for t in d.get("sends_hour", [])),
        ceiling_until=_p(d.get("ceiling_until")),
        night_hold=bool(d.get("night_hold", False)),
        quiet_tries=int(d.get("quiet_tries", 0) or 0),
        unreachable=bool(d.get("unreachable", False)),
        hold_min=_p(d.get("hold_min")),
        own=d.get("own", "") or "",
        fork_none=bool(d.get("fork_none", False)),
    )
