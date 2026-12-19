"""
Adds gauge readings sent from the page's "Add gauge readings" form (as a GitHub issue) to my_gauges.csv.

Run by .github/workflows/gauge-readings.yml, only for issues opened by the repository owner. The issue body is in
the BODY environment variable; each reading is a line "date,name,,,mm" (date = the morning of the 9am reading).
A reading for a gauge and day already in the file replaces the old one. A "pos,<name>,<lat>,<lon>" line saves that gauge's position in gauge_positions.json (public; the
radar job uses it to correct the map but shows no dot for it). Writes a short report to report.md
for the reply on the issue (which is public, so it names gauges and readings only).
"""
import datetime as dt
import json
import os
import re

CSV = "my_gauges.csv"
POS = "gauge_positions.json"
LINE = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})\s*,\s*([^,#\n]{1,60}?)\s*,\s*,\s*,\s*(\d{1,3}(?:\.\d{1,2})?)\s*$")
ENC = "gauge_positions.enc"
# a position from the page, locked so only the radar job can read it: enc,<name>,<sender's key>.<iv>.<locked [lat, lon]>
ENC_LINE = re.compile(r"^\s*enc\s*,\s*([^,#\n\t]{1,60}?)\s*,\s*([A-Za-z0-9_-]{80,100}\.[A-Za-z0-9_-]{16}\.[A-Za-z0-9_-]{20,120})\s*$")
POS_LINE = re.compile(r"^\s*pos\s*,\s*([^,#\n]{1,60}?)\s*,\s*(-?\d{1,3}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)\s*$")


def site_key(name):   # as in radar.py: case, spacing and a "(DDCGI)" tag don't matter
    return " ".join(name.lower().replace("(ddcgi)", "").split())


def same_key(name):   # for replacing an earlier reading: "Brookstead" and "Brookstead (DDCGI)" are different gauges
    return " ".join(name.lower().split())


def main():
    body = os.environ.get("BODY", "")
    issue = os.environ.get("ISSUE", "?")
    today = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=10)).date()
    new, bad, saved, failed, locked = [], [], [], [], []
    pos_new = {}
    positions = json.load(open(POS)) if os.path.exists(POS) else {}
    for raw in body.splitlines():
        pm = POS_LINE.match(raw)
        if pm:   # a new gauge's position: saved in gauge_positions.json (used to correct the map; no dot is shown)
            la, lo = float(pm.group(2)), float(pm.group(3))
            if -45 < la < -9 and 110 < lo < 160:
                pos_new[" ".join(pm.group(1).split())] = [round(la, 5), round(lo, 5)]
            else:
                failed.append(pm.group(1).strip())
            continue
        em = ENC_LINE.match(raw)
        if em:   # locked: only the name can be read here
            locked.append((" ".join(em.group(1).split()), em.group(2)))
            continue
        if not raw.strip() or raw.strip().startswith(("#", "<!--", ">")) or "," not in raw:
            continue
        m = LINE.match(raw)
        if not m:
            bad.append(raw.strip()[:80])
            continue
        day, name, mm = m.group(1), " ".join(m.group(2).split()), float(m.group(3))
        try:
            d = dt.date.fromisoformat(day)
        except ValueError:
            bad.append(raw.strip()[:80])
            continue
        if not (today - dt.timedelta(days=60) <= d <= today + dt.timedelta(days=1)) or mm > 600:
            bad.append(raw.strip()[:80])
            continue
        new.append((day, name, mm))
    lines = open(CSV).read().splitlines() if os.path.exists(CSV) else []
    replaced = 0
    if new:
        keys = {(day, same_key(name)) for day, name, _ in new}
        kept = []
        for ln in lines:
            parts = [x.strip() for x in ln.split(",")]
            if len(parts) == 5 and not ln.startswith("#") and (parts[0], same_key(parts[1])) in keys:
                replaced += 1
                continue
            kept.append(ln)
        days = sorted({d for d, _, _ in new})
        kept.append(f"# {', '.join(days)}: entered on the page (issue #{issue})")
        kept += [f"{day},{name},,,{mm:g}" for day, name, mm in new]
        with open(CSV, "w") as f:
            f.write("\n".join(kept) + "\n")
    if locked:
        fresh = not os.path.exists(ENC) or os.path.getsize(ENC) == 0
        with open(ENC, "a", encoding="utf-8") as f:
            if fresh:
                f.write("# Gauge positions sent from the page, locked: only the radar job (with the GAUGE_KEY secret) can read them.\n")
            for name, blob in locked:
                f.write(f"{name}\t{blob}\n")
        saved = sorted({n for n, _ in locked})
    if pos_new:
        positions.update(pos_new)
        with open(POS, "w") as f:
            json.dump(positions, f, indent=1, sort_keys=True)
            f.write("\n")
        saved = sorted(set(saved) | set(pos_new))
    secret = set()
    for var in ("PRIVATE_GAUGES", "PRIVATE_GAUGES_EXTRA", "GAUGE_POSITIONS"):
        try:
            secret |= {site_key(k) for k in json.loads(os.environ.get(var) or "{}")}
        except (ValueError, TypeError):
            pass
    secret |= {site_key(k) for k in positions}
    if os.path.exists(ENC):
        secret |= {site_key(ln.split("\t")[0]) for ln in open(ENC, encoding="utf-8") if "\t" in ln and not ln.startswith("#")}
    # as in the radar job: a plain name that is also a DDCGI gauge's ("Brookstead" beside "Brookstead (DDCGI)") is a
    # different gauge and can't use the DDCGI gauge's position
    ddcgi = {site_key(ln.split(",")[1]) for ln in lines if ln.count(",") == 4 and "(ddcgi)" in ln.split(",")[1].lower()}
    unplaced = sorted({name for _, name, _ in new if site_key(name) not in secret
                       or (site_key(name) in ddcgi and "(ddcgi)" not in name.lower())})
    out = []
    if new:
        out.append(f"Added {len(new)} reading{'s' if len(new) != 1 else ''}"
                   + (f" ({replaced} replaced an earlier reading)" if replaced else "") + ":")
        out += [f"- {day}: {name} {mm:g} mm" for day, name, mm in new]
        out.append("")
        out.append("The radar job is re-running now, so the map is re-corrected in a few minutes.")
    elif not saved:
        out.append("No readings found in this issue, so nothing was added.")
    if saved:
        out.append("")
        out.append(f"Saved the position for: {', '.join(saved)}. It's used to correct the map from the next run (listed in the gauge table, no dot on the map).")
    if failed:
        out.append("")
        out.append(f"Couldn't save the position for: {', '.join(failed)}.")
    if unplaced:
        out.append("")
        out.append(f"No saved position yet for: {', '.join(unplaced)}. These show in the gauge table but can't correct "
                   "the map until the owner adds the position (from the email) to the private gauge list.")
    if bad:
        out.append("")
        out.append("Couldn't read these lines (left out): " + "; ".join(f"`{b}`" for b in bad[:10]))
    open("report.md", "w").write("\n".join(out) + "\n")
    open(os.environ.get("GITHUB_OUTPUT", "/dev/null"), "a").write(f"added={len(new) + len(saved)}\n")
    print("\n".join(out))


if __name__ == "__main__":
    main()
