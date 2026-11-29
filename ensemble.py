"""
Chance of rain, from ECMWF's ensemble: its forecast run 51 times with small changes, and how many of those runs give
rain. From Open-Meteo's ensemble API (CC BY 4.0), on a half-degree grid over the Downs, SEQ and around.

Run by .github/workflows/ensemble.yml, twice a day after ECMWF's ensemble runs are out (its own job, as the
ensemble server can be slow). Writes data/forecast_ens.json:
  {"run", "made", "model", "members", "lats", "lons", "days",
   "p": {"5": [[chance % per point] per day], "10": ..., "25": ..., "50": ...},     each 10am-to-10am day
   "q": {"10": [[mm x 10] per day], "50": ..., "90": ...},                         the likely range (10th to 90th
                                                                                    percentile of the runs)
   "span": {"<first day index>:<n days>": {"5": [chance % per point], ...}}}         totals over 3, 7, 9 and 15 days
Days are 00z to 00z (10am to 10am Queensland), named by the day they end, like the other forecast maps.
"""
import datetime as dt
import json
import os
import sys
import time

import requests

OUT = os.path.join("data", "forecast_ens.json")
URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
MODEL = "ecmwf_ifs025"
LATS = [round(-24.0 - 0.5 * i, 2) for i in range(15)]      # -24 (Taroom's north) to -31
LONS = [round(147.5 + 0.5 * j, 2) for j in range(14)]      # 147.5 (Roma's west) to 154 (off the coast)
THRESH = [1, 5, 10, 25, 50]
SPANS = [3, 7, 9, 15]
CHUNK = 5                                                  # points per request (each carries 51 runs; small, as the server can be slow)
PAUSE = 4
EVERY_H = 11


def fetch(points):
    params = {"latitude": ",".join(f"{a:.2f}" for a, _ in points), "longitude": ",".join(f"{b:.2f}" for _, b in points),
              "daily": "precipitation_sum", "models": MODEL, "forecast_days": 15, "timezone": "GMT"}
    for attempt in range(3):
        try:
            r = requests.get(URL, params=params, timeout=240)
            if r.status_code == 429:
                print("  busy, waiting a minute", flush=True)
                time.sleep(65)
                continue
            if r.status_code == 400:
                print(f"  refused: {r.text[:200]}", flush=True)
                return None
            r.raise_for_status()
            j = r.json()
            return j if isinstance(j, list) else [j]
        except Exception as e:
            print(f"  {e}", flush=True)
            time.sleep(10 * (attempt + 1))
    return None


def pct(vals, q):
    v = sorted(vals)
    if not v:
        return None
    k = (len(v) - 1) * q / 100
    i = int(k)
    return v[i] if i + 1 >= len(v) else v[i] + (v[i + 1] - v[i]) * (k - i)


def main():
    now = dt.datetime.now(dt.timezone.utc)
    if os.path.exists(OUT) and "--force" not in sys.argv:
        try:
            made = dt.datetime.strptime(json.load(open(OUT))["made"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)
            if now - made < dt.timedelta(hours=EVERY_H):
                print(f"Chance-of-rain map made {made:%d %b %H:%MZ}, not due yet")
                return
        except Exception:
            pass
    pts = [(la, lo) for la in LATS for lo in LONS]
    runs, dates = {}, None   # point -> [[mm per day] per member]
    for i0 in range(0, len(pts), CHUNK):
        chunk = pts[i0:i0 + CHUNK]
        locs = fetch(chunk)
        if not locs:
            print(f"  points {i0}+ missing", flush=True)
            continue
        for p, loc in zip(chunk, locs):
            d = loc.get("daily") or {}
            if not d.get("time"):
                continue
            dates = dates or d["time"]
            mem = [v for k, v in d.items() if k.startswith("precipitation_sum")]
            if mem:
                runs[p] = mem
        time.sleep(PAUSE)
    if not dates or len(runs) < len(pts) * 0.8:
        print(f"Only {len(runs)} of {len(pts)} points came; keeping the old map")
        return
    today = now.date().isoformat()
    keep = [k for k, d in enumerate(dates) if d >= today]   # GMT day d = 10am d to 10am d+1 Queensland; the one running now is kept
    days = [(dt.date.fromisoformat(dates[k]) + dt.timedelta(days=1)).isoformat() for k in keep]
    nmem = max(len(m) for m in runs.values())
    P = {str(t): [] for t in THRESH}
    Q = {"10": [], "50": [], "90": []}
    for k in keep:
        cols = []
        for p in pts:
            m = runs.get(p)
            cols.append([x[k] for x in m if k < len(x) and x[k] is not None] if m else [])
        for t in THRESH:
            P[str(t)].append([round(100 * sum(v >= t for v in c) / len(c)) if c else -1 for c in cols])
        for q in Q:
            Q[q].append([round(10 * pct(c, int(q))) if c else -1 for c in cols])
    span = {}
    for start in (0, 1):
        for n in SPANS:
            ks = keep[start:start + n]
            if len(ks) < n:
                ks = keep[start:]
            if not ks:
                continue
            out = {}
            for t in THRESH:
                row = []
                for p in pts:
                    m = runs.get(p)
                    if not m:
                        row.append(-1)
                        continue
                    tots = [sum(x[k] for k in ks if k < len(x) and x[k] is not None) for x in m]
                    row.append(round(100 * sum(v >= t for v in tots) / len(tots)))
                out[str(t)] = row
            span[f"{start}:{n}"] = out
    os.makedirs("data", exist_ok=True)
    with open(OUT, "w") as f:
        json.dump({"run": now.strftime("%Y-%m-%dT%HZ"), "made": now.strftime("%Y-%m-%dT%H:%MZ"),
                   "model": "ECMWF ensemble", "members": nmem, "lats": LATS, "lons": LONS, "days": days,
                   "p": P, "q": Q, "span": span}, f, separators=(",", ":"))
    print(f"Wrote {OUT}: {len(runs)} points x {nmem} runs, days {days[0]} to {days[-1]}; "
          f"highest chance of 25 mm+ in a day {max(max(r) for r in P['25'])}%")


if __name__ == "__main__":
    main()
