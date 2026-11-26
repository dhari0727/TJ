"""
Day-route planner rules, checked on a hand-made travel table (no network, no services).

  ml/venv/Scripts/python.exe tests/route_test.py
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from ml.geo import schedule as S  # noqa: E402

results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   [{detail}]" if detail and not cond else ""))


def hhmm(t):
    h, m = t.split(":")
    return int(h) * 60 + int(m)


# 0 home | 1,2 next door | 3 a town 55 min east | 4 a famous site 60 min north-west (110 min from 3) | 5 beyond a day
names = ["home", "near A", "near B", "east town", "far north", "too far"]
M = [[0, 3, 5, 55, 60, 140],
     [3, 0, 4, 55, 60, 140],
     [5, 4, 0, 55, 60, 140],
     [55, 55, 55, 0, 110, 150],
     [60, 60, 60, 110, 0, 90],
     [140, 140, 140, 150, 90, 0]]
KM = [[m * 0.8 for m in row] for row in M]
stops = [None] + [{"name": n, "category": "religious"} for n in names[1:]]
value = [0, 5, 4, 8, 9, 20]
everything = [1, 2, 3, 4, 5]

order = S.plan_day(everything, stops, KM, M, value)
_, summary = S.timeline(order, stops, KM, M)
check("a place beyond a day trip is never chosen", 5 not in order, order)
check("two far places in different directions are not combined", not (3 in order and 4 in order), order)
check("no hop is longer than the limit",
      all(M[a][b] <= S.MAX_HOP for a, b in zip(order, order[1:])) and (not order or M[0][order[0]] <= S.MAX_FROM_HOME), order)
check("driving stays within the daily limit", summary["drive_min"] <= S.MAX_DRIVE, summary)
check("the day ends in time", summary["end_minutes"] <= S.DAY_MINUTES, summary)

rows, summary = S.timeline([1, 2, 3], stops, KM, M)
check("first arrival counts the drive and parking", hhmm(rows[0]["arrive"]) == S.DAY_START + 3 + S.PARK_MINUTES, rows[0])
check("times run forwards", all(hhmm(r["arrive"]) < hhmm(r["leave"]) for r in rows)
      and all(hhmm(a["leave"]) < hhmm(b["arrive"]) for a, b in zip(rows, rows[1:])), rows)
visits = sum(r["visit_min"] for r in rows)
check("end time = drive + visits + parking + lunch",
      summary["end_minutes"] == summary["drive_min"] + visits + S.PARK_MINUTES * 3 + S.LUNCH_MINUTES, summary)

check("an isolated far place can still be a day of its own", S.plan_day([3], stops, KM, M, value) == [3])
check("nothing reachable gives an empty day", S.plan_day([5], stops, KM, M, value) == [])
url = S.directions_url({"lat": 22.69, "lon": 72.86}, [{"lat": 22.75, "lon": 73.15}], {"lat": 22.69, "lon": 72.86})
check("Google Maps link carries origin, stop and return",
      "origin=22.690000,72.860000" in url and "waypoints=" in url and "destination=22.690000,72.860000" in url, url)

print(f"\n{sum(results)}/{len(results)} checks passed")
sys.exit(0 if all(results) else 1)
