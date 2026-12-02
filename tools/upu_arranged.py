#!/usr/bin/env python3
"""
Monthly list of likely arranged (planned control) UPU visits, with names.

For every UPU imaging request of the month (ultrasound, CT, X-ray by default)
it fetches the request, the patient's history and the visit's transport, and
scores it with control.assess() and the surgical roster, exactly as the live
/api/request/{id}/control check does. Requests of one visit are merged (the
highest score wins). Visits scoring >= control.THRESHOLD are listed.

  fetch    query the running server, resumable; raw data in <out>/cache.jsonl
  report   <out>/arranged.csv and <out>/arranged.md: date and time, patient,
           age, score, reasons, modalities; plus a per-day count
  all      both

A flag is a hint (about 4 in 5 were right on Sep-Oct 2026 ultrasounds), not a
confirmed arrangement.

Privacy: every file written holds patient names. Kept under _testing_/
(gitignored), mode 600, on this machine only. Never publish them.

Credentials: --username/--password, else HYP_USER / HYP_PASS, else
[worklist] username/password from worklist.cfg. Roster: --roster, else
[control] roster from hippobridge.cfg.

Example:
  tools/upu_arranged.py all --month 2026-11
  tools/upu_arranged.py all --month 2026-12 --out _testing_/arranged-2026-12
"""
import argparse
import asyncio
import configparser
import csv
import json
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)
import upu_us_stats as base  # noqa: E402
import control  # noqa: E402

log = base.log
REASON_TEXT = {
    "surgical_discharge": "surgical discharge {days}d ago",
    "recent_discharge": "discharge {days}d ago",
    "surgeon_on_call": "own surgeon on call",
    "recent_upu_visit": "UPU visit {days}d ago",
    "same_team_return": "same team on call as that visit",
    "weekday_morning": "weekday 08-14",
    "fast_request": "request <15 min from arrival",
    "ambulance": "ambulance",
}


def month_days(m):
    y, mo = map(int, m.split("-"))
    d = date(y, mo, 1)
    while d.month == mo:
        yield d
        d += timedelta(days=1)


def private_write(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.chmod(path, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8", newline="")


def load_cache(path):
    cache = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                cache[r["key"]] = r
    return cache


def save_cache(path, cache):
    tmp = path + ".tmp"
    with private_write(tmp) as f:
        for r in cache.values():
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


async def fetch(args):
    import aiohttp
    os.makedirs(args.out, mode=0o700, exist_ok=True)
    path = os.path.join(args.out, "cache.jsonl")
    cache = load_cache(path)
    patients, pres = {}, {}
    t0 = time.monotonic()
    auth = aiohttp.BasicAuth(args.username, args.password)
    async with aiohttp.ClientSession(auth=auth, timeout=aiohttp.ClientTimeout(total=120)) as s:
        g = base.Gentle(s, args.url)
        for d in month_days(args.month):
            for mod in args.labs.split(","):
                params = {"start_date": d.isoformat(), "end_date": d.isoformat(),
                          "lab_id": base.LABS[mod], "limit": 500}
                data = await g.get("/api/schedule", params, args.pause)
                rows = [r for r in (data or {}).get("requests") or []
                        if base.is_ward(r, "UPU") and r.get("status") != "cancelled"]
                new = 0
                for row in rows:
                    key = f"{mod}:{row['request_id']}"
                    if key in cache:
                        continue
                    rq = await g.get(f"/api/request/{row['request_id']}", {}, args.pause)
                    if not rq or rq.get("status") == "error":
                        continue
                    req, pat = rq.get("request") or {}, rq.get("patient") or {}
                    pid = pat.get("id")
                    rec = {"key": key, "mod": mod, "id": row["request_id"],
                           "requested": req.get("date_time"),
                           "section": req.get("section"), "pid": pid,
                           "name": pat.get("name") or row.get("patient_name"),
                           "age": pat.get("age"), "history": [], "transport": ""}
                    if pid:
                        if pid not in patients:
                            p = await g.get(f"/api/patient/{pid}", {}, args.pause)
                            if p is None:
                                continue
                            patients[pid] = p.get("history") or []
                        rec["history"] = patients[pid]
                        rt = control.parse_time(rec["requested"])
                        prid, _ = control.presentation_for(rt, rec["history"]) if rt else (None, None)
                        rec["prid"] = prid
                        if prid:
                            if prid not in pres:
                                pr = await g.get(f"/api/presentation/{prid}", {}, args.pause)
                                pres[prid] = ((pr or {}).get("presentation") or {}).get("transport_type") or ""
                            rec["transport"] = pres[prid]
                    cache[key] = rec
                    new += 1
                if new:
                    save_cache(path, cache)
                log(f"{d} {mod}: {len(rows)} UPU requests, {new} new")
    save_cache(path, cache)
    log(f"Fetch done in {timedelta(seconds=int(time.monotonic() - t0))}: {len(cache)} cached")


def roster_patterns(args):
    if args.roster:
        return args.roster
    cfg = configparser.ConfigParser()
    cfg.read(os.path.join(ROOT, "hippobridge.cfg"))
    return cfg.get("control", "roster", fallback="")


def report(args):
    cache = load_cache(os.path.join(args.out, "cache.jsonl"))
    roster = control.load_roster(roster_patterns(args))
    days = list(month_days(args.month))
    missing = [d for d in days if d not in roster]
    if missing:
        log(f"WARNING: no roster for {len(missing)} day(s) of {args.month}; "
            "surgeon/team points cannot be given on them")
    visits = {}
    for r in cache.values():
        if (r.get("section") or "").strip().upper() != "UPU":
            continue
        rt = control.parse_time(r.get("requested"))
        if not rt or rt.date() not in days:
            continue
        res = control.assess(rt, r.get("history") or [], r.get("transport") or "", roster)
        vkey = r.get("prid") or f"{r.get('pid')}:{rt.date()}"
        v = visits.setdefault(vkey, {"time": rt, "name": r.get("name") or "", "age": r.get("age"),
                                     "score": None, "reasons": [], "mods": set(), "ids": []})
        v["mods"].add(r["mod"].upper())
        v["ids"].append(str(r["id"]))
        v["time"] = min(v["time"], rt)
        if v["score"] is None or res["score"] > v["score"]:
            v["score"], v["reasons"] = res["score"], res["reasons"]
    flagged = sorted((v for v in visits.values() if v["score"] >= control.THRESHOLD),
                     key=lambda v: v["time"])

    def reasons(v):
        return "; ".join(REASON_TEXT.get(x["code"], x["code"]).format(**x) for x in v["reasons"])

    with private_write(os.path.join(args.out, "arranged.csv")) as f:
        w = csv.writer(f)
        w.writerow(["date", "time", "patient", "age", "score", "reasons", "modalities", "request_ids"])
        for v in flagged:
            w.writerow([v["time"].date(), v["time"].strftime("%H:%M"), v["name"], v["age"],
                        v["score"], reasons(v), ",".join(sorted(v["mods"])), " ".join(v["ids"])])
    per_day = Counter(v["time"].date() for v in flagged)
    total_day = Counter(v["time"].date() for v in visits.values())
    with private_write(os.path.join(args.out, "arranged.md")) as f:
        f.write(f"# Likely arranged UPU visits, {args.month}\n\n")
        f.write(f"{len(flagged)} of {len(visits)} UPU imaging visits scored >= "
                f"{control.THRESHOLD} (labs: {args.labs}). A flag is a hint, not a confirmation.\n\n")
        if missing:
            f.write(f"No roster for: {', '.join(str(d) for d in missing)}\n\n")
        f.write("| Date | Time | Patient | Age | Score | Reasons | Mod |\n|---|---|---|---|---|---|---|\n")
        for v in flagged:
            f.write(f"| {v['time']:%Y-%m-%d} | {v['time']:%H:%M} | {v['name']} | {v['age'] or ''} | "
                    f"{v['score']} | {reasons(v)} | {','.join(sorted(v['mods']))} |\n")
        f.write("\n## Per day\n\n| Date | Flagged | Visits |\n|---|---|---|\n")
        for d in days:
            f.write(f"| {d} {d:%a} | {per_day[d]} | {total_day[d]} |\n")
    log(f"{len(flagged)} of {len(visits)} visits flagged -> {args.out}/arranged.csv, arranged.md")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split("\n\n", 1)[1])
    ap.add_argument("stage", choices=("fetch", "report", "all"))
    ap.add_argument("--month", required=True, help="YYYY-MM")
    ap.add_argument("--out", help="default _testing_/arranged-<month>")
    ap.add_argument("--labs", default="us,ct,xr", help="comma-separated of: us, ct, xr")
    ap.add_argument("--roster", help="roster CSV paths/globs (default: hippobridge.cfg)")
    ap.add_argument("--url", default=base.BASE_URL)
    ap.add_argument("--pause", type=float, default=0.2)
    ap.add_argument("--username")
    ap.add_argument("--password")
    args = ap.parse_args()
    args.out = args.out or os.path.join(ROOT, "_testing_", f"arranged-{args.month}")
    if args.stage in ("fetch", "all"):
        u, p = base.worklist_creds()
        args.username = args.username or os.getenv("HYP_USER") or u
        args.password = args.password or os.getenv("HYP_PASS") or p
        asyncio.run(fetch(args))
    if args.stage in ("report", "all"):
        report(args)


if __name__ == "__main__":
    main()
