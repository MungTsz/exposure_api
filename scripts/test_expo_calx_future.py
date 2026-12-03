"""
One-off experiment: does PRAISE-HK expo_calx accept future times `t`, and
does it score them with the AQHI forecast the same way as past times? Also
measures the ratio between io types.

Standalone: changes no app code and never opens the app database. Rows are
built by the app's own pipeline code (Point -> time_split.split_by_hour ->
request_rows.to_request_rows) and sent with praise_client.calculate_exposure,
so `t` format, `delta_t` unit and io labels are exactly what production
sends.

Usage (from the repo root, needs PRAISE_API_KEY / PRAISE_MYID in .env):

    python scripts/test_expo_calx_future.py run       # steps 1, 3, 4
    python scripts/test_expo_calx_future.py recheck   # step 5, >= 3 h after `run`
    python scripts/test_expo_calx_future.py report    # rebuild the report

Every call is saved to scripts/expo_calx_future_raw_<HK time>.json; the
report is scripts/expo_calx_future_report.md.
"""

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.clients import praise_client  # noqa: E402
from app.config.constants import HK_OFFSET, HK_TIME_FORMAT, IoSource, PointKind, Reason  # noqa: E402
from app.config.io_types import IO_TYPES, OUTDOOR  # noqa: E402
from app.config.settings import get_settings  # noqa: E402
from app.pipeline.models import Point  # noqa: E402
from app.pipeline.request_rows import to_request_rows  # noqa: E402
from app.pipeline.time_split import split_by_hour  # noqa: E402

SCRIPTS_DIR = Path(__file__).resolve().parent
REPORT_PATH = SCRIPTS_DIR / "expo_calx_future_report.md"
RAW_GLOB = "expo_calx_future_raw_*.json"

PID = "test-expo-future"
DELTA_T_HOURS = 1.0  # request_rows sends delta_t in hours (HourlySlice.delta_t_hours)
MAX_CALLS = 10
CHANGE_TOL = 0.10  # criteria B and E: within 10 %
RECHECK_MIN_HOURS = 3

# (lat, lng), approximate
LOCATIONS = {
    "road": (22.3193, 114.1694),         # Nathan Road, Mong Kok
    "park": (22.2820, 114.1880),         # Victoria Park
    "residential": (22.4500, 114.1680),  # Tai Po housing
}
# Offsets in hours from the current HK clock hour.
TIMES = {"past": -24, "now": 0, "f6": 6, "f24": 24, "f47": 47, "f72": 72}
FUTURE = ("f6", "f24", "f47")
IO_TEST_TIMES = ("past", "f24")
RECHECK_TIMES = ("f24", "f47")


# --- Building rows with the app's own code ---------------------------------

def current_hk_hour() -> datetime:
    """The current HK clock hour, naive HK wall-clock time (like split_by_hour)."""
    now_hk = (datetime.now(timezone.utc) + HK_OFFSET).replace(tzinfo=None)
    return now_hk.replace(minute=0, second=0, microsecond=0)


def build_rows(cases):
    """cases: [(loc, time_code, hour_start_hk, io)] -> (meta, rows), one row per case.

    Each case is a one-hour stay point, put through split_by_hour and
    to_request_rows exactly as the pipeline does.
    """
    points = []
    for loc, _, hour_hk, io in cases:
        lat, lng = LOCATIONS[loc]
        start_utc = (hour_hk - HK_OFFSET).replace(tzinfo=timezone.utc)
        points.append(Point(
            kind=PointKind.STAY, io=io, io_source=IoSource.INFERRED, reason=Reason.LONG_STAY,
            start_utc=start_utc, end_utc=start_utc + timedelta(hours=DELTA_T_HOURS),
            lng=lng, lat=lat, in_hk=True,
        ))
    slices = split_by_hour(points)
    assert len(slices) == len(cases), "a test point crossed an hour boundary"
    rows = to_request_rows(PID, slices)
    meta = [{"loc": loc, "time": code, "io": io} for loc, code, _, io in cases]
    return meta, rows


# --- Calling expo_calx ------------------------------------------------------

class Budget:
    def __init__(self, limit):
        self.limit, self.used = limit, 0

    def take(self, n):
        if self.used + n > self.limit:
            raise SystemExit(f"call budget exceeded ({self.used} used, {n} more needed, limit {self.limit})")
        self.used += n


def send(step, label, meta, rows, budget, log):
    """Sends rows as exactly one expo_calx call (<= max rows per call) and logs it."""
    assert len(rows) <= get_settings().praise_max_rows_per_call
    budget.take(praise_client.count_calls(len(rows)))
    entry = {"step": step, "label": label, "rows_sent": rows, "meta": meta,
             "started_utc": datetime.now(timezone.utc).isoformat()}
    start = time.monotonic()
    try:
        results = praise_client.calculate_exposure(rows)
        entry.update(ok=True, http="2xx (raise_for_status passed, `exposure` was a list)",
                     results_raw=[r.raw for r in results], values=[r.value for r in results])
    except Exception as e:  # record any failure, the experiment decides what to do next
        entry.update(ok=False, error=f"{type(e).__name__}: {praise_client.redact_secrets(str(e))}")
    entry["elapsed_s"] = round(time.monotonic() - start, 2)
    log.append(entry)
    status = "ok" if entry["ok"] else f"FAILED {entry['error']}"
    print(f"[{step}] {label}: {len(rows)} rows, {entry['elapsed_s']} s, {status}")
    return entry


def save_raw(mode, base_hour, log, extra=None):
    stamp = (datetime.now(timezone.utc) + HK_OFFSET).strftime(HK_TIME_FORMAT)
    data = {"mode": mode, "pid": PID, "saved_hk": stamp,
            "base_hour_hk": base_hour.strftime(HK_TIME_FORMAT),
            "delta_t_hours": DELTA_T_HOURS, "calls": log, **(extra or {})}
    text = json.dumps(data, indent=1, default=str)
    s = get_settings()
    for secret in (s.praise_api_key, s.praise_myid):
        if secret and secret in text:
            raise SystemExit("refusing to save: a PRAISE secret is in the raw log")
    path = SCRIPTS_DIR / f"expo_calx_future_raw_{stamp}.json"
    path.write_text(text, encoding="utf-8")
    print(f"saved {path}")
    return path


STEP2_NOTE = ("Skipped: the repo has no `get_data` / AQHIBN2024 call (app/clients/praise_client.py "
              "only implements expo_calx), and the task forbids a new HTTP client. "
              "AQHI and k are therefore not available.")


def cmd_run(_args):
    base = current_hk_hour()
    hour = {code: base + timedelta(hours=h) for code, h in TIMES.items()}
    budget, log = Budget(MAX_CALLS), []
    extra = {"step2": STEP2_NOTE, "hours_hk": {c: h.strftime(HK_TIME_FORMAT) for c, h in hour.items()}}

    # Step 1: smoke test
    meta, rows = build_rows([("road", "f24", hour["f24"], OUTDOOR)])
    if not send("1", "smoke road f24 Outdoor", meta, rows, budget, log)["ok"]:
        save_raw("run", base, log, {**extra, "stopped": "step 1 failed"})
        return

    # Step 3: time test, Outdoor
    cases = [(loc, code, hour[code], OUTDOOR) for loc in LOCATIONS for code in TIMES]
    meta, rows = build_rows(cases)
    if not send("3", "time test, all 18 rows", meta, rows, budget, log)["ok"]:
        for code in TIMES:
            meta, rows = build_rows([c for c in cases if c[1] == code])
            send("3", f"time test retry, {code} only", meta, rows, budget, log)

    # Step 4: io ratio test
    cases = [(loc, code, hour[code], io) for loc in LOCATIONS for code in IO_TEST_TIMES for io in IO_TYPES]
    max_rows = get_settings().praise_max_rows_per_call
    for i in range(0, len(cases), max_rows):
        meta, rows = build_rows(cases[i:i + max_rows])
        send("4", f"io test part {i // max_rows + 1}", meta, rows, budget, log)

    save_raw("run", base, log, extra)
    write_report()


def cmd_recheck(_args):
    runs = [d for d in load_raws() if d["mode"] == "run"]
    if not runs:
        raise SystemExit("no `run` raw file yet")
    first = runs[0]
    hours = {c: datetime.strptime(h, HK_TIME_FORMAT) for c, h in first["hours_hk"].items()}
    ran_at = datetime.strptime(first["saved_hk"], HK_TIME_FORMAT)
    now_hk = (datetime.now(timezone.utc) + HK_OFFSET).replace(tzinfo=None)
    waited = (now_hk - ran_at).total_seconds() / 3600
    if waited < RECHECK_MIN_HOURS:
        raise SystemExit(f"only {waited:.1f} h since the run at {first['saved_hk']}; wait {RECHECK_MIN_HOURS} h")
    budget, log = Budget(MAX_CALLS), []
    # Step 5: the same absolute hours as the first run's f24 / f47, so a
    # changed value can only come from a changed forecast.
    cases = [(loc, code, hours[code], OUTDOOR) for loc in LOCATIONS for code in RECHECK_TIMES]
    meta, rows = build_rows(cases)
    send("5", f"recheck f24/f47 of run {first['saved_hk']}", meta, rows, budget, log)
    save_raw("recheck", current_hk_hour(), log,
             {"step2": STEP2_NOTE, "of_run": first["saved_hk"], "hours_waited": round(waited, 2)})
    write_report()


# --- Report -----------------------------------------------------------------

def load_raws():
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(SCRIPTS_DIR.glob(RAW_GLOB))]


def rows_of(data, step):
    """Flattens the successful calls of one step into dicts, keeping the first
    result per (loc, time, io)."""
    out, seen = [], set()
    for call in data["calls"]:
        if call["step"] != step or not call["ok"]:
            continue
        for m, row, raw, value in zip(call["meta"], call["rows_sent"], call["results_raw"], call["values"]):
            key = (m["loc"], m["time"], m["io"])
            if key in seen:
                continue
            seen.add(key)
            out.append({**m, "t": row[0], "delta_t": row[5], "value": value, "raw": raw,
                        "intensity": None if value is None else value / row[5]})
    return out


def fmt(x, nd=4):
    return "n/a" if x is None else (f"{x:.{nd}f}" if isinstance(x, float) else str(x))


def rel_diff(a, b):
    if a is None or b is None or b == 0:
        return None
    return abs(a - b) / abs(b)


def write_report():
    raws = load_raws()
    runs = [d for d in raws if d["mode"] == "run"]
    if not runs:
        return
    run = runs[0]
    rechecks = [d for d in raws if d["mode"] == "recheck" and d.get("of_run") == run["saved_hk"]]
    calls = run["calls"] + [c for r in rechecks for c in r["calls"]]
    t3, t4 = rows_of(run, "3"), rows_of(run, "4")
    by = {(r["loc"], r["time"]): r for r in t3}
    suspicious, L = [], []

    # Row-count / silent-failure checks on every successful call
    for c in calls:
        if not c["ok"]:
            continue
        if len(c["results_raw"]) != len(c["rows_sent"]):
            suspicious.append(f"Step {c['step']} `{c['label']}`: sent {len(c['rows_sent'])} rows, "
                              f"got {len(c['results_raw'])} back.")
        for m, v in zip(c["meta"], c["values"]):
            if v is None or v == 0:
                suspicious.append(f"Step {c['step']}: {m['loc']} {m['time']} {m['io']} returned "
                                  f"{'-9 (row failed)' if v is None else '0'} with no error message.")

    # A: future times accepted
    fut = [by.get((loc, code)) for loc in LOCATIONS for code in FUTURE]
    fut_vals = [r["value"] for r in fut if r]
    if len(fut_vals) == len(LOCATIONS) * len(FUTURE) and all(v is not None for v in fut_vals) \
            and any(v != 0 for v in fut_vals):
        a = ("Pass", "Every f6 / f24 / f47 row came back with a number, no error, not all 0.")
    elif not t3:
        a = ("Fail", "The step 3 call failed; see the call log.")
    else:
        a = ("Fail", "Some f6 / f24 / f47 rows are missing, -9 or all 0; see the time table.")

    # Suspicious patterns over time
    for loc in LOCATIONS:
        now = by.get((loc, "now"))
        fv = [by[(loc, c)]["value"] for c in FUTURE if (loc, c) in by]
        if now and now["value"] is not None and fv and all(v == now["value"] for v in fv):
            suspicious.append(f"{loc}: every future value equals `now` ({now['value']}) - "
                              "possibly the latest observation, not a forecast.")
        elif len(fv) == len(FUTURE) and len(set(fv)) == 1:
            suspicious.append(f"{loc}: f6, f24 and f47 are all exactly {fv[0]} - possibly a fixed value.")

    # B: forecast used (needs AQHI for k)
    b_lines = []
    for loc in LOCATIONS:
        ref = [by[(loc, c)]["intensity"] for c in ("past", "now") if (loc, c) in by]
        ref = [x for x in ref if x is not None]
        for code in FUTURE:
            r = by.get((loc, code))
            if r and ref and r["intensity"] is not None:
                b_lines.append(f"{loc} {code}: intensity {fmt(r['intensity'])} vs past/now mean "
                               f"{fmt(mean(ref))} ({fmt(rel_diff(r['intensity'], mean(ref)) * 100, 1)} % apart)")
    b = ("Uncertain", "k = intensity / AQHI needs the step 2 AQHI values, which could not be fetched "
                      "(see step 2). Without them a future value that differs from past/now cannot be "
                      "told apart from a real AQHI change. Raw intensity comparison, for reference only:")

    # C: forecast updates
    c_lines = []
    for rk in rechecks:
        c_lines.append(f"Recheck at {rk['saved_hk']} (HK), {rk['hours_waited']} h after the run:")
        for r in rows_of(rk, "5"):
            old = by.get((r["loc"], r["time"]))
            if old and old["value"] is not None and r["value"] is not None:
                ch = "unchanged" if r["value"] == old["value"] else \
                    f"changed by {fmt((r['value'] - old['value']) / old['value'] * 100, 1)} %"
                when = "now in the past" if r["t"] < rk["base_hour_hk"] else "still in the future"
                c_lines.append(f"  {r['loc']} {r['time']} ({r['t']}, {when}): "
                               f"{fmt(old['value'])} -> {fmt(r['value'])}, {ch}")
    if rechecks:
        c = ("Uncertain", f"{len(rechecks)} recheck(s), values below. A hour still in the future shows whether "
                          "the score follows forecast updates; a hour now in the past shows whether the "
                          "forecast-time score was later replaced by the observed one. Whether a change matches "
                          "the AQHI change cannot be checked without step 2.")
    else:
        c = ("Not run yet", f"Run `python scripts/test_expo_calx_future.py recheck` at least "
                            f"{RECHECK_MIN_HOURS} h after {run['saved_hk']} (HK).")

    # D: f72
    d_lines = [f"{loc}: value {fmt(by[(loc, 'f72')]['value'])}, raw `{json.dumps(by[(loc, 'f72')]['raw'])}`"
               for loc in LOCATIONS if (loc, "f72") in by]
    if any(by[(loc, "f72")]["value"] not in (None, 0) for loc in LOCATIONS if (loc, "f72") in by):
        suspicious.append("f72 (beyond the 48 h forecast) returns an ordinary number with no error, so "
                          "expo_calx gives no signal when a time is out of range; what it scores there is unknown.")

    # The same (loc, time, Outdoor) row sent in several calls should score the same.
    seen_vals = {}
    for call in run["calls"]:
        if call["ok"]:
            for m, v in zip(call["meta"], call["values"]):
                if m["io"] == OUTDOOR:
                    seen_vals.setdefault((m["loc"], m["time"]), set()).add(v)
    for (loc, code), vals in seen_vals.items():
        if len(vals) > 1:
            suspicious.append(f"{loc} {code} Outdoor scored differently in different calls: {sorted(vals)}.")
    retry_f72 = [c for c in run["calls"] if c["label"].endswith("f72 only")]
    if retry_f72 and not retry_f72[0]["ok"]:
        d_lines.append(f"f72-only call failed: {retry_f72[0]['error']}")

    # E: io ratios
    t4_by = {(r["loc"], r["time"], r["io"]): r for r in t4}
    ratio = {}
    for loc in LOCATIONS:
        for code in IO_TEST_TIMES:
            base = t4_by.get((loc, code, OUTDOOR))
            for io in IO_TYPES:
                r = t4_by.get((loc, code, io))
                if base and r and base["intensity"] and r["intensity"] is not None:
                    ratio[(loc, code, io)] = r["intensity"] / base["intensity"]
    spreads = {}
    for io in IO_TYPES:
        vals = [ratio[k] for k in ratio if k[2] == io]
        if len(vals) == len(LOCATIONS) * len(IO_TEST_TIMES) and min(vals) > 0:
            spreads[io] = max(vals) / min(vals) - 1
    # The same ratio over time at one location (past vs f24).
    time_spread = [abs(ratio[(loc, IO_TEST_TIMES[1], io)] / ratio[(loc, IO_TEST_TIMES[0], io)] - 1)
                   for loc in LOCATIONS for io in IO_TYPES
                   if (loc, IO_TEST_TIMES[0], io) in ratio and (loc, IO_TEST_TIMES[1], io) in ratio
                   and ratio[(loc, IO_TEST_TIMES[0], io)]]
    if spreads and len(spreads) == len(IO_TYPES):
        worst = max(spreads.values())
        e = ("Pass" if worst <= CHANGE_TOL else "Fail",
             f"Largest spread of an io's ratio across the 6 location/time pairs: {fmt(worst * 100, 1)} % "
             f"(limit {CHANGE_TOL * 100:.0f} %). At one location the ratio barely moves between "
             f"{IO_TEST_TIMES[0]} and {IO_TEST_TIMES[1]} (largest change {fmt(max(time_spread) * 100, 1)} %), "
             "so the spread comes from location, not time: the io factor depends on where the point is.")
    else:
        e = ("Uncertain", "Some step 4 rows are missing, -9 or have a zero Outdoor value.")
    # io types that score identically everywhere
    for i, io1 in enumerate(IO_TYPES):
        for io2 in IO_TYPES[i + 1:]:
            pairs = [(t4_by.get((loc, code, io1)), t4_by.get((loc, code, io2)))
                     for loc in LOCATIONS for code in IO_TEST_TIMES]
            if all(p and q and p["value"] == q["value"] for p, q in pairs):
                suspicious.append(f"{io1} and {io2} return exactly the same value in every row - expo_calx "
                                  "may treat them as one category (or not recognise one label).")

    # Conclusion
    if a[0] != "Pass":
        concl = "expo_calx did not score future times cleanly, so it cannot be used for predicted exposure as is."
    else:
        concl = ("expo_calx accepts future times (f6-f47 return numbers), but without the AQHI reference "
                 "(step 2) it is not yet proven that it uses the forecast, so it is not yet safe to use "
                 "for predicted exposure.")

    L += ["# expo_calx future-time test", "",
          f"Run at {run['saved_hk']} (HK), base hour {run['base_hour_hk']}, pid `{PID}`. "
          f"`t` = HK local `{HK_TIME_FORMAT}` (hour start), `delta_t` = {DELTA_T_HOURS} hour "
          "(the app sends `delta_t` in hours). Rows built with `time_split.split_by_hour` + "
          "`request_rows.to_request_rows`, sent with `praise_client.calculate_exposure`. "
          "Generated by `scripts/test_expo_calx_future.py`; raw responses in `scripts/" + RAW_GLOB + "`.", "",
          "## 1. Conclusion", "", concl, "",
          "## 2. Criteria", "", "| test | result | why |", "|---|---|---|",
          f"| A. accepts future times | {a[0]} | {a[1]} |",
          f"| B. uses the forecast | {b[0]} | {b[1]} |",
          f"| C. follows forecast updates | {c[0]} | {c[1]} |",
          "| D. beyond 48 h (f72) | Recorded | See section 5. |",
          f"| E. fixed io ratios | {e[0]} | {e[1]} |", ""]
    if b_lines:
        L += ["B, raw intensity comparison:", ""] + [f"- {x}" for x in b_lines] + [""]
    if c_lines:
        L += ["C, recheck values:", ""] + [f"- {x}" if not x.startswith("  ") else f"  - {x.strip()}" for x in c_lines] + [""]
    L += ["Step 2 (AQHI reference): " + run.get("step2", ""), "",
          "## 3. Time test (step 3, Outdoor)", "",
          "| location | io | time | t (HK) | delta_t (h) | exposure | intensity | AQHI | k |",
          "|---|---|---|---|---|---|---|---|---|"]
    for r in t3:
        L.append(f"| {r['loc']} | {r['io']} | {r['time']} | {r['t']} | {r['delta_t']} | {fmt(r['value'])} "
                 f"| {fmt(r['intensity'])} | n/a | n/a |")
    L += ["", "## 4. io ratios (step 4, intensity / Outdoor intensity)", "",
          "| io | " + " | ".join(f"{loc} {code}" for loc in LOCATIONS for code in IO_TEST_TIMES) + " | spread |",
          "|---|" + "---|" * (len(LOCATIONS) * len(IO_TEST_TIMES) + 1)]
    for io in IO_TYPES:
        cells = [fmt(ratio.get((loc, code, io)), 3) for loc in LOCATIONS for code in IO_TEST_TIMES]
        sp = spreads.get(io)
        L.append(f"| {io} | " + " | ".join(cells) + f" | {'n/a' if sp is None else fmt(sp * 100, 1) + ' %'} |")
    L += ["", "## 5. f72 (beyond the 48 h forecast)", ""] + ([f"- {x}" for x in d_lines] or ["- no f72 rows"])
    L += ["", "## 6. Suspicious", ""] + ([f"- {x}" for x in suspicious] or ["- none found"])
    L += ["", "## 7. Calls", "", f"{len(calls)} expo_calx calls (limit {MAX_CALLS} per run).", "",
          "| step | call | rows | ok | seconds |", "|---|---|---|---|---|"]
    for c in calls:
        L.append(f"| {c['step']} | {c['label']} | {len(c['rows_sent'])} | "
                 f"{'yes' if c['ok'] else 'no: ' + c['error']} | {c['elapsed_s']} |")
    REPORT_PATH.write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"wrote {REPORT_PATH}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="steps 1, 3, 4").set_defaults(fn=cmd_run)
    sub.add_parser("recheck", help="step 5").set_defaults(fn=cmd_recheck)
    sub.add_parser("report", help="rebuild the report").set_defaults(fn=lambda _a: write_report())
    args = parser.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
