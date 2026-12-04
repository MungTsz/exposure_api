"""
Tomorrow's outlook (app/outlook): for each routine item of the target
day's type, expected exposure from the forecast against the person's own
usual exposure for that item.

What we verified about expo_calx with future times (our own test,
scripts/test_expo_calx_future.py and its report, Dec 2026):
- It accepts a future `t` and follows the forecast: values for the same
  future hour change as the forecast is revised.
- It also returns ordinary values far beyond the 48 h forecast range, with
  no error, so it gives no signal there: we must refuse any t more than
  FORECAST_MAX_LEAD_HOURS ahead ourselves.
- Values 47 h ahead were off by 22-48 % from what the same hour scored
  later, so only hours up to OUTLOOK_MAX_LEAD_HOURS ahead are computed;
  later ones are "too_far".
- Past hours are recomputed later (changed by 4-9 %), so the usual uses
  only rows older than SETTLED_AFTER_HOURS.
- Its io coefficient differs by place and io but is stable over time at one
  place, so an item is only ever compared with its own past, never with
  another place.
- Home and School rows came back identical: do not rely on School
  differing from Home.

The backend never applies age or health: the app does that.
"""

# --- Target day ---
DEFAULT_DAYS_AHEAD = 1          # GET /outlook without ?date=: tomorrow (HK)

# --- Lead time (hours from the job's run to a row's t) ---
FORECAST_MAX_LEAD_HOURS = 48   # hard limit: a row with t further ahead is never sent
OUTLOOK_MAX_LEAD_HOURS = 36    # items starting later are "too_far"

# --- Usual ---
# Rows ending more recently than this are not settled (expo_calx may still
# recompute them) and are left out of the usual.
SETTLED_AFTER_HOURS = 24
# Percentiles reported as the usual (linear interpolation between occurrences).
USUAL_PERCENTILES = (25, 50, 75)

# --- Levels ---
# usual: expected <= p75; higher: > p75; much_higher: > p75 * MUCH_HIGHER_FACTOR.
MUCH_HIGHER_FACTOR = 1.5

# --- Cache and background job ---
OUTLOOK_CACHE_HOURS = 3              # a result newer than this is returned as is
OUTLOOK_ERROR_RETRY_MINUTES = 10     # an error result is returned until then, then retried
OUTLOOK_JOB_TIMEOUT_MINUTES = 15     # a "computing" job older than this is taken as dead and restarted
