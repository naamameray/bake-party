"""Catalog check ("🩺 בדיקת קטלוג"): goes over every product on the site and every item on Wolt and lists
what looks wrong, the way the owner checks it by hand: duplicates and look-alikes, wrong or missing
weights and units, prices, photos, categories, barcodes, and differences between the site and Wolt.

Pure functions only (no database, no network), so it can be tested on its own. main.py loads the data,
runs run_audit() and keeps the report.

Each finding ("issue") is a dict:
    key       stable id, so a finding the owner marked "not a problem" stays hidden on the next runs
    check     which check found it (see CHECKS)
    level     "fault" (תקלה, fix it), "check" (לבדוק), "info" (לידיעה)
    title     one line in Hebrew
    fix       what to do, in Hebrew
    items     the products / Wolt items involved: {"pid", "wolt_id", "name", "price", "where", "extra"}
"""
import re
import difflib
from collections import defaultdict

# --- Name helpers (also used by main.py for the Wolt export) -------------------------------------------

def name_key(n):
    """Names compared loosely: no emojis, punctuation or extra spaces."""
    return " ".join(re.sub(r"[^\w\s]", " ", str(n or "")).lower().split())

def size_from_name(name):
    """Weight in grams and volume in ml written in a product name ("500 גרם", "1 ק\"ג", "250 מ\"ל", "1.5 ליטר")."""
    t = str(name or "").replace("״", '"').replace("׳", "'")
    num = r"(\d+(?:[.,]\d+)?)\s*"
    def first(pattern, factor):
        m = re.search(num + pattern, t, re.I)
        return int(round(float(m.group(1).replace(",", ".")) * factor)) if m else None
    grams = first(r'(?:ק"ג|קג|ק\.ג|קילו|kg)(?![א-ת\w])', 1000) or first(r"(?:גרם|גר'|גר(?![א-ת])|ג'|g(?![a-z]))", 1)
    ml = first(r'(?:ליטר|ל\'|lt|l(?![a-z]))(?![א-ת])', 1000) or first(r'(?:מ"ל|מל(?![א-ת])|ml)', 1)
    return grams, ml

def units_from_name(name):
    """How many units a product name says the pack has ("12 יח'", "מארז 6", "6 יחידות", "x24"), or None."""
    t = str(name or "").replace("״", '"').replace("׳", "'")
    for pat in (r"(\d+)\s*(?:יח'|יחידות|יח(?![א-ת])|pcs|יחי')", r"(?:מארז|זוג|סט)\s*(?:של\s*)?(\d+)(?![\d.])",
                r"(?<![\w.])[xX×]\s*(\d+)(?![\d.])", r"(?<![\d.])(\d+)\s*[xX×](?![\d])"):
        m = re.search(pat, t)
        if m:
            n = int(m.group(1))
            if 1 < n <= 1000:
                return n
    return None

# Words that tell two otherwise-equal product names apart (colors, sizes, shapes, flavors)
VARIANT_WORDS = {w for w in """לבן לבנה לבנים שחור שחורה שחורים אדום אדומה אדומים כחול כחולה ירוק ירוקה צהוב צהובה
ורוד ורודה סגול סגולה כתום כתומה חום חומה אפור אפורה תכלת בורדו טורקיז זהב זהוב זהובה כסף כסוף כסופה רוז גולד נחושת
ברונזה שקוף שקופה צבעוני צבעונית צבעוניים פסטל מטאלי מטאלית קרם בז לילך פוקסיה מנטה פנינה פנינים ניאון
קטן קטנה בינוני בינונית גדול גדולה ענק מיני
עגול עגולה מרובע מרובעת מלבני מלבנית לב כוכב פרח
חלב מריר וניל תות שוקולד לימון קרמל""".split()}

# More words for the look-alike check only (the Wolt export keeps the list above, so what it treats as
# "already on Wolt" doesn't change): shades, more flavors, dairy / parve, boy / girl.
AUDIT_VARIANT_WORDS = VARIANT_WORDS | set("""שוקו קפה פיסטוק בננה ענבים תפוז דובדבן מנגו פטל קוקוס אגוזים
מט מבריק עמוק בהיר כהה יער עלה זית בזוקה פרווה חלבי בן בת""".split())

def same_word(a, b):
    """Hebrew singular/plural/construct or spelling forms of one word: פרליני/פרלינים, קופסא/קופסה, צבע/צבעים."""
    def stem(w):
        for suf in ("ים", "ות", "י", "ה", "א", "ת"):
            if len(w) > 3 and w.endswith(suf):
                return w[:-len(suf)]
        return w
    return stem(a) == stem(b) or (min(len(a), len(b)) >= 4 and (a.startswith(b) or b.startswith(a)) and abs(len(a) - len(b)) <= 2)

def distinct_variant(a, b, words=VARIANT_WORDS):
    """True when the words only one name has include a color / size / shape / flavor word."""
    return bool((set(a) | set(b)) & words)

def _simkey(n):
    # quotes inside abbreviations (ק"ג, גר') are dropped, not turned into spaces
    return name_key(re.sub(r"[\"'״׳`]", "", str(n or "")))

def _numbers(key):
    return set(re.findall(r"\d+(?:\.\d+)?", key))

def name_similarity(a, b):
    """0..1: how likely two names are the same product. 0 when the sizes / counts differ, or when the
    only difference is a color / size / shape / flavor word (another product of the same line)."""
    ka, kb = _simkey(a), _simkey(b)
    if not ka or not kb:
        return 0.0
    if ka == kb:
        return 1.0
    na, nb = _numbers(ka), _numbers(kb)
    if na != nb and (na or nb):
        return 0.0
    ta = {x for x in ka.split() if len(x) > 1 and not x.isdigit()}
    tb = {x for x in kb.split() if len(x) > 1 and not x.isdigit()}
    if not ta or not tb:
        return 0.0
    only_a, only_b = ta - tb, tb - ta
    for x in list(only_a):
        y = next((y for y in only_b if same_word(x, y)), None)
        if y is not None:
            only_a.discard(x); only_b.discard(y)
    if distinct_variant(only_a, only_b, AUDIT_VARIANT_WORDS):
        return 0.0
    if ta == tb and [x for x in ka.split() if x in AUDIT_VARIANT_WORDS] != [x for x in kb.split() if x in AUDIT_VARIANT_WORDS]:
        return 0.0                  # the same words in another order: "לב לבן על פויל אדום" / "לב אדום על פויל לבן"
    common = len(ta) - len(only_a)
    overlap = common / max(len(ta), len(tb))
    if overlap < 0.5:
        return 0.0
    score = 0.5 * overlap + 0.5 * difflib.SequenceMatcher(None, ka, kb).ratio()
    if only_a and only_b and score < 0.9:
        return 0.0                  # each name has a word the other lacks: likely another product
    return score

def similar_groups(entries, threshold=0.86):
    """entries: [(id, name)]. Groups of ids whose names look like the same product (exact-name duplicates
    are left out: they are reported on their own). Returns [[(id, score), ...], ...]."""
    index = defaultdict(list)
    keys = {}
    for i, n in entries:
        k = _simkey(n)
        keys[i] = k
        for t in set(k.split()):
            if len(t) > 2 and not t.isdigit():
                index[t].append(i)
    parent = {}
    def find(x):
        while parent.get(x, x) != x:
            x = parent[x]
        return x
    best = {}
    for i, n in entries:
        seen = set()
        for t in set(keys[i].split()):
            ids = index.get(t, ())
            if len(ids) > 300:          # very common word ("סוכריות"): other words will find the pair
                continue
            for j in ids:
                if j <= i or j in seen or keys[j] == keys[i]:
                    continue
                seen.add(j)
                s = name_similarity(keys[i], keys[j])
                if s >= threshold:
                    parent[find(j)] = find(i)
                    best[i] = max(best.get(i, 0), s); best[j] = max(best.get(j, 0), s)
    groups = defaultdict(list)
    for i in best:
        groups[find(i)].append((i, best[i]))
    return [sorted(g) for g in groups.values() if len(g) > 1]

# --- Barcodes ---------------------------------------------------------------------------------------

def barcode_digits(b):
    return "".join(ch for ch in str(b or "") if ch.isdigit())

def barcode_valid(b):
    """EAN-8 / UPC-A / EAN-13 / GTIN-14 check digit. Other lengths (internal codes) are not judged: None."""
    d = barcode_digits(b)
    if len(d) not in (8, 12, 13, 14):
        return None
    body, check = d[:-1], int(d[-1])
    total = sum(int(c) * (3 if i % 2 == 0 else 1) for i, c in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check

def barcode_key(b):
    d = barcode_digits(b).lstrip("0")
    return d if len(d) >= 6 else None

# --- The checks -------------------------------------------------------------------------------------

# check code: (level, Hebrew name shown in the report)
CHECKS = {
    "dup_barcode":     ("fault", "אותו ברקוד על כמה מוצרים באתר"),
    "dup_name":        ("fault", "מוצרים כפולים באתר (אותו שם)"),
    "similar":         ("check", "מוצרים שנראים אותו מוצר באתר"),
    "weight_mismatch": ("fault", "המשקל בשם לא תואם לשדה המשקל"),
    "unit_mismatch":   ("fault", "גרם או מ\"ל לא תואמים לשם"),
    "weight_missing":  ("check", "המשקל כתוב בשם אבל השדה ריק"),
    "weight_odd":      ("fault", "משקל לא הגיוני"),
    "units_mismatch":  ("check", "מספר היחידות בשם לא תואם לשדה"),
    "price_zero":      ("fault", "מחיר 0 או חסר"),
    "price_below_cost":("fault", "מחיר נמוך ממחיר העלות"),
    "sale_wrong":      ("fault", "מבצע לא תקין"),
    "no_image":        ("check", "מוצר בלי תמונה"),
    "image_broken":    ("fault", "התמונה לא קיימת בשרת"),
    "image_external":  ("info",  "תמונה מקושרת מאתר אחר"),
    "no_category":     ("fault", "מוצר בלי קטגוריה (לא מוצג באתר)"),
    "barcode_invalid": ("check", "ברקוד לא תקין (ספרת ביקורת)"),
    "name_problem":    ("check", "בעיה בשם המוצר"),
    "pending_old":     ("check", "מוצר שעובד הוסיף מחכה לאישור"),
    "wolt_dup":        ("fault", "כפילות בוולט"),
    "wolt_similar":    ("check", "פריטים בוולט שנראים אותו מוצר"),
    "wolt_unlinked":   ("check", "פריט בוולט שלא מקושר לאתר"),
    "wolt_sku_gone":   ("fault", "פריט בוולט מקושר למוצר שנמחק מהאתר"),
    "wolt_price":      ("fault", "מחיר בוולט לא לפי המחיר באתר"),
    "wolt_name":       ("check", "שם שונה בוולט ובאתר"),
    "wolt_stock":      ("fault", "זמינות שונה בוולט ובאתר"),
    "wolt_no_image":   ("check", "פריט בוולט בלי תמונה"),
    "wolt_weight":     ("check", "משקל שונה בוולט ובאתר"),
    "wolt_barcode":    ("check", "ברקוד שונה בוולט ובאתר"),
    "not_on_wolt":     ("info",  "מוצר באתר שלא נמצא בוולט"),
}

LEVEL_HE = {"fault": "תקלה", "check": "לבדוק", "info": "לידיעה"}
LEVEL_ORDER = {"fault": 0, "check": 1, "info": 2}

def _item(p, where="site", extra=None):
    return {"pid": p.get("id"), "wolt_id": p.get("wolt_id"), "name": p.get("name"), "price": p.get("price"),
            "where": where, "extra": extra}

def _close(a, b, rel=0.05, abs_=2):
    return abs(a - b) <= max(abs_, rel * max(a, b))


def run_audit(products, wolt_items=None, image_exists=None, wolt_price=None, in_flight=()):
    """products: site products, dicts with id, name, price, cost, stock, hidden, pending_by, pending_since,
        barcode, weight, units, size_unit ('g'/'ml'), image, has_category, on_sale, sale_price.
    wolt_items: {wolt_id: {pid, name, price, image, gtin, weight, units, available, categories}} from the
        last Wolt menu read, or None when it isn't known (the Wolt checks are skipped).
    image_exists(url): False when a local photo file is missing (None to skip that check).
    wolt_price(site_price): the expected Wolt price.
    in_flight: site product ids whose price / stock was sent to Wolt after the menu was read (or is still
        waiting to be sent), so a difference there is not a fault yet.
    Returns the list of issues (see the module doc)."""
    issues = []
    def add(check, key, title, fix, items):
        level, _ = CHECKS[check]
        issues.append({"key": f"{check}:{key}", "check": check, "level": level, "title": title, "fix": fix, "items": items})

    by_id = {p["id"]: p for p in products}
    external_images = []
    listed = [p for p in products if not p.get("hidden") and not p.get("pending_by")]

    # ---- Duplicates on the site
    by_bc = defaultdict(list)
    for p in products:
        k = barcode_key(p.get("barcode"))
        if k:
            by_bc[k].append(p)
    for k, group in by_bc.items():
        if len(group) > 1:
            ids = sorted(p["id"] for p in group)
            add("dup_barcode", "-".join(map(str, ids)), f"ברקוד {k} רשום על {len(group)} מוצרים",
                "אם זה אותו מוצר: למחוק את הכפול (או להסתיר). אם אלה מוצרים שונים: לתקן את הברקוד של אחד מהם.",
                [_item(p, extra=f"ברקוד {p.get('barcode')}") for p in sorted(group, key=lambda x: x["id"])])
    by_name = defaultdict(list)
    for p in products:
        k = _simkey(p.get("name"))
        if k:
            by_name[k].append(p)
    for k, group in by_name.items():
        if len(group) > 1:
            ids = sorted(p["id"] for p in group)
            add("dup_name", "-".join(map(str, ids)), f"{len(group)} מוצרים בשם \"{group[0]['name']}\"",
                "אם זה אותו מוצר: להשאיר אחד ולמחוק את השאר. אם זה צבע/גודל אחר: להוסיף את ההבדל לשם.",
                [_item(p) for p in sorted(group, key=lambda x: x["id"])])
    for g in similar_groups([(p["id"], p["name"]) for p in products if p.get("name")]):
        ids = [i for i, _ in g]
        # the same barcode is already reported; different barcodes mean different products
        bcs = {barcode_key(by_id[i].get("barcode")) for i in ids} - {None}
        if len(bcs) > 1:
            continue
        add("similar", "-".join(map(str, ids)), f"{len(ids)} מוצרים עם שם כמעט זהה",
            "לבדוק אם זה אותו מוצר. אם כן, למחוק את הכפול. אם לא, ללחוץ \"לא בעיה\" והבדיקה לא תציג אותו שוב.",
            [_item(by_id[i], extra=f"דמיון {round(s * 100)}%") for i, s in g])

    # ---- Each product
    for p in products:
        pid, name = p["id"], str(p.get("name") or "")
        g_name, ml_name = size_from_name(name)
        w, unit = p.get("weight"), (p.get("size_unit") or "g")
        unit_he = "מ\"ל" if unit == "ml" else "גרם"
        in_name = ml_name if unit == "ml" else g_name
        other = g_name if unit == "ml" else ml_name
        if w is not None and w <= 0:
            add("weight_odd", pid, f"משקל {w} {unit_he}", "לתקן את המשקל או למחוק אותו.", [_item(p)])
        elif w is not None and w > 30000:
            add("weight_odd", pid, f"משקל {w:,} {unit_he} (יותר מ-30 ק\"ג)",
                "כנראה נרשם בטעות בגרמים במקום בקילו (או להפך). לתקן.", [_item(p)])
        if other and not in_name:
            add("unit_mismatch", pid, f"בשם כתוב {other} {'גרם' if unit == 'ml' else 'מ\"ל'}, אבל המוצר מוגדר ב{unit_he}",
                f"לשנות את יחידת המידה ל{'גרם' if unit == 'ml' else 'מ\"ל'}.", [_item(p)])
        elif in_name and w is None:
            add("weight_missing", pid, f"בשם כתוב {in_name} {unit_he}, ושדה המשקל ריק",
                f"למלא משקל {in_name}.", [_item(p, extra=f"הצעה: {in_name}")])
        elif in_name and w and w > 0 and not _close(in_name, w):
            add("weight_mismatch", pid, f"בשם {in_name} {unit_he}, בשדה {w} {unit_he}",
                "לבדוק על האריזה מה נכון ולתקן את השם או את המשקל.", [_item(p)])
        u_name, u = units_from_name(name), p.get("units")
        if u_name and u and u > 1 and u != u_name:
            add("units_mismatch", pid, f"בשם {u_name} יחידות, בשדה {u}", "לתקן את מספר היחידות.", [_item(p)])
        price = p.get("price")
        if price is None or price <= 0:
            if not p.get("hidden"):
                add("price_zero", pid, "מחיר 0 ומוצר פעיל", "לקבוע מחיר, או להסתיר את המוצר.", [_item(p)])
        elif p.get("cost") and p["cost"] > 0 and price < p["cost"]:
            add("price_below_cost", pid, f"מחיר {price:g} ₪, עלות {p['cost']:g} ₪", "להעלות את המחיר (מוכרים בהפסד).", [_item(p)])
        if p.get("on_sale"):
            sp = p.get("sale_price")
            if sp is not None and price and sp >= price:
                add("sale_wrong", pid, f"מחיר המבצע ({sp:g} ₪) לא נמוך מהמחיר ({price:g} ₪)", "לתקן או לבטל את המבצע.", [_item(p)])
            elif sp is not None and sp <= 0:
                add("sale_wrong", pid, "מחיר מבצע 0", "לתקן או לבטל את המבצע.", [_item(p)])
        img = p.get("image")
        if not img:
            if not p.get("hidden"):
                add("no_image", pid, "אין תמונה", "להוסיף תמונה (מאגר התמונות, צילום, או חיפוש לפי ברקוד).", [_item(p)])
        elif str(img).startswith("http"):
            external_images.append(_item(p))
        elif image_exists is not None and not image_exists(img):
            add("image_broken", pid, "קובץ התמונה חסר בשרת (הלקוחות רואים תמונה שבורה)", "להעלות תמונה מחדש.", [_item(p)])
        if not p.get("has_category") and not p.get("pending_by"):
            add("no_category", pid, "אין קטגוריה", "לשייך לקטגוריה (טאב מוצרים, \"מוצרים ללא קטגוריה\").", [_item(p)])
        valid = barcode_valid(p.get("barcode"))
        if valid is False:
            add("barcode_invalid", pid, f"ברקוד {p.get('barcode')} לא עובר בדיקת ספרת ביקורת",
                "לבדוק שאין ספרה שגויה (לסרוק שוב את המוצר).", [_item(p)])
        problems = []
        if "(עותק)" in name:
            problems.append("נשאר \"(עותק)\" בשם")
        if len(name.strip()) < 3:
            problems.append("שם קצר מדי")
        if re.search(r"\b(\S+)\s+\1\b", name):
            problems.append("מילה כפולה")
        if len(name) > 90:
            problems.append("שם ארוך מאוד (נחתך בוולט ובאתר)")
        if problems:
            add("name_problem", pid, ", ".join(problems), "לתקן את השם.", [_item(p)])
        if p.get("pending_by") and p.get("pending_days") is not None and p["pending_days"] >= 2:
            add("pending_old", pid, f"{p['pending_by']} הוסיף/ה את המוצר לפני {p['pending_days']} ימים, ועדיין לא אושר",
                "לאשר או למחוק (ב-/app, סינון \"מחכים לאישור\").", [_item(p)])

    if external_images:
        # one line for all of them: they are fixed together with one button
        add("image_external", "all", f"{len(external_images)} מוצרים שהתמונה שלהם היא קישור לאתר אחר (אם האתר ההוא ימחק אותה, היא תישבר)",
            "בטאב מוצרים: \"העתקת התמונות לאתר\".", external_images)

    # ---- Wolt
    if wolt_items is not None:
        linked = defaultdict(list)
        names = defaultdict(list)
        for wid, it in wolt_items.items():
            w = dict(it, wolt_id=wid)
            if it.get("pid") is not None:
                linked[it["pid"]].append(w)
            if it.get("name"):
                names[_simkey(it["name"])].append(w)
        def witem(w, extra=None):
            return {"pid": w.get("pid"), "wolt_id": w["wolt_id"], "name": w.get("name"), "price": w.get("price"),
                    "where": "wolt", "extra": extra}
        for k, group in names.items():
            if len(group) > 1:
                add("wolt_dup", "name-" + "-".join(sorted(w["wolt_id"] for w in group)),
                    f"{len(group)} פריטים בוולט בשם \"{group[0]['name']}\"",
                    "למחוק בוולט את העותקים המיותרים. אם זה מוצר אחר: לשנות את השם כך שיהיה ברור מה ההבדל.",
                    [witem(w, "זמין" if w.get("available") else "לא זמין") for w in group])
        for pid, group in linked.items():
            if len(group) > 1 and len({_simkey(w.get("name")) for w in group}) > 1:
                add("wolt_dup", f"sku-{pid}", f"{len(group)} פריטים בוולט עם אותו SKU של מוצר #{pid}",
                    "מוצר אחד באתר מעדכן את כולם. אם זה כפול: למחוק בוולט. אם זה מוצר אחר: ליצור לו מוצר נפרד באתר.",
                    [witem(w) for w in group])
        wolt_entries = [(wid, it.get("name")) for wid, it in wolt_items.items() if it.get("name")]
        for g in similar_groups(wolt_entries):
            ws = [dict(wolt_items[i], wolt_id=i) for i, _ in g]
            if len({w.get("pid") for w in ws if w.get("pid") is not None}) > 1:
                continue                   # linked to different site products: the site check covers them
            add("wolt_similar", "-".join(sorted(i for i, _ in g)), f"{len(g)} פריטים בוולט עם שם כמעט זהה",
                "לבדוק אם זה אותו מוצר. אם כן, למחוק בוולט את הכפול.", [witem(w) for w in ws])
        for wid, it in wolt_items.items():
            w = dict(it, wolt_id=wid)
            pid = it.get("pid")
            if pid is None:
                add("wolt_unlinked", wid, "אין לפריט SKU של האתר, ולכן מחיר ומלאי לא מתעדכנים בו",
                    "בטאב מוצרים: \"בדיקת תפריט מוולט\" ואז קובץ ה-SKU לוולט. אם הוא לא קיים באתר: לייבא או למחוק בוולט.",
                    [witem(w)])
                continue
            p = by_id.get(pid)
            if not p:
                add("wolt_sku_gone", wid, f"ה-SKU מצביע על מוצר #{pid} שכבר לא קיים באתר",
                    "למחוק את הפריט בוולט, או לקשר אותו למוצר הנכון באתר.", [witem(w)])
                continue
            if pid not in in_flight and it.get("price") and p.get("price") and wolt_price:
                exp = wolt_price(p["price"])
                if abs(it["price"] - exp) > 0.5 and abs(it["price"] - exp) / exp > 0.03:
                    add("wolt_price", wid, f"בוולט {it['price']:g} ₪, לפי האתר צריך להיות {exp:g} ₪",
                        "המחיר נשלח לוולט לבד אחרי כל שינוי. אם זה נשאר: לבדוק את החיבור בטאב מוצרים.",
                        [_item(p, extra=f"באתר {p['price']:g} ₪"), witem(w)])
            sim = difflib.SequenceMatcher(None, _simkey(it.get("name")), _simkey(p.get("name"))).ratio()
            if sim < 0.6:
                add("wolt_name", wid, "השם בוולט שונה מאוד מהשם באתר (אולי מקושר למוצר הלא נכון)",
                    "לבדוק שה-SKU נכון. אם רק השם שונה: לעדכן בוולט (שמות לא עוברים לבד).",
                    [_item(p), witem(w, f"דמיון {round(sim * 100)}%")])
            site_avail = (p.get("stock") or 0) > 0 and not p.get("hidden") and not p.get("pending_by")
            if pid not in in_flight and it.get("available") is not None and bool(it["available"]) != site_avail:
                add("wolt_stock", wid, "באתר " + ("במלאי" if site_avail else "אזל / מוסתר") + ", בוולט " + ("זמין" if it["available"] else "לא זמין"),
                    "המלאי נשלח לוולט לבד. אם זה נשאר אחרי יום: לבדוק את החיבור בטאב מוצרים.", [_item(p), witem(w)])
            if not it.get("image"):
                add("wolt_no_image", wid, "אין תמונה בוולט", "להעלות תמונה בוולט (הרשימה ב\"עוזר וולט\").", [witem(w)])
            ww, sw = it.get("weight"), p.get("weight")
            if ww and sw and (p.get("size_unit") or "g") == "g" and not _close(float(ww), float(sw)):
                add("wolt_weight", wid, f"בוולט {ww:g} גרם, באתר {sw} גרם", "לבדוק מה נכון ולתקן במקום השני.", [_item(p), witem(w)])
            wg, sg = barcode_key(it.get("gtin")), barcode_key(p.get("barcode"))
            if wg and sg and wg != sg:
                add("wolt_barcode", wid, f"בוולט {it.get('gtin')}, באתר {p.get('barcode')}", "לבדוק מה נכון ולתקן.", [_item(p), witem(w)])
        on_wolt_names = set(names)
        missing = [_item(p) for p in listed
                   if p["id"] not in linked and (p.get("stock") or 0) > 0 and _simkey(p.get("name")) not in on_wolt_names]
        if missing:
            add("not_on_wolt", "all", f"{len(missing)} מוצרים במלאי באתר שלא נמצאו בוולט",
                "\"עוזר וולט\" מכין אותם לוולט (הוספה דרך הגיליון).", missing)

    issues.sort(key=lambda i: (LEVEL_ORDER[i["level"]], list(CHECKS).index(i["check"]), i["key"]))
    return issues


def summarize(issues):
    """Counts per level and per check, for the report header and the notification."""
    by_level = {lv: 0 for lv in LEVEL_ORDER}
    by_check = {}
    for i in issues:
        by_level[i["level"]] += 1
        by_check[i["check"]] = by_check.get(i["check"], 0) + 1
    return {"total": len(issues), "by_level": by_level, "by_check": by_check}
