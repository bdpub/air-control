"""Small pure helpers over (time, value) readings."""

from __future__ import annotations

from datetime import datetime, timedelta


def time_weighted_mean(points: list[tuple[datetime, float]], now: datetime, window: timedelta = timedelta(hours=1)) -> float | None:
    """Mean over [now - window, now], each reading holding until the next one (a sensor reports on change).

    `points` must be sorted by time; a reading from before the window counts from the window's start.
    Returns None when there is no reading at all in or before the window.
    """
    start = now - window
    total = 0.0
    covered = 0.0
    for i, (t, v) in enumerate(points):
        nxt = points[i + 1][0] if i + 1 < len(points) else now
        a, b = max(t, start), min(nxt, now)
        if b > a:
            dt = (b - a).total_seconds()
            total += v * dt
            covered += dt
    return total / covered if covered else None
