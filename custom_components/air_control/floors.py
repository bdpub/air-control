"""Floors under the PM2.5 ladder: reasons to run at least Medium that aren't particles. Pure: no clock, no I/O.

From the indoor-air review of 2026-12-02 (research/voc-review in the owner's home-assistant repo):
- **VOC burst** (rooms where it's on; by default only starting in the dark, owner 2026-12-02: the problem to solve
  is Winix dropping to sleep airflow in the dark): a sharp rise above the room's own recent baseline asks for Medium, never more (a thin
  carbon pre-filter adds little; High/Turbo cost noise and carbon). Ends when the excess has mostly decayed, or after
  45 min, when it hands over to ventilation advice and pauses for an hour.
- **Smell in a dark room** (rooms where it's turned on): Winix Auto sits at its sleep airflow in the dark even when
  its own odor sensor says Fair. Winix odor >= Fair in the dark asks for Medium until Good, at most 45 min.
- **Ventilation advice** (no speed change): after a capped burst, or CO₂ >= 1000 ppm for 10 min with VOC >= 150
  (people in a closed room; the purifier can't help). air_room when outdoor PM2.5 is clean, else keep_closed;
  range_hood when the burst came with PM2.5 >= 15 (cooking).

Baseline helpers (`update_history`, `baseline`) keep the minute samples honest across monitor restarts: the Sensirion
VOC index restarts at 100 and re-learns, so a gap clears the history and suppresses bursts while it warms up.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from statistics import median

from .model import RoomState, Snapshot


@dataclass(frozen=True)
class FloorConfig:
    # VOC burst (V2): VOC >= enter and VOC - baseline >= rise, for confirm_s; bedrooms at night need more
    enter: float = 150
    rise: float = 80
    night_enter: float = 200
    night_rise: float = 120
    confirm_s: float = 60  # two consecutive minute readings
    # V3: cleared when VOC < max(exit_floor, B0 + exit_margin) or VOC < B0 + decay * (peak - B0)
    exit_floor: float = 120
    exit_margin: float = 30
    decay: float = 0.3
    # V4: at most cap_s per burst, then advice and no new burst for cooldown_s
    cap_s: float = 45 * 60
    cooldown_s: float = 60 * 60
    # V0 / V1: baseline = median of [now - window, now - skip], >= min_samples; a gap >= gap_s (or a 0) clears
    # the history and suppresses bursts for warmup_s
    window_s: float = 60 * 60
    skip_s: float = 10 * 60
    min_samples: int = 20
    gap_s: float = 5 * 60
    warmup_s: float = 45 * 60
    # smell in a dark room
    dark_max: float = 10  # the purifier's light sensor: lit ~25-30, dark 1-3
    odor_cap_s: float = 45 * 60
    # V6
    co2_high: float = 1000  # Health Canada residential 24 h guideline; UBA: below 1000 harmless
    co2_for_s: float = 10 * 60
    pm_cooking: float = 15
    outdoor_clean: float = 15


FLOORS = FloorConfig()
Sample = tuple[datetime, float]


# ---------- the baseline ----------
def update_history(samples: list[Sample], now: datetime, voc: float | None, warm_until: datetime | None,
                   cfg: FloorConfig = FLOORS) -> tuple[list[Sample], datetime | None]:
    """Add this minute's reading. A missing reading or a 0 clears the history; the first reading after a gap (or
    ever) starts a warm-up during which no burst may begin."""
    if voc is None or voc <= 0:
        return [], warm_until
    if not samples or (now - samples[-1][0]).total_seconds() >= cfg.gap_s:
        samples, warm_until = [], now + timedelta(seconds=cfg.warmup_s)
    keep = now - timedelta(seconds=cfg.window_s + cfg.skip_s)
    return [s for s in samples if s[0] >= keep] + [(now, voc)], warm_until


def baseline(samples: list[Sample], now: datetime, cfg: FloorConfig = FLOORS) -> float | None:
    """Median of the last hour, leaving out the newest 10 minutes (so a burst doesn't lift its own baseline)."""
    lo, hi = now - timedelta(seconds=cfg.window_s), now - timedelta(seconds=cfg.skip_s)
    vals = [v for t, v in samples if lo <= t <= hi]
    return median(vals) if len(vals) >= cfg.min_samples else None


# ---------- the floors ----------
def _night_bedroom(snap: Snapshot, night: bool) -> bool:
    return snap.room.is_bedroom and night


def _advice_vent(snap: Snapshot, cfg: FloorConfig) -> str:
    if snap.room.pm25 is not None and snap.room.pm25 >= cfg.pm_cooking:
        return "range_hood"
    out = snap.outdoor_pm25
    return "air_room" if out is None or out < cfg.outdoor_clean else "keep_closed"


def voc_burst(snap: Snapshot, st: RoomState, night: bool, cfg: FloorConfig = FLOORS) -> tuple[RoomState, str]:
    """Update the burst state. Returns (state, ended) where ended is "", "voc_clear" or "voc_vent"."""
    r, now = snap.room, snap.now
    if not r.voc_rule:
        return replace(st, voc_on=False, voc_above_since=None), ("voc_clear" if st.voc_on else "")
    if r.voc is None or r.voc_warming:  # V0: no reading, or the monitor is re-learning after a restart
        return replace(st, voc_on=False, voc_above_since=None), ("voc_clear" if st.voc_on else "")
    v = r.voc
    if st.voc_on:
        b0 = st.voc_b0 if st.voc_b0 is not None else 100.0
        peak = max(st.voc_peak or v, v)
        if v < max(cfg.exit_floor, b0 + cfg.exit_margin) or v < b0 + cfg.decay * (peak - b0):  # V3
            return replace(st, voc_on=False, voc_peak=peak), "voc_clear"
        if st.voc_started_at and (now - st.voc_started_at).total_seconds() >= cfg.cap_s:  # V4
            quiet = now + timedelta(seconds=cfg.cooldown_s)
            return replace(st, voc_on=False, voc_peak=peak, voc_quiet_at=quiet, advice=_advice_vent(snap, cfg), advice_until=quiet), "voc_vent"
        return replace(st, voc_peak=peak), ""
    if st.voc_quiet_at and now < st.voc_quiet_at:
        return st, ""
    if r.voc_dark_only and not (r.brightness is not None and r.brightness <= cfg.dark_max):
        return replace(st, voc_above_since=None), ""  # dark-only room in daylight: Winix's own Auto is in charge
    b = r.voc_base
    enter, rise = (cfg.night_enter, cfg.night_rise) if _night_bedroom(snap, night) else (cfg.enter, cfg.rise)
    if b is None or v < enter or v - b < rise:  # V2 not met
        return replace(st, voc_above_since=None), ""
    since = st.voc_above_since or now
    if (now - since).total_seconds() < cfg.confirm_s:
        return replace(st, voc_above_since=since), ""
    return replace(st, voc_on=True, voc_b0=b, voc_peak=v, voc_started_at=now, voc_above_since=None), ""


def dark_odor(snap: Snapshot, st: RoomState, cfg: FloorConfig = FLOORS) -> tuple[RoomState, str]:
    """Smell in a dark room: Winix odor >= Fair while dark (darkness needed to start, not to continue), until Good,
    at most odor_cap_s, then a pause. Returns (state, ended): "", "odor_clear" or "odor_cap"."""
    r, now = snap.room, snap.now
    if not r.smell_rule or r.odor is None:
        return replace(st, odor=False), ("odor_clear" if st.odor else "")
    if st.odor:
        if r.odor <= 1:
            return replace(st, odor=False), "odor_clear"
        if st.odor_started_at and (now - st.odor_started_at).total_seconds() >= cfg.odor_cap_s:
            quiet = now + timedelta(seconds=cfg.cooldown_s)
            return replace(st, odor=False, odor_quiet_at=quiet), "odor_cap"
        return st, ""
    if st.odor_quiet_at and now < st.odor_quiet_at:
        return st, ""
    dark = r.brightness is not None and r.brightness <= cfg.dark_max
    if r.odor >= 2 and dark:
        return replace(st, odor=True, odor_started_at=now), ""
    return st, ""


def co2_advice(snap: Snapshot, st: RoomState, cfg: FloorConfig = FLOORS) -> RoomState:
    """V6: people in a closed room. Advice only; keeps any burst advice until it expires."""
    r, now = snap.room, snap.now
    high = r.co2 is not None and r.co2 >= cfg.co2_high and r.voc is not None and r.voc >= cfg.enter
    since = (st.co2_high_since or now) if high else None
    st = replace(st, co2_high_since=since)
    if st.advice and st.advice_until and now >= st.advice_until:
        st = replace(st, advice="", advice_until=None)
    if since and (now - since).total_seconds() >= cfg.co2_for_s:
        out = snap.outdoor_pm25
        tip = "air_room" if out is None or out < cfg.outdoor_clean else "keep_closed"
        st = replace(st, advice=tip, advice_until=now + timedelta(minutes=2))  # lasts while CO₂ stays high
    return st
