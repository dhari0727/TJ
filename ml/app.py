"""
JourneyAI — Flask ML microservice (P2).

Serves the trained recommender + cost model to the PHP app over local JSON.
Binds to 127.0.0.1:5000 ONLY (never network-exposed). CORS limited to localhost.

Endpoints:
    GET  /health              -> {status, models_loaded, ...}
    POST /recommend           -> ranked, explained destination recommendations
    POST /predict-cost        -> cost estimate + band + breakdown for one destination
    GET  /analytics/summary   -> aggregates for the analytics dashboard

Run:
    python -m ml.app
    (or: ml/venv/Scripts/python.exe -m ml.app)

All models are loaded ONCE at boot (pickles + a live CF matrix from the DB).
Input is validated and clamped; DB reads are parameterized.
"""
import ml.netfix  # noqa: F401  (prefer IPv4 for outbound calls; must come first)
from flask import Flask, request, jsonify
from flask_cors import CORS

from ml.recommender.hybrid import get_recommender
from ml.recommender.explain import explain
from ml.cost.predict import predict_cost, model_metrics
from ml.db import fetch_all
from ml.nlp.lexicon import CANONICAL_ACTIVITIES

app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": ["http://localhost", "http://127.0.0.1"]}})

VALID_STYLES = {"budget", "mid-range", "luxury", "adventure", "family", "solo", "backpacker"}
_RECO = None


def _reco():
    global _RECO
    if _RECO is None:
        _RECO = get_recommender()
    return _RECO


def _body():
    """JSON body as a dict; anything else (list, string, null, bad JSON) becomes {}."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _clamp_int(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError, OverflowError):
        return default


@app.errorhandler(Exception)
def _json_error(e):
    """Never leak a stack trace: every unhandled error is a clean JSON response."""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return jsonify({"status": "error", "error": e.name}), e.code
    app.logger.exception("Unhandled error on %s", request.path)
    return jsonify({"status": "error", "error": "internal error"}), 500


# --------------------------------------------------------------------- health
@app.get("/health")
def health():
    try:
        r = _reco()
        return jsonify({
            "status": "ok",
            "models_loaded": True,
            "destinations": len(r.dest_names),
            "cost_metrics": model_metrics(),
        })
    except Exception as e:  # pragma: no cover
        return jsonify({"status": "error", "models_loaded": False, "error": str(e)}), 500


# ------------------------------------------------------------------ recommend
@app.post("/recommend")
def recommend():
    data = _body()

    # validate + clamp inputs
    budget = data.get("budget")
    try:
        budget = float(budget) if budget not in (None, "", 0, "0") else None
        if budget is not None:
            budget = max(1000.0, min(2_000_000.0, budget))
    except (TypeError, ValueError):
        budget = None

    duration = _clamp_int(data.get("duration_days"), 1, 60, 5)
    party = _clamp_int(data.get("party_size"), 1, 20, 1)
    top_n = _clamp_int(data.get("top_n"), 1, 20, 6)
    month = data.get("month")
    month = _clamp_int(month, 1, 12, None) if month not in (None, "") else None

    style = str(data.get("travel_style", "mid-range")).lower()
    if style not in VALID_STYLES:
        style = "mid-range"

    # interests intersected against the allowed vocabulary
    raw_interests = data.get("interests") or []
    if isinstance(raw_interests, str):
        raw_interests = [s.strip() for s in raw_interests.split(",")]
    elif not isinstance(raw_interests, list):
        raw_interests = []
    interests = [i.lower() for i in raw_interests if isinstance(i, str) and i.lower() in CANONICAL_ACTIVITIES]

    eml = data.get("eml")
    if eml is not None:
        eml = str(eml)[:190]

    from ml.recommender.proximity import ORIGIN_REGIONS
    origin_region = data.get("origin_region")
    if not isinstance(origin_region, str) or origin_region not in ORIGIN_REGIONS:
        origin_region = None

    # distance-aware ranking: where the user starts + how long they have (day/weekend/short/long)
    trip_mode = data.get("trip_mode") if data.get("trip_mode") in ("day", "weekend", "short", "long") else None
    origin_latlon = None
    origin_text = str(data.get("origin") or "").strip()[:120]
    if origin_text and trip_mode:
        from ml.geo.places import geocode
        g = geocode(origin_text)
        if g:
            origin_latlon = (g[0], g[1])

    recs = _reco().recommend(
        eml=eml, budget=budget, duration_days=duration, interests=interests,
        travel_style=style, month=month, party_size=party, top_n=top_n,
        origin_region=origin_region, origin_latlon=origin_latlon, trip_mode=trip_mode)
    recs = [explain(r, budget=budget, interests=interests) for r in recs]

    return jsonify({
        "status": "ok",
        "query": {"budget": budget, "duration_days": duration, "interests": interests,
                  "travel_style": style, "party_size": party, "month": month},
        "count": len(recs),
        "recommendations": recs,
    })


# --------------------------------------------------------------- predict-cost
@app.post("/predict-cost")
def predict_cost_endpoint():
    data = _body()
    dest = data.get("destination")
    if not dest:
        return jsonify({"status": "error", "error": "destination required"}), 400
    duration = _clamp_int(data.get("duration_days"), 1, 60, 5)
    party = _clamp_int(data.get("party_size"), 1, 20, 1)
    month = data.get("month")
    month = _clamp_int(month, 1, 12, None) if month not in (None, "") else None
    style = str(data.get("travel_style", "mid-range")).lower()
    if style not in VALID_STYLES:
        style = "mid-range"
    result = predict_cost(str(dest)[:120], duration_days=duration, travel_style=style,
                          month=month, party_size=party)
    result["status"] = "ok"
    return jsonify(result)


# --------------------------------------------------------------- smart plan
@app.post("/smart-plan")
def smart_plan():
    data = _body()
    text = str(data.get("text", "")).strip()
    if not text:
        return jsonify({"error": "Tell me about your trip."}), 400
    style = str(data.get("travel_style", "mid-range")).lower()
    if style not in VALID_STYLES:
        style = "mid-range"
    from ml.bot.smartplan import plan
    result = plan(text[:500], travel_style=style)
    result["status"] = "error" if "error" in result else "ok"
    return jsonify(result)


# --------------------------------------------------------------- chatbot
@app.post("/chat")
def chat_endpoint():
    data = _body()
    message = str(data.get("message", "")).strip()
    if not message:
        return jsonify({"reply": "Ask me anything about your trip!", "cards": []})
    history = data.get("history") or []
    if not isinstance(history, list):
        history = []
    user_eml = data.get("eml")
    user_location = data.get("location")
    from ml.bot.chat import chat as run_chat
    result = run_chat(message[:2000], history=history[-10:],
                      user_eml=user_eml, user_location=user_location)
    return jsonify(result)


# --------------------------------------------------------------- nearby (OSM)
@app.post("/nearby")
def nearby():
    data = _body()
    place = str(data.get("place", "")).strip()[:120]
    if not place:
        return jsonify({"status": "error", "error": "place required"}), 400
    from ml.geo.places import nearby_places, TRIP_MODES
    mode = data.get("mode", "day")
    if not isinstance(mode, str) or mode not in TRIP_MODES:
        mode = "day"
    raw_interests = data.get("interests") or []
    if isinstance(raw_interests, str):
        raw_interests = [s.strip() for s in raw_interests.split(",")]
    elif not isinstance(raw_interests, list):
        raw_interests = []
    interests = [i.lower() for i in raw_interests if isinstance(i, str) and i.lower() in CANONICAL_ACTIVITIES]
    limit = _clamp_int(data.get("limit"), 1, 30, 12)
    result = nearby_places(place, mode=mode, interests=interests, limit=limit)
    if "error" in result:
        return jsonify({"status": "error", "error": result["error"]}), 404
    result["status"] = "ok"
    return jsonify(result)


# --------------------------------------------------------------- route builder
@app.post("/route")
def route():
    data = _body()
    place = str(data.get("place", "")).strip()[:120]
    if not place:
        return jsonify({"status": "error", "error": "place required"}), 400
    raw_interests = data.get("interests") or []
    if isinstance(raw_interests, str):
        raw_interests = [s.strip() for s in raw_interests.split(",")]
    elif not isinstance(raw_interests, list):
        raw_interests = []
    interests = [i.lower() for i in raw_interests if isinstance(i, str) and i.lower() in CANONICAL_ACTIVITIES]
    stops = _clamp_int(data.get("stops"), 2, 8, 4)

    destination = str(data.get("destination", "")).strip()[:120]
    if destination:
        from ml.geo.places import build_route_between
        result = build_route_between(place, destination, interests=interests, stops=stops)
    else:
        from ml.geo.places import build_route, TRIP_MODES
        mode = data.get("mode", "weekend")
        if not isinstance(mode, str) or mode not in TRIP_MODES:
            mode = "weekend"
        result = build_route(place, mode=mode, interests=interests, stops=stops)

    if "error" in result:
        return jsonify({"status": "error", "error": result["error"]}), 404
    result["status"] = "ok"
    return jsonify(result)


# --------------------------------------------------------------- where to stay
@app.post("/stays")
def stays():
    data = _body()
    dest = str(data.get("destination") or "").strip()[:120]

    def _num(v, lo, hi):
        try:
            f = float(v)
            return f if lo <= f <= hi and f == f else None
        except (TypeError, ValueError, OverflowError):
            return None

    lat, lon = _num(data.get("lat"), -90, 90), _num(data.get("lon"), -180, 180)
    if not dest and (lat is None or lon is None):
        return jsonify({"status": "error", "error": "destination required"}), 400
    days = _clamp_int(data.get("days"), 1, 30, 3)
    party = _clamp_int(data.get("party_size"), 1, 20, 1)
    top_n = _clamp_int(data.get("top_n"), 1, 12, 6)
    style = str(data.get("travel_style") or "mid-range").lower()
    if style not in VALID_STYLES:
        style = "mid-range"
    raw = data.get("interests") or []
    if isinstance(raw, str):
        raw = [s.strip() for s in raw.split(",")]
    elif not isinstance(raw, list):
        raw = []
    tt = data.get("trip_type")
    if isinstance(tt, str) and tt.strip():
        raw = list(raw) + [tt]
    raw = [i for i in raw if isinstance(i, str)][:12]
    stops = data.get("stops")
    stops = [s for s in stops if isinstance(s, dict)][:20] if isinstance(stops, list) else []
    from ml.stay.recommend import recommend
    result = recommend(destination=dest, days=days, interests=raw, travel_style=style, party_size=party,
                       stops=stops, lat=lat if lon is not None else None, lon=lon if lat is not None else None, top_n=top_n)
    if result.get("status") == "error":
        return jsonify(result), (503 if result.get("retryable") else 404)
    return jsonify(result)


# --------------------------------------------------------------- itinerary
@app.post("/itinerary")
def itinerary():
    data = _body()
    dest = data.get("destination")
    if not dest:
        return jsonify({"status": "error", "error": "destination required"}), 400
    days = _clamp_int(data.get("days"), 1, 21, 5)
    party = _clamp_int(data.get("party_size"), 1, 20, 1)
    month = data.get("month")
    month = _clamp_int(month, 1, 12, None) if month not in (None, "") else None
    style = str(data.get("travel_style", "mid-range")).lower()
    if style not in VALID_STYLES:
        style = "mid-range"
    from ml.itinerary.generate import generate
    result = generate(str(dest)[:120], days=days, travel_style=style, month=month, party_size=party)
    if "error" in result:
        return jsonify({"status": "error", "error": result["error"]}), 404
    result["status"] = "ok"
    return jsonify(result)


# ----------------------------------------------------------- analytics summary
@app.get("/analytics/summary")
def analytics_summary():
    cost_by_dest = fetch_all("""
        SELECT jf.canonical_dest AS destination, COUNT(*) AS n,
               ROUND(AVG(j.true_total)) AS avg_cost,
               ROUND(AVG(j.duration_days),1) AS avg_days,
               ROUND(AVG(jf.sentiment_score),3) AS avg_sentiment,
               d.popularity_tier AS tier
        FROM journal_features jf
        JOIN journals j ON j.entry_id = jf.entry_id
        LEFT JOIN destinations d ON d.canonical_name = jf.canonical_dest
        WHERE jf.canonical_dest IS NOT NULL
          AND j.eml NOT LIKE '%@real.journeyai' AND j.eml NOT LIKE '%@seed.journeyai' AND j.eml NOT LIKE '%@demo.journeyai'
        GROUP BY jf.canonical_dest, d.popularity_tier HAVING n >= 3
        ORDER BY n DESC
    """)
    sentiment_dist = fetch_all(
        "SELECT sentiment_label AS label, COUNT(*) AS n FROM journal_features "
        "GROUP BY sentiment_label")
    style_dist = fetch_all(
        "SELECT travel_style AS style, COUNT(*) AS n FROM journal_features "
        "GROUP BY travel_style ORDER BY n DESC")
    popular = fetch_all("""
        SELECT destination, COUNT(*) AS ratings, ROUND(AVG(rating),2) AS avg_rating
        FROM interactions WHERE rating IS NOT NULL
        GROUP BY destination ORDER BY avg_rating DESC, ratings DESC LIMIT 10
    """)
    totals = fetch_all("""
        SELECT COUNT(*) AS journals, COUNT(DISTINCT canonical_dest) AS destinations,
               COUNT(DISTINCT eml) AS travelers
        FROM journal_features
    """)
    # PRACTICAL: best value = high sentiment per rupee (experience per rupee spent)
    best_value = fetch_all("""
        SELECT jf.canonical_dest AS destination, COUNT(*) AS n,
               ROUND(AVG(j.true_total)) AS avg_cost,
               ROUND(AVG(jf.sentiment_score),3) AS sentiment,
               ROUND(AVG(jf.sentiment_score) / (AVG(j.true_total)/10000), 3) AS value_score
        FROM journal_features jf JOIN journals j ON j.entry_id=jf.entry_id
        WHERE jf.canonical_dest IS NOT NULL AND j.true_total > 0
          AND j.eml NOT LIKE '%@real.journeyai' AND j.eml NOT LIKE '%@seed.journeyai' AND j.eml NOT LIKE '%@demo.journeyai'
        GROUP BY jf.canonical_dest HAVING n >= 3
        ORDER BY value_score DESC LIMIT 8
    """)
    # PRACTICAL: cheapest months to travel (avg daily spend by visit month)
    cheapest_months = fetch_all("""
        SELECT MONTH(j.dv) AS month, COUNT(*) AS n,
               ROUND(AVG(j.true_total / GREATEST(j.duration_days,1))) AS avg_daily
        FROM journals j WHERE j.dv IS NOT NULL AND j.dv <> '' AND j.true_total > 0
          AND j.eml NOT LIKE '%@real.journeyai' AND j.eml NOT LIKE '%@seed.journeyai' AND j.eml NOT LIKE '%@demo.journeyai'
        GROUP BY MONTH(j.dv) HAVING month BETWEEN 1 AND 12 AND n >= 3 ORDER BY month
    """)
    # PRACTICAL: budget vs luxury daily cost range per popular destination
    cost_ranges = fetch_all("""
        SELECT jf.canonical_dest AS destination,
               ROUND(MIN(j.true_total/GREATEST(j.duration_days,1))) AS min_daily,
               ROUND(MAX(j.true_total/GREATEST(j.duration_days,1))) AS max_daily,
               COUNT(*) AS n
        FROM journal_features jf JOIN journals j ON j.entry_id=jf.entry_id
        WHERE jf.canonical_dest IS NOT NULL AND j.true_total > 0
          AND j.eml NOT LIKE '%@real.journeyai' AND j.eml NOT LIKE '%@seed.journeyai' AND j.eml NOT LIKE '%@demo.journeyai'
        GROUP BY jf.canonical_dest HAVING n >= 5 ORDER BY n DESC LIMIT 10
    """)
    return jsonify({
        "status": "ok",
        "totals": totals[0] if totals else {},
        "cost_by_destination": cost_by_dest,
        "sentiment_distribution": sentiment_dist,
        "style_distribution": style_dist,
        "popular_destinations": popular,
        "best_value": best_value,
        "cheapest_months": cheapest_months,
        "cost_ranges": cost_ranges,
        "cost_metrics": model_metrics(),
    })


# ---------------------------------------------------- personal analytics
@app.get("/analytics/personal")
def analytics_personal():
    eml = request.args.get("eml", "")
    if not eml:
        return jsonify({"status": "error", "error": "eml required"}), 400
    stats = fetch_all("""
        SELECT COUNT(*) AS trips, COALESCE(ROUND(SUM(true_total)),0) AS total_spent,
               COALESCE(ROUND(AVG(true_total)),0) AS avg_trip,
               COALESCE(ROUND(AVG(duration_days),1),0) AS avg_days
        FROM journals WHERE eml=%s
    """, (eml,))
    by_cat = fetch_all("""
        SELECT COALESCE(ROUND(SUM(food_total)),0) food, COALESCE(ROUND(SUM(transport_total)),0) transport,
               COALESCE(ROUND(SUM(accommodation_total)),0) accommodation,
               COALESCE(ROUND(SUM(shopping_total)),0) shopping, COALESCE(ROUND(SUM(fees_misc_total)),0) fees_misc
        FROM journals WHERE eml=%s
    """, (eml,))
    trips = fetch_all("""
        SELECT Title, City, true_total, duration_days FROM journals
        WHERE eml=%s ORDER BY true_total DESC
    """, (eml,))
    community_avg = fetch_all("SELECT IF(COUNT(*) >= 3, ROUND(AVG(true_total)), 0) a FROM journals WHERE true_total>0 AND eml NOT LIKE '%@real.journeyai' AND eml NOT LIKE '%@seed.journeyai' AND eml NOT LIKE '%@demo.journeyai'")
    return jsonify({
        "status": "ok",
        "stats": stats[0] if stats else {},
        "by_category": by_cat[0] if by_cat else {},
        "trips": trips,
        "community_avg_trip": (community_avg[0]["a"] if community_avg else 0),
    })


# --------------------------------------------------------------- similar destinations
@app.post("/similar")
def similar_endpoint():
    data = _body()
    dest = str(data.get("destination", "")).strip()[:120]
    if not dest:
        return jsonify({"status": "error", "error": "destination required"}), 400
    same = data.get("same_region")
    same = same if isinstance(same, bool) else None
    from ml.recommender.similar import get_model
    res = get_model().similar(dest, top_n=_clamp_int(data.get("top_n"), 1, 12, 6), same_region=same)
    if res is None:
        return jsonify({"status": "error", "error": "unknown destination"}), 404
    res["status"] = "ok"
    return jsonify(res)


# --------------------------------------------------------------- destination profile (guide + compare pages)
@app.post("/destination")
def destination_endpoint():
    data = _body()
    if data.get("list"):
        from ml.recommender.profile_api import list_names
        return jsonify({"status": "ok", "destinations": list_names()})
    names = data.get("destinations")
    names = names if isinstance(names, list) else [data.get("destination", "")]
    names = [str(n).strip()[:120] for n in names if str(n).strip()][:3]
    if not names:
        return jsonify({"status": "error", "error": "destination required"}), 400
    month = data.get("month")
    month = _clamp_int(month, 1, 12, None) if month not in (None, "") else None
    from ml.recommender.profile_api import get_profile
    out = [get_profile(n, month) for n in names]
    if all(o is None for o in out):
        return jsonify({"status": "error", "error": "unknown destination"}), 404
    return jsonify({"status": "ok", "destinations": [o for o in out if o], "results": out})


# --------------------------------------------------------------- journal authenticity (advisory)
@app.post("/authenticity")
def authenticity_endpoint():
    data = _body()
    text = str(data.get("text", ""))[:20000]
    if not text.strip():
        return jsonify({"status": "error", "error": "text required"}), 400
    author = data.get("eml")
    author = str(author)[:190] if author else None
    eid = data.get("entry_id")
    eid = int(eid) if isinstance(eid, int) or (isinstance(eid, str) and eid.isdigit()) else None
    from ml.trust.authenticity import score
    res = score(text, author=author, exclude_entry_id=eid)
    res["status"] = "ok"
    return jsonify(res)


if __name__ == "__main__":
    import logging
    import os

    host = os.environ.get("JOURNEYAI_ML_HOST", "127.0.0.1")   # keep on loopback; only PHP talks to it
    port = int(os.environ.get("JOURNEYAI_ML_PORT", "5000"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    print("Loading JourneyAI models...")
    _reco()  # warm the models at boot
    try:
        from waitress import serve   # production WSGI server (pip install waitress)
        print(f"Models loaded. Serving with waitress on http://{host}:{port}")
        serve(app, host=host, port=port, threads=8, ident="journeyai")
    except ImportError:
        print(f"waitress not installed - falling back to Flask's dev server on http://{host}:{port}")
        app.run(host=host, port=port, debug=False)
