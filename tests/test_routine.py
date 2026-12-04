"""Routine detection (app/routine) on rows built here, shaped like the
hourly_exposure rows the pipeline stores. No network, no road file."""

from datetime import date, datetime, time, timedelta
from typing import List, Optional, Sequence, Tuple

import pytest
from fastapi.testclient import TestClient

from app.config import io_types as io_cfg
from app.config import routine as cfg
from app.config.constants import HK_HOUR_FORMAT, HK_TIME_FORMAT, DayType, PointKind, RoutineStatus
from app.db import exposure_repository
from app.routine.day_types import day_type_of
from app.routine.detect import detect_routine
from app.routine.rows import build_points, parse_rows
from app.routine.trips import build_trips
from tests.conftest import at

HOME, WORK, NEW_WORK, PARK = at(0, 0), at(6000, 1500), at(-4000, -2000), at(-3000, 3000)
DETOUR = at(3000, -3000)  # far off the straight HOME -> WORK line
AS_OF = date(2026, 11, 30)  # a Monday
WEEKDAY, WEEKEND = DayType.WEEKDAY, DayType.WEEKEND


# --- row builders ------------------------------------------------------------

def point_rows(start: datetime, minutes: float, where, io: str, kind: PointKind,
               value: Optional[float] = 1.0, road_name: Optional[str] = None) -> List[dict]:
    """One pipeline point, cut at HK clock hours like time_split.split_by_hour."""
    rows, t, end = [], start, start + timedelta(minutes=minutes)
    while t < end:
        hour = t.replace(minute=0, second=0, microsecond=0)
        cut = min(end, hour + timedelta(hours=1))
        rows.append({
            "hour_start_hk": hour.strftime(HK_HOUR_FORMAT), "start_time_hk": t.strftime(HK_TIME_FORMAT),
            "io": io, "kind": kind.value, "delta_t_hours": (cut - t).total_seconds() / 3600,
            "exposure_value": value, "lng": where[0], "lat": where[1], "road_name": road_name, "in_hk": 1,
        })
        t = cut
    return rows


def stay(day: date, start: str, end: str, where, io: str = io_cfg.OTHER_INDOOR, value: float = 1.0) -> List[dict]:
    a = datetime.combine(day, time.fromisoformat(start))
    b = datetime.combine(day, time.fromisoformat(end)) if end != "24:00" else datetime.combine(day, time()) + timedelta(days=1)
    return point_rows(a, (b - a).total_seconds() / 60, where, io, PointKind.STAY, value)


def trip(day: date, start: str, legs: Sequence[Tuple[tuple, tuple, str, float]], step_minutes: float = 5.0,
         value: float = 1.0) -> List[dict]:
    """Route points every step_minutes along straight legs (from, to, io, minutes)."""
    rows, t = [], datetime.combine(day, time.fromisoformat(start))
    for a, b, io, minutes in legs:
        n = max(1, round(minutes / step_minutes))
        for k in range(n):
            where = (a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n)
            rows += point_rows(t, minutes / n, where, io, PointKind.ROUTE, value)
            t += timedelta(minutes=minutes / n)
    return rows


def commute(day: date, start: str, via=None, minutes: float = 40.0) -> List[dict]:
    if via is None:
        return trip(day, start, [(HOME, WORK, io_cfg.VEHICLE, minutes)])
    return trip(day, start, [(HOME, via, io_cfg.VEHICLE, minutes / 2), (via, WORK, io_cfg.VEHICLE, minutes / 2)])


def worker_day(day: date, depart: str = "08:00", work=WORK, end: str = "24:00", via=None) -> List[dict]:
    """Home overnight, a 40-min commute, work till 17:30, back, home."""
    arrive = (datetime.combine(day, time.fromisoformat(depart)) + timedelta(minutes=40)).strftime("%H:%M")
    rows = stay(day, "00:00", depart, HOME, io_cfg.HOME)
    if work is WORK:
        rows += commute(day, depart, via)
    else:
        rows += trip(day, depart, [(HOME, work, io_cfg.VEHICLE, 40)])
    rows += stay(day, arrive, "17:30", work)
    rows += trip(day, "17:30", [(work, HOME, io_cfg.VEHICLE, 40)])
    rows += stay(day, "18:10", "24:00", HOME, io_cfg.HOME)
    return clip(rows, day, end)


def clip(rows: List[dict], day: date, end: str) -> List[dict]:
    """Drop rows from `end` on (tracking off), cutting the one that crosses it."""
    if end == "24:00":
        return rows
    cut = datetime.combine(day, time.fromisoformat(end))
    out = []
    for r in rows:
        start = datetime.strptime(r["start_time_hk"], HK_TIME_FORMAT)
        if start >= cut:
            continue
        hours = min(r["delta_t_hours"], (cut - start).total_seconds() / 3600)
        out.append({**r, "delta_t_hours": hours})
    return out


def days_of(day_type: DayType, n: int, before: date = AS_OF) -> List[date]:
    """The last n days of a type before `before`, oldest first."""
    out, d = [], before - timedelta(days=1)
    while len(out) < n:
        if day_type_of(d) == day_type:
            out.append(d)
        d -= timedelta(days=1)
    return out[::-1]


def trips_of(result):
    return [i for i in result.items if i.kind == PointKind.ROUTE]


def stays_of(result, hour: int):
    return [i for i in result.items if i.kind == PointKind.STAY and i.hour_start == hour]


# --- scenarios ---------------------------------------------------------------

def test_1_regular_weekday_worker_is_ready():
    rows = [r for d in days_of(WEEKDAY, 20) for r in worker_day(d)]
    result = detect_routine(rows, AS_OF, WEEKDAY)

    assert result.status == RoutineStatus.READY
    morning = [t for t in trips_of(result) if t.departure.hour == 8]
    assert len(morning) == 1 and morning[0].occurrences == 20 and morning[0].frequency == 1.0
    assert morning[0].departure == time(8, 0) and morning[0].usual_minutes == pytest.approx(40)
    assert {p.io for p in morning[0].points} == {io_cfg.VEHICLE}
    for hour in range(9, 17):
        (work,) = stays_of(result, hour)
        assert work.io == io_cfg.OTHER_INDOOR and work.occurrences == 20
        assert work.points[0].lng == pytest.approx(WORK[0])


def test_2_five_weekdays_is_learning():
    rows = [r for d in days_of(WEEKDAY, 5) for r in worker_day(d)]
    result = detect_routine(rows, AS_OF, WEEKDAY)

    assert result.status == RoutineStatus.LEARNING
    assert (result.observed_days, result.days_needed) == (5, 6)
    assert result.items == ()


def test_3_three_good_weeks_then_ten_days_nothing_is_stale():
    last_data = AS_OF - timedelta(days=11)
    rows = [r for d in days_of(WEEKDAY, 15, before=last_data + timedelta(days=1)) for r in worker_day(d)]
    result = detect_routine(rows, AS_OF, WEEKDAY)

    assert result.status == RoutineStatus.STALE
    assert result.items  # the routine is still known, just not recent


def test_4_random_places_every_day_is_learning_with_no_items():
    days = days_of(WEEKDAY, 20)
    rows = [r for k, d in enumerate(days) for r in stay(d, "00:00", "24:00", at(1000 * k, -500 * k))]
    result = detect_routine(rows, AS_OF, WEEKDAY)

    assert result.status == RoutineStatus.LEARNING
    assert result.items == () and result.candidates == ()


def test_5_same_saturday_morning_route_four_times_is_a_weekend_item():
    saturdays = [d for d in days_of(WEEKEND, 8) if d.weekday() == 5]
    rows = []
    for d in saturdays:
        rows += stay(d, "00:00", "09:00", HOME, io_cfg.HOME)
        rows += trip(d, "09:00", [(HOME, PARK, io_cfg.OUTDOOR, 30)])
        rows += stay(d, "09:30", "12:00", PARK)
        rows += trip(d, "12:00", [(PARK, HOME, io_cfg.OUTDOOR, 30)])
        rows += stay(d, "12:30", "24:00", HOME, io_cfg.HOME)
    result = detect_routine(rows, AS_OF, WEEKEND)

    assert len(saturdays) == 4
    (outing,) = [t for t in trips_of(result) if t.departure == time(9, 0)]
    assert (outing.occurrences, outing.observed_days, outing.io) == (4, 4, io_cfg.OUTDOOR)
    # Only Saturdays have data and the last 7 days hold one Saturday, so the
    # status is stale under STALE_MIN_OBSERVED_DAYS[weekend] = 2 (the items
    # are still returned). Asserted so changing that value is deliberate.
    assert result.status == RoutineStatus.STALE


def test_6_no_data_after_13_keeps_morning_items_and_never_counts_the_afternoon_as_absent():
    rows = [r for d in days_of(WEEKDAY, 20) for r in worker_day(d, end="13:00")]
    result = detect_routine(rows, AS_OF, WEEKDAY)

    assert result.status == RoutineStatus.READY
    assert [t.departure for t in trips_of(result)] == [time(8, 0)]
    (noon,) = stays_of(result, 12)
    assert (noon.occurrences, noon.observed_days, noon.frequency) == (20, 20, 1.0)
    later = [i for i in result.items + result.candidates if (i.departure or time(i.hour_start)) >= time(13)]
    assert later == []


def test_7_route_a_on_four_days_and_route_b_on_one_gives_only_a():
    days = days_of(WEEKDAY, 6)
    rows = []
    for k, d in enumerate(days):
        if k < 4:
            rows += worker_day(d)
        elif k == 4:
            rows += worker_day(d, via=DETOUR)
        else:
            rows += stay(d, "00:00", "24:00", HOME, io_cfg.HOME)
    result = detect_routine(rows, AS_OF, WEEKDAY)

    (morning,) = [t for t in trips_of(result) if t.departure.hour == 8]
    assert (morning.occurrences, morning.observed_days) == (4, 6)
    assert all(abs(p.lat - HOME[1]) < 0.02 for p in morning.points)  # route A, not the detour
    assert not [c for c in result.candidates if c.kind == PointKind.ROUTE and c.hour_start == 8]


def test_8_public_holiday_on_a_monday_counts_as_weekend():
    holiday = date(2026, 10, 19)  # Monday, the day following Chung Yeung Festival
    assert holiday.weekday() == 0 and holiday in cfg.PUBLIC_HOLIDAYS
    rows = stay(holiday, "00:00", "24:00", HOME, io_cfg.HOME)
    as_of = holiday + timedelta(days=1)

    assert detect_routine(rows, as_of, WEEKEND).observed_days == 1
    assert detect_routine(rows, as_of, WEEKDAY).observed_days == 0


def test_9_fifteen_minute_mtr_gap_leaves_items_before_and_after_alone():
    def mtr_day(d):
        rows = stay(d, "00:00", "08:00", HOME, io_cfg.HOME)
        rows += trip(d, "08:00", [(HOME, at(1000, 0), io_cfg.OUTDOOR, 10)])
        rows += point_rows(datetime.combine(d, time(8, 10)), cfg.MAX_POINT_MINUTES, at(1000, 0), io_cfg.MTR,
                           PointKind.ROUTE)  # one underground jump point holding exactly the limit
        rows += trip(d, "08:25", [(at(5000, 1500), WORK, io_cfg.OUTDOOR, 15)])
        return rows + stay(d, "08:40", "18:00", WORK) + stay(d, "18:00", "24:00", HOME, io_cfg.HOME)

    rows = [r for d in days_of(WEEKDAY, 10) for r in mtr_day(d)]
    result = detect_routine(rows, AS_OF, WEEKDAY)

    assert result.gap_rows_excluded == 0
    (commute_trip,) = trips_of(result)
    assert io_cfg.MTR in {p.io for p in commute_trip.points}
    assert commute_trip.usual_minutes == pytest.approx(40)
    assert stays_of(result, 7)[0].points[0].lng == pytest.approx(HOME[0])
    assert stays_of(result, 9)[0].points[0].lng == pytest.approx(WORK[0])


def test_10_job_change_in_the_last_week_keeps_the_old_workplace_known_limitation():
    """Known limitation: frequency over 28 days lags a change. Asserted so a
    fix (e.g. weighting recent days) is a deliberate change."""
    days = days_of(WEEKDAY, 20)
    rows = [r for k, d in enumerate(days) for r in worker_day(d, work=WORK if k < 15 else NEW_WORK)]
    result = detect_routine(rows, AS_OF, WEEKDAY)

    (old,) = stays_of(result, 12)
    assert old.points[0].lng == pytest.approx(WORK[0]) and old.occurrences == 15
    (new,) = [c for c in result.candidates if c.kind == PointKind.STAY and c.hour_start == 12]
    assert new.points[0].lng == pytest.approx(NEW_WORK[0]) and (new.occurrences, new.observed_days) == (5, 20)


# --- trips -------------------------------------------------------------------

def test_departure_jitter_across_an_hour_boundary_gives_one_routine_trip():
    departures = ["07:46", "08:12", "07:50", "08:15", "07:55", "08:05", "07:48", "08:10"]
    rows = [r for d, dep in zip(days_of(WEEKDAY, 8), departures) for r in worker_day(d, depart=dep)]
    result = detect_routine(rows, AS_OF, WEEKDAY)

    morning = [t for t in trips_of(result) if t.departure < time(12)]
    assert len(morning) == 1
    assert (morning[0].occurrences, morning[0].observed_days) == (8, 8)
    assert time(7, 55) <= morning[0].departure <= time(8, 5)


def test_a_gap_point_splits_the_trip_and_is_left_out():
    d = AS_OF - timedelta(days=1)
    rows = stay(d, "00:00", "08:00", HOME, io_cfg.HOME)
    rows += trip(d, "08:00", [(HOME, PARK, io_cfg.OUTDOOR, 20)])
    rows += point_rows(datetime.combine(d, time(8, 20)), 130, PARK, io_cfg.OUTDOOR, PointKind.ROUTE)  # GPS gap
    rows += trip(d, "10:30", [(PARK, WORK, io_cfg.VEHICLE, 20)])
    rows += stay(d, "10:50", "24:00", WORK)

    points = build_points(parse_rows(rows)[0])
    trips = build_trips(points)
    assert [(t.departure.time(), t.minutes) for t in trips] == [(time(8, 0), 20), (time(10, 30), 20)]
    assert all(p.minutes <= cfg.MAX_POINT_MINUTES for t in trips for p in t.points)
    assert detect_routine(rows, AS_OF, day_type_of(d)).gap_rows_excluded == 3  # 08:20, 09:00, 10:00


def test_a_long_mtr_point_is_part_of_one_trip():
    d = AS_OF - timedelta(days=1)
    rows = stay(d, "00:00", "08:00", HOME, io_cfg.HOME)
    rows += trip(d, "08:00", [(HOME, at(800, 0), io_cfg.OUTDOOR, 10)])
    rows += point_rows(datetime.combine(d, time(8, 10)), 25, at(800, 0), io_cfg.MTR, PointKind.ROUTE)
    rows += trip(d, "08:35", [(at(5500, 1500), WORK, io_cfg.OUTDOOR, 10)])
    rows += stay(d, "08:45", "24:00", WORK)

    trips = build_trips(build_points(parse_rows(rows)[0]))
    assert [(t.departure.time(), t.minutes) for t in trips] == [(time(8, 0), 45)]
    assert detect_routine(rows, AS_OF, day_type_of(d)).gap_rows_excluded == 0


def test_an_mtr_point_over_its_own_cap_is_a_gap():
    d = AS_OF - timedelta(days=1)
    rows = stay(d, "00:00", "08:00", HOME, io_cfg.HOME)
    rows += trip(d, "08:00", [(HOME, at(800, 0), io_cfg.OUTDOOR, 10)])
    rows += point_rows(datetime.combine(d, time(8, 10)), cfg.MAX_MTR_POINT_MINUTES + 5, at(800, 0), io_cfg.MTR,
                       PointKind.ROUTE)
    rows += trip(d, "09:45", [(at(5500, 1500), WORK, io_cfg.OUTDOOR, 10)])
    rows += stay(d, "09:55", "24:00", WORK)

    trips = build_trips(build_points(parse_rows(rows)[0]))
    assert [t.departure.time() for t in trips] == [time(8, 0), time(9, 45)]
    assert detect_routine(rows, AS_OF, day_type_of(d)).gap_rows_excluded == 2  # 08:10, 09:00


def test_a_trip_over_the_cap_is_left_out():
    d = AS_OF - timedelta(days=1)
    rows = stay(d, "00:00", "08:00", HOME, io_cfg.HOME)
    rows += trip(d, "08:00", [(HOME, PARK, io_cfg.OUTDOOR, cfg.MAX_TRIP_MINUTES + 10)])
    rows += stay(d, "11:10", "24:00", HOME, io_cfg.HOME)
    assert detect_routine(rows, AS_OF, day_type_of(d)).trips_too_long == 1


def test_rows_without_kind_are_skipped_and_counted():
    d = AS_OF - timedelta(days=1)
    rows = stay(d, "00:00", "24:00", HOME, io_cfg.HOME)
    old = [{**r, "kind": None} for r in rows[:3]]
    result = detect_routine(rows[3:] + old, AS_OF, day_type_of(d))
    assert result.rows_skipped_no_kind == 3


def test_a_night_stay_split_into_hour_rows_is_one_place():
    d = AS_OF - timedelta(days=1)
    points = build_points(parse_rows(stay(d, "00:00", "08:00", HOME, io_cfg.HOME))[0])
    assert len(points) == 1 and points[0].minutes == pytest.approx(480)


# --- endpoint ----------------------------------------------------------------

def test_get_routine_endpoint():
    from app.db.connection import init_db
    from app.main import create_app

    init_db()
    days = days_of(WEEKDAY, 10)
    rows = [{**r, "pid": "p1", "io_source": "inferred", "reason": None, "heading_deg": None, "compass": None,
             "api_result_json": None}
            for d in days for r in worker_day(d)]
    exposure_repository.upsert_hourly(rows)

    with TestClient(create_app()) as client:
        body = client.get("/routine/p1", params={"as_of": AS_OF.isoformat(), "day_type": "weekday"}).json()
        default = client.get("/routine/p1", params={"as_of": AS_OF.isoformat()}).json()

    assert body["status"] == "ready" and body["progress"] == {"observed_days": 10, "days_needed": 6}
    assert default["day_type"] == "weekday"  # AS_OF is a Monday
    morning = [i for i in body["items"] if i["kind"] == "route" and i["hour_start"] == "08"]
    assert morning[0]["departure"] == "08:00" and morning[0]["arrival"] == "08:40"
    work = [i for i in body["items"] if i["kind"] == "stay" and i["hour_start"] == "10"]
    assert work[0]["io"] == io_cfg.OTHER_INDOOR and work[0]["usual_minutes"] == 60
    assert body["excluded"] == {"rows_without_kind": 0, "gap_rows": 0, "trips_too_long": 0}
