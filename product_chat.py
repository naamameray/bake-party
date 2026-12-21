"""The product chat's AI: turns a product photo, a barcode photo and a price into a catalogue entry.

Used by the "add products by chat" page (/add) and by WhatsApp. Claude looks at the photos and returns
a fixed JSON schema: which photo shows the product, the barcode digits, a shop-style Hebrew name,
the category (from the shop's own list), weight or volume, units in the package and a short description.
Nothing here touches the database: main.py saves the product and the photos.

A second call handles a correction written in words after a product was added ("זה 500 גרם",
"הקטגוריה היא סוכריות"): Claude returns only the fields to change.
"""
import json
import os
import threading

from invoice_ai import INVOICE_AI_MODEL, _image_block, _nullable

MODEL = os.environ.get("PRODUCT_CHAT_MODEL", INVOICE_AI_MODEL)

ANALYZE_SCHEMA = {
    "type": "object",
    "properties": {
        "product_photo_index": {"type": "integer"},
        "barcode": _nullable("string"),
        "name": {"type": "string"},
        "category_id": {"type": "integer"},
        "second_category_id": _nullable("integer"),
        "size_amount": _nullable("number"),
        "size_unit": {"type": "string", "enum": ["g", "ml", "none"]},
        "units_per_package": _nullable("integer"),
        "description": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "note": _nullable("string"),
        "needs_review": {"type": "boolean"},
        "only_size_missing": {"type": "boolean"},
        "colors": {"type": "array", "items": {"type": "string"}},
        "search_terms": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["product_photo_index", "barcode", "name", "category_id", "second_category_id", "size_amount",
                 "size_unit", "units_per_package", "description", "confidence", "note", "needs_review", "only_size_missing",
                 "colors", "search_terms"],
    "additionalProperties": False,
}

# Extra names for the site search, so a customer finds the product whatever word they use for it.
TERMS_RULES = """other words and names customers might type in the site search to find this product, which
  are NOT already in its name: other Hebrew names and everyday / slang words for it (e.g. "סוכריות צבעוניות" for
  sprinkles: "ספרינקלס", "סוכריות קישוט", "נונפרל"), the English name and the brand in English and in Hebrew letters,
  common misspellings (e.g. "פונדנט" / "פודנט", "שוקלד"), singular and plural, and what it is used for when people
  search by that ("לעוגת יום הולדת", "לקאפקייקס"). 6 to 12 short terms, one to three words each, in Hebrew mostly,
  no duplicates, nothing misleading (no other brands, flavours, colours or sizes than this product has).
  Include dietary words that are printed on the packaging, because people search by them ("ללא גלוטן", "פרווה",
  "טבעוני", "ללא סוכר"), and never one that isn't printed."""

ANALYZE_PROMPT = """You add new products to the catalogue of Bake & Party, a family baking and party supply shop in Israel.
The shop owner's father photographed a new product on the shelf. You get the photos (numbered from 0) and the price.
One photo shows the product, another usually shows its barcode. Fill in the catalogue entry:

- product_photo_index: the number of the photo that best shows the whole product the way a customer sees it on the
  shelf: from the front or side, with the product / its contents visible. Never the barcode close-up, and not a
  photo taken from above of a lid or a label sticker (with nutrition table / barcode) when another photo shows the
  product from the side. A lid / label photo only when it is the only photo of the product.
- barcode: the digits under the barcode if you can read every one of them, exactly as printed (keep leading zeros).
  null if not visible or any digit is unclear. Never guess digits.
- name: a short Hebrew name the way this shop names products: product type + brand/flavour/colour + size,
  using the words printed on the packaging. Follow the style of the example names below.
  Examples of the style: "שוקולד מריר 60% 1 ק\"ג", "בלון מספר 5 זהב 32 אינץ'", "סוכריות לקישוט פנינה לבנה 100 גרם".
- category_id: the id of the single best category from the list (only ids from the list).
- second_category_id: another category from the list only when the product clearly belongs to two (e.g. a
  holiday category), otherwise null.
- size_amount + size_unit: the net weight in grams ("g") or volume in ml ("ml") printed on the packaging
  (1 ק"ג -> 1000 g, 1.5 ליטר -> 1500 ml). size_unit "none" and size_amount null for items that have no
  weight (balloons, candles, plates, tools).
- units_per_package: how many pieces are in the package when it is printed or obvious (e.g. 12 candles,
  100 cupcake liners), otherwise null.
- description: one or two short, plain Hebrew sentences for the product page (what it is and what it is used for),
  based only on what is visible. No prices. Then, on a new line, every one of these that is PRINTED on the packaging
  in the photos, copied as printed, never guessed or inferred from the product type: kashrut and its certifier
  (e.g. "כשר בד\"ץ ..."), חלבי / פרווה / בשרי, ללא גלוטן, טבעוני, ללא סוכר / ללא תוספת סוכר, ללא חלב, ללא אגוזים,
  allergens ("מכיל: ...", "עלול להכיל: ..."), country of origin ("ארץ ייצור: ..."), storage and shelf life notes
  ("לשמור במקום קריר ויבש"). Write them as a short list joined with " · ". Leave out anything you can't read clearly.
  If none are printed or readable, add nothing (never write "לא כשר" or "מכיל גלוטן" because it isn't printed).
- confidence: "high" when the product, size and category are clear; "medium" when partly unsure; "low" when you
  could not read the packaging well.
- note: a short Hebrew note for the shop owner when something should be checked (an unclear size, a category
  that could be either of two, a blurry photo), otherwise null.
- needs_review: true only when the product page would likely be wrong without a person checking: you are not
  sure what the product is, the name or size you wrote is a guess, or the photo doesn't show the product.
  A remark that is only about the category choice, or a barcode you could not read fully (leave it null), is a
  note, not a reason for review: false.
- only_size_missing: true when the ONLY thing unclear is the net weight / volume / count (it is not printed or not
  readable), while what the product is, its name and its category are clear. false otherwise.
- When "Already in the shop with this barcode" is given, this barcode is shared by a series (colours, shapes, mixes
  of one line): the product in the photos is another one of that series. Name it from what the photos show (colour,
  shape, mix, inscription), in the same style as those names but different from all of them, and keep the series'
  brand and size when they look the same. A shared barcode alone is not a reason for review.
- When "Found on the web for this barcode" is given, it is how stores list this barcode: use its wording, brand and
  size for the name (in the shop's Hebrew style above), so customers who search for it find it. The photos always
  win: one barcode is sometimes shared by several products (colours, flavours, inscriptions, models), so take the
  colour, flavour, inscription and model from what the photo shows, and pick from "variants" only the one the photo
  matches. If the web result is a different product from the one in the photos, ignore it and say so in note.
- colors: when the photos show the SAME consumable product in several colours that are each sold separately, so a
  customer would pick a colour (e.g. edible markers / food pens, food colouring gels or powders, sprinkles,
  chocolate melts, edible glitter, candles in several colours), list every colour you can see, in short Hebrew
  ("אדום", "כחול", "זהב"), one per item, no duplicates. Then the name should not include a single colour.
  Empty list for everything else: one colour only, a mixed-colour pack sold as one item, tools, trays, pans,
  moulds, cutters, plates, and sugar paste / fondant (it is sold by numbers and letters, handled separately).
- search_terms: """ + TERMS_RULES


LOOKUP_PROMPT = """You look up a retail product by its barcode (EAN / UPC) for Bake & Party, a baking and party supply
shop in Israel, so it gets the name customers know and search for.
Search the web for the exact barcode digits (Israeli shops and Hebrew pages count too, e.g. "7290001234563").
Trust only a page that shows this exact barcode next to the product. If no page does, the product is not found.
Some barcodes are shared by several products (colours, flavours, inscriptions, models of one series). When pages show
different products for this barcode, list each of them in "variants" and don't pick one: the photo decides.
Answer with one JSON object and nothing else:
{"found": true or false, "name": "the product name as sellers list it, in Hebrew when Israeli sellers list it in Hebrew",
 "brand": "brand or null", "size": "net weight / volume / count as printed, or null",
 "variants": ["other product names listed for this same barcode"] or [],
 "source": "URL of a page showing this barcode, or null",
 "image": "URL of the product photo (or of its product page) on the MANUFACTURER's or the official Israeli
           IMPORTER's own website only, or null. Never a photo from a shop, marketplace or another seller",
 "image_source": "that website's domain, or null"}"""


CORRECTION_SCHEMA = {
    "type": "object",
    "properties": {
        "is_correction": {"type": "boolean"},
        "name": _nullable("string"),
        "category_id": _nullable("integer"),
        "price": _nullable("number"),
        "size_amount": _nullable("number"),
        "size_unit": {"anyOf": [{"type": "string", "enum": ["g", "ml", "none"]}, {"type": "null"}]},
        "units_per_package": _nullable("integer"),
        "description": _nullable("string"),
        "colors": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
        "barcode": _nullable("string"),
        "reply": {"type": "string"},
    },
    "required": ["is_correction", "name", "category_id", "price", "size_amount", "size_unit",
                 "units_per_package", "description", "colors", "barcode", "reply"],
    "additionalProperties": False,
}

CORRECTION_PROMPT = """You help the father of a shop owner add products to the shop's catalogue by chat.
A product was just added (details below). He wrote a message. If it asks to change something in that product,
set is_correction true and fill ONLY the fields that change (everything else null):
name (the full new name; when he gives only a word or two, e.g. a series, colour or flavour name the bot asked about,
"השם רובי" for a mix called Ruby, put it into the current name in the shop's style, e.g. "סוכריות לקישוט מיקס רובי
Decolicious 120 גרם", and replace the whole name only when he clearly writes a full product name), category_id (only an id from the list), price (in shekels), size_amount + size_unit (g / ml / none),
units_per_package, description, colors (the full new list of colours the customer chooses from; [] removes the
choice; null if he didn't talk about colours), barcode (the digits he wrote when he gives the right barcode, e.g.
"הברקוד 7290115254969" or just a long number).
reply: one short, warm Hebrew sentence that says what you changed, or, if the message isn't a correction,
a short Hebrew answer that reminds him how to add a product (photo of the product, photo of the barcode, price)."""


def _client(api_key):
    import anthropic
    return anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()


NO_CREDIT = "נגמר הקרדיט בחשבון ה-AI. המנהלת צריכה להטעין, ואז לשלוח שוב"

# What the AI calls of one product cost, so the real price per product can be seen (USD per million tokens,
# Claude Opus 5.5; web search $10 per 1,000). Override with PRODUCT_CHAT_PRICES="in,out,cache_read,cache_write".
_PRICES = [float(x) for x in os.environ.get("PRODUCT_CHAT_PRICES", "4,20,0.2,5").split(",")]
_track = threading.local()


def track_start():
    _track.usd = 0.0


def track_total():
    return round(getattr(_track, "usd", 0.0), 4)


def _add_usage(msg):
    u = getattr(msg, "usage", None)
    if u is None or not hasattr(_track, "usd"):
        return
    p_in, p_out, p_read, p_write = _PRICES
    g = lambda k: getattr(u, k, 0) or 0
    searches = getattr(getattr(u, "server_tool_use", None), "web_search_requests", 0) or 0
    _track.usd += (g("input_tokens") * p_in + g("output_tokens") * p_out + g("cache_read_input_tokens") * p_read
                   + g("cache_creation_input_tokens") * p_write) / 1e6 + searches * 0.01


def _call(content, schema, api_key, effort="medium", system=None):
    """One structured call. Raises RuntimeError with a Hebrew message on failure."""
    import anthropic
    client = _client(api_key)
    kwargs = dict(model=MODEL, max_tokens=16000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                  output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
                  messages=[{"role": "user", "content": content}])
    if system:
        kwargs["system"] = system
    try:
        msg = client.beta.messages.create(**kwargs)
        _add_usage(msg)
    except anthropic.AuthenticationError:
        raise RuntimeError("מפתח ה-AI לא תקין (ANTHROPIC_API_KEY)")
    except anthropic.RateLimitError:
        raise RuntimeError("יותר מדי בקשות ל-AI כרגע. נסו שוב בעוד דקה.")
    except anthropic.APIStatusError as e:
        print(f"[AI] {e.status_code}: {getattr(e, 'message', e)}")
        if "credit balance" in str(getattr(e, "message", "") or e).lower():
            raise RuntimeError(NO_CREDIT)
        raise RuntimeError(f"שגיאה בשירות ה-AI ({e.status_code}). נסו שוב.")
    except anthropic.APIConnectionError:
        raise RuntimeError("אין חיבור לשירות ה-AI. נסו שוב.")
    if msg.stop_reason == "refusal":
        raise RuntimeError("ה-AI לא הצליח לקרוא את התמונה")
    text = next((b.text for b in msg.content if getattr(b, "type", "") == "text"), "")
    try:
        return json.loads(text)
    except ValueError:
        raise RuntimeError("ה-AI החזיר תשובה לא תקינה. נסו שוב.")


def web_lookup(barcode, api_key=None):
    """What the web knows about this barcode: {"found", "name", "brand", "size", "source"}, or None when nothing
    reliable was found. Uses Claude's web search (a few searches per product)."""
    import anthropic, re
    client = _client(api_key)
    tools = [{"type": "web_search_20260318", "name": "web_search", "max_uses": 2}]
    messages = [{"role": "user", "content": f"Barcode: {barcode}"}]
    container = None
    msg = None
    for _ in range(4):               # the server may pause a long search turn; resume it as it is
        kwargs = dict(model=MODEL, max_tokens=4000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                      output_config={"effort": "low"}, system=LOOKUP_PROMPT, tools=tools, messages=messages)
        if container:
            kwargs["container"] = container
        try:
            msg = client.beta.messages.create(**kwargs)
            _add_usage(msg)
        except anthropic.APIError as e:
            print(f"[PRODUCT-CHAT] web lookup failed: {e}")
            return None
        if getattr(msg, "container", None):
            container = msg.container.id
        if msg.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": msg.content})
    if not msg or msg.stop_reason in ("pause_turn", "refusal"):
        return None
    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    m = re.search(r"\{.*\}", text, re.S)
    try:
        out = json.loads(m.group(0)) if m else None
    except ValueError:
        out = None
    if not isinstance(out, dict) or not out.get("found") or not str(out.get("name") or "").strip():
        return None
    res = {k: (str(out.get(k)).strip()[:300] if out.get(k) else None) for k in ("name", "brand", "size", "source")}
    img = str(out.get("image") or "").strip()
    res["image"] = img[:500] if re.match(r"https?://", img) else None
    res["image_source"] = str(out.get("image_source") or "").strip()[:120] or None
    v = out.get("variants")
    res["variants"] = [str(x).strip()[:200] for x in v if str(x or "").strip()][:10] if isinstance(v, list) else []
    return res


def analyze(photos, price, hint, categories, examples, api_key=None, web=None, siblings=None):
    """photos: [bytes]; price: float; hint: free text he wrote (may be empty);
    categories: [(id, "parent > name")]; examples: ["name — category", ...] products already in the shop.
    Returns the dict of ANALYZE_SCHEMA, with category ids checked against the list."""
    cat_text = "\n".join(f"{cid}: {name}" for cid, name in categories)
    content = []
    for i, data in enumerate(photos):
        content.append({"type": "text", "text": f"Photo {i}:"})
        content.append(_image_block(data))
    content.append({"type": "text", "text": (
        f"Price on the site: {price} ₪\n"
        + (f"He also wrote: {hint}\n" if hint else "")
        + ("Found on the web for this barcode: " + json.dumps(web, ensure_ascii=False) + "\n" if web else "")
        + ("Already in the shop with this barcode: " + json.dumps(siblings, ensure_ascii=False) + "\n" if siblings else "")
        + ("\nSome product names already in the shop (name — category), for the naming style:\n" + "\n".join(examples)
           if examples else "")
        + "\n\nFill in the catalogue entry.")})
    # The instructions and the category list are the same for every product: cached, so they cost a tenth
    system = [{"type": "text", "text": ANALYZE_PROMPT + "\n\nCategory list (id: name):\n" + cat_text,
               "cache_control": {"type": "ephemeral"}}]
    out = _call(content, ANALYZE_SCHEMA, api_key, system=system)
    valid = {cid for cid, _ in categories}
    if out.get("category_id") not in valid:
        out["category_id"] = None
    if out.get("second_category_id") not in valid or out.get("second_category_id") == out.get("category_id"):
        out["second_category_id"] = None
    idx = out.get("product_photo_index")
    if not isinstance(idx, int) or not 0 <= idx < len(photos):
        out["product_photo_index"] = 0
    bc = "".join(ch for ch in str(out.get("barcode") or "") if ch.isdigit())
    out["barcode"] = bc if 8 <= len(bc) <= 14 else None
    if not isinstance(out.get("colors"), list):
        out["colors"] = []
    if not isinstance(out.get("search_terms"), list):
        out["search_terms"] = []
    return out


DISTINCT_SCHEMA = {
    "type": "object",
    "properties": {"same_product": {"type": "boolean"}, "name": {"type": "string"}},
    "required": ["same_product", "name"],
    "additionalProperties": False,
}

DISTINCT_PROMPT = """You name products for Bake & Party, a baking and party supply shop in Israel. A new product got a name
that another product in the shop already has. Customers must be able to tell them apart by the name alone.
You get the new product's photos, its name, and the other product (its name, and its photo when there is one).
- same_product: true only when the photos clearly show the very same item (same colours, flavour, shape, size).
- name: when they differ, the new product's name with what makes it different, as the photo shows it (colour,
  flavour, shape, inscription, model), in the shop's Hebrew style: product type + what differs + brand + size.
  Keep everything else of the name. When same_product is true, return the name unchanged."""


def distinct_name(photos, name, other_name, other_photo=None, api_key=None):
    """{"same_product", "name"}: a name that tells this product apart from the other one with the same name."""
    content = []
    for i, data in enumerate(photos):
        content.append({"type": "text", "text": f"New product, photo {i}:"})
        content.append(_image_block(data))
    if other_photo:
        content.append({"type": "text", "text": "The other product's photo:"})
        content.append(_image_block(other_photo))
    content.append({"type": "text", "text": f"New product's name: {name}\nThe other product's name: {other_name}"})
    return _call(content, DISTINCT_SCHEMA, api_key, effort="low", system=DISTINCT_PROMPT)


EXTRA_SCHEMA = {
    "type": "object",
    "properties": {"same_product": {"type": "boolean"}, "details": {"type": "string"},
                   "search_terms": {"type": "array", "items": {"type": "string"}}},
    "required": ["same_product", "details", "search_terms"],
    "additionalProperties": False,
}

EXTRA_PROMPT = """A product was just added to the catalogue of Bake & Party (a baking and party supply shop in Israel)
from its photos, and then one more photo came, usually the back or side of the same package (ingredients,
kashrut, nutrition) or another angle. You get the product as it was saved, its main photo, and the new photo.
- same_product: true when the new photo shows the same product or its packaging (another side, a close-up).
  false when it clearly shows a different product (then it will be added as a new one).
- details: what is PRINTED on the packaging in the new photo and is not in the description yet, copied as printed,
  never guessed: kashrut and its certifier, חלבי / פרווה / בשרי, ללא גלוטן, טבעוני, ללא סוכר, allergens
  ("מכיל: ...", "עלול להכיל: ..."), country of origin ("ארץ ייצור: ..."), storage notes. Short Hebrew items
  joined with " · ". Empty string when there is nothing new or nothing readable. Not the ingredients list itself.
- search_terms: dietary words from details that people search by ("ללא גלוטן", "פרווה"), else []."""


def extra_photo(product, main_photo, new_photo, api_key=None):
    """{"same_product", "details", "search_terms"} for a photo that came right after the product was added."""
    content = []
    if main_photo:
        content += [{"type": "text", "text": "The product's main photo:"}, _image_block(main_photo)]
    content += [{"type": "text", "text": "The new photo:"}, _image_block(new_photo),
                {"type": "text", "text": "The product as saved:\n" + json.dumps(product, ensure_ascii=False)}]
    return _call(content, EXTRA_SCHEMA, api_key, effort="low", system=EXTRA_PROMPT)


TERMS_SCHEMA = {
    "type": "object",
    "properties": {"products": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "search_terms": {"type": "array", "items": {"type": "string"}}},
        "required": ["id", "search_terms"], "additionalProperties": False}}},
    "required": ["products"],
    "additionalProperties": False,
}

TERMS_PROMPT = """You help customers of Bake & Party, a baking and party supply shop in Israel, find products in the
site search. For every product you get (id, name, category, description), give search_terms: """ + TERMS_RULES + """
Work only from the product's own details; when you are not sure what a product is, give fewer terms."""


def search_terms_batch(products, api_key=None):
    """products: [{"id", "name", "category", "notes"}] (up to ~40). Returns {id: [terms]}, only for ids that were sent."""
    content = [{"type": "text", "text": json.dumps(products, ensure_ascii=False)}]
    out = _call(content, TERMS_SCHEMA, api_key, effort="low", system=TERMS_PROMPT)
    ids = {p["id"] for p in products}
    return {r["id"]: r.get("search_terms") or [] for r in out.get("products") or []
            if isinstance(r, dict) and r.get("id") in ids}


def correction(product, text, categories, api_key=None):
    """product: the product just added (dict); text: what he wrote. Returns the dict of CORRECTION_SCHEMA."""
    cat_text = "\n".join(f"{cid}: {name}" for cid, name in categories)
    content = [{"type": "text", "text": (
        "The product that was just added:\n" + json.dumps(product, ensure_ascii=False)
        + "\n\nCategory list (id: name):\n" + cat_text
        + "\n\nHis message:\n" + text)}]
    out = _call(content, CORRECTION_SCHEMA, api_key, effort="low", system=CORRECTION_PROMPT)
    if out.get("category_id") not in {cid for cid, _ in categories}:
        out["category_id"] = None
    return out


PICK_SCHEMA = {
    "type": "object",
    "properties": {"number": {"type": "integer"}},
    "required": ["number"],
    "additionalProperties": False,
}

PICK_PROMPT = """The father of a shop owner adds products to the shop by chat, one after another. He just wrote a message
that corrects or completes one of the products he added recently (or answers a question the bot asked about one).
You get his message and the products, numbered. Answer the number of the product the message is about, judging by
what it says (a product type, a size, a count, a colour, a name). Answer 0 when it could be about more than one of
them or you can't tell: then he will be asked."""


def pick_product(text, products, api_key=None):
    """products: [{"name", "description", "size", "asked"}] (most recent first). Returns 1-based index or 0."""
    lines = []
    for i, p in enumerate(products, 1):
        lines.append(f"{i}. {p.get('name')}" + (f" — {p['size']}" if p.get("size") else "")
                     + (f" — {str(p.get('description') or '')[:160]}" if p.get("description") else "")
                     + (f" (the bot asked him: {p['asked'][:200]})" if p.get("asked") else ""))
    content = [{"type": "text", "text": "His message: " + text + "\n\nProducts:\n" + "\n".join(lines)}]
    out = _call(content, PICK_SCHEMA, api_key, effort="low", system=PICK_PROMPT)
    n = out.get("number")
    return n if isinstance(n, int) and 0 <= n <= len(products) else 0
