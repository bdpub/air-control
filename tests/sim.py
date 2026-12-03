"""Test helpers: run the rules minute by minute, optionally against a one-room air model.

Air model (from the indoor-air review; estimates): a well-mixed 40 m³ room, 0.5/h air exchange, 0.2/h deposition,
purifier clean-air rate per speed (Auto treated as its dark-room sleep speed). Indoor PM2.5 follows
dC/dt = exchange * outdoor + source/volume - (exchange + deposition + purifier) * C.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from custom_components.air_control.levels import DEFAULT, Config
from custom_components.air_control.model import RoomObs, RoomState, Snapshot, Speed
from custom_components.air_control.rules import decide

TZ = timezone(timedelta(hours=-8))
PURIFIER_PER_H = {Speed.AUTO: 2.5, Speed.MEDIUM: 7.0, Speed.HIGH: 9.5, Speed.TURBO: 13.0}
EXCHANGE, DEPOSITION, VOLUME = 0.5, 0.2, 40.0


def at(h: int, m: int = 0) -> datetime:
    return datetime(2026, 12, 2, h, m, tzinfo=TZ)


@dataclass
class Run:
    speeds: list[Speed] = field(default_factory=list)  # speed after each minute
    readings: list[float] = field(default_factory=list)
    changes: list[tuple[int, Speed, str]] = field(default_factory=list)  # (minute, new speed, reason)

    def sequence(self) -> list[Speed]:
        return [s for _, s, _ in self.changes]


def run(
    readings: list[float] | None = None,
    *,
    start: datetime = at(14),
    minutes: int | None = None,
    bedroom: bool = False,
    outdoor: float | list[float] | None = None,
    source_mg_per_min: list[float] | None = None,  # drives the air model instead of fixed readings
    initial: float = 3.0,
    alert: list[bool] | None = None,
    state: RoomState | None = None,
    cfg: Config = DEFAULT,
) -> Run:
    n = minutes or (len(readings) if readings else len(source_mg_per_min or []))
    st = state or RoomState(fresh=False, entered_at=start - timedelta(hours=1))
    out = Run()
    c = initial
    for i in range(n):
        now = start + timedelta(minutes=i)
        o = outdoor[i] if isinstance(outdoor, list) else outdoor
        if readings is not None:
            pm = readings[i]
        else:  # air model, one-minute step at the current speed
            k = (EXCHANGE + DEPOSITION + PURIFIER_PER_H[st.speed]) / 60
            gain = EXCHANGE / 60 * (o or 0) + (source_mg_per_min[i] if source_mg_per_min else 0) * 1000 / VOLUME
            c = c + gain - k * c
            pm = round(c, 1)
        snap = Snapshot(
            now=now,
            room=RoomObs(pm25=pm, is_bedroom=bedroom, fan_speed=st.speed),
            outdoor_pm25=o,
            alert_active=bool(alert and alert[i]),
        )
        d, st = decide(snap, st, cfg)
        if d:
            out.changes.append((i, d.target, d.reason.code))
        out.speeds.append(st.speed)
        out.readings.append(pm)
    return out
