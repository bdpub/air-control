"""alerts.py and stats.py: when to notify, how, and when to say "back to normal"."""

from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.air_control.alerts import CO2_TIERS, PM25_TIERS, AlertState, Clear, Notify, active, evaluate
from custom_components.air_control.stats import time_weighted_mean
from tests.sim import at

S = timedelta(seconds=1)


def feed(values, tiers=PM25_TIERS, start=at(14), step=timedelta(minutes=1), night=False, state=None):
    """Evaluate a series of values one step apart; return [(index, action)] and the final state."""
    st = state or AlertState()
    out = []
    for i, v in enumerate(values):
        acts, st = evaluate(v, start + i * step, st, tiers, night=night)
        out += [(i, a) for a in acts]
    return out, st


# ---------- stats ----------
def test_one_hour_mean_of_a_short_puff_is_small():
    pts = [(at(1, 0), 3.0), (at(1, 30), 105.0), (at(1, 32), 3.0)]
    m = time_weighted_mean(pts, at(2, 0))
    assert m == pytest.approx((3 * 30 + 105 * 2 + 3 * 28) / 60)


def test_mean_counts_the_reading_from_before_the_window():
    assert time_weighted_mean([(at(0, 0), 50.0)], at(2, 0)) == 50.0
    assert time_weighted_mean([], at(2, 0)) is None


# ---------- PM2.5 (1-hour mean, Canada AQHI+) ----------
def test_a_puff_never_notifies():  # the 1:34 AM spike: 1-hour mean ~12
    acts, st = feed([12, 12, 12])
    assert acts == [] and not active(st)


def test_heavy_cooking_mean_over_60_notifies_owner_time_sensitive():  # 4. cooking_heavy
    acts, st = feed([40, 61, 65])
    assert acts == [(1, Notify("High", "time-sensitive", everyone=False))] and active(st)


def test_very_high_is_critical_for_everyone_and_repeats_every_5_min():
    acts, _ = feed([101] * 11)
    assert [i for i, _ in acts] == [0, 5, 10]
    assert all(a.interruption == "critical" and a.everyone for _, a in acts)
    assert [a.repeat for _, a in acts] == [False, True, True]


def test_escalation_high_to_very_high_notifies_again():
    acts, _ = feed([70, 70, 120])
    assert [a.tier for _, a in acts] == ["High", "Very high"]


def test_stepping_down_a_tier_sends_nothing():
    acts, st = feed([120, 95, 80])
    assert [a.tier for _, a in acts] == ["Very high"] and st.level == 1


def test_hysteresis_keeps_the_tier_until_its_exit():
    _, st = feed([65, 55, 51])  # High exits at <= 50
    assert st.level == 1


def test_back_to_normal_after_five_minutes_below_every_exit():  # 20. alert_clears
    acts, st = feed([65] + [40] * 6)
    assert acts[-1] == (6, Clear()) and not active(st)
    acts, _ = feed([65] + [40] * 4)
    assert all(not isinstance(a, Clear) for _, a in acts)


def test_nothing_to_clear_if_nothing_was_sent():
    acts, _ = feed([10] * 10)
    assert acts == []


def test_missing_value_changes_nothing():
    _, st = feed([65])
    acts, st2 = evaluate(None, at(15), st, PM25_TIERS)
    assert acts == [] and st2 == st


def test_restart_with_persisted_state_does_not_repeat_the_alert():
    _, st = feed([65])
    acts, _ = feed([65, 65], state=st, start=at(14, 30))
    assert acts == []


# ---------- CO2 ----------
def test_co2_unhealthy_needs_two_minutes_and_is_quiet_at_night():
    acts, _ = feed([2100] * 3, tiers=CO2_TIERS, night=True)
    assert acts == [(2, Notify("Unhealthy", "passive", everyone=False))]
    acts, _ = feed([2100] * 3, tiers=CO2_TIERS, night=False)
    assert acts[0][1].interruption == "time-sensitive"


def test_co2_danger_is_immediate_and_critical():
    acts, _ = feed([800, 5200], tiers=CO2_TIERS)
    assert acts == [(1, Notify("Danger", "critical", everyone=True))]


def test_co2_emergency_repeats():
    acts, _ = feed([16000] * 6, tiers=CO2_TIERS)
    assert [i for i, _ in acts] == [0, 5]


def test_co2_unhealthy_hold_resets_if_it_dips():
    acts, _ = feed([2100, 1700, 2100, 2100], tiers=CO2_TIERS)
    assert acts == []
