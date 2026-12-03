"""
Every value the synthetic day generator (generate_days.py) uses.

The days are built from the person's own October samples
(data/samples/1009..1012_route_history.gpx):

- **Routes** are replayed from the samples: each leg below is one or more
  time windows of a sample file, so road geometry, the phone's sampling
  (1-2 s in a vehicle, ~8 s walking) and the underground gap of every MTR
  ride are real. Each replay is shifted to the synthetic departure time,
  stretched by a random factor, lightly thinned and given a little extra
  outdoor scatter.
- **Stays** are generated at the places found in the samples, with the
  phone's stay behaviour measured there: bursts of pings a few seconds
  apart separated by long silences, and indoor jitter of ~18 m (median
  distance from the stay's median ping), ~65 m at the 90th percentile.

Times in this file are HK local; the GPX files are written in UTC.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Dict, Optional, Tuple

from app.config.io_types import HOME, MTR, OTHER_INDOOR, OUTDOOR, VEHICLE

# --- Output ---
SEED = 20261120
FIRST_DATE = date(2026, 11, 20)
LAST_DATE = date(2026, 12, 3)                       # inclusive
OUTPUT_DIR = "data/samples/synthetic"                # relative to the repo root; git-ignored
FILE_NAME_FORMAT = "%Y%m%d_synthetic.gpx"
EXPECTED_ROUTINE_FILE = "expected_routine.json"
GPX_CREATOR = "exposure-api synthetic day generator"
GPX_NAMESPACE = "http://www.topografix.com/GPX/1/1"
GPX_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"               # same as the samples: UTC, whole seconds

# --- Day types ---
# Hong Kong general holidays inside FIRST_DATE..LAST_DATE. There are none:
# no HK general holiday falls between late October (Chung Yeung) and
# Christmas.
PUBLIC_HOLIDAYS: Tuple[date, ...] = ()
WEEKDAY, WEEKEND = "weekday", "weekend"

# --- Source samples ---
SAMPLES_DIR = "data/samples"
SAMPLE_FILES = {
    "1009": "1009_route_history.gpx",
    "1010": "1010_route_history.gpx",
    "1011": "1011_route_history.gpx",
    "1012": "1012_route_history.gpx",
}


# --- Places (stays) ---
@dataclass(frozen=True)
class Place:
    lng: float
    lat: float
    ele_m: float   # written to <ele>, never read by the pipeline
    io: str        # what the pipeline should call a stay here (no place labels)


# Medians of the person's long stays on the sample days. Without place
# labels the workplace is Other Indoor (Office is never guessed), and home
# is Home only through the night-stay rule.
PLACES: Dict[str, Place] = {
    "home": Place(114.20571, 22.32147, 30.0, HOME),             # Kowloon Bay, every night stay
    "workplace": Place(114.26364, 22.33754, 140.0, OTHER_INDOOR),  # HKUST, 1009 / 1012 / 1013 daytime
    "dinner": Place(114.20844, 22.31992, 20.0, OTHER_INDOOR),   # restaurant near home, 1009 18:28, 1011 08:27
    "mall": Place(114.21310, 22.32358, 20.0, OTHER_INDOOR),     # Telford Plaza, 1011 12:48, 1012 21:46
    "studio": Place(114.16606, 22.32324, 30.0, OTHER_INDOOR),   # Prince Edward, 1010 / 1011 afternoons
}

# --- Stay pings ---
# The phone logs in bursts while it stays put. Sample stays of 20 min+:
# 0.1-0.2 pings/min overnight at home (538 min / 68 pings, 580 / 48),
# 0.2-1.4 pings/min in the daytime; 50% of in-stay intervals <= 9 s,
# 10% >= 160 s, 1% >= 33 min.
NIGHT_HOURS = (0, 7)                 # [start, end) HK hours with the night ping rate
BURST_GAP_MEAN_S = 7 * 60            # daytime: mean silence between bursts (exponential)
NIGHT_BURST_GAP_MEAN_S = 35 * 60     # night: the same
BURST_SIZE_MEAN = 9                  # pings per burst (geometric), daytime
NIGHT_BURST_SIZE_MEAN = 5
BURST_DT_MEAN_S = 12                 # seconds between pings inside a burst (exponential) ...
BURST_DT_S = (1, 60)                 # ... kept within this range
# Indoor jitter (metres): each burst sits at its own offset from the place
# (the fix drifts between bursts), each ping scatters a little around it,
# and some pings are far off. Tuned so the distance from the stay's median
# matches the samples (median ~18 m, 90th percentile ~65 m).
BURST_OFFSET_SIGMA_M = 12.0
PING_JITTER_SIGMA_M = 5.0
OUTLIER_PROB = 0.20
OUTLIER_SIGMA_M = 50.0
# Every day file starts and ends with a ping this close to HK midnight, so
# each hour of the day is observed (the phone exported a whole day).
DAY_EDGE_MAX_S = 60

# --- Route replay ---
ROUTE_EXTRA_SIGMA_M = 3.0            # outdoor scatter added on top of the sample's own
ROUTE_DROP_PROB = 0.10               # drop a ping ...
ROUTE_DROP_MAX_DT_S = 3              # ... only when both its intervals are this short (keeps every gap)
ROUTE_TIME_SCALE = (0.92, 1.08)      # a leg takes this factor of the sample's time (uniform)
DEPARTURE_JITTER_S = 15 * 60         # every departure moves by up to +/- this (uniform)


# --- Legs (routes between stays) ---
@dataclass(frozen=True)
class Window:
    """Pings of one sample file with HK time in [start, end), replayed in
    order (or backwards when `reverse`). `parts` are (HK start, io) of what
    the person did inside the window, read off the sample's pipeline output
    and the person's own account (tests/test_regression.py TIMELINES); each
    part lasts until the next one or the window's end."""

    sample: str
    start: str                       # "YYYY-MM-DD HH:MM:SS" HK
    end: str
    parts: Tuple[Tuple[str, str], ...]
    reverse: bool = False


@dataclass(frozen=True)
class Leg:
    description: str
    windows: Tuple[Window, ...]


LEGS: Dict[str, Leg] = {
    "am_commute": Leg(
        "home -> shuttle bus -> Kowloon Bay -> MTR -> Diamond Hill -> bus -> HKUST",
        (Window("1012", "2026-10-13 07:59:00", "2026-10-13 08:46:30", (
            ("2026-10-13 07:59:00", OUTDOOR), ("2026-10-13 08:00:00", VEHICLE),
            ("2026-10-13 08:06:00", OUTDOOR), ("2026-10-13 08:16:00", MTR),
            ("2026-10-13 08:21:00", OUTDOOR), ("2026-10-13 08:25:00", VEHICLE),
            ("2026-10-13 08:39:00", OUTDOOR),
        )),),
    ),
    # The different morning route: walk to Kowloon Bay station instead of
    # the shuttle bus, then the usual MTR and bus.
    "am_commute_walk": Leg(
        "home -> walk -> Kowloon Bay -> MTR -> Diamond Hill -> bus -> HKUST",
        (
            Window("1009", "2026-10-09 22:39:00", "2026-10-09 23:00:30", (
                ("2026-10-09 22:39:00", OUTDOOR),
            )),
            Window("1012", "2026-10-13 08:16:00", "2026-10-13 08:46:30", (
                ("2026-10-13 08:16:00", MTR), ("2026-10-13 08:21:00", OUTDOOR),
                ("2026-10-13 08:25:00", VEHICLE), ("2026-10-13 08:39:00", OUTDOOR),
            )),
        ),
    ),
    "pm_commute": Leg(
        "HKUST -> bus -> Diamond Hill -> MTR -> Kowloon Bay -> walk -> dinner",
        (Window("1009", "2026-10-09 17:37:00", "2026-10-09 18:28:30", (
            ("2026-10-09 17:37:00", VEHICLE), ("2026-10-09 17:58:00", OUTDOOR),
            ("2026-10-09 18:04:00", MTR), ("2026-10-09 18:10:00", OUTDOOR),
        )),),
    ),
    "dinner_to_home": Leg(
        "walk dinner -> home",
        (Window("1009", "2026-10-09 19:43:00", "2026-10-09 19:48:30", (
            ("2026-10-09 19:43:00", OUTDOOR),
        )),),
    ),
    "home_to_dinner": Leg(
        "walk home -> dinner",
        (Window("1009", "2026-10-09 19:43:00", "2026-10-09 19:48:30", (
            ("2026-10-09 19:43:00", OUTDOOR),
        ), reverse=True),),
    ),
    "home_to_studio": Leg(
        "home -> walk -> Kowloon Bay -> MTR -> Prince Edward -> studio",
        (Window("1009", "2026-10-09 22:39:00", "2026-10-09 23:20:30", (
            ("2026-10-09 22:39:00", OUTDOOR), ("2026-10-09 23:00:30", MTR),
            ("2026-10-09 23:08:30", OUTDOOR),
        )),),
    ),
    "studio_to_home": Leg(
        "studio -> walk -> bus -> home",
        (Window("1010", "2026-10-10 23:01:00", "2026-10-10 23:15:30", (
            ("2026-10-10 23:01:00", OUTDOOR), ("2026-10-10 23:06:00", VEHICLE),
        )),),
    ),
    "home_to_mall": Leg(
        "walk home -> Telford Plaza",
        (Window("1011", "2026-10-11 12:34:00", "2026-10-11 12:48:30", (
            ("2026-10-11 12:34:00", OUTDOOR),
        )),),
    ),
    "mall_to_home": Leg(
        "walk Telford Plaza -> home",
        (Window("1011", "2026-10-11 12:34:00", "2026-10-11 12:48:30", (
            ("2026-10-11 12:34:00", OUTDOOR),
        ), reverse=True),),
    ),
}


# --- Day templates ---
@dataclass(frozen=True)
class Step:
    """Stay at `place` until `depart` (HK "HH:MM"), then take `leg` to the
    next step's place. The last step has neither and lasts until midnight."""

    place: str
    depart: Optional[str] = None
    leg: Optional[str] = None


TEMPLATES: Dict[str, Tuple[Step, ...]] = {
    # From the weekday samples (Fri 1009 evening, Tue 1013 morning).
    "weekday": (
        Step("home", "08:00", "am_commute"),
        Step("workplace", "17:35", "pm_commute"),
        Step("dinner", "19:40", "dinner_to_home"),
        Step("home"),
    ),
    # Home, plus one outing that repeats on both Saturdays (the studio, as
    # on Sat 1010).
    "saturday": (
        Step("home", "13:15", "home_to_studio"),
        Step("studio", "20:45", "studio_to_home"),
        Step("home"),
    ),
    # Sundays: mostly home, different short outings.
    "sunday_mall": (
        Step("home", "11:00", "home_to_mall"),
        Step("mall", "12:45", "mall_to_home"),
        Step("home"),
    ),
    "sunday_brunch_mall": (
        Step("home", "10:15", "home_to_dinner"),
        Step("dinner", "11:20", "dinner_to_home"),
        Step("home", "16:00", "home_to_mall"),
        Step("mall", "17:10", "mall_to_home"),
        Step("home"),
    ),
}

# Template of each weekday (Monday = 0). Sundays take SUNDAY_TEMPLATES in
# turn, one per Sunday in date order.
WEEKDAY_TEMPLATE = "weekday"
SATURDAY_TEMPLATE = "saturday"
SUNDAY_TEMPLATES = ("sunday_mall", "sunday_brunch_mall")
# Public holidays (none in range) would use the Sunday templates too.


# --- One-off variants on weekdays ---
@dataclass(frozen=True)
class Variant:
    description: str
    replace_legs: Dict[str, str] = field(default_factory=dict)  # template leg -> leg used instead
    tracking_off_after: Optional[str] = None                     # HK "HH:MM": no pings from then on


VARIANTS: Dict[date, Variant] = {
    date(2026, 11, 25): Variant("walks to Kowloon Bay station instead of the shuttle bus",
                                replace_legs={"am_commute": "am_commute_walk"}),
    date(2026, 12, 1): Variant("tracking turned off at 13:00", tracking_off_after="13:00"),
}
