"""
The everyday forecast page (namrexweather.com/look): one small file with what it needs for any spot, so the page
doesn't have to load the big model maps.

Run by .github/workflows/forecast.yml after namrex.py, and by ensemble.yml after the chance of rain is made.
Writes data/look.json:
  {"made", "lats", "lons", "days": [day the 10am-to-10am rain day starts, ...],
   "rain": [[Namrex AI mm x 10 per point] per day],             the models blended as the main site's map does
   "chance": [[% chance of 1 mm+ per point] per day] or null,   ECMWF's ensemble (ensemble.py)
   "storm": ["0".."5" per point, per day],                       the worse of the two storm models' categories
   "towns": [[name, lat, lon], ...]}
Points run row by row from the north-west, a quarter of a degree apart.
"""
import datetime as dt
import json
import os

import namrex as nx

OUT = os.path.join(nx.DATA, "look.json")
LATS = [round(-23.5 - 0.25 * i, 2) for i in range(29)]    # -23.5 (Biloela) to -30.5 (Armidale)
LONS = [round(147.5 + 0.25 * j, 2) for j in range(27)]    # 147.5 (Injune) to 154 (off the coast)
NDAYS = 10


def weights(models, lead, skill):
    """Namrex AI weights for these models at a lead, as the page's namWeights() works them out."""
    m_ = (skill or {}).get("map") or {}
    src = nx.pick_lead(m_, lead)
    w = {}
    for m in models:
        if src and src.get("w", {}).get(m) is not None:
            w[m] = src["w"][m]
        else:
            w[m] = min(src["w"].values()) if src and src.get("w") else 1.0
    t = sum(w.values())
    return {m: (v / t if t else 1 / len(models)) for m, v in w.items()}


def sample_ll(g, vals, la, lo):
    """A grid's value at a point, in between its own points (vals in its own units); None if off the grid."""
    lats, lons = g["lats"], g["lons"]
    nr, nc = len(lats), len(lons)
    fy, fx = (lats[0] - la) / (lats[0] - lats[1]), (lo - lons[0]) / (lons[1] - lons[0])
    if fy < 0 or fx < 0 or fy > nr - 1 or fx > nc - 1:
        return None
    r, c = min(int(fy), nr - 2), min(int(fx), nc - 2)
    dy, dx = fy - r, fx - c
    v = [vals[r * nc + c], vals[r * nc + c + 1], vals[(r + 1) * nc + c], vals[(r + 1) * nc + c + 1]]
    if any(x is None or x < 0 for x in v):
        return None
    return v[0] * (1 - dy) * (1 - dx) + v[1] * (1 - dy) * dx + v[2] * dy * (1 - dx) + v[3] * dy * dx


def main():
    now = dt.datetime.now(dt.timezone.utc)
    pts = [(la, lo) for la in LATS for lo in LONS]
    models = {m: nx.jload(os.path.join(nx.DATA, fn), None) for m, fn in nx.GRID_MODELS.items()}
    models = {m: f for m, f in models.items() if f and f.get("days")}

    def fresh(f):   # as the main page: a map not updated for about 1 3/4 days is left out until it's fresh again
        try:
            return now - dt.datetime.strptime(f["run"], "%Y-%m-%dT%HZ").replace(tzinfo=dt.timezone.utc) < dt.timedelta(hours=42)
        except Exception:
            return True
    stale = [m for m, f in models.items() if not fresh(f)]
    left = {}
    if stale and len(models) - len(stale) >= 2:
        print(f"look: leaving out {stale} (map out of date)", flush=True)
        left = {m: models[m] for m in stale}
        models = {m: f for m, f in models.items() if m not in stale}
    skill = nx.jload(nx.OUT, {})
    today = nx.today_qld()
    # rain days end at 10am; the first is the one running now (or starting at 10am today)
    first = today + dt.timedelta(days=1) if dt.datetime.now(nx.QLD).hour >= 10 else today
    ends = [(first + dt.timedelta(days=k)).isoformat() for k in range(NDAYS)]
    rain, keep = [], []
    for d in ends:
        have = [m for m, f in models.items() if d in f["days"]]
        if len(have) < 2:
            continue
        hours = (dt.datetime.fromisoformat(d + "T00:00:00+00:00") - now).total_seconds() / 3600
        w = weights(have, nx.lead_band(hours), skill)
        row = []
        for la, lo in pts:
            s = t = 0.0
            for m in have:
                f = models[m]
                v = sample_ll(f, f["mm10"][f["days"].index(d)], la, lo)
                if v is not None:
                    s += w[m] * v
                    t += w[m]
            row.append(round(s / t) if t else -1)
        rain.append(row)
        keep.append(d)
    if not keep:
        print("look: no forecast days")
        return
    starts = [(dt.date.fromisoformat(d) - dt.timedelta(days=1)).isoformat() for d in keep]
    # chance of rain, from the ensemble file if there is one (its days are named by the day they end, like these)
    chance = None
    ens = nx.jload(os.path.join(nx.DATA, "forecast_ens.json"), None)
    if ens and ens.get("p"):
        key = "1" if "1" in ens["p"] else "5"
        chance = []
        for d in keep:
            if d not in ens["days"]:
                chance.append(None)
                continue
            g = ens["p"][key][ens["days"].index(d)]
            chance.append([None if (v := sample_ll(ens, g, la, lo)) is None else round(v) for la, lo in pts])
        chance_thr = int(key)
    # storms: each storm model's worst category that day, the worse of the two (keyed by the day the storms are in)
    storm = []
    sf = [nx.jload(os.path.join(nx.DATA, f"storm_days_{k}.json"), None) for k in ("ecmwf", "gfs")]
    for s in starts:
        row = []
        for la, lo in pts:
            best = 0
            for f in sf:
                if not f or s not in f.get("days", {}):
                    continue
                lats, lons = f["lats"], f["lons"]
                r = round((lats[0] - la) / (lats[0] - lats[1]))
                c = round((lo - lons[0]) / (lons[1] - lons[0]))
                if 0 <= r < len(lats) and 0 <= c < len(lons):
                    best = max(best, int(f["days"][s][r * len(lons) + c]))
            row.append(str(best))
        storm.append("".join(row))
    bom = nx.jload(os.path.join(nx.DATA, "bom_fc.json"), {})
    towns = [[t["name"], t["lat"], t["lon"]] for t in bom.get("towns", [])]
    nx.jsave(OUT, {"made": now.strftime("%Y-%m-%dT%H:%MZ"), "left_out": {m: f.get("run") for m, f in left.items()}, "lats": LATS, "lons": LONS, "days": starts, "rain": rain,
                   "chance": chance, "chance_mm": chance_thr if chance else None, "storm": storm, "towns": towns})
    print(f"look: {len(keep)} days from {starts[0]}, {len(pts)} points, models {sorted(models)}, "
          f"chance {'yes' if chance else 'no'}, {len(towns)} towns")


if __name__ == "__main__":
    main()
