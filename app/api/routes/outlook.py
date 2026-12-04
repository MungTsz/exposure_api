"""GET /outlook/{pid}: tomorrow's expected exposure per routine item,
against the person's own usual for that item."""

from datetime import date
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query

from app.api.schemas import OutlookOut
from app.services import outlook_service

router = APIRouter(tags=["outlook"])


@router.get("/outlook/{pid}", response_model=OutlookOut)
def get_outlook(
    pid: str,
    background_tasks: BackgroundTasks,
    target: Optional[date] = Query(None, alias="date", description="HK day, YYYY-MM-DD. Default: tomorrow (HK)"),
) -> OutlookOut:
    """Returns the cached result if it is recent; otherwise starts a
    background job and returns status "computing" - ask again in a minute.
    Levels compare each item only with its own past; the app applies age
    and health."""
    today = outlook_service.hk_now().date()
    first, last = outlook_service.target_range(today)
    target = target or outlook_service.default_target(today)
    if not first <= target <= last:
        raise HTTPException(422, f"date must be between {first} and {last} (HK)")
    body, start = outlook_service.cached_or_start(pid, target)
    if start:
        background_tasks.add_task(outlook_service.run_job, pid, target)
    return body
