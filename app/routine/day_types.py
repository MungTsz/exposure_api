"""Weekday or weekend (config/routine.py PUBLIC_HOLIDAYS count as weekend)."""

from datetime import date

from app.config import routine as cfg
from app.config.constants import DayType

SATURDAY = 5  # date.weekday()


def day_type_of(day: date) -> DayType:
    if day.weekday() >= SATURDAY or day in cfg.PUBLIC_HOLIDAYS:
        return DayType.WEEKEND
    return DayType.WEEKDAY
