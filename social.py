"""Daily social media posts (Instagram + Facebook page).

Pure helpers used by main.py:
- build_profile(): Claude summarizes the store (from the site's data) into a "business profile" text.
- write_post(): Claude writes a Hebrew caption + hashtags for an idea, using the profile and history.
- compose_image(): a branded square image (1080x1080) from product photos + the logo.
- Meta Graph API: find the page + Instagram account from the token, publish a photo to both.

Nothing here publishes on its own: main.py publishes only after the owner approves a draft.
Keys come from environment variables only (ANTHROPIC_API_KEY, META_SYSTEM_USER_TOKEN).
"""
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date

SOCIAL_AI_MODEL = os.environ.get("SOCIAL_AI_MODEL", "claude-opus-5-5")
GRAPH = "https://graph.facebook.com/v23.0"

# Jewish / Israeli dates (Gregorian). REST days: no draft that day. Others: content ideas only.
# The owner can also mark closed days in the admin panel (special_days), which are skipped too.
HOLIDAYS = [
    # (date, name, is_rest_day)
    ("2026-12-05", "חנוכה", False), ("2026-12-12", "חנוכה (נר שמיני)", False),
    ("2027-01-23", "ט״ו בשבט", False),
    ("2027-03-23", "פורים", False),
    ("2027-04-22", "פסח", True), ("2027-04-28", "שביעי של פסח", True),
    ("2027-05-12", "יום העצמאות", False), ("2027-05-25", "ל״ג בעומר", False),
    ("2027-06-11", "שבועות", True),
    ("2027-08-22", "ט״ו באב", False),
    ("2027-10-02", "ראש השנה", True), ("2027-10-03", "ראש השנה", True),
    ("2027-10-11", "יום כיפור", True),
    ("2027-10-16", "סוכות", True), ("2027-10-23", "שמחת תורה", True),
    ("2027-12-25", "חנוכה", False),
]


def is_rest_day(d: date) -> bool:
    return d.weekday() == 5 or any(h[0] == d.isoformat() and h[2] for h in HOLIDAYS)


def upcoming_holidays(d: date, days=21):
    out = []
    for ds, name, _rest in HOLIDAYS:
        hd = date.fromisoformat(ds)
        if 0 <= (hd - d).days <= days and name not in [n for n, _ in out]:
            out.append((name, (hd - d).days))
    return out


# ---------------------------------------------------------------- Claude

class SocialError(RuntimeError):
    """A failure with a Hebrew message that can be shown to the owner."""


def _claude(system, user, schema, max_tokens=4000):
    import anthropic
    client = anthropic.Anthropic()
    try:
        msg = client.messages.create(
            model=SOCIAL_AI_MODEL, max_tokens=max_tokens, system=system,
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": user}],
        )
    except anthropic.AuthenticationError:
        raise SocialError("מפתח ה-AI לא תקין (ANTHROPIC_API_KEY)")
    except anthropic.RateLimitError:
        raise SocialError("יותר מדי בקשות ל-AI כרגע. נסו שוב בעוד דקה.")
    except anthropic.APIStatusError as e:
        raise SocialError(f"שגיאה בשירות ה-AI ({e.status_code}). נסו שוב.")
    except anthropic.APIConnectionError:
        raise SocialError("אין חיבור לשירות ה-AI. נסו שוב.")
    if msg.stop_reason == "refusal":
        raise SocialError("ה-AI סירב לכתוב את הפוסט. נסו \"צור חדש\".")
    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    try:
        return json.loads(text)
    except ValueError:
        raise SocialError("תשובת ה-AI לא הייתה תקינה. נסו שוב.")


PROFILE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"profile": {"type": "string"}},
    "required": ["profile"],
}


def build_profile(site_facts: str) -> str:
    system = ("You write a concise business profile in Hebrew for a social media assistant. "
              "Base it ONLY on the facts given. Sections (short headings, bullet points): "
              "מי אנחנו, מה מוכרים (קטגוריות ומוצרי דגל), קהל יעד, טון כתיבה, איך קונים (איסוף/משלוחים/וולט), "
              "נושאים לתוכן שחוזרים לאורך השנה, מה לא לעשות. Max ~350 words.")
    return _claude(system, site_facts, PROFILE_SCHEMA, 3000)["profile"].strip()


POST_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "topic": {"type": "string", "description": "short Hebrew label of the idea, for the history (3-6 words)"},
        "product_ids": {"type": "array", "items": {"type": "integer"},
                        "description": "1-3 ids from the candidate list that appear in the picture"},
        "caption": {"type": "string", "description": "Hebrew post text, without hashtags"},
        "hashtags": {"type": "array", "items": {"type": "string"}, "description": "8-15 hashtags, each starting with #"},
    },
    "required": ["topic", "product_ids", "caption", "hashtags"],
}

POST_SYSTEM = """You write one daily social media post (Instagram + Facebook) for a small family baking & party supply store in Israel.
Write in natural, warm, everyday Hebrew, like the owner talking to her customers. Not salesy, no exaggerations, no invented facts.
Rules:
- Use only the facts in the business profile and the candidate products. Never invent prices, discounts, sales, stock or opening hours.
- Mention a price only if the owner's settings allow it, and then only the exact price given.
- 3-7 short lines, emojis in moderation, an easy call to action (come to the store / order on the site for pickup).
- Pick an idea that is DIFFERENT from the recent posts listed (different products, categories and angles).
- Seasonal hooks (upcoming holidays) are welcome when relevant.
- Hashtags: mix Hebrew and a few English, relevant to the products, plus #bakeparty.
- If the owner gave a note for this version, follow it."""


def write_post(profile, candidates, recent, today: date, allow_prices=True, note=None, previous=None):
    hol = upcoming_holidays(today)
    lines = [
        "## Business profile", profile or "(none yet)", "",
        f"## Today: {today.isoformat()} ({['שני','שלישי','רביעי','חמישי','שישי','שבת','ראשון'][today.weekday()]})",
        "Upcoming: " + (", ".join(f"{n} (in {d} days)" for n, d in hol) if hol else "no holiday soon"),
        f"Prices in the post: {'allowed' if allow_prices else 'do NOT mention prices'}", "",
        "## Candidate products (id | name | category | price)",
        *[f"{c['id']} | {c['name']} | {c['category']} | ₪{c['price']:.2f}" for c in candidates], "",
        "## Recent posts (do not repeat)",
        *([f"- {r}" for r in recent] or ["(none)"]),
    ]
    if previous:
        lines += ["", "## The previous version the owner did not want", previous]
    if note:
        lines += ["", "## Owner's note for this version", note]
    out = _claude(POST_SYSTEM, "\n".join(lines), POST_SCHEMA)
    valid = {c["id"] for c in candidates}
    out["product_ids"] = [i for i in out.get("product_ids", []) if i in valid][:3] or [candidates[0]["id"]]
    tags = []
    for t in out.get("hashtags") or []:
        t = "#" + t.strip().lstrip("#").replace(" ", "_")
        if len(t) > 1 and t not in tags:
            tags.append(t)
    out["hashtags"] = tags[:20]
    out["caption"] = out["caption"].strip()
    return out


# ---------------------------------------------------------------- image

BRAND = (224, 82, 118)        # site pink
BRAND_LIGHT = (253, 232, 238)


def compose_image(photo_paths, logo_path, size=1080):
    """A square post image: product photo(s) on white in a rounded card, pink frame, logo in the corner."""
    from PIL import Image, ImageDraw, ImageOps
    canvas = Image.new("RGB", (size, size), BRAND_LIGHT)
    d = ImageDraw.Draw(canvas)
    # soft diagonal bands for a branded look
    for i in range(-size, size * 2, 140):
        d.polygon([(i, 0), (i + 60, 0), (i + 60 - size, size), (i - size, size)], fill=(250, 220, 229))
    m = 60
    card = (m, m, size - m, size - m)
    d.rounded_rectangle(card, radius=48, fill="white", outline=BRAND, width=10)
    inner = (card[0] + 40, card[1] + 40, card[2] - 40, card[3] - 40)
    iw, ih = inner[2] - inner[0], inner[3] - inner[1]
    photos = []
    for p in photo_paths[:3]:
        try:
            im = Image.open(p); im = ImageOps.exif_transpose(im).convert("RGBA")
            photos.append(im)
        except Exception:
            continue
    if not photos:
        raise SocialError("לא נמצאה תמונה למוצרים שנבחרו")
    if len(photos) == 1:
        slots = [(inner[0], inner[1], iw, ih)]
    elif len(photos) == 2:
        slots = [(inner[0], inner[1], iw // 2 - 10, ih), (inner[0] + iw // 2 + 10, inner[1], iw // 2 - 10, ih)]
    else:
        slots = [(inner[0], inner[1], iw, ih // 2 - 10),
                 (inner[0], inner[1] + ih // 2 + 10, iw // 2 - 10, ih // 2 - 10),
                 (inner[0] + iw // 2 + 10, inner[1] + ih // 2 + 10, iw // 2 - 10, ih // 2 - 10)]
    for im, (x, y, w, h) in zip(photos, slots):
        im.thumbnail((w, h), Image.LANCZOS)
        canvas.paste(im, (x + (w - im.width) // 2, y + (h - im.height) // 2), im)
    try:
        logo = Image.open(logo_path).convert("RGB")
        ls = 170
        logo = ImageOps.fit(logo, (ls, ls))
        mask = Image.new("L", (ls, ls), 0); ImageDraw.Draw(mask).ellipse((0, 0, ls, ls), fill=255)
        lx, ly = size - m - ls + 30, size - m - ls + 30
        d.ellipse((lx - 8, ly - 8, lx + ls + 8, ly + ls + 8), fill="white", outline=BRAND, width=6)
        canvas.paste(logo, (lx, ly), mask)
    except Exception:
        pass
    buf = io.BytesIO()
    canvas.save(buf, "JPEG", quality=90, optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------- Meta Graph API

def meta_token():
    return os.environ.get("META_SYSTEM_USER_TOKEN", "").strip()


def _graph(method, path, params=None, timeout=40):
    params = dict(params or {})
    url = f"{GRAPH}/{path.lstrip('/')}"
    data = None
    if method == "GET":
        url += "?" + urllib.parse.urlencode(params)
    else:
        data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode()).get("error", {})
        except Exception:
            err = {}
        code, msg = err.get("code"), err.get("error_user_msg") or err.get("message") or str(e)
        if code == 190:
            raise SocialError("הטוקן של Meta לא תקין או שפג. צריך ליצור טוקן חדש למשתמש המערכת ולעדכן ב-Railway.")
        if code in (10, 200) or (isinstance(code, int) and 200 <= code < 300):
            raise SocialError(f"חסרה הרשאה באפליקציה של Meta: {msg[:200]}")
        raise SocialError(f"שגיאה מ-Meta: {msg[:240]}")
    except urllib.error.URLError:
        raise SocialError("אין חיבור לשרתים של Meta כרגע. נסו שוב.")


def find_accounts():
    """From the token: the Facebook page (+ its page token) and the Instagram business account linked to it.
    FB_PAGE_ID / IG_USER_ID env vars pick a specific one when the token sees several."""
    tok = meta_token()
    if not tok:
        raise SocialError("עוד לא הוגדר טוקן של Meta (META_SYSTEM_USER_TOKEN ב-Railway)")
    res = _graph("GET", "me/accounts", {"access_token": tok, "fields": "id,name,access_token,instagram_business_account{id,username}", "limit": 50})
    pages = res.get("data") or []
    if not pages:
        raise SocialError("הטוקן לא רואה אף דף פייסבוק. צריך לשייך את הדף למשתמש המערכת (הקצאת נכסים) וליצור טוקן מחדש.")
    want = os.environ.get("FB_PAGE_ID", "").strip()
    page = next((p for p in pages if p["id"] == want), None) if want else None
    page = page or next((p for p in pages if p.get("instagram_business_account")), pages[0])
    ig = page.get("instagram_business_account") or {}
    ig_id = os.environ.get("IG_USER_ID", "").strip() or ig.get("id")
    return {"page_id": page["id"], "page_name": page.get("name"), "page_token": page.get("access_token") or tok,
            "ig_id": ig_id, "ig_username": ig.get("username")}


def publish_facebook(acc, image_url, text):
    r = _graph("POST", f"{acc['page_id']}/photos", {"url": image_url, "caption": text, "published": "true",
                                                    "access_token": acc["page_token"]}, timeout=90)
    post_id = r.get("post_id") or r.get("id")
    return post_id, (f"https://www.facebook.com/{post_id}" if post_id else None)


def publish_instagram(acc, image_url, text):
    if not acc.get("ig_id"):
        raise SocialError("לא נמצא חשבון אינסטגרם עסקי שמחובר לדף הפייסבוק")
    tok = acc["page_token"]
    c = _graph("POST", f"{acc['ig_id']}/media", {"image_url": image_url, "caption": text, "access_token": tok}, timeout=90)
    cid = c.get("id")
    for _ in range(20):            # Instagram downloads and processes the image first
        st = _graph("GET", cid, {"fields": "status_code", "access_token": tok}).get("status_code")
        if st == "FINISHED":
            break
        if st == "ERROR":
            raise SocialError("אינסטגרם לא הצליח לעבד את התמונה")
        time.sleep(3)
    r = _graph("POST", f"{acc['ig_id']}/media_publish", {"creation_id": cid, "access_token": tok}, timeout=90)
    mid = r.get("id")
    link = None
    try:
        link = _graph("GET", mid, {"fields": "permalink", "access_token": tok}).get("permalink")
    except SocialError:
        pass
    return mid, link
