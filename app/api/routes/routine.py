"""GET /routine/{pid}: the pid's usual places and trips for one day type."""

from datetime import date
from typing import Optional

from fastapi import APIRouter, Query

from app.api.schemas import RoutineOut
from app.config.constants import DayType
from app.routine.day_types import day_type_of
from app.services import routine_service

router = APIRouter(tags=["routine"])


@router.get("/routine/{pid}", response_model=RoutineOut)
def get_routine(
    pid: str,
    as_of: Optional[date] = Query(None, description="HK date, YYYY-MM-DD; the 28 days before it are used. Default: today (HK)"),
    day_type: Optional[DayType] = Query(None, description="weekday | weekend. Default: the day type of as_of"),
) -> RoutineOut:
    """Stays are per HK clock hour, trips (the whole way between two stays)
    per usual departure time. `candidates` failed only on occurrences or
    frequency: they show what is not routine yet, and why."""
    as_of = as_of or routine_service.hk_today()
    result = routine_service.get_routine(pid, as_of, day_type or day_type_of(as_of))
    return RoutineOut.of(pid, result)
