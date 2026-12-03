"""
Routine detection: pure functions, no I/O, no clock. Input is a pid's
hourly_exposure rows (as dicts) and an `as_of` date; output says which
place (stay, per HK clock hour) or trip (the whole way between two stays,
by departure time) the person usually has on a weekday or a weekend day.

  rows.py      DB rows -> Row, rebuilt points (an hourly-split point is
               joined again), GPS-gap route points flagged
  trips.py     points -> trips between stays; two-way route match
  detect.py    detect_routine(rows, as_of, day_type) -> RoutineResult
  day_types.py weekday / weekend (HK public holidays count as weekend)

Thresholds: app/config/routine.py.
"""
