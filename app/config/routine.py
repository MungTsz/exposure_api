"""
Routine detection (app/routine): which stay or trip a person usually has
at each time of a weekday or a weekend day. Every threshold is here; the
day types and statuses themselves are in constants.py (DayType,
RoutineStatus).

Units: minutes, metres, days (HK local dates).
"""

from datetime import date
from typing import Dict

from app.config.constants import DayType

# --- Day types ---
# Weekday = Monday-Friday that is not a public holiday; weekend = Saturday,
# Sunday and every HK general holiday. Source: GovHK "General holidays for
# 2026" and "... for 2027" (https://www.gov.hk/en/about/abouthk/holiday/2026.htm,
# .../2027.htm), read 2026-12-03. Holidays falling on a Sunday are left
# out (Sunday is a weekend day anyway). Add each new year's list here
# before the year starts.
PUBLIC_HOLIDAYS: Dict[date, str] = {
    date(2026, 1, 1): "The first day of January",
    date(2026, 2, 17): "Lunar New Year's Day",
    date(2026, 2, 18): "The second day of Lunar New Year",
    date(2026, 2, 19): "The third day of Lunar New Year",
    date(2026, 4, 3): "Good Friday",
    date(2026, 4, 4): "The day following Good Friday",
    date(2026, 4, 6): "The day following Ching Ming Festival",
    date(2026, 4, 7): "The day following Easter Monday",
    date(2026, 5, 1): "Labour Day",
    date(2026, 5, 25): "The day following the Birthday of the Buddha",
    date(2026, 6, 19): "Tuen Ng Festival",
    date(2026, 7, 1): "Hong Kong Special Administrative Region Establishment Day",
    date(2026, 9, 26): "The day following the Chinese Mid-Autumn Festival",
    date(2026, 10, 1): "National Day",
    date(2026, 10, 19): "The day following Chung Yeung Festival",
    date(2026, 12, 25): "Christmas Day",
    date(2026, 12, 26): "The first weekday after Christmas Day",
    date(2027, 1, 1): "The first day of January",
    date(2027, 2, 6): "Lunar New Year's Day",
    date(2027, 2, 8): "The third day of Lunar New Year",
    date(2027, 2, 9): "The fourth day of Lunar New Year",
    date(2027, 3, 26): "Good Friday",
    date(2027, 3, 27): "The day following Good Friday",
    date(2027, 3, 29): "Easter Monday",
    date(2027, 4, 5): "Ching Ming Festival",
    date(2027, 5, 1): "Labour Day",
    date(2027, 5, 13): "The Birthday of the Buddha",
    date(2027, 6, 9): "Tuen Ng Festival",
    date(2027, 7, 1): "Hong Kong Special Administrative Region Establishment Day",
    date(2027, 9, 16): "The day following the Chinese Mid-Autumn Festival",
    date(2027, 10, 1): "National Day",
    date(2027, 10, 8): "Chung Yeung Festival",
    date(2027, 12, 25): "Christmas Day",
    date(2027, 12, 27): "The first weekday after Christmas Day",
}

# --- Lookback ---
# Routine is learnt from the days [as_of - LOOKBACK_DAYS, as_of - 1]; the
# as_of day itself is not used (it is usually still in progress).
LOOKBACK_DAYS = 28
# Rows are read from this many days before the lookback too, so a point
# that started then (a night stay from the evening before) keeps its full
# duration.
ROWS_MARGIN_DAYS = 1

# --- Rows left out ---
# A route point holding more than this is a GPS gap, not a real place on
# the way (real data: one Outdoor route point holding 2+ hours at one
# spot). It is left out of routine and usual exposure, and a trip is split
# there. Stays hold hours by design and are not checked. Two points more
# than this apart in time (no rows in between) also split a trip.
MAX_POINT_MINUTES = 15
# MTR route points have their own limit: underground there is no GPS, so a
# 25-min ride is one MTR point holding 25 min. Above this it is a gap too.
MAX_MTR_POINT_MINUTES = 90

# --- Stays (per HK clock hour) ---
# A stay point at least this long is a place; shorter stays (short stops,
# MTR interchanges) are part of the trip around them. Same as the indoor
# cutoff of the decision tree (io_types.INDOOR_MIN_S).
TRIP_MIN_STAY_MINUTES = 20
# A place occurs in an hour if its rows in that hour add up to this much.
STAY_MIN_MINUTES_IN_HOUR = 15
# Two stays are the same place if their positions are this close.
SAME_STAY_MAX_M = 150
# The road named next to a routine stay (`place_text`), if one is this close.
PLACE_TEXT_ROAD_MAX_M = 100

# --- Trips (the whole way between two stays) ---
# Trips are not bucketed by clock hour: a 08:10 +/- 15 min commute would be
# split between 07 and 08. Two trips are the same if their departures (time
# of day) are this close ...
TRIP_DEPARTURE_TOLERANCE_MINUTES = 45
# ... and their routes match both ways: at least SAME_ROUTE_MIN_SHARE of
# each trip's points within SAME_ROUTE_MAX_M of the other's line.
SAME_ROUTE_MAX_M = 100
SAME_ROUTE_MIN_SHARE = 0.8
# A trip longer than this (door to door) is not a trip but a day out
# (wandering, a hike): it is left out of routine and outlook.
MAX_TRIP_MINUTES = 180

# --- Routine ---
# An item (a stay in an hour, or a trip) is routine if, over the lookback,
# the hour / the departure window was observed (had any row) on at least
# MIN_OBSERVED_DAYS days of the day type, the item occurred on at least
# MIN_OCCURRENCES of them, and on at least MIN_FREQUENCY of the observed
# days. An hour without rows is unobserved: it never counts against an item.
MIN_OBSERVED_DAYS: Dict[DayType, int] = {DayType.WEEKDAY: 6, DayType.WEEKEND: 4}
MIN_OCCURRENCES: Dict[DayType, int] = {DayType.WEEKDAY: 4, DayType.WEEKEND: 3}
MIN_FREQUENCY = 0.6
# An item that failed only on occurrences or frequency is listed as a
# candidate (never used by the outlook) if it occurred at least this often,
# so a place seen once does not show up.
CANDIDATE_MIN_OCCURRENCES = 2

# --- Status ---
# "stale" if fewer than STALE_MIN_OBSERVED_DAYS days of the day type had
# any row in the STALE_WINDOW_DAYS days before as_of. A week holds only two
# weekend days, so a person with data on Saturdays only is always stale for
# weekends at 2.
STALE_WINDOW_DAYS = 7
STALE_MIN_OBSERVED_DAYS: Dict[DayType, int] = {DayType.WEEKDAY: 2, DayType.WEEKEND: 2}
