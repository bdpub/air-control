"""Air changes: a reading that has just risen sharply at a monitor ("VOC up from 130 since 10:54"). Pure: no clock,
no I/O, no Home Assistant.

From the analytics review of 2026-12-04 (backtest over the AirGradient minute data, Nov 30 - Dec 4). Rises only. Per
monitor and reading, one sample a minute:
- `now` = the median of the last 3 samples (one odd reading doesn't count);
- `from` = the lowest `now` in the last W minutes (with at least 80 % of the window seen); `from_at` = the last time
  it was that low (so "since" is when the rise began, not the start of a flat window);
- a change starts when the reading's condition has held for D consecutive minutes;
- it is shown until the reading decays below from + 0.3 x (peak - from), or 60 min after it started, whichever first;
  ending by decay is a return to normal (logged once, ISA-18.2 style, and shown as "back down" for 10 min); ending at
  60 min while still high is not;
- no second change for the same reading while one is shown, and the next one rises from a reading seen after it ended
  (not again from the low before it: that would be the same event's tail); none starts while the monitor's VOC is warming up (after
  a gap or a restart of the monitor, see floors.update_history), and a gap in a reading clears its history.

| reading | W | condition | D |
|---|---|---|---|
| VOC index | 30 min | rise >= 150 and now >= 300 | 10 min |
| PM2.5 | 20 min | rise >= 10 µg/m³, now >= 10 and now >= 2 x from | 3 min |
| CO₂ | 30 min | rise >= 300 ppm | 5 min |
| NOx index | 20 min | now >= 10 | 3 min |

Changes are data (codes and numbers); the dashboard card words them.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Iterable

from .floors import FLOORS, update_history

Sample = tuple[datetime, float]
READINGS = ("pm25", "co2", "nox", "voc")  # also the priority for the sensor's state (its main reading)
NONE = "none"


@dataclass(frozen=True)
class Rule:
    window_s: float  # W: `from` is the lowest reading in this window
    hold: int  # D: consecutive minutes the condition must hold
    rise: float | None = None  # now - from >= rise
    at_least: float | None = None  # now >= at_least
    times: float | None = None  # now >= times x from
    unit: str | None = None
    digits: int = 0  # rounding for the sensor and the log


def _rules() -> dict[str, Rule]:
    return {
        "voc": Rule(30 * 60, 10, rise=150, at_least=300),
        "pm25": Rule(20 * 60, 3, rise=10, at_least=10, times=2, unit="µg/m³", digits=1),
        "co2": Rule(30 * 60, 5, rise=300, unit="ppm"),
        "nox": Rule(20 * 60, 3, at_least=10),
    }


@dataclass(frozen=True)
class ChangeConfig:
    rules: dict[str, Rule] = field(default_factory=_rules)
    smooth: int = 3  # median of the last 3 samples
    coverage: float = 0.8  # share of the window that must have been seen
    decay: float = 0.3  # ends below from + decay x (peak - from)
    max_s: float = 60 * 60  # ... or this long after it started
    also_s: float = 15 * 60  # the same reading changed at another monitor within this time: "also in"
    recovery_s: float = 10 * 60  # after a decay end, "back down" is shown this long (closes the loop on Home)
    keep_s: float = 35 * 60  # samples kept (the longest window plus the smoothing)
    gap_s: float = FLOORS.gap_s  # a gap this long clears a reading's history (VOC: also starts the warm-up)


CHANGES = ChangeConfig()


@dataclass(frozen=True)
class Change:
    reading: str
    from_value: float
    from_at: datetime
    now: float
    peak: float
    peak_at: datetime
    since: datetime  # when the condition began to hold
    fired_at: datetime
    ended_at: datetime | None = None
    ended_by: str = ""  # decay (back to normal) | cap (60 min, still high) | gap (no reading)
    down_logged: bool = False  # the "back to normal" entry was written (decay only; kept across restarts)


@dataclass(frozen=True)
class ReadingState:
    held: int = 0  # consecutive minutes the condition has held
    held_since: datetime | None = None
    change: Change | None = None  # the latest change (shown while `active`; kept after it ends for "also in")
    active: bool = False


# ---------- samples ----------
def add_sample(samples: list[Sample], now: datetime, value: float | None, cfg: ChangeConfig = CHANGES) -> list[Sample]:
    """Add this minute's reading. A missing reading clears the history; so does a gap (the window starts over)."""
    if value is None:
        return []
    if samples and (now - samples[-1][0]).total_seconds() >= cfg.gap_s:
        samples = []
    keep = now - timedelta(seconds=cfg.keep_s)
    return [s for s in samples if s[0] >= keep] + [(now, value)]


def add_voc_sample(samples: list[Sample], now: datetime, value: float | None, warm_until: datetime | None,
                   cfg: ChangeConfig = CHANGES) -> tuple[list[Sample], datetime | None]:
    """The VOC index: floors.update_history's rules (a 0 or a gap clears it; the first reading after a gap starts the
    warm-up, during which no change starts at this monitor), keeping only what changes need."""
    return update_history(samples, now, value, warm_until, replace(FLOORS, window_s=cfg.keep_s, skip_s=0, gap_s=cfg.gap_s))


def smoothed(samples: list[Sample], cfg: ChangeConfig = CHANGES) -> list[Sample]:
    """(time, median of that sample and the ones before it) for every sample with enough before it."""
    k = cfg.smooth
    return [(samples[i][0], median([v for _, v in samples[i - k + 1 : i + 1]])) for i in range(k - 1, len(samples))]


# ---------- one reading ----------
def _met(rule: Rule, low: float, now: float) -> bool:
    return (
        (rule.rise is None or now - low >= rule.rise)
        and (rule.at_least is None or now >= rule.at_least)
        and (rule.times is None or now >= rule.times * low)
    )


def step(reading: str, samples: list[Sample], st: ReadingState, now: datetime, warming: bool = False,
         cfg: ChangeConfig = CHANGES) -> tuple[ReadingState, Change | None]:
    """Update one reading after this minute's sample was added. Returns (state, the change if it started now)."""
    rule = cfg.rules[reading]
    s = smoothed(samples, cfg)
    if not s or s[-1][0] != now:  # no reading now (cleared after a gap or a missing reading)
        if st.active and st.change is not None:
            st = replace(st, change=replace(st.change, ended_at=now, ended_by="gap"))
        return replace(st, held=0, held_since=None, active=False), None
    cur = s[-1][1]

    if st.active and st.change is not None:
        c = st.change
        peak, peak_at = (cur, now) if cur > c.peak else (c.peak, c.peak_at)
        c = replace(c, now=cur, peak=peak, peak_at=peak_at)
        decayed = cur < c.from_value + cfg.decay * (peak - c.from_value)
        capped = (now - c.fired_at).total_seconds() >= cfg.max_s
        if decayed or capped:
            return ReadingState(change=replace(c, ended_at=now, ended_by="decay" if decayed else "cap")), None
        return ReadingState(change=c, active=True), None

    win = [(t, v) for t, v in s if (now - t).total_seconds() <= rule.window_s]
    if warming or len(win) < cfg.coverage * rule.window_s / 60:
        return replace(st, held=0, held_since=None), None
    if st.change is not None and st.change.ended_at is not None:  # a new change rises from after the last one ended,
        win = [(t, v) for t, v in win if t > st.change.ended_at]  # not again from the low before it (its tail)
        if not win:
            return replace(st, held=0, held_since=None), None
    low_at, low = min(reversed(win), key=lambda p: p[1])  # the latest of the lowest: just before it rose
    if not _met(rule, low, cur):
        return replace(st, held=0, held_since=None), None
    held, since = st.held + 1, st.held_since or now
    if held < rule.hold:
        return replace(st, held=held, held_since=since), None
    c = Change(reading, low, low_at, cur, cur, now, since, now)
    return ReadingState(change=c, active=True), c


def back_to_normal(st: ReadingState) -> Change | None:
    """The change, if it has just ended by decaying (not by the 60-min cap or a gap) and that isn't logged yet; the
    caller logs it and marks it with `mark_down_logged`."""
    c = st.change
    return c if c is not None and not st.active and c.ended_by == "decay" and not c.down_logged else None


def recovery(st: ReadingState, now: datetime, cfg: ChangeConfig = CHANGES) -> Change | None:
    """The change, while it is within 10 min of ending by decay (shown as "back down"); none after a cap or gap end,
    and none once a new change of that reading has started (it replaces this one)."""
    c = st.change
    if c is None or st.active or c.ended_by != "decay" or c.ended_at is None:
        return None
    return c if (now - c.ended_at).total_seconds() < cfg.recovery_s else None


def mark_down_logged(st: ReadingState) -> ReadingState:
    return replace(st, change=replace(st.change, down_logged=True)) if st.change is not None else st


def also_in(change: Change, others: Iterable[tuple[str, ReadingState]], cfg: ChangeConfig = CHANGES) -> list[str]:
    """The other monitors (by room name) where the same reading changed within 15 min of this change starting."""
    out = []
    for name, st in others:
        o = st.change
        if o is not None and o.reading == change.reading and abs((o.since - change.since).total_seconds()) <= cfg.also_s:
            out.append(name)
    return out


def main_reading(states: dict[str, ReadingState]) -> str:
    """The sensor's state: the highest-priority reading with a change shown now, or "none"."""
    return next((r for r in READINGS if r in states and states[r].active), NONE)


def rounded(reading: str, v: float, cfg: ChangeConfig = CHANGES) -> float | int:
    d = cfg.rules[reading].digits
    return round(v, d) if d else round(v)


# ---------- persisting (the Store keeps JSON) ----------
def state_to_dict(st: ReadingState) -> dict[str, Any]:
    c = st.change
    return {
        "held": st.held,
        "held_since": st.held_since.isoformat() if st.held_since else None,
        "active": st.active,
        "change": None if c is None else {
            "reading": c.reading, "from_value": c.from_value, "from_at": c.from_at.isoformat(), "now": c.now,
            "peak": c.peak, "peak_at": c.peak_at.isoformat(), "since": c.since.isoformat(),
            "fired_at": c.fired_at.isoformat(), "ended_at": c.ended_at.isoformat() if c.ended_at else None,
            "ended_by": c.ended_by, "down_logged": c.down_logged,
        },
    }


def state_from_dict(d: dict[str, Any]) -> ReadingState:
    c = d.get("change")
    change = None
    if c:
        ts = {k: datetime.fromisoformat(c[k]) for k in ("from_at", "peak_at", "since", "fired_at")}
        ts["ended_at"] = datetime.fromisoformat(c["ended_at"]) if c.get("ended_at") else None
        change = Change(c["reading"], c["from_value"], now=c["now"], peak=c["peak"], ended_by=c.get("ended_by", ""),
                        down_logged=bool(c.get("down_logged")), **ts)
    hs = d.get("held_since")
    return ReadingState(held=int(d.get("held", 0)), held_since=datetime.fromisoformat(hs) if hs else None,
                        change=change, active=bool(d.get("active")) and change is not None)


def unit_of(reading: str, cfg: ChangeConfig = CHANGES) -> str | None:
    return cfg.rules[reading].unit
