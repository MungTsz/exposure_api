"""
GET /outlook/{pid}: cached outlook, or a background job computing it.

expo_calx takes ~20-30 s per call, so the request never waits for it: a
result newer than OUTLOOK_CACHE_HOURS is returned as is; otherwise the
request marks the pid's outlook "computing", returns that, and the route
queues run_job (like an ingest batch). run_job never raises: a failure is
stored as status "error" (secrets redacted) and retried by a request after
OUTLOOK_ERROR_RETRY_MINUTES.

The routine is asked for the TARGET date's day type (Friday evening
computing Saturday uses the weekend routine), learnt up to today (HK).
"""

import logging
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Tuple

from app.api.schemas import OutlookItemOut, OutlookOut, OutlookSummary
from app.clients import praise_client
from app.config import outlook as cfg
from app.config.constants import HK_OFFSET, OutlookStatus, RoutineStatus
from app.db import outlook_repository
from app.outlook.compute import finish, plan, request_rows, summary
from app.routine.day_types import day_type_of
from app.services import routine_service

logger = logging.getLogger(__name__)
HOURS_PER_DAY = 24

# Check-and-start is atomic within the process, so two requests at once
# start one job.
_start_lock = threading.Lock()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def hk_now() -> datetime:
    """HK local wall-clock time, naive."""
    return (now_utc() + HK_OFFSET).replace(tzinfo=None)


def target_range(today: date) -> Tuple[date, date]:
    """Target days worth asking for: today up to the forecast's last day."""
    return today, today + timedelta(days=cfg.FORECAST_MAX_LEAD_HOURS // HOURS_PER_DAY)


def default_target(today: date) -> date:
    return today + timedelta(days=cfg.DEFAULT_DAYS_AHEAD)


def _computing(pid: str, target: date) -> OutlookOut:
    return OutlookOut(pid=pid, date=target, day_type=day_type_of(target), status=OutlookStatus.COMPUTING)


def cached_or_start(pid: str, target: date) -> Tuple[OutlookOut, bool]:
    """(response, whether the caller must queue run_job)."""
    now = now_utc()
    with _start_lock:
        row = outlook_repository.get(pid, target)
        if row is not None:
            if row["status"] == OutlookStatus.COMPUTING.value:
                started = datetime.fromisoformat(row["started_at"])
                if now - started < timedelta(minutes=cfg.OUTLOOK_JOB_TIMEOUT_MINUTES):
                    return _computing(pid, target), False
            else:
                fresh = (timedelta(minutes=cfg.OUTLOOK_ERROR_RETRY_MINUTES)
                         if row["status"] == OutlookStatus.ERROR.value else timedelta(hours=cfg.OUTLOOK_CACHE_HOURS))
                if now - datetime.fromisoformat(row["computed_at"]) < fresh:
                    return OutlookOut.model_validate_json(row["result_json"]), False
        outlook_repository.start_job(pid, target, now)
    return _computing(pid, target), True


def compute(pid: str, target: date, now_hk: datetime) -> OutlookOut:
    """The outlook for `target` as of `now_hk` (HK local, naive). Calls
    expo_calx once (in batches) for the items within reach; raises if that
    call fails."""
    day_type = day_type_of(target)
    routine = routine_service.get_routine(pid, now_hk.date(), day_type)
    base = dict(pid=pid, date=target, day_type=day_type, as_of=now_hk.date())
    if routine.status != RoutineStatus.READY:
        return OutlookOut(**base, status=OutlookStatus(routine.status.value))

    entries = plan(routine.items, target, now_hk)
    rows = request_rows(pid, entries, now_hk)
    results = praise_client.calculate_exposure(rows) if rows else []
    if len(results) != len(rows):
        raise praise_client.PraiseApiError("expo_calx returned a different row count than requested")
    entries = finish(entries, [r.value for r in results])
    counts, highest = summary(entries)
    logger.info("outlook pid=%s date=%s: %d items, %d expo_calx rows, %s",
                pid, target, len(entries), len(rows), {k.value: v for k, v in counts.items()})
    return OutlookOut(
        **base, status=OutlookStatus.READY,
        items=[OutlookItemOut.of_entry(e) for e in entries],
        summary=OutlookSummary(counts=counts, highest=highest),
    )


def run_job(pid: str, target: date) -> None:
    """Background job; never raises."""
    try:
        out = compute(pid, target, hk_now())
        detail = None
    except Exception as e:
        logger.exception("outlook pid=%s date=%s failed", pid, target)
        detail = praise_client.redact_secrets(str(e)) or type(e).__name__
        out = OutlookOut(pid=pid, date=target, day_type=day_type_of(target), status=OutlookStatus.ERROR,
                         error_detail=detail)
    finished = now_utc()
    out = out.model_copy(update={"computed_at": finished})
    outlook_repository.finish_job(pid, target, out.status, out.model_dump_json(), finished, detail)
