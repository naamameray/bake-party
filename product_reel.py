"""Product Reels made in code: 1080x1920 animation from the shop's own product photos, with music made here too.

No video service is called, so a Reel costs nothing but about a minute of the server's CPU.
Three looks (LOOKS): "doily" colourful paper doilies, "picnic" photos dropped on a gingham cloth, "window" an elegant
shop window whose lights turn on. render_reel(spec, out_path, logo_path) takes:
  {"look": one of LOOKS, "hook": ["line", "line"], "end_title": "...",
   "products": [{"photo": path (or a list of up to 3 for "banner"), "label": "short big title", "name": "product name", "price": 19.9 or None,
                 "motion": one of MOTIONS, "color": one of COLORS}]}      # 3-5 products
Every cut lands on the music's beat, so scene lengths are whole beats.
main.py runs it as a separate low-priority process:  python product_reel.py spec.json out.mp4 logo.jpg
"""
import json
import math
import os
import random
import subprocess
import sys
import tempfile
import wave

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

import social

W, H, FPS = 1080, 1920, 30
BEAT = 15                       # frames per beat (120 BPM)
HOOK, SCENE, END = 4 * BEAT, 5 * BEAT, 7 * BEAT
WIPE = 13                       # frames the icing takes to run down the screen
CX, CY = W // 2, 1010           # centre of the doily

PLUM = (66, 16, 48)
WHITE = (255, 255, 255)
COLORS = {                      # background, text, price sticker, price text
    "raspberry": ((226, 48, 108), WHITE, (255, 205, 64), PLUM),
    "butter": ((255, 200, 60), PLUM, (226, 48, 108), WHITE),
    "sky": ((92, 190, 236), PLUM, (255, 222, 89), PLUM),
    "mint": ((70, 196, 170), PLUM, (226, 48, 108), WHITE),
    "rose": ((255, 186, 208), PLUM, (226, 48, 108), WHITE),
    "peach": ((255, 158, 128), PLUM, (66, 16, 48), WHITE),
}
MOTIONS = ("drop", "cake", "banner", "squish", "drive", "swing")
SPRINKLES = [(255, 255, 255), (255, 222, 89), (255, 120, 165), (120, 210, 245), (150, 225, 190)]


# ---------------------------------------------------------------- easing

def _clamp(t):
    return 0.0 if t < 0 else 1.0 if t > 1 else t


def _out(t):
    return 1 - (1 - _clamp(t)) ** 3


def _in_out(t):
    t = _clamp(t)
    return t * t * (3 - 2 * t)


def _back(t, s=1.9):
    t = _clamp(t) - 1
    return 1 + t * t * ((s + 1) * t + s)


# ---------------------------------------------------------------- sprites (drawn once)

def _font(kind, size):
    """bold / regular: Rubik. hand: Gveret Levin, handwriting. serif: Frank Ruhl Libre, bold."""
    if kind in ("bold", "regular"):
        return social._font(kind == "bold", size)
    f = ImageFont.truetype(os.path.join(social.FONT_DIR, "GveretLevin-Regular.ttf" if kind == "hand" else "FrankRuhlLibre.ttf"), size)
    if kind == "serif":
        f.set_variation_by_axes([800])
    return f


def _text(text, size, fill, max_w=940, kind="bold"):
    """One line of Hebrew as an RGBA sprite, made smaller when it is wider than max_w."""
    d = ImageDraw.Draw(Image.new("L", (8, 8)))
    while social._text_w(d, text, _font(kind, size)) > max_w and size > 30:
        size -= 2
    font = _font(kind, size); pad = 12 if kind in ("bold", "regular") else size // 2
    w = social._text_w(d, text, font) + 2 * pad
    im = Image.new("RGBA", (w, int(size * 1.7)), (*fill, 0))
    social._draw_rtl(ImageDraw.Draw(im), (w // 2, int(size * 0.12)), text, font, (*fill, 255))
    box = im.getchannel("A").getbbox()
    return np.array(im.crop((0, 0, w, min(im.height, box[3] + 6))) if box else im)


def _price(price, bg, fg):
    """A scalloped sticker with the price."""
    s, k = 270, 3
    im = Image.new("L", (s * k, s * k), 0)
    d = ImageDraw.Draw(im); c = s * k / 2
    pts = [(c + (c - 14 * k + 9 * k * math.cos(14 * a)) * math.cos(a), c + (c - 14 * k + 9 * k * math.cos(14 * a)) * math.sin(a))
           for a in (i * math.tau / 720 for i in range(720))]
    d.polygon(pts, fill=255)
    out = Image.new("RGBA", (s, s), (*bg, 0)); out.putalpha(im.resize((s, s), Image.LANCZOS))
    text = f"₪{price:.2f}" if price != int(price) else f"₪{int(price)}"
    size = 76
    d = ImageDraw.Draw(out)
    while d.textlength(text, font=social._font(True, size)) > s - 66:
        size -= 2
    d.text((s / 2, s / 2), text, font=social._font(True, size), fill=(*fg, 255), anchor="mm")
    return np.array(out)


def _doily(r=500):
    """A white paper cake doily: scalloped edge and a ring of punched holes."""
    k, s = 2, 2 * r + 8
    im = Image.new("L", (s * k, s * k), 0)
    d = ImageDraw.Draw(im); c = s * k / 2; n = 28
    d.ellipse([c - (r - 24) * k, c - (r - 24) * k, c + (r - 24) * k, c + (r - 24) * k], fill=255)
    bump = r * 0.108
    for i in range(n):
        a = i * math.tau / n
        for rad, size, fill in ((r - bump, bump, 255), (r - bump, bump * 0.36, 0)):
            x, y = c + rad * k * math.cos(a), c + rad * k * math.sin(a)
            d.ellipse([x - size * k, y - size * k, x + size * k, y + size * k], fill=fill)
        a += math.pi / n
        x, y = c + r * 0.835 * k * math.cos(a), c + r * 0.835 * k * math.sin(a); q = r * 0.017 * k
        d.ellipse([x - q, y - q, x + q, y + q], fill=0)
    out = Image.new("RGBA", (s, s), (255, 255, 255, 0)); out.putalpha(im.resize((s, s), Image.LANCZOS))
    return np.array(out)


def _photos(p):
    return p["photo"] if isinstance(p["photo"], (list, tuple)) else [p["photo"]]


def _photo(path, size):
    """The product photo on white, cropped to the product and centred on a white square."""
    im = ImageOps.exif_transpose(Image.open(path))
    if im.mode in ("RGBA", "P", "LA"):
        im = im.convert("RGBA"); bg = Image.new("RGBA", im.size, WHITE); bg.alpha_composite(im); im = bg
    im = social._trim_white(im.convert("RGB"))
    im = ImageOps.contain(im, (size, size), Image.LANCZOS)
    sq = Image.new("RGB", (size, size), WHITE); sq.paste(im, ((size - im.width) // 2, (size - im.height) // 2))
    a = np.array(sq); a[a.min(axis=2) > 246] = 255
    return a, im.size


ADDRESS, CTA = "יוני נתניהו 25, גבעת שמואל", "מזמינים באתר ואוספים מהחנות"


def _button(bg, fg, w=880, h=124):
    btn = Image.new("RGBA", (w * 2, h * 2), (*bg, 0))
    ImageDraw.Draw(btn).rounded_rectangle((0, 0, w * 2 - 1, h * 2 - 1), h, fill=(*bg, 255))
    btn = btn.resize((w, h), Image.LANCZOS); t = Image.fromarray(_text(CTA, 54, fg, w - 120))
    btn.alpha_composite(t, ((w - t.width) // 2, (h - t.height) // 2 - 2))
    return np.array(btn)


def _still(p, size):
    """The product for a look that shows it still: up to three banners are hung one under the other."""
    if len(_photos(p)) < 2:
        return _photo(_photos(p)[0], size)
    parts = [_photo(x, size) for x in _photos(p)[:3]]; hs = [h for _, (_, h) in parts]; gap = int(size * .09)
    total = min(size, sum(hs) + gap * (len(hs) - 1)); y = (size - total) // 2
    out = np.full((size, size, 3), 255, np.uint8)
    for (im, _), h in zip(parts, hs):
        t = (size - h) // 2; h = min(h, size - y); out[y:y + h] = im[t:t + h]; y += h + gap
        if y >= size:
            break
    return out, (size, total)


def _logo(path, s=250):
    lg = Image.open(path).convert("RGB")
    m = min(lg.size); lg = ImageOps.fit(lg.crop((int(m * .17), 0, int(m * .85), int(m * .73))), (s * 2, s * 2), Image.LANCZOS)
    out = Image.new("RGBA", (s * 2 + 28, s * 2 + 28), (255, 255, 255, 0)); d = ImageDraw.Draw(out)
    d.ellipse((0, 0, s * 2 + 27, s * 2 + 27), fill=(255, 255, 255, 255))
    mask = Image.new("L", (s * 2, s * 2), 0); ImageDraw.Draw(mask).ellipse((0, 0, s * 2 - 1, s * 2 - 1), fill=255)
    out.paste(lg, (14, 14), mask)
    return np.array(out.resize((s, s), Image.LANCZOS))


# ---------------------------------------------------------------- compositing (uint8, only the touched rectangle)

def _matrix(im, cx, cy, sx, sy, deg):
    h, w = im.shape[:2]; a = math.radians(deg); c, s = math.cos(a), math.sin(a)
    m = np.array([[c * sx, -s * sy, 0], [s * sx, c * sy, 0]], np.float64)
    m[:, 2] = (cx - m[0, 0] * w / 2 - m[0, 1] * h / 2, cy - m[1, 0] * w / 2 - m[1, 1] * h / 2)
    xs = [m[0, 0] * x + m[0, 1] * y + m[0, 2] for x in (0, w) for y in (0, h)]
    ys = [m[1, 0] * x + m[1, 1] * y + m[1, 2] for x in (0, w) for y in (0, h)]
    x0, y0 = max(0, int(min(xs)) - 1), max(0, int(min(ys)) - 1)
    x1, y1 = min(W, int(max(xs)) + 2), min(H, int(max(ys)) + 2)
    m[:, 2] -= (x0, y0)
    return m, x0, y0, x1, y1


def _blend(roi, rgb, alpha):
    a = cv2.merge([alpha, alpha, alpha])
    cv2.add(cv2.multiply(rgb, a, scale=1 / 255), cv2.multiply(roi, cv2.bitwise_not(a), scale=1 / 255), dst=roi)


def _put(canvas, im, cx, cy, scale=1.0, deg=0.0, sx=1.0, sy=1.0, opacity=1.0):
    """An RGBA sprite, centred on (cx, cy)."""
    if scale * min(sx, sy) < 0.01 or opacity <= 0:
        return
    m, x0, y0, x1, y1 = _matrix(im, cx, cy, scale * sx, scale * sy, deg)
    if x1 <= x0 or y1 <= y0:
        return
    warped = cv2.warpAffine(im, m, (x1 - x0, y1 - y0), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                            borderValue=(*[int(v) for v in im[0, 0, :3]], 0))
    alpha = warped[:, :, 3] if opacity >= 1 else cv2.convertScaleAbs(warped[:, :, 3], alpha=opacity)
    roi = canvas[y0:y1, x0:x1].copy()
    _blend(roi, warped[:, :, :3], alpha)
    canvas[y0:y1, x0:x1] = roi


def _multiply(canvas, im, cx, cy, scale=1.0, deg=0.0, sx=1.0, sy=1.0):
    """A product on white: the white disappears, glass and shadows stay natural."""
    if scale * min(sx, sy) < 0.01:
        return
    m, x0, y0, x1, y1 = _matrix(im, cx, cy, scale * sx, scale * sy, deg)
    if x1 <= x0 or y1 <= y0:
        return
    warped = cv2.warpAffine(im, m, (x1 - x0, y1 - y0), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=WHITE)
    canvas[y0:y1, x0:x1] = cv2.multiply(canvas[y0:y1, x0:x1], warped, scale=1 / 255)


# ---------------------------------------------------------------- pieces of a scene

class _Sprinkles:
    def __init__(self, seed, bg, n=34):
        rnd = random.Random(seed)
        cols = [c for c in SPRINKLES if sum(abs(a - b) for a, b in zip(c, bg)) > 90]
        self.items = [(rnd.uniform(0, W), rnd.uniform(0, H), rnd.uniform(2.2, 6.5), rnd.uniform(0, 180), rnd.uniform(-3, 3),
                       rnd.choice(cols)) for _ in range(n)]

    def draw(self, canvas, f, quiet=((170, 520),)):
        """They melt away inside the quiet bands (y0, y1), where the text is."""
        for x, y, v, a, spin, col in self.items:
            yy = (y + v * f) % (H + 120) - 60; an = math.radians(a + spin * f)
            k = min(_clamp(max(y0 - yy, yy - y1) / 70) for y0, y1 in quiet)
            ln = (7 + v * 3.2) * k; th = int((8 + v * 2) * k)
            if th < 2:
                continue
            dx, dy = math.cos(an) * ln, math.sin(an) * ln
            cv2.line(canvas, (int(x - dx), int(yy - dy)), (int(x + dx), int(yy + dy)), col, th, cv2.LINE_AA)


def _cake_layer(w, h, side, top, drip=None):
    """One drawn cake layer (RGBA): side, top ellipse and icing running down."""
    k, e = 2, int(w * 0.13)
    im = Image.new("RGBA", (w * k, (h + 2 * e) * k), (*side, 0)); d = ImageDraw.Draw(im)
    d.ellipse((0, h * k, w * k - 1, (h + 2 * e) * k - 1), fill=(*side, 255))
    d.rectangle((0, e * k, w * k - 1, (h + e) * k), fill=(*side, 255))
    if drip:
        n = 9; seg = w * k / n
        for i in range(n):
            u = (i + .5) / n * 2 - 1; base = e * k + math.sqrt(max(0, 1 - u * u)) * e * k
            ln = (0.30 + 0.32 * ((i * 5) % 4) / 3) * h * k
            d.rounded_rectangle((i * seg + 2, e * k, (i + 1) * seg - 2, base + ln), radius=seg / 2 - 2, fill=(*drip, 255))
        d.rectangle((0, e * k, w * k - 1, e * k + 6), fill=(*drip, 255))
    d.ellipse((0, 0, w * k - 1, 2 * e * k - 1), fill=(*top, 255))
    return np.array(im.resize((w, h + 2 * e), Image.LANCZOS))


_WINDOW = np.zeros((H, W), np.uint8)
cv2.circle(_WINDOW, (CX, CY), 402, 255, -1, cv2.LINE_AA)
_OUTSIDE = cv2.bitwise_not(cv2.bitwise_or(_WINDOW, cv2.rectangle(np.zeros((H, W), np.uint8), (0, CY - 100), (W, H), 255, -1)))


class _Product:
    """A product on the doily, with its own way of coming in and moving."""

    def __init__(self, p):
        self.motion = p.get("motion") if p.get("motion") in MOTIONS else "drop"
        self.size = {"banner": 850, "cake": 760, "drive": 740}.get(self.motion, 700)
        photos = _photos(p)
        self.im, (self.w, self.h) = _photo(photos[0], self.size)
        if self.motion == "banner":     # one banner, or up to three hung one under the other
            self.banners = []
            for i, ph in enumerate(photos[:3]):
                size = self.size if i == 0 else 690; im, (_, h) = _photo(ph, size); t = (size - h) // 2
                self.banners.append((im[max(0, t - 60):size - t + 60].copy(), (0, -235, 235)[i], (4, 0, 8)[i]))
        if self.motion == "cake":
            self.layers = [_cake_layer(400, 120, (250, 206, 150), (255, 226, 184)),
                           _cake_layer(400, 120, (247, 168, 190), (255, 190, 208), (226, 48, 108))]

    def draw(self, c, f):
        """Whatever falls in from above is seen only once it is over the doily."""
        if f <= 0:
            return
        before = c[:CY].copy()
        self._move(c, f)
        cv2.copyTo(before, _OUTSIDE[:CY], c[:CY])

    def _move(self, c, f):
        cx, cy, s = CX, CY, self.motion
        if s == "banner":
            self._banner(c, f)
        elif s == "cake":
            self._cake(c, f)
        elif s == "drive":              # rolls towards the viewer, brakes and rocks
            t = _out(f / 20); scale = 0.12 + 0.88 * t
            rock = math.sin(f * 0.9) * 5 * (1 - t) + math.sin(max(0, f - 18) * 0.55) * 5 * math.exp(-max(0, f - 18) / 11)
            hop = -abs(math.sin(max(0, f - 40) / 15 * math.pi)) * 26 if 40 <= f < 70 else 0
            _multiply(c, self.im, cx, cy + hop - 260 * (1 - t), scale, rock)
        elif s == "squish":             # soft: lands flat, then breathes on every beat
            y, sq = self._fall(f)
            if f > 24:
                b = (f % BEAT) / BEAT; sq += 0.11 * math.exp(-b * 5) * math.cos(b * 11)
            _multiply(c, self.im, cx, cy + y + self.h / 2 * sq, 1, 0, 1 + sq * 0.8, 1 - sq)
        elif s == "swing":              # hangs from above
            t = _out(f / 14); a = 14 * math.exp(-f / 32) * math.cos(f * 0.22); r = 620
            _multiply(c, self.im, cx - math.sin(math.radians(a)) * r, cy - r + math.cos(math.radians(a)) * r - 1100 * (1 - t), 1, a)
        else:
            y, sq = self._fall(f)
            _multiply(c, self.im, cx, cy + y + self.h / 2 * sq, 1 + 0.03 * _in_out((f - 20) / 50), 0, 1 + sq * .5, 1 - sq)

    @staticmethod
    def _fall(f):
        """Falls for 9 frames, then squashes and settles. Returns (y offset, squash)."""
        if f < 9:
            return -1200 * (1 - (f / 9) ** 2), -0.06
        t = f - 9
        return 0, 0.20 * math.exp(-t / 5) * math.cos(t * 0.75)

    def _banner(self, c, f):            # opens from the middle, then waves like cloth
        for src, off, wait in self.banners:
            g = f - wait; open_ = _out((g - 2) / 18); h, w = src.shape[:2]; half = int(w / 2 * open_)
            if half < 6:
                continue
            xs = np.arange(w, dtype=np.float32); amp = 6 + 24 * (1 - _in_out((g - 8) / 34))
            dy = amp * np.sin(xs / w * 9 - g * 0.26 + off).astype(np.float32)
            my = np.arange(h, dtype=np.float32)[:, None] + dy[None, :]
            im = cv2.remap(src, np.repeat(xs[None, :], h, 0), my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=WHITE)
            im[:, :w // 2 - half] = 255; im[:, w // 2 + half:] = 255
            _multiply(c, im, CX, CY + off, 1.0, 3 * math.exp(-g / 20) * math.sin(g * .3))

    def _cake(self, c, f):              # the real stand, and a drawn cake that stacks up on it
        y, sq = self._fall(f); base = CY + 130
        _multiply(c, self.im, CX, base + y + self.h / 2 * sq, 1, 0, 1 + sq * .4, 1 - sq)
        plate = base - self.h * 0.255
        for i, layer in enumerate(self.layers):
            t = f - (17 + i * 8)
            if t < 0:
                continue
            fall = -900 * (1 - min(1, t / 7) ** 2); q = 0.22 * math.exp(-(t - 7) / 4) * math.cos((t - 7) * .8) if t >= 7 else -.05
            lh = layer.shape[0]; bottom = plate + 34 - i * 116
            _put(c, layer, CX, bottom + fall - lh / 2 * (1 - q), 1, 0, 1 + q * .5, 1 - q)
        t = f - 38
        if t >= 0:                      # three candles pop up with a living flame
            top = plate + 34 - 116 - 120 - 52
            for j, x in enumerate((-105, 0, 105)):
                g = _back((t - j * 3) / 9)
                if t - j * 3 <= 0:
                    continue
                by = int(top + (16 if x == 0 else 0)); ty = int(by - 84 * g)
                cv2.line(c, (CX + x, by), (CX + x, ty), (92, 190, 236), 17, cv2.LINE_AA)
                fl = 1 + .16 * math.sin(f * 1.1 + j * 2)
                if g > .8:
                    cv2.ellipse(c, (CX + x, ty - 25), (12, int(25 * fl)), 4 * math.sin(f * .7 + j), 0, 360, (255, 150, 40), -1, cv2.LINE_AA)
                    cv2.ellipse(c, (CX + x, ty - 19), (6, int(13 * fl)), 0, 0, 360, (255, 232, 130), -1, cv2.LINE_AA)


class _Scene:
    def __init__(self, i, p, doily):
        self.bg, fg, tag_bg, tag_fg = COLORS.get(p.get("color")) or list(COLORS.values())[(i + 1) % len(COLORS)]
        self.sprinkles, self.doily = _Sprinkles(i + 5, self.bg), doily
        self.product = _Product(p)
        self.label = _text(p["label"], 150, fg)
        self.name = _text(p["name"], 62, fg, 900, kind="regular")
        self.price = _price(p["price"], tag_bg, tag_fg) if p.get("price") else None
        self.side = -1 if i % 2 else 1

    def draw(self, f):
        """f: frames since the icing began to run down (may start before the beat)."""
        c = np.empty((H, W, 3), np.uint8); c[:] = self.bg
        self.sprinkles.draw(c, f)
        pulse = 1 + 0.012 * math.exp(-(f % BEAT) / 4)
        _put(c, self.doily, CX, CY, _back((f - 5) / 11, 1.3) * pulse, f * 0.28)
        self.product.draw(c, f - 8)
        t = _back((f - 7) / 11)
        if f > 7:
            _put(c, self.label, CX, 300 + 90 * (1 - t), 0.6 + 0.4 * t, opacity=_clamp((f - 7) / 4))
        if f > 12:
            t = _out((f - 12) / 10)
            _put(c, self.name, CX, 425 + 40 * (1 - t), opacity=_clamp((f - 12) / 6))
        if self.price is not None and f > 30:
            _put(c, self.price, CX + self.side * 335, 1440, 1 + 1.1 * (1 - _clamp((f - 30) / 5)) ** 2 - 0.09 * math.sin(_clamp((f - 35) / 8) * math.pi), -9 * self.side,
                 opacity=_clamp((f - 30) / 3))
        return c


class _Hook:
    def __init__(self, spec, doily):
        self.bg, fg, *_ = COLORS["raspberry"]
        self.lines = [_text(t, 170, fg) for t in spec["hook"]]
        self.photos = [_photo(_photos(p)[0], 720)[0] for p in reversed(spec["products"])]
        self.sprinkles, self.doily = _Sprinkles(3, self.bg), doily

    def draw(self, f):
        """Already full on frame 0 (it is the cover), then a new product on every half beat."""
        c = np.empty((H, W, 3), np.uint8); c[:] = self.bg
        self.sprinkles.draw(c, f + 40, ((150, 580),))
        _put(c, self.doily, CX, CY + 60, 1 + 0.02 * math.exp(-(f % BEAT) / 4), f * 0.5)
        step = BEAT / 2; i = int(f / step); t = f - i * step
        pop = 1 if i == 0 else 0.86 + 0.14 * _back((t + 2) / 5)
        _multiply(c, self.photos[i % len(self.photos)], CX, CY + 60, pop, 0 if i == 0 else (4 if i % 2 else -4) * math.exp(-t / 3))
        for k, line in enumerate(self.lines):
            b = math.exp(-((f - k * 7) % (2 * BEAT)) / 5) if f >= k * 7 and f > 0 else 0
            _put(c, line, CX, 262 + k * 172, 1 + 0.05 * b)
        return c


class _End:
    def __init__(self, spec, logo_path):
        self.bg, fg, tag, tag_fg = COLORS["raspberry"]
        self.sprinkles = _Sprinkles(77, self.bg)
        self.title = _text(spec["end_title"], 140, fg)
        self.minis = [(_doily(158), _photo(_photos(p)[0], 214)[0]) for p in spec["products"]]
        n = len(self.minis); top = (n + 1) // 2
        rows = [(top, 560), (n - top, 850)] if n > 2 else [(n, 700)]
        self.pos = [(W / 2 + (k - (m - 1) / 2) * 330, y) for m, y in rows for k in range(m)]
        self.logo = _logo(logo_path)
        self.shop = _text("Bake & Party", 96, fg)
        self.addr = _text(ADDRESS, 56, fg, kind="regular")
        self.cta = _button(tag, tag_fg)

    def draw(self, f):
        c = np.empty((H, W, 3), np.uint8); c[:] = self.bg
        self.sprinkles.draw(c, f, ((170, 440), (1230, 1640)))
        t = _back((f - 7) / 11)
        if f > 7:
            _put(c, self.title, CX, 300 + 70 * (1 - t), .6 + .4 * t, opacity=_clamp((f - 7) / 4))
        for i, ((d, ph), (x, y)) in enumerate(zip(self.minis, self.pos)):
            t = _back((f - 12 - i * 4) / 10)
            if f > 12 + i * 4:
                bob = math.sin(f * .12 + i) * 6
                _put(c, d, x, y + bob, t, f * .5); _multiply(c, ph, x, y + bob, max(0.02, t))
        for el, y, at in ((self.logo, 1130, 34), (self.shop, 1318, 38), (self.addr, 1408, 42), (self.cta, 1525, 47)):
            if f > at:
                t = _back((f - at) / 10); beat = 1 + (.03 * math.exp(-(f % BEAT) / 4) if el is self.cta and f > 62 else 0)
                _put(c, el, CX, y + 40 * (1 - t), (.7 + .3 * t) * beat, opacity=_clamp((f - at) / 4))
        return c


class _Icing:
    """The wipe between scenes: the next colour runs down like icing."""

    def __init__(self, seed):
        rnd = random.Random(seed); x = np.arange(W, dtype=np.float32)
        prof = np.zeros(W, np.float32); pos = -30.0
        while pos < W + 30:
            w = rnd.uniform(105, 175); ln = rnd.uniform(90, 470); u = np.clip(np.abs(x - pos - w / 2) / (w * .40), 0, 1)
            prof = np.maximum(prof, ln * np.sqrt(1 - u ** 4)); pos += w
        k = np.exp(-(np.arange(-24, 25) / 9.0) ** 2); k /= k.sum()
        self.prof = np.convolve(np.pad(prof, 24, mode="edge"), k, "valid").astype(np.float32)
        self.y = np.arange(H, dtype=np.float32)[:, None]

    def draw(self, old, new, t):
        edge = -480 + _in_out(t) * (H + 490) + self.prof * (0.35 + 0.65 * _clamp(t * 1.6))
        cover = np.clip((edge[None, :] - self.y + .5) * 255, 0, 255).astype(np.uint8)
        shade = np.clip((edge[None, :] + 16 - self.y) * 5, 0, 46).astype(np.uint8)
        out = cv2.subtract(old, cv2.merge([shade, shade, shade]))
        _blend(out, new, cover)
        return out


# ---------------------------------------------------------------- music (made here, so there is no licence to pay)

MUSIC = {        # chords: (bass, notes), four beats each; tune: half beats
    "doily": {"chords": [(48, (60, 64, 67)), (43, (59, 62, 67)), (45, (60, 64, 69)), (41, (60, 65, 69))], "end": (60, 64, 67, 72),
              "tune": [79, None, 76, 79, None, 81, 79, None, 74, None, 71, 74, None, 76, 74, None,
                       76, None, 72, 76, None, 79, 76, None, 77, None, 72, 77, 76, 74, 72, None]},
    "picnic": {"chords": [(43, (59, 62, 67)), (48, (60, 64, 67)), (43, (59, 62, 67)), (50, (57, 62, 66))], "end": (59, 62, 67, 71),
               "tune": [86, None, None, 83, 86, None, 83, 79, 84, None, None, 88, 84, None, None, None,
                        86, None, None, 83, 86, None, 91, None, 90, None, 86, 88, 86, None, None, None]},
    "window": {"chords": [(41, (60, 64, 69)), (40, (59, 62, 67)), (38, (60, 65, 69)), (43, (59, 65, 69))], "end": (60, 64, 67, 71),
               "tune": [None, None, 76, None, 72, None, None, None, None, None, 74, None, 71, None, None, None,
                        None, None, 72, None, 69, None, 65, None, None, None, 74, None, 77, None, 76, None]},
}


def _music(path, total, cuts, pops, look="doily", beat_frames=BEAT):
    sr = 44100; n = int(total / FPS * sr) + sr; L = np.zeros(n); R = np.zeros(n); rnd = np.random.default_rng(4)

    def add(sig, at, gain=1.0, pan=0.0):
        i = int(at * sr)
        if i >= n or i < 0:
            return
        sig = sig[:n - i]; L[i:i + len(sig)] += sig * gain * (1 - pan) ; R[i:i + len(sig)] += sig * gain * (1 + pan)

    def tone(freq, dur, decay, harm):
        t = np.arange(int(dur * sr)) / sr
        s = sum(a * np.sin(math.tau * freq * h * t) * np.exp(-t * decay * (1 + .5 * (h - 1))) for h, a in harm)
        return s * np.minimum(1, t / .003) * np.minimum(1, (dur - t) / .02)

    def noise(dur, decay, smooth=1):
        t = np.arange(int(dur * sr)) / sr; x = rnd.standard_normal(len(t))
        x = np.convolve(x, np.ones(smooth) / smooth, "same") if smooth > 1 else np.diff(x, prepend=0)
        return x * np.exp(-t * decay)

    note = lambda m: 440 * 2 ** ((m - 69) / 12)
    marimba = [(1, 1), (4, .22), (10, .05)]; pluck = [(1, 1), (2, .5), (3, .28), (4, .14)]
    chords, tune = MUSIC[look]["chords"], MUSIC[look]["tune"]
    beat = beat_frames / FPS; beats = total // beat_frames; last = beats - (2 if beat_frames < 18 else 1)

    def whistle(freq, dur):
        t = np.arange(int(dur * sr)) / sr
        s = np.sin(math.tau * freq * t + .35 * np.sin(math.tau * 5.6 * t) * np.minimum(1, t / .15)) + .12 * np.sin(math.tau * 2 * freq * t)
        return s * np.minimum(1, t / .03) * np.minimum(1, (dur - t) / .06)

    epiano = [(1, 1), (2, .22), (3, .07), (7, .025)]
    for b in range(beats):
        at = b * beat; root, ch = chords[(b // 4) % 4]
        if b == last:
            for k, m in enumerate(MUSIC[look]["end"]):
                add(tone(note(m), 1.6, 2.6, epiano if look == "window" else pluck), at + k * .025, .17, (k - 1.5) * .2)
            add(tone(note(chords[0][0] if look == "picnic" else 36), 1.4, 2.5, pluck), at, .3); break
        t = np.arange(int(.2 * sr)) / sr
        kick = np.sin(math.tau * (48 * t + 9 * (1 - np.exp(-t * 32)) / 3)) * np.exp(-t * 17)
        if look == "window":             # slow and soft: electric piano, bass, a brush
            if b % 4 == 0:
                add(tone(note(root), 2.4, 1.3, [(1, 1), (2, .3)]), at, .34); add(kick, at, .22)
            if b % 4 in (0, 2):
                for k, m in enumerate(ch):
                    add(tone(note(m), 1.9, 1.9, epiano), at + k * (.05 if b % 4 == 0 else .012), .13, (k - 1) * .3)
            if b % 2:
                add(noise(.16, 26, 2), at, .07)
            add(noise(.05, 80), at + beat / 2, .035, .3)
        elif look == "picnic":           # a strummed ukulele, claps and a whistle
            if b % 2 == 0:
                add(kick, at, .42); add(tone(note(root), .45, 5, [(1, 1), (2, .4), (3, .12)]), at, .30)
            else:
                add(noise(.12, 36, 3), at, .34); add(noise(.08, 48), at + .012, .11)
            for off, gain, order in ((0, .10, 1), (.5, .085, 1), (.75, .06, -1)):
                for k, m in enumerate((*ch, ch[0] + 12)[::order]):
                    add(tone(note(m), .28, 12, [(1, 1), (2, .6), (3, .35), (4, .2), (5, .1)]), at + off * beat + k * .011, gain, (k - 1.5) * .15)
            for off in (.25, .5, .75):
                add(noise(.03, 120), at + off * beat, .055, .35)
        else:
            add(kick, at, .55)
            if b % 2:
                add(noise(.13, 34, 3), at, .32); add(noise(.09, 45), at + .011, .10)
            add(noise(.05, 90), at + beat / 2, .10, .3); add(noise(.03, 130), at + beat / 4, .05, -.3); add(noise(.03, 130), at + beat * .75, .05, -.3)
            add(tone(note(root + (7 if b % 4 == 3 else 0)), .42, 5, [(1, 1), (2, .35), (3, .1)]), at, .30)
            for k, m in enumerate(ch):
                add(tone(note(m), .3, 11, pluck), at + beat / 2 + k * .007, .085, (k - 1) * .35)
        for h in range(2):
            i = (b * 2 + h) % 32; m = tune[i]
            if m and look == "picnic":
                ln = 1 + next((n for n in range(3) if i + n + 1 >= 32 or tune[i + n + 1]), 2)
                add(whistle(note(m), min(ln * beat / 2 * .92, .8)), at + h * beat / 2, .10, .1)
            elif m and look == "window":
                add(tone(note(m), 1.5, 2.6, epiano), at + h * beat / 2, .15, .15)
            elif m:
                add(tone(note(m), .5, 7.5, marimba), at + h * beat / 2, .20, .12)
    for f in cuts:                       # the icing: a soft rising swish
        m = int(.42 * sr); t = np.arange(m) / m
        x = np.convolve(rnd.standard_normal(m), np.ones(9) / 9, "same"); add(x * np.sin(math.pi * t) ** 2, f / FPS, .30)
    for f, kind in pops:
        t = np.arange(int(.09 * sr)) / sr
        if kind == "pop":
            add(np.sin(math.tau * (300 * t + 4200 * t * t)) * np.exp(-t * 38), f / FPS, .26)
        elif kind == "thud":
            t = np.arange(int(.16 * sr)) / sr; add(np.sin(math.tau * (150 * t - 260 * t * t)) * np.exp(-t * 24), f / FPS, .40)
        elif kind == "click":            # a light switch
            add(noise(.02, 260), f / FPS, .30); add(tone(1900, .03, 120, [(1, 1)]), f / FPS, .10)
        else:                            # price: a small bell
            add(tone(note(88), .7, 7, [(1, 1), (2.76, .4)]), f / FPS, .11); add(tone(note(95), .7, 7, [(1, 1), (2.76, .3)]), f / FPS + .06, .09)
    n = int(total / FPS * sr); mix = np.stack([L[:n], R[:n]], 1); mix[-int(.25 * sr):] *= np.linspace(1, 0, int(.25 * sr))[:, None]
    mix = np.tanh(mix * 1.15); mix *= .84 / np.abs(mix).max()
    with wave.open(path, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(sr); w.writeframes((mix * 32767).astype("<i2").tobytes())


# ---------------------------------------------------------------- the film

class _DoilyReel:
    beat = BEAT

    def __init__(self, spec, logo_path):
        doily = _doily()
        self.scenes = [_Hook(spec, doily)] + [_Scene(i, p, doily) for i, p in enumerate(spec["products"])] + [_End(spec, logo_path)]
        lengths = [HOOK] + [SCENE] * len(spec["products"]) + [END]
        self.starts = [sum(lengths[:i]) for i in range(len(lengths))]
        self.total = sum(lengths)
        self.icing = [_Icing(20 + i) for i in range(len(lengths))]

    def frame(self, f):
        """Each cut's icing starts WIPE//2 frames early, so the screen is half covered on the beat."""
        i = max(k for k, s in enumerate(self.starts) if k == 0 or f >= s - WIPE // 2)
        local = f - self.starts[i] + (WIPE // 2 if i else 0)
        new = self.scenes[i].draw(local)
        if i and local < WIPE:
            p = i - 1; old = self.scenes[p].draw(f - self.starts[p] + (WIPE // 2 if p else 0))
            return self.icing[i].draw(old, new, (local + 1) / WIPE)
        return new

    def sounds(self):
        cuts, pops = [], []
        for i, s in enumerate(self.starts):
            if not i:
                continue
            z = s - WIPE // 2; cuts.append(z); pops.append((z + 9, "pop"))
            if i < len(self.starts) - 1:
                sc = self.scenes[i]
                if sc.product.motion in ("drop", "cake", "squish"):
                    pops.append((z + 17, "thud"))
                if sc.product.motion == "cake":
                    pops += [(z + 32, "thud"), (z + 40, "thud"), (z + 48, "pop"), (z + 51, "pop"), (z + 54, "pop")]
                if sc.price is not None:
                    pops.append((z + 34, "bell"))
            else:
                pops += [(z + 14 + k * 4, "pop") for k in range(len(self.scenes[i].minis))]
        return cuts, pops


class _PicnicReel:
    """One table seen from above: photo prints drop on a gingham cloth and the camera glides from one to the next."""
    beat = BEAT
    PW, PH = 860, 1090
    TINTS = [(255, 236, 170), (196, 230, 246), (255, 208, 190), (200, 236, 214), (255, 206, 222)]
    INK, RED = (48, 40, 66), (206, 32, 58)

    def __init__(self, spec, logo_path):
        ps = spec["products"]; n = len(ps); lengths = [HOOK] + [SCENE] * n + [END]
        self.starts = [sum(lengths[:i]) for i in range(len(lengths))]; self.total = sum(lengths)
        self.cloth = [self._gingham(k) for k in (1, 2, 4)]
        rnd = random.Random(8)
        self.prints = [self._pyramid(self._print(p, self.TINTS[i % 5])) for i, p in enumerate(ps)]
        self.stickers = [_price(p["price"], (255, 205, 64), PLUM) if p.get("price") else None for p in ps]
        self.shadow = self._shadow(self.PW, self.PH)
        self.pos = [((-1) ** i * 560, 1250 + i * 740, (-1) ** i * rnd.uniform(3, 6)) for i in range(n)]
        self.poses = [(0, 0, 1.0, 0.0)] + [(x, y, 1.1, a * .75) for x, y, a in self.pos]
        mid, tall = (self.pos[-1][1] + self.pos[0][1]) / 2, self.pos[-1][1] - self.pos[0][1] + self.PH + 260
        self.poses.append((0, mid, min(W / 2350, H / tall), 0.0))
        self.card = self._card([(t, 190, self.RED, "hand") for t in spec["hook"]], 960, 210 + 200 * len(spec["hook"]))
        self.card_shadow = self._shadow(self.card.shape[1], self.card.shape[0])
        self.end = self._end_card(spec, logo_path); self.end_shadow = self._shadow(self.end.shape[1], self.end.shape[0])
        cols = [(255, 205, 64), (226, 48, 108), (92, 190, 236), (70, 196, 170), (255, 158, 128)]
        self.crumbs = [(rnd.uniform(-1500, 1500), rnd.uniform(-1100, self.pos[-1][1] + 1300), rnd.uniform(0, 180), rnd.choice(cols)) for _ in range(230)]

    @staticmethod
    def _gingham(k, sq=96):
        a = np.empty((sq * 2, sq * 2, 3), np.uint8); a[:] = (255, 253, 250)
        yy, xx = np.mgrid[:sq * 2, :sq * 2]; weave = ((xx + yy) // 4) % 2 == 0
        mid = (xx < sq) ^ (yy < sq); a[mid & weave] = (238, 132, 143); a[mid & ~weave] = (245, 158, 166); a[(xx < sq) & (yy < sq)] = (214, 44, 66)
        a = np.tile(a, (4, 4, 1))
        return cv2.resize(a, None, fx=1 / k, fy=1 / k, interpolation=cv2.INTER_AREA) if k > 1 else a

    @staticmethod
    def _pyramid(im):
        return im, np.array(Image.fromarray(im).resize((im.shape[1] // 2, im.shape[0] // 2), Image.LANCZOS))

    @staticmethod
    def _shadow(w, h):
        im = Image.new("L", ((w + 160) // 4, (h + 160) // 4), 0)
        ImageDraw.Draw(im).rectangle((20, 20, 20 + w // 4, 20 + h // 4), fill=255)
        out = Image.new("RGBA", im.size, (70, 10, 30, 0)); out.putalpha(im.filter(ImageFilter.GaussianBlur(7)))
        return np.array(out)

    def _print(self, p, tint):
        m = 46; side = self.PW - 2 * m; im = Image.new("RGBA", (self.PW, self.PH), (255, 255, 255, 255))
        ph, _ = _still(p, side - 70)
        yy, xx = np.mgrid[:side, :side]; g = np.clip((np.hypot(xx - side / 2, yy - side / 2) / side - .30) / .34, 0, 1)[..., None]
        box = (255 - g * (255 - np.array(tint))).astype(np.uint8)       # white behind the product, so its colours stay true
        box[35:side - 35, 35:side - 35] = cv2.multiply(box[35:side - 35, 35:side - 35], ph, scale=1 / 255)
        im.paste(Image.fromarray(box), (m, m))
        for text, size, y, col in ((p["label"], 122, side + 66, self.RED), (p["name"], 66, side + 212, self.INK)):
            t = Image.fromarray(_text(text, size, col, side - 60, "hand")); im.alpha_composite(t, ((self.PW - t.width) // 2, y))
        out = Image.new("RGBA", (self.PW, self.PH + 60), (255, 255, 255, 0)); out.paste(im, (0, 30))
        tape = Image.new("RGBA", (250, 66), (255, 226, 130, 215)); d = ImageDraw.Draw(tape)
        for x in range(0, 250, 14):
            d.line((x, 0, x, 66), fill=(255, 214, 100, 215), width=3)
        tape = tape.rotate(-3, expand=True, resample=Image.BICUBIC); out.alpha_composite(tape, ((self.PW - tape.width) // 2, 0))
        return np.array(out)

    @staticmethod
    def _card(lines, w, h):
        im = Image.new("RGBA", (w, h), (255, 255, 255, 255)); d = ImageDraw.Draw(im); y = 78
        d.rounded_rectangle((24, 24, w - 25, h - 25), 26, outline=(206, 32, 58, 255), width=5)
        for text, size, col, kind in lines:
            t = Image.fromarray(_text(text, size, col, w - 90, kind)); im.alpha_composite(t, ((w - t.width) // 2, y)); y += int(size * 1.08)
        return np.array(im)

    def _end_card(self, spec, logo_path):
        im = Image.fromarray(self._card([(spec["end_title"], 136, self.RED, "hand")], 960, 1130))
        for spr, y in ((_logo(logo_path, 330), 286), (_text("Bake & Party", 100, self.INK), 640), (_text(ADDRESS, 58, self.INK, 800, "regular"), 775),
                       (_button(self.RED, WHITE, 820, 120), 910)):
            t = Image.fromarray(spr); im.alpha_composite(t, ((960 - t.width) // 2, y))
        return np.array(im)

    def _camera(self, f):
        i = max(k for k, s in enumerate(self.starts) if k == 0 or f >= s - 8)
        local = f - self.starts[i]; b = self.poses[i]
        drift = (local if i else f) * .0004
        if i:
            a = self.poses[i - 1]; t = _in_out((local + 8) / 19)
            dip = math.sin(t * math.pi) * (.16 if i < len(self.poses) - 1 else 0)
            x, y, s, r = (p + (q - p) * t for p, q in zip(a, b)); s = s * (1 - dip) + drift * t
        else:
            x, y, s, r = b; s += drift
            r += math.sin(f * .05) * .5
        if 0 < i < len(self.poses) - 1 and 11 <= local < 19:      # the table feels the print land
            y += 9 * math.exp(-(local - 11) / 2.5) * math.cos((local - 11) * 2.2)
        return x, y, s, -r

    def frame(self, f):
        cx, cy, s, r = self._camera(f); k = 0 if s > .8 else 1 if s > .5 else 2
        ca, sa = math.cos(math.radians(r)), math.sin(math.radians(r))
        see = lambda x, y: (W / 2 + s * (ca * (x - cx) - sa * (y - cy)), 900 + s * (sa * (x - cx) + ca * (y - cy)))
        q = s * 2 ** k; ox, oy = see(0, 0)
        m = np.array([[q * ca, -q * sa, ox], [q * sa, q * ca, oy]])
        c = cv2.warpAffine(self.cloth[k], m, (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP)
        for x, y, a, col in self.crumbs:
            px, py = see(x, y)
            if -30 < px < W + 30 and -30 < py < H + 30:
                an = math.radians(a + r); dx, dy = math.cos(an) * 17 * s, math.sin(an) * 17 * s; th = max(3, int(15 * s))
                cv2.line(c, (int(px - dx), int(py - dy + 4 * s)), (int(px + dx), int(py + dy + 4 * s)), (150, 40, 60), th, cv2.LINE_AA)
                cv2.line(c, (int(px - dx), int(py - dy)), (int(px + dx), int(py + dy)), col, th, cv2.LINE_AA)

        def lay(sprite, shadow, x, y, a, size, t):
            """A paper falling on the table: t < 0 in the air, t >= 0 lying there."""
            air = _clamp(-t / 7) ** 1.5; px, py = see(x, y); z = s * size * (1 + .75 * air)
            _put(c, shadow, px + (10 + 90 * air) * s, py + (16 + 130 * air) * s, 4 * z, a + r, opacity=.5 - .28 * air)
            big, half = sprite if isinstance(sprite, tuple) else (sprite, None)
            small = half is not None and z < .62
            _put(c, half if small else big, px, py - 60 * air * s, z * (2 if small else 1), a + r + 9 * air, opacity=_clamp((t + 7) / 2.5))

        n = len(self.prints)
        if f < self.starts[1] + 14:      # the opening: a card with small prints fanned under it
            fan = min(3, n)
            for j in range(fan):
                t = f - BEAT if j == 2 else 0
                if t > -7:
                    lay(self.prints[(n - 1 - j) % n], self.shadow, (0, -285, 285)[j], (400, 340, 350)[j] - 10, (2, -11, 10)[j], .56, t)
            lay(self.card, self.card_shadow, 0, -370, -2.5, 1, 0)
        for i, (x, y, a) in enumerate(self.pos):
            t = f - self.starts[i + 1] - 11
            if t <= -7:
                break
            if i == 0 or f - self.starts[i + 1] < 5 * SCENE:
                lay(self.prints[i], self.shadow, x, y, a, 1, t)
                if self.stickers[i] is not None and t > 19:
                    g = 1 + 1.1 * (1 - _clamp((t - 19) / 5)) ** 2 - .09 * math.sin(_clamp((t - 24) / 8) * math.pi)
                    px, py = see(x - 330, y + 210); _put(c, self.stickers[i], px, py, s * g * .95, a + r - 9, opacity=_clamp((t - 19) / 3))
        t = f - self.starts[-1] - 24
        if t > -7:
            air = _clamp(-t / 7) ** 1.5; z = 1 + .6 * air + (.012 * math.exp(-(f % BEAT) / 4) if t > 12 else 0)
            _put(c, self.end_shadow, CX + 14 + 90 * air, 922 + 130 * air, 4 * z, -1.5, opacity=.55 - .3 * air)
            _put(c, self.end, CX, 900, z, -1.5 + 7 * air, opacity=_clamp((t + 7) / 2.5))
        return c

    def sounds(self):
        pops = [(BEAT, "thud")]
        for i, s in enumerate(self.starts[1:-1]):
            pops.append((s + 11, "thud"))
            if self.stickers[i] is not None:
                pops.append((s + 34, "bell"))
        return [s - 8 for s in self.starts[1:]], pops + [(self.starts[-1] + 24, "thud")]


class _WindowReel:
    """A shop window at night: the camera goes down past lit niches, and each one's lights turn on as it arrives."""
    beat = 20
    STEP, FIRST = 1560, 960          # distance between niches; how far down the first stop is
    TOP, NW, NH = 250, 780, 900      # the niche, relative to its stop
    WALL, BRASS, IVORY = (20, 58, 52), (222, 178, 104), (255, 244, 222)

    def __init__(self, spec, logo_path):
        ps = spec["products"]; n = len(ps); b = self.beat; lengths = [3 * b] + [4 * b] * n + [6 * b]
        self.starts = [sum(lengths[:i]) for i in range(len(lengths))]; self.total = sum(lengths)
        self.stops = [0] + [self.FIRST + i * self.STEP for i in range(n)] + [self.FIRST + n * self.STEP + 120]
        self.priced = [bool(p.get("price")) for p in ps]
        tall = self.stops[-1] + H + 40
        wall = np.empty((tall, W, 3), np.uint8); wall[:] = self.WALL
        light = (np.clip(1 - np.abs(np.arange(W) - W / 2) / (W * .62), 0, 1) * 26).astype(np.uint8)      # softly lighter in the middle
        wall = cv2.add(wall, np.repeat(np.repeat(light[None, :, None], 3, 2), tall, 0))
        im = Image.fromarray(wall); d = ImageDraw.Draw(im)
        for x in (46, W - 52):
            d.rectangle((x, 0, x + 5, tall), fill=(58, 104, 92))
        self._hook(im, spec["hook"])
        self.unlit, self.lit, self.bulbs = im, [], []
        for i, p in enumerate(ps):
            dark, bright = self._niche(im.crop((0, self.stops[i + 1] + self.TOP - 60, W, self.stops[i + 1] + self.TOP - 60 + 1420)), p)
            im.paste(dark, (0, self.stops[i + 1] + self.TOP - 60)); self.lit.append(np.array(bright))
        self._ending(im, self.stops[-1], spec["end_title"], logo_path)
        self.unlit = np.array(im)
        cx, r, top, bottom = W / 2, self.NW / 2 + 34, self.TOP + self.NW / 2, self.TOP + self.NH - 20
        self.bulb_xy = [(cx - r, y) for y in np.linspace(bottom, top, 6)] + \
                       [(cx - r * math.cos(a), top - r * math.sin(a)) for a in np.linspace(0, math.pi, 17)[1:-1]] + \
                       [(cx + r, y) for y in np.linspace(top, bottom, 6)]
        self.glow = self._dot(70, (255, 206, 120), 16, 190); self.bulb = self._dot(24, (255, 246, 214), 1.2, 255)
        rnd = random.Random(5)
        self.bokeh = [(rnd.choice((rnd.uniform(-60, 130), rnd.uniform(W - 130, W + 60))), rnd.uniform(0, 5200), self._dot(int(rnd.uniform(110, 230)), rnd.choice([(255, 206, 130), (255, 170, 150), (255, 236, 190)]), 7, rnd.randint(26, 52)))
                      for _ in range(20)]
        g = np.zeros((self.NH, 520), np.uint8)
        cv2.fillPoly(g, [np.array([[260, 0], [380, 0], [120, self.NH], [0, self.NH]])], 95)
        cv2.fillPoly(g, [np.array([[420, 0], [460, 0], [200, self.NH], [160, self.NH]])], 70)
        self.glint = np.dstack([np.full((*g.shape, 3), 255, np.uint8), cv2.GaussianBlur(g, (0, 0), 5)])

    @staticmethod
    def _dot(size, col, blur, alpha):
        k = 2; im = Image.new("L", (size * k, size * k), 0); m = size * k * (.5 - (.5 - min(.32, blur * 2.2 / size)))
        ImageDraw.Draw(im).ellipse((m, m, size * k - m, size * k - m), fill=alpha)
        out = Image.new("RGBA", (size, size), (*col, 0)); out.putalpha(im.filter(ImageFilter.GaussianBlur(blur * k / 2)).resize((size, size), Image.LANCZOS))
        return np.array(out)

    def _hook(self, im, lines):
        k = 2; aw = Image.new("RGBA", (W * k, 430 * k), (0, 0, 0, 0)); d = ImageDraw.Draw(aw); n = 9; w = W * k / n
        for i in range(n):               # the awning
            col = (206, 38, 84) if i % 2 == 0 else (255, 246, 230)
            d.rectangle((i * w, 0, (i + 1) * w, 330 * k), fill=col); d.pieslice((i * w, 330 * k - w / 2, (i + 1) * w, 330 * k + w / 2), 0, 180, fill=col)
        aw = aw.resize((W, 430), Image.LANCZOS)
        sh = Image.new("RGBA", aw.size, (0, 18, 16, 0)); sh.putalpha(aw.getchannel("A").point(lambda v: v * 130 // 255).filter(ImageFilter.GaussianBlur(14)))
        im.paste(sh, (0, 26), sh); im.paste(aw, (0, 0), aw)
        for i, t in enumerate(lines):
            t = Image.fromarray(_text(t, 176, self.IVORY, 940, "serif")); im.paste(t, ((W - t.width) // 2, 545 + i * 192), t)

    def _niche(self, bg, p):
        """The same piece of wall with its niche dark, and lit. Returns two images."""
        k, y0 = 2, 60; arch = Image.new("L", (self.NW * k, self.NH * k), 0); d = ImageDraw.Draw(arch)
        d.ellipse((0, 0, self.NW * k - 1, self.NW * k - 1), fill=255); d.rectangle((0, self.NW * k // 2, self.NW * k, self.NH * k), fill=255)
        arch = arch.resize((self.NW, self.NH), Image.LANCZOS)
        yy, xx = np.mgrid[:self.NH // 4, :self.NW // 4]; dist = np.sqrt((xx * 4 - self.NW / 2) ** 2 + (yy * 4 - 330) ** 2) / 720
        inside = np.stack([255 - 6 * dist, 251 - 40 * dist, 243 - 92 * dist], 2).clip(0, 255).astype(np.uint8)
        inside = cv2.resize(inside, (self.NW, self.NH), interpolation=cv2.INTER_LINEAR)
        ph, (w, h) = _still(p, 610)
        x, y = (self.NW - 610) // 2, self.NH - 26 - h - (610 - h) // 2     # the product stands on the shelf
        if w > h * 2.2:
            y -= 170                                                       # a banner hangs in the middle
        a, b = max(0, y), min(self.NH, y + 610)
        inside[a:b, x:x + 610] = cv2.multiply(inside[a:b, x:x + 610], ph[a - y:b - y], scale=1 / 255)
        words = [(_text(p["label"], 150, self.IVORY, 900, "serif"), 1040), (_text(p["name"], 58, (214, 226, 214), 900, "regular"), 1215)]
        if p.get("price"):
            price = p["price"]; words.append((_text(f"₪{price:.2f}" if price != int(price) else f"₪{int(price)}", 84, self.BRASS), 1300))
        out = []
        for lit in (False, True):
            im = bg.copy(); d = ImageDraw.Draw(im); x0 = (W - self.NW) // 2
            frame = arch.resize((self.NW + 24, self.NH + 12), Image.LANCZOS)
            im.paste(self.BRASS if lit else (120, 104, 66), (x0 - 12, y0 - 12), frame)
            im.paste(Image.fromarray(inside if lit else cv2.multiply(inside, (.27, .23, .19, 0))), (x0, y0), arch)
            d.rectangle((x0 - 56, y0 + self.NH, x0 + self.NW + 55, y0 + self.NH + 22), fill=self.BRASS if lit else (120, 104, 66))
            d.rectangle((x0 - 56, y0 + self.NH + 22, x0 + self.NW + 55, y0 + self.NH + 30), fill=(10, 34, 30))
            for t, ty in words:
                t = Image.fromarray(t)
                if not lit:
                    t.putalpha(t.getchannel("A").point(lambda v: v // 5))
                im.paste(t, ((W - t.width) // 2, ty), t)
            out.append(im)
        return out

    def _ending(self, im, y, title, logo_path):
        for spr, dy in ((_text(title, 140, self.IVORY, 940, "serif"), 245), (_logo(logo_path, 400), 515), (_text("Bake & Party", 118, self.BRASS, kind="serif"), 965),
                        (_text(ADDRESS, 60, self.IVORY, 900, "regular"), 1130), (_button(self.BRASS, (20, 46, 42)), 1270)):
            t = Image.fromarray(spr); im.paste(t, ((W - t.width) // 2, y + dy), t)

    def _camera(self, f):
        i = max(k for k, s in enumerate(self.starts) if k == 0 or f >= s - 12)
        if not i:
            return 0.0, 1.0, 0
        t = _in_out((f - self.starts[i] + 12) / 24); t = t * t * (3 - 2 * t) * .4 + t * .6
        return self.stops[i - 1] + (self.stops[i] - self.stops[i - 1]) * t, 1 + .035 * _clamp((f - self.starts[i] - 6) / 70), i

    def _power(self, i, f):
        """How bright niche i is: a small flicker, then on."""
        t = f - self.starts[i + 1] - 6
        if i == 0 and t < 0:
            return .72
        return 0.0 if t < 0 else .7 if t < 2 else .15 if t < 5 else _clamp(.6 + (t - 5) / 10)

    def frame(self, f):
        y, zoom, _ = self._camera(f); y0 = int(round(y)); c = self.unlit[y0:y0 + H].copy()
        for i, lit in enumerate(self.lit):
            p = self._power(i, f); top = self.stops[i + 1] + self.TOP - 60 - y0; a, b = max(0, top), min(H, top + lit.shape[0])
            if b <= a:
                continue
            if p > 0:
                c[a:b] = cv2.addWeighted(c[a:b], 1 - p, lit[a - top:b - top], p, 0) if p < 1 else lit[a - top:b - top]
            t = f - self.starts[i + 1] - 6; off = self.stops[i + 1] - y0; n = len(self.bulb_xy)
            if 26 < t < 52:              # light runs over the glass
                x0 = (W - self.NW) // 2; ga, gb = max(0, off + self.TOP), min(H, off + self.TOP + self.NH)
                keep = c[ga:gb].copy(); _put(c, self.glint, x0 - 300 + (self.NW + 600) * _in_out((t - 26) / 26), off + self.TOP + self.NH / 2)
                edge = np.abs(np.arange(W) - W / 2)[None, :]; rows = np.arange(ga, gb)[:, None] - off - self.TOP; r = self.NW / 2
                out = (edge > r) | ((rows < r) & (edge ** 2 + (rows - r) ** 2 > r * r))
                cv2.copyTo(keep, out.astype(np.uint8), c[ga:gb])
            for j, (bx, by) in enumerate(self.bulb_xy):
                yy = by + off
                if not -40 < yy < H + 40:
                    continue
                on = t > 2 + abs(j - n / 2) * -.5 + n * .25 or (i == 0 and t < 0)
                if on:
                    tw = .55 + .45 * (((j + f // 10) % 3) != 0); _put(c, self.glow, bx, yy, 1, opacity=tw)
                _put(c, self.bulb, bx, yy, 1, opacity=1 if on else .22)
        t = f - self.starts[-1]
        if t > -12:
            for j in range(28):          # a ring of bulbs around the logo
                a = j * math.tau / 28; bx, by = CX + 252 * math.cos(a), self.stops[-1] - y0 + 715 + 252 * math.sin(a)
                if -40 < by < H + 40:
                    if t > 6 + j * .6:
                        _put(c, self.glow, bx, by, 1, opacity=.55 + .45 * (((j + f // 10) % 3) != 0))
                    _put(c, self.bulb, bx, by, 1, opacity=1 if t > 6 + j * .6 else .22)
        for x, by, spr in self.bokeh:    # out-of-focus lights in front, moving faster than the wall
            yy = (by - y * 1.55 - f * .5) % 5200 - 300
            if yy < H + 200:
                _put(c, spr, x, yy)
        if zoom > 1:
            m = np.array([[zoom, 0, CX * (1 - zoom)], [0, zoom, 850 * (1 - zoom)]]); c = cv2.warpAffine(c, m, (W, H), flags=cv2.INTER_LINEAR)
        return c

    def sounds(self):
        pops = []
        for i, s in enumerate(self.starts[1:-1]):
            pops += [(s + 6, "click"), (s + 11, "click")] + ([(s + 34, "bell")] if self.priced[i] else [])
        return [s - 10 for s in self.starts[1:]], pops + [(self.starts[-1] + 6, "click")]


LOOKS = {"doily": _DoilyReel, "picnic": _PicnicReel, "window": _WindowReel}


def render_reel(spec, out_path, logo_path):
    import imageio_ffmpeg
    look = spec.get("look") if spec.get("look") in LOOKS else "doily"
    reel = LOOKS[look](spec, logo_path)
    with tempfile.TemporaryDirectory() as td:
        wav = os.path.join(td, "music.wav"); _music(wav, reel.total, *reel.sounds(), look, reel.beat)
        cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
               "-r", str(FPS), "-i", "-", "-i", wav, "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
               "-af", "loudnorm=I=-15:TP=-1.5:LRA=11", "-ar", "44100", "-c:v", "libx264", "-threads", "2", "-preset", "medium", "-crf", "20", "-maxrate", "7M", "-bufsize", "14M",
               "-profile:v", "high", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
               "-c:a", "aac", "-b:a", "160k", "-shortest", "-movflags", "+faststart", out_path]
        with open(os.path.join(td, "err.txt"), "w+b") as err:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=err)
            try:
                for f in range(reel.total):
                    p.stdin.write(reel.frame(f).tobytes())
                p.stdin.close()
            except BrokenPipeError:
                pass
            if p.wait() != 0:
                err.seek(0); print(f"[SOCIAL] ffmpeg (reel): {err.read()[-600:]!r}")
                raise social.SocialError("יצירת הסרטון נכשלה")
    return out_path


def cover(spec, logo_path):
    """The first frame as a JPEG file's bytes: the picture shown before the video plays."""
    import io
    look = spec.get("look") if spec.get("look") in LOOKS else "doily"
    buf = io.BytesIO(); Image.fromarray(LOOKS[look](spec, logo_path).frame(0)).save(buf, "JPEG", quality=90)
    return buf.getvalue()


if __name__ == "__main__":
    if hasattr(os, "nice"):
        os.nice(10)                      # customers on the site come first
    cv2.setNumThreads(2)
    with open(sys.argv[1], encoding="utf-8") as fh:
        _spec = json.load(fh)
    render_reel(_spec, sys.argv[2], sys.argv[3])
