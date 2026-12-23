"""Product photo studio: turns a phone photo into a clean catalogue image.

Steps: fix the phone's rotation (EXIF), cut the product out of its background,
straighten boxes that were photographed at a slight angle, crop to the product,
center it on a white background with even margins, and gently even out the light.

Two outputs:
  - square (1200x1200) for the site
  - 16:9 (1280x720) for Wolt, which asks for a white background in that ratio
"""
import base64
import io
import json
import os
import threading

from PIL import Image, ImageOps, ImageFilter, ImageDraw

_session = None
_session_lock = threading.Lock()
MODEL = "isnet-general-use"


def available():
    try:
        import rembg  # noqa: F401
        return True
    except Exception:
        return False


def _get_session():
    """The cut-out model is loaded once (the first call downloads it, ~180MB)."""
    global _session
    with _session_lock:
        if _session is None:
            from rembg import new_session
            _session = new_session(MODEL)
        return _session


def preload():
    """Load the model in the background at startup, so the first photo isn't slow."""
    if available():
        threading.Thread(target=lambda: _safe(_get_session), daemon=True).start()


def _safe(fn):
    try:
        fn()
    except Exception as e:
        print(f"[PHOTO] model preload failed: {e}")


def _cutout(img):
    """RGBA image with the background made transparent."""
    from rembg import remove
    return remove(img, session=_get_session(), post_process_mask=True)


def _straighten(rgba):
    """Rotate a box-like product that was photographed a little crooked.
    Only small angles (up to 15 degrees) and only clearly rectangular shapes, so a round
    cake tin or a bag is never rotated by mistake."""
    try:
        import numpy as np
        import cv2
    except Exception:
        return rgba
    alpha = np.array(rgba.split()[-1])
    mask = (alpha > 128).astype("uint8")
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return rgba
    c = max(contours, key=cv2.contourArea)
    area = cv2.contourArea(c)
    (cx, cy), (w, h), angle = cv2.minAreaRect(c)
    if w * h == 0 or area / (w * h) < 0.88:      # not rectangular enough
        return rgba
    # minAreaRect angle: bring it into (-45, 45]
    if angle > 45:
        angle -= 90
    elif angle < -45:
        angle += 90
    if abs(angle) < 1 or abs(angle) > 15:
        return rgba
    return rgba.rotate(angle, resample=Image.BICUBIC, expand=True)


def _clean_mask(rgb, alpha):
    """Fixes the two usual cut-out mistakes, so the product itself is never changed:
      - holes punched inside the product (a white label or a shiny spot taken for background)
        are filled back in, unless the hole really shows the background (a baking ring, a cookie cutter);
      - stray bits of the background (another object, a corner of the table) are dropped."""
    try:
        import numpy as np
        import cv2
    except Exception:
        return alpha
    a = np.array(alpha)
    solid = (a > 128).astype("uint8")
    n, labels, stats, _ = cv2.connectedComponentsWithStats(solid, 8)
    if n <= 1:
        return alpha
    areas = stats[1:, cv2.CC_STAT_AREA]
    biggest = areas.max()
    keep = np.isin(labels, [i + 1 for i, ar in enumerate(areas) if ar >= biggest * 0.2])
    # Holes = transparent areas that can't be reached from the image border
    h, w = keep.shape
    flood = (~keep).astype("uint8")
    ff = np.zeros((h + 2, w + 2), "uint8")
    for x, y in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
        if flood[y, x]:
            cv2.floodFill(flood, ff, (x, y), 2)
    holes = flood == 1
    if holes.any():
        img = np.asarray(rgb).astype("float32")
        outside = (flood == 2)
        bg = np.median(img[outside], axis=0) if outside.sum() > 100 else None
        nh, hl = cv2.connectedComponents(holes.astype("uint8"), 8)
        for i in range(1, nh):
            region = hl == i
            if bg is not None and region.sum() > 400:
                # A hole that looks just like the background around the product is a real hole
                if np.abs(np.median(img[region], axis=0) - bg).max() < 22:
                    continue
            keep |= region
    soft = np.where(keep, a, 0)
    # Inside the product, fully opaque; the edge keeps the model's soft border
    inner = cv2.erode(keep.astype("uint8"), np.ones((5, 5), "uint8")).astype(bool)
    soft[inner] = 255
    return Image.fromarray(soft.astype("uint8"))


def _even_light(rgb, mask):
    """Brightens a dim photo without changing colours: one gain for all three channels,
    chosen so the brightest part of the product (measured on the product only) lands
    near white. Capped, so a bright photo is left alone and a dark one isn't blown out."""
    import numpy as np
    arr = np.asarray(rgb).astype("float32")
    sel = np.asarray(mask) > 0
    if sel.sum() < 100:
        return rgb
    lum = (0.299 * arr[..., 0] + 0.587 * arr[..., 1] + 0.114 * arr[..., 2])[sel]
    gain = min(1.25, max(1.0, 245.0 / max(float(np.percentile(lum, 99)), 1.0)))
    out = Image.fromarray(np.clip(arr * gain, 0, 255).astype("uint8"))
    return out.filter(ImageFilter.UnsharpMask(radius=1.2, percent=50, threshold=3))


def _place(product, size, fill=0.84):
    """Center the product on a white canvas, scaled to fill most of it, with a soft shadow
    under it so it stands on the page instead of floating."""
    W, H = size
    pw, ph = product.size
    scale = min(W * fill / pw, H * fill / ph)
    new = product.resize((max(1, int(pw * scale)), max(1, int(ph * scale))), Image.LANCZOS)
    x, y = (W - new.width) // 2, (H - new.height) // 2
    canvas = Image.new("RGB", size, (255, 255, 255))
    shadow = Image.new("L", size, 0)
    sh_w, sh_h = int(new.width * 0.9), max(8, int(new.height * 0.05))
    sx, sy = (W - sh_w) // 2, min(H - sh_h - 2, y + new.height - sh_h // 2)
    ImageDraw.Draw(shadow).ellipse([sx, sy, sx + sh_w, sy + sh_h], fill=70)
    shadow = shadow.filter(ImageFilter.GaussianBlur(max(4, sh_h * 0.6)))
    canvas.paste((60, 60, 60), (0, 0), shadow)
    canvas.paste(new, (x, y), new)
    return canvas


def process(data: bytes):
    """Returns {"square": jpeg_bytes, "wide": jpeg_bytes}. Raises on an unreadable image."""
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img).convert("RGB")
    img.thumbnail((2000, 2000))                    # phone photos are huge; this is plenty
    cut = _cutout(img).convert("RGBA")
    rgba = img.convert("RGBA")                     # the product's own pixels, untouched
    rgba.putalpha(_clean_mask(img, cut.split()[-1]))
    rgba = _straighten(rgba)
    box = rgba.split()[-1].point(lambda a: 255 if a > 20 else 0).getbbox()
    if not box:
        raise ValueError("לא זוהה מוצר בתמונה")
    rgba = rgba.crop(box)
    alpha = rgba.split()[-1]
    rgb = _even_light(rgba.convert("RGB"), alpha.point(lambda a: 255 if a > 128 else 0))
    product = rgb.convert("RGBA")
    product.putalpha(alpha)

    out = {}
    for key, size in (("square", (1200, 1200)), ("wide", (1280, 720))):
        buf = io.BytesIO()
        _place(product, size).save(buf, "JPEG", quality=92, optimize=True, progressive=True, subsampling=0)
        out[key] = buf.getvalue()
    return out


# --- AI studio (Gemini image model, "Nano Banana") ---
# For photos the local clean-up can't fix: a price sticker on the label, a clear bottle, bad light.
# The model redraws the whole photo, so it can misspell the packaging (mostly Hebrew). Every result is
# therefore compared with the phone photo (_check_text); a misspelled one is made once more, told what was
# wrong. If a mistake is left, the better picture is used and the owner is told to look at it.
# About $0.06 a photo with the check (Dec 2026), and about double when a second try is needed.
IMAGE_MODEL = os.environ.get("PRODUCT_IMAGE_MODEL") or "gemini-nano-banana-3"
CHECK_MODEL = os.environ.get("PRODUCT_IMAGE_CHECK_MODEL") or "gemini-3.8-flash"

AI_PROMPT = """Turn this phone photo into a professional e-commerce product photo for an online store.
Rules:
- Keep the product EXACTLY as it is: same shape, proportions, colors, materials, lid or cap, logos and every printed word, letter by letter (including Hebrew text). Do not redraw, translate, invent, add or remove any text or design on the packaging.
- Many products have no price sticker at all. Only IF the photo shows a store price sticker, price tag or a handwritten price, remove it and restore the packaging underneath naturally, continuing its existing design. If there is none, do not remove or change anything on the product.
- An expiry-date or batch-number stamp printed at packing (like "30.07.28") may be removed the same way.
- The photo may be taken on a store shelf with other products around: keep only the main product (the one in front, in the middle) and remove everything else, including hands and fingers.
- If the product was photographed lying on its side or upside down, turn it so its main text reads the right way up.
- Pure white background (#FFFFFF). Product upright and straight, seen from the front, centered, filling about 80% of the frame.
- Soft even studio lighting, sharp focus, true colors, a subtle soft shadow under the product. A transparent bottle or jar stays transparent and clean, with the white background seen through it.
- Only this one product. No added props, text, watermark or frame."""


CHECK_PROMPT = """Image 1 is a phone photo of a product. Image 2 is a cleaned-up copy of it for an online store.
The copy was redrawn by an AI that often misspells the printed text, mostly in Hebrew: a letter swapped for a similar
one (מ/א, ז/ל, ס/ם, ה/ח, כ/ב, פ/נ), a letter missing or added, or letters that are not real letters.
Go over every line of text printed on the product that is clearly readable in image 1. For each one write:
- original: the line as printed in image 1.
- copy: the same line as it really appears in image 2, letter by letter. Copy the mistakes. Never correct a word to
  what it should say. Write □ for a shape that is not a real letter. Empty string if the line is gone.
Skip: text too small or blurry to read in image 1, a line that is partly cut off by the edge of image 1 or hidden by
glare, a fold, a hand or a sticker (the copy may complete it), digits under a barcode, price stickers, handwritten prices, and
expiry-date or batch stamps (those are removed on purpose), and anything that is not on the main product.
same_product: false only if a customer would think it is a different product: another kind of item, clearly another
colour or design, or a main part missing. True when only small things differ: how loose items lie in a bag (balloons,
ribbons, sprinkles), folds, reflections, lighting, rotation, or a part outside the photo that was completed."""

CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "lines": {"type": "array", "items": {
            "type": "object",
            "properties": {"original": {"type": "string"}, "copy": {"type": "string"}},
            "required": ["original", "copy"]}},
        "same_product": {"type": "boolean"},
    },
    "required": ["lines", "same_product"],
}


CHANGED = "the product itself looked different"


def _letters(text):
    """Only the letters and digits, so spacing and punctuation don't count as a difference.
    □ marks a shape that isn't a letter."""
    return "".join(ch for ch in text.lower() if ch.isalnum() or ch == "□")


def _text_errors(result):
    """What is wrong in the copy, from the check's answer: a list of short descriptions, empty when it's fine."""
    errors = [f"{ln['original']} -> {ln['copy']}" for ln in result.get("lines") or []
              if "□" not in ln["original"] and _letters(ln["original"])       # unreadable in the photo: can't compare
              and _letters(ln["original"]) != _letters(ln["copy"])]
    if result.get("same_product") is False:
        errors.append(CHANGED)
    return errors


def _jpeg(img, quality=92):
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def _image_part(data):
    return {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(data).decode()}}


def _check_text(original, copy):
    """Compares the packaging text of the two JPEGs. Returns the list of mistakes in the copy."""
    import social
    body = {"contents": [{"parts": [{"text": CHECK_PROMPT}, _image_part(original), _image_part(copy)]}],
            "generationConfig": {"responseMimeType": "application/json", "responseJsonSchema": CHECK_SCHEMA,
                                 "thinkingConfig": {"thinkingLevel": "LOW"}}}
    r = social._gem("POST", f"models/{CHECK_MODEL}:generateContent", body, timeout=90)
    parts = ((r.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
    return _text_errors(json.loads("".join(p.get("text") or "" for p in parts if not p.get("thought"))))


def _clean_background(im):
    """Makes the background pure white and returns (image, product box). The background fades to white
    gradually, so the soft shadow under the product keeps a smooth edge instead of a torn one."""
    import numpy as np
    import cv2
    arr = np.asarray(im.convert("RGB")).astype("float32")
    border = np.concatenate([arr[:4].reshape(-1, 3), arr[-4:].reshape(-1, 3),
                             arr[:, :4].reshape(-1, 3), arr[:, -4:].reshape(-1, 3)])
    level = np.median(border, axis=0)
    if level.min() >= 225:                           # a slightly grey "white" background
        arr = np.minimum(arr * (255.0 / level), 255)
    low = arr.min(axis=2)
    _, labels = cv2.connectedComponents((low >= 225).astype("uint8"), connectivity=4)
    edge = set(np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]]))) - {0}
    bg = np.isin(labels, list(edge))
    keep = np.clip((250.0 - low) / 25.0, 0, 1)[..., None]      # 250 and up: white. 225: unchanged
    arr = np.where(bg[..., None], 255 - (255 - arr) * keep, arr)
    # The product: everything that isn't background, without specks
    n, _, stats, _ = cv2.connectedComponentsWithStats((~bg).astype("uint8"), connectivity=8)
    big = [s for s in stats[1:] if s[cv2.CC_STAT_AREA] >= bg.size * 0.0005]
    box = None
    if big:
        box = (int(min(s[0] for s in big)), int(min(s[1] for s in big)),
               int(max(s[0] + s[2] for s in big)), int(max(s[1] + s[3] for s in big)))
    return Image.fromarray(arr.round().astype("uint8")), box


def _place_on_white(im, box, size, fill=0.86):
    """The whole picture (with its shadow) on a white canvas, scaled and centered by the product's box."""
    W, H = size
    x0, y0, x1, y1 = box or (0, 0, im.width, im.height)
    s = min(W * fill / (x1 - x0), H * fill / (y1 - y0))
    new = im.resize((max(1, round(im.width * s)), max(1, round(im.height * s))), Image.LANCZOS)
    canvas = Image.new("RGB", size, (255, 255, 255))
    canvas.paste(new, (round(W / 2 - (x0 + x1) / 2 * s), round(H / 2 - (y0 + y1) / 2 * s)))
    return canvas


def _ai_image(photo, mistakes=None):
    """One picture from the AI studio (PIL image). mistakes: what was wrong in the previous try.
    Raises social.SocialError with a Hebrew message."""
    import social
    prompt = AI_PROMPT
    if mistakes:
        prompt += ("\n\nA previous try got these wrong (as printed -> what was drawn). Copy them exactly from the photo:\n"
                   + "\n".join(f"- {m}" for m in mistakes[:12]))

    def ask(model, config):
        return social._gem("POST", f"models/{model}:generateContent", {
            "contents": [{"parts": [{"text": prompt}, _image_part(photo)]}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"], "imageConfig": config}}, timeout=240)

    try:
        r = ask(IMAGE_MODEL, {"aspectRatio": "1:1", "imageSize": "2K"})
    except social.SocialError as e:
        if "(404)" not in str(e):
            raise
        model, _ = social.pick_models()              # the model was retired: the newest one this key has
        if not model:
            raise social.SocialError("לחשבון של גוגל AI אין מודל ליצירת תמונות")
        print(f"[PHOTO] {IMAGE_MODEL} is not available, using {model}")
        r = ask(model, {"aspectRatio": "1:1"})
    inline = None
    for c in r.get("candidates") or []:
        for part in (c.get("content") or {}).get("parts") or []:
            if not part.get("thought"):              # a thinking model may also return its drafts
                inline = part.get("inlineData") or part.get("inline_data") or inline
    if not inline or not inline.get("data"):
        raise social.SocialError("גוגל AI לא החזיר תמונה. אפשר לנסות שוב, או לצלם מקרוב באור טוב.")
    return Image.open(io.BytesIO(base64.b64decode(inline["data"]))).convert("RGB")


def ai_process(data: bytes):
    """Same outputs as process(), made by the AI studio and checked against the photo. When the second try still
    has a wrong word, the better of the two is used and "errors" lists what is wrong, for a person to look at.
    Raises social.SocialError with a Hebrew message when the AI studio itself doesn't work."""
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    img.thumbnail((2048, 2048))
    photo = _jpeg(img)
    best, errors = None, None
    for attempt in (1, 2):
        made = _ai_image(photo, errors)              # the service is down (e.g. no credit): the caller tries again later
        try:
            errors = _check_text(photo, _jpeg(made))
        except Exception as e:                       # the check is down: better an unchecked photo than none
            if "(402)" in str(e):                    # out of credit: made again and checked once there is credit
                raise
            print(f"[PHOTO] text check failed, photo not checked: {e}")
            errors = []
        if CHANGED not in errors and (best is None or len(errors) < len(best[1])):
            best = (made, errors)
        if not errors:
            break
        print(f"[PHOTO] AI photo {attempt} has mistakes: {' | '.join(errors)[:300]}")
    if best is None:                                 # both show a different product: the real photo
        return {**_real_photo(img), "errors": errors}
    made, box = _clean_background(best[0])
    out = {key: _final_jpeg(_place_on_white(made, box, size))
           for key, size in (("square", (1200, 1200)), ("wide", (1280, 720)))}
    return {**out, "errors": best[1]} if best[1] else out


def _final_jpeg(img):
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92, optimize=True, progressive=True, subsampling=0)
    return buf.getvalue()


def _real_photo(img):
    """The phone photo itself, whole, on white. Not the local cut-out: it tears pieces out of patterned boxes
    and clear packaging."""
    return {key: _final_jpeg(_place_on_white(img, None, size, fill=1.0))
            for key, size in (("square", (1200, 1200)), ("wide", (1280, 720)))}
