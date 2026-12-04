"""
Google DeepMind's WeatherNext 3 rain forecast map, from Open-Meteo (its ensemble mean, hourly, about 10 km, 15 days).

Run by .github/workflows/forecast.yml. Asks Open-Meteo for each 10am-to-10am Queensland day's rain (00z to 00z) on a
half-degree grid over southern and central Queensland, northern NSW and the sea off the coast, and writes data/forecast_wn3.json in the same layout as
the ECMWF map (forecast.py): {"run", "made", "model", "lats", "lons", "days", "mm10": [[mm x 10 per point] per day],
"total"}. Only fetched about twice a day, slowly (Open-Meteo's free allowance is about 600 point-requests a minute,
and the page's chart and the other jobs share it).
"""
import datetime as dt
import json
import os
import sys
import time

import requests

OUT = os.path.join("data", "forecast_wn3.json")
MODEL_ID = "google_weathernext3_ensemble_mean"
LATS = [round(-21.0 - 0.5 * i, 2) for i in range(25)]      # -21 (Mackay) to -33 (Newcastle)
LONS = [round(144.0 + 0.5 * j, 2) for j in range(27)]      # 144 (Longreach) to 157 (well out to sea)
CHUNK = 10                                                 # points per request (50 took over 2 minutes and timed out)
PAUSE = 4                                                  # seconds between requests
BUDGET = 400                                               # seconds of fetching per run; the rest is picked up next run
PART = os.path.join("data", "wn3_partial.json")            # points fetched so far for the map being built
URLS = ["https://api.open-meteo.com/v1/forecast", "https://ensemble-api.open-meteo.com/v1/ensemble"]
EVERY_H = 11


def fetch(url, points, tries=3):
    params = {"latitude": ",".join(f"{a:.2f}" for a, _ in points), "longitude": ",".join(f"{b:.2f}" for _, b in points),
              "daily": "precipitation_sum", "models": MODEL_ID, "forecast_days": 15, "timezone": "GMT"}
    for attempt in range(tries):
        try:
            t0 = time.time()
            r = requests.get(url, params=params, timeout=(10, 20))
            if r.status_code == 429:   # too many requests: wait out the minute
                print("  busy, waiting a minute", flush=True)
                time.sleep(65)
                continue
            if r.status_code == 400:
                print(f"  {url} refused: {r.text[:200]}", flush=True)
                return None
            r.raise_for_status()
            j = r.json()
            print(f"  {len(points)} points in {time.time() - t0:.0f} s", flush=True)
            return j if isinstance(j, list) else [j]
        except Exception as e:
            print(f"  {str(e)[:120]}", flush=True)
            time.sleep(3 if tries == 1 else 10 * (attempt + 1))
    return None


def main():
    now = dt.datetime.now(dt.timezone.utc)
    part = None
    try:
        part = json.load(open(PART))
        if now - dt.datetime.strptime(part["started"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc) > dt.timedelta(hours=18):
            part = None   # too old: start again
    except Exception:
        part = None
    if part is None and os.path.exists(OUT) and "--force" not in sys.argv:
        try:
            made = dt.datetime.strptime(json.load(open(OUT))["made"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)
            if now - made < dt.timedelta(hours=EVERY_H):
                print(f"WeatherNext 3 map made {made:%d %b %H:%MZ}, not due yet")
                return
        except Exception:
            pass
    pts = [(la, lo) for la in LATS for lo in LONS]
    url = part and part.get("url")
    if not url:
        for u in URLS:   # whichever Open-Meteo address knows the model
            t = fetch(u, pts[:1])
            if t:
                d = t[0].get("daily") or {}
                print(f"  {u}: {[k for k in d if k != 'time']}, {d.get('time', [])[:2]}...", flush=True)
                if any(v is not None for k, v2 in d.items() if k != "time" for v in v2):
                    url = u
                    break
    if not url:
        print("Open-Meteo doesn't have WeatherNext 3 just now")
        return
    print(f"Using {url}", flush=True)
    # The map is built a few runs at a time if need be (Open-Meteo can be slow for this model): what's fetched so
    # far is kept in PART, and the map is written once (nearly) every point has come
    part = part or {"started": now.strftime("%Y-%m-%dT%H:%MZ"), "url": url, "dates": None, "vals": {}}
    vals = {tuple(map(float, k.split(","))): v for k, v in part["vals"].items()}
    dates = part["dates"]
    t_start, fails = time.time(), 0
    todo = [p for p in pts if p not in vals]
    i0 = 0
    # Open-Meteo answers most requests for this model in under a second but leaves some hanging: those are given up
    # after a few seconds and asked again (it stops for this run after 12 in a row, e.g. if Open-Meteo is down)
    while i0 < len(todo):
        if time.time() - t_start > BUDGET or fails >= 12:
            break
        chunk = todo[i0:i0 + CHUNK]
        locs = fetch(url, chunk, tries=1)
        if not locs:
            fails += 1
            continue
        fails = 0
        i0 += CHUNK
        for p, loc in zip(chunk, locs):
            d = loc.get("daily") or {}
            if not d.get("time"):
                continue
            dates = dates or d["time"]
            vals[p] = d.get(f"precipitation_sum_{MODEL_ID}") or d.get("precipitation_sum") or []
        time.sleep(PAUSE)
    if not dates or len(vals) < len(pts) * 0.95:
        os.makedirs("data", exist_ok=True)
        with open(PART, "w") as f:
            json.dump({**part, "dates": dates, "vals": {f"{a},{b}": v for (a, b), v in vals.items()}}, f, separators=(",", ":"))
        print(f"{len(vals)} of {len(pts)} points so far; the rest next run")
        return
    if os.path.exists(PART):
        os.remove(PART)
    today = now.date().isoformat()
    days, mm10 = [], []
    for k, d in enumerate(dates):
        if d < today:   # GMT day d is 10am d to 10am d+1 in Queensland; the one running now is kept
            continue
        col = [vals.get(p, [])[k] if k < len(vals.get(p, [])) else None for p in pts]
        if sum(v is None for v in col) > len(col) * 0.2:   # the model's run doesn't cover this day
            continue
        days.append((dt.date.fromisoformat(d) + dt.timedelta(days=1)).isoformat())
        mm10.append([round(max(v or 0, 0) * 10) for v in col])
    if not days:
        print("No whole days in the WeatherNext 3 data")
        return
    total = [sum(x) for x in zip(*mm10)]
    os.makedirs("data", exist_ok=True)
    with open(OUT, "w") as f:
        json.dump({"run": now.strftime("%Y-%m-%dT%HZ"), "made": now.strftime("%Y-%m-%dT%H:%MZ"),
                   "model": "Google WeatherNext 3 (AI)", "lats": LATS, "lons": LONS, "days": days, "mm10": mm10,
                   "total": total}, f, separators=(",", ":"))
    print(f"Wrote {OUT}: {len(LATS)}x{len(LONS)} points, days {days[0]} to {days[-1]}, "
          f"most in a day {max(max(d) for d in mm10) / 10} mm")


if __name__ == "__main__":
    main()
