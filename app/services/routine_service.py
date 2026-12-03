"""
GET /routine/{pid}: reads the pid's rows for the lookback and runs
app/routine.detect_routine on them. The pure module never reads the clock;
`hk_today` here is the only place "today" comes from.
"""

from datetime import date, datetime, time, timedelta, timezone

from app.config import routine as cfg
from app.config.constants import HK_OFFSET, HK_TIME_FORMAT, DayType
from app.db import exposure_repository
from app.routine.detect import RoutineResult, detect_routine
from app.services import road_service


def hk_today() -> date:
    return (datetime.now(timezone.utc) + HK_OFFSET).date()


def get_routine(pid: str, as_of: date, day_type: DayType) -> RoutineResult:
    first = as_of - timedelta(days=cfg.LOOKBACK_DAYS + cfg.ROWS_MARGIN_DAYS)
    rows = exposure_repository.get_hourly_between(
        pid,
        datetime.combine(first, time()).strftime(HK_TIME_FORMAT),
        datetime.combine(as_of, time()).strftime(HK_TIME_FORMAT),
    )
    return detect_routine(rows, as_of, day_type, road_service.get_road_index())
