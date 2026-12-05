"""
Namrex forecast: how well each rain model has been doing lately over the Downs, and the weights that follow from it.

Run by .github/workflows/forecast.yml after the model forecasts are fetched:

  1. archive  Each model run's daily rain (GFS, ECMWF, ECMWF AI, Google WeatherNext 3) over the radar's area is kept in
              data/skill/archive.json, by the day it's for and how far ahead it was made (lead):
              A = the day ends within 2 days of the run, B = 2 to 4 days, C = further out.
  2. score    Once a day is over and its gauge-corrected rain map is in (data/<day>.json, or SILO's map for days
              the radar missed), each model's forecast for it is compared with what fell, square by square.
  3. history  Once a day, Open-Meteo's archive of past runs ("previous runs") for all seven chart models, at 30
              spots across the Downs and SEQ, is scored against the same rain maps for the season so far, so the
              weights don't have to wait months for the site's own archive to build up.
  4. weights  data/skill.json: each model's recent error, for each lead, and its weight in the Namrex blend.

Error: the average difference between forecast and observed rain on a square-root scale (so a 5 mm miss on a dry
day counts for more than on a 60 mm day, and big storms don't swamp everything), over the days with rain or rain
forecast. Weight: in proportion to 1 / error cubed (since Nov 2026; it was 1 / error, which kept the models too close),
with a smaller say for models well behind the best (half if 10-20% worse, a fifth if more), shrunk towards equal weights until there are enough rain days
(K_SHRINK), and never under MIN_W. A model newly added, with no rain days scored yet, counts the same as the
others until it has some (its weight then moves with its own record).
"""
import datetime as dt
import json
import math
import os
import sys
import time

import numpy as np
import requests

DATA = "data"
SKILL_DIR = os.path.join(DATA, "skill")
ARCHIVE = os.path.join(SKILL_DIR, "archive.json")
SCORES = os.path.join(SKILL_DIR, "scores.json")          # the site's own gridded forecasts, scored
POINTS = os.path.join(SKILL_DIR, "points.json")          # Open-Meteo past runs at spots, scored
OUT = os.path.join(DATA, "skill.json")
QLD = dt.timezone(dt.timedelta(hours=10))
BOX = (-29.5, -25.0, 149.5, 153.5)                         # south, north, west, east: inside the radar maps
GRID_MODELS = {"gfs": "forecast_gfs.json", "ecmwf": "forecast.json", "aifs": "forecast_aifs.json",
               "wn3": "forecast_wn3.json"}                   # wn3: Google DeepMind's WeatherNext 3 (half-degree grid)
OM_IDS = {"gfs": "gfs_seamless", "ecmwf": "ecmwf_ifs025", "aifs": "ecmwf_aifs025_single", "bom_access_global": "bom_access_global",
          "ukmo_seamless": "ukmo_seamless", "icon_seamless": "icon_seamless", "jma_seamless": "jma_seamless", "wn3": "google_weathernext3_ensemble_mean"}
OM_LEAD = {"A": 1, "B": 2, "C": 4, "D": 7}                # previous_dayN for each lead bucket (D: a week ahead, for the scorecard map)
KEEP_DAYS = 75
WINDOW = 45                                               # days of scores the weights are worked out from
K_SHRINK = 8                                              # rain days before the scores count as much as equal weights
MIN_W = 0.08
SEASON_START = "2026-10-01"


def jload(p, default):
    try:
        return json.load(open(p))
    except (OSError, ValueError):
        return default


def jsave(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(obj, f, separators=(",", ":"))


def today_qld():
    return dt.datetime.now(QLD).date()


def bucket(hours):
    """Scoring buckets: A 1-2 days ahead, B 2-4, C 4-6 1/2 (to 10 Dec 2026, C took everything past 4 days)."""
    return "A" if hours <= 48 else "B" if hours <= 96 else "C" if hours <= 156 else None


def lead_band(hours):
    """Which weights a forecast day uses: A 1-2 days ahead, B 2-4, C 4-6 1/2, D 6 1/2-11 (the 7 and 9-day views,
    from the forecasts scored about a week ahead), E 11+ (the 15-day view, from those scored about two weeks ahead).
    Kept the same as leadOf() on the page."""
    return "A" if hours <= 48 else "B" if hours <= 96 else "C" if hours <= 156 else "D" if hours <= 264 else "E"


LEADS = ("A", "B", "C", "D", "E")
FALLBACK = {"A": "ABC", "B": "BCA", "C": "CBDA", "D": "DCEB", "E": "EDC"}   # a lead without weights yet borrows the nearest


def pick_lead(weights_by_lead, b):
    for x in FALLBACK.get(b, b):
        if weights_by_lead.get(x):
            return weights_by_lead[x]
    return None


def long_bucket(hours):
    """D = about a week ahead, E = about two weeks: for the 7, 9 and 15-day weights and the scorecard map (skillmap.py)."""
    return "D" if 156 <= hours < 180 else "E" if 312 <= hours < 360 else None


# ------------------------------------------------------------------ observed rain
_obs_cache = {}


def observed(day):
    """The finished rain map for a day (to 9am that day): the gauge-corrected radar map, else SILO's. None if neither."""
    if day in _obs_cache:
        return _obs_cache[day]
    m = None
    for p in (os.path.join(DATA, f"{day}.json"), os.path.join(DATA, "silo", f"{day}.json")):
        if os.path.exists(p):
            m = jload(p, None)
            if m and m.get("grid"):
                break
            m = None
    if m:
        s, w, n, e = m["bounds"]
        W, H = m["grid_w"], m["grid_h"]
        merc = lambda a: math.log(math.tan(math.pi / 4 + a * math.pi / 360))
        rows = np.array([360 / math.pi * math.atan(math.exp(merc(n) - (r + .5) / H * (merc(n) - merc(s)))) - 90 for r in range(H)])
        cols = np.array([w + (c + .5) / W * (e - w) for c in range(W)])
        g = np.array(m["grid"], dtype=float).reshape(H, W)
        g[g < 0] = np.nan
        m = {"rows": rows, "cols": cols, "g": g / 10}
    _obs_cache[day] = m
    return m


def obs_at(o, lat, lon, half=0.125):
    """Average observed rain over a model square (about 25 km) around a point; None where the map has nothing."""
    r = np.where(np.abs(o["rows"] - lat) <= half)[0]
    c = np.where(np.abs(o["cols"] - lon) <= half)[0]
    if not len(r) or not len(c):
        return None
    v = o["g"][np.ix_(r, c)]
    if np.isnan(v).mean() > .5:
        return None
    return float(np.nanmean(v))


def err(f, o):
    return abs(math.sqrt(max(f, 0)) - math.sqrt(max(o, 0)))


def sample(f, vals, points):
    """A grid's values (mm x 10) read at other points, in between its own points; None if any point is off the grid."""
    lats, lons = f["lats"], f["lons"]
    nr, nc = len(lats), len(lons)
    dlat, dlon = lats[0] - lats[1], lons[1] - lons[0]
    out = []
    for la, lo in points:
        fy, fx = (lats[0] - la) / dlat, (lo - lons[0]) / dlon
        if fy < 0 or fx < 0 or fy > nr - 1 or fx > nc - 1:
            return None
        r, c = min(int(fy), nr - 2), min(int(fx), nc - 2)
        dy, dx = fy - r, fx - c
        v = (vals[r * nc + c] * (1 - dy) * (1 - dx) + vals[r * nc + c + 1] * (1 - dy) * dx
             + vals[(r + 1) * nc + c] * dy * (1 - dx) + vals[(r + 1) * nc + c + 1] * dy * dx)
        out.append(round(v))
    return out


# ------------------------------------------------------------------ 1. archive the gridded forecasts
def archive():
    arc = jload(ARCHIVE, {"points": None, "days": {}})
    for m, fn in GRID_MODELS.items():
        f = jload(os.path.join(DATA, fn), None)
        if not f or not f.get("mm10"):
            continue
        lats, lons = f["lats"], f["lons"]
        ri = [i for i, la in enumerate(lats) if BOX[0] <= la <= BOX[1]]
        ci = [j for j, lo in enumerate(lons) if BOX[2] <= lo <= BOX[3]]
        pts = [[lats[i], lons[j]] for i in ri for j in ci]
        if arc["points"] is None:
            arc["points"] = pts
        regrid = pts != arc["points"]   # a different grid (WeatherNext 3): read it at the archive's points
        run = dt.datetime.strptime(f["run"], "%Y-%m-%dT%HZ").replace(tzinfo=dt.timezone.utc)
        nl = len(lons)
        for k, d in enumerate(f["days"]):
            end = dt.datetime.fromisoformat(d + "T00:00:00+00:00")   # forecast days end at 00 UTC (10am Qld)
            hours = (end - run).total_seconds() / 3600
            if hours < 12:
                continue
            b = bucket(hours)
            vals = sample(f, f["mm10"][k], arc["points"]) if regrid else [f["mm10"][k][i * nl + j] for i in ri for j in ci]
            if vals is None:
                continue
            slot = arc["days"].setdefault(d, {}).setdefault(m, {})
            # the latest run that's still in this lead bucket stands for it
            for bb in (b, long_bucket(hours)):
                if bb and (bb not in slot or slot[bb]["run"] <= f["run"]):
                    slot[bb] = {"run": f["run"], "v": vals}
    cut = (today_qld() - dt.timedelta(days=KEEP_DAYS)).isoformat()
    arc["days"] = {d: v for d, v in arc["days"].items() if d >= cut}
    jsave(ARCHIVE, arc)
    print(f"archive: {len(arc['days'])} days kept", flush=True)


# ------------------------------------------------------------------ 2. score the gridded forecasts
def score():
    arc = jload(ARCHIVE, {"points": None, "days": {}})
    sc = jload(SCORES, {})
    done_by = today_qld().isoformat()
    for d, models in arc["days"].items():
        if d >= done_by or d in sc:
            continue
        o = observed(d)
        if not o:
            continue
        ob = [obs_at(o, la, lo) for la, lo in arc["points"]]
        keep = [i for i, v in enumerate(ob) if v is not None]
        if len(keep) < 20:
            continue
        day = {"obs": round(sum(ob[i] for i in keep) / len(keep), 2), "m": {}, "fc": {}}
        for m, slots in models.items():
            for b, s in slots.items():
                f = [s["v"][i] / 10 for i in keep]
                day["m"].setdefault(m, {})[b] = round(sum(err(f[k], ob[i]) for k, i in enumerate(keep)) / len(keep), 3)
                day["fc"].setdefault(m, {})[b] = round(sum(f) / len(f), 2)
        sc[d] = day
        print(f"  scored {d}: observed {day['obs']} mm average, errors {day['m']}", flush=True)
    jsave(SCORES, {d: v for d, v in sc.items() if d >= (today_qld() - dt.timedelta(days=KEEP_DAYS)).isoformat()})


# ------------------------------------------------------------------ 3. Open-Meteo past runs at spots
def history(force=False):
    pts = jload(POINTS, {"made": None, "days": {}})
    if pts.get("made") == today_qld().isoformat() and not force:
        print("history: already done today", flush=True)
        return
    spots = [(round(la, 2), round(lo, 2)) for la in np.arange(-29.25, -25.4, 0.75) for lo in np.arange(150.0, 153.1, 0.75)]
    start = max(dt.date.fromisoformat(SEASON_START), today_qld() - dt.timedelta(days=WINDOW + 5))
    end = today_qld() - dt.timedelta(days=1)
    days = [(start + dt.timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
    days = [d for d in days if observed(d)]
    if not days:
        print("history: no observed days", flush=True)
        return
    q0 = (dt.date.fromisoformat(days[0]) - dt.timedelta(days=1)).isoformat()
    vars_ = [f"precipitation_previous_day{n}" for n in sorted(set(OM_LEAD.values()))]
    # day d (to 10am Qld) = the hours stamped after 00 UTC the day before, up to 00 UTC on d
    fc = {}   # (model, bucket, day) -> [forecast at each spot or None]
    for mk, mid in OM_IDS.items():
        for i0 in range(0, len(spots), 3):   # a few spots at a time: Open-Meteo is slow with big requests
            chunk = spots[i0:i0 + 3]
            params = {"latitude": ",".join(str(a) for a, _ in chunk), "longitude": ",".join(str(b) for _, b in chunk),
                      "hourly": ",".join(vars_), "models": mid, "start_date": q0, "end_date": days[-1], "timezone": "GMT"}
            j = None
            for attempt in range(3):
                try:
                    r = requests.get("https://previous-runs-api.open-meteo.com/v1/forecast", params=params, timeout=180)
                    if r.status_code == 400:
                        print(f"  {mk}: not available ({r.text[:120]})", flush=True)
                        break
                    r.raise_for_status()
                    j = r.json()
                    break
                except Exception as e:
                    print(f"  {mk}: {e}", flush=True)
                    time.sleep(5 * (attempt + 1))
            if j is None:
                print(f"  {mk}: gave up on spots {i0}+", flush=True)
                continue
            locs = j if isinstance(j, list) else [j]
            for si, loc in enumerate(locs):
                h = loc.get("hourly") or {}
                times = h.get("time") or []
                for b, n in OM_LEAD.items():
                    vals = h.get(f"precipitation_previous_day{n}")
                    if vals is None:
                        continue
                    acc = {}
                    for t, v in zip(times, vals):
                        if v is None:
                            continue
                        tt = dt.datetime.fromisoformat(t)
                        d = (tt - dt.timedelta(minutes=1)).date() + dt.timedelta(days=1)   # hour ending 00:00 belongs to that day
                        acc.setdefault(d.isoformat(), []).append(v)
                    for d in days:
                        a = acc.get(d)
                        lst = fc.setdefault((mk, b, d), [None] * len(spots))
                        if a and len(a) >= 20:
                            lst[i0 + si] = sum(a)
            time.sleep(1)
    out = {"made": today_qld().isoformat(), "spots": spots, "days": {}}
    for d in days:
        o = observed(d)
        ob = [obs_at(o, la, lo) for la, lo in spots]
        day = {"obs": None, "m": {}, "fc": {}, "sf": {},   # sf, so: each spot's forecast and observed rain, for the scorecard map (skillmap.py)
               "so": [None if v is None else round(v, 1) for v in ob]}
        have = [i for i, v in enumerate(ob) if v is not None]
        if len(have) < 10:
            continue
        day["obs"] = round(sum(ob[i] for i in have) / len(have), 2)
        for (mk, b, dd), lst in fc.items():
            if dd != d:
                continue
            use = [i for i in have if lst[i] is not None]
            if len(use) < 10:
                continue
            day["m"].setdefault(mk, {})[b] = round(sum(err(lst[i], ob[i]) for i in use) / len(use), 3)
            day["fc"].setdefault(mk, {})[b] = round(sum(lst[i] for i in use) / len(use), 2)
            day["sf"].setdefault(mk, {})[b] = [None if v is None else round(v, 1) for v in lst]
        if day["m"]:
            out["days"][d] = day
    jsave(POINTS, out)
    print(f"history: {len(out['days'])} days scored at {len(spots)} spots for "
          f"{sorted({m for v in out['days'].values() for m in v['m']})}", flush=True)


# ------------------------------------------------------------------ 4. weights
def finish(stats, models, n):
    """Weights from each model's (average error, rain days scored). A model with few or no scored days is pulled
    towards an equal share, and one with none counts the same as the others until it has some."""
    eq = 1 / len(models)
    raw = {m: 1 / max(stats[m][0], .05) ** 3 for m in stats}   # 1 / error cubed: the better models count clearly more
    # a smaller say for the models well behind the best: full within 10% of the best model's error, half for 10-20%
    # worse, a fifth beyond that (tested on the season's rain days: as good or slightly better at every lead)
    if stats:
        known = [m for m in stats if stats[m][1] >= K_SHRINK] or list(stats)   # (a model with few days scored can't set the bar)
        best = min(max(stats[m][0], .05) for m in known)
        for m in stats:
            r = max(stats[m][0], .05) / best
            raw[m] *= 1.0 if r <= 1.10 else 0.5 if r <= 1.20 else 0.2
    tot = sum(raw.values()) or 1
    w = {}
    for m in models:
        k = stats[m][1] if m in stats else 0
        share = raw[m] / tot * len(stats) / len(models) if m in stats else eq
        w[m] = max(MIN_W, (k * share + K_SHRINK * eq) / (k + K_SHRINK))
    t2 = sum(w.values())
    return {"n": n, "nm": {m: stats[m][1] for m in stats}, "mae": {m: round(stats[m][0], 3) for m in stats},
            "w": {m: round(x / t2, 3) for m, x in w.items()}}


def weights_from(days, models, b):
    """Each model's average error over the recent rain days (the days the established models all have a score for),
    and the weights. A model added later (fewer scores) is scored on the days it has."""
    recent = sorted(days)[-WINDOW:]
    cnt = {m: sum(1 for d in recent if b in (days[d]["m"].get(m) or {})) for m in models}
    top = max(cnt.values() or [0])
    core = [m for m in models if cnt[m] and cnt[m] >= 0.6 * top]
    if not core:
        return None
    use = []
    for d in recent:
        v = days[d]
        if not all(b in (v["m"].get(m) or {}) for m in core):
            continue
        wet = (v.get("obs") or 0) >= 0.5 or any((v["fc"].get(m) or {}).get(b, 0) >= 1 for m in models)
        if wet:
            use.append(v)
    if not use:
        return None
    stats = {}
    for m in models:
        e = [v["m"][m][b] for v in use if b in (v["m"].get(m) or {})]
        if e:
            stats[m] = (sum(e) / len(e), len(e))
    return {**finish(fair(stats, use, core, b), models, len(use)), "ratio": ratios(use, core, b)}


def core_err(v, core, b):
    e = [v["m"][m][b] for m in core if b in (v["m"].get(m) or {})]
    return sum(e) / len(e) if e else None


def ratios(use, core, b):
    """For a model scored on fewer days than the others (added later): its error over the core models' error on the
    SAME days. A model's plain average over 1-2 easy dry days would otherwise look far better than the others'
    average over weeks that include the big wet days (Google AI got 58% from one dry day in Dec 2026)."""
    out = {}
    ms = {m for v in use for m in v["m"] if b in v["m"][m]} - set(core)
    for m in ms:
        a = c = 0.0
        for v in use:
            x, y = (v["m"].get(m) or {}).get(b), core_err(v, core, b)
            if x is not None and y:
                a += x; c += y
        if c:
            out[m] = (a / c, sum(1 for v in use if b in (v["m"].get(m) or {})))
    return out


def fair(stats, use, core, b):
    """Each later-added model's error put on the same footing as the core models': its ratio on shared days times
    the core models' average error over all the days."""
    r = ratios(use, core, b)
    if not r:
        return stats
    ce = [core_err(v, core, b) for v in use]
    ce = [x for x in ce if x is not None]
    if not ce:
        return stats
    avg = sum(ce) / len(ce)
    return {**stats, **{m: (k * avg, n) for m, (k, n) in r.items() if m in stats}}


WEIGHTS_LOG = os.path.join(DATA, "skill", "weights_log.json")   # the weights in use each day: {day: {"map": {lead: w}, "chart": ...}}


def compute_weights(sc, pts):
    """The map and chart weights from these scored days (site scores sc, spot scores pts): {"map": {lead: ...},
    "chart": {lead: ...}}. Used for today's weights, and with only the days scored before some earlier day for the
    weights the site had then (skillmap.py scores Namrex AI with the weights it had when each forecast was made)."""
    out = {"map": {}, "chart": {}}
    grid_models = list(GRID_MODELS)
    for b in LEADS:
        # map: the site's own gridded forecasts once there are enough of them, otherwise the spot scores for the same models
        g = weights_from(sc, grid_models, b)
        p = weights_from(pts, grid_models, b)
        pick, source = (g, "site") if g and g["n"] >= 10 else ((p, "spots") if p else (g, "site"))
        if g and p and g["n"] < 10:   # both: the spot scores carry the weights until the site's own archive builds up
            stats = {}
            for m in grid_models:
                a, c = (g["mae"].get(m), g["nm"].get(m, 0)), (p["mae"].get(m), p["nm"].get(m, 0))
                if a[1] + c[1]:
                    stats[m] = (((a[0] or 0) * a[1] + (c[0] or 0) * c[1]) / (a[1] + c[1]), a[1] + c[1])
            # a model only the site has scored (fewer days): by its ratio to the others on the days it has, times the
            # others' combined average, rather than its own few days against their many
            full = [m for m in stats if stats[m][1] >= 0.6 * max(x[1] for x in stats.values())]
            if full:
                avg = sum(stats[m][0] * stats[m][1] for m in full) / sum(stats[m][1] for m in full)
                for m in list(stats):
                    if m in full:
                        continue
                    if m in g.get("ratio", {}):
                        stats[m] = (g["ratio"][m][0] * avg, stats[m][1])
                    else:   # no other model scored on its days to compare with: an even share until there is
                        del stats[m]
            pick, source = finish(stats, grid_models, g["n"] + p["n"]), "both"
        if pick:
            out["map"][b] = {**{k: v for k, v in pick.items() if k != "ratio"}, "source": source}
        # chart: every model with spot scores for this lead
        have = sorted({m for v in pts.values() for m in v["m"] if b in v["m"][m]})
        counts = {m: sum(1 for v in pts.values() if b in (v["m"].get(m) or {})) for m in have}
        have = [m for m in have if counts[m] >= 0.6 * max(counts.values() or [0])]
        c = weights_from(pts, have, b) if len(have) >= 2 else None
        if c:
            out["chart"][b] = {k: v for k, v in c.items() if k != "ratio"}
    return out


def weights():
    sc = jload(SCORES, {})
    pts = jload(POINTS, {"days": {}}).get("days", {})
    out = {"made": dt.datetime.now(QLD).strftime("%Y-%m-%dT%H:%M+10:00"), "window": WINDOW, **compute_weights(sc, pts),
           "recent": []}
    # keep a record of the weights in use each day, so Namrex AI's past forecasts can be scored as they were made
    try:
        lg = jload(WEIGHTS_LOG, {})
        lg[today_qld().isoformat()] = {k: {b: v["w"] for b, v in out[k].items()} for k in ("map", "chart")}
        jsave(WEIGHTS_LOG, dict(sorted(lg.items())[-400:]))
    except Exception as e:
        print(f"weights log: {e}", flush=True)
    # the last few rain days, for the track record on the page (lead A: the day before)
    src = {**pts, **sc}
    for d in sorted(src)[-14:]:
        v = src[d]
        out["recent"].append({"day": d, "obs": v.get("obs"), "fc": {m: x.get("A") for m, x in v["fc"].items() if "A" in x}})
    jsave(OUT, out)
    for b, v in out["map"].items():
        print(f"weights {b} ({v['n']} rain days, {v['source']}): {v['w']}  errors {v['mae']}", flush=True)
    for b, v in out["chart"].items():
        print(f"chart weights {b} ({v['n']} rain days): {v['w']}", flush=True)


if __name__ == "__main__":
    steps = [a for a in sys.argv[1:] if not a.startswith("--")] or ["archive", "score", "weights"]   # history: its own daily job
    for s in steps:
        try:
            {"archive": archive, "score": score, "history": lambda: history("--force" in sys.argv), "weights": weights}[s]()
        except KeyError:
            pass
        except Exception as e:   # one step failing shouldn't stop the rest (or the forecast job)
            print(f"{s} failed: {type(e).__name__}: {e}", flush=True)
