"""
Model scorecard map: how often each rain model got the day right, square by square, over the season so far.

Run by .github/workflows/forecast.yml after namrex.py, and by namrex-history.yml. Writes data/skill_map.json.

"Right": the forecast fell in the same group as the rain that fell on the gauge-corrected map: dry (under 1 mm),
light (1 to 10), moderate (10 to 25) or heavy (25 mm+). Only days when rain fell or that model forecast rain count,
so a run of dry days every model got right doesn't make them all look good.

Two sources, the same as the Namrex weights (namrex.py):
  * the site's own model maps, kept in data/skill/archive.json, read square by square (about 25 km), and
  * Open-Meteo's past runs at 30 spots across the Downs and SEQ (data/skill/points.json, the season so far, and also
    the UK, German and Japanese models), spread to the squares around them. Days the first source has are not
    counted twice.

Namrex AI is the models blended with the Namrex weights the site had when that forecast was made: from the daily record
of the weights (data/skill/weights_log.json) where there is one, otherwise worked out again from only the rain days that
had been scored by then (the same sums as namrex.py). So it is how Namrex AI actually did, not how today's mix would have.

Also writes each week's scores (rain days ending Monday to Sunday) to data/skill_weeks/<Sunday>.json, in the same layout,
and lists the weeks in skill_map.json ("weeks"), for the page's week-by-week view; each month's (by the day the rain
day ends) to data/skill_months/<YYYY-MM>.json, listed as "months".

Output: {"made", "lats", "lons", "models": [...], "sq": {model: {lead: [[right, counted, over, mm forecast, mm fell] per
square]}}} (the mm added up over the days counted), squares
row by row from the north-west, lead A = forecast made 1-2 days before, B = 3-4 days, C = about 5 days, D = about a week,
E = about two weeks (the site's own maps only: GFS, ECMWF AI and Google AI go that far).
"""
import datetime as dt
import json
import math
import os

import namrex as nx

OUT = os.path.join(nx.DATA, "skill_map.json")
WEEKS = os.path.join(nx.DATA, "skill_weeks")
MONTHS = os.path.join(nx.DATA, "skill_months")
LEAD_DAYS = {"A": 2, "B": 4, "C": 5, "D": 7, "E": 14}   # about how many days before the rain day ends each lead's forecast was made
MAP_MODELS = ["gfs", "ecmwf", "aifs", "wn3"]


def cat(v):
    return 0 if v < 1 else 1 if v < 10 else 2 if v < 25 else 3


def add(acc, k, f, o, w=1.0):
    """One day at one square: f forecast, o observed (mm); w its weight (spots spread to squares)."""
    if f is None or o is None or (f < 1 and o < 1):
        return
    a = acc.setdefault(k, [0.0] * 5)
    cf, co = cat(f), cat(o)
    a[0] += w * (cf == co)
    a[1] += w
    a[2] += w * (cf > co)
    a[3] += w * f      # mm forecast, added up over the days counted
    a[4] += w * o      # mm that fell on those days


def week_of(d):
    """The Sunday ending the Monday-to-Sunday week a rain day (named by the day it ends) falls in."""
    x = dt.date.fromisoformat(d)
    return (x + dt.timedelta(days=6 - x.weekday())).isoformat()


class WeightsThen:
    """The Namrex weights the site had on a given day: the daily record if there is one, else worked out again from
    the rain days scored before that day."""
    def __init__(self):
        self.log = nx.jload(nx.WEIGHTS_LOG, {})
        self.sc = nx.jload(nx.SCORES, {})
        self.pts = nx.jload(nx.POINTS, {"days": {}}).get("days", {})
        self.cache = {}

    def on(self, day):
        if day not in self.cache:
            if day in self.log:
                w = self.log[day]
            else:
                # scores known by then: rain days that had finished (ended before the forecast was made)
                cw = nx.compute_weights({d: v for d, v in self.sc.items() if d < day},
                                        {d: v for d, v in self.pts.items() if d < day})
                w = {k: {b: v["w"] for b, v in cw[k].items()} for k in ("map", "chart")}
            self.cache[day] = w
        return self.cache[day]

    def get(self, kind, b, rain_day):
        made = (dt.date.fromisoformat(rain_day) - dt.timedelta(days=LEAD_DAYS[b])).isoformat()
        w = self.on(made).get(kind, {})
        return w.get(b if b in "ABC" else "C") or w.get("C") or w.get("B") or w.get("A") or {}


def blend(vals, wts):
    """Namrex: the models' forecasts weighted; None unless the models with most of the weight are there."""
    tot = sum(wts.get(m, 0) for m, v in vals.items() if v is not None)
    if tot < 0.6 * sum(wts.values()) or tot <= 0:
        return None
    return sum(wts.get(m, 0) * v for m, v in vals.items() if v is not None) / tot


def main():
    arc = nx.jload(nx.ARCHIVE, {"points": None, "days": {}})
    pts = arc.get("points")
    if not pts:
        print("skill map: no archive yet")
        return
    today = nx.today_qld().isoformat()
    lats = sorted({p[0] for p in pts}, reverse=True)
    lons = sorted({p[1] for p in pts})
    idx = {(p[0], p[1]): i for i, p in enumerate(pts)}
    order = [idx.get((la, lo)) for la in lats for lo in lons]
    acc = {}   # (model, lead, square) -> [right, counted, over]
    accw = {}  # (week, model, lead, square) -> the same, week by week
    wthen = WeightsThen()

    def add2(k, f, o, d):
        add(acc, k, f, o)
        add(accw, (week_of(d),) + k, f, o)
        add(accw, (d[:7],) + k, f, o)   # (months share the table: "2026-11" can't be mistaken for a week's Sunday)
    arc_done = set()   # (model, lead, day) counted from the archive

    # 1. the site's own maps, square by square
    for d, models in sorted(arc["days"].items()):
        if d >= today:
            continue
        o = nx.observed(d)
        if not o:
            continue
        ob = [nx.obs_at(o, la, lo) for la, lo in pts]
        if sum(v is not None for v in ob) < 20:
            continue
        for b in "ABCDE":
            fc = {m: models[m][b]["v"] for m in models if b in models[m]}
            for m, v in fc.items():
                arc_done.add((m, b, d))
                for i, x in enumerate(v):
                    add2((m, b, i), x / 10, ob[i], d)
            w = wthen.get("map", b, d) or {m: 1.0 for m in MAP_MODELS}   # the weights when this forecast was made (D, E: the
            # 5-day weights); before any days were scored, an equal blend
            w = {m: x for m, x in w.items() if m in MAP_MODELS}
            if w and fc:
                for i in range(len(pts)):
                    add2(("namrex", b, i), blend({m: fc[m][i] / 10 if m in fc else None for m in w}, w), ob[i], d)
                arc_done.add(("namrex", b, d))

    # 2. Open-Meteo's past runs at spots, spread to the squares near each spot
    hp = nx.jload(nx.POINTS, {})
    spots = hp.get("spots") or []
    near = []   # per square: [(spot index, weight)] from its nearest spots
    for la, lo in pts:
        ds = sorted((math.hypot(la - s[0], (lo - s[1]) * math.cos(math.radians(la))), j) for j, s in enumerate(spots))[:4]
        if not ds:
            near.append([])
            continue
        if ds[0][0] < 0.05:
            near.append([(ds[0][1], 1.0)])
            continue
        ws = [(j, 1 / d ** 2) for d, j in ds]
        t = sum(w for _, w in ws)
        near.append([(j, w / t) for j, w in ws])
    for d, day in sorted((hp.get("days") or {}).items()):
        so, sf = day.get("so"), day.get("sf")
        if not so or not sf:
            continue
        for b in "ABCDE":
            fc = {m: sf[m][b] for m in sf if b in sf[m]}
            w = wthen.get("chart", b, d) or {m: 1.0 for m in fc}
            if w:
                fc_n = [blend({m: fc[m][j] if m in fc else None for m in w}, w) for j in range(len(spots))]
                if ("namrex", b, d) not in arc_done:
                    fc["namrex"] = fc_n
            for m, v in fc.items():
                if (m, b, d) in arc_done:
                    continue
                spot_acc = {}
                for j in range(len(spots)):
                    add(spot_acc, j, v[j], so[j])
                for i, nb in enumerate(near):
                    for j, wt in nb:
                        if j in spot_acc:
                            for a in (acc.setdefault((m, b, i), [0.0] * 5),
                                      accw.setdefault((week_of(d), m, b, i), [0.0] * 5),
                                      accw.setdefault((d[:7], m, b, i), [0.0] * 5)):
                                for k in range(5):
                                    a[k] += wt * spot_acc[j][k]

    models = [m for m in ["namrex", "aifs", "ecmwf", "gfs", "wn3", "ukmo_seamless", "icon_seamless", "jma_seamless",
                          "bom_access_global"] if any(k[0] == m for k in acc)]
    sq = {}
    for m in models:
        sq[m] = {}
        for b in "ABCDE":
            sq[m][b] = [[round(x, 1) for x in acc.get((m, b, i), [0] * 5)] if i is not None else [0] * 5 for i in order]
    # week by week and month by month: one small file each
    os.makedirs(WEEKS, exist_ok=True)
    os.makedirs(MONTHS, exist_ok=True)
    periods = sorted({k[0] for k in accw})
    weeks = [p for p in periods if len(p) == 10]
    months = [p for p in periods if len(p) == 7]
    for per in periods:
        ms = [m for m in models if any(k[0] == per and k[1] == m for k in accw)]
        psq = {m: {b: [[round(x, 1) for x in accw.get((per, m, b, i), [0] * 5)] if i is not None else [0] * 5
                       for i in order] for b in "ABCDE"} for m in ms}
        if len(per) == 10:
            start, end, path = (dt.date.fromisoformat(per) - dt.timedelta(days=6)).isoformat(), per, os.path.join(WEEKS, f"{per}.json")
        else:
            y, mo = int(per[:4]), int(per[5:])
            nxt = dt.date(y + mo // 12, mo % 12 + 1, 1)
            start, end, path = f"{per}-01", (nxt - dt.timedelta(days=1)).isoformat(), os.path.join(MONTHS, f"{per}.json")
        nx.jsave(path, {"period": per, "from": start, "to": min(end, today), "models": ms, "sq": psq})
    days_arc = sorted({k[2] for k in arc_done})
    days_hist = sorted(d for d, v in (hp.get("days") or {}).items() if v.get("sf"))
    nx.jsave(OUT, {"made": dt.datetime.now(nx.QLD).strftime("%Y-%m-%dT%H:%M+10:00"), "lats": lats, "lons": lons,
                   "models": models, "from": min(days_arc[:1] + days_hist[:1] or [None]) if (days_arc or days_hist) else None,
                   "to": max(days_arc[-1:] + days_hist[-1:]) if (days_arc or days_hist) else None,
                   "spots": len(spots), "weeks": weeks, "months": months, "sq": sq})
    tot = {m: (lambda a: f"{100 * sum(x[0] for x in a) / max(1, sum(x[1] for x in a)):.0f}%")(sq[m]["A"]) for m in models}
    print(f"skill map: {len(lats)}x{len(lons)} squares, {len(days_arc)} map days + {len(days_hist)} spot days; "
          f"right 1-2 days ahead: {tot}")


if __name__ == "__main__":
    main()
