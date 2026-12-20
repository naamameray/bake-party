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
        "colors": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["product_photo_index", "barcode", "name", "category_id", "second_category_id", "size_amount",
                 "size_unit", "units_per_package", "description", "confidence", "note", "needs_review", "colors"],
    "additionalProperties": False,
}

ANALYZE_PROMPT = """You add new products to the catalogue of Bake & Party, a family baking and party supply shop in Israel.
The shop owner's father photographed a new product on the shelf. You get the photos (numbered from 0) and the price.
One photo shows the product, another usually shows its barcode. Fill in the catalogue entry:

- product_photo_index: the number of the photo that best shows the whole product from the front (not the barcode close-up).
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
  based only on what is visible. No prices, no made-up claims about kashrut, allergens or origin.
- confidence: "high" when the product, size and category are clear; "medium" when partly unsure; "low" when you
  could not read the packaging well.
- note: a short Hebrew note for the shop owner when something should be checked (an unclear size, a category
  that could be either of two, a blurry photo), otherwise null.
- needs_review: true only when the product page would likely be wrong without a person checking: you are not
  sure what the product is, the name or size you wrote is a guess, or the photo doesn't show the product.
  A remark that is only about the category choice, or a barcode you could not read fully (leave it null), is a
  note, not a reason for review: false.
- colors: when the photos show the SAME consumable product in several colours that are each sold separately, so a
  customer would pick a colour (e.g. edible markers / food pens, food colouring gels or powders, sprinkles,
  chocolate melts, edible glitter, candles in several colours), list every colour you can see, in short Hebrew
  ("אדום", "כחול", "זהב"), one per item, no duplicates. Then the name should not include a single colour.
  Empty list for everything else: one colour only, a mixed-colour pack sold as one item, tools, trays, pans,
  moulds, cutters, plates, and sugar paste / fondant (it is sold by numbers and letters, handled separately)."""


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
        "reply": {"type": "string"},
    },
    "required": ["is_correction", "name", "category_id", "price", "size_amount", "size_unit",
                 "units_per_package", "description", "colors", "reply"],
    "additionalProperties": False,
}

CORRECTION_PROMPT = """You help the father of a shop owner add products to the shop's catalogue by chat.
A product was just added (details below). He wrote a message. If it asks to change something in that product,
set is_correction true and fill ONLY the fields that change (everything else null):
name, category_id (only an id from the list), price (in shekels), size_amount + size_unit (g / ml / none),
units_per_package, description, colors (the full new list of colours the customer chooses from; [] removes the
choice; null if he didn't talk about colours).
reply: one short, warm Hebrew sentence that says what you changed, or, if the message isn't a correction,
a short Hebrew answer that reminds him how to add a product (photo of the product, photo of the barcode, price)."""


def _client(api_key):
    import anthropic
    return anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()


def _call(content, schema, api_key, effort="medium", system=None):
    """One structured call. Raises RuntimeError with a Hebrew message on failure."""
    import anthropic
    client = _client(api_key)
    kwargs = dict(model=MODEL, max_tokens=6000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                  output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
                  messages=[{"role": "user", "content": content}])
    if system:
        kwargs["system"] = system
    try:
        msg = client.beta.messages.create(**kwargs)
    except anthropic.AuthenticationError:
        raise RuntimeError("מפתח ה-AI לא תקין (ANTHROPIC_API_KEY)")
    except anthropic.RateLimitError:
        raise RuntimeError("יותר מדי בקשות ל-AI כרגע. נסו שוב בעוד דקה.")
    except anthropic.APIStatusError as e:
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


def analyze(photos, price, hint, categories, examples, api_key=None):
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
        + "\nCategory list (id: name):\n" + cat_text
        + ("\n\nSome product names already in the shop (name — category), for the naming style:\n" + "\n".join(examples)
           if examples else "")
        + "\n\nFill in the catalogue entry.")})
    out = _call(content, ANALYZE_SCHEMA, api_key, system=ANALYZE_PROMPT)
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
    return out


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
