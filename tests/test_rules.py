"""rules.py: one test per rule, then the named scenarios from the indoor-air review (docs/scenarios.md)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.air_control.model import Reason, RoomObs, RoomState, Snapshot, Speed
from custom_components.air_control.rules import band, decide, is_night
from tests.sim import at, run

A, M, H, T = Speed.AUTO, Speed.MEDIUM, Speed.HIGH, Speed.TURBO


def state(speed: Speed, since_min: int = 60, now=at(14), **kw) -> RoomState:
    return RoomState(speed=speed, entered_at=now - timedelta(minutes=since_min), fresh=False, **kw)


def snap(pm, now=at(14), **room) -> Snapshot:
    outdoor = room.pop("outdoor", None)
    alert = room.pop("alert", False)
    return Snapshot(now=now, room=RoomObs(pm25=pm, **room), outdoor_pm25=outdoor, alert_active=alert)


# ---------- the ladder ----------
@pytest.mark.parametrize(
    "pm, speed",
    [(0, A), (14.9, A), (15, M), (24.9, M), (25, H), (37.4, H), (37.5, T), (300, T)],
)
def test_band_edges(pm, speed):
    assert band(pm) == speed


@pytest.mark.parametrize("h, m, night", [(21, 59, False), (22, 0, True), (2, 0, True), (6, 59, True), (7, 0, False), (14, 0, False)])
def test_night_window(h, m, night):
    assert is_night(at(h, m)) is night


# ---------- single decisions ----------
def test_raise_needs_one_minute_above():
    d, st = decide(snap(20), state(A))
    assert d is None and st.rise_since == at(14)
    d, _ = decide(snap(20, now=at(14, 1)), st)
    assert d and d.target == M and d.reason.code == "raise"


def test_brief_cross_is_ignored():  # 8. brief_cross
    _, st = decide(snap(15.5), state(A))
    d, st = decide(snap(12, now=at(14) + timedelta(seconds=40)), st)
    assert d is None and st.rise_since is None


def test_raise_may_skip_speeds():
    _, st = decide(snap(90), state(A))
    d, _ = decide(snap(90, now=at(14, 1)), st)
    assert d.target == T


def test_start_with_high_reading_raises_at_once():  # 14. ha_restart_rising
    d, st = decide(snap(40, fan_speed=A), RoomState())
    assert d.target == T and not st.fresh


def test_restart_mid_event_has_a_fresh_hold():  # 13. ha_restart_mid_event
    d, st = decide(snap(12, fan_speed=T), RoomState())
    assert d is None and st.speed == T  # no instant drop
    d, st = decide(snap(12, now=at(14, 2), fan_speed=T), st)
    assert d.target == H and d.reason.code == "step_down"  # then down after the minimum hold


def test_sensor_offline_returns_to_auto():  # 12. room_sensor_offline
    d, st = decide(snap(None), state(T))
    assert d.target == A and d.reason.code == "sensor_offline"
    d, _ = decide(snap(30, pm25_age_s=11 * 60), state(H))
    assert d.target == A


def test_purifier_unavailable_does_nothing():
    assert decide(snap(80, fan_available=False), state(A))[0] is None


def test_switched_off_purifier_comes_back_on():  # 22. fan_off
    assert decide(snap(3, fan_on=False, fan_off_age_s=10), state(A))[0] is None
    d, _ = decide(snap(3, fan_on=False, fan_off_age_s=40), state(A))
    assert d.turn_on and d.target == A and d.reason.code == "fan_off"
    d, _ = decide(snap(30, fan_on=False, fan_off_age_s=40), state(A))
    assert d.turn_on and d.target == H


def test_in_active_rooms_off_is_left_to_the_executor():
    # rule 0b is skipped (the executor holds a person's off for 30 min); the target still follows the readings
    assert decide(snap(3, fan_on=False, fan_off_age_s=600, keep_on=False), state(A))[0] is None
    _, st = decide(snap(30, fan_on=False, fan_off_age_s=600, keep_on=False), state(A))
    d, st = decide(snap(30, now=at(14, 1), fan_on=False, fan_off_age_s=660, keep_on=False), st)
    assert d.target == H and d.reason.code == "raise" and not d.turn_on and st.speed == H


def test_alert_forces_turbo_and_blocks_step_down():  # 19. alert_overrides_caps
    d, _ = decide(snap(20, now=at(2), is_bedroom=True, alert=True), state(M, now=at(2)))
    assert d.target == T and d.reason.code == "alert"
    st = state(T, now=at(14))
    for i in range(30):
        d, st = decide(snap(3, now=at(14) + timedelta(minutes=i), alert=True), st)
        assert d is None
    assert st.speed == T


def test_person_changing_the_speed_is_adopted():  # 21. manual_override
    st = state(A, last_cmd_at=at(13))
    d, st = decide(snap(3, fan_speed=T), st)
    assert st.speed == T and d is None  # adopted, then stepped down like any other speed
    r = run([3] * 40, state=st)
    assert r.sequence() == [H, M, A]


# ---------- night ----------
def test_bedroom_night_caps_high_to_medium():
    _, st = decide(snap(30, now=at(23), is_bedroom=True), state(A, now=at(23)))
    d, _ = decide(snap(30, now=at(23, 1), is_bedroom=True), st)
    assert d.target == M


def test_living_room_is_not_capped_at_night():
    _, st = decide(snap(30, now=at(23)), state(A, now=at(23)))
    assert decide(snap(30, now=at(23, 1)), st)[0].target == H


def test_turbo_allowed_at_night_for_spikes():  # 17. night_turbo_allowed
    _, st = decide(snap(45, now=at(2), is_bedroom=True), state(A, now=at(2)))
    assert decide(snap(45, now=at(2, 1), is_bedroom=True), st)[0].target == T


def test_night_starting_mid_event_lowers_high_to_medium():  # 15. night_starts_mid_event
    d, _ = decide(snap(30, now=at(22), is_bedroom=True), state(H, now=at(22)))
    assert d.target == M and d.reason.code == "night_cap"


def test_night_ending_mid_event_raises_to_high():  # 16. night_ends_mid_event
    _, st = decide(snap(30, now=at(7), is_bedroom=True), state(M, now=at(7)))
    assert decide(snap(30, now=at(7, 1), is_bedroom=True), st)[0].target == H


# ---------- step-down and the outdoor gate ----------
def test_band_edge_noise_does_not_flap():  # 7. band_edge_noise
    r = run([24, 26, 25, 24.5, 25.5, 24, 26] * 5, state=state(H))
    assert r.changes == []


def test_hold_follows_time_at_speed():
    # 3 min at Turbo -> 3 min hold; 30 min at Turbo -> capped 10 min hold
    short = run([3] * 12, state=state(T, since_min=3))
    long = run([3] * 12, state=state(T, since_min=30))
    assert short.changes[0][0] == 3 and long.changes[0][0] == 10


def test_minimum_hold_is_two_minutes():
    r = run([3] * 6, state=state(M, since_min=0))
    assert r.changes[0][0] == 2


@pytest.mark.parametrize(
    "outdoor, hour, bedroom, back_to_auto",
    [
        (5, 14, False, True),  # clean outside
        (30, 14, False, False),  # 10. hazy_day_gate: hold Medium until outside < 15
        (30, 23, True, True),  # 9. hazy_night_gate: bedrooms at night use 37.5
        (45, 23, True, False),
        (None, 14, False, True),  # unknown outdoor: fail toward quiet
    ],
)
def test_outdoor_gate(outdoor, hour, bedroom, back_to_auto):
    r = run([3] * 20, start=at(hour), state=state(M, since_min=5, now=at(hour)), outdoor=outdoor, bedroom=bedroom)
    assert (r.speeds[-1] == A) is back_to_auto


def test_stale_outdoor_counts_as_unknown():  # 11. outdoor_stale
    st = state(M, since_min=5)
    snapshot = Snapshot(now=at(14, 10), room=RoomObs(pm25=3), outdoor_pm25=80, outdoor_age_s=31 * 60)
    _, st = decide(snapshot, st)
    d, _ = decide(Snapshot(now=at(14, 20), room=RoomObs(pm25=3), outdoor_pm25=80, outdoor_age_s=41 * 60), st)
    assert d and d.target == A


def test_turbo_steps_straight_to_medium_in_a_bedroom_at_night():
    r = run([3] * 20, start=at(2), bedroom=True, state=state(T, since_min=5, now=at(2)))
    assert r.sequence()[0] == M


# ---------- scenarios (air model) ----------
def test_puff_105_clears_like_a_spike():  # 1. puff_105
    r = run([3] * 5 + [105, 70, 45, 28, 17, 10, 6, 4] + [3] * 30)
    assert r.sequence() == [T, H, M, A]
    assert r.changes[0][0] == 6  # one minute after the puff
    assert r.changes[-1][0] - r.changes[0][0] <= 15  # spike-sized response, not 35 min


def test_spike_at_night_in_a_bedroom_never_uses_high():  # 2. spike_13min_night_bedroom
    r = run([3] * 4 + [105] * 3 + [80, 60, 45, 38, 30, 22, 16, 12, 8, 5] + [3] * 30, start=at(1, 30), bedroom=True)
    assert H not in r.speeds and T in r.speeds and r.speeds[-1] == A


def test_cooking_steps_down_after_the_source_stops():  # 3. cooking_20min
    src = [0] * 3 + [1.0] * 20 + [0] * 60
    r = run(source_mg_per_min=src)
    assert T in r.speeds and r.speeds[-1] == A
    assert len(r.changes) <= 6


def test_steady_smoke_150_switches_once():  # 5. smoke_150_steady
    r = run(outdoor=150.0, minutes=24 * 60, initial=20)
    assert len(r.changes) <= 2 and r.speeds[-1] >= M  # the outdoor gate stops Auto <-> Medium cycling


def test_steady_smoke_600_is_stable():  # 6. smoke_600_steady
    r = run(outdoor=600.0, minutes=24 * 60, initial=20)
    assert len(r.changes) <= 3


def test_without_the_gate_steady_smoke_would_cycle():
    """Documents why the gate exists: the same smoke with outdoor unknown cycles Auto <-> Medium."""
    r = run(outdoor=None, minutes=24 * 60, initial=20, readings=None, source_mg_per_min=[150 * 0.5 / 60 * 40 / 1000] * (24 * 60))
    assert len(r.changes) > 20


# ---------- invariants across every scenario ----------
SCENARIOS = {
    "puff": lambda: run([3] * 5 + [105, 70, 45, 28, 17, 10, 6, 4] + [3] * 30),
    "night_spike": lambda: run([3] * 4 + [105] * 3 + [80, 60, 45, 38, 30, 22, 16, 12, 8, 5] + [3] * 30, start=at(1, 30), bedroom=True),
    "cooking": lambda: run(source_mg_per_min=[0] * 3 + [1.0] * 20 + [0] * 60),
    "smoke_150": lambda: run(outdoor=150.0, minutes=6 * 60, initial=20),
    "smoke_600": lambda: run(outdoor=600.0, minutes=6 * 60, initial=20),
}


@pytest.mark.parametrize("name", SCENARIOS)
def test_invariants(name):
    r = SCENARIOS[name]()
    # at most one change per minute (by construction) and never Auto while the reading calls for more for > 1 min
    for i in range(1, len(r.speeds)):
        if r.readings[i] >= 15 and r.readings[i - 1] >= 15:
            assert r.speeds[i] != A or i - 1 in [c[0] for c in r.changes] or r.speeds[i - 1] != A
    # no Reason without a code
    assert all(isinstance(c[2], str) and c[2] for c in r.changes)


def test_reasons_cite_their_level():
    _, st = decide(snap(30), state(A))
    d, _ = decide(snap(30, now=at(14, 1)), st)
    assert isinstance(d.reason, Reason) and d.reason.limit and "EU Directive" in d.reason.limit.source


# ---------- 4c. no effect (a source in the room; building-science review 2026-12-04, executor v4.1 §4) ----------
def test_no_effect_after_ten_minutes_at_high_blocks_turbo():
    # raised into High at 30; still 30 ten minutes later -> no effect; then 40 (Turbo band) doesn't climb
    r = run([30] * 12 + [40] * 4, start=at(14))
    assert r.sequence() == [H]
    assert T not in r.speeds


def test_high_that_works_is_disarmed_and_turbo_still_allowed():
    # raised into High at 30; down to 20 (≥ 20 % lower) after ten minutes -> working; a later 40 climbs to Turbo
    r = run([30] * 2 + [20] * 10 + [40] * 3, start=at(14))
    assert r.sequence() == [H, T]


def test_no_effect_state_and_advice():
    from custom_components.air_control.rules import advice_of

    st = state(A)
    for i, pm in enumerate([30] * 12):
        _, st = decide(snap(pm, now=at(14, i)), st)
    assert st.speed == H and st.no_effect and advice_of(st) == "source_in_room"


def test_alert_still_raises_to_turbo_when_high_has_no_effect():
    st = state(H, since_min=15, high_from_pm=30.0, no_effect=True)
    d, st = decide(snap(40, alert=True), st)
    assert d.target == T and d.reason.code == "alert"
    assert not st.no_effect and st.high_from_pm is None  # left High: cleared


def test_step_down_from_turbo_into_high_does_not_arm():
    st = state(T, since_min=5)
    for i in range(12):  # 24 (< Turbo's exit 25) until the hold passes -> down to High
        d, st = decide(snap(24, now=at(14, i)), st)
    assert st.speed == H and st.high_from_pm is None
    for i in range(12, 26):  # High for > 10 min at a flat 30, then the Turbo band: climbs (never armed)
        d, st = decide(snap(30 if i < 24 else 40, now=at(14, i)), st)
    assert st.speed == T


def test_no_effect_clears_when_leaving_high():
    st = state(H, since_min=15, high_from_pm=30.0, no_effect=True)
    for i in range(12):  # 12 (< High's exit 15) until the hold passes -> down to Medium
        _, st = decide(snap(12, now=at(14, i)), st)
    assert st.speed == M and not st.no_effect and st.high_from_pm is None
