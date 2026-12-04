"""
The outlook in three pure steps; the caller makes the one expo_calx call in
between:

    entries = plan(items, target, now_hk)
    rows    = request_rows(pid, entries, now_hk)   # never a t > FORECAST_MAX_LEAD_HOURS ahead
    results = praise_client.calculate_exposure(rows)
    entries = finish(entries, results)
    counts, highest = summary(entries)

An item is compared only with its own past (expo_calx's io coefficient
differs by place), never with another item or place.
"""

import math
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from app.config import outlook as cfg
from app.config.constants import (
    HK_OFFSET, OUTLOOK_LEVEL_ORDER, IoSource, OutlookLevel, PointKind, Reason, UnavailableReason,
)
from app.pipeline.models import HourlySlice, Point
from app.pipeline.request_rows import to_request_rows
from app.pipeline.time_split import split_by_hour
from app.routine.detect import ItemPoint, RoutineItem

SECONDS_PER_HOUR = 3600.0
PERCENT = 100.0


class LeadTooLong(ValueError):
    """A request row would ask expo_calx about a time beyond the forecast."""


@dataclass(frozen=True)
class Usual:
    occurrences: int                  # settled past occurrences with exposure values
    p25: Optional[float] = None
    p50: Optional[float] = None
    p75: Optional[float] = None


@dataclass(frozen=True)
class Entry:
    """One item on the target date: a stay in its hour, or a whole trip."""

    item: RoutineItem
    start: datetime                   # HK local, naive: the stay's hour / the trip's departure
    end: datetime
    lead_hours: float                 # from now to start
    usual: Usual
    slices: Tuple[HourlySlice, ...]   # what is (or would be) sent to expo_calx
    reason: Optional[UnavailableReason] = None   # set: not requested / not usable
    expected: Optional[float] = None
    level: OutlookLevel = OutlookLevel.UNAVAILABLE


def _utc(hk: datetime) -> datetime:
    return (hk - HK_OFFSET).replace(tzinfo=timezone.utc)


def percentile(values: Sequence[float], q: float) -> float:
    """Linear interpolation between the sorted values (q in 0..100)."""
    xs = sorted(values)
    k = (len(xs) - 1) * q / PERCENT
    lo, hi = math.floor(k), math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def usual_of(item: RoutineItem, settled_before: datetime) -> Usual:
    """Exposure of each past occurrence (stay: its rows in that hour; trip:
    all its rows), using only occurrences whose rows all ended before
    `settled_before` and all have a value."""
    totals = []
    for occ in item.history:
        rows = occ.rows
        if rows and all(r.end <= settled_before and r.exposure_value is not None for r in rows):
            totals.append(sum(r.exposure_value for r in rows))
    if not totals:
        return Usual(0)
    p25, p50, p75 = (percentile(totals, q) for q in cfg.USUAL_PERCENTILES)
    return Usual(len(totals), p25, p50, p75)


def _point(p: ItemPoint, start: datetime, minutes: float) -> Point:
    return Point(
        kind=p.kind, io=p.io,
        io_source=IoSource(p.io_source) if p.io_source else IoSource.INFERRED,
        reason=Reason(p.reason) if p.reason else None,  # not read by to_request_rows
        start_utc=_utc(start), end_utc=_utc(start + timedelta(minutes=minutes)),
        lng=p.lng, lat=p.lat, in_hk=p.in_hk,
    )


def planned_points(item: RoutineItem, target: date) -> List[Point]:
    """The item replayed on `target`: a stay at its hour for its usual
    minutes; a trip from its usual departure, each point holding its share
    of the usual duration."""
    if item.kind == PointKind.STAY:
        (p,) = item.points
        return [_point(p, datetime.combine(target, time(item.hour_start)), item.usual_minutes)]
    t, points = datetime.combine(target, item.departure), []
    for p in item.points:
        minutes = p.share * item.usual_minutes
        points.append(_point(p, t, minutes))
        t += timedelta(minutes=minutes)
    return points


def plan(items: Sequence[RoutineItem], target: date, now_hk: datetime) -> List[Entry]:
    """One entry per item, with the slices to request, or the reason it
    cannot be requested."""
    settled_before = now_hk - timedelta(hours=cfg.SETTLED_AFTER_HOURS)
    max_lead = timedelta(hours=cfg.OUTLOOK_MAX_LEAD_HOURS)
    entries = []
    for item in items:
        points = planned_points(item, target)
        slices = tuple(split_by_hour(points))
        start = datetime.combine(target, item.departure or time(item.hour_start))
        end = start + timedelta(minutes=item.usual_minutes)
        usual = usual_of(item, settled_before)
        if start < now_hk:
            reason = UnavailableReason.PAST
        elif any(s.start_time_hk - now_hk > max_lead for s in slices):
            reason = UnavailableReason.TOO_FAR
        elif usual.occurrences == 0:
            reason = UnavailableReason.NO_USUAL
        elif not all(p.in_hk for p in points):
            reason = UnavailableReason.OUTSIDE_HK
        else:
            reason = None
        entries.append(Entry(
            item=item, start=start, end=end, lead_hours=(start - now_hk).total_seconds() / SECONDS_PER_HOUR,
            usual=usual, slices=slices, reason=reason,
        ))
    return entries


def request_rows(pid: str, entries: Sequence[Entry], now_hk: datetime) -> List[list]:
    """expo_calx rows of the entries to request, in entry order. Raises
    LeadTooLong rather than ever sending a t beyond the forecast range:
    expo_calx answers those with ordinary-looking numbers."""
    slices = [s for e in entries if e.reason is None for s in e.slices]
    limit = now_hk + timedelta(hours=cfg.FORECAST_MAX_LEAD_HOURS)
    beyond = [s for s in slices if s.start_time_hk > limit]
    if beyond:
        raise LeadTooLong(f"{len(beyond)} row(s) more than {cfg.FORECAST_MAX_LEAD_HOURS} h ahead")
    return to_request_rows(pid, slices)


def level_of(expected: float, p75: float) -> OutlookLevel:
    if expected > p75 * cfg.MUCH_HIGHER_FACTOR:
        return OutlookLevel.MUCH_HIGHER
    if expected > p75:
        return OutlookLevel.HIGHER
    return OutlookLevel.USUAL


def finish(entries: Sequence[Entry], values: Sequence[Optional[float]]) -> List[Entry]:
    """`values`: one expo_calx value per requested row, in request_rows
    order (None where expo_calx returned -9)."""
    it = iter(values)
    out = []
    for e in entries:
        if e.reason is not None:
            out.append(e)
            continue
        mine = [next(it) for _ in e.slices]
        if any(v is None for v in mine):
            out.append(replace(e, reason=UnavailableReason.FAILED))
            continue
        expected = sum(mine)
        out.append(replace(e, expected=expected, level=level_of(expected, e.usual.p75)))
    return out


def summary(entries: Sequence[Entry]) -> Tuple[Dict[OutlookLevel, int], Optional[OutlookLevel]]:
    """Item count per level (every level present), and the highest available
    level (None if nothing could be computed)."""
    counts = {level: 0 for level in OutlookLevel}
    for e in entries:
        counts[e.level] += 1
    available = [lv for lv in OUTLOOK_LEVEL_ORDER if counts[lv]]
    return counts, (available[-1] if available else None)
