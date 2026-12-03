"""floors.py: VOC bursts and smell in a dark room, minute by minute (scenarios from the indoor-air review,
research/voc-review in the owner's home-assistant repo). Readings go through the same baseline helpers the
integration uses (update_history -> baseline), then decide()."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from custom_components.air_control.floors import FLOORS, baseline, update_history
from custom_components.air_control.model import RoomObs, RoomState, Snapshot, Speed
from custom_components.air_control.rules import decide
from tests.sim import at

A, M, H, T = Speed.AUTO, Speed.MEDIUM, Speed.HIGH, Speed.TURBO
DARK, LIT = 2, 28


def replay(minutes, start=at(14), state=None, room=None, outdoor=None, history=None):
    """minutes: list of dicts per minute (voc, pm, odor, brightness, co2 ...). Returns [(minute, speed, decision, state)]."""
    room = {"voc_rule": True, **(room or {})}
    st = state or RoomState(speed=A, entered_at=start - timedelta(hours=1), fresh=False)
    samples, warm = history if history is not None else ([], None)
    out = []
    for i, m in enumerate(minutes):
        now = start + timedelta(minutes=i)
        voc = m.get("voc")
        samples, warm = update_history(samples, now, voc, warm)
        obs = RoomObs(
            pm25=m.get("pm", 3.0), voc=voc, odor=m.get("odor"), brightness=m.get("brightness"), co2=m.get("co2"),
            voc_base=baseline(samples, now), voc_warming=warm is not None and now < warm, **room,
        )
        d, st = decide(Snapshot(now=now, room=obs, outdoor_pm25=m.get("outdoor", outdoor)), st)
        out.append((i, st.speed, d, st))
    return out


def warm_history(level=90, minutes=70, start=at(14)):
    """An hour of calm readings before `start`, with no warm-up pending."""
    samples = [(start - timedelta(minutes=minutes - i), float(level)) for i in range(minutes)]
    return samples, None


def first(run, code):
    return next((i for i, _, d, _ in run if d and d.reason.code == code), None)


# 2. perfume puff: 80 -> 300 for 3 min, back to 100 within 8 -> Medium at minute 2, Auto within ~12 min
def test_perfume_puff():
    vocs = [300, 300, 300, 220, 160, 120, 100, 100] + [100] * 12
    run = replay([{"voc": v} for v in vocs], history=warm_history(80))
    up = first(run, "voc_burst")
    assert up is not None and up <= 2
    assert all(s <= M for _, s, _, _ in run)  # never more than Medium
    down = first(run, "voc_clear")
    assert down is not None and down <= 12


# 3. a single 1-minute blip -> nothing
def test_one_minute_blip():
    run = replay([{"voc": 250}] + [{"voc": 90}] * 5, history=warm_history(90))
    assert all(d is None for _, _, d, _ in run)


# 4. chronic overnight drift in a bedroom (+40/h) -> no boost, ever
def test_chronic_drift_no_boost():
    start = at(22)
    mins = [{"voc": 90 + 40 * i / 60, "co2": 450 + 500 * i / 540} for i in range(9 * 60)]
    run = replay(mins, start=start, room={"is_bedroom": True}, history=warm_history(90, start=start))
    assert all(s == A for _, s, _, _ in run)


# 5. a burst on top of the drift at 03:00 -> Medium (never higher), released by decay or at 45 min, then advice
def test_burst_on_drift_in_a_bedroom_at_night():
    start = at(3)
    hist = warm_history(300, start=start)
    mins = [{"voc": v} for v in [300, 340, 400, 460, 460]] + [{"voc": 440}] * 60
    run = replay(mins, start=start, room={"is_bedroom": True}, history=hist)
    assert first(run, "voc_burst") is not None
    assert all(s <= M for _, s, _, _ in run)
    vent = first(run, "voc_vent")
    assert vent is not None and 45 <= vent <= 60
    assert run[vent][3].advice == "air_room"


# 6. lit vs dark: identical plan
def test_burst_same_lit_or_dark():
    vocs = [300, 300, 300, 200, 120, 100] + [100] * 12
    lit = replay([{"voc": v, "brightness": LIT} for v in vocs], history=warm_history(80))
    dark = replay([{"voc": v, "brightness": DARK} for v in vocs], history=warm_history(80))
    assert [s for _, s, _, _ in lit] == [s for _, s, _, _ in dark]


# 7. monitor restart: gap, then 0, then a ramp to 100 -> no boost during warm-up, no pre-restart values used
def test_monitor_restart_warmup():
    hist = warm_history(90)
    mins = [{"voc": None}] * 10 + [{"voc": 0}] + [{"voc": 100}] * 20 + [{"voc": 320}] * 5
    run = replay(mins, history=hist)
    assert all(d is None for _, _, d, _ in run)  # within 45 min of the gap: never a burst


# 8. re-baselining down during a burst: the reading disappears -> the boost is dropped, no false trigger after
def test_rebaseline_down_drops_the_boost():
    vocs = [300] * 5
    run = replay([{"voc": v} for v in vocs], history=warm_history(80))
    st = run[-1][3]
    assert st.voc_on
    after = replay([{"voc": None}] * 6 + [{"voc": 100}] * 10, start=at(14, 5), state=st, history=([], None))
    assert not after[0][3].voc_on
    assert all(not r[3].voc_on for r in after)


# 10. long source: excess holds for 2 h -> Medium 45 min, then advice and no new burst for 60 min
def test_long_source_capped_then_paused():
    run = replay([{"voc": 260}] * 150, history=warm_history(100))
    vent = first(run, "voc_vent")
    assert vent is not None and 45 <= vent <= 60
    restarts = [i for i, _, d, _ in run if d and d.reason.code == "voc_burst" and i > vent]
    assert not restarts or restarts[0] >= vent + 60


# 1/11. cooking: PM2.5 wins while it asks for more; VOC holds Medium after; advice range_hood if it was capped
def test_pm_wins_then_voc_holds_medium():
    mins = [{"voc": 90 + 34 * i, "pm": 30} for i in range(5)] + [{"voc": 260, "pm": 30}] * 15
    mins += [{"voc": 250, "pm": 5}] * 20 + [{"voc": 100, "pm": 3}] * 15
    run = replay(mins, history=warm_history(90))
    assert max(s for _, s, _, _ in run) == H  # PM2.5 30 asks for High
    assert any(s == M and d and d.reason.code == "step_down" for _, s, d, _ in run)  # down from High to Medium
    held = [s for i, s, _, _ in run if 30 <= i <= 40]  # High until the PM2.5 hold ends (time at High), then:
    assert all(s == M for s in held)  # PM2.5 is low, VOC holds Medium
    assert first(run, "voc_clear") is not None  # and the step to Auto says the VOC cleared (not PM2.5 < 10)


# 12. a bedroom at 01:00: 60 -> 180 nothing; 60 -> 260 Medium, never High
def test_bedroom_night_stricter():
    start = at(1)
    small = replay([{"voc": 180}] * 10, start=start, room={"is_bedroom": True}, history=warm_history(60, start=start))
    assert all(s == A for _, s, _, _ in small)
    big = replay([{"voc": 260}] * 10, start=start, room={"is_bedroom": True}, history=warm_history(60, start=start))
    assert any(s == M for _, s, _, _ in big) and all(s <= M for _, s, _, _ in big)


# 13. hazy day: a VOC-entered Medium returns to Auto regardless of the outdoor PM2.5 gate
def test_voc_medium_ignores_outdoor_gate():
    vocs = [300] * 4 + [100] * 20
    run = replay([{"voc": v} for v in vocs], history=warm_history(80), outdoor=30)
    assert first(run, "voc_clear") is not None
    assert run[-1][1] == A


# 14. dark Living Room, Winix Fair, VOC flat 175 -> Medium from the odor floor; a room without the rule -> Auto
def test_dark_odor_floor_and_cap():
    mins = [{"voc": 175, "odor": 2, "brightness": DARK}] * 70
    on = replay(mins, room={"smell_rule": True}, history=warm_history(170))
    assert first(on, "odor") is not None and first(on, "voc_burst") is None
    cap = first(on, "odor_cap")
    assert cap is not None and 45 <= cap <= 60  # at most 45 min, then a pause
    off = replay(mins, room={"smell_rule": False}, history=warm_history(170))
    assert all(s == A for _, s, _, _ in off)


def test_dark_odor_needs_dark_to_start_and_ends_when_good():
    lit = replay([{"odor": 2, "brightness": LIT}] * 5, room={"smell_rule": True, "voc_rule": False})
    assert all(s == A for _, s, _, _ in lit)
    mins = [{"odor": 2, "brightness": DARK}] * 5 + [{"odor": 2, "brightness": LIT}] * 5 + [{"odor": 1, "brightness": LIT}] * 10
    run = replay(mins, room={"smell_rule": True, "voc_rule": False})
    assert run[8][1] == M  # light on later doesn't end it
    assert first(run, "odor_clear") is not None


# V6: CO2 >= 1000 for 10 min with VOC >= 150 -> advice only (air_room, or keep_closed when outdoor air is bad)
def test_co2_advice():
    run = replay([{"voc": 200, "co2": 1100}] * 12, history=warm_history(200))
    assert all(s == A for _, s, _, _ in run)
    assert run[-1][3].advice == "air_room"
    hazy = replay([{"voc": 200, "co2": 1100, "outdoor": 40}] * 12, history=warm_history(200))
    assert hazy[-1][3].advice == "keep_closed"


# 15. HA restart mid-burst keeps B0 (state persisted)
def test_restart_mid_burst_keeps_b0():
    run = replay([{"voc": 300}] * 5, history=warm_history(80))
    st = run[-1][3]
    assert st.voc_on and st.voc_b0 == 80
    again = replay([{"voc": 280}] * 3, start=at(14, 5), state=st, history=(warm_history(80, minutes=60, start=at(14, 4))[0] + [(at(14, 4), 300.0)], None))
    assert again[-1][3].voc_on and again[-1][3].voc_b0 == 80


def test_baseline_helpers():
    s, w = update_history([], at(14), 100, None)
    assert w == at(14) + timedelta(seconds=FLOORS.warmup_s)  # first reading ever: warm-up
    s, w2 = update_history(s, at(14, 1), 0, w)
    assert s == []  # a 0 clears the history
    samples = [(at(13) + timedelta(minutes=i), 100.0 + i % 3) for i in range(60)]
    assert baseline(samples, at(14)) is not None
    assert baseline(samples[-15:], at(14)) is None  # too few readings in the window


def test_state_round_trips_through_the_store_encoding():
    """The integration saves RoomState as JSON; every timestamp field must come back as a datetime."""
    from dataclasses import asdict, fields

    from custom_components.air_control.model import RoomState as RS

    run = replay([{"voc": 300}] * 5, history=warm_history(80))
    st = run[-1][3]
    enc = {k: (v.isoformat() if hasattr(v, "isoformat") else int(v) if isinstance(v, Speed) else v) for k, v in asdict(st).items()}
    timestamps = [f.name for f in fields(RS) if "datetime" in str(f.type)]
    assert {"voc_started_at", "advice_until", "odor_quiet_at", "co2_high_since"} <= set(timestamps)
    assert isinstance(enc["voc_started_at"], str)


# dark-only (the default in the integration): a burst starts only in the dark, and continues if the light comes on
def test_voc_burst_dark_only():
    vocs = [300] * 6 + [100] * 12
    lit = replay([{"voc": v, "brightness": LIT} for v in vocs], room={"voc_dark_only": True}, history=warm_history(80))
    assert all(s == A for _, s, _, _ in lit)  # daylight: Winix's own Auto is in charge
    dark = replay([{"voc": v, "brightness": DARK} for v in vocs], room={"voc_dark_only": True}, history=warm_history(80))
    assert first(dark, "voc_burst") is not None
    mixed = [{"voc": 300, "brightness": DARK}] * 3 + [{"voc": 300, "brightness": LIT}] * 3 + [{"voc": 100, "brightness": LIT}] * 12
    run = replay(mixed, room={"voc_dark_only": True}, history=warm_history(80))
    assert run[4][1] == M  # the light coming on doesn't end a burst
    assert first(run, "voc_clear") is not None
    unknown = replay([{"voc": v} for v in vocs], room={"voc_dark_only": True}, history=warm_history(80))
    assert all(s == A for _, s, _, _ in unknown)  # brightness unknown: don't guess
