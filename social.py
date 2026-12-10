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
        "headline": {"type": "string", "description": "big Hebrew title printed ON the image, 2-5 words, catchy"},
        "subline": {"type": "string", "description": "short Hebrew line under the title on the image (3-8 words), or empty"},
        "badge": {"type": "string", "description": "round sticker on the image, 1-2 short words (e.g. 'חדש!', 'לחנוכה'), or empty"},
        "theme": {"type": "string", "enum": ["pink", "blue", "gold", "green", "purple"],
                  "description": "colours: blue = Hanukkah / winter, gold = birthdays & celebrations, green = Passover / Tu BiShvat / spring, purple = Purim, pink = everyday"},
    },
    "required": ["topic", "product_ids", "caption", "hashtags", "headline", "subline", "badge", "theme"],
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
    out["design"] = {"headline": (out.get("headline") or "").strip()[:60], "subline": (out.get("subline") or "").strip()[:80],
                     "badge": (out.get("badge") or "").strip()[:20],
                     "theme": out.get("theme") if out.get("theme") in THEMES else "pink"}
    return out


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


def compose_image(photo_paths, logo_path, headline="", subline="", badge="", theme="pink", own_photo=False, seed=None):
    """A designed 1080x1350 post: occasion colours with confetti, a big Hebrew headline, the products
    on white cards (or the owner's own photo), a sticker, and the store strip with the logo at the bottom."""
    import random
    from PIL import Image, ImageDraw, ImageOps
    top, bottom, accent, dark, confetti = THEMES.get(theme) or THEMES["pink"]
    rnd = random.Random(seed if seed is not None else headline)
    # background: vertical gradient + confetti
    canvas = Image.new("RGBA", (W, H))
    grad = Image.linear_gradient("L").resize((W, H))
    canvas.paste(Image.composite(Image.new("RGB", (W, H), bottom), Image.new("RGB", (W, H), top), grad).convert("RGBA"))
    d = ImageDraw.Draw(canvas)
    for _ in range(70):
        x, y = rnd.randint(0, W), rnd.randint(0, H)
        c = rnd.choice(confetti) + (rnd.randint(110, 220),)
        if rnd.random() < 0.55:          # sprinkle
            L, ang = rnd.randint(14, 30), rnd.random() * 3.14
            import math
            dx, dy = math.cos(ang) * L / 2, math.sin(ang) * L / 2
            d.line((x - dx, y - dy, x + dx, y + dy), fill=c, width=8)
        else:
            r = rnd.randint(4, 10); d.ellipse((x - r, y - r, x + r, y + r), fill=c)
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
    # bottom strip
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
    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, "JPEG", quality=90, optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------- video (Reels)

VW, VH, FPS, SECONDS = 1080, 1920, 30, 8


def _ease_out_back(t):
    c1 = 1.70158; c3 = c1 + 1
    return 1 + c3 * (t - 1) ** 3 + c1 * (t - 1) ** 2


def _clamp(v):
    return 0.0 if v < 0 else 1.0 if v > 1 else v


def _text_layer(lines, font, fill, line_h, width, outline=None):
    from PIL import Image, ImageDraw
    im = Image.new("RGBA", (width, int(line_h * len(lines) + font.size * 0.4)), (0, 0, 0, 0))
    d = ImageDraw.Draw(im); y = 0
    for ln in lines:
        if outline:
            _draw_rtl(d, (width // 2 + 4, y + 5), ln, font, outline)
        _draw_rtl(d, (width // 2, y), ln, font, fill); y += line_h
    return im


def render_video(photo_paths, logo_path, out_path, headline="", subline="", badge="", theme="pink", seed=None, **_):
    """An 8-second 1080x1920 H.264 clip for Reels: confetti falling, the headline drops in, the products
    pop in one after another and float, the sticker bounces, and the store strip slides up."""
    import math
    import random
    import subprocess
    import imageio_ffmpeg
    from PIL import Image, ImageDraw, ImageOps
    top, bottom, accent, dark, confetti = THEMES.get(theme) or THEMES["pink"]
    rnd = random.Random(seed if seed is not None else headline)
    grad = Image.linear_gradient("L").resize((VW, VH))
    base = Image.composite(Image.new("RGB", (VW, VH), bottom), Image.new("RGB", (VW, VH), top), grad).convert("RGBA")
    meas = ImageDraw.Draw(base)
    # headline / subline layers (same fitting rules as the still image)
    hl_layer = sub_layer = None
    if headline:
        lines, size = None, 104
        for size in (124, 112, 100, 90):
            if _text_w(meas, headline, _font(True, size)) <= VW - 120:
                lines = [headline]; break
        if not lines:
            for size in (110, 96, 84, 72, 62):
                lines = _wrap(meas, headline, _font(True, size), VW - 140, 2)
                if lines:
                    break
            lines = lines or [headline]
        hl_layer = _text_layer(lines, _font(True, size), dark + (255,), int(size * 1.12), VW, (255, 255, 255, 200))
    if subline:
        f = _font(False, 48)
        sub_layer = _text_layer(_wrap(meas, subline, f, VW - 160, 2) or [subline], f, accent + (255,), 60, VW)
    head_y = 250
    sub_y = head_y + (hl_layer.height if hl_layer else 0) + 10
    area_top = max(sub_y + (sub_layer.height if sub_layer else 0) + 40, 560)
    area_bot = 1410
    # product cards and where they land
    photos = []
    for p in photo_paths[:3]:
        try:
            photos.append(ImageOps.exif_transpose(Image.open(p)).convert("RGBA"))
        except Exception:
            continue
    if not photos:
        raise SocialError("לא נמצאה תמונה למוצרים שנבחרו")
    ah, cx = area_bot - area_top, VW // 2
    if len(photos) == 1:
        sz = min(ah, 860); slots = [(cx, area_top + ah / 2, 0, sz)]
    elif len(photos) == 2:
        sz = min(int(ah * 0.6), 540)
        slots = [(cx + 220, area_top + sz / 2, 4, sz), (cx - 220, area_bot - sz / 2, -5, sz)]
    else:
        big, small = min(int(ah * 0.6), 640), min(int(ah * 0.47), 470)
        slots = [(cx, area_top + big / 2 - 10, 0, big), (cx - 265, area_bot - small / 2 + 20, -6, small), (cx + 265, area_bot - small / 2 + 20, 6, small)]
    cards = []
    for ph, (x, y, ang, sz) in zip(photos, slots):
        c = _card(ph, int(sz), int(sz), fill=False)
        cards.append((c.rotate(ang, resample=Image.BICUBIC, expand=True) if ang else c, x, y))
    # sticker
    sticker = None
    if badge:
        r = 120
        sticker = Image.new("RGBA", (2 * r + 20, 2 * r + 20), (0, 0, 0, 0))
        sd = ImageDraw.Draw(sticker)
        sd.ellipse((10, 10, 10 + 2 * r, 10 + 2 * r), fill=accent + (255,), outline=(255, 255, 255, 255), width=8)
        f = _font(True, 48); bl = _wrap(sd, badge, f, 2 * r - 50, 2) or [badge]
        if len(bl) == 2:
            f = _font(True, 42); bl = _wrap(sd, badge, f, 2 * r - 40, 2) or bl
        lh = int(f.size * 1.08); ty = 10 + r - lh * len(bl) / 2
        for ln in bl:
            _draw_rtl(sd, (10 + r, ty), ln, f, (255, 255, 255, 255)); ty += lh
    # bottom strip with the logo, and a call to action pill
    strip = Image.new("RGBA", (VW, 170), (0, 0, 0, 0))
    sd = ImageDraw.Draw(strip)
    sd.rounded_rectangle((40, 20, VW - 40, 150), radius=65, fill=accent + (255,))
    ls = 160
    try:
        logo = ImageOps.fit(Image.open(logo_path).convert("RGB"), (ls, ls))
        mask = Image.new("L", (ls, ls), 0); ImageDraw.Draw(mask).ellipse((0, 0, ls, ls), fill=255)
        lx = VW - 40 - ls - 10
        sd.ellipse((lx - 6, 85 - ls // 2 - 6, lx + ls + 6, 85 + ls // 2 + 6), fill=(255, 255, 255, 255))
        strip.paste(logo, (lx, 85 - ls // 2), mask)
    except Exception:
        lx = VW - 60
    tx = (40 + lx) // 2
    sd.text((tx, 40), "Bake & Party", font=_font(True, 46), fill=(255, 255, 255, 255), anchor="ma")
    _draw_rtl(sd, (tx, 94), "יוני נתניהו 25, גבעת שמואל", _font(False, 32), (255, 255, 255, 235))
    cta_f = _font(True, 44)
    cta_txt = "מזמינים באתר ואוספים מהחנות"
    cw = _text_w(meas, cta_txt, cta_f) + 80
    cta = Image.new("RGBA", (cw, 96), (0, 0, 0, 0))
    cd = ImageDraw.Draw(cta)
    cd.rounded_rectangle((0, 0, cw - 1, 95), radius=48, fill=(255, 255, 255, 240), outline=accent + (255,), width=4)
    _draw_rtl(cd, (cw // 2, 22), cta_txt, cta_f, dark + (255,))
    # confetti that falls and turns
    parts = [(rnd.uniform(0, VW), rnd.uniform(-VH, VH), rnd.uniform(90, 260), rnd.choice(confetti) + (rnd.randint(140, 230),),
              rnd.random() < 0.6, rnd.uniform(0, 6.28), rnd.uniform(-3, 3), rnd.randint(14, 30)) for _ in range(90)]
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    proc = subprocess.Popen([ff, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{VW}x{VH}",
                             "-r", str(FPS), "-i", "-", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-shortest",
                             "-c:v", "libx264", "-preset", "medium", "-crf", "21", "-pix_fmt", "yuv420p", "-profile:v", "high",
                             "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", out_path],
                            stdin=subprocess.PIPE)
    try:
        for i in range(FPS * SECONDS):
            t = i / FPS
            fr = base.copy(); d = ImageDraw.Draw(fr)
            for x, y0, sp, col, is_line, a0, spin, L in parts:
                y = (y0 + sp * t) % (VH + 100) - 50
                if is_line:
                    a = a0 + spin * t; dx, dy = math.cos(a) * L / 2, math.sin(a) * L / 2
                    d.line((x - dx, y - dy, x + dx, y + dy), fill=col, width=8)
                else:
                    r = L // 3; d.ellipse((x - r, y - r, x + r, y + r), fill=col)
            # strip slides up (0.2-0.8s)
            k = _ease_out_back(_clamp((t - 0.2) / 0.6))
            fr.alpha_composite(strip, (0, int(1560 + (1 - k) * 260)))
            # headline drops in (0.3-1.0s), subline fades in (0.9-1.4s)
            if hl_layer:
                k = _clamp((t - 0.3) / 0.7)
                if k > 0:
                    lay = hl_layer if k >= 1 else Image.blend(Image.new("RGBA", hl_layer.size, (0, 0, 0, 0)), hl_layer, k)
                    fr.alpha_composite(lay, (0, int(head_y - (1 - _ease_out_back(k)) * 120)))
            if sub_layer:
                k = _clamp((t - 0.9) / 0.5)
                if k > 0:
                    fr.alpha_composite(Image.blend(Image.new("RGBA", sub_layer.size, (0, 0, 0, 0)), sub_layer, k), (0, int(sub_y)))
            # cards pop in one after another (from 1.2s), then float gently
            for n, (c, x, y) in enumerate(cards):
                k = _clamp((t - 1.2 - n * 0.45) / 0.55)
                if k <= 0:
                    continue
                sc = max(0.05, _ease_out_back(k))
                bob = math.sin((t - n) * 2.2) * 8 if k >= 1 else 0
                ci = c if abs(sc - 1) < 0.01 else c.resize((max(1, int(c.width * sc)), max(1, int(c.height * sc))), Image.BILINEAR)
                fr.alpha_composite(ci, (int(x - ci.width / 2), int(y + bob - ci.height / 2)))
            # sticker bounces in (from 2.8s) and wiggles
            if sticker is not None:
                k = _clamp((t - 2.8) / 0.5)
                if k > 0:
                    sc = max(0.05, _ease_out_back(k))
                    ang = 12 + math.sin(t * 3) * 6
                    si = sticker.resize((max(1, int(sticker.width * sc)), max(1, int(sticker.height * sc))), Image.BILINEAR).rotate(ang, resample=Image.BICUBIC, expand=True)
                    fr.alpha_composite(si, (int(170 - si.width / 2), int(area_top + 60 - si.height / 2)))
            # call to action (from 4.2s), with a soft pulse
            k = _clamp((t - 4.2) / 0.5)
            if k > 0:
                sc = _ease_out_back(k) * (1 + 0.03 * math.sin(t * 5))
                ci = cta.resize((max(1, int(cta.width * sc)), max(1, int(cta.height * sc))), Image.BILINEAR)
                fr.alpha_composite(ci, (int(VW / 2 - ci.width / 2), int(1470 - ci.height / 2)))
            proc.stdin.write(fr.convert("RGB").tobytes())
        proc.stdin.close()
        if proc.wait(timeout=180) != 0:
            raise SocialError("יצירת הסרטון נכשלה")
    finally:
        if proc.poll() is None:
            proc.kill()
    return out_path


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


def publish_facebook_video(acc, video_url, text):
    r = _graph("POST", f"{acc['page_id']}/videos", {"file_url": video_url, "description": text,
                                                    "access_token": acc["page_token"]}, timeout=180)
    vid = r.get("id")
    return vid, (f"https://www.facebook.com/{acc['page_id']}/videos/{vid}" if vid else None)


def publish_instagram(acc, image_url, text, video=False):
    if not acc.get("ig_id"):
        raise SocialError("לא נמצא חשבון אינסטגרם עסקי שמחובר לדף הפייסבוק")
    tok = acc["page_token"]
    params = {"caption": text, "access_token": tok}
    if video:
        params.update({"media_type": "REELS", "video_url": image_url, "share_to_feed": "true", "thumb_offset": "6500"})
    else:
        params["image_url"] = image_url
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
