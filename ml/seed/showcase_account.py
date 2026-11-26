"""
One showcase account, filled with real material and clearly labelled as sample content.

  ml/venv/Scripts/python.exe -m ml.seed.showcase_account            # create (replaces an earlier showcase)
  ml/venv/Scripts/python.exe -m ml.seed.showcase_account --remove   # delete the account and its files

What is real: places and descriptions (Wikivoyage, CC BY-SA), photographs (Wikimedia Commons, credited in each
caption), costs (JourneyAI price model, shown as estimates), itineraries and routes (the app's own planner).
What is NOT here: visits that never happened written up as experiences, ratings, likes, comments or reviews.
The e-mail domain @demo.journeyai keeps this content out of model training and the insights cost charts.

Needs Apache, MySQL and the ML service. The password is printed once and stored only as a hash.
"""
import argparse
import hashlib
import html
import io
import json
import os
import re
import secrets
import subprocess
import time
from datetime import date, timedelta

import requests
from PIL import Image

from ml.db import get_connection

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BASE = os.environ.get("BASE_URL", "http://localhost/travel_journel").rstrip("/")
ML = "http://127.0.0.1:5000"
EMAIL = "showcase@demo.journeyai"
PHP = r"C:\xampp\php\php.exe"
UA = {"User-Agent": "TravelJournalImageBot/1.0 (educational project; low-rate)"}
PREFIX = "Sample plan"
CACHE = os.path.join(ROOT, "ml", "data", "raw", "showcase_photos")
NOTICE = ("Sample plan made to show what JourneyAI can do. It is not a record of a real visit. Places and descriptions "
          "come from Wikivoyage (CC BY-SA), photos from Wikimedia Commons, and costs are estimates from the price model.")

TRIPS = [
    ("Jaipur", 3, ["Amber Fort", "Hawa Mahal", "City Palace, Jaipur", "Jal Mahal", "Jantar Mantar, Jaipur", "Nahargarh Fort"]),
    ("Udaipur", 3, ["City Palace, Udaipur", "Lake Pichola", "Jag Mandir", "Fateh Sagar Lake", "Monsoon Palace"]),
    ("Jaisalmer", 2, ["Jaisalmer Fort", "Gadisar Lake", "Patwon Ki Haveli", "Bada Bagh", "Thar Desert"]),
    ("Munnar", 3, ["Munnar", "Eravikulam National Park", "Anamudi", "Mattupetty Dam"]),
    ("Varanasi", 2, ["Dashashwamedh Ghat", "Manikarnika Ghat", "Sarnath", "Kashi Vishwanath Temple", "Ghats in Varanasi"]),
]


def get(url, params=None):
    """A polite GET that waits when Wikimedia asks it to."""
    for attempt in range(6):
        time.sleep(1.5)
        r = requests.get(url, params=params, headers=UA, timeout=60)
        if r.status_code != 429:
            r.raise_for_status()
            return r
        wait = r.headers.get("Retry-After", "")
        wait = min(90, int(wait) if wait.isdigit() else 15 * (attempt + 1))
        print(f"   Wikimedia asks to wait {wait}s")
        time.sleep(wait)
    r.raise_for_status()


def commons_photos(titles, want=4):
    """Freely licensed lead photos of Wikipedia articles -> [(label, jpeg bytes, credit)]. Two batched lookups per city."""
    cached = os.path.join(CACHE, hashlib.sha1("|".join(titles).encode()).hexdigest())
    if os.path.exists(cached + ".json"):
        with open(cached + ".json", encoding="utf-8") as f:
            return [(m["label"], open(m["file"], "rb").read(), m["credit"]) for m in json.load(f)]
    q = get("https://en.wikipedia.org/w/api.php", {"action": "query", "format": "json", "titles": "|".join(titles), "redirects": 1,
                                                    "prop": "pageimages", "piprop": "name", "pilimit": 50}).json()["query"]
    moved = {x["from"]: x["to"] for k in ("normalized", "redirects") for x in q.get(k, [])}
    image = {p["title"]: p.get("pageimage") for p in q["pages"].values()}
    files = {}
    for t in titles:
        end = moved.get(moved.get(t, t), moved.get(t, t))
        if image.get(end):
            files["File:" + image[end].replace("_", " ")] = t.split(",")[0]
    if not files:
        return []
    q = get("https://commons.wikimedia.org/w/api.php", {"action": "query", "format": "json", "titles": "|".join(files),
                                                         "prop": "imageinfo", "iiprop": "url|extmetadata", "iiurlwidth": 1280}).json()["query"]
    out = []
    order = list(files)
    for page in sorted(q["pages"].values(), key=lambda p: order.index(p["title"]) if p["title"] in order else 99):
        info = (page.get("imageinfo") or [None])[0]
        if not info or page["title"] not in files or len(out) >= want:
            continue                     # not on Commons (a non-free local file)
        meta = info.get("extmetadata", {})
        lic = meta.get("LicenseShortName", {}).get("value", "")
        if not re.match(r"(CC0|CC BY|Public domain)", lic, re.I) or re.search(r"NC|ND", lic):
            continue
        artist = html.unescape(re.sub(r"<[^>]+>", "", meta.get("Artist", {}).get("value", ""))).strip()
        artist = re.sub(r"\s+", " ", artist)[:60] or "unknown author"
        try:
            raw = get(info.get("thumburl") or info["url"])
            im = Image.open(io.BytesIO(raw.content)).convert("RGB")
        except Exception as e:  # noqa: BLE001
            print("   photo skipped:", page["title"], "-", str(e)[:70])
            continue
        im.thumbnail((1600, 1600))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)     # re-encoding drops all metadata
        out.append((files[page["title"]], buf.getvalue(), f"Photo: {artist}, {lic}, via Wikimedia Commons"))
    if len(out) >= 2:
        os.makedirs(CACHE, exist_ok=True)
        index = []
        for i, (label, data, credit) in enumerate(out):
            path = f"{cached}-{i}.jpg"
            with open(path, "wb") as f:
                f.write(data)
            index.append({"label": label, "file": path, "credit": credit})
        with open(cached + ".json", "w", encoding="utf-8") as f:
            json.dump(index, f)
    return out


def sentence_cut(text, limit):
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[:end + 1] if end > 60 else cut.rsplit(" ", 1)[0] + " ..."


def php(code, stdin=""):
    r = subprocess.run([PHP, "-r", code], input=stdin, capture_output=True, text=True, cwd=ROOT, timeout=60)
    if r.returncode:
        raise RuntimeError(r.stdout + r.stderr)
    return r.stdout.strip()


def remove():
    conn = get_connection()
    try:
        with conn.cursor() as c:
            c.execute("SELECT COUNT(*) n FROM signup WHERE eml=%s", (EMAIL,))
            if not c.fetchone()["n"]:
                return False
    finally:
        conn.close()
    # the site's own account deletion removes rows, uploaded files and their screen-sized copies
    php("require 'connection.php'; require 'ja-lib.php'; ja_delete_user_data('" + EMAIL + "');")
    return True


def money(x):
    return str(int(round(x)))


def create():
    from ml.recommender.profile_api import get_profile
    from ml.cost.predict import predict_cost
    remove()
    password = "Show-" + secrets.token_urlsafe(9) + "#7a"
    hashed = php("echo password_hash(trim(stream_get_contents(STDIN)), PASSWORD_DEFAULT);", password)

    material = []
    for city, days, titles in TRIPS:
        prof = get_profile(city)
        if not prof:
            print("no profile for", city)
            continue
        notes = {l["name"].lower(): l.get("note") or "" for l in prof["landmarks"]}
        try:
            photos = commons_photos(titles)
        except Exception as e:  # noqa: BLE001
            print("   no photos for", city, "-", str(e)[:80])
            photos = []
        material.append((city, days, prof, notes, photos, predict_cost(prof["destination"], days, "mid-range", overnight=True)))
        print(f"{city}: {len(photos)} photos, {len(prof['landmarks'])} landmarks")

    conn = get_connection()
    ids = {}
    try:
        c = conn.cursor()
        c.execute("INSERT INTO signup (fname,lname,eml,psw,role,is_active,email_verified,handle,bio,trust_override,created_at) "
                  "VALUES ('JourneyAI','Showcase',%s,%s,'user',1,1,%s,%s,'trusted',NOW())",
                  (EMAIL, hashed, "showcase-" + secrets.token_hex(3),
                   "Sample account: example trip plans built from real places, photos and price reports. Not a traveller's experience."))
        c.execute("REPLACE INTO user_prefs (eml,home_city,default_budget,travel_style,party_size,interests) VALUES (%s,'Ahmedabad',25000,'mid-range',2,'history,temples,nature,food')", (EMAIL,))
        start = date.today() + timedelta(days=14)
        for n, (city, days, prof, notes, photos, cost) in enumerate(material):
            dest = prof["destination"]
            names = [l["name"] for l in prof["landmarks"]] or prof["attractions"]
            per = max(1, -(-min(len(names), days * 3) // days))
            lines = []
            for d in range(days):
                todays = names[d * per:(d + 1) * per]
                if todays:
                    lines.append(f"Day {d + 1}: " + "; ".join(todays) + ".")
                    for name in todays[:2]:
                        if notes.get(name.lower()):
                            lines.append(f"{name}: " + sentence_cut(notes[name.lower()], 240))
            b = cost["cost_breakdown"]
            basis = f"{cost['n_observations']} price reports" if cost["n_observations"] else "regional prices"
            estimate = (f"Estimated cost for one traveller, mid-range, {days} days: Rs {cost['predicted_cost']:,} "
                        f"(likely Rs {cost['low']:,} to Rs {cost['high']:,}), from {basis}. Not a receipt.")
            text = "\n\n".join([NOTICE, sentence_cut(prof["description"], 420), *lines, estimate])
            title = f"{PREFIX}: {city} in {days} days"
            dv = start + timedelta(days=n * 2)
            c.execute("INSERT INTO db (Title,Description,Country,City,cd,dv,dr,hn,address,ptv,tv,budget_target,eml,visibility,share_token,published_at,moderation_status) "
                      "VALUES (%s,%s,'India',%s,%s,%s,%s,'Not booked (sample plan)',%s,%s,'train',%s,%s,'public',%s,NOW(),'approved')",
                      (title, text, city, date.today(), dv, dv + timedelta(days=days), dest, ", ".join(names[:8]),
                       int(round(cost["high"] / 500.0) * 500), EMAIL, secrets.token_urlsafe(16)[:22]))
            entry = c.lastrowid
            food, trans, stay, fees = b["food"], b["transport"], b["accommodation"], b["fees_misc"]
            breakfast, lunch = round(food * .25), round(food * .35)
            c.execute("INSERT INTO db1 VALUES (" + ",".join(["%s"] * 16) + ")",
                      [money(v) for v in (breakfast, lunch, 0, food - breakfast - lunch, 0, 0, trans, 0, 0, 0, 0, 0, food, trans)] + [title, EMAIL])
            c.execute("INSERT INTO db2 VALUES (" + ",".join(["%s"] * 11) + ")",
                      (money(stay), "0", "0", "0", "0", "0", "0", "0", "0", title, EMAIL))
            c.execute("INSERT INTO db3 VALUES (" + ",".join(["%s"] * 17) + ")",
                      (money(fees), "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", "0", money(fees), "0", title,
                       money(food + trans + stay + fees), EMAIL))
            media = []
            for k, (label, data, credit) in enumerate(photos):
                rel = f"uploads/{secrets.token_hex(8)}.jpg"
                with open(os.path.join(ROOT, rel), "wb") as f:
                    f.write(data)
                caption = f"{label} (sample). {credit}"
                c.execute("INSERT INTO media (entry_id,eml,kind,filepath,caption,destination,is_public,likes,created_at,moderation_status,sha256,bytes,is_pinned) "
                          "VALUES (%s,%s,'photo',%s,%s,%s,1,0,NOW(),'approved',%s,%s,%s)",
                          (entry, EMAIL, rel, caption[:500], dest, hashlib.sha256(data).hexdigest(), len(data), int(n == 0 and k == 0)))
                mid = c.lastrowid
                for tag in (re.sub(r"[^a-z0-9]", "", city.lower()), "sample"):
                    c.execute("INSERT INTO hashtags (tag,uses) VALUES (%s,1) ON DUPLICATE KEY UPDATE uses=uses+1", (tag,))
                    c.execute("SELECT tag_id FROM hashtags WHERE tag=%s", (tag,))
                    c.execute("INSERT IGNORE INTO media_hashtags (media_id,tag_id) VALUES (%s,%s)", (mid, c.fetchone()["tag_id"]))
                media.append((rel, label, credit))
            ids[city] = dict(entry=entry, media=media, prof=prof, notes=notes, days=days, cost=cost)
        books(c, ids)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    saved_items(password, ids)
    return password


def books(c, ids):
    plans = [("Sample: Rajasthan in eight days", "Forts, lakes and desert", "retro-travel", ["Jaipur", "Udaipur", "Jaisalmer"]),
             ("Sample: Ghats and tea hills", "Munnar and Varanasi", "minimal", ["Munnar", "Varanasi"])]
    for title, sub, theme, cities in plans:
        cities = [x for x in cities if x in ids and ids[x]["media"]]
        if not cities:
            continue
        cover = ids[cities[0]]["media"][0]
        c.execute("INSERT INTO storybooks (eml,title,subtitle,theme,cover_img,visibility,share_token,page_order,moderation_status,created_at,updated_at,is_pinned) "
                  "VALUES (%s,%s,%s,%s,%s,'public',%s,'manual','approved',NOW(),NOW(),1)",
                  (EMAIL, title, sub, theme, cover[0], secrets.token_urlsafe(16)[:22]))
        book, order = c.lastrowid, 0

        def page(template, title_, body=None, pics=(), cost=None):
            nonlocal order
            slots = []
            for i in range(4):
                p = pics[i] if i < len(pics) else None
                slots += [p[0] if p else None, f"{p[1]}. {p[2]}"[:250] if p else None]
            c.execute("INSERT INTO storybook_pages (book_id,sort_order,template,title,body_text,photo_1,photo_1_cap,photo_2,photo_2_cap,photo_3,photo_3_cap,photo_4,photo_4_cap,cost_entry_id) "
                      "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", [book, order, template, title_, body] + slots + [cost])
            order += 1

        page("cover", title, sub + ". Sample content: not a record of a real visit.", [cover])
        for city in cities:
            t = ids[city]
            m = t["media"]
            page("story", city, sentence_cut(t["prof"]["description"], 480))
            first = next((x for x in t["notes"].values() if x), "")
            page("photo-caption", m[0][1], sentence_cut(first, 300), m[:1])
            if len(m) >= 3:
                page("two-photo", f"Two sights of {city}", "", m[1:3])
            page("cost-card", f"Estimated cost: {city}", None, cost=t["entry"])


def csrf(text):
    m = re.search(r'name="csrf" value="([a-f0-9]+)"', text) or re.search(r'JA_CSRF="([a-f0-9]+)"', text)
    return m.group(1) if m else ""


def saved_items(password, ids):
    """Saved trips, routes and packing lists, created through the site's own pages (which also proves they work)."""
    s = requests.Session()
    r = s.post(f"{BASE}/login.php", timeout=60, allow_redirects=False,
               data={"csrf": csrf(s.get(f"{BASE}/login.php", timeout=60).text), "eml": EMAIL, "password": password, "lgn": "1"})
    if r.status_code != 302:
        raise RuntimeError("the new account could not log in")
    token = csrf(s.get(f"{BASE}/profile.php", timeout=60).text)
    for city, days in (("Jaipur", 3), ("Udaipur", 3), ("Jaisalmer", 2), ("Munnar", 3)):
        s.post(f"{BASE}/save-itinerary.php", timeout=120, data={"csrf": token, "dest": ids.get(city, {}).get("prof", {}).get("destination", city),
                                                                "days": days, "style": "mid-range", "month": 12, "party": 2})
    for place, mode, interest, title in (("Jaipur", "day", "history", "Sample: Jaipur forts and palaces in a day"),
                                         ("Nadiad", "weekend", "temples", "Sample: temple weekend from Nadiad")):
        route = requests.post(f"{ML}/route", json={"place": place, "mode": mode, "interests": [interest], "stops": 8 if mode == "weekend" else 4}, timeout=180).json()
        if route.get("route"):
            data = {k: route[k] for k in ("origin", "route", "total_km", "mode_label") if k in route}
            s.post(f"{BASE}/save-route.php", timeout=60, data={"csrf": token, "action": "save", "title": title, "origin": place,
                                                               "mode": mode, "total_km": route["total_km"], "data": json.dumps(data)})
    for city, days in (("Jaipur", 3), ("Munnar", 3)):
        s.post(f"{BASE}/packing.php", timeout=60, data={"csrf": token, "do": "create", "destination": city, "days": days, "month": 12,
                                                        "style": "mid-range", "party": 2, "name": f"Sample: packing for {city}"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--remove", action="store_true")
    a = ap.parse_args()
    if a.remove:
        print("removed" if remove() else "nothing to remove")
        return
    password = create()
    print("\nSHOWCASE ACCOUNT READY")
    print("  email   :", EMAIL)
    print("  password:", password)


if __name__ == "__main__":
    main()
