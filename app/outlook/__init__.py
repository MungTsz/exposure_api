"""
Tomorrow's outlook: pure functions, no I/O, no clock (the caller passes
`now`). For each routine item of the target day's type:

- usual    = p25 / p50 / p75 of the item's past occurrences' exposure
             (settled rows only): a stay per HK clock hour, a trip as a whole;
- expected = the item replayed on the target date (stay: its median point
             for its usual minutes in that hour; trip: its latest points at
             the usual departure, each with its usual share of the trip's
             time), split by hour and sent through to_request_rows like an
             upload, summed;
- level    = expected against the item's own p75.

  compute.py  plan -> request_rows -> (caller calls expo_calx) -> finish -> summary

Thresholds and the verified facts about expo_calx: app/config/outlook.py.
"""
