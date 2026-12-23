"""Product Reels made in code: 1080x1920 animation from the shop's own product photos, with music made here too.

No video service is called, so a Reel costs nothing but about a minute of the server's CPU.
render_reel(spec, out_path, logo_path) takes:
  {"hook": ["line", "line"], "end_title": "...",
   "products": [{"photo": path (or a list of up to 3 for "banner"), "label": "short big title", "name": "product name", "price": 19.9 or None,
                 "motion": one of MOTIONS, "color": one of COLORS}]}      # 3-5 products
Every cut lands on the music's beat, so scene lengths are whole beats.
"""
import math
import os
import random
import subprocess
import tempfile
import wave

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageOps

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

def _text(text, size, fill, max_w=940, bold=True):
    """One line of Hebrew as an RGBA sprite, made smaller when it is wider than max_w."""
    d = ImageDraw.Draw(Image.new("L", (8, 8)))
    while social._text_w(d, text, social._font(bold, size)) > max_w and size > 30:
        size -= 2
    font = social._font(bold, size)
    w = social._text_w(d, text, font) + 24
    im = Image.new("RGBA", (w, int(size * 1.4)), (*fill, 0))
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
        self.name = _text(p["name"], 62, fg, 900, bold=False)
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
        self.addr = _text("יוני נתניהו 25, גבעת שמואל", 56, fg, bold=False)
        cta = _text("מזמינים באתר ואוספים מהחנות", 54, tag_fg, 760)
        btn = Image.new("RGBA", (880 * 2, 124 * 2), (*tag, 0))
        ImageDraw.Draw(btn).rounded_rectangle((0, 0, 880 * 2 - 1, 124 * 2 - 1), 124, fill=(*tag, 255))
        btn = btn.resize((880, 124), Image.LANCZOS); t = Image.fromarray(cta)
        btn.alpha_composite(t, ((880 - t.width) // 2, (124 - t.height) // 2 - 2)); self.cta = np.array(btn)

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

def _music(path, total, cuts, pops):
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
    chords = [(48, (60, 64, 67)), (43, (59, 62, 67)), (45, (60, 64, 69)), (41, (60, 65, 69))]
    tune = [79, None, 76, 79, None, 81, 79, None, 74, None, 71, 74, None, 76, 74, None,
            76, None, 72, 76, None, 79, 76, None, 77, None, 72, 77, 76, 74, 72, None]
    beat = BEAT / FPS; beats = int(total / BEAT); last = beats - 2
    for b in range(beats):
        at = b * beat; root, ch = chords[(b // 4) % 4]
        if b == last:
            root, ch = 48, (60, 64, 67, 72)
            for k, m in enumerate(ch):
                add(tone(note(m), 1.6, 2.6, pluck), at + k * .025, .17, (k - 1.5) * .2)
            add(tone(note(36), 1.4, 2.5, pluck), at, .3); break
        t = np.arange(int(.2 * sr)) / sr
        add(np.sin(math.tau * (48 * t + 9 * (1 - np.exp(-t * 32)) / 3)) * np.exp(-t * 17), at, .55)
        if b % 2:
            add(noise(.13, 34, 3), at, .32); add(noise(.09, 45), at + .011, .10)
        add(noise(.05, 90), at + beat / 2, .10, .3); add(noise(.03, 130), at + beat / 4, .05, -.3); add(noise(.03, 130), at + beat * .75, .05, -.3)
        add(tone(note(root + (7 if b % 4 == 3 else 0)), .42, 5, [(1, 1), (2, .35), (3, .1)]), at, .30)
        for k, m in enumerate(ch):
            add(tone(note(m), .3, 11, pluck), at + beat / 2 + k * .007, .085, (k - 1) * .35)
        for h in range(2):
            m = tune[(b * 2 + h) % 32]
            if m:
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
        else:                            # price: a small bell
            add(tone(note(88), .7, 7, [(1, 1), (2.76, .4)]), f / FPS, .11); add(tone(note(95), .7, 7, [(1, 1), (2.76, .3)]), f / FPS + .06, .09)
    n = int(total / FPS * sr); mix = np.stack([L[:n], R[:n]], 1); mix[-int(.25 * sr):] *= np.linspace(1, 0, int(.25 * sr))[:, None]
    mix = np.tanh(mix * 1.15); mix *= .84 / np.abs(mix).max()
    with wave.open(path, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(sr); w.writeframes((mix * 32767).astype("<i2").tobytes())


# ---------------------------------------------------------------- the film

class Reel:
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


def render_reel(spec, out_path, logo_path):
    import imageio_ffmpeg
    reel = Reel(spec, logo_path)
    with tempfile.TemporaryDirectory() as td:
        wav = os.path.join(td, "music.wav"); _music(wav, reel.total, *reel.sounds())
        cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
               "-r", str(FPS), "-i", "-", "-i", wav, "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
               "-af", "loudnorm=I=-15:TP=-1.5:LRA=11", "-ar", "44100", "-c:v", "libx264", "-preset", "medium", "-crf", "19",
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
