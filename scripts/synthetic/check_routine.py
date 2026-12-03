"""
Routine detection on the synthetic days, compared with what the generator
meant (expected_routine.json).

Usage (from the repo root, after generate_days):

    python -m scripts.synthetic.check_routine [--as-of 2026-12-04]

Each day file goes through the pipeline like an upload would (real road
centrelines and MTR station entrances, no place labels); its hourly slices
become the DB-shaped rows ingest_service would store, with no exposure
value - nothing is sent to expo_calx and nothing is stored. detect_routine
then runs on those rows for both day types.

The expected side applies the same rules (app/config/routine.py) to the
generator's intent: a stay place is expected in an hour when it was meant
to take STAY_MIN_MINUTES_IN_HOUR there often enough; a leg is an expected
trip when it was meant to happen often enough.
"""

import argparse
import json
import statistics
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from app.clients.praise_client import ExposureResult  # noqa: E402
from app.config import routine as rcfg  # noqa: E402
from app.config.constants import DayType, PointKind  # noqa: E402
from app.config.settings import get_settings  # noqa: E402
from app.pipeline.geo import distance_m  # noqa: E402
from app.pipeline.parsers.gpx import read_gpx  # noqa: E402
from app.pipeline.roads import RoadIndex  # noqa: E402
from app.pipeline.run import run_pipeline  # noqa: E402
from app.pipeline.stations import StationIndex  # noqa: E402
from app.routine.detect import LngLat, detect_routine  # noqa: E402
from app.services.ingest_service import build_db_rows  # noqa: E402
from scripts.synthetic import config as cfg  # noqa: E402
from scripts.synthetic.check_days import _load  # noqa: E402
from scripts.synthetic.generate_days import HK_DATETIME_FORMAT, ROUTE, STAY  # noqa: E402

CHECK_PID = "synthetic-check"
DEFAULT_AS_OF = cfg.LAST_DATE + timedelta(days=1)  # the day after the last file: all 14 days in the lookback


def pipeline_rows(expected: dict) -> list:
    settings = get_settings()
    roads = RoadIndex.from_geojson(_load(settings.road_centrelines_path))
    stations = StationIndex.from_geojson(_load(settings.mtr_stations_path))
    rows = []
    for day in expected["days"]:
        result = run_pipeline(read_gpx((REPO_ROOT / cfg.OUTPUT_DIR / day["file"]).read_bytes()), roads, stations)
        no_value = [ExposureResult(t="", pid=CHECK_PID, value=None, raw=None) for _ in result.hk_slices]
        rows += build_db_rows(CHECK_PID, result.slices, no_value)
    return rows, roads


def expected_items(expected: dict, day_type: DayType, as_of: date):
    """(stay entries, trip entries) the generator meant, judged by the same rules."""
    first = as_of - timedelta(days=rcfg.LOOKBACK_DAYS)
    in_lookback = lambda d: first <= date.fromisoformat(d) < as_of  # noqa: E731
    observed = {h: [d for d in ds if in_lookback(d)] for h, ds in expected["observed_hours"][day_type.value].items()}
    min_obs, min_occ = rcfg.MIN_OBSERVED_DAYS[day_type], rcfg.MIN_OCCURRENCES[day_type]

    def judge(n_obs, n_occ):
        if n_obs < min_obs:
            return None
        if n_occ >= min_occ and n_occ / n_obs >= rcfg.MIN_FREQUENCY:
            return "routine"
        return "candidate" if n_occ >= rcfg.CANDIDATE_MIN_OCCURRENCES else None

    stays = defaultdict(lambda: defaultdict(float))  # (hour, place) -> day -> minutes (all io)
    for e in expected["routine"]:
        if e["day_type"] == day_type.value and e["kind"] == STAY:
            for d, m in e["minutes_by_day"].items():
                if in_lookback(d):
                    stays[(e["hour"], e["item"])][d] += m
    stay_out = []
    for (hour, place), by_day in sorted(stays.items()):
        occ = [d for d, m in by_day.items() if m >= rcfg.STAY_MIN_MINUTES_IN_HOUR]
        verdict = judge(len(observed.get(hour, [])), len(occ))
        if verdict:
            stay_out.append((hour, place, len(occ), len(observed.get(hour, [])), verdict))

    legs = defaultdict(list)  # leg -> departures
    for day in expected["days"]:
        if day["day_type"] != day_type.value or not in_lookback(day["date"]):
            continue
        seen = set()
        for seg in day["timeline"]:
            if seg["kind"] == ROUTE and seg["item"] not in seen:
                seen.add(seg["item"])
                legs[seg["item"]].append(datetime.strptime(seg["start_hk"], HK_DATETIME_FORMAT))
    n_days = sum(1 for d in expected["days"] if d["day_type"] == day_type.value and in_lookback(d["date"]))
    trip_out = []
    for leg, departures in sorted(legs.items()):
        groups = []  # the same leg at about the same time of day
        for t in sorted(departures, key=lambda t: t.date()):
            m = t.hour * 60 + t.minute
            for g in groups:
                if abs(m - statistics.median(g)) <= rcfg.TRIP_DEPARTURE_TOLERANCE_MINUTES:
                    g.append(m)
                    break
            else:
                groups.append([m])
        for g in groups:
            minutes = int(statistics.median(g))
            verdict = judge(n_days, len(g))
            if verdict:
                trip_out.append((leg, f"{minutes // 60:02d}:{minutes % 60:02d}", len(g), n_days, verdict))
    return stay_out, trip_out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--as-of", type=date.fromisoformat, default=DEFAULT_AS_OF)
    as_of = parser.parse_args().as_of
    expected = json.loads((REPO_ROOT / cfg.OUTPUT_DIR / cfg.EXPECTED_ROUTINE_FILE).read_text(encoding="utf-8"))
    rows, roads = pipeline_rows(expected)
    print(f"{len(rows)} pipeline rows from {len(expected['days'])} days; as_of {as_of}")

    for day_type in DayType:
        result = detect_routine(rows, as_of, day_type, roads)
        want_stays, want_trips = expected_items(expected, day_type, as_of)
        print(f"\n=== {day_type.value}: status {result.status.value}, observed {result.observed_days}/"
              f"{result.days_needed} days, skipped {result.rows_skipped_no_kind} rows without kind, "
              f"{result.gap_rows_excluded} gap rows, {result.trips_too_long} trips over the cap")

        def place_of(item):
            p = item.points[0]
            return min(cfg.PLACES, key=lambda n: distance_m(LngLat(cfg.PLACES[n].lng, cfg.PLACES[n].lat), p))

        got = {}
        for verdict, items in (("routine", result.items), ("candidate", result.candidates)):
            for it in items:
                if it.kind == PointKind.STAY:
                    got[(f"{it.hour_start:02d}", place_of(it))] = (verdict, it)
        print("  stays  hour place       expected                 detected")
        keys = sorted(set(got) | {(h, p) for h, p, *_ in want_stays})
        want = {(h, p): (v, o, n) for h, p, o, n, v in want_stays}
        agree = 0
        for key in keys:
            w = want.get(key)
            g = got.get(key)
            w_txt = f"{w[0]:9} {w[1]}/{w[2]}" if w else "-"
            g_txt = f"{g[0]:9} {g[1].occurrences}/{g[1].observed_days} {g[1].io}" if g else "-"
            same = (w[0] if w else None) == (g[0] if g else None)
            agree += same
            print(f"  {'  ' if same else '!!'}     {key[0]}   {key[1]:10}  {w_txt:24} {g_txt}")
        print(f"  stays agree on {agree}/{len(keys)}")

        print("  trips  expected (leg, departure, occurrences/days, verdict):")
        for leg, dep, occ, n, verdict in want_trips:
            print(f"         {leg:16} {dep} {occ}/{n} {verdict}")
        print("  trips  detected:")
        for verdict, items in (("routine", result.items), ("candidate", result.candidates)):
            for it in items:
                if it.kind == PointKind.ROUTE:
                    ios = "/".join(dict.fromkeys(p.io for p in it.points))
                    print(f"         {verdict:9} {it.departure:%H:%M}-{it.arrival:%H:%M} {it.occurrences}/"
                          f"{it.observed_days} {it.usual_minutes:.0f} min, {len(it.points)} points [{ios}]")


if __name__ == "__main__":
    main()
