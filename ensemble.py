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
THRESH = [1, 5, 10, 25, 50]                                  # (ECMWF's ready-made chances: tpg1 ... tpg50)
SPANS = [3, 7, 9, 15]
CHUNK = 1                                                  # one point per request: bigger requests time out on the ensemble server
PAUSE = 1
EVERY_H = 11


def fetch(points):
    params = {"latitude": ",".join(f"{a:.2f}" for a, _ in points), "longitude": ",".join(f"{b:.2f}" for _, b in points),
              "daily": "precipitation_sum", "models": MODEL, "forecast_days": 15, "timezone": "GMT"}
    for attempt in range(3):
        try:
            r = requests.get(URL, params=params, timeout=60)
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


def from_ecmwf():
    """ECMWF's open data, from its own portal, else the copies it keeps on AWS and Azure (the portal turns people away
    when it's busy). True if written."""
    for src in ("ecmwf", "aws", "azure"):
        try:
            if from_ecmwf_src(src):
                return True
        except Exception as e:
            print(f"ECMWF open data from {src} didn't work ({e})", flush=True)
    return False


def from_ecmwf_src(src):
    """ECMWF's own open data: its ensemble's ready-made chance of more than 1, 5, 10, 25 and 50 mm in 24 hours
    (type "ep", from all 51 runs), for each 10am-to-10am day (24 h windows ending at 00z). Written in the same
    layout as below; no likely range (that needs every run's rain). True if written."""
    import numpy as np
    import eccodes
    from ecmwf.opendata import Client
    client = Client(source=src)
    when = client.latest(type="ep", stream="enfo", param="tpg1", step="336-360")
    # 24-hour windows ending at 00z (10am Queensland): 0-24, 24-48, ... from a 00z run; 12-36, 36-60, ... from a 12z run
    first = 24 if when.hour == 0 else 36
    ranges = [f"{e - 24}-{e}" for e in range(first, 361, 24)]
    params = [f"tpg{t}" for t in THRESH]
    print(f"Getting ECMWF ensemble chance of rain from {src}, {when:%Y-%m-%d %HZ}, {len(ranges)} days", flush=True)
    client.retrieve(date=when.strftime("%Y%m%d"), time=when.hour, type="ep", stream="enfo",
                    param=params, step=ranges, target="ep.grib2")
    fields = {}
    lat_g = lon_g = None
    with open("ep.grib2", "rb") as f:
        while True:
            h = eccodes.codes_grib_new_from_file(f)
            if h is None:
                break
            try:
                name, rng = eccodes.codes_get(h, "shortName"), str(eccodes.codes_get(h, "stepRange"))
                ni, nj = eccodes.codes_get(h, "Ni"), eccodes.codes_get(h, "Nj")
                lat1 = eccodes.codes_get(h, "latitudeOfFirstGridPointInDegrees")
                lon1 = eccodes.codes_get(h, "longitudeOfFirstGridPointInDegrees")
                dlat = eccodes.codes_get(h, "jDirectionIncrementInDegrees")
                dlon = eccodes.codes_get(h, "iDirectionIncrementInDegrees")
                north_first = eccodes.codes_get(h, "jScansPositively") == 0
                vals = eccodes.codes_get_values(h).reshape(nj, ni)
            finally:
                eccodes.codes_release(h)
            if lat_g is None:
                lat_g = lat1 - np.arange(nj) * dlat if north_first else lat1 + np.arange(nj) * dlat
                lon_g = (lon1 + np.arange(ni) * dlon + 180) % 360 - 180
            fields[(name, rng)] = vals
    os.remove("ep.grib2")
    ri = [int(np.argmin(np.abs(lat_g - la))) for la in LATS]
    ci = [int(np.argmin(np.abs(lon_g - lo))) for lo in LONS]
    days, P = [], {str(t): [] for t in THRESH}
    for r in ranges:
        if not all((f"tpg{t}", r) in fields for t in THRESH):
            continue
        end = when + dt.timedelta(hours=int(r.split("-")[1]))
        days.append(end.date().isoformat())           # ends at 00z = 10am Queensland that day
        for t in THRESH:
            g = fields[(f"tpg{t}", r)]
            P[str(t)].append([int(round(float(g[i, j]))) for i in ri for j in ci])
    if not days:
        print("ECMWF ensemble: no days came")
        return False
    now = dt.datetime.now(dt.timezone.utc)
    os.makedirs("data", exist_ok=True)
    with open(OUT, "w") as f:
        json.dump({"run": when.strftime("%Y-%m-%dT%HZ"), "made": now.strftime("%Y-%m-%dT%H:%MZ"),
                   "model": "ECMWF ensemble (open data)", "members": 51, "lats": LATS, "lons": LONS, "days": days,
                   "p": P, "q": None, "span": {}}, f, separators=(",", ":"))
    print(f"Wrote {OUT} from ECMWF open data: {len(LATS) * len(LONS)} points, days {days[0]} to {days[-1]}; "
          f"highest chance of 25 mm+ in a day {max(max(r) for r in P['25'])}%")
    return True


def main():
    if "--om" not in sys.argv:
        try:
            if from_ecmwf():
                return
        except Exception as e:
            print(f"ECMWF open data didn't work ({e}); trying Open-Meteo", flush=True)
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
    miss = 0   # points in a row that didn't come
    for i0 in range(0, len(pts), CHUNK):
        chunk = pts[i0:i0 + CHUNK]
        locs = fetch(chunk)
        if not locs:
            print(f"  points {i0}+ missing", flush=True)
            miss += 1
            if miss >= 4:   # the server's down: keep the old map rather than wait the hour out (14 Dec: 50 min of timeouts)
                print("Open-Meteo's ensemble server isn't answering; keeping the old map")
                return
            continue
        miss = 0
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
