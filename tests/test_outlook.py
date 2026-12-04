"""Tomorrow's outlook (app/outlook, outlook_service, GET /outlook) with
expo_calx mocked. Rows are built like tests/test_routine.py."""

from dataclasses import replace
from datetime import date, datetime, time, timedelta

import pytest
from fastapi.testclient import TestClient

from app.clients import praise_client
from app.config import io_types as io_cfg
from app.config import outlook as cfg
from app.config.constants import HK_TIME_FORMAT, DayType, OutlookLevel, OutlookStatus, PointKind, UnavailableReason
from app.db import exposure_repository
from app.db.connection import init_db
from app.outlook.compute import LeadTooLong, finish, level_of, plan, request_rows, summary
from app.routine.detect import detect_routine
from app.services import outlook_service
from tests.test_routine import AS_OF, HOME, PARK, WORK, days_of, stay, trip, worker_day

NOW = datetime.combine(AS_OF, time(20, 0))   # Monday 20:00 HK
TOMORROW = AS_OF + timedelta(days=1)


def routine_items(rows, day_type=DayType.WEEKDAY, as_of=AS_OF):
    return detect_routine(rows, as_of, day_type).items


def weekday_rows(n=20):
    return [r for d in days_of(DayType.WEEKDAY, n) for r in worker_day(d)]


def fake_expo(value_of):
    """A calculate_exposure stand-in: value_of(row) -> value (None = -9)."""
    def fake(rows):
        return [praise_client.ExposureResult(t=r[0], pid=r[1], value=value_of(r), raw=None) for r in rows]
    return fake


def entry_at(entries, hour=None, departure=None):
    (e,) = [e for e in entries
            if (hour is not None and e.item.kind == PointKind.STAY and e.item.hour_start == hour)
            or (departure is not None and e.item.departure == departure)]
    return e


# --- levels ------------------------------------------------------------------

def test_levels_at_the_boundaries():
    p75 = 2.0
    assert level_of(p75, p75) == OutlookLevel.USUAL
    assert level_of(p75 + 1e-9, p75) == OutlookLevel.HIGHER
    assert level_of(p75 * cfg.MUCH_HIGHER_FACTOR, p75) == OutlookLevel.HIGHER
    assert level_of(p75 * cfg.MUCH_HIGHER_FACTOR + 1e-9, p75) == OutlookLevel.MUCH_HIGHER


# --- lead time ---------------------------------------------------------------

def test_too_far_is_marked_and_nothing_beyond_the_forecast_is_requested():
    day_after = TOMORROW + timedelta(days=1)  # Wednesday: 28 h (00:00) to 52 h (24:00) ahead
    entries = plan(routine_items(weekday_rows()), day_after, NOW)
    rows = request_rows("p1", entries, NOW)

    max_lead = timedelta(hours=cfg.OUTLOOK_MAX_LEAD_HOURS)
    assert rows and all(datetime.strptime(r[0], HK_TIME_FORMAT) - NOW <= max_lead for r in rows)
    assert entry_at(entries, hour=7).reason is None                                # 35 h ahead
    assert entry_at(entries, hour=9).reason == UnavailableReason.TOO_FAR           # 37 h ahead
    assert entry_at(entries, departure=time(17, 30)).reason == UnavailableReason.TOO_FAR

    beyond = [replace(e, reason=None) for e in entries if e.reason == UnavailableReason.TOO_FAR]
    assert any(e.start - NOW > timedelta(hours=cfg.FORECAST_MAX_LEAD_HOURS) for e in beyond)
    with pytest.raises(LeadTooLong):
        request_rows("p1", beyond, NOW)


def test_too_far_entries_stay_unavailable_after_finish():
    entries = plan(routine_items(weekday_rows()), TOMORROW + timedelta(days=1), NOW)
    rows = request_rows("p1", entries, NOW)
    done = finish(entries, [1.0] * len(rows))
    far = [e for e in done if e.reason == UnavailableReason.TOO_FAR]
    assert far and all(e.level == OutlookLevel.UNAVAILABLE and e.expected is None for e in far)


# --- usual -------------------------------------------------------------------

def test_unsettled_rows_are_left_out_of_the_usual():
    tuesday = AS_OF + timedelta(days=1)
    now = datetime.combine(tuesday, time(20))
    days = days_of(DayType.WEEKDAY, 20, before=tuesday)
    rows = []
    for d in days:
        value = 100.0 if d == days[-1] else 1.0   # Monday, the day before `now`, is partly unsettled
        rows += [{**r, "exposure_value": value} for r in worker_day(d)]
    entries = plan(routine_items(rows, as_of=tuesday), tuesday + timedelta(days=1), now)

    late = entry_at(entries, hour=21)            # yesterday 21:00-22:00 ended < 24 h before NOW
    assert late.usual.occurrences == 19 and late.usual.p75 == pytest.approx(1.0)
    early = entry_at(entries, hour=10)           # yesterday 10:00-11:00 is settled
    assert early.usual.occurrences == 20


def test_no_settled_usual_is_unavailable_and_not_requested():
    rows = weekday_rows()
    rows = [{**r, "exposure_value": None} for r in rows]  # e.g. every row failed at ingest
    entries = plan(routine_items(rows), TOMORROW, NOW)
    assert {e.reason for e in entries} == {UnavailableReason.NO_USUAL}
    assert request_rows("p1", entries, NOW) == []


# --- expo_calx results -------------------------------------------------------

def test_a_minus_9_row_makes_only_its_item_unavailable():
    entries = plan(routine_items(weekday_rows()), TOMORROW, NOW)
    rows = request_rows("p1", entries, NOW)
    ten = datetime.combine(TOMORROW, time(10)).strftime(HK_TIME_FORMAT)
    values = [None if r[0] == ten else 0.5 for r in rows]
    done = finish(entries, values)

    failed = entry_at(done, hour=10)
    assert (failed.level, failed.reason, failed.expected) == (OutlookLevel.UNAVAILABLE, UnavailableReason.FAILED, None)
    assert entry_at(done, hour=11).level == OutlookLevel.USUAL
    counts, highest = summary(done)
    assert counts[OutlookLevel.UNAVAILABLE] == 1 and highest == OutlookLevel.USUAL


def test_a_trip_is_compared_as_a_whole_and_a_stay_per_hour():
    """The 07:50 commute crosses 08:00: one entry for the whole trip (its
    slices in both hours summed) against past whole trips; the work stay
    is one entry per hour."""
    rows = [r for d in days_of(DayType.WEEKDAY, 20) for r in worker_day(d, depart="07:50")]
    entries = plan(routine_items(rows), TOMORROW, NOW)
    morning = entry_at(entries, departure=time(7, 50))
    assert {s.hour_start_hk.hour for s in morning.slices} == {7, 8}
    assert morning.usual.p75 == pytest.approx(sum(1.0 for _ in morning.slices))  # 8 route points x 1.0

    sent = request_rows("p1", entries, NOW)
    done = finish(entries, [2.0] * len(sent))
    morning = entry_at(done, departure=time(7, 50))
    assert morning.expected == pytest.approx(2.0 * len(morning.slices))
    assert morning.level == OutlookLevel.MUCH_HIGHER          # 16 > 8 * 1.5
    work = entry_at(done, hour=9)
    assert len(work.slices) == 1 and work.expected == pytest.approx(2.0)
    assert work.level == OutlookLevel.MUCH_HIGHER             # 2.0 > 1.0 * 1.5
    assert sum(len(e.slices) for e in done if e.reason is None) == len(sent)


# --- service and endpoint ----------------------------------------------------

def store(rows, pid="p1"):
    init_db()
    exposure_repository.upsert_hourly([
        {**r, "pid": pid, "io_source": "inferred", "reason": None, "heading_deg": None, "compass": None,
         "api_result_json": None}
        for r in rows
    ])


def test_friday_evening_asks_for_the_saturday_weekend_routine(monkeypatch):
    friday = date(2026, 11, 27)
    weekend_rows = []
    for d in days_of(DayType.WEEKEND, 8, before=friday):
        weekend_rows += stay(d, "00:00", "10:00", HOME, io_cfg.HOME)
        weekend_rows += trip(d, "10:00", [(HOME, PARK, io_cfg.OUTDOOR, 30)])
        weekend_rows += stay(d, "10:30", "24:00", PARK)
    store([r for d in days_of(DayType.WEEKDAY, 15, before=friday) for r in worker_day(d)] + weekend_rows)
    sent = []
    monkeypatch.setattr(praise_client, "calculate_exposure", fake_expo(lambda r: sent.append(r) or 1.0))

    out = outlook_service.compute("p1", friday + timedelta(days=1), datetime.combine(friday, time(20)))

    assert (out.day_type, out.status, out.as_of) == (DayType.WEEKEND, OutlookStatus.READY, friday)
    trips = [i for i in out.items if i.kind == PointKind.ROUTE]
    assert [t.departure for t in trips] == ["10:00"]
    assert not any(abs(p.lng - WORK[0]) < 1e-6 for i in out.items for p in i.points)
    assert sent


def test_learning_makes_no_expo_calx_call(monkeypatch):
    store(weekday_rows(3))

    def fail(rows):
        raise AssertionError("expo_calx must not be called")

    monkeypatch.setattr(praise_client, "calculate_exposure", fail)
    out = outlook_service.compute("p1", TOMORROW, NOW)
    assert (out.status, out.items) == (OutlookStatus.LEARNING, [])


@pytest.fixture
def client(monkeypatch):
    from app.main import create_app

    monkeypatch.setattr(outlook_service, "hk_now", lambda: NOW)
    with TestClient(create_app()) as c:
        yield c


def test_get_outlook_computes_in_the_background_then_returns_the_cache(client, monkeypatch):
    store(weekday_rows())
    calls = []
    monkeypatch.setattr(praise_client, "calculate_exposure",
                        fake_expo(lambda r: calls.append(r) or 0.5))

    first = client.get("/outlook/p1").json()       # no ?date=: tomorrow
    assert (first["status"], first["date"], first["items"]) == ("computing", TOMORROW.isoformat(), [])
    second = client.get("/outlook/p1").json()      # the background job ran after the first response
    assert second["status"] == "ready" and second["computed_at"]
    assert second["summary"]["counts"]["usual"] == len(second["items"])
    stay_item = next(i for i in second["items"] if i["kind"] == "stay" and i["hour"] == "10")
    assert stay_item["unit_note"] == "expo_calx exposure value"
    assert stay_item["usual"] == {"occurrences": 20, "p25": 1.0, "p50": 1.0, "p75": 1.0}
    n_calls = len(calls)
    assert client.get("/outlook/p1").json()["computed_at"] == second["computed_at"]
    assert len(calls) == n_calls                   # served from the cache


def test_get_outlook_stores_an_expo_calx_failure_as_error(client, monkeypatch):
    store(weekday_rows())

    def boom(rows):
        raise praise_client.PraiseApiError("expo_calx down")

    monkeypatch.setattr(praise_client, "calculate_exposure", boom)
    client.get("/outlook/p1")
    out = client.get("/outlook/p1").json()
    assert (out["status"], out["error_detail"]) == ("error", "expo_calx down")


def test_get_outlook_rejects_a_date_out_of_range(client):
    too_far = AS_OF + timedelta(days=cfg.FORECAST_MAX_LEAD_HOURS // 24 + 1)
    assert client.get("/outlook/p1", params={"date": too_far.isoformat()}).status_code == 422
    assert client.get("/outlook/p1", params={"date": (AS_OF - timedelta(days=1)).isoformat()}).status_code == 422
