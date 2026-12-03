"""
Runs the synthetic days (generate_days.py) through the pipeline and
compares the result with what the generator meant (expected_routine.json).

Usage (from the repo root, after generate_days):

    python -m scripts.synthetic.check_days

Uses the real road centrelines and MTR station entrances, no place labels,
and stops at the expo_calx request rows: nothing is sent to expo_calx and
nothing is stored. Prints, per day:

- minutes whose io matches the intended io, and the largest mismatches;
- each intended stay of INDOOR_MIN_S or more: did one stay point come out
  near the place, with the intended io;
- each route leg: the io mix the pipeline gave it;
- how many expo_calx rows / calls an upload would need.

Then compares GPS noise and sampling of the synthetic stays with the
October samples (the generator's source).
"""

import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from app.config.constants import PointKind  # noqa: E402
from app.config.io_types import INDOOR_MIN_S  # noqa: E402
from app.config.settings import get_settings  # noqa: E402
from app.pipeline.geo import distance_m  # noqa: E402
from app.pipeline.models import Motion, Ping, Track  # noqa: E402
from app.pipeline.motion import interval_motions  # noqa: E402
from app.pipeline.parsers import parse_pings  # noqa: E402
from app.pipeline.parsers.gpx import read_gpx  # noqa: E402
from app.pipeline.request_rows import to_request_rows  # noqa: E402
from app.pipeline.roads import RoadIndex  # noqa: E402
from app.pipeline.run import run_pipeline  # noqa: E402
from app.pipeline.runs import build_runs  # noqa: E402
from app.pipeline.spikes import remove_spikes  # noqa: E402
from app.pipeline.stations import StationIndex  # noqa: E402
from app.pipeline.time_split import to_hk  # noqa: E402
from scripts.synthetic import config as cfg  # noqa: E402
from scripts.synthetic.generate_days import HK_DATETIME_FORMAT, ROUTE, STAY  # noqa: E402

CHECK_PID = "synthetic-check"
# A stay point counts as "at the place" within this many metres of it.
STAY_MATCH_M = 100
QUANTILES = (10, 25, 50, 75, 90, 99)


def _load(path_setting: str):
    path = Path(path_setting)
    return json.loads((path if path.is_absolute() else REPO_ROOT / path).read_text(encoding="utf-8"))


def _minutes(start: datetime, end: datetime) -> List[datetime]:
    t = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
    out = []
    while t < end:
        out.append(t)
        t += timedelta(minutes=1)
    return out


def _quantiles(xs: Sequence[float]) -> List[float]:
    xs = sorted(xs)
    return [round(xs[min(len(xs) - 1, int(q / 100 * len(xs)))], 1) for q in QUANTILES]


def stay_noise(pings: Sequence[Ping]):
    """Distance of each ping from its stay's median (m) and the time between
    pings (s), over still runs of INDOOR_MIN_S or more."""
    track = Track.from_pings(remove_spikes(pings))
    dist, dts = [], []
    for run in build_runs(track, interval_motions(track)):
        if run.motion != Motion.STILL or run.seconds(track) < INDOOR_MIN_S:
            continue
        ps = run.pings(track)
        median = Ping(ps[0].utc, statistics.median(p.lng for p in ps), statistics.median(p.lat for p in ps))
        dist += [distance_m(median, p) for p in ps]
        dts += [track.dt_s[i] for i in range(run.first, run.last + 1)]
    return dist, dts


def check_day(day: dict, out_dir: Path, roads: RoadIndex, stations: StationIndex, rows_per_call: int):
    records = read_gpx((out_dir / day["file"]).read_bytes())
    result = run_pipeline(records, roads, stations)
    points = [(to_hk(p.start_utc), to_hk(p.end_utc), p) for p in result.points]
    timeline = [
        {**s, "start": datetime.strptime(s["start_hk"], HK_DATETIME_FORMAT),
         "end": datetime.strptime(s["end_hk"], HK_DATETIME_FORMAT)}
        for s in day["timeline"]
    ]

    def io_at(t: datetime):
        for a, b, p in points:
            if a <= t < b:
                return p
        return None

    # Minute by minute.
    total, same, mismatch = 0, 0, Counter()
    for seg in timeline:
        for t in _minutes(seg["start"], seg["end"]):
            p = io_at(t)
            if p is None:
                continue
            total += 1
            if p.io == seg["io"]:
                same += 1
            else:
                mismatch[(seg["item"], seg["io"], p.io)] += 1

    # Stays.
    stays = []
    for seg in timeline:
        if seg["kind"] != STAY or (seg["end"] - seg["start"]).total_seconds() < INDOOR_MIN_S:
            continue
        place = cfg.PLACES[seg["item"]]
        target = Ping(seg["start"], place.lng, place.lat)
        covering = [
            (min(b, seg["end"]) - max(a, seg["start"]), p) for a, b, p in points
            if p.kind == PointKind.STAY and a < seg["end"] and b > seg["start"]
        ]
        best = max(covering, key=lambda c: c[0], default=None)
        if best is None:
            stays.append((seg, None, None, 0.0))
            continue
        share = best[0].total_seconds() / (seg["end"] - seg["start"]).total_seconds()
        stays.append((seg, best[1], distance_m(target, best[1]), share))

    # Routes: io minutes per leg.
    legs: Dict[str, Counter] = defaultdict(Counter)
    intended: Dict[str, Counter] = defaultdict(Counter)
    for seg in timeline:
        if seg["kind"] != ROUTE:
            continue
        for t in _minutes(seg["start"], seg["end"]):
            p = io_at(t)
            intended[seg["item"]][seg["io"]] += 1
            if p is not None:
                legs[seg["item"]][f"{p.io}/{p.kind.value}"] += 1

    rows = to_request_rows(CHECK_PID, result.hk_slices)
    return result, total, same, mismatch, stays, legs, intended, len(rows), math.ceil(len(rows) / rows_per_call)


def main() -> None:
    out_dir = REPO_ROOT / cfg.OUTPUT_DIR
    expected = json.loads((out_dir / cfg.EXPECTED_ROUTINE_FILE).read_text(encoding="utf-8"))
    settings = get_settings()
    roads = RoadIndex.from_geojson(_load(settings.road_centrelines_path))
    stations = StationIndex.from_geojson(_load(settings.mtr_stations_path))

    all_total = all_same = 0
    for day in expected["days"]:
        result, total, same, mismatch, stays, legs, intended, n_rows, n_calls = check_day(
            day, out_dir, roads, stations, settings.praise_max_rows_per_call,
        )
        all_total += total
        all_same += same
        io_minutes = Counter()
        for s in result.slices:
            io_minutes[s.point.io] += s.delta_t_hours * 60
        print(f"\n=== {day['date']} {day['weekday']} {day['template']}"
              f"{' (' + day['variant'] + ')' if day['variant'] else ''}")
        print(f"  pings {result.pings}, points {len(result.points)}, rows {len(result.slices)} "
              f"(expo_calx: {n_rows} rows = {n_calls} calls, not sent)")
        print("  io minutes: " + ", ".join(f"{io} {m:.0f}" for io, m in io_minutes.most_common()))
        print(f"  io matches the intended io for {same}/{total} minutes ({100 * same / max(total, 1):.1f}%)")
        for (item, want, got), n in mismatch.most_common(4):
            print(f"    {n:4d} min  {item}: intended {want}, got {got}")
        for seg, p, dist, share in stays:
            got = "no stay point" if p is None else (
                f"{p.io} ({p.reason.value}) {dist:.0f} m from the place, {100 * share:.0f}% of the stay")
            ok = p is not None and p.io == seg["io"] and dist <= STAY_MATCH_M
            print(f"  stay  {seg['start_hk'][11:16]}-{seg['end_hk'][11:16]} {seg['item']:9} "
                  f"want {seg['io']:12} -> {got} {'OK' if ok else 'CHECK'}")
        for leg, got in legs.items():
            want = ", ".join(f"{io} {n}" for io, n in intended[leg].most_common())
            print(f"  route {leg:16} want [{want}] -> got [{', '.join(f'{k} {n}' for k, n in got.most_common())}]")
    print(f"\nAll days: io matches the intended io for {all_same}/{all_total} minutes "
          f"({100 * all_same / max(all_total, 1):.1f}%)")

    # Realism: the synthetic stays against the source samples.
    def noise(files: Sequence[Path]):
        dist, dts = [], []
        for f in files:
            d, t = stay_noise(parse_pings(read_gpx(f.read_bytes())))
            dist += d
            dts += t
        return dist, dts

    src = noise([REPO_ROOT / cfg.SAMPLES_DIR / f for f in cfg.SAMPLE_FILES.values()])
    syn = noise([out_dir / day["file"] for day in expected["days"]])
    print(f"\nStays of {INDOOR_MIN_S // 60} min+, quantiles {QUANTILES}:")
    print(f"  distance from the stay median (m)  samples {_quantiles(src[0])}  synthetic {_quantiles(syn[0])}")
    print(f"  seconds between pings              samples {_quantiles(src[1])}  synthetic {_quantiles(syn[1])}")


if __name__ == "__main__":
    main()
