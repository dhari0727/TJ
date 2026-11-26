"""
JourneyAI — versatile "nearby places" via OpenStreetMap (free, no API key).

Works for ANY location the user types (Anand, Ahmedabad, anywhere):
  1. geocode(place)      -> (lat, lon, display_name)   via Nominatim
  2. nearby(lat,lon,...) -> real POIs by category+radius via Overpass
  3. nearby_places(place, mode) -> ranked day-trip/weekend/etc. suggestions

Responses are cached to disk (ml/artifacts/geocache) so repeat lookups are
instant and we stay polite to the free public endpoints.
"""
import json
import os
import time
import hashlib
import urllib.parse
import urllib.request
from math import radians, sin, cos, sqrt, atan2

CACHE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "artifacts", "geocache"))
UA = "JourneyAI/1.0 (travel capstone; local demo)"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
# Multiple Overpass mirrors — the public endpoints rate-limit / 504 often, so we
# try them in order until one returns valid JSON. This fixes intermittently
# missing places (e.g. Santram Mandir not showing up).
OVERPASS_MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

# trip modes -> search radius (km) and how many days
TRIP_MODES = {
    "day":     {"label": "Day trip",   "radius_km": 120, "days": 1},
    "weekend": {"label": "Weekend",    "radius_km": 300, "days": 2},
    "short":   {"label": "Short trip", "radius_km": 600, "days": 4},
    "long":    {"label": "Long trip",  "radius_km": 3000, "days": 8},
}

# OSM tag groups -> categories. Broad coverage so famous spots (Sun Temple,
# water parks, hotels, waterfalls, forts) all surface. Nodes AND ways (some big
# sites like temples/forts/parks are mapped as ways/areas).
CATEGORY_TAGS = {
    "temples":     ['nwr["amenity"="place_of_worship"]["name"]'],
    "history":     ['nwr["historic"]["name"]'],
    "gardens":     ['nwr["leisure"="park"]["name"]', 'nwr["leisure"="garden"]["name"]'],
    "nature":      ['nwr["tourism"="viewpoint"]["name"]', 'nwr["natural"~"peak|water|beach"]["name"]',
                    'nwr["waterway"="waterfall"]["name"]'],
    "wildlife":    ['nwr["leisure"="nature_reserve"]["name"]', 'nwr["tourism"="zoo"]["name"]',
                    'nwr["boundary"="national_park"]["name"]'],
    "museums":     ['nwr["tourism"="museum"]["name"]', 'nwr["tourism"="gallery"]["name"]'],
    "beach":       ['nwr["natural"="beach"]["name"]'],
    "food":        ['nwr["amenity"~"restaurant|cafe|fast_food|ice_cream"]["name"]'],
    "fun":         ['nwr["leisure"="water_park"]["name"]', 'nwr["tourism"="theme_park"]["name"]',
                    'nwr["leisure"="amusement_arcade"]["name"]'],
    "hotels":      ['nwr["tourism"="hotel"]["name"]', 'nwr["tourism"="resort"]["name"]'],
    "attractions": ['nwr["tourism"="attraction"]["name"]', 'nwr["tourism"="artwork"]["name"]',
                    'nwr["man_made"="tower"]["tourism"]["name"]'],
    "shopping":    ['nwr["shop"="mall"]["name"]', 'nwr["amenity"="marketplace"]["name"]'],
    "towns":       ['node["place"~"city|town"]["name"]'],
    # 'stay' = every kind of mapped accommodation (hotel semantics of 'hotels' are unchanged). Used by
    # ml/stay/recommend.py through fetch_stays(), which also keeps the raw tags (stars, website, image ...).
    "stay":        ['nwr["tourism"~"^(hotel|resort|guest_house|hostel|camp_site|apartment|chalet|motel)$"]["name"]'],
}

STAY_TOURISM = "hotel|resort|guest_house|hostel|camp_site|apartment|chalet|motel"

# map our app interest vocabulary onto the OSM category groups above
INTEREST_TO_CATS = {
    "temples": ["temples"], "history": ["history"], "architecture": ["history"],
    "nature": ["nature", "gardens"], "mountains": ["nature"], "trekking": ["nature"],
    "wildlife": ["wildlife"], "museums": ["museums"], "beach": ["beach"],
    "relaxation": ["gardens", "nature", "hotels"], "photography": ["nature", "history", "attractions"],
    "culture": ["history", "temples", "museums"], "food": ["food"], "shopping": ["shopping"],
    "adventure": ["nature", "fun", "attractions"], "nightlife": ["food", "fun"],
}

# well-rounded default so routes always include VARIETY: temples, food, gardens,
# heritage, attractions, water-parks/fun, hotels, nature.
DEFAULT_CATS = ["temples", "history", "gardens", "food", "attractions",
                "nature", "fun", "hotels", "museums"]


def _cache_path(key):
    h = hashlib.md5(key.encode()).hexdigest()
    return os.path.join(CACHE_DIR, h + ".json")


def _cache_get(key, max_age=None):
    p = _cache_path(key)
    if os.path.exists(p):
        if max_age and (time.time() - os.path.getmtime(p)) > max_age:
            return None
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None
    return None


def _cache_put(key, val):
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(_cache_path(key), "w", encoding="utf-8") as f:
        json.dump(val, f)


def _http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8")


_FAIL_TTL = 300            # seconds a failed upstream stays "known bad" so users are not made to wait for it again
_fail_until = {}


def _overpass(query, timeout=30):
    """POST an Overpass query to every mirror at once and return the first valid JSON answer.
    Total wait is capped at `timeout` seconds; mirrors that failed recently are skipped for a few minutes."""
    import threading
    import queue
    body = urllib.parse.urlencode({"data": query}).encode()
    now = time.time()
    mirrors = [u for u in OVERPASS_MIRRORS if _fail_until.get(u, 0) < now] or list(OVERPASS_MIRRORS)
    q = queue.Queue()

    def worker(url):
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                txt = r.read().decode("utf-8")
            if txt.lstrip().startswith("{"):
                data = json.loads(txt)
                # a mirror that timed out server-side still answers 200 with no elements and a "runtime error" remark:
                # that is a failure, not "nothing here", so let the other mirrors answer instead
                if not data.get("elements") and "runtime error" in str(data.get("remark", "")):
                    q.put((url, None))
                    return
                q.put((url, data))
                return
        except Exception:
            pass
        q.put((url, None))

    for u in mirrors:
        threading.Thread(target=worker, args=(u,), daemon=True).start()
    deadline = time.time() + timeout
    for _ in mirrors:
        try:
            url, data = q.get(timeout=max(0.1, deadline - time.time()))
        except queue.Empty:
            break
        if data is not None:
            return data
        _fail_until[url] = time.time() + _FAIL_TTL
    return None


def haversine(la1, lo1, la2, lo2):
    R = 6371.0
    dla, dlo = radians(la2 - la1), radians(lo2 - lo1)
    a = sin(dla / 2) ** 2 + cos(radians(la1)) * cos(radians(la2)) * sin(dlo / 2) ** 2
    return R * 2 * atan2(sqrt(a), sqrt(1 - a))


_LOCAL = None


def _local_coords():
    """Coordinates we already hold for every served destination (instant, no network)."""
    global _LOCAL
    if _LOCAL is None:
        _LOCAL = {}
        try:
            d = os.path.join(os.path.dirname(__file__), "..", "data")
            for f in ("dest_coords.json", "dest_coords_overrides.json"):
                fp = os.path.join(d, f)
                if os.path.exists(fp):
                    with open(fp, encoding="utf-8") as fh:
                        for k, v in json.load(fh).items():
                            if isinstance(v, (list, tuple)) and len(v) >= 2:
                                _LOCAL[k.lower()] = (float(v[0]), float(v[1]))
        except Exception:
            pass
    return _LOCAL


def geocode(place):
    """Resolve a free-text place to (lat, lon, display_name) or None."""
    place = (place or "").strip()
    if not place:
        return None
    ck = "geo:" + place.lower()
    cached = _cache_get(ck)
    if cached:
        return tuple(cached)
    local = _local_coords().get(place.lower()) or _local_coords().get(place.lower() + ", india")
    if local:
        return (local[0], local[1], place)
    if _cache_get("geo-miss:" + place.lower(), max_age=3600) is not None:
        return None
    q = urllib.parse.urlencode({"q": place, "format": "json", "limit": 1,
                                "countrycodes": "in", "addressdetails": 0})
    try:
        data = json.loads(_http_get(f"{NOMINATIM}?{q}"))
    except Exception:
        return None
    if not data:
        # retry without country restriction (international)
        q = urllib.parse.urlencode({"q": place, "format": "json", "limit": 1})
        try:
            data = json.loads(_http_get(f"{NOMINATIM}?{q}"))
        except Exception:
            return None
    if not data:
        _cache_put("geo-miss:" + place.lower(), [1])
        return None
    res = (float(data[0]["lat"]), float(data[0]["lon"]), data[0].get("display_name", place))
    _cache_put(ck, list(res))
    return res


def fetch_pois(lat, lon, radius_km, categories):
    """Query Overpass for POIs in the given categories within radius. Returns list of dicts."""
    ck = f"poi:{round(lat,3)},{round(lon,3)}:{radius_km}:{'|'.join(sorted(categories))}"
    cached = _cache_get(ck, max_age=7 * 86400)
    if cached is not None:
        return cached
    r = int(radius_km * 1000)
    # Split into a few lighter queries (a huge single nwr query over a wide radius
    # gets rejected by the public Overpass). Each sub-query stays small; results
    # merge. `out center tags` gives geometry centers + all tags (wikidata/image).
    def build(cat_list):
        parts = []
        for cat in cat_list:
            for tag in CATEGORY_TAGS.get(cat, []):
                parts.append(f'{tag}(around:{r},{lat},{lon});')
        return f"[out:json][timeout:35];({''.join(parts)});out center tags 150;" if parts else None

    # group categories so each request is light
    cat_list = list(categories)
    batches = [cat_list[i:i + 4] for i in range(0, len(cat_list), 4)]
    elements = []
    from concurrent.futures import ThreadPoolExecutor
    qs = [x for x in (build(b) for b in batches) if x]
    with ThreadPoolExecutor(max_workers=max(1, min(4, len(qs)))) as ex:
        for data in ex.map(lambda x: _overpass(x, timeout=25), qs):
            if data:
                elements.extend(data.get("elements", []))
    out = []
    seen = set()
    for e in elements:
        t = e.get("tags", {})
        name = t.get("name")
        if not name or name in seen:
            continue
        la = e.get("lat") or (e.get("center") or {}).get("lat")
        lo = e.get("lon") or (e.get("center") or {}).get("lon")
        if la is None or lo is None:
            continue
        # classify (order matters)
        cat = "attraction"
        if t.get("amenity") == "place_of_worship": cat = "religious"
        elif t.get("leisure") == "water_park" or t.get("tourism") == "theme_park" or t.get("leisure") == "amusement_arcade": cat = "funpark"
        elif t.get("tourism") in ("guest_house", "hostel", "camp_site", "apartment", "chalet", "motel"): cat = "stay"
        elif t.get("tourism") in ("hotel", "resort"): cat = "hotel"
        elif t.get("amenity") in ("restaurant", "cafe", "fast_food", "ice_cream"): cat = "food"
        elif t.get("shop") == "mall" or t.get("amenity") == "marketplace": cat = "shopping"
        elif t.get("leisure") in ("park", "garden"): cat = "garden"
        elif t.get("waterway") == "waterfall": cat = "nature"
        elif t.get("historic"): cat = "heritage"
        elif t.get("natural") == "beach": cat = "beach"
        elif t.get("natural") or t.get("tourism") == "viewpoint": cat = "nature"
        elif t.get("leisure") == "nature_reserve" or t.get("tourism") == "zoo" or t.get("boundary") == "national_park": cat = "wildlife"
        elif t.get("tourism") in ("museum", "gallery"): cat = "museum"
        elif t.get("place"): cat = "town"
        # FAME score: wikidata/wikipedia presence => notable; stars/importance add
        fame = 0.0
        if t.get("wikidata"): fame += 3.0
        if t.get("wikipedia"): fame += 2.0
        if t.get("heritage"): fame += 1.5
        if t.get("stars"):
            try: fame += float(t["stars"]) * 0.5
            except ValueError: pass
        if t.get("tourism") == "attraction": fame += 0.5
        # image (wikimedia/website) for showing photos
        img = t.get("image") or ""
        wd = t.get("wikidata") or ""
        wp = t.get("wikipedia") or ""
        seen.add(name)
        out.append({
            "name": name, "lat": la, "lon": lo, "category": cat,
            "dist_km": round(haversine(lat, lon, la, lo), 1),
            "fame": round(fame, 1), "image": img, "wikidata": wd, "wikipedia": wp,
            "cuisine": t.get("cuisine", ""),
        })
    out.sort(key=lambda x: x["dist_km"])
    if out:                      # never cache an empty answer: it usually means the upstream was down
        _cache_put(ck, out)
    return out


_STAY_TAGS = ("name", "tourism", "stars", "website", "contact:website", "phone", "contact:phone", "image",
              "wikimedia_commons", "wikidata", "wikipedia", "heritage", "historic", "guest_house", "building",
              "addr:street", "addr:city", "addr:suburb", "operator", "internet_access", "rooms", "beds")


def fetch_stays(lat, lon, radius_km):
    """Every mapped place to sleep within radius_km of (lat, lon), with the raw OSM tags that matter.
    Returns (stays, ok). ok is False when no Overpass mirror answered (so the caller can say so honestly
    instead of claiming there are no stays). Cached for a week; an empty answer is never cached."""
    ck = f"stay:{round(lat,2)},{round(lon,2)}:{int(radius_km)}"   # 0.01 deg (~1 km) so nearby bases share a cache entry
    cached = _cache_get(ck, max_age=7 * 86400)
    if cached is not None:
        return cached, True
    r = int(radius_km * 1000)
    sel = f'nwr["tourism"~"^({STAY_TOURISM})$"]["name"]'
    ar = f'(around:{r},{lat},{lon});'
    q_notable = ("[out:json][timeout:40];(" + "".join(f'{sel}["{k}"]{ar}' for k in
                 ("stars", "wikidata", "wikipedia", "image", "wikimedia_commons", "heritage"))
                 + f'{sel}["name"~"haveli|palace|heritage|dharamsh|ashram|eco|camp|homestay|jungle|lodge|villa|fort|mahal",i]{ar}'
                 + ");out center tags 300;")
    q_general = f"[out:json][timeout:40];({sel}{ar});out center tags 400;"
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as ex:
        answers = list(ex.map(lambda q: _overpass_retry(q, timeout=35), (q_notable, q_general)))
    if all(a is None for a in answers):
        return [], False
    seen, out = set(), []
    for data in answers:
        for e in (data or {}).get("elements", []):
            key = (e.get("type"), e.get("id"))
            t = e.get("tags", {})
            la = e.get("lat") or (e.get("center") or {}).get("lat")
            lo = e.get("lon") or (e.get("center") or {}).get("lon")
            if key in seen or not t.get("name") or la is None or lo is None:
                continue
            seen.add(key)
            rec = {k: t[k] for k in _STAY_TAGS if k in t}
            rec.update({"osm": f"{e.get('type')}/{e.get('id')}", "lat": la, "lon": lo})
            out.append(rec)
    if out:
        _cache_put(ck, out)
    return out, True


def _overpass_retry(query, timeout=40, tries=2):
    """The public mirrors answer 'at capacity' in bursts: retry with a growing pause instead of giving up at once."""
    for i in range(tries):
        data = _overpass(query, timeout=timeout)
        if data is not None:
            return data
        time.sleep(3 * (i + 1))
    return None


def _classify_sight(t):
    if t.get("natural") == "beach": return "beach"
    if t.get("leisure") == "nature_reserve" or t.get("boundary") == "national_park" or t.get("tourism") == "zoo": return "wildlife"
    if t.get("waterway") == "waterfall" or t.get("tourism") == "viewpoint": return "nature"
    if t.get("tourism") == "museum": return "museum"
    if t.get("amenity") == "place_of_worship": return "religious"
    if t.get("historic"): return "heritage"
    return "attraction"


def fetch_sights(lat, lon, radius_km):
    """The NOTABLE mapped sights around a point (a light query: tagged attractions, forts and palaces, wikidata-linked
    temples, beaches, reserves). Used to find where a traveller will spend their days. Never caches an empty answer."""
    ck = f"sight:{round(lat,2)},{round(lon,2)}:{int(radius_km)}"
    cached = _cache_get(ck, max_age=7 * 86400)
    if cached is not None:
        return cached, True
    r = int(radius_km * 1000)
    ar = f"(around:{r},{lat},{lon});"
    q = ("[out:json][timeout:40];("
         f'nwr["tourism"~"^(attraction|museum|viewpoint|zoo|theme_park)$"]["name"]{ar}'
         f'nwr["historic"~"^(fort|castle|palace|monument|archaeological_site|ruins|memorial|city_gate)$"]["name"]{ar}'
         f'nwr["historic"]["name"]["wikidata"]{ar}'
         f'nwr["amenity"="place_of_worship"]["name"]["wikidata"]{ar}'
         f'nwr["natural"="beach"]["name"]{ar}'
         f'nwr["leisure"="nature_reserve"]["name"]{ar}'
         f'nwr["boundary"="national_park"]["name"]{ar}'
         f'nwr["waterway"="waterfall"]["name"]{ar}'
         ");out center tags 400;")
    data = _overpass_retry(q, timeout=35, tries=1)
    if data is None:
        return [], False
    out, seen = [], set()
    for e in data.get("elements", []):
        t = e.get("tags", {})
        la = e.get("lat") or (e.get("center") or {}).get("lat")
        lo = e.get("lon") or (e.get("center") or {}).get("lon")
        name = t.get("name")
        if not name or la is None or lo is None or name in seen:
            continue
        seen.add(name)
        fame = (3.0 if t.get("wikidata") else 0) + (2.0 if t.get("wikipedia") else 0) + (1.5 if t.get("heritage") else 0)             + (0.5 if t.get("tourism") == "attraction" else 0)
        out.append({"name": name, "lat": la, "lon": lo, "category": _classify_sight(t), "fame": round(fame, 1),
                    "dist_km": round(haversine(lat, lon, la, lo), 1)})
    if out:
        _cache_put(ck, out)
    return out, True


def _score(p, max_dist):
    """Rank score: fame matters a lot; proximity still counts. Famous distant
    places (Sun Temple, big water parks) beat unnamed nearby ones."""
    prox = 1.0 - min(p["dist_km"] / max_dist, 1.0)     # 1 near -> 0 far
    return p["fame"] * 1.2 + prox * 2.0


def nearby_places(place, mode="day", interests=None, limit=40, category=None):
    """
    Given an origin + trip mode + interests, return real nearby suggestions
    ranked by FAME + proximity (so famous spots surface), balanced across
    categories. `category` optionally filters to one type.
    """
    geo = geocode(place)
    if not geo:
        return {"error": f"Couldn't locate '{place}'. Try adding the state/country."}
    lat, lon, display = geo
    m = TRIP_MODES.get(mode, TRIP_MODES["day"])
    interests = [i.lower() for i in (interests or [])]

    cats = set(DEFAULT_CATS)
    for it in interests:
        cats.update(INTEREST_TO_CATS.get(it, []))

    # Prefer Geoapify (reliable + fame + photos) when a key is configured;
    # otherwise fall back to the OSM/Overpass path.
    try:
        from ml.geo import geoapify
        if geoapify.has_key():
            ga_geo = geoapify.geocode(place)
            if ga_geo:
                lat, lon, display = ga_geo
            ga_cats = list(cats) + [c for c in geoapify.DEFAULT_CATS if c not in cats]
            pois = geoapify.fetch_places(lat, lon, m["radius_km"], ga_cats)
        else:
            pois = fetch_pois(lat, lon, m["radius_km"], cats)
    except Exception:
        pois = fetch_pois(lat, lon, m["radius_km"], cats)

    for p in pois:
        p.setdefault("fame", 0.0); p.setdefault("image", "")

    # Boost/inject curated real local landmarks (see local_highlights.py) so
    # genuinely famous spots that OSM under-tags (no wikidata/heritage tag,
    # e.g. Santram Mandir in Nadiad) aren't buried under randomly-tagged hotels.
    try:
        from ml.geo import local_highlights
        pois = local_highlights.boost_and_inject(pois, place, lat, lon)
    except Exception:
        pass

    pois = [p for p in pois if p["dist_km"] > 0.6]     # skip the origin itself
    if category:
        pois = [p for p in pois if p["category"] == category]

    max_dist = max((p["dist_km"] for p in pois), default=1) or 1
    for p in pois:
        p["score"] = round(_score(p, max_dist), 2)

    # counts per category (for filter chips in the UI)
    cat_counts = {}
    for p in pois:
        cat_counts[p["category"]] = cat_counts.get(p["category"], 0) + 1

    # Which RESULT categories do the selected interests map to? (e.g. "temples"
    # -> religious, "history" -> heritage). Used to prioritise what the user asked.
    INTEREST_RESULT_CATS = {
        "temples": {"religious"}, "history": {"heritage", "attraction"},
        "architecture": {"heritage"}, "nature": {"nature", "garden"},
        "gardens": {"garden"}, "museums": {"museum"}, "food": {"food"},
        "shopping": {"shopping"}, "wildlife": {"nature"}, "beach": {"beach"},
        "relaxation": {"garden", "hotel", "nature"}, "adventure": {"funpark", "nature"},
        "nightlife": {"food", "funpark"}, "photography": {"nature", "heritage"},
        "culture": {"heritage", "religious", "museum"},
    }
    wanted = set()
    for it in interests:
        wanted |= INTEREST_RESULT_CATS.get(it, set())

    if category:
        ranked = sorted(pois, key=lambda x: x["score"], reverse=True)[:limit]
    elif wanted:
        # INTEREST-FOCUSED: fill ~70% of slots with the wanted categories
        # (ranked by score = fame+proximity, so famous nearby temples surface),
        # then fill the rest with a varied mix for context.
        primary = sorted([p for p in pois if p["category"] in wanted],
                         key=lambda x: x["score"], reverse=True)
        others  = sorted([p for p in pois if p["category"] not in wanted],
                         key=lambda x: x["score"], reverse=True)
        n_primary = max(1, int(limit * 0.7))
        ranked = primary[:n_primary]
        # round-robin the rest across the remaining categories for a little variety
        by_cat = {}
        for p in others:
            by_cat.setdefault(p["category"], []).append(p)
        cat_order = sorted(by_cat, key=lambda c: by_cat[c][0]["score"], reverse=True)
        idx = 0
        while len(ranked) < limit and any(by_cat.values()) and cat_order:
            c = cat_order[idx % len(cat_order)]
            if by_cat[c]:
                ranked.append(by_cat[c].pop(0))
            idx += 1
            if idx > len(cat_order) * limit:
                break
        # if still short (e.g. only temples nearby), top up from primary
        if len(ranked) < limit:
            ranked += primary[n_primary:limit - len(ranked) + n_primary]
    else:
        # NO interests: balanced round-robin (variety) by score.
        by_cat = {}
        for p in pois:
            by_cat.setdefault(p["category"], []).append(p)
        for c in by_cat:
            by_cat[c].sort(key=lambda x: x["score"], reverse=True)
        cat_order = sorted(by_cat, key=lambda c: by_cat[c][0]["score"], reverse=True)
        ranked, idx = [], 0
        while len(ranked) < limit and any(by_cat.values()):
            c = cat_order[idx % len(cat_order)]
            if by_cat[c]:
                ranked.append(by_cat[c].pop(0))
            idx += 1
            if idx > len(cat_order) * limit:
                break

    return {
        "origin": {"place": place, "display": display, "lat": lat, "lon": lon},
        "mode": mode, "mode_label": m["label"], "radius_km": m["radius_km"], "days": m["days"],
        "interests": interests, "category": category,
        "category_counts": cat_counts,
        "count": len(ranked),
        "places": ranked,
    }


# what-to-do phrasing per stop category
_DO_LABEL = {
    "religious": "Seek blessings & soak in the spiritual atmosphere",
    "heritage": "Explore the history & architecture",
    "garden": "Relax and stroll the greenery",
    "nature": "Enjoy the scenic views",
    "museum": "Discover the exhibits",
    "funpark": "Have fun — rides & activities",
    "hotel": "Rest or grab a comfortable stay",
    "food": "Taste the local flavours",
    "shopping": "Shop for local finds & souvenirs",
    "beach": "Unwind by the water",
    "attraction": "Take in this local landmark",
}


def _order_route(origin, chosen):
    """Greedy nearest-neighbour ordering from origin; returns (route, total, back)."""
    route, cur, remaining, total = [], (origin["lat"], origin["lon"]), chosen[:], 0.0
    while remaining:
        remaining.sort(key=lambda p: haversine(cur[0], cur[1], p["lat"], p["lon"]))
        nxt = dict(remaining.pop(0))
        leg = round(haversine(cur[0], cur[1], nxt["lat"], nxt["lon"]), 1)
        total += leg
        nxt["leg_km"] = leg
        nxt["do"] = _DO_LABEL.get(nxt["category"], "Visit this spot")
        route.append(nxt)
        cur = (nxt["lat"], nxt["lon"])
    back = round(haversine(cur[0], cur[1], origin["lat"], origin["lon"]), 1)
    return route, round(total + back, 1), back


def _attach_images(route):
    """Attach a Wikipedia thumbnail to each stop that lacks an image (best effort)."""
    try:
        from ml.geo import geoapify
    except Exception:
        return
    for stop in route:
        if stop.get("image"):
            continue
        try:
            img = geoapify.place_image(stop["name"])
            if img:
                stop["image"] = img
        except Exception:
            pass


def _attach_food(route, food_pool):
    """For each stop, attach the 3 nearest food places (where to eat at this stop)."""
    for stop in route:
        scored = []
        for f in food_pool:
            d = haversine(stop["lat"], stop["lon"], f["lat"], f["lon"])
            if d < 20:
                scored.append((d, f))
        scored.sort(key=lambda x: x[0])
        eats = []
        for d, f in scored[:3]:
            eats.append({"name": f["name"], "dist_km": round(d, 1),
                         "cuisine": f.get("cuisine", ""), "lat": f["lat"], "lon": f["lon"]})
        if eats:
            stop["eats"] = eats
            stop["eat"] = eats[0]   # keep single for backward compat


def _timed_route(origin, near, sights, food_pool, mode, stops):
    """A day (or two) of loops from the origin that can really be driven and seen."""
    from ml.geo import schedule
    days = near["days"]
    per_day = max(2, min(schedule.MAX_PER_DAY, -(-int(stops) // days)))
    if int(stops) >= 4:
        per_day = max(4, per_day)          # a full day has room for about four short visits

    def reach(p):
        return haversine(origin["lat"], origin["lon"], p["lat"], p["lon"])

    # only places a day trip could reach: the best-ranked ones, plus the closest so a day can always be filled
    close = [p for p in sights if reach(p) <= 70]
    pool = sorted(close, key=lambda p: -p.get("score", 0))[:22]
    pool += [p for p in sorted(close, key=reach)[:10] if p not in pool]
    if not pool:
        return {"error": f"No places within a day trip of '{origin['place']}' for those interests."}
    main = schedule.plan_loops(origin, pool, days, per_day)
    if not main["route"]:
        return {"error": f"Nothing near '{origin['place']}' can be visited and returned from in one day."}
    used = {s["name"] for s in main["route"]}
    rest = [p for p in pool if p["name"] not in used]
    alt = schedule.plan_loops(origin, pool, days, per_day) if not rest else None
    if rest:
        # the alternative is planned over the same travel table, using only places the main plan did not take
        km, mins = main["km"], main["mins"]
        value = [0.0] + [max(0.1, float(p.get("score", 0)) + 1.0) for p in pool]
        free = [i + 1 for i, p in enumerate(pool) if p["name"] not in used]
        table = [None] + pool
        route, days_plan = [], []
        for day in range(1, days + 1):
            order = schedule.plan_day(free, table, km, mins, value, per_day)
            if not order:
                break
            rows, summary = schedule.timeline(order, table, km, mins)
            for row in rows:
                route.append(dict(table[row["mi"]], **row, day=day))
            days_plan.append(dict(summary, day=day, maps_url=schedule.directions_url(origin, [table[i] for i in order], origin)))
            free = [i for i in free if i not in order]
        if route:
            alt = {"route": route, "days_plan": days_plan, "km": km, "mins": mins,
                   "total_km": round(sum(d["km"] for d in days_plan), 1), "drive_min": sum(d["drive_min"] for d in days_plan),
                   "return_km": days_plan[-1]["return_km"]}
    skipped = schedule.too_far(origin, pool, main)
    far = [p for p in sorted(sights, key=lambda p: -p.get("score", 0))[:6] if reach(p) > 70]
    skipped += [{"name": p["name"], "km": round(reach(p), 1), "drive_min": None} for p in far][:max(0, 3 - len(skipped))]

    plans = [main] + ([alt] if alt else [])
    for plan in plans:
        for stop in plan["route"]:
            stop["do"] = _DO_LABEL.get(stop["category"], "Visit this spot")
    table = schedule.compact_matrix(plans)
    _attach_food(main["route"], food_pool)
    _attach_images(main["route"])
    if alt:
        _attach_food(alt["route"], food_pool)
    shown = lambda plan: {k: plan[k] for k in ("route", "days_plan", "total_km", "drive_min", "return_km")}
    return dict(shown(main), origin=origin, mode=mode, mode_label=near["mode_label"], days=near["days"],
                interests=near["interests"], stops=len(main["route"]), matrix=table, skipped=skipped,
                timing=schedule.timing_block(main["source"]),
                alternative=dict(shown(alt), stops=len(alt["route"])) if alt else None,
                food_options=food_pool[:6])


def build_route(place, mode="weekend", interests=None, stops=4):
    """
    Multi-destination route with rich stops (what to do, where to eat, images)
    plus an ALTERNATIVE themed route. Ordered by greedy nearest-neighbour.
    """
    near = nearby_places(place, mode=mode, interests=interests, limit=60)
    if "error" in near:
        return near
    origin = near["origin"]
    pool = near["places"]
    if not pool:
        return {"error": f"No routable places found near '{place}'. Try a wider trip mode."}

    food_pool = [p for p in pool if p["category"] == "food"]
    sights = [p for p in pool if p["category"] != "food" and not p.get("approx_location")]

    focused = bool(interests)   # if the user picked interests, honour them
    # When interests are picked, restrict route sights to the matching categories
    # (e.g. a "temples" route is temples), so it isn't diluted by other types.
    if focused:
        _INT_CATS = {"temples": {"religious"}, "history": {"heritage", "attraction"},
                     "architecture": {"heritage"}, "nature": {"nature", "garden"},
                     "museums": {"museum"}, "food": {"food"}, "shopping": {"shopping"},
                     "wildlife": {"nature"}, "beach": {"beach"}, "gardens": {"garden"},
                     "relaxation": {"garden", "nature", "hotel"}, "adventure": {"funpark", "nature"},
                     "culture": {"heritage", "religious", "museum"},
                     "photography": {"nature", "heritage"}}
        wanted = set()
        for it in interests:
            wanted |= _INT_CATS.get(it, set())
        focused_sights = [p for p in sights if p["category"] in wanted]
        if len(focused_sights) >= 2:   # only restrict if we have enough
            sights = focused_sights

    def pick_varied(src, n, avoid=()):
        # When the user picked interests, `src` is already interest-ordered by
        # nearby_places — just take the top N (don't force category variety).
        if focused:
            return [p for p in src if p["name"] not in avoid][:n]
        chosen, used = [], {}
        for p in src:
            if p["name"] in avoid:
                continue
            if len(chosen) >= n:
                break
            c = p["category"]
            if used.get(c, 0) >= max(1, n // 2 + 1):
                continue
            used[c] = used.get(c, 0) + 1
            chosen.append(p)
        for p in src:   # backfill
            if len(chosen) >= n:
                break
            if p not in chosen and p["name"] not in avoid:
                chosen.append(p)
        return chosen

    if mode in ("day", "weekend"):
        return _timed_route(origin, near, sights, food_pool, mode, stops)

    # MAIN route — top varied famous sights
    main_sel = pick_varied(sorted(sights, key=lambda x: -x.get("score", 0)), stops)
    main_route, main_total, main_back = _order_route(origin, main_sel)
    _attach_food(main_route, food_pool)
    _attach_images(main_route)

    # ALTERNATIVE route — different spots (avoid main's), still varied
    used_names = {s["name"] for s in main_route}
    alt_sel = pick_varied(sorted(sights, key=lambda x: -x.get("score", 0)), stops, avoid=used_names)
    alt_route, alt_total, alt_back = _order_route(origin, alt_sel)
    _attach_food(alt_route, food_pool)

    return {
        "origin": origin, "mode": mode, "mode_label": near["mode_label"], "days": near["days"],
        "interests": near["interests"], "stops": len(main_route),
        "route": main_route, "return_km": main_back, "total_km": main_total,
        "alternative": {"route": alt_route, "return_km": alt_back, "total_km": alt_total,
                        "stops": len(alt_route)} if alt_route else None,
        "food_options": food_pool[:6],  # "what to eat" list
    }


def _corridor_score(pt, o_lat, o_lon, d_lat, d_lon, direct_km):
    """
    How well a point sits ON THE WAY from origin to destination.
    Projects the point onto the straight origin->destination line: `along_km`
    is progress toward the destination, `perp_km` is sideways detour distance.
    Uses an equirectangular approximation (fine at the city/regional scale
    trip planning operates at) — not great circle exact, but good enough to
    rank detour vs progress.
    """
    import math
    lat0 = math.radians((o_lat + d_lat) / 2)
    kx = 111.32 * math.cos(lat0)   # km per degree longitude at this latitude
    ky = 110.57                    # km per degree latitude (~constant)

    ox, oy = o_lon * kx, o_lat * ky
    dx, dy = d_lon * kx, d_lat * ky
    px, py = pt["lon"] * kx, pt["lat"] * ky

    vx, vy = dx - ox, dy - oy
    seg_len2 = vx * vx + vy * vy
    if seg_len2 < 1e-6:
        return 0.0, haversine(pt["lat"], pt["lon"], o_lat, o_lon)

    t = ((px - ox) * vx + (py - oy) * vy) / seg_len2   # 0=at origin, 1=at destination
    proj_x, proj_y = ox + t * vx, oy + t * vy
    perp_km = math.hypot(px - proj_x, py - proj_y)
    along_km = t * direct_km
    return along_km, perp_km


def build_route_between(origin_place, dest_place, interests=None, stops=4, max_detour_km=None):
    """
    Point-to-point route: real waypoints on the way from origin_place to
    dest_place (not a round trip). Gathers candidate POIs near BOTH
    endpoints, scores each by progress-along vs sideways-detour from the
    straight line between them, and keeps the best-fitting + most famous
    ones roughly in order of the journey.
    """
    o_geo = geocode(origin_place)
    if not o_geo:
        return {"error": f"Couldn't locate '{origin_place}'. Try adding the state/country."}
    d_geo = geocode(dest_place)
    if not d_geo:
        return {"error": f"Couldn't locate '{dest_place}'. Try adding the state/country."}

    o_lat, o_lon, o_display = o_geo
    d_lat, d_lon, d_display = d_geo
    direct_km = round(haversine(o_lat, o_lon, d_lat, d_lon), 1)
    if direct_km < 1:
        return {"error": "Origin and destination look like the same place."}

    # trip mode controls nearby_places()'s search radius (see TRIP_MODES) — pick
    # one wide enough that endpoint searches have a real chance of overlapping
    # in the middle for short/medium hops; for long hauls we rely on the
    # midpoint search below to cover the middle instead of an ever-wider radius.
    mode = "weekend" if direct_km > 150 else ("short" if direct_km > 60 else "day")

    interests = [i.lower() for i in (interests or [])]
    o_near = nearby_places(origin_place, mode=mode, interests=interests, limit=60)
    d_near = nearby_places(dest_place, mode=mode, interests=interests, limit=60)

    search_results = [o_near, d_near]
    # also search around the midpoint (and, for longer hauls, the quarter
    # points) so real waypoints between the two endpoints aren't missed —
    # each endpoint's own radius often doesn't reach the middle of the trip.
    n_mid_points = 1 if direct_km <= 200 else 3
    for i in range(1, n_mid_points + 1):
        t = i / (n_mid_points + 1)
        mid_lat = o_lat + (d_lat - o_lat) * t
        mid_lon = o_lon + (d_lon - o_lon) * t
        mid_place = f"{mid_lat},{mid_lon}"
        mid_near = nearby_places(mid_place, mode="day", interests=interests, limit=40)
        search_results.append(mid_near)

    pool_by_name = {}
    for src in search_results:
        if "error" in src:
            continue
        for p in src.get("places", []):
            pool_by_name[p["name"]] = p   # de-dupe if the same POI surfaces from multiple searches
    pool = list(pool_by_name.values())
    if not pool:
        return {"error": f"No routable places found between '{origin_place}' and '{dest_place}'."}

    food_pool = [p for p in pool if p["category"] == "food"]
    sights = [p for p in pool if p["category"] != "food" and not p.get("approx_location")]

    if max_detour_km is None:
        max_detour_km = max(15, direct_km * 0.25)   # allow a modest detour, scaled to trip length

    focused = bool(interests)
    if focused:
        _INT_CATS = {"temples": {"religious"}, "history": {"heritage", "attraction"},
                     "architecture": {"heritage"}, "nature": {"nature", "garden"},
                     "museums": {"museum"}, "food": {"food"}, "shopping": {"shopping"},
                     "wildlife": {"nature"}, "beach": {"beach"}, "gardens": {"garden"},
                     "relaxation": {"garden", "nature", "hotel"}, "adventure": {"funpark", "nature"},
                     "culture": {"heritage", "religious", "museum"},
                     "photography": {"nature", "heritage"}}
        wanted = set()
        for it in interests:
            wanted |= _INT_CATS.get(it, set())
        focused_sights = [p for p in sights if p["category"] in wanted]
        if len(focused_sights) >= 2:
            sights = focused_sights

    on_the_way = []
    for p in sights:
        along_km, perp_km = _corridor_score(p, o_lat, o_lon, d_lat, d_lon, direct_km)
        # keep points that fall between the two endpoints (with a little slack)
        # and aren't too far off the direct line
        if -10 <= along_km <= direct_km + 10 and perp_km <= max_detour_km:
            q = dict(p)
            q["along_km"] = round(along_km, 1)
            q["perp_km"] = round(perp_km, 1)
            on_the_way.append(q)

    def pick_on_route(src, n, avoid=()):
        # Divide the journey into n segments by along_km and pick the best
        # candidate from EACH segment first, so stops spread across the whole
        # trip rather than clustering at the fame-boosted endpoint cities
        # (curated local landmarks make endpoints score well on perp+fame
        # alone — without this bucketing, a midway town with no curated
        # entry never wins a slot even when it's genuinely on the way).
        avail = [p for p in src if p["name"] not in avoid]

        def rank_key(p):
            return p["perp_km"] * 1.5 - p.get("fame", 0)

        seg_width = (direct_km + 20) / n   # small padding matches the -10..direct+10 slack above
        buckets = [[] for _ in range(n)]
        for p in avail:
            idx = int((p["along_km"] + 10) // seg_width)
            idx = max(0, min(n - 1, idx))
            buckets[idx].append(p)

        chosen, used_names = [], set()
        for bucket in buckets:
            bucket.sort(key=rank_key)
            for p in bucket:
                if p["name"] not in used_names:
                    chosen.append(p)
                    used_names.add(p["name"])
                    break

        if len(chosen) < n:   # some segments were empty — top up with the next-best remaining
            ranked = sorted(avail, key=rank_key)
            for p in ranked:
                if len(chosen) >= n:
                    break
                if p["name"] not in used_names:
                    chosen.append(p)
                    used_names.add(p["name"])
        return chosen[:n]

    def build_ordered(selected):
        ordered = sorted(selected, key=lambda x: x["along_km"])
        route, cur, total = [], (o_lat, o_lon), 0.0
        for s in ordered:
            leg = round(haversine(cur[0], cur[1], s["lat"], s["lon"]), 1)
            total += leg
            s = dict(s)
            s["leg_km"] = leg
            s["do"] = _DO_LABEL.get(s["category"], "Visit this spot")
            route.append(s)
            cur = (s["lat"], s["lon"])
        final_leg = round(haversine(cur[0], cur[1], d_lat, d_lon), 1)
        return route, round(total + final_leg, 1), final_leg

    from ml.geo import schedule
    main_sel = sorted(pick_on_route(on_the_way, stops), key=lambda x: x["along_km"])
    alt_sel = sorted(pick_on_route(on_the_way, stops, avoid={p["name"] for p in main_sel}), key=lambda x: x["along_km"])
    pool_sel = main_sel + alt_sel
    end_i = len(pool_sel) + 1
    km, mins, source = schedule.matrix([(o_lat, o_lon)] + [(p["lat"], p["lon"]) for p in pool_sel] + [(d_lat, d_lon)])
    table = [None] + pool_sel
    dropped = []

    def timed(order):
        """Drop stops that cost too much extra driving, then time the journey."""
        order = list(order)
        while order:
            chain = [0] + order + [end_i]
            extra = [(mins[chain[k - 1]][i] + mins[i][chain[k + 1]] - mins[chain[k - 1]][chain[k + 1]], i)
                     for k, i in enumerate(order, 1)]
            worst, i = max(extra)
            _, summary = schedule.timeline(order, table, km, mins, end=end_i)
            if worst <= 40 and (summary["end_minutes"] <= schedule.DAY_MINUTES or mins[0][end_i] > schedule.DAY_MINUTES - 60):
                break
            order.remove(i)
            dropped.append({"name": table[i]["name"], "drive_min": max(0, worst), "km": None})
        rows, summary = schedule.timeline(order, table, km, mins, end=end_i)
        route = [dict(table[r["mi"]], **r, do=_DO_LABEL.get(table[r["mi"]]["category"], "Visit this spot"), day=1) for r in rows]
        if not order:
            summary.update(return_km=km[0][end_i], return_min=mins[0][end_i], drive_min=mins[0][end_i], km=km[0][end_i],
                           end_time=schedule.clock(schedule.DAY_START + mins[0][end_i]), end_minutes=mins[0][end_i])
        summary.update(day=1, maps_url=schedule.directions_url({"lat": o_lat, "lon": o_lon}, route, {"lat": d_lat, "lon": d_lon}))
        return {"route": route, "days_plan": [summary], "km": km, "mins": mins, "total_km": summary["km"],
                "drive_min": summary["drive_min"], "final_leg_km": summary["return_km"]}

    main = timed(range(1, len(main_sel) + 1))
    skipped = dropped[:3]
    dropped = []
    alt = timed(range(len(main_sel) + 1, end_i)) if alt_sel else None
    direct_min = mins[0][end_i]
    compact = schedule.compact_matrix([main] + ([alt] if alt else []), extra=[end_i])
    main_route, main_total, main_final_leg = main["route"], main["total_km"], main["final_leg_km"]
    alt_route = alt["route"] if alt else []
    _attach_food(main_route, food_pool)
    _attach_images(main_route)
    _attach_food(alt_route, food_pool)

    return {
        "origin": {"place": origin_place, "display": o_display, "lat": o_lat, "lon": o_lon},
        "destination": {"place": dest_place, "display": d_display, "lat": d_lat, "lon": d_lon},
        "direct_km": direct_km, "mode": mode, "interests": interests,
        "stops": len(main_route),
        "route": main_route, "final_leg_km": main_final_leg, "total_km": main_total,
        "alternative": {"route": alt_route, "final_leg_km": alt["final_leg_km"], "total_km": alt["total_km"],
                        "drive_min": alt["drive_min"], "days_plan": alt["days_plan"],
                        "stops": len(alt_route)} if alt_route else None,
        "days_plan": main["days_plan"], "drive_min": main["drive_min"], "direct_drive_min": direct_min,
        "matrix": compact, "skipped": skipped, "timing": schedule.timing_block(source),
        "food_options": food_pool[:6],
    }


if __name__ == "__main__":
    import sys
    res = nearby_places(sys.argv[1] if len(sys.argv) > 1 else "Anand, Gujarat",
                        mode="day", interests=["temples", "history"])
    if "error" in res:
        print(res["error"])
    else:
        print(f"Near {res['origin']['display'][:40]} ({res['mode_label']}, <{res['radius_km']}km):")
        for p in res["places"]:
            print(f"  {p['dist_km']:5.1f}km  {p['category']:10s} {p['name']}")
