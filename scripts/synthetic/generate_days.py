"""
Synthetic raw GPS days for trying the routine and outlook features end to
end: one GPX file per HK day, in the same structure as the RouteHistory
samples, that the RN app (or POST /ingest/gpx) can import.

Usage (from the repo root):

    python -m scripts.synthetic.generate_days

Writes data/samples/synthetic/YYYYMMDD_synthetic.gpx for every date in
config.FIRST_DATE..LAST_DATE, plus expected_routine.json: what the
generator meant each day to contain (stays, routes and their io, per HK
hour), so routine detection can be checked against it.

Routes are replayed from the October samples (data/samples/1009..1012),
stays are generated at the places found there; see config.py. Everything
random comes from config.SEED, so the files are the same on every run.
Nothing is uploaded, stored or sent to expo_calx.
"""

import json
import math
import random
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from app.config.constants import EARTH_RADIUS_M, HK_OFFSET  # noqa: E402
from app.config.settings import get_settings  # noqa: E402
from app.pipeline.parsers import parse_pings  # noqa: E402
from app.pipeline.parsers.gpx import read_gpx  # noqa: E402
from scripts.synthetic import config as cfg  # noqa: E402

HK_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"
CLOCK_FORMAT = "%H:%M"
STAY, ROUTE = "stay", "route"
M_PER_DEG_LAT = math.radians(1) * EARTH_RADIUS_M


@dataclass(frozen=True)
class GenPing:
    hk: datetime      # HK local, naive
    lng: float
    lat: float
    ele: float


@dataclass(frozen=True)
class Segment:
    """What the person was doing over [start, end) (HK local, naive)."""

    start: datetime
    end: datetime
    kind: str         # stay / route
    item: str         # place name (stay) or leg name (route)
    io: str


@dataclass(frozen=True)
class Day:
    date: date
    day_type: str
    template: str
    variant: Optional[cfg.Variant]
    pings: List[GenPing]
    segments: List[Segment]


# --- helpers ---------------------------------------------------------------

def _hk_clock(d: date, clock: str) -> datetime:
    return datetime.combine(d, datetime.strptime(clock, CLOCK_FORMAT).time())


def _utc(hk: datetime) -> datetime:
    return (hk - HK_OFFSET).replace(tzinfo=timezone.utc)


def _offset_m(lng: float, lat: float, east_m: float, north_m: float) -> Tuple[float, float]:
    m_per_deg_lng = M_PER_DEG_LAT * math.cos(math.radians(lat))
    return lng + east_m / m_per_deg_lng, lat + north_m / M_PER_DEG_LAT


def day_type_of(d: date) -> str:
    return cfg.WEEKEND if d.weekday() >= 5 or d in cfg.PUBLIC_HOLIDAYS else cfg.WEEKDAY


def _dates() -> List[date]:
    n = (cfg.LAST_DATE - cfg.FIRST_DATE).days + 1
    return [cfg.FIRST_DATE + timedelta(days=k) for k in range(n)]


def _template_names(dates: Sequence[date]) -> Dict[date, str]:
    names, sundays = {}, 0
    for d in dates:
        if d.weekday() == 5 and d not in cfg.PUBLIC_HOLIDAYS:
            names[d] = cfg.SATURDAY_TEMPLATE
        elif day_type_of(d) == cfg.WEEKEND:
            names[d] = cfg.SUNDAY_TEMPLATES[sundays % len(cfg.SUNDAY_TEMPLATES)]
            sundays += 1
        else:
            names[d] = cfg.WEEKDAY_TEMPLATE
    return names


# --- samples ---------------------------------------------------------------

def load_samples() -> Dict[str, List[Tuple[datetime, float, float]]]:
    """(HK time, lng, lat) of every ping of every source sample, time-sorted."""
    samples = {}
    for name, file_name in cfg.SAMPLE_FILES.items():
        path = REPO_ROOT / cfg.SAMPLES_DIR / file_name
        pings = parse_pings(read_gpx(path.read_bytes()))
        samples[name] = [((p.utc + HK_OFFSET).replace(tzinfo=None), p.lng, p.lat) for p in pings]
    return samples


# --- stays -----------------------------------------------------------------

def _geometric(rng: random.Random, mean: float) -> int:
    k = 1
    while rng.random() > 1.0 / mean:
        k += 1
    return k


def _burst_dt(rng: random.Random) -> timedelta:
    lo, hi = cfg.BURST_DT_S
    return timedelta(seconds=min(max(rng.expovariate(1.0 / cfg.BURST_DT_MEAN_S), lo), hi))


def stay_pings(place: cfg.Place, start: datetime, end: datetime, rng: random.Random) -> List[GenPing]:
    """Bursts of jittery pings from `start` to `end`, with a ping at both ends
    (the phone logs on arriving and on leaving)."""
    pings: List[GenPing] = []

    def add(t: datetime, burst_east: float, burst_north: float) -> None:
        if rng.random() < cfg.OUTLIER_PROB:
            east, north = rng.gauss(0, cfg.OUTLIER_SIGMA_M), rng.gauss(0, cfg.OUTLIER_SIGMA_M)
        else:
            east = burst_east + rng.gauss(0, cfg.PING_JITTER_SIGMA_M)
            north = burst_north + rng.gauss(0, cfg.PING_JITTER_SIGMA_M)
        lng, lat = _offset_m(place.lng, place.lat, east, north)
        pings.append(GenPing(t, lng, lat, place.ele_m))

    t = start + _burst_dt(rng)
    while t < end:
        night = cfg.NIGHT_HOURS[0] <= t.hour < cfg.NIGHT_HOURS[1]
        burst_east = rng.gauss(0, cfg.BURST_OFFSET_SIGMA_M)
        burst_north = rng.gauss(0, cfg.BURST_OFFSET_SIGMA_M)
        for _ in range(_geometric(rng, cfg.NIGHT_BURST_SIZE_MEAN if night else cfg.BURST_SIZE_MEAN)):
            if t >= end:
                break
            add(t, burst_east, burst_north)
            t += _burst_dt(rng)
        gap_mean = cfg.NIGHT_BURST_GAP_MEAN_S if night else cfg.BURST_GAP_MEAN_S
        t += timedelta(seconds=rng.expovariate(1.0 / gap_mean))
    last = end - _burst_dt(rng)
    if not pings or last > pings[-1].hk:
        add(last, rng.gauss(0, cfg.BURST_OFFSET_SIGMA_M), rng.gauss(0, cfg.BURST_OFFSET_SIGMA_M))
    return pings


# --- routes ----------------------------------------------------------------

def replay_leg(
    leg_name: str, depart: datetime, samples, ele_from: float, ele_to: float, rng: random.Random,
) -> Tuple[List[GenPing], List[Segment], datetime]:
    """The leg's sample pings moved to start at `depart`, stretched by a random
    factor, thinned and scattered. Returns its pings, its parts (one Segment
    per io stretch) and its arrival time."""
    leg = cfg.LEGS[leg_name]
    scale = rng.uniform(*cfg.ROUTE_TIME_SCALE)
    raw: List[Tuple[datetime, float, float]] = []
    parts: List[Segment] = []
    cursor = depart
    for w in leg.windows:
        w_start = datetime.strptime(w.start, HK_DATETIME_FORMAT)
        w_end = datetime.strptime(w.end, HK_DATETIME_FORMAT)

        def moved(t: datetime, w_start=w_start, w_end=w_end, w=w, cursor=cursor) -> datetime:
            offset = (w_end - t) if w.reverse else (t - w_start)
            return cursor + offset * scale

        window = [p for p in samples[w.sample] if w_start <= p[0] < w_end]
        if w.reverse:
            window.reverse()
        raw += [(moved(t), lng, lat) for t, lng, lat in window]
        bounds = [datetime.strptime(s, HK_DATETIME_FORMAT) for s, _ in w.parts] + [w_end]
        for (_, io), a, b in zip(w.parts, bounds, bounds[1:]):
            start, end = sorted((moved(a), moved(b)))
            parts.append(Segment(start, end, ROUTE, leg_name, io))
        cursor += (w_end - w_start) * scale
    parts.sort(key=lambda s: s.start)

    kept = []
    for i, p in enumerate(raw):
        inner = 0 < i < len(raw) - 1
        dense = inner and all(
            abs((raw[j + 1][0] - raw[j][0]).total_seconds()) <= cfg.ROUTE_DROP_MAX_DT_S for j in (i - 1, i)
        )
        if dense and rng.random() < cfg.ROUTE_DROP_PROB:
            continue
        kept.append(p)

    duration = (cursor - depart).total_seconds() or 1.0
    pings = []
    for t, lng, lat in kept:
        lng, lat = _offset_m(lng, lat, rng.gauss(0, cfg.ROUTE_EXTRA_SIGMA_M), rng.gauss(0, cfg.ROUTE_EXTRA_SIGMA_M))
        share = (t - depart).total_seconds() / duration
        pings.append(GenPing(t, lng, lat, ele_from + (ele_to - ele_from) * share))
    return pings, parts, cursor


# --- days ------------------------------------------------------------------

def build_day(d: date, template: str, samples, rng: random.Random) -> Day:
    variant = cfg.VARIANTS.get(d)
    steps = cfg.TEMPLATES[template]
    day_start = datetime.combine(d, datetime.min.time())
    day_end = day_start + timedelta(days=1)

    pings: List[GenPing] = []
    segments: List[Segment] = []
    t = day_start + timedelta(seconds=rng.uniform(0, cfg.DAY_EDGE_MAX_S))
    for i, step in enumerate(steps):
        place = cfg.PLACES[step.place]
        if step.leg is None:
            stay_end = day_end - timedelta(seconds=rng.uniform(1, cfg.DAY_EDGE_MAX_S))
        else:
            jitter = timedelta(seconds=rng.uniform(-cfg.DEPARTURE_JITTER_S, cfg.DEPARTURE_JITTER_S))
            stay_end = max(_hk_clock(d, step.depart) + jitter, t + timedelta(seconds=cfg.BURST_DT_S[1]))
        pings += stay_pings(place, t, stay_end, rng)
        segments.append(Segment(t, stay_end, STAY, step.place, place.io))
        if step.leg is None:
            break
        leg = (variant.replace_legs.get(step.leg, step.leg) if variant else step.leg)
        next_place = cfg.PLACES[steps[i + 1].place]
        leg_pings, parts, t = replay_leg(leg, stay_end, samples, place.ele_m, next_place.ele_m, rng)
        pings += leg_pings
        segments += parts

    # Whole seconds, strictly increasing, as in the samples.
    pings.sort(key=lambda p: p.hk)
    rounded: List[GenPing] = []
    for p in pings:
        hk = p.hk.replace(microsecond=0) + timedelta(seconds=round(p.hk.microsecond / 1e6))
        if day_start <= hk < day_end and (not rounded or hk > rounded[-1].hk):
            rounded.append(GenPing(hk, p.lng, p.lat, p.ele))
    if variant and variant.tracking_off_after:
        cutoff = _hk_clock(d, variant.tracking_off_after)
        rounded = [p for p in rounded if p.hk < cutoff]

    first, last = rounded[0].hk, rounded[-1].hk
    segments = [
        Segment(max(s.start, first), min(s.end, last), s.kind, s.item, s.io)
        for s in segments if s.end > first and s.start < last
    ]
    return Day(d, day_type_of(d), template, variant, rounded, segments)


def gpx_bytes(day: Day) -> bytes:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<gpx version="1.1" creator="{cfg.GPX_CREATOR}" xmlns="{cfg.GPX_NAMESPACE}">',
        "<metadata>",
        f"<name>{day.date:%Y%m%d} synthetic</name>",
        f"<desc>{day.template}{' - ' + day.variant.description if day.variant else ''}</desc>",
        "</metadata>",
        "<trk>",
        "<trkseg>",
    ]
    for p in day.pings:
        lines += [
            f'<trkpt lat="{p.lat!r}" lon="{p.lng!r}">',
            f"<time>{_utc(p.hk).strftime(cfg.GPX_TIME_FORMAT)}</time>",
            f"<ele>{p.ele!r}</ele>",
            "</trkpt>",
        ]
    lines += ["</trkseg>", "</trk>", "</gpx>"]
    return "\n".join(lines).encode("utf-8")


# --- expected routine ------------------------------------------------------

def _overlap_minutes(seg: Segment, hour_start: datetime) -> float:
    a, b = max(seg.start, hour_start), min(seg.end, hour_start + timedelta(hours=1))
    return max((b - a).total_seconds(), 0.0) / 60.0


def expected_routine(days: Sequence[Day], files: Dict[date, str]) -> dict:
    """Per day type, HK hour and item (stay place or route leg) + io: the
    minutes it was meant to take on each day. Only the generator's intent;
    no threshold of routine detection is applied here."""
    observed: Dict[str, Dict[str, List[str]]] = {cfg.WEEKDAY: {}, cfg.WEEKEND: {}}
    entries: Dict[Tuple[str, str, str, str, str], Dict[str, float]] = {}
    for day in days:
        first, last = day.pings[0].hk, day.pings[-1].hk
        for hour in range(24):
            hour_start = datetime.combine(day.date, datetime.min.time()) + timedelta(hours=hour)
            hh = f"{hour:02d}"
            if first < hour_start + timedelta(hours=1) and last > hour_start:
                observed[day.day_type].setdefault(hh, []).append(day.date.isoformat())
            for seg in day.segments:
                minutes = _overlap_minutes(seg, hour_start)
                if minutes > 0:
                    key = (day.day_type, hh, seg.kind, seg.item, seg.io)
                    per_day = entries.setdefault(key, {})
                    per_day[day.date.isoformat()] = round(per_day.get(day.date.isoformat(), 0.0) + minutes, 1)

    routine = []
    for (day_type, hh, kind, item, io), per_day in sorted(entries.items()):
        entry = {"day_type": day_type, "hour": hh, "kind": kind, "item": item, "io": io, "minutes_by_day": per_day}
        if kind == STAY:
            place = cfg.PLACES[item]
            entry["lng"], entry["lat"] = place.lng, place.lat
        else:
            entry["description"] = cfg.LEGS[item].description
        routine.append(entry)

    return {
        "description": (
            "What generate_days.py meant each synthetic day to contain. `routine` lists, per day type, "
            "HK hour and item (a stay at a place, or a route = one leg between two stays, split by io), "
            "the minutes it took in that hour on each day. Waits inside a leg (bus stop, station) count "
            "as the route here; the pipeline calls them short stays (Outdoor). Workplace stays are "
            "Other Indoor because no place label is used. `observed_hours` lists, per day type and hour, "
            "the days with GPS data in that hour."
        ),
        "seed": cfg.SEED,
        "first_date": cfg.FIRST_DATE.isoformat(),
        "last_date": cfg.LAST_DATE.isoformat(),
        "days": [
            {
                "date": day.date.isoformat(),
                "weekday": day.date.strftime("%A"),
                "day_type": day.day_type,
                "template": day.template,
                "variant": day.variant.description if day.variant else None,
                "file": files[day.date],
                "pings": len(day.pings),
                "first_ping_hk": day.pings[0].hk.strftime(HK_DATETIME_FORMAT),
                "last_ping_hk": day.pings[-1].hk.strftime(HK_DATETIME_FORMAT),
                "timeline": [
                    {"start_hk": s.start.strftime(HK_DATETIME_FORMAT), "end_hk": s.end.strftime(HK_DATETIME_FORMAT),
                     "kind": s.kind, "item": s.item, "io": s.io}
                    for s in day.segments
                ],
            }
            for day in days
        ],
        "observed_hours": observed,
        "routine": routine,
    }


def generate(out_dir: Path) -> List[Day]:
    samples = load_samples()
    dates = _dates()
    templates = _template_names(dates)
    limit = get_settings().max_ingest_body_bytes
    out_dir.mkdir(parents=True, exist_ok=True)

    days, files = [], {}
    for d in dates:
        rng = random.Random(f"{cfg.SEED}-{d.isoformat()}")
        day = build_day(d, templates[d], samples, rng)
        body = gpx_bytes(day)
        if len(body) > limit:
            raise ValueError(f"{d}: {len(body)} bytes is over max_ingest_body_bytes ({limit})")
        file_name = d.strftime(cfg.FILE_NAME_FORMAT)
        (out_dir / file_name).write_bytes(body)
        days.append(day)
        files[d] = file_name
        print(f"{file_name}  {day.day_type:7}  {day.template:18}  {len(day.pings):5} pings  "
              f"{len(body) / 1024:6.0f} KB  {day.variant.description if day.variant else ''}")

    expected = expected_routine(days, files)
    (out_dir / cfg.EXPECTED_ROUTINE_FILE).write_text(json.dumps(expected, indent=1), encoding="utf-8")
    print(f"{cfg.EXPECTED_ROUTINE_FILE}: {len(expected['routine'])} entries")
    return days


if __name__ == "__main__":
    generate(REPO_ROOT / cfg.OUTPUT_DIR)
