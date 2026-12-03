"""
Trips: the whole way between two places (stays of TRIP_MIN_STAY_MINUTES+),
short stops and MTR interchanges included. Every point keeps its own io.

A trip is split at a GPS-gap route point (which is left out) and wherever
two points are more than MAX_POINT_MINUTES apart in time (no data in
between, e.g. tracking off).
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List, Sequence, Tuple

from app.config import routine as cfg
from app.config.constants import PointKind
from app.pipeline.geo import to_xy_meters
from app.routine.rows import SECONDS_PER_MINUTE, Row, RowPoint


@dataclass(frozen=True)
class Trip:
    points: Tuple[RowPoint, ...]

    @property
    def departure(self) -> datetime:
        return self.points[0].start

    @property
    def arrival(self) -> datetime:
        return self.points[-1].end

    @property
    def minutes(self) -> float:
        return (self.arrival - self.departure).total_seconds() / SECONDS_PER_MINUTE

    @property
    def rows(self) -> List[Row]:
        return [row for p in self.points for row in p.rows]


def build_trips(points: Sequence[RowPoint]) -> List[Trip]:
    """Trips of a time-sorted point list (places and gap points delimit
    them). A stretch without any route point is not a trip."""
    trips: List[Trip] = []
    current: List[RowPoint] = []
    max_gap = timedelta(minutes=cfg.MAX_POINT_MINUTES)

    def flush() -> None:
        if any(p.kind == PointKind.ROUTE for p in current):
            trips.append(Trip(tuple(current)))
        current.clear()

    for p in points:
        if p.is_place or p.is_gap:
            flush()
            continue
        if current and p.start - current[-1].end > max_gap:
            flush()
        current.append(p)
    flush()
    return trips


def _distance_to_line(px: float, py: float, line: Sequence[Tuple[float, float]]) -> float:
    if len(line) == 1:
        return math.hypot(px - line[0][0], py - line[0][1])
    best = math.inf
    for (ax, ay), (bx, by) in zip(line, line[1:]):
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        u = min(1.0, max(0.0, ((px - ax) * dx + (py - ay) * dy) / seg2)) if seg2 else 0.0
        best = min(best, math.hypot(px - ax - u * dx, py - ay - u * dy))
    return best


def share_near(a: Trip, b: Trip) -> float:
    """Share of a's points within SAME_ROUTE_MAX_M of b's line."""
    origin = a.points[0]
    xy = lambda p: to_xy_meters(p.lng, p.lat, origin.lng, origin.lat)  # noqa: E731
    line = [xy(p) for p in b.points]
    near = sum(_distance_to_line(*xy(p), line) <= cfg.SAME_ROUTE_MAX_M for p in a.points)
    return near / len(a.points)


def same_route(a: Trip, b: Trip) -> bool:
    """Two-way check: most of a lies along b AND most of b along a (so a
    trip that is only part of another, or a detour, is a different route)."""
    return share_near(a, b) >= cfg.SAME_ROUTE_MIN_SHARE and share_near(b, a) >= cfg.SAME_ROUTE_MIN_SHARE
