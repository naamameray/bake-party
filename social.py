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
        detail = ""
        try:
            detail = (e.body or {}).get("error", {}).get("message", "") if isinstance(e.body, dict) else str(e.message)
        except Exception:
            detail = str(e)
        print(f"[SOCIAL] Claude API {e.status_code}: {detail}")
        if "credit balance" in detail.lower() or "billing" in detail.lower():
            raise SocialError("נגמר הקרדיט בחשבון של Claude. צריך להוסיף קרדיט ב-console.anthropic.com ← Billing.")
        if e.status_code in (529, 500, 503):
            raise SocialError("שירות ה-AI עמוס כרגע. נסו שוב בעוד כמה דקות.")
        raise SocialError(f"שגיאה בשירות ה-AI ({e.status_code}): {detail[:160]}")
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
        "headline": {"type": "string", "description": "big Hebrew title printed ON the image, 2-5 words, catchy"},
        "subline": {"type": "string", "description": "short Hebrew line under the title on the image (3-8 words), or empty"},
        "badge": {"type": "string", "description": "round sticker on the image, 1-2 short words (e.g. 'חדש!', 'לחנוכה'), or empty"},
        "scene": {"type": "string", "description": "ENGLISH prompt for an AI image model that receives photos of the chosen products: a styled, inviting, high-end commercial photo scene that fits the idea (props, surface, light, occasion), keeping the products exactly as in the photos, no text"},
        "story_he": {"type": "string", "description": "In simple Hebrew, 1-2 short sentences for the owner: what happens in the video (so she can approve the idea before it is made)"},
        "video_scene": {"type": "string", "description": "ENGLISH prompt for the FIRST FRAME of the video (vertical 9:16), made by an image model that receives the product photos. Follow the video style given in the user message."},
        "motion": {"type": "string", "description": "ENGLISH prompt for an AI video model (with sound) that animates that first frame for 8 seconds. Follow the video style given in the user message. No spoken words, no on-screen text."},
        "theme": {"type": "string", "enum": ["pink", "blue", "gold", "green", "purple"],
                  "description": "colours: blue = Hanukkah / winter, gold = birthdays & celebrations, green = Passover / Tu BiShvat / spring, purple = Purim, pink = everyday"},
    },
    "required": ["topic", "product_ids", "caption", "hashtags", "headline", "subline", "badge", "scene", "story_he", "video_scene", "motion", "theme"],
}

POST_SYSTEM = """You write one daily social media post (Instagram + Facebook) for a small family baking & party supply store in Israel.
Write in natural, warm, everyday Hebrew, like the owner talking to her customers. Not salesy, no exaggerations, no invented facts.
Rules:
- Use only the facts in the business profile and the candidate products. Never invent prices, discounts, sales, stock or opening hours.
- Mention a price only if the owner's settings allow it, and then only the exact price given.
- Short and inviting: 2-5 short lines (max ~350 characters), emojis in moderation, one easy call to action (come to the store / order on the site for pickup).
- The image gets a big headline, an optional short subline and an optional sticker: short, warm, eye-catching Hebrew. No prices on the image.
- Choose products that look good together and fit the idea (they are shown big in the picture).
- Pick an idea that is DIFFERENT from the recent posts listed (different products, categories and angles).
- Seasonal hooks (upcoming holidays) are welcome when relevant.
- Hashtags: mix Hebrew and a few English, relevant to the products, plus #bakeparty.
- If the owner gave a note for this version, follow it.
- "scene" is the still picture: an inviting, high-end commercial product photo.
- "video_scene" + "motion" are an 8-second Reel. Follow the video style below exactly."""

VIDEO_STYLES = {
    "funny": """Video style: FUNNY and CUTE, so kids AND parents keep watching to the end and want to share it.
- The products come alive as adorable 3D animated characters (Pixar-like): big googly eyes, tiny arms and legs, expressive faces,
  while keeping their real shape, colours and packaging so customers recognise them.
- A tiny story with a beginning, a funny twist and a happy ending in 8 seconds (for example: a cupcake slips on sprinkles and lands
  perfectly decorated; balloons try to lift a cake box away; a candle keeps blowing itself out; a whisk dances and splashes cream on everyone).
- The first second must grab attention (something surprising or silly happens right away).
- Bright, colourful, playful set; lively camera; cheerful bouncy music and cartoon sound effects (boing, pop, giggles, squeaks).
- Kid-safe and gentle: no scary moments, no violence, no real people, no spoken words, no text.""",
    "elegant": """Video style: ELEGANT and appetising, like a premium commercial.
- Realistic, beautifully lit scene; slow cinematic camera move (push-in / orbit); gentle magical motion such as sprinkles falling,
  candles flickering, confetti, steam, ribbons. Soft pleasant music. Products stay exactly as in the photos.
- No people, no spoken words, no text.""",
}


def write_post(profile, candidates, recent, today: date, allow_prices=True, note=None, previous=None, video_style="funny", topic=None):
    hol = upcoming_holidays(today)
    lines = [
        "## Business profile", profile or "(none yet)", "",
        f"## Today: {today.isoformat()} ({['שני','שלישי','רביעי','חמישי','שישי','שבת','ראשון'][today.weekday()]})",
        "Upcoming: " + (", ".join(f"{n} (in {d} days)" for n, d in hol) if hol else "no holiday soon"),
        f"Prices in the post: {'allowed' if allow_prices else 'do NOT mention prices'}", "",
        *(["## The topic the owner chose for today (the post must be about it)", topic, ""] if topic else []),
        "## Candidate products (id | name | category | price)", *_candidate_lines(candidates), "",
        VIDEO_STYLES.get(video_style) or VIDEO_STYLES["funny"], "",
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
    out["hashtags"] = _clean_tags(out.get("hashtags"))
    out["caption"] = out["caption"].strip()
    out["design"] = {"headline": (out.get("headline") or "").strip()[:60], "subline": (out.get("subline") or "").strip()[:80],
                     "badge": (out.get("badge") or "").strip()[:20],
                     "theme": out.get("theme") if out.get("theme") in THEMES else "pink",
                     "scene": (out.get("scene") or "").strip()[:1500], "motion": (out.get("motion") or "").strip()[:1500],
                     "video_scene": (out.get("video_scene") or "").strip()[:1500], "video_style": video_style,
                     "story_he": (out.get("story_he") or "").strip()[:300]}
    return out


# ---------------------------------------------------------------- product Reels made in code (product_reel.py, no paid video)

REEL_LOOKS = ("doily", "picnic", "window")

REEL_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "topic": {"type": "string", "description": "short Hebrew label of the idea, for the history (3-6 words)"},
        "hook": {"type": "array", "items": {"type": "string"},
                 "description": "the opening title, 1-2 lines, each up to 13 characters: a question or a promise that makes people stay (e.g. 'יש יום הולדת' / 'בקרוב?')"},
        "end_title": {"type": "string", "description": "title of the closing screen, 2-3 words, up to 16 characters"},
        "products": {
            "type": "array", "description": "3 to 5 products, in the order they appear",
            "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "id": {"type": "integer"},
                    "label": {"type": "string", "description": "the big title of this product's scene, 1-2 words, up to 11 characters, that continues the idea of the hook (e.g. 'לעוגה', 'לקיר', 'מתנה קטנה')"},
                    "name": {"type": "string", "description": "the product's name, shortened to up to 28 characters: what it is, without brand, size or codes unless they matter"},
                    "motion": {"type": "string", "enum": ["drop", "cake", "banner", "squish", "drive", "swing"],
                               "description": "how it moves. cake = ONLY for a cake stand or cake plate photographed empty (a drawn cake stacks up on it); banner = only for a wide banner or garland; squish = something soft; drive = something with wheels; swing = something light or hanging on a card; drop = everything else"},
                },
                "required": ["id", "label", "name", "motion"],
            }},
        "caption": {"type": "string", "description": "Hebrew post text, without hashtags"},
        "hashtags": {"type": "array", "items": {"type": "string"}, "description": "8-15 hashtags, each starting with #"},
    },
    "required": ["topic", "hook", "end_title", "products", "caption", "hashtags"],
}

REEL_SYSTEM = """You plan one short product Reel (Instagram + Facebook + TikTok) for a small family baking & party supply store in Israel.
The video is an animation of the store's own product photos: an opening title, then one scene per product (big label, product name, price),
then a closing screen with the store's name. There is no voice, so the words on the screen carry it.
Write in natural, warm, everyday Hebrew, like the owner talking to her customers. Not salesy, no exaggerations, no invented facts.
Rules:
- One clear idea connects all the scenes: the hook opens it, each label continues it, the closing title ends it.
- Follow the requested topic closely. Every product you choose must really fit it; 3 that fit are better than 5 that don't.
- Choose products that look different from each other (shape, colour, category). Never the same product twice.
- Use only the facts in the business profile and the candidate products. Never invent prices, discounts, sales, stock or opening hours.
  Say "new" only about products marked NEW, and "sale" only about products marked SALE.
- No emojis in the words on the screen. Keep to the character limits: long lines become too small to read.
- The caption: 2-5 short lines (max ~350 characters), emojis in moderation, one easy call to action (come to the store / order on the site
  for pickup). Mention a price only if the owner's settings allow it, and then only the exact price given.
- Pick an idea that is DIFFERENT from the recent posts listed.
- Hashtags: mix Hebrew and a few English, relevant to the products, plus #bakeparty.
- If the owner gave a note for this version, follow it."""


def _candidate_lines(cands):
    return [f"{c['id']} | {c['name']} | {c['category']} | ₪{c['price']:.2f}" + (" | NEW" if c.get("new") else "") + (" | SALE" if c.get("sale") else "")
            for c in cands]


def _clean_tags(tags):
    out = []
    for t in tags or []:
        t = "#" + t.strip().lstrip("#").replace(" ", "_")
        if len(t) > 1 and t not in out:
            out.append(t)
    return out[:20]


def write_reel(profile, candidates, recent, today: date, allow_prices=True, note=None, previous=None, look="doily", topic=None):
    """Claude chooses the products and writes the words of a product Reel. The colours and the film are made in code."""
    hol = upcoming_holidays(today)
    lines = [
        "## Business profile", profile or "(none yet)", "",
        f"## Today: {today.isoformat()} ({['שני','שלישי','רביעי','חמישי','שישי','שבת','ראשון'][today.weekday()]})",
        "Upcoming: " + (", ".join(f"{n} (in {d} days)" for n, d in hol) if hol else "no holiday soon"),
        f"Prices in the caption: {'allowed' if allow_prices else 'do NOT mention prices'}", "",
        *(["## The topic the owner chose for today", topic, ""] if topic else []),
        "## Candidate products (id | name | category | price)", *_candidate_lines(candidates), "",
        "## Recent posts (do not repeat)", *([f"- {r}" for r in recent] or ["(none)"]),
    ]
    if previous:
        lines += ["", "## The previous version the owner did not want", previous]
    if note:
        lines += ["", "## Owner's note for this version", note]
    out = _claude(REEL_SYSTEM, "\n".join(lines), REEL_SCHEMA)
    by_id, products, seen = {c["id"]: c for c in candidates}, [], set()
    colors = ["butter", "sky", "peach", "mint", "rose"]
    shift = today.toordinal() % 5
    for p in out.get("products") or []:
        c = by_id.get(p.get("id"))
        if not c or c["id"] in seen or len(products) == 5:
            continue
        seen.add(c["id"])
        products.append({"id": c["id"], "label": (p.get("label") or "").strip()[:18] or c["name"][:18], "name": (p.get("name") or "").strip()[:40] or c["name"][:40],
                         "price": c["price"] if allow_prices else None, "motion": p.get("motion") or "drop", "color": colors[(shift + len(products)) % 5]})
    if len(products) < 2:
        raise SocialError("לא נמצאו מספיק מוצרים שמתאימים לנושא. נסו נושא אחר או כתבו אותו במילים אחרות.")
    hook = [h.strip()[:22] for h in out.get("hook") or [] if h.strip()][:2] or ["חדש", "בחנות"]
    reel = {"look": look if look in REEL_LOOKS else REEL_LOOKS[0], "hook": hook, "end_title": (out.get("end_title") or "").strip()[:24] or "מחכים לכם בחנות",
            "products": products}
    return {"topic": out["topic"], "product_ids": [p["id"] for p in products], "caption": out["caption"].strip(), "hashtags": _clean_tags(out.get("hashtags")),
            "design": {"video_style": "reel", "reel": reel, "headline": " ".join(hook)[:60], "subline": "", "badge": "", "theme": "pink",
                       "story_he": " ← ".join([" ".join(hook)] + [p["label"] for p in products] + [reel["end_title"]])[:300]}}


# ---------------------------------------------------------------- image

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
W, H = 1080, 1350          # 4:5, the tallest a feed post can be (Instagram and Facebook)

THEMES = {   # background top, background bottom, accent, dark text, confetti colours
    "pink":   ((255, 226, 236), (255, 244, 232), (224, 82, 118), (74, 38, 52), [(224, 82, 118), (255, 183, 77), (129, 212, 250), (255, 255, 255)]),
    "blue":   ((224, 236, 255), (255, 247, 226), (41, 84, 178), (28, 40, 82), [(41, 84, 178), (230, 172, 40), (255, 255, 255), (129, 190, 255)]),
    "gold":   ((255, 242, 212), (255, 228, 236), (196, 132, 0), (84, 52, 20), [(214, 154, 20), (224, 82, 118), (255, 255, 255), (255, 214, 120)]),
    "green":  ((228, 246, 234), (255, 248, 230), (46, 139, 87), (28, 68, 46), [(46, 139, 87), (255, 183, 77), (224, 82, 118), (255, 255, 255)]),
    "purple": ((240, 228, 255), (255, 232, 243), (138, 63, 209), (60, 30, 90), [(138, 63, 209), (255, 183, 77), (224, 82, 118), (255, 255, 255)]),
}


def _font(bold, size):
    from PIL import ImageFont
    return ImageFont.truetype(os.path.join(FONT_DIR, "Rubik-ExtraBold.ttf" if bold else "Rubik-Regular.ttf"), size)


def _has_raqm():
    from PIL import features
    try:
        return features.check("raqm")
    except Exception:
        return False


def _visual(text):
    """Right-to-left text for Pillow without libraqm: reverse it, keeping numbers / English as they are."""
    import re
    toks = re.findall(r"[A-Za-z0-9₪][A-Za-z0-9&.,:%/'₪-]*[A-Za-z0-9%₪]|[A-Za-z0-9₪]|.", text)
    mirror = {"(": ")", ")": "(", "[": "]", "]": "["}
    return "".join(mirror.get(t, t) for t in reversed(toks))


def _draw_rtl(d, xy, text, font, fill, anchor="ma"):
    if _has_raqm():
        d.text(xy, text, font=font, fill=fill, anchor=anchor, direction="rtl")
    else:
        d.text(xy, _visual(text), font=font, fill=fill, anchor=anchor)


def _text_w(d, text, font):
    kw = {"direction": "rtl"} if _has_raqm() else {}
    b = d.textbbox((0, 0), text if kw else _visual(text), font=font, **kw)
    return b[2] - b[0]


def _wrap(d, text, font, max_w, max_lines):
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if _text_w(d, t, font) <= max_w or not cur:
            cur = t
        else:
            lines.append(cur); cur = w
    if cur:
        lines.append(cur)
    return lines if len(lines) <= max_lines else None


def _trim_white(im, pad=True):
    """Crops the white margin around a product photographed on white."""
    from PIL import ImageChops, Image
    rgb = im.convert("RGB")
    bg = Image.new("RGB", rgb.size, (255, 255, 255))
    diff = ImageChops.difference(rgb, bg).convert("L").point(lambda v: 255 if v > 18 else 0)
    if im.mode == "RGBA" and im.split()[3].getextrema()[0] < 250:      # really transparent around the product
        diff = ImageChops.lighter(diff, im.split()[3].point(lambda v: 255 if v > 20 else 0))
    box = diff.getbbox()
    if not box:
        return im
    pad = int(max(box[2] - box[0], box[3] - box[1]) * 0.04) if pad else 0
    box = (max(0, box[0] - pad), max(0, box[1] - pad), min(im.width, box[2] + pad), min(im.height, box[3] + pad))
    return im.crop(box)


def _white_border(im):
    """True when the photo's edges are (almost) white: a product photographed / cut out on white."""
    rgb = im.convert("RGB"); rgb.thumbnail((200, 200))
    w, h = rgb.size; px = rgb.load()
    edge = [px[x, y] for x in range(w) for y in (0, h - 1)] + [px[x, y] for y in range(h) for x in (0, w - 1)]
    if im.mode == "RGBA" and im.split()[3].getextrema()[0] < 250:
        a = im.split()[3]; a.thumbnail((200, 200)); ap = a.load()
        edge = [c for c, (x, y) in zip(edge, [(x, y) for x in range(w) for y in (0, h - 1)] + [(x, y) for y in range(h) for x in (0, w - 1)]) if ap[x, y] > 20]
        if not edge:
            return True
    white = sum(1 for r, g, b in edge if r > 235 and g > 235 and b > 235)
    return white / len(edge) > 0.85


def _card(photo, w, h, radius=44, fill=True):
    """A white rounded card with the product (or a photo filling it) and a soft shadow. Returns RGBA."""
    from PIL import Image, ImageDraw, ImageFilter, ImageOps
    sh = 28
    out = Image.new("RGBA", (w + sh * 2, h + sh * 2), (0, 0, 0, 0))
    shadow = Image.new("L", out.size, 0)
    ImageDraw.Draw(shadow).rounded_rectangle((sh, sh + 10, sh + w, sh + h + 10), radius, fill=90)
    shadow = shadow.filter(ImageFilter.GaussianBlur(16))
    out.paste((60, 30, 40, 255), (0, 0), shadow)
    card = Image.new("RGBA", (w, h), (255, 255, 255, 255))
    if not fill:
        tight = _trim_white(photo, pad=False)
        if not _white_border(tight):
            photo, fill = tight, True     # a photo with a real background (after cutting white margins) fills the card
        else:
            photo = _trim_white(photo)
    if fill:                      # the owner's own photo: fill the card
        ph = ImageOps.fit(photo.convert("RGB"), (w, h), Image.LANCZOS)
        card.paste(ph, (0, 0))
    else:                         # a product on white: as big as fits, centred
        ph = photo
        m = int(min(w, h) * 0.08)
        ph.thumbnail((w - 2 * m, h - 2 * m), Image.LANCZOS)
        if ph.width < (w - 2 * m) * 0.8 and ph.height < (h - 2 * m) * 0.8:
            s = min((w - 2 * m) / ph.width, (h - 2 * m) / ph.height)
            ph = ph.resize((int(ph.width * s), int(ph.height * s)), Image.LANCZOS)
        card.paste(ph, ((w - ph.width) // 2, (h - ph.height) // 2), ph if ph.mode == "RGBA" else None)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius, fill=255)
    out.paste(card, (sh, sh), mask)
    return out


def _paste_rot(canvas, im, cx, cy, angle):
    from PIL import Image
    if angle:
        im = im.rotate(angle, resample=Image.BICUBIC, expand=True)
    canvas.alpha_composite(im, (int(cx - im.width / 2), int(cy - im.height / 2)))


def _backdrop(top, bottom, confetti, rnd):
    """The post's background: a vertical gradient with confetti."""
    import math
    from PIL import Image, ImageDraw
    canvas = Image.new("RGBA", (W, H))
    grad = Image.linear_gradient("L").resize((W, H))
    canvas.paste(Image.composite(Image.new("RGB", (W, H), bottom), Image.new("RGB", (W, H), top), grad).convert("RGBA"))
    d = ImageDraw.Draw(canvas)
    for _ in range(70):
        x, y = rnd.randint(0, W), rnd.randint(0, H)
        c = rnd.choice(confetti) + (rnd.randint(110, 220),)
        if rnd.random() < 0.55:          # sprinkle
            L, ang = rnd.randint(14, 30), rnd.random() * 3.14
            dx, dy = math.cos(ang) * L / 2, math.sin(ang) * L / 2
            d.line((x - dx, y - dy, x + dx, y + dy), fill=c, width=8)
        else:
            r = rnd.randint(4, 10); d.ellipse((x - r, y - r, x + r, y + r), fill=c)
    return canvas


def _store_strip(canvas, logo_path, accent):
    """The store strip with the logo at the bottom of a post."""
    from PIL import Image, ImageDraw, ImageOps
    d = ImageDraw.Draw(canvas)
    d.rounded_rectangle((40, 1190, W - 40, 1310), radius=60, fill=accent + (255,))
    try:
        ls = 150
        logo = ImageOps.fit(Image.open(logo_path).convert("RGB"), (ls, ls))
        mask = Image.new("L", (ls, ls), 0); ImageDraw.Draw(mask).ellipse((0, 0, ls, ls), fill=255)
        lx, ly = W - 40 - ls - 10, 1250 - ls // 2
        d.ellipse((lx - 8, ly - 8, lx + ls + 8, ly + ls + 8), fill=(255, 255, 255, 255))
        canvas.paste(logo, (lx, ly), mask)
    except Exception:
        lx = W - 60
    tx = (40 + lx) // 2
    d.text((tx, 1215), "Bake & Party", font=_font(True, 44), fill=(255, 255, 255, 255), anchor="ma")
    _draw_rtl(d, (tx, 1266), "יוני נתניהו 25, גבעת שמואל · הזמנה באתר לאיסוף", _font(False, 30), (255, 255, 255, 235))


def compose_image(photo_paths, logo_path, headline="", subline="", badge="", theme="pink", own_photo=False, seed=None, **_):
    """A designed 1080x1350 post: occasion colours with confetti, a big Hebrew headline, the products
    on white cards (or the owner's own photo), a sticker, and the store strip with the logo at the bottom."""
    import random
    from PIL import Image, ImageDraw, ImageOps
    top, bottom, accent, dark, confetti = THEMES.get(theme) or THEMES["pink"]
    rnd = random.Random(seed if seed is not None else headline)
    canvas = _backdrop(top, bottom, confetti, rnd)
    d = ImageDraw.Draw(canvas)
    # headline + subline
    y = 70
    if headline:
        lines = None
        for size in (104, 94, 84):                     # one line if it fits big enough
            if _text_w(d, headline, _font(True, size)) <= W - 140:
                lines = [headline]; break
        if not lines:                                  # else two balanced lines
            words = headline.split()
            for size in (104, 92, 80, 70, 60):
                f = _font(True, size); best = None
                for i in range(1, len(words)):
                    a, b = " ".join(words[:i]), " ".join(words[i:])
                    wmax = max(_text_w(d, a, f), _text_w(d, b, f))
                    if wmax <= W - 140 and (not best or wmax < best[0]):
                        best = (wmax, [a, b])
                if best:
                    lines = best[1]; break
        if not lines:
            size = 60; lines = _wrap(d, headline, _font(True, size), W - 140, 3) or [headline]
        f = _font(True, size)
        for ln in lines:
            _draw_rtl(d, (W // 2 + 4, y + 5), ln, f, (255, 255, 255, 200))      # soft white outline
            _draw_rtl(d, (W // 2, y), ln, f, dark + (255,))
            y += int(size * 1.12)
    if subline:
        f = _font(False, 44)
        lines = _wrap(d, subline, f, W - 160, 2) or [subline]
        y += 6
        for ln in lines:
            _draw_rtl(d, (W // 2, y), ln, f, accent + (255,)); y += 56
    # products
    photos = []
    for p in photo_paths[:3]:
        try:
            photos.append(ImageOps.exif_transpose(Image.open(p)).convert("RGBA"))
        except Exception:
            continue
    if not photos:
        raise SocialError("לא נמצאה תמונה למוצרים שנבחרו")
    area_top, area_bot = max(y + 30, 330), 1150
    ah = area_bot - area_top
    cx = W // 2
    if own_photo or len(photos) == 1:
        s = min(ah, 820)
        _paste_rot(canvas, _card(photos[0], s, s, fill=own_photo), cx, area_top + ah / 2, 0)
    elif len(photos) == 2:
        s = min(int(ah * 0.86), 470)
        _paste_rot(canvas, _card(photos[1], s, s, fill=False), cx - 245, area_top + ah / 2 + 30, -5)
        _paste_rot(canvas, _card(photos[0], s, s, fill=False), cx + 245, area_top + ah / 2 - 30, 4)
    else:
        big, small = min(int(ah * 0.62), 520), min(int(ah * 0.46), 380)
        _paste_rot(canvas, _card(photos[1], small, small, fill=False), cx - 300, area_bot - small / 2 - 10, -6)
        _paste_rot(canvas, _card(photos[2], small, small, fill=False), cx + 300, area_bot - small / 2 - 10, 6)
        _paste_rot(canvas, _card(photos[0], big, big, fill=False), cx, area_top + big / 2 + 10, 0)
    d = ImageDraw.Draw(canvas)
    # sticker
    if badge:
        r = 112; bx, by = 150, area_top + 40
        stick = Image.new("RGBA", (2 * r + 20, 2 * r + 20), (0, 0, 0, 0))
        sd = ImageDraw.Draw(stick)
        sd.ellipse((10, 10, 10 + 2 * r, 10 + 2 * r), fill=accent + (255,), outline=(255, 255, 255, 255), width=8)
        f = _font(True, 46)
        blines = _wrap(sd, badge, f, 2 * r - 50, 2) or [badge]
        if len(blines) == 2:
            f = _font(True, 40); blines = _wrap(sd, badge, f, 2 * r - 40, 2) or blines
        lh = int(f.size * 1.08); ty = 10 + r - lh * len(blines) / 2
        for ln in blines:
            _draw_rtl(sd, (10 + r, ty), ln, f, (255, 255, 255, 255)); ty += lh
        _paste_rot(canvas, stick, bx, by + r, 12)
        d = ImageDraw.Draw(canvas)
    _store_strip(canvas, logo_path, accent)
    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, "JPEG", quality=90, optimize=True)
    return buf.getvalue()


def _plain(text):
    """The text without emojis (the font has none: they'd be printed as empty boxes)."""
    import re
    return re.sub(r"[^\u0000-\u024F\u0590-\u05FF\u2010-\u2027\u20AA]", "", text or "")


def _heart(d, cx, cy, r, fill):
    h = r / 2
    d.ellipse((cx - r, cy - r * 0.8, cx, cy + r * 0.2), fill=fill)
    d.ellipse((cx, cy - r * 0.8, cx + r, cy + r * 0.2), fill=fill)
    d.polygon([(cx - r * 0.93, cy), (cx - h, cy - h * 0.4), (cx + h, cy - h * 0.4), (cx + r * 0.93, cy), (cx, cy + r)], fill=fill)


def compose_review(photos_in, logo_path, quote, name="", theme="pink", headline="לקוחות מפרגנים"):
    """A designed 1080x1350 "happy customers" post: the customer's photos (up to 2: paths or images) and
    her own words, word for word (without emojis), in a speech bubble."""
    import random
    from PIL import Image, ImageDraw, ImageOps
    top, bottom, accent, dark, confetti = THEMES.get(theme) or THEMES["pink"]
    photos = []
    for p in photos_in[:2]:
        photos.append(p if isinstance(p, Image.Image) else ImageOps.exif_transpose(Image.open(p)).convert("RGB"))
    # the words: as big as fits. Line breaks in the message are kept.
    probe = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    paras = [" ".join(p.split()) for p in _plain(quote).splitlines() if p.strip()]
    if not any(paras):
        raise SocialError("חסרות המילים של הלקוח/ה")
    max_h = 300 if photos else 640
    for size in ((44, 40, 36, 32, 28) if photos else (64, 58, 52, 46, 40, 36, 32)):
        f = _font(True, size); lh = int(size * 1.3)
        lines = [ln for p in paras for ln in (_wrap(probe, p, f, W - 240, 99) or [p])]
        if lh * len(lines) <= max_h:
            break
    else:
        raise SocialError("ההודעה ארוכה מדי לתמונה. כדאי לקצר אותה למשפטים הכי יפים.")
    name = " ".join(_plain(name).split())[:30]
    bub_h = lh * len(lines) + 76 + (50 if name else 0)
    bub_bot = 1140 if photos else 700 + bub_h // 2
    bub_top = bub_bot - bub_h

    canvas = _backdrop(top, bottom, confetti, random.Random(quote))
    d = ImageDraw.Draw(canvas)
    f_h = _font(True, 100)
    _draw_rtl(d, (W // 2 + 4, 55), headline, f_h, (255, 255, 255, 200))
    _draw_rtl(d, (W // 2, 50), headline, f_h, dark + (255,))
    for i in (-1, 0, 1):
        _heart(d, W // 2 + i * 62, 202, 27 if i == 0 else 20, (224, 82, 118, 255))
    if photos:
        a_top, a_bot = 250, bub_top + 24            # the bubble overlaps the bottom of the photo a little
        ph = a_bot - a_top
        if len(photos) == 1:
            pw = int(max(620, min(W - 160, ph * photos[0].width / photos[0].height)))
            _paste_rot(canvas, _card(photos[0], pw, ph), W // 2, a_top + ph / 2, 0)
        else:
            _paste_rot(canvas, _card(photos[1], 460, ph), W // 2 - 242, a_top + ph / 2, 0)
            _paste_rot(canvas, _card(photos[0], 460, ph), W // 2 + 242, a_top + ph / 2, 0)
    bubble = _card(Image.new("RGB", (8, 8), (255, 255, 255)), W - 140, bub_h, radius=56)
    _paste_rot(canvas, bubble, W // 2, bub_top + bub_h / 2, 0)
    d = ImageDraw.Draw(canvas)
    d.polygon([(W - 200, bub_bot - 2), (W - 130, bub_bot - 2), (W - 130, bub_bot + 36)], fill=(255, 255, 255, 255))
    y = bub_top + 34
    for ln in lines:
        _draw_rtl(d, (W // 2, y), ln, f, dark + (255,)); y += lh
    if name:
        _draw_rtl(d, (W // 2, y + 6), name, _font(False, 34), accent + (255,))
    _store_strip(canvas, logo_path, accent)
    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, "JPEG", quality=92, optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------- Google AI (Gemini): scenes and video

GEMINI = "https://generativelanguage.googleapis.com/v1beta"
_model_cache = {}


def gemini_key():
    return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()


def _gem(method, path, body=None, timeout=120, raw=False, url=None):
    key = gemini_key()
    if not key:
        raise SocialError("עוד לא הוגדר מפתח של Google AI (GEMINI_API_KEY ב-Railway)")
    req = urllib.request.Request(url or f"{GEMINI}/{path.lstrip('/')}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
            return data if raw else json.loads(data.decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("error", {}).get("message", "")
        except Exception:
            msg = ""
        if e.code in (401, 403):
            raise SocialError("מפתח ה-AI של גוגל לא תקין או שאין לו הרשאה (GEMINI_API_KEY)")
        if e.code == 429:
            raise SocialError("הגעתם למכסה של גוגל AI (או שצריך להפעיל חיוב בחשבון). נסו שוב מאוחר יותר.")
        if e.code == 400 and ("billing" in msg.lower() or "paid" in msg.lower()):
            raise SocialError("ליצירת סרטונים צריך להפעיל חיוב (Billing) בחשבון של Google AI Studio")
        raise SocialError(f"שגיאה מגוגל AI ({e.code}): {msg[:200]}")
    except urllib.error.URLError:
        raise SocialError("אין חיבור לגוגל AI כרגע. נסו שוב.")


def _version_key(name):
    import re
    nums = [int(x) for x in re.findall(r"\d+", name)]
    return (0 if "preview" in name or "exp" in name else 1, nums)


def pick_models(tier="lite"):
    """The newest Gemini image model this key can use (looked up, since names change). GEMINI_IMAGE_MODEL overrides.
    Returns (image_model, None); video uses OMNI_MODEL."""
    if _model_cache.get("t", 0) < time.time() - 6 * 3600:
        models, token = [], None
        for _ in range(10):
            r = _gem("GET", "models?pageSize=200" + (f"&pageToken={token}" if token else ""))
            models += r.get("models") or []
            token = r.get("nextPageToken")
            if not token:
                break
        def names(pred):
            return [m["name"].split("/", 1)[-1] for m in models if pred(m)]
        _model_cache.update({"t": time.time(),
            "img": names(lambda m: "image" in m["name"] and "gemini" in m["name"]
                         and "generateContent" in (m.get("supportedGenerationMethods") or [])),
            "vid": []})
    img = _model_cache["img"]
    image = os.environ.get("GEMINI_IMAGE_MODEL") or (max(img, key=_version_key) if img else None)
    return image, None


def image_models():
    """Image models to try, best first: the chosen one, then the next newest ones (a new or preview model can fail)."""
    first, _ = pick_models()
    rest = [m for m in sorted(_model_cache.get("img") or [], key=_version_key, reverse=True) if m != first]
    return ([first] if first else []) + rest[:2]


def _b64(data):
    import base64
    return base64.b64encode(data).decode()


def _find(obj, keys):
    """First value found under any of keys, anywhere in a nested JSON."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and v:
                return v
        for v in obj.values():
            r = _find(v, keys)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find(v, keys)
            if r:
                return r
    return None


def ai_scene(photo_paths, prompt, aspect="4:5", person_paths=None):
    """A styled photo of OUR products in a scene (Gemini image model, the products given as reference).
    person_paths: photos of a real person who must appear (they go first, before the products). Returns JPEG bytes."""
    import base64
    models = image_models()
    if not models:
        raise SocialError("לחשבון של גוגל AI אין מודל ליצירת תמונות")
    parts = [{"text": prompt}]
    for p in list(person_paths or [])[:3] + list(photo_paths)[:3]:
        with open(p, "rb") as f:
            data = f.read()
        mime = "image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"
        parts.append({"inline_data": {"mime_type": mime, "data": _b64(data)}})
    body = {"contents": [{"parts": parts}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"], "imageConfig": {"aspectRatio": aspect}}}
    inline, errors = None, []
    for model in models:
        try:
            r = _gem("POST", f"models/{model}:generateContent", body, timeout=180)
        except Exception as e:                     # e.g. a model that's gone or needs billing: try the next one
            errors.append(f"{model}: {e}")
            continue
        for c in r.get("candidates") or []:
            for part in (c.get("content") or {}).get("parts") or []:
                inline = part.get("inlineData") or part.get("inline_data") or inline
        if inline and inline.get("data"):
            break
        errors.append(f"{model}: לא החזיר תמונה (אולי חסם את הבקשה)")
    if not inline or not inline.get("data"):
        raise SocialError("גוגל AI לא יצר תמונה. " + " | ".join(errors)[:400])
    from PIL import Image
    im = Image.open(io.BytesIO(base64.b64decode(inline["data"]))).convert("RGB")
    buf = io.BytesIO(); im.save(buf, "JPEG", quality=92)
    return buf.getvalue()


# Video: Gemini Omni Flash through the Interactions API (Veo in the Gemini API was shut down in October 2026).
# Price (Google, Dec 2026): about $0.07 per second at 720p, $0.104 at 1080p, audio included.
OMNI_MODEL = os.environ.get("OMNI_VIDEO_MODEL") or "gemini-omni-1.2-flash"
VIDEO_TIERS = {"lite": {"resolution": "720p", "duration": "8s"}, "fast": {"resolution": "1080p", "duration": "8s"}}
AVOID = {
         "recipe_dad": "Do not show any text, letters, subtitles or watermarks. Only this one man all the time, his face and look "
                       "unchanged from the first frame. Keep the products undistorted. Nothing dangerous in the kitchen.","funny": "Do not show any text, letters, subtitles or watermarks. No real people. Nothing scary or violent.",
         "elegant": "Do not show any text, letters, subtitles or watermarks. No people, faces or hands. Keep the products undistorted.",
         "recipe": "Do not show any text, letters, subtitles or watermarks. The same single person all the time, a fictional "
                   "character (not a celebrity). Keep the products undistorted. Nothing dangerous in the kitchen."}


def _video_from(inter):
    """The generated video in an interaction: (bytes or None, uri or None)."""
    import base64
    for step in reversed(inter.get("steps") or []):
        for c in step.get("content") or []:
            if c.get("type") == "video" or str(c.get("mime_type", "")).startswith("video/"):
                if c.get("data"):
                    return base64.b64decode(c["data"]), None
                if c.get("uri"):
                    return None, c["uri"]
    ov = inter.get("output_video") or {}
    if ov.get("data"):
        return base64.b64decode(ov["data"]), None
    return None, ov.get("uri")


def ai_video(start_jpeg, prompt, max_wait=900, tier="lite", style="funny"):
    """A short animated clip with sound (Gemini Omni Flash) that starts from our first-frame image. Returns MP4 bytes."""
    fmt = {"type": "video", "aspect_ratio": "9:16", **(VIDEO_TIERS.get(tier) or VIDEO_TIERS["lite"])}
    body = {"model": OMNI_MODEL,
            "input": [{"type": "image", "data": _b64(start_jpeg), "mime_type": "image/jpeg"},
                      {"type": "text", "text": "Animate this image: it is the first frame of the video. " + prompt + " "
                                               + (AVOID.get(style) or AVOID["funny"])}],
            "response_format": fmt}
    try:
        inter = _gem("POST", "interactions", {**body, "background": True}, timeout=120)
    except SocialError as e:
        if "(400)" not in str(e):
            raise
        inter = _gem("POST", "interactions", body, timeout=max_wait)      # no background mode: wait for it
    t0 = time.time()
    while inter.get("status") in ("in_progress", "queued", "pending", "running") and inter.get("id"):
        if time.time() - t0 > max_wait:
            raise SocialError("יצירת הסרטון לוקחת יותר מדי זמן. נסו שוב.")
        time.sleep(10)
        inter = _gem("GET", f"interactions/{inter['id']}", timeout=180)
    if inter.get("status") in ("failed", "cancelled") or inter.get("error"):
        err = inter.get("error") or {}
        msg = err.get("message", "") if isinstance(err, dict) else str(err)
        raise SocialError("גוגל לא הצליח ליצור את הסרטון" + (": " + msg[:160] if msg else ". אולי הבקשה נחסמה; נסו \"צור חדש\"."))
    data, uri = _video_from(inter)
    if data:
        return data
    if uri:
        return _gem("GET", "", raw=True, url=uri, timeout=300)
    print(f"[SOCIAL] interaction without video: {json.dumps(inter)[:600]}")
    raise SocialError("גוגל לא החזיר סרטון (ייתכן שנחסם על ידי מסנני הבטיחות). נסו \"צור חדש\".")


def brand_still(scene_jpeg, logo_path):
    """The AI scene with our round logo in the corner (no other text: the words go in the caption)."""
    from PIL import Image, ImageDraw, ImageOps
    im = Image.open(io.BytesIO(scene_jpeg)).convert("RGB")
    im = ImageOps.fit(im, (W, H), Image.LANCZOS)
    try:
        ls = 150
        logo = ImageOps.fit(Image.open(logo_path).convert("RGB"), (ls, ls))
        mask = Image.new("L", (ls, ls), 0); ImageDraw.Draw(mask).ellipse((0, 0, ls, ls), fill=255)
        d = ImageDraw.Draw(im); lx, ly = W - ls - 40, H - ls - 40
        d.ellipse((lx - 7, ly - 7, lx + ls + 7, ly + ls + 7), fill="white")
        im.paste(logo, (lx, ly), mask)
    except Exception:
        pass
    buf = io.BytesIO(); im.save(buf, "JPEG", quality=92, optimize=True)
    return buf.getvalue()


def _end_card(logo_path, theme, headline):
    """The last 2.5 seconds of the video: logo, name, address, call to action."""
    from PIL import Image, ImageDraw, ImageOps
    top, bottom, accent, dark, _c = THEMES.get(theme) or THEMES["pink"]
    VW, VH = 1080, 1920
    grad = Image.linear_gradient("L").resize((VW, VH))
    im = Image.composite(Image.new("RGB", (VW, VH), bottom), Image.new("RGB", (VW, VH), top), grad)
    d = ImageDraw.Draw(im)
    ls = 360
    try:
        logo = ImageOps.fit(Image.open(logo_path).convert("RGB"), (ls, ls))
        mask = Image.new("L", (ls, ls), 0); ImageDraw.Draw(mask).ellipse((0, 0, ls, ls), fill=255)
        d.ellipse((VW // 2 - ls // 2 - 12, 520 - 12, VW // 2 + ls // 2 + 12, 520 + ls + 12), fill="white", outline=accent, width=8)
        im.paste(logo, (VW // 2 - ls // 2, 520), mask)
    except Exception:
        pass
    d.text((VW // 2, 960), "Bake & Party", font=_font(True, 92), fill=dark, anchor="ma")
    if headline:
        _draw_rtl(d, (VW // 2, 1090), headline, _font(True, 56), accent)
    _draw_rtl(d, (VW // 2, 1200), "יוני נתניהו 25, גבעת שמואל", _font(False, 46), dark)
    d.rounded_rectangle((150, 1300, VW - 150, 1410), radius=55, fill=accent)
    _draw_rtl(d, (VW // 2, 1325), "מזמינים באתר ואוספים מהחנות", _font(True, 46), (255, 255, 255))
    buf = io.BytesIO(); im.save(buf, "PNG")
    return buf.getvalue()


def finish_video(clip_mp4, out_path, logo_path, theme="pink", headline=""):
    """AI clip -> 1080x1920 with our logo in the corner, then a short branded end card (H.264 + AAC)."""
    import subprocess
    import tempfile
    import imageio_ffmpeg
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as td:
        clip, card, logo = os.path.join(td, "clip.mp4"), os.path.join(td, "card.png"), os.path.join(td, "logo.png")
        with open(clip, "wb") as f:
            f.write(clip_mp4)
        with open(card, "wb") as f:
            f.write(_end_card(logo_path, theme, headline))
        from PIL import Image, ImageDraw, ImageOps
        ls = 170
        lg = ImageOps.fit(Image.open(logo_path).convert("RGB"), (ls, ls)).convert("RGBA")
        m = Image.new("L", (ls, ls), 0); ImageDraw.Draw(m).ellipse((0, 0, ls, ls), fill=255); lg.putalpha(m)
        ring = Image.new("RGBA", (ls + 14, ls + 14), (0, 0, 0, 0))
        ImageDraw.Draw(ring).ellipse((0, 0, ls + 13, ls + 13), fill=(255, 255, 255, 255)); ring.alpha_composite(lg, (7, 7))
        ring.save(logo)
        probe = subprocess.run([ff, "-i", clip], capture_output=True, text=True).stderr
        has_audio = "Audio:" in probe
        import re
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", probe)
        dur = (int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])) if m else 8.0
        inputs = ["-i", clip, "-i", logo, "-loop", "1", "-t", "2.5", "-i", card]
        if not has_audio:
            inputs += ["-f", "lavfi", "-t", "30", "-i", "anullsrc=r=44100:cl=stereo"]
        a_main = "[0:a]" if has_audio else "[3:a]"
        fc = ("[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,fps=30[v0];"
              "[v0][1:v]overlay=W-w-40:H-h-300[v1];"
              "[2:v]scale=1080:1920,setsar=1,fps=30,format=yuv420p,fade=t=in:st=0:d=0.4[v2];"
              f"{a_main}aresample=44100,aformat=channel_layouts=stereo,apad,atrim=0:{dur:.3f}[a0];"
              "anullsrc=r=44100:cl=stereo,atrim=0:2.5[a1];"
              "[v1][a0][v2][a1]concat=n=2:v=1:a=1[v][a]")
        cmd = [ff, "-y", "-loglevel", "error", *inputs, "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
               "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p", "-profile:v", "high",
               "-c:a", "aac", "-b:a", "128k", "-shortest", "-movflags", "+faststart", out_path]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            print(f"[SOCIAL] ffmpeg: {r.stderr[-600:]}")
            raise SocialError("עיבוד הסרטון נכשל")
    return out_path


def whatsapp_video(path, limit=15_500_000):
    """A finished video as a WhatsApp-ready MP4 (bytes). WhatsApp takes up to 16MB, and Android phones may not play
    H.264 High profile or B-frames, so it's re-encoded: 720p, Main profile, no B-frames."""
    import subprocess, tempfile
    import imageio_ffmpeg
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "wa.mp4")
        for rate in (2500, 1200, 600):          # kbit/s: lower only when the video is long
            r = subprocess.run([ff, "-y", "-loglevel", "error", "-i", path, "-vf", "scale=720:-2", "-c:v", "libx264",
                                "-preset", "fast", "-crf", "23", "-maxrate", f"{rate}k", "-bufsize", f"{rate * 2}k",
                                "-profile:v", "main", "-bf", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                                "-movflags", "+faststart", out], capture_output=True, text=True, timeout=300)
            if r.returncode != 0:
                print(f"[SOCIAL] ffmpeg (whatsapp): {r.stderr[-600:]}")
                raise SocialError("הכנת הסרטון לווטסאפ נכשלה")
            if os.path.getsize(out) <= limit:
                with open(out, "rb") as f:
                    return f.read()
    raise SocialError("הסרטון גדול מדי לווטסאפ")


# ---------------------------------------------------------------- talking recipe videos (a real-looking person tells a recipe)

CHARACTERS = {
    "man": ("אבא", "a friendly Israeli dad in his late 30s, short dark hair and a short beard, casual t-shirt and a slightly "
                   "too-small apron, warm smile, very confident in the kitchen (more than he should be)"),
    "woman": ("אמא", "a warm, funny Israeli mom in her mid 30s, hair tied up, casual sweater with flour on the sleeve, "
                     "lively expressive face, does three things at once and still keeps her cool"),
    "kid": ("ילד/ה", "a cheerful Israeli kid about 9 years old, curly hair, a chef hat that is a bit too big and a colourful apron, "
                     "very serious about being 'the head chef'"),
}
# "dad": the owner's father, from photos uploaded once in the admin panel (he agreed to be in the videos)
DAD = ("אבא (מהתמונות)", "the real man shown in the reference photos (the store owner's father, the family's baker): "
                         "keep his face, age, hair and build exactly as in the photos")
RECIPE_CLIPS = 3          # each Gemini clip is 8 seconds: 3 clips + our end card is about 27 seconds

# Different kinds of scripts, so the videos don't all feel the same. The app picks one not used recently.
RECIPE_FORMATS = {
    "wow_reveal": "WOW REVEAL: open on the finished result ('זה לא מה שאתם חושבים'), then how, then the cut / reveal.",
    "mistakes": "3 MISTAKES: 'שלוש טעויות שכולם עושים עם ...' - the common mistakes and the right way, fast and confident.",
    "secret": "THE SECRET: a pro secret most home bakers don't know (a temperature, a ratio, a product that changes everything).",
    "cheap_vs_pro": "HOME vs BAKERY: 'עוגה של מאפייה ב-200 שקל? בבית זה יוצא ככה' - the same pro look at home.",
    "customer_question": "A CUSTOMER ASKED: 'לקוחה שאלה אותי בחנות...' - answering a real-sounding question from the store.",
    "challenge": "CHALLENGE: 'יש לי שתי דקות להפוך עוגה פשוטה לעוגת יום הולדת מטורפת' - a time or budget challenge.",
    "myth": "MYTH vs FACT: 'אומרים ש... זה לא נכון' - breaking a common baking myth and showing the truth.",
    "holiday": "HOLIDAY / EVENT: something for the coming holiday or a birthday / party, festive and useful.",
    "kids": "WITH THE KIDS: a decorating idea parents can do with their kids this weekend (the adult does anything hot).",
    "satisfying": "SATISFYING: few words, the most satisfying close-up action (pouring a mirror glaze, piping, cracking, peeling).",
    "product_trick": "ONE PRODUCT, 3 USES: one product from the store used in three clever ways.",
    "story": "A SHORT STORY: a funny little family moment in the kitchen that ends with the impressive result.",
}

RECIPE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "topic": {"type": "string", "description": "short Hebrew label of the recipe video, for the history (3-6 words)"},
        "product_ids": {"type": "array", "items": {"type": "integer"},
                        "description": "1-3 ids from the candidate list that are used in the recipe and shown in the video"},
        "recipe_title": {"type": "string", "description": "Hebrew name of the recipe, 2-5 words"},
        "caption": {"type": "string", "description": "Hebrew post text WITHOUT hashtags: one funny opening line, then the full short recipe "
                                                     "(מצרכים as a short list, then 3-6 numbered steps), then one easy call to action"},
        "hashtags": {"type": "array", "items": {"type": "string"}, "description": "8-15 hashtags, each starting with #"},
        "scene": {"type": "string", "description": "ENGLISH prompt for a still photo of the finished dish with the chosen products next to it "
                                                   "(commercial food photography, no people, no text)"},
        "appearance": {"type": "string", "description": "ENGLISH: the person's exact look (age, hair, clothes, apron colour), based on the "
                                                        "character given, so every clip shows the SAME person"},
        "video_scene": {"type": "string", "description": "ENGLISH prompt for the FIRST FRAME: photorealistic vertical 9:16 smartphone video "
                                                         "frame of the person in a real, bright, homey Israeli kitchen, looking into the camera, "
                                                         "holding or standing next to the products (shown exactly as in the photos)"},
        "clips": {"type": "array", "description": f"exactly {RECIPE_CLIPS} clips, in order",
                  "items": {"type": "object", "additionalProperties": False,
                            "properties": {
                                "say": {"type": "string", "description": "what the person SAYS in this 8-second clip, in natural spoken "
                                                                         "everyday Hebrew, 8-14 words, ONE short sentence or two"},
                                "action": {"type": "string", "description": "ENGLISH: what the person does while talking (gestures, the "
                                                                            "funny moment, camera), physically simple and realistic"}},
                            "required": ["say", "action"]}},
        "story_he": {"type": "string", "description": "In simple Hebrew, 1-2 short sentences for the owner: what happens in the video"},
        "theme": {"type": "string", "enum": ["pink", "blue", "gold", "green", "purple"],
                  "description": "end-card colours: blue = Hanukkah / winter, gold = birthdays, green = Passover / spring, purple = Purim, pink = everyday"},
    },
    "required": ["topic", "product_ids", "recipe_title", "caption", "hashtags", "scene", "appearance", "video_scene", "clips",
                 "story_he", "theme"],
}

RECIPE_SYSTEM = """You write a talking recipe Reel (Instagram + Facebook + TikTok) for a small family baking & party supply store in Israel.
A person (the character given) talks straight to the phone camera in Hebrew and shows ONE impressive baking / decorating trick or recipe.
The goal: people STOP scrolling in the first second, watch to the end, SAVE it and SEND it to a friend.

What to make (most important):
- Something that makes people say "wow, how did they do that?!", but that a home baker can really do with the right products:
  e.g. isomalt sugar glass / gems / sails, a mirror glaze, chocolate shards or chocolate transfer sheets, a drip cake, edible gold and
  glitter, cake pops, a gender-reveal or surprise-inside cake, coloured cocoa butter, piping-tip tricks, fondant figures, sugar lace,
  candy melts, a "crack" effect, a balloon bowl of chocolate, holiday specials. Prefer techniques that look amazing on camera
  (pouring, cracking, a reveal, a before / after).
- Never a boring basic recipe. Bring one real professional tip people will save (a temperature, a ratio, a common mistake).
- The recipe must be correct and safe (isomalt and sugar are very hot: say it, and an adult does it).

Ingredients: ONLY the store's products.
- Every special ingredient or tool (creams, spreads, chocolate, colouring, isomalt, glitter, sprinkles, moulds, cases, decorations,
  piping tips...) MUST be a product from the store catalogue below, named as in the catalogue. NEVER a brand or product we don't sell
  (no Lotus, Nutella, etc. unless it is in the catalogue): use our own equivalent from the catalogue instead.
- Basic home ingredients are fine without the catalogue: flour, eggs, sugar, butter, milk, oil, water, salt, vanilla, baking powder.
- "product_ids": 1-3 catalogue ids WITH a photo (marked 📷) that are the heroes of the video; they are shown on screen.

The 3 clips of 8 seconds, each with ONE spoken line (8-14 Hebrew words, it must fit in ~6 seconds of calm speech).
Follow the SCRIPT FORMAT given in the message; whatever the format:
  1. A HOOK in the first second that makes people stop (never the same opening as the recent posts).
  2. The value: the key step / the tip / the answer, with the most satisfying visual.
  3. The payoff + a share line in your own words (vary it!), and that it's all at Bake & Party (say "בייק אנד פארטי").
- Variety: the recent posts are listed; do NOT reuse their technique, hook, joke or punchline (e.g. no "my wife thought...").
- Be precise and factually correct, like a professional pastry chef: name every technique, material and result exactly
  (e.g. a geode cake imitates a crystal stone (אבן / גביש), not a diamond; isomalt is not glass). The words, the caption,
  the title and what is seen in the video must all match exactly. Never a joke that names something wrong (no "it looks
  like a diamond" for a geode). Every step must really work at home: correct order, temperatures and setting times.
- The video_scene and every clip's action must show exactly what is said (the same cake, the same products, the same tools).
- Personality and light humour (self-irony, a cute aside) make it human, but the WOW is the star.
- Spoken Hebrew must be natural and easy to pronounce: short words, no abbreviations, no English, numbers written as words.
- The caption has the full recipe so people save the post: a hook line, מצרכים (catalogue products by name + basics), 3-7 short
  numbered steps with the pro tip, and "שמרו את הפוסט 📌 ושלחו למי שצריך לראות את זה".
- Never invent prices, discounts, stock or opening hours. A price only if allowed, and only the exact price given (in the caption, never spoken).
- Safe kitchen: no knives, hot sugar or ovens near a child; a child only decorates.
- Pick an idea DIFFERENT from the recent posts listed. Seasonal hooks (upcoming holidays) are welcome.
- Hashtags: mix Hebrew and a few English, relevant to the technique and products, plus #bakeparty.
- If the owner gave a note for this version, follow it."""


def write_recipe(profile, candidates, recent, today: date, character="man", allow_prices=True, note=None, previous=None,
                 catalog=None, fmt=None):
    """A talking recipe video: Claude writes the recipe, the 3 spoken lines and the scene. Same shape as write_post().
    catalog: every product in stock [{id, name, category, price, photo}], so the recipe uses only what we sell."""
    who_he, who_en = DAD if character == "dad" else (CHARACTERS.get(character) or CHARACTERS["man"])
    hol = upcoming_holidays(today)
    lines = [
        "## Business profile", profile or "(none yet)", "",
        f"## Today: {today.isoformat()}",
        "Upcoming: " + (", ".join(f"{n} (in {d} days)" for n, d in hol) if hol else "no holiday soon"),
        f"Prices in the caption: {'allowed' if allow_prices else 'do NOT mention prices'}", "",
        f"## Character: {who_he} = {who_en}", "",
        "## Script format for THIS video (follow it; it decides the hook and the structure of the 3 lines)",
        RECIPE_FORMATS.get(fmt) or RECIPE_FORMATS["wow_reveal"], "",
        "## Store catalogue: everything in stock (id | name | category | price | 📷 = has a photo)",
        *[f"{c['id']} | {c['name']} | {c['category']} | ₪{c['price']:.2f}{' | 📷' if c.get('photo') else ''}"
          for c in (catalog or candidates)], "",
        "## Recent posts (do not repeat)",
        *([f"- {r}" for r in recent] or ["(none)"]),
    ]
    if previous:
        lines += ["", "## The previous version the owner did not want", previous]
    if note:
        lines += ["", "## Owner's note for this version", note]
    out = _claude(RECIPE_SYSTEM, "\n".join(lines), RECIPE_SCHEMA, 8000)
    valid = {c["id"] for c in (catalog or candidates) if c.get("photo", True)}
    out["product_ids"] = [i for i in out.get("product_ids", []) if i in valid][:3] or [candidates[0]["id"]]
    tags = []
    for t in out.get("hashtags") or []:
        t = "#" + t.strip().lstrip("#").replace(" ", "_")
        if len(t) > 1 and t not in tags:
            tags.append(t)
    out["hashtags"] = tags[:20]
    out["caption"] = out["caption"].strip()
    clips = [{"say": (c.get("say") or "").strip()[:160], "action": (c.get("action") or "").strip()[:600]}
             for c in (out.get("clips") or []) if (c.get("say") or "").strip()][:RECIPE_CLIPS]
    if not clips:
        raise SocialError("ה-AI לא כתב תסריט לסרטון. נסו שוב.")
    title = (out.get("recipe_title") or "").strip()[:60]
    out["design"] = {"headline": title, "subline": "", "badge": "", "video_style": "recipe", "character": character,
                     "theme": out.get("theme") if out.get("theme") in THEMES else "pink",
                     "scene": (out.get("scene") or "").strip()[:1500],
                     "appearance": ("the same real man as in the first frame (the store owner's father): his face and look unchanged"
                                    if character == "dad" else ((out.get("appearance") or "").strip() or who_en)[:600]),
                     "video_scene": (out.get("video_scene") or "").strip()[:1500],
                     "clips": clips, "story_he": (out.get("story_he") or "").strip()[:300],
                     "format": fmt if fmt in RECIPE_FORMATS else "wow_reveal"}
    return out


def recipe_frame_prompt(design):
    """The first frame of a talking recipe video (Gemini image model, with the product photos)."""
    return ((design.get("video_scene") or "A person in a bright home kitchen, smiling into the camera, with these products on the counter.")
            + " The person: " + (design.get("appearance") or "") + "."
            " Photorealistic, like a real vertical 9:16 smartphone video frame (not a cartoon, not 3D animation): natural skin, "
            "real home kitchen, soft daylight, the person framed from the waist up in the centre, looking into the camera, mouth "
            "relaxed. The store's products from the attached photos are clearly visible on the counter or in hand, exactly as in "
            "the photos (same shape, colours, print and packaging). "
            + ("The FIRST reference photo(s) show the real man who must be in the picture: the same face and look exactly, "
               "a natural, flattering photo of him. The other photos are the products. "
               if design.get("character") == "dad" else "A fictional person, not a celebrity. ")
            + "No text, no letters, no logos.")


def recipe_clip_prompt(design, clip, index, total):
    """What Gemini Omni should do in one 8-second clip: the same person says one Hebrew line, lip-synced."""
    return (f"Clip {index + 1} of {total} of a funny talking recipe Reel. Photorealistic, handheld smartphone look, the SAME person "
            f"as in the image ({design.get('appearance') or ''}) in the same kitchen. "
            f"The person looks into the camera and speaks Hebrew with a natural Israeli accent, warm and funny comic timing, "
            f"clear and not too fast, with accurate lip sync. They say exactly this Hebrew line, word for word, and nothing else: "
            f"\"{clip.get('say', '')}\" "
            f"While talking: {clip.get('action', '')}. "
            "He/she really moves like in a real video: clearly visible mouth and jaw movement in sync with every word, natural "
            "blinking, head movement and hand gestures. Never a still image. "
            "Keep the camera at the same distance and framing as the image (waist-up, no close-ups of the face), and the face "
            "EXACTLY as in the image: same features, same glasses, same hair, same skin; do not add or remove a beard. "
            "Audio: only this one voice, plus quiet natural kitchen sounds; no music under the speech, no other speakers. "
            "Keep the products and the cake exactly as they look.")


def last_frame(mp4_bytes):
    """The last frame of a clip as JPEG: the next clip starts from it, so it is the same person in the same place."""
    import subprocess
    import tempfile
    import imageio_ffmpeg
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as td:
        src, out = os.path.join(td, "c.mp4"), os.path.join(td, "f.jpg")
        with open(src, "wb") as f:
            f.write(mp4_bytes)
        r = subprocess.run([ff, "-y", "-loglevel", "error", "-sseof", "-0.25", "-i", src, "-frames:v", "1", "-q:v", "2", out],
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0 or not os.path.isfile(out):
            raise SocialError("לא הצלחתי להמשיך את הסרטון מהקטע הקודם")
        with open(out, "rb") as f:
            return f.read()


def _subtitle_png(text, path):
    """Hebrew subtitles for one clip (most people watch Reels muted): white text on a dark rounded box."""
    from PIL import Image, ImageDraw
    VW = 1080
    im = Image.new("RGBA", (VW, 1920), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    lines = None
    for size in (58, 52, 46, 40):
        font = _font(True, size)
        lines = _wrap(d, text, font, VW - 200, 3)
        if lines:
            break
    if not lines:
        lines = _wrap(d, text, font, VW - 200, 99)[:3]
    lh = int(font.size * 1.3)
    top = 1180 - lh * len(lines)
    d.rounded_rectangle((70, top - 26, VW - 70, top + lh * len(lines) + 14), radius=34, fill=(0, 0, 0, 150))
    for i, ln in enumerate(lines):
        _draw_rtl(d, (VW // 2, top + i * lh), ln, font, (255, 255, 255))
    im.save(path)


def join_clips(clips, lines):
    """The 8-second clips -> one 1080x1920 video with Hebrew subtitles on each clip. Returns MP4 bytes."""
    import subprocess
    import tempfile
    import imageio_ffmpeg
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as td:
        inputs, fc, cat = [], [], ""
        for i, data in enumerate(clips):
            cp, sp = os.path.join(td, f"c{i}.mp4"), os.path.join(td, f"s{i}.png")
            with open(cp, "wb") as f:
                f.write(data)
            _subtitle_png(lines[i] if i < len(lines) else "", sp)
            has_audio = "Audio:" in subprocess.run([ff, "-i", cp], capture_output=True, text=True).stderr
            inputs += ["-i", cp, "-loop", "1", "-i", sp]     # the subtitle picture repeats for every frame of the clip
            v, s = 2 * i, 2 * i + 1
            fc.append(f"[{v}:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,fps=30[b{i}];"
                      f"[b{i}][{s}:v]overlay=0:0:shortest=1[v{i}]")
            if has_audio:
                fc.append(f"[{v}:a]aresample=44100,aformat=channel_layouts=stereo[a{i}]")
            else:
                fc.append(f"anullsrc=r=44100:cl=stereo,atrim=0:8[a{i}]")
            cat += f"[v{i}][a{i}]"
        fc.append(f"{cat}concat=n={len(clips)}:v=1:a=1[v][a]")
        out = os.path.join(td, "joined.mp4")
        cmd = [ff, "-y", "-loglevel", "error", *inputs, "-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[a]",
               "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", out]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            print(f"[SOCIAL] ffmpeg join: {r.stderr[-600:]}")
            raise SocialError("חיבור הקטעים של הסרטון נכשל")
        with open(out, "rb") as f:
            return f.read()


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
        if "api access blocked" in str(msg).lower() or code == 368:
            raise SocialError("Meta חסמה זמנית את האפליקציה (בדיקת אבטחה). צריך להיכנס ל-developers.facebook.com "
                              "מהפרופיל האישי וללחוץ Confirm Account. אחרי זה: 'לנסות לפרסם שוב'.")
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


def publish_facebook_video(acc, video_url, text):
    r = _graph("POST", f"{acc['page_id']}/videos", {"file_url": video_url, "description": text,
                                                    "access_token": acc["page_token"]}, timeout=180)
    vid = r.get("id")
    return vid, (f"https://www.facebook.com/{acc['page_id']}/videos/{vid}" if vid else None)


def publish_instagram(acc, image_url, text, video=False, ai=False):
    """ai=True: Instagram's "AI info" label (is_ai_generated, required for realistic AI people). If Meta rejects the
    field, the post still goes out: the caption already says it was made with AI."""
    if not acc.get("ig_id"):
        raise SocialError("לא נמצא חשבון אינסטגרם עסקי שמחובר לדף הפייסבוק")
    tok = acc["page_token"]
    params = {"caption": text, "access_token": tok}
    if video:
        params.update({"media_type": "REELS", "video_url": image_url, "share_to_feed": "true", "thumb_offset": "6500"})
    else:
        params["image_url"] = image_url
    if ai:
        try:
            c = _graph("POST", f"{acc['ig_id']}/media", {**params, "is_ai_generated": "true"}, timeout=120)
        except SocialError as e:
            if "is_ai_generated" not in str(e):
                raise
            c = _graph("POST", f"{acc['ig_id']}/media", params, timeout=120)
    else:
        c = _graph("POST", f"{acc['ig_id']}/media", params, timeout=120)
    cid = c.get("id")
    for _ in range(60 if video else 20):     # Instagram downloads and processes the media first
        st = _graph("GET", cid, {"fields": "status_code", "access_token": tok}).get("status_code")
        if st == "FINISHED":
            break
        if st == "ERROR":
            raise SocialError("אינסטגרם לא הצליח לעבד את " + ("הסרטון" if video else "התמונה"))
        time.sleep(5 if video else 3)
    else:
        raise SocialError("אינסטגרם עוד מעבד את " + ("הסרטון" if video else "התמונה") + ". נסו \"לפרסם שוב\" בעוד כמה דקות.")
    r = _graph("POST", f"{acc['ig_id']}/media_publish", {"creation_id": cid, "access_token": tok}, timeout=90)
    mid = r.get("id")
    link = None
    try:
        link = _graph("GET", mid, {"fields": "permalink", "access_token": tok}).get("permalink")
    except SocialError:
        pass
    return mid, link
