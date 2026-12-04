"""
detect_routine: a pid's usual places (per HK clock hour) and trips (per
departure time) for one day type, learnt from the LOOKBACK_DAYS before
`as_of`. Pure: the caller passes the rows, the date and (optionally) the
road index; nothing here reads the clock or the database.

- Stay item = one place in one HK clock hour. It occurs on a day if the
  place's rows in that hour add up to STAY_MIN_MINUTES_IN_HOUR. Its
  observed days are the days with any row in that hour.
- Trip item = one route at about one departure time. It occurs on a day if
  a trip that matches it (two-way route check, departure within
  TRIP_DEPARTURE_TOLERANCE_MINUTES of the usual one) departed that day. Its
  observed days are the days with any row within that tolerance of the
  usual departure.

An hour (or departure window) without rows is unobserved and never counts
against an item: no data never means "not there".
"""

import hashlib
import statistics
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from app.config import routine as cfg
from app.config.constants import DayType, PointKind, RoutineStatus
from app.pipeline.geo import distance_m
from app.pipeline.region import is_in_hk
from app.pipeline.roads import RoadIndex
from app.routine.day_types import day_type_of
from app.routine.rows import Row, RowPoint, build_points, parse_rows
from app.routine.trips import Trip, build_trips, same_route

MINUTES_PER_DAY = 24 * 60
HOURS_PER_DAY = 24
ID_HASH_CHARS = 8
ID_ROUND_DECIMALS = 3  # ~100 m: the id survives small shifts of the median


@dataclass(frozen=True)
class LngLat:
    lng: float
    lat: float


@dataclass(frozen=True)
class ItemPoint:
    """One point of an item's representative geometry. A stay item has one
    (its median position); a trip item has the points of its most recent
    occurrence, each with its own io and its share of the trip's time."""

    lng: float
    lat: float
    io: str
    kind: PointKind
    minutes: float
    share: float
    road_name: Optional[str] = None
    in_hk: bool = True
    # From the stored row the point stands for (to rebuild a pipeline Point).
    io_source: Optional[str] = None
    reason: Optional[str] = None


@dataclass(frozen=True)
class Occurrence:
    """One past day the item happened: its rows (for usual exposure)."""

    day: date
    start: datetime     # stay: the hour start; trip: the departure
    minutes: float      # stay: minutes in that hour; trip: door-to-door
    rows: Tuple[Row, ...]


@dataclass(frozen=True)
class RoutineItem:
    id: str
    day_type: DayType
    kind: PointKind                 # stay or route (a trip)
    io: str                         # stay: its usual io; trip: the io holding most of its time
    hour_start: int                 # stay: the HK clock hour; trip: the hour of the usual departure
    departure: Optional[time]       # trips only: usual (median) departure
    arrival: Optional[time]         # trips only: usual departure + usual duration
    points: Tuple[ItemPoint, ...]
    road_names: Tuple[str, ...]     # stay: the nearest named road; trip: the roads of its Vehicle points
    occurrences: int
    observed_days: int
    frequency: float
    usual_minutes: float            # median minutes per occurrence
    needed_occurrences: int
    history: Tuple[Occurrence, ...]


@dataclass(frozen=True)
class RoutineResult:
    as_of: date
    day_type: DayType
    status: RoutineStatus
    lookback_first: date
    lookback_last: date
    observed_days: int              # days of this type with any row in the lookback
    days_needed: int
    items: Tuple[RoutineItem, ...]
    candidates: Tuple[RoutineItem, ...]   # failed only on occurrences or frequency
    rows_skipped_no_kind: int
    gap_rows_excluded: int
    trips_too_long: int


def _stable_id(*parts) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:ID_HASH_CHARS]


def _median_point(points: Iterable) -> LngLat:
    points = list(points)
    return LngLat(statistics.median(p.lng for p in points), statistics.median(p.lat for p in points))


def _minute_of_day(t: datetime) -> float:
    return t.hour * 60 + t.minute + t.second / 60


def _clock(minute_of_day: float) -> time:
    m = int(round(minute_of_day)) % MINUTES_PER_DAY
    return time(m // 60, m % 60)


def _usual_io(by_day: Dict[date, str]) -> str:
    """The io of most occurrences; on a tie, the most recent one's."""
    counts = Counter(by_day.values())
    last_day = {io: max(d for d, i in by_day.items() if i == io) for io in counts}
    return max(counts, key=lambda io: (counts[io], last_day[io]))


class _Judge:
    def __init__(self, day_type: DayType):
        self.min_observed = cfg.MIN_OBSERVED_DAYS[day_type]
        self.min_occurrences = cfg.MIN_OCCURRENCES[day_type]

    def __call__(self, observed: int, occurred: int) -> Tuple[bool, bool]:
        """(routine, candidate)."""
        if observed < self.min_observed:
            return False, False
        routine = occurred >= self.min_occurrences and occurred / observed >= cfg.MIN_FREQUENCY
        return routine, not routine and occurred >= cfg.CANDIDATE_MIN_OCCURRENCES


# --- stays -----------------------------------------------------------------

def _cluster_places(points: Sequence[RowPoint]) -> List[List[RowPoint]]:
    """Greedy, in time order: a stay joins the nearest place whose median is
    within SAME_STAY_MAX_M, else starts a new place."""
    clusters: List[List[RowPoint]] = []
    centres: List[LngLat] = []
    for p in points:
        best, best_m = None, None
        for i, c in enumerate(centres):
            d = distance_m(c, p)
            if d <= cfg.SAME_STAY_MAX_M and (best_m is None or d < best_m):
                best, best_m = i, d
        if best is None:
            clusters.append([p])
            centres.append(LngLat(p.lng, p.lat))
        else:
            clusters[best].append(p)
            centres[best] = _median_point(clusters[best])
    return clusters


def _stay_items(
    places: List[List[RowPoint]], wanted, day_type: DayType, observed_hours: Set[Tuple[date, int]],
    judge: _Judge, roads: Optional[RoadIndex],
):
    items, candidates = [], []
    for place in places:
        minutes: Dict[Tuple[date, int], float] = defaultdict(float)
        io_minutes: Dict[Tuple[date, int], Counter] = defaultdict(Counter)
        rows_at: Dict[Tuple[date, int], List[Row]] = defaultdict(list)
        for p in place:
            for row in p.rows:
                day = row.hour.date()
                if wanted(day):
                    key = (day, row.hour.hour)
                    minutes[key] += row.minutes
                    io_minutes[key][row.io] += row.minutes
                    rows_at[key].append(row)
        centre = _median_point(place)
        for hour in range(HOURS_PER_DAY):
            days = sorted(d for (d, h), m in minutes.items() if h == hour and m >= cfg.STAY_MIN_MINUTES_IN_HOUR)
            if not days:
                continue
            observed = sum(1 for (d, h) in observed_hours if h == hour)
            routine, candidate = judge(observed, len(days))
            if not (routine or candidate):
                continue
            history = tuple(
                Occurrence(d, datetime.combine(d, time(hour)), minutes[(d, hour)], tuple(rows_at[(d, hour)]))
                for d in days
            )
            usual_minutes = statistics.median(o.minutes for o in history)
            where = _median_point(row for o in history for row in o.rows)
            io = _usual_io({d: io_minutes[(d, hour)].most_common(1)[0][0] for d in days})
            latest = history[-1]
            source = max((r for r in latest.rows if r.io == io), key=lambda r: r.minutes, default=latest.rows[0])
            road = roads.nearest([where])[0] if roads is not None else None
            road_names = (road.name,) if road and road.name and road.distance_m <= cfg.PLACE_TEXT_ROAD_MAX_M else ()
            item = RoutineItem(
                id=f"stay-{day_type.value}-{hour:02d}-"
                   f"{_stable_id(round(centre.lng, ID_ROUND_DECIMALS), round(centre.lat, ID_ROUND_DECIMALS))}",
                day_type=day_type, kind=PointKind.STAY, io=io, hour_start=hour, departure=None, arrival=None,
                points=(ItemPoint(
                    where.lng, where.lat, io, PointKind.STAY, usual_minutes, 1.0, None,
                    is_in_hk(where.lng, where.lat), source.io_source, source.reason,
                ),),
                road_names=road_names, occurrences=len(days), observed_days=observed,
                frequency=len(days) / observed, usual_minutes=usual_minutes,
                needed_occurrences=judge.min_occurrences, history=history,
            )
            (items if routine else candidates).append(item)
    return items, candidates


# --- trips -----------------------------------------------------------------

def _cluster_trips(trips: Sequence[Trip]) -> List[List[Trip]]:
    """Greedy, in time order: a trip joins the first group whose median
    departure is within the tolerance and whose latest trip is the same
    route (two-way), else starts a new group."""
    groups: List[List[Trip]] = []
    for trip in trips:
        t = _minute_of_day(trip.departure)
        for g in groups:
            usual = statistics.median(_minute_of_day(x.departure) for x in g)
            if abs(t - usual) <= cfg.TRIP_DEPARTURE_TOLERANCE_MINUTES and same_route(trip, g[-1]):
                g.append(trip)
                break
        else:
            groups.append([trip])
    return groups


def _trip_items(
    groups: List[List[Trip]], days: Sequence[date], kept_rows: Sequence[Row], day_type: DayType, judge: _Judge,
):
    starts = [r.start for r in kept_rows]
    max_row = timedelta(hours=1)  # rows are cut at clock hours, so none is longer
    tolerance = timedelta(minutes=cfg.TRIP_DEPARTURE_TOLERANCE_MINUTES)

    def has_rows(a: datetime, b: datetime) -> bool:
        i = bisect_left(starts, a - max_row)
        while i < len(kept_rows) and kept_rows[i].start < b:
            if kept_rows[i].end > a:
                return True
            i += 1
        return False

    items, candidates = [], []
    for group in groups:
        occurred = sorted({t.departure.date() for t in group})
        usual_departure = statistics.median(_minute_of_day(t.departure) for t in group)
        observed_days = {
            d for d in days
            if has_rows(datetime.combine(d, time()) + timedelta(minutes=usual_departure) - tolerance,
                        datetime.combine(d, time()) + timedelta(minutes=usual_departure) + tolerance)
        } | set(occurred)
        observed = len(observed_days)
        routine, candidate = judge(observed, len(occurred))
        if not (routine or candidate):
            continue
        latest = group[-1]
        usual_minutes = statistics.median(t.minutes for t in group)
        io_minutes = Counter()
        for p in latest.points:
            io_minutes[p.io] += p.minutes
        road_names = tuple(dict.fromkeys(p.road_name for p in latest.points if p.road_name))
        departure = _clock(usual_departure)
        first, last = latest.points[0], latest.points[-1]
        item = RoutineItem(
            id=f"trip-{day_type.value}-{departure:%H%M}-" + _stable_id(*(
                round(v, ID_ROUND_DECIMALS) for v in (first.lng, first.lat, last.lng, last.lat))),
            day_type=day_type, kind=PointKind.ROUTE, io=io_minutes.most_common(1)[0][0],
            hour_start=departure.hour, departure=departure, arrival=_clock(usual_departure + usual_minutes),
            points=tuple(
                ItemPoint(p.lng, p.lat, p.io, p.kind, p.minutes, p.minutes / latest.minutes, p.road_name,
                          p.first.in_hk, p.first.io_source, p.first.reason)
                for p in latest.points
            ),
            road_names=road_names, occurrences=len(occurred), observed_days=observed,
            frequency=len(occurred) / observed, usual_minutes=usual_minutes,
            needed_occurrences=judge.min_occurrences,
            history=tuple(Occurrence(t.departure.date(), t.departure, t.minutes, tuple(t.rows)) for t in group),
        )
        (items if routine else candidates).append(item)
    return items, candidates


# --- entry point -----------------------------------------------------------

def detect_routine(
    records: Iterable[dict], as_of: date, day_type: DayType, roads: Optional[RoadIndex] = None,
) -> RoutineResult:
    """`records`: the pid's hourly_exposure rows as dicts (any order, any
    dates; only the lookback before `as_of` is used). `roads` (optional)
    names the road next to each routine stay."""
    rows, skipped = parse_rows(records)
    points = build_points(rows)
    first_day = as_of - timedelta(days=cfg.LOOKBACK_DAYS)
    last_day = as_of - timedelta(days=1)
    days = [first_day + timedelta(days=k) for k in range(cfg.LOOKBACK_DAYS)]
    days = [d for d in days if day_type_of(d) == day_type]
    day_set = set(days)
    wanted = day_set.__contains__

    kept_points = [p for p in points if not p.is_gap]
    gap_rows = sum(len(p.rows) for p in points if p.is_gap and wanted(p.start.date()))
    kept_rows = [row for p in kept_points for row in p.rows]
    kept_rows.sort(key=lambda r: r.start)
    observed_hours = {(r.hour.date(), r.hour.hour) for r in kept_rows if wanted(r.hour.date())}
    observed_days = {d for d, _ in observed_hours}
    judge = _Judge(day_type)

    places = _cluster_places([p for p in kept_points if p.is_place and any(wanted(r.hour.date()) for r in p.rows)])
    stay_items, stay_candidates = _stay_items(places, wanted, day_type, observed_hours, judge, roads)

    trips = [t for t in build_trips(points) if wanted(t.departure.date())]
    too_long = [t for t in trips if t.minutes > cfg.MAX_TRIP_MINUTES]
    trips = [t for t in trips if t.minutes <= cfg.MAX_TRIP_MINUTES]
    trip_items, trip_candidates = _trip_items(_cluster_trips(trips), days, kept_rows, day_type, judge)

    recent_first = as_of - timedelta(days=cfg.STALE_WINDOW_DAYS)
    recent = sum(1 for d in observed_days if d >= recent_first)
    items = sorted(stay_items + trip_items, key=_order)
    if recent < cfg.STALE_MIN_OBSERVED_DAYS[day_type]:
        status = RoutineStatus.STALE
    elif not items:
        status = RoutineStatus.LEARNING
    else:
        status = RoutineStatus.READY

    return RoutineResult(
        as_of=as_of, day_type=day_type, status=status, lookback_first=first_day, lookback_last=last_day,
        observed_days=len(observed_days), days_needed=cfg.MIN_OBSERVED_DAYS[day_type],
        items=tuple(items), candidates=tuple(sorted(stay_candidates + trip_candidates, key=_order)),
        rows_skipped_no_kind=skipped, gap_rows_excluded=gap_rows, trips_too_long=len(too_long),
    )


def _order(item: RoutineItem):
    start = item.departure or time(item.hour_start)
    return start, item.kind.value, item.id
