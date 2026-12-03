"""Smell in a dark room: Winix Auto drops to its sleep airflow in the dark whatever its odor sensor says
(seen 2026-12-02 7:23 PM: living room dark, VOC 223, Winix odor Fair, fan at Sleep). The rule floors Medium."""

from __future__ import annotations

from datetime import timedelta

from custom_components.air_control.model import RoomObs, RoomState, Snapshot, Speed
from custom_components.air_control.rules import decide, odor_active
from tests.sim import at

A, M, H = Speed.AUTO, Speed.MEDIUM, Speed.HIGH
DARK, LIT = 2, 28  # the purifier's light sensor: lit ~25-30, dark 1-3


def snap(pm=3.5, now=at(19, 23), **room) -> Snapshot:
    room.setdefault("smell_rule", True)  # the room uses the rule (a per-room setting)
    return Snapshot(now=now, room=RoomObs(pm25=pm, **room))


def state(speed=A, **kw) -> RoomState:
    return RoomState(speed=speed, entered_at=at(18), fresh=False, **kw)


def test_tonight_dark_living_room_with_a_smell_plans_medium():
    s = snap(voc=223, odor=2, brightness=DARK)
    d, st = decide(s, state())
    assert d is None and st.odor and st.rise_since  # one minute, like any raise
    d, st = decide(snap(voc=211, odor=2, brightness=DARK, now=at(19, 24)), st)
    assert d and d.target == M and d.reason.code == "odor" and d.reason.value == 211
    assert st.entered_for == "odor"


def test_lit_room_is_left_to_winix_auto():
    assert not odor_active(snap(voc=223, odor=2, brightness=LIT), was=False)


def test_only_rooms_that_use_the_rule():
    assert not odor_active(snap(voc=223, odor=2, brightness=DARK, smell_rule=False), was=False)
    assert not odor_active(snap(voc=223, odor=2, brightness=DARK, smell_rule=False), was=True)


def test_a_bedroom_that_uses_the_rule_gets_medium_at_night_like_any_room():
    # Medium is what the night cap already allows in bedrooms (High is capped to Medium)
    s = snap(voc=200, odor=2, brightness=DARK, is_bedroom=True, now=at(23, 30))
    d, st = decide(s, state())
    d, st = decide(snap(voc=200, odor=2, brightness=DARK, is_bedroom=True, now=at(23, 31)), st)
    assert d and d.target == M and d.reason.code == "odor"


def test_either_sensor_starts_it():
    assert odor_active(snap(voc=150, brightness=DARK), was=False)
    assert odor_active(snap(odor=2, brightness=DARK), was=False)
    assert not odor_active(snap(voc=149, odor=1, brightness=DARK), was=False)
    assert not odor_active(snap(voc=223, odor=2), was=False)  # brightness unknown: don't guess


def test_hysteresis_and_light_no_longer_needed_once_on():
    assert odor_active(snap(voc=130, odor=1, brightness=LIT), was=True)  # our Medium may light nothing; 130 >= 120
    assert odor_active(snap(voc=100, odor=2, brightness=DARK), was=True)  # Winix still smells it
    assert not odor_active(snap(voc=119, odor=1, brightness=DARK), was=True)


def test_holds_medium_while_it_smells_then_steps_down_saying_the_smell_cleared():
    st = state(M, odor=True, entered_for="odor")
    d, st = decide(snap(pm=3, voc=180, odor=2, brightness=DARK, now=at(19, 40)), st)
    assert d is None and st.speed == M  # PM2.5 is low, but the smell holds Medium
    d, st = decide(snap(pm=3, voc=110, odor=1, brightness=DARK, now=at(20, 0)), st)
    assert d is None and st.below_since == at(20, 0)  # cleared: the usual hold before stepping down
    d, st = decide(snap(pm=3, voc=105, odor=1, brightness=DARK, now=at(20, 10)), st)
    assert d and d.target == A and d.reason.code == "odor_clear"


def test_pm25_still_wins_when_it_asks_for_more():
    st = state(M, odor=True, entered_for="odor")
    d, _ = decide(snap(pm=30, voc=200, odor=2, brightness=DARK, now=at(19, 40)), st)
    d, _ = decide(snap(pm=30, voc=200, odor=2, brightness=DARK, now=at(19, 41)), _)
    assert d and d.target == H and d.reason.code == "raise"


def test_unknown_sensors_change_nothing():
    d, st = decide(snap(), state())
    assert d is None and not st.odor
    d, st = decide(snap(voc=223, odor=2, brightness=DARK, smell_rule=False), state())
    assert d is None and not st.odor
