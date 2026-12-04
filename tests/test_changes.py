"""changes.py: air changes, minute by minute. Table tests per rule, synthetic events shaped like the ones the
analytics review found (a two-room VOC rise, a PM2.5 burst), then, when it is present, replays of the real minute data
(tests/data/private/airgradient_minutes.json.gz: three monitors, ~3.8 days; private, git-ignored, kept in the owner's
home-assistant repo; the "real" tests skip without it)."""

from __future__ import annotations

import gzip
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from custom_components.air_control.changes import (
    CHANGES, READINGS, Change, ReadingState, add_sample, add_voc_sample, also_in, back_to_normal, main_reading,
    mark_down_logged, recovery, state_from_dict, state_to_dict, step,
)
from custom_components.air_control.entries import MAX_LEN, obs_down_entry, obs_entry
from tests.sim import TZ, at

DATA = Path(__file__).parent / "data" / "private" / "airgradient_minutes.json.gz"
real = pytest.mark.skipif(not DATA.exists(), reason="private minute data not present (tests/data/private/)")


@dataclass
class Mon:
    """One monitor as the coordinator keeps it."""

    name: str = "Room"
    samples: dict = field(default_factory=lambda: {r: [] for r in READINGS})
    states: dict = field(default_factory=lambda: {r: ReadingState() for r in READINGS})
    warm: datetime | None = None
    downs: list = field(default_factory=list)  # back-to-normal entries written: (time, change), like the coordinator

    def sample(self, now: datetime, values: dict) -> list[Change]:
        for r in READINGS:
            if r == "voc":
                self.samples[r], self.warm = add_voc_sample(self.samples[r], now, values.get(r), self.warm)
            else:
                self.samples[r] = add_sample(self.samples[r], now, values.get(r))
        warming = self.warm is not None and now < self.warm
        out = []
        for r in READINGS:
            self.states[r], c = step(r, self.samples[r], self.states[r], now, warming)
            if c:
                out.append(c)
            if (d := back_to_normal(self.states[r])) is not None:
                self.states[r] = mark_down_logged(self.states[r])
                self.downs.append((now, d))
        return out


@dataclass
class Fired:
    room: str
    change: Change
    also: list[str]
    states: list = field(default_factory=list)  # (minute, active) after it fired, for the end checks


def run(monitors: dict[str, list[dict]], start: datetime, keep: datetime | None = None
        ) -> tuple[dict[str, Mon], list[tuple[int, Fired]], dict]:
    """minutes per monitor (same length): {reading: value}. Returns (monitors, [(minute, fired)], active per minute);
    with `keep`, active[keep] holds every monitor's states at that time."""
    mons = {k: Mon(k) for k in monitors}
    fired: list[tuple[int, Fired]] = []
    active: dict[str, list[dict]] = {k: [] for k in monitors}
    n = len(next(iter(monitors.values())))
    for i in range(n):
        now = start + timedelta(minutes=i)
        new = [(k, c) for k, m in mons.items() for c in m.sample(now, monitors[k][i])]
        for k, c in new:  # after every monitor stepped, like the coordinator
            others = [(o, m.states[c.reading]) for o, m in mons.items() if o != k]
            fired.append((i, Fired(k, c, also_in(c, others))))
        for k, m in mons.items():
            active[k].append({r: m.states[r].active for r in READINGS})
        if now == keep:
            active[keep] = {k: dict(m.states) for k, m in mons.items()}
    return mons, fired, active


def calm(n: int, **vals) -> list[dict]:
    return [dict(vals) for _ in range(n)]


PRE = 50  # calm minutes first: past the VOC warm-up (45 min) with a full window


def one(minutes: list[dict], base: dict | None = None) -> tuple[list[tuple[int, Change]], list[dict], Mon]:
    """A single monitor: PRE calm minutes of `base`, then `minutes`. Minute numbers are relative to the event."""
    base = base or {"voc": 100, "pm25": 2, "co2": 500, "nox": 1}
    seq = calm(PRE, **base) + [{**base, **m} for m in minutes]
    mons, fired, active = run({"x": seq}, at(14) - timedelta(minutes=PRE))
    return [(i - PRE, f.change) for i, f in fired], active["x"][PRE:], mons["x"]


def ramp(a: float, b: float, n: int) -> list[float]:
    return [a + (b - a) * (i + 1) / n for i in range(n)]


# ---------- VOC: rise >= 150 in 30 min, now >= 300, held 10 min ----------
def test_voc_rise_fires_after_ten_minutes():
    fired, _, _ = one([{"voc": v} for v in ramp(100, 450, 5)] + calm(30, voc=450))
    (i, c), = fired
    # readings 170, 240, 310, ...: the median of 3 is still 100 at minute 0 (the last time that low), 310 at minute 3
    assert c.reading == "voc" and c.from_value == 100 and c.from_at == at(14)
    assert c.since == at(14, 3) and i == 12 and c.fired_at == at(14, 12)  # held 10 minutes: 3..12


@pytest.mark.parametrize("vocs", [
    [500] + [100] * 20,  # one odd reading: the median of 3 ignores it
    [500, 500] + [100] * 20,  # two minutes: not held long enough
    [290] * 30,  # +190 but below 300
    [200] * 31 + [320] * 30,  # >= 300 but only +120 over the window
    [320] * 9 + [100] * 20,  # held 9 minutes
])
def test_voc_no_change(vocs):
    fired, _, _ = one([{"voc": v} for v in vocs], base={"voc": 100})
    assert fired == []


def test_voc_noise_never_fires():
    noise = [100 + (37 * i % 61) - 30 for i in range(600)]  # 70-130, deterministic
    noise[100] = noise[300] = 480  # single spikes
    fired, _, _ = one([{"voc": v} for v in noise])
    assert fired == []


def test_voc_held_exactly_d_minutes():
    # the median of 3 lags a minute on the way up and on the way down: n readings of 320 hold n minutes
    assert len(one([{"voc": 320}] * 10 + calm(20, voc=100))[0]) == 1
    assert len(one([{"voc": 320}] * 9 + calm(20, voc=100))[0]) == 0


def test_voc_ends_when_decayed():
    # from 100, peak 500: shown until below 100 + 0.3 x 400 = 220
    vocs = [500] * 15 + [300] * 5 + [230] * 5 + [210] * 5
    fired, active, _ = one([{"voc": v} for v in vocs])
    (i, c), = fired
    on = [m for m, a in enumerate(active) if a["voc"]]
    assert on[0] == i == 10  # held minutes 1..10
    assert on[-1] == 25 and not active[26]["voc"]  # 230 at minute 25 (median of 230, 230, 210), 210 at 26: ended


def test_voc_capped_at_sixty_minutes_and_no_second_change():
    vocs = [450] * 150  # stays high for 2.5 h: one change, shown 60 min; the window's lowest is high after, so no new one
    fired, active, mon = one([{"voc": v} for v in vocs])
    (i, c), = fired
    on = [m for m, a in enumerate(active) if a["voc"]]
    assert on[0] == i and on[-1] == i + 59
    assert mon.states["voc"].change.fired_at == c.fired_at


def test_no_second_change_while_one_is_shown():
    # 100 -> 350, a dip to 200 (above 100 + 0.3 x 250 = 175: still shown), then 700: one change, its peak follows
    fired, _, mon = one([{"voc": v} for v in [350] * 15 + [200] * 3 + [700] * 20])
    assert len(fired) == 1 and mon.states["voc"].active and mon.states["voc"].change.peak == 700


def test_after_it_ends_a_new_rise_is_a_new_change():
    # the dip to 120 (below 175) ends it; 120 -> 700 is a new rise
    fired, _, _ = one([{"voc": v} for v in [350] * 15 + [120] * 3 + [700] * 20])
    assert [c.from_value for _, c in fired] == [100, 120]


def test_the_tail_of_a_change_is_not_a_new_one():
    # PM2.5 0 -> 75, down to 15 (ended: below 0 + 0.3 x 75), back up to 22: +22 over the window's 0, but that 0 is
    # from before the first change; since it ended the lowest is 15, so no second change
    pm = [75] * 5 + [15] * 4 + [22] * 10
    fired, _, _ = one([{"pm25": v} for v in pm], base={"voc": 100, "pm25": 0})
    assert len(fired) == 1


def test_peak_is_followed():
    fired, _, mon = one([{"voc": v} for v in [320] * 12 + [600] * 5])
    c = mon.states["voc"].change
    assert c.peak == 600 and c.now == 600 and c.peak_at == at(14, 13)  # the median of 3 reaches 600 a minute later


# ---------- warm-up and gaps ----------
def test_no_change_while_the_voc_warms_up():
    # the monitor restarts: VOC gap, then back; a sharp rise (any reading) 20 min later doesn't count during warm-up
    gap = [{"voc": None, "pm25": None, "co2": None, "nox": None}] * 6
    after = calm(25) + [{"voc": 450, "pm25": 40, "co2": 1200, "nox": 15}] * 15
    fired, _, _ = one(gap + after)
    assert fired == []


def test_warm_up_after_a_gap_then_changes_again():
    gap = [{"voc": None}] * 6
    fired, _, _ = one(gap + calm(50) + [{"pm25": 30}] * 10)
    assert [c.reading for _, c in fired] == ["pm25"]


def test_a_gap_ends_a_change_and_clears_the_window():
    pm = [30] * 10 + [None] * 3 + [30] * 30
    fired, active, _ = one([{"pm25": v} for v in pm], base={"voc": 100, "pm25": 2})
    assert len(fired) == 1
    assert not active[10]["pm25"]  # gone with the reading
    assert not any(a["pm25"] for a in active[11:])  # after the gap the window starts at 30: no rise


def test_a_quiet_spell_longer_than_five_minutes_clears_history():
    mon = Mon()
    t = at(14)
    for i in range(30):
        mon.sample(t + timedelta(minutes=i), {"pm25": 2})
    mon.sample(t + timedelta(minutes=40), {"pm25": 30})  # 11 minutes later
    assert len(mon.samples["pm25"]) == 1


# ---------- PM2.5: +10 in 20 min, >= 10 and >= 2 x from, held 3 min ----------
@pytest.mark.parametrize("base, peak, fires", [
    (2, 20, True),
    (8, 19, True),  # +11 and 19 >= 16
    (15, 26, False),  # +11 but 26 < 2 x 15
    (0, 9.5, False),  # below 10
    (3, 12, False),  # +9
])
def test_pm25_rule(base, peak, fires):
    fired, _, _ = one([{"pm25": peak}] * 10, base={"voc": 100, "pm25": base})
    assert bool(fired) is fires
    if fires:
        (i, c), = fired
        assert i == 3 and c.from_value == base  # smoothed from minute 1, held 3 minutes


def test_pm25_two_minutes_not_enough():
    assert one([{"pm25": 40}] * 2 + calm(10, pm25=2), base={"voc": 100, "pm25": 2})[0] == []


# ---------- CO₂: +300 in 30 min, held 5 min; NOx: >= 10, held 3 min ----------
@pytest.mark.parametrize("vals, n", [
    ([850] * 10, 1),
    ([750] * 10, 0),
    ([850] * 5, 0),
    (ramp(500, 900, 25) + [900] * 10, 1),  # slow but within 30 min
    (ramp(500, 900, 90), 0),  # +400 over 90 min: never +300 within 30
])
def test_co2_rule(vals, n):
    assert len(one([{"co2": v} for v in vals], base={"voc": 100, "co2": 500})[0]) == n


@pytest.mark.parametrize("vals, n", [([10] * 5, 1), ([9] * 20, 0), ([12] * 3, 0)])
def test_nox_rule(vals, n):
    assert len(one([{"nox": v} for v in vals], base={"voc": 100, "nox": 1})[0]) == n


# ---------- the sensor's state, also_in, persisting, the log entry ----------
def test_main_reading_priority():
    on = ReadingState(active=True, change=Change("x", 0, at(14), 0, 0, at(14), at(14), at(14)))
    assert main_reading({r: ReadingState() for r in READINGS}) == "none"
    assert main_reading({"voc": on, "nox": on, "pm25": ReadingState(), "co2": ReadingState()}) == "nox"
    assert main_reading({"voc": on, "nox": on, "pm25": on, "co2": on}) == "pm25"


def test_also_in_within_fifteen_minutes_of_starting():
    def st(reading, since):
        return ReadingState(change=Change(reading, 0, since, 0, 0, since, since, since))
    c = st("voc", at(14)).change
    others = [("A", st("voc", at(14, 15))), ("B", st("voc", at(13, 44))), ("C", st("pm25", at(14))), ("D", ReadingState())]
    assert also_in(c, others) == ["A"]


def test_state_round_trip():
    _, _, mon = one([{"voc": 400}] * 15)
    st = mon.states["voc"]
    assert st.active and state_from_dict(json.loads(json.dumps(state_to_dict(st)))) == st
    assert state_from_dict(state_to_dict(ReadingState(held=2, held_since=at(14)))) == ReadingState(held=2, held_since=at(14))


def test_obs_entry_is_data():
    c = Change("voc", 129.6, at(10, 52), 330.4, 330.4, at(11, 6), at(10, 57), at(11, 6))
    e = json.loads(obs_entry(c, ["Living Room"], 1796412360))
    assert e == {"t": "obs", "what": "voc", "dir": "up", "from": 130, "to": 330, "since": int(at(10, 52).timestamp()),
                 "also": ["Living Room"], "at": 1796412360}
    pm = json.loads(obs_entry(Change("pm25", 0.44, at(9), 34.66, 34.66, at(9), at(9), at(9)), [], 1))
    assert pm["from"] == 0.4 and pm["to"] == 34.7 and "also" not in pm
    long = obs_entry(c, ["A very long room name " * 3] * 6, 1)
    assert len(long) <= MAX_LEN and json.loads(long)["what"] == "voc"


# ---------- back to normal (ISA-18.2 style): one "down" entry when a change decays; none at the cap ----------
def test_decay_end_writes_one_down_entry():
    vocs = [500] * 15 + [300] * 5 + [230] * 5 + [210] * 10
    _, _, mon = one([{"voc": v} for v in vocs])
    (t, c), = mon.downs
    assert t == at(14, 26) and c.ended_by == "decay" and c.peak == 500 and c.now == 210 and c.from_at == at(14)
    e = json.loads(obs_down_entry(c, int(t.timestamp())))
    assert e == {"t": "obs", "what": "voc", "dir": "down", "from": 500, "to": 210, "since": int(at(14).timestamp()),
                 "at": int(at(14, 26).timestamp())}
    pm = json.loads(obs_down_entry(Change("pm25", 0.4, at(9), 7.04, 35.55, at(9), at(9), at(9)), 1))
    assert pm["from"] == 35.5 or pm["from"] == 35.6
    assert pm["to"] == 7.0 and "also" not in pm


def test_cap_end_writes_nothing():
    _, active, mon = one([{"voc": 450}] * 150)  # still high after 60 min: not back to normal
    assert mon.states["voc"].change.ended_by == "cap" and mon.downs == []
    assert not active[-1]["voc"]


def test_recovery_shown_for_ten_minutes_after_a_decay_end():
    _, _, mon = one([{"voc": v} for v in [500] * 15 + [100] * 3])
    st = mon.states["voc"]
    end = st.change.ended_at
    assert end == at(14, 16) and recovery(st, end) == st.change and st.change.now == 100 and st.change.peak == 500
    assert recovery(st, end + timedelta(minutes=9, seconds=59)) is not None
    assert recovery(st, end + timedelta(minutes=10)) is None
    # a restart within the window keeps it (the state is saved)
    assert recovery(state_from_dict(json.loads(json.dumps(state_to_dict(st)))), end + timedelta(minutes=5)) is not None


def test_no_recovery_after_a_cap_or_gap_end():
    _, _, capped = one([{"voc": 450}] * 80)
    assert capped.states["voc"].change.ended_by == "cap"
    assert recovery(capped.states["voc"], capped.states["voc"].change.ended_at) is None
    _, _, gap = one([{"pm25": 30}] * 10 + [{"pm25": None}] * 2, base={"voc": 100, "pm25": 2})
    assert gap.states["pm25"].change.ended_by == "gap"
    assert recovery(gap.states["pm25"], gap.states["pm25"].change.ended_at) is None


def test_a_new_rise_during_the_window_replaces_the_recovery():
    # PM2.5 2 -> 30, back to 2 (decayed at minute 11), up again at minute 13: within 10 min, so only the new rise
    pm = [30] * 10 + [2] * 3 + [30] * 5
    fired, _, mon = one([{"pm25": v} for v in pm], base={"voc": 100, "pm25": 2})
    assert len(fired) == 2 and len(mon.downs) == 1
    st = mon.states["pm25"]
    assert st.active and recovery(st, at(14, 17)) is None and main_reading(mon.states) == "pm25"


def test_gap_end_writes_nothing():
    _, _, mon = one([{"pm25": 30}] * 10 + [{"pm25": None}] * 3 + [{"pm25": 2}] * 10, base={"voc": 100, "pm25": 2})
    assert mon.states["pm25"].change.ended_by == "gap" and mon.downs == []


def _restart(mon: Mon) -> Mon:
    """What a reload keeps: samples, warm-up and the states, through JSON."""
    states = {r: state_from_dict(json.loads(json.dumps(state_to_dict(st)))) for r, st in mon.states.items()}
    return Mon(mon.name, {r: list(v) for r, v in mon.samples.items()}, states, mon.warm)


def test_restart_mid_change_or_after_the_down_entry_does_not_repeat_it():
    base = {"voc": 100, "pm25": 2, "co2": 500, "nox": 1}
    seq = calm(PRE, **base) + calm(15, **{**base, "voc": 500}) + calm(20, **base)
    t0 = at(14) - timedelta(minutes=PRE)
    mon, downs = Mon(), []
    for i, m in enumerate(seq):
        if i in (PRE + 12, PRE + 18):  # mid-change, then right after the down entry
            downs += mon.downs
            mon = _restart(mon)
        mon.sample(t0 + timedelta(minutes=i), m)
    downs += mon.downs
    assert len(downs) == 1 and downs[0][0] == at(14, 16)  # 500 x 15, then the median of 3 is 100 at minute 16


# ---------- synthetic events (an arbitrary date; shaped like the real ones) ----------
SYN = datetime(2031, 3, 10, 9, 30, tzinfo=TZ)


def _wiggle(i: int) -> int:
    return (i * 37) % 7 - 3  # deterministic noise, -3..3


def _voc_room(base: float, peak: float, rise_at: datetime, n: int, fall_at: datetime) -> list[dict]:
    """A room's VOC: calm at `base`, rising towards `peak` from `rise_at` (most of it in ~5 min), decaying back from
    `fall_at`."""
    out, top = [], base
    for i in range(n):
        t = SYN + timedelta(minutes=i)
        m = (t - rise_at).total_seconds() / 60
        f = (t - fall_at).total_seconds() / 60
        if m < 0:
            v = base
        elif f < 0:
            v = top = base + (peak - base) * (1 - math.exp(-m / 4))
        else:
            v = base + (top - base) * math.exp(-f / 10)
        out.append({"voc": round(v + _wiggle(i)), "pm25": 1, "co2": 600, "nox": 1})
    return out


def _syn_today():
    n = 180  # 09:30 - 12:30
    a = _voc_room(130, 485, SYN.replace(hour=10, minute=54), n, SYN.replace(hour=11, minute=30))
    b = _voc_room(200, 470, SYN.replace(hour=10, minute=59), n, SYN.replace(hour=11, minute=35))
    return run({"Bedroom": a, "Living Room": b}, SYN, keep=SYN.replace(hour=11, minute=15))


def test_two_rooms_voc_rise_each_also_in_the_other():
    mons, fired, active = _syn_today()
    (_, a), (_, b) = fired
    assert a.room == "Bedroom" and b.room == "Living Room"
    assert 125 <= a.change.from_value <= 135 and a.change.from_at <= SYN.replace(hour=10, minute=54)
    assert SYN.replace(hour=11, minute=4) <= a.change.fired_at <= SYN.replace(hour=11, minute=9)
    assert 195 <= b.change.from_value <= 205 and 3 <= (b.change.fired_at - a.change.fired_at).total_seconds() / 60 <= 10
    # the log (append-only): the first room's entry has no other room, the second names the first
    assert a.also == [] and b.also == ["Bedroom"]
    up = json.loads(obs_entry(b.change, b.also, int(b.change.fired_at.timestamp())))
    assert up["what"] == "voc" and up["dir"] == "up" and up["also"] == ["Bedroom"] and up["from"] == round(b.change.from_value)
    # the sensors, while both are shown: each names the other
    states = active[SYN.replace(hour=11, minute=15)]
    assert main_reading(states["Bedroom"]) == "voc" == main_reading(states["Living Room"])
    assert also_in(states["Bedroom"]["voc"].change, [("Living Room", states["Living Room"]["voc"])]) == ["Living Room"]
    assert also_in(states["Living Room"]["voc"].change, [("Bedroom", states["Bedroom"]["voc"])]) == ["Bedroom"]
    # both back to normal later: one down entry each, from the peak, since the rise's `from`
    for k, f in (("Bedroom", a), ("Living Room", b)):
        (t, d), = mons[k].downs
        assert d.peak >= 440 and d.now < d.from_value + 0.3 * (d.peak - d.from_value) and d.from_at == f.change.from_at
        assert t - f.change.fired_at < timedelta(minutes=60)


def test_pm25_burst_up_then_back_to_normal():
    burst = [17, 35] + [35 + _wiggle(i) for i in range(15)] + [round(35 * math.exp(-i / 4), 1) for i in range(1, 25)]
    fired, active, mon = one([{"pm25": v} for v in burst], base={"voc": 100, "pm25": 0})
    (i, c), = fired
    assert i == 3 and c.reading == "pm25" and c.from_value == 0 and c.now >= 30  # held minutes 1..3
    (t, d), = mon.downs
    assert d.peak >= 35 and d.now < 0.3 * d.peak and d.from_at == c.from_at
    e = json.loads(obs_down_entry(d, int(t.timestamp())))
    assert e["dir"] == "down" and e["from"] == round(d.peak, 1) and e["since"] == int(c.from_at.timestamp())


# ---------- replays of the real minute data (private; skipped without it) ----------
def _fixture():
    d = json.loads(gzip.decompress(DATA.read_bytes()))
    start = datetime.fromtimestamp(d["start"], timezone.utc).astimezone(TZ)
    series = {room: [dict(zip(s, vals)) for vals in zip(*s.values())] for room, s in d["series"].items()}
    return start, series


TODAY = datetime(2026, 12, 4, 11, 18, tzinfo=TZ)


@pytest.fixture(scope="module")
def replay():
    start, series = _fixture()
    mons, fired, active = run(series, start, keep=TODAY)
    return start, series, fired, active[TODAY], mons


def _local(t: datetime) -> str:
    return t.astimezone(TZ).strftime("%b %d %H:%M")


@real
def test_real_today_bedroom_then_living_room(replay):
    _, _, fired, _, _ = replay
    today = [f for _, f in fired if f.change.reading == "voc" and _local(f.change.fired_at).startswith("Dec 04 11")]
    bed, lr = today
    assert bed.room == "bedroom" and lr.room == "living_room"
    assert abs(bed.change.fired_at - datetime(2026, 12, 4, 11, 6, tzinfo=TZ)) <= timedelta(minutes=1)
    assert 120 <= bed.change.from_value <= 140 and bed.change.from_at <= datetime(2026, 12, 4, 10, 54, tzinfo=TZ)
    assert abs(lr.change.fired_at - datetime(2026, 12, 4, 11, 17, tzinfo=TZ)) <= timedelta(minutes=1)
    assert 190 <= lr.change.from_value <= 210
    # the log: Bedroom's entry (first) has no other room; Living Room's names Bedroom; nothing is rewritten
    assert bed.also == [] and lr.also == ["bedroom"]
    # the sensors: each names the other while both are shown
    assert also_in(bed.change, [("living_room", ReadingState(change=lr.change, active=True))]) == ["living_room"]


@real
def test_real_today_sensor_shows_both_ways(replay):
    states = replay[3]  # at 11:18
    bed, lr = states["bedroom"]["voc"], states["living_room"]["voc"]
    assert bed.active and lr.active and main_reading(states["bedroom"]) == "voc"
    assert also_in(bed.change, [("Living Room", lr)]) == ["Living Room"]
    assert also_in(lr.change, [("Bedroom", bed)]) == ["Bedroom"]


@real
def test_real_pm25_burst_in_bedroom_2(replay):
    _, _, fired, _, _ = replay
    # Dec 01 ~18:10-18:30: PM2.5 from ~0 to ~35 (analytics review: fires 18:30)
    f = next(f for _, f in fired if f.room == "bedroom_2" and f.change.reading == "pm25" and _local(f.change.fired_at).startswith("Dec 01 18"))
    assert abs(f.change.fired_at - datetime(2026, 12, 1, 18, 30, tzinfo=TZ)) <= timedelta(minutes=2)
    assert f.change.from_value <= 1 and f.change.now >= 20


@real
def test_real_backtest_counts(replay):
    _, series, fired, _, _ = replay
    days = len(next(iter(series.values()))) / 1440
    counts = {(room, r): 0 for room in series for r in READINGS}
    for _, f in fired:
        counts[(f.room, f.change.reading)] += 1
    print({f"{k[0]}.{k[1]}": v for k, v in counts.items() if v}, f"{days:.2f} days")
    print("back to normal:", {k: len(m.downs) for k, m in replay[4].items()})
    # the analytics review: VOC ~1 a room a day; PM2.5 a few a day, only in bedroom 2; CO₂ and NOx none
    # (this replay: VOC 3 / 2 / 6, PM2.5 16 in bedroom 2, over 3.8 days)
    voc = [counts[(room, "voc")] for room in series]
    assert all(1 <= n <= 2 * days for n in voc) and 0.5 <= sum(voc) / (len(series) * days) <= 1.5
    assert counts[("living_room", "pm25")] == 0 and counts[("bedroom", "pm25")] == 0
    assert 2 * days <= counts[("bedroom_2", "pm25")] <= 5 * days
    assert all(counts[(room, r)] == 0 for room in series for r in ("co2", "nox"))
