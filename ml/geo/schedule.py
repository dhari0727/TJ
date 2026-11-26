"""
JourneyAI - fitting a route into real days.

A route is only useful if it can be driven and seen in the time available. This module

  * gets driving distance and time between places from the public OSRM server (OpenStreetMap roads),
    falling back to a straight-line estimate when it cannot be reached,
  * adds a fixed allowance for traffic and parking (there is NO live traffic feed; the response says so),
  * picks stops that fit a day (09:00-19:00) without long hops or mostly-driving days, and
  * returns arrival and leaving times for every stop.

Assumptions are the constants below. Opening hours are not checked.
"""
from itertools import permutations
from math import ceil

DAY_START = 9 * 60          # 09:00
DAY_MINUTES = 600           # ends by 19:00
TRAFFIC = 1.3               # driving time allowance for traffic
PARK_MINUTES = 10           # parking / walking in, per stop
LUNCH_MINUTES = 45
LUNCH_FROM = 12 * 60 + 30
MAX_HOP = 60                # minutes between two stops
MAX_FROM_HOME = 90          # minutes for the first drive out and the last drive back
MAX_DRIVE = 180             # minutes of driving in one day
MAX_DETOUR = 90             # extra driving one stop may add to a day that has other stops
MAX_PER_DAY = 5

VISIT_MINUTES = {"religious": 45, "heritage": 75, "museum": 90, "garden": 45, "nature": 90, "funpark": 180,
                 "beach": 120, "shopping": 60, "attraction": 60, "hotel": 30, "food": 45}

NOTE = ("Times assume a 9:00 start, driving on mapped roads with 30% added for traffic and 10 minutes to park at "
        "each stop. There is no live traffic here and opening hours are not checked: open the route in Google Maps "
        "before you leave.")


def visit_minutes(stop):
    return VISIT_MINUTES.get(stop.get("category"), 60)


def clock(minutes):
    return f"{int(minutes // 60) % 24:02d}:{int(minutes % 60):02d}"


# --------------------------------------------------------------------------- travel times
def matrix(points):
    """points: [(lat, lon)] -> (km, minutes, source). Minutes include the traffic allowance."""
    from ml.geo.places import _cache_get, _cache_put, _http_get, haversine
    key = "osrm:" + ";".join(f"{la:.4f},{lo:.4f}" for la, lo in points)
    data = _cache_get(key, max_age=30 * 86400)
    if not data and 2 <= len(points) <= 90:
        try:
            import json
            coords = ";".join(f"{lo:.5f},{la:.5f}" for la, lo in points)
            raw = json.loads(_http_get("https://router.project-osrm.org/table/v1/driving/" + coords
                                       + "?annotations=duration,distance", timeout=10))
            if raw.get("code") == "Ok":
                data = {"km": raw["distances"], "sec": raw["durations"]}
                _cache_put(key, data)
        except Exception:
            data = None
    n = len(points)
    km = [[0.0] * n for _ in range(n)]
    mins = [[0] * n for _ in range(n)]
    estimated = not data
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            d = data["km"][i][j] if data else None
            s = data["sec"][i][j] if data else None
            if d is None or s is None:                # no road found, or router unavailable
                road = haversine(points[i][0], points[i][1], points[j][0], points[j][1]) * 1.35
                km[i][j] = round(road, 1)
                mins[i][j] = ceil(road / (25 if road < 10 else 40) * 60 * TRAFFIC)
                estimated = True
            else:
                km[i][j] = round(d / 1000.0, 1)
                mins[i][j] = ceil(s / 60.0 * TRAFFIC)
    source = ("estimated from straight-line distance (the road router could not be reached)" if estimated
              else "road distances from OpenStreetMap (OSRM)")
    return km, mins, source


# --------------------------------------------------------------------------- one day
def timeline(order, stops, km, mins, home=0, end=0):
    """Walk the day. order: matrix indexes of stops. Returns (rows, summary)."""
    t, cur, lunched, rows, drive, dist = DAY_START, home, False, [], 0, 0.0
    for i in order:
        leg = mins[cur][i]
        drive += leg
        dist += km[cur][i]
        t += leg + PARK_MINUTES
        if not lunched and t >= LUNCH_FROM:
            t += LUNCH_MINUTES
            lunched = True
        arrive = t
        t += visit_minutes(stops[i])
        rows.append({"mi": i, "leg_km": km[cur][i], "leg_min": leg, "arrive": clock(arrive), "leave": clock(t),
                     "visit_min": visit_minutes(stops[i])})
        cur = i
    back = mins[cur][end] if order else 0
    back_km = km[cur][end] if order else 0.0
    if order and not lunched and t >= LUNCH_FROM:
        t += LUNCH_MINUTES
    t += back
    return rows, {"end_time": clock(t), "end_minutes": t - DAY_START, "return_km": back_km, "return_min": back,
                  "drive_min": drive + back, "km": round(dist + back_km, 1)}


def _fits(order, stops, km, mins):
    cur = 0
    for n, i in enumerate(order):
        if mins[cur][i] > (MAX_FROM_HOME if n == 0 else MAX_HOP):
            return None
        cur = i
    if order and mins[cur][0] > MAX_FROM_HOME:
        return None
    if len(order) > 1:                       # no zig-zags: one far place must not be bolted onto a nearby day
        chain = [0] + order + [0]
        for k in range(1, len(chain) - 1):
            a, i, b = chain[k - 1], chain[k], chain[k + 1]
            if mins[a][i] + mins[i][b] - mins[a][b] > MAX_DETOUR:
                return None
    _, s = timeline(order, stops, km, mins)
    if s["drive_min"] > MAX_DRIVE or s["end_minutes"] > DAY_MINUTES:
        return None
    return s


def plan_day(available, stops, km, mins, value, max_stops=MAX_PER_DAY):
    """Choose and order stops for one day trip from home (index 0). Returns a list of indexes."""
    def worth(order):
        s = _fits(order, stops, km, mins)
        return sum(value[i] for i in order) - s["drive_min"] / 15.0 if s else -1e9

    # grow a day from each possible first stop and keep the best one, so one greedy choice cannot spoil the day
    days = [_grow([c], available, stops, km, mins, value, max_stops) for c in available if _fits([c], stops, km, mins)]
    if not days:
        return []
    order = max(days, key=worth)
    if len(order) > 1:                                   # shortest sensible ordering of the chosen stops
        ok = [(s["drive_min"], list(p)) for p in permutations(order) if (s := _fits(list(p), stops, km, mins))]
        if ok:
            order = min(ok)[1]
    return order


def _grow(order, available, stops, km, mins, value, max_stops):
    while len(order) < min(max_stops, MAX_PER_DAY):
        base = timeline(order, stops, km, mins)[1]["end_minutes"] if order else 0
        best = None
        for c in available:
            if c in order:
                continue
            for pos in range(len(order) + 1):
                trial = order[:pos] + [c] + order[pos:]
                s = _fits(trial, stops, km, mins)
                if s:
                    gain = value[c] ** 2 / max(30, s["end_minutes"] - base)
                    if best is None or gain > best[0]:
                        best = (gain, trial)
        if not best:
            break
        order = best[1]
    return order


def plan_loops(origin, candidates, days, per_day):
    """Day-by-day loops from the origin. -> dict(route, days_plan, total_km, drive_min, matrix, ...)"""
    points = [(origin["lat"], origin["lon"])] + [(c["lat"], c["lon"]) for c in candidates]
    km, mins, source = matrix(points)
    stops = [None] + candidates
    value = [0.0] + [max(0.1, float(c.get("score", 0)) + 1.0) for c in candidates]
    free = list(range(1, len(points)))
    route, days_plan = [], []
    for day in range(1, days + 1):
        order = plan_day(free, stops, km, mins, value, per_day)
        if not order:
            break
        rows, summary = timeline(order, stops, km, mins)
        for row in rows:
            stop = dict(stops[row["mi"]])
            stop.update(row)
            stop["day"] = day
            route.append(stop)
        days_plan.append(dict(summary, day=day, maps_url=directions_url(origin, [stops[i] for i in order], origin)))
        free = [i for i in free if i not in order]
    return {"route": route, "days_plan": days_plan, "km": km, "mins": mins, "source": source,
            "total_km": round(sum(d["km"] for d in days_plan), 1),
            "drive_min": sum(d["drive_min"] for d in days_plan),
            "return_km": days_plan[-1]["return_km"] if days_plan else 0}


def too_far(origin, candidates, plan, limit=3):
    """Well-ranked places left out because getting there would not leave a sensible day."""
    chosen = {s["name"] for s in plan["route"]}
    out = []
    ranked = sorted(range(len(candidates)), key=lambda k: -float(candidates[k].get("score", 0)))
    for k in ranked:
        c, i = candidates[k], k + 1
        if c["name"] in chosen:
            continue
        there = plan["mins"][0][i]
        nearest = min([plan["mins"][s["mi"]][i] for s in plan["route"]] or [there])
        if there > MAX_FROM_HOME or nearest > MAX_HOP:
            out.append({"name": c["name"], "drive_min": there, "km": plan["km"][0][i]})
        if len(out) >= limit:
            break
    return out


def directions_url(origin, stops, end):
    """Google Maps directions for the day (it applies live traffic on the user's side)."""
    from urllib.parse import quote
    p = lambda x: f"{x['lat']:.6f},{x['lon']:.6f}"
    url = f"https://www.google.com/maps/dir/?api=1&travelmode=driving&origin={p(origin)}&destination={p(end)}"
    if stops:
        url += "&waypoints=" + quote("|".join(p(s) for s in stops[:9]), safe=",")
    return url


def timing_block(source):
    return {"source": source, "note": NOTE, "day_start": DAY_START, "day_minutes": DAY_MINUTES,
            "park_minutes": PARK_MINUTES, "lunch_minutes": LUNCH_MINUTES, "lunch_from": LUNCH_FROM}


def compact_matrix(plan_list, extra=()):
    """Sub-matrix for the stops actually shown, so the page can re-time the day after a stop is removed.
    Rewrites each stop's 'mi' to its position in the returned matrix."""
    km, mins = plan_list[0]["km"], plan_list[0]["mins"]
    used = [0]
    for plan in plan_list:
        used += [s["mi"] for s in plan["route"] if s["mi"] not in used]
    used += [e for e in extra if e not in used]
    new = {old: i for i, old in enumerate(used)}
    for plan in plan_list:
        for s in plan["route"]:
            s["mi"] = new[s["mi"]]
    return {"km": [[km[a][b] for b in used] for a in used], "min": [[mins[a][b] for b in used] for a in used]}
