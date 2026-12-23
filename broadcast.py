"""Dad's WhatsApp bot for messages to customers. A separate number from the product bot.

He shares contacts from his phone with the bot, writes what to send, sees a preview and presses "לשלוח".
The bot sends it, as a marketing template approved by Meta, only to people who agreed to get promotions
(Israeli Communications Law, section 30A). Anyone can answer "הסר" and is never written to again, even if
their contact is shared a second time; only they themselves can join back.

Same webhook address as the product bot. Off until these are set in Railway:
  BROADCAST_PHONE_NUMBER_ID  the Phone number ID of this bot's own number
  BROADCAST_OWNERS           who may send, e.g. "0541234567,0529876543"
Only when the number belongs to another Meta app: BROADCAST_TOKEN and BROADCAST_APP_SECRET (otherwise WHATSAPP_*).
Optional: BROADCAST_TEMPLATE (default shop_update), BROADCAST_TEMPLATE_LANG (he), BROADCAST_DAILY_LIMIT (250,
Meta's starting limit of different people a business may write to first in 24 hours).
main.py calls setup() once, handle_value() for each webhook event of this number, and tick() every few minutes.
"""
import json
import os
import re
import threading
import time
import urllib.error
from datetime import datetime
from zoneinfo import ZoneInfo

GRAPH = "https://graph.facebook.com/v23.0"
PRICE_USD = 0.04                 # about what Meta charges per delivered marketing message in Israel (12/2026)
MAX_TEXT = 600                   # WhatsApp's preview message with buttons holds 1024 characters in all
JOIN_TEXT = "אני רוצה לקבל עדכונים ומבצעים מ-Bake & Party"
# Must stay identical to the template approved in WhatsApp Manager (docs/OPERATIONS.he.md); {{1}} is what he writes
TEMPLATE_BODY = ("פרסומת מ-Bake & Party, החנות לאפייה ולמסיבות בגבעת שמואל:\n\n{{1}}\n\n"
                 "לפרטים ולהזמנות: bakeparty.co.il\nלהסרה מהרשימה אפשר להשיב כאן: הסר")

HELP = ("היי! אני שולח הודעות ללקוחות שלך 📣\n\n"
        "1️⃣ משתפים איתי אנשי קשר מהטלפון (📎 ← איש קשר, אפשר לבחור כמה ביחד)\n"
        "2️⃣ כותבים לי מה לשלוח\n"
        "3️⃣ אני מראה איך זה ייראה, ורק אחרי לחיצה על \"לשלוח\" זה יוצא\n\n"
        "עוד מילים שאני מבין:\n"
        "• *רשימה*: כמה לקוחות יש\n"
        "• *מצב*: מה קרה עם ההודעה האחרונה\n"
        "• *קישור*: קישור שלקוחות נרשמים דרכו לבד\n"
        "• *הסר 0541234567*: להוריד מישהו מהרשימה\n"
        "• *עצור* / *המשך*: לעצור שליחה באמצע, או להמשיך אותה")

SCHEMA = """
    CREATE TABLE IF NOT EXISTS broadcast_contacts (
        phone          TEXT PRIMARY KEY,                  -- international digits, 972541234567
        name           TEXT,
        consent        TEXT NOT NULL DEFAULT 'pending',   -- pending / yes / no ('no': asked to be removed)
        consent_source TEXT,                              -- who said so and how, kept as proof
        consent_at     TIMESTAMPTZ,
        batch          TEXT,                              -- the message this contact was shared in
        wa_user_id     TEXT,                              -- WhatsApp's id, for people who hide their number
        replied_at     TIMESTAMPTZ,
        created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE TABLE IF NOT EXISTS broadcast_campaigns (
        id          SERIAL PRIMARY KEY,
        text        TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'draft',        -- draft / sending / stopped / done / cancelled
        created_by  TEXT NOT NULL,
        error       TEXT,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        approved_at TIMESTAMPTZ
    );
    CREATE TABLE IF NOT EXISTS broadcast_recipients (
        campaign_id INT NOT NULL REFERENCES broadcast_campaigns(id) ON DELETE CASCADE,
        phone       TEXT NOT NULL,
        status      TEXT NOT NULL DEFAULT 'pending',      -- pending / sending / sent / delivered / read / failed / skipped / unknown
        error       TEXT,
        wamid       TEXT,
        sent_at     TIMESTAMPTZ,
        PRIMARY KEY (campaign_id, phone)
    );
    CREATE INDEX IF NOT EXISTS broadcast_recipients_wamid ON broadcast_recipients (wamid);
"""

# Meta error codes about one person: that person is skipped and the sending goes on
_PERSON_ERRORS = {"130472", "131021", "131026", "131030", "131049", "131050"}
# "Too fast" / over the daily limit: wait and try again later
_LATER_ERRORS = {"4", "80007", "130429", "131048", "131056"}
_HINTS = {"190": "הטוקן של וואטסאפ פג או לא תקין (WHATSAPP_TOKEN או BROADCAST_TOKEN ב-Railway)",
          "10": "לטוקן אין הרשאה למספר של הבוט הזה", "200": "לטוקן אין הרשאה למספר של הבוט הזה",
          "131042": "חסר אמצעי תשלום בחשבון הוואטסאפ במטא",
          "132001": "התבנית לא נמצאה או עוד לא אושרה במטא",
          "132000": "התבנית במטא שונה מזו שבקוד (מספר המשתנים)",
          "132015": "מטא השהתה את התבנית", "132016": "מטא חסמה את התבנית"}

_LOCK_KEY = 7203155               # Postgres advisory lock: one sender at a time, also during a deploy
_deps = {}


def setup(get_conn, request, number, log, alert, site):
    """get_conn: a new database connection. request(method, url, body, token=): a Graph API call. number: phone -> digits.
    log: the notification log. alert(text, subject): tells the shop's manager when sending is stuck. site: https://..."""
    _deps.update(get_conn=get_conn, request=request, number=number, log=log, alert=alert, site=site)
    with _Db() as cur:
        cur.execute(SCHEMA)


class _Db:
    """with _Db() as cur: commits on success, rolls back on an error, always closes."""
    def __enter__(self):
        self.conn = _deps["get_conn"]()
        self.cur = self.conn.cursor()
        return self.cur

    def __exit__(self, exc, *a):
        try:
            self.conn.rollback() if exc else self.conn.commit()
        finally:
            self.conn.close()


def phone_id():
    pid = os.environ.get("BROADCAST_PHONE_NUMBER_ID", "").strip()
    # The product bot's number can't be used here: every message to it would arrive in both
    return "" if pid == os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip() else pid


def owners():
    return [n for n in (_deps["number"](x) for x in os.environ.get("BROADCAST_OWNERS", "").split(",")) if n]


def _token():
    return os.environ.get("BROADCAST_TOKEN", "").strip() or os.environ.get("WHATSAPP_TOKEN", "")


def app_secret():
    """The secret of this bot's own Meta app, or "" when it shares the product bot's app."""
    return os.environ.get("BROADCAST_APP_SECRET", "").strip()


def configured():
    return bool(phone_id() and owners() and _token())


def _daily_limit():
    try:
        return max(1, int(os.environ.get("BROADCAST_DAILY_LIMIT", "250")))
    except ValueError:
        return 250


def _mask(phone):
    return "•" * max(0, len(phone) - 4) + phone[-4:]


# --- Sending ---

def _error(e):
    """(Meta's error code or "", a short description) of a failed call."""
    if isinstance(e, urllib.error.HTTPError):
        raw = e.read().decode("utf-8", "replace")
        try:
            err = json.loads(raw).get("error") or {}
            return str(err.get("code", "")), (err.get("message") or raw)[:200]
        except (ValueError, AttributeError):
            return "", f"{e.code} {raw[:200]}"
    return "", str(e)[:200]


def _post(body):
    return _deps["request"]("POST", f"{GRAPH}/{phone_id()}/messages", {"messaging_product": "whatsapp", **body}, token=_token())


def _say(to, text, buttons=None):
    """A free-text message: only inside the 24 hours after that person wrote. buttons: [(id, title)]."""
    body = {"to": to, "type": "text", "text": {"body": text[:4000]}}
    if buttons:
        body = {"to": to, "type": "interactive", "interactive": {
            "type": "button", "body": {"text": text[:1024]},
            "action": {"buttons": [{"type": "reply", "reply": {"id": i, "title": t}} for i, t in buttons]}}}
    try:
        _post(body)
        return True
    except Exception as e:
        _deps["log"]("whatsapp", _mask(to), "בוט ההודעות: " + text[:40], False, " ".join(_error(e)))
        return False


def _template(to, text):
    return {"to": to, "type": "template", "template": {
        "name": os.environ.get("BROADCAST_TEMPLATE", "").strip() or "shop_update",
        "language": {"code": os.environ.get("BROADCAST_TEMPLATE_LANG", "").strip() or "he"},
        "components": [{"type": "body", "parameters": [{"type": "text", "text": text}]}]}}


def _good_hour(now=None):
    """For sending that goes on by itself (the next day, or after a restart): not at night and not on Shabbat."""
    now = now or datetime.now(ZoneInfo("Asia/Jerusalem"))
    if now.weekday() == 5 or (now.weekday() == 4 and now.hour >= 14):
        return False
    return 9 <= now.hour < 20


def send_pending(wait=0.1):
    """Sends whatever is approved and still pending. Safe to call at any time and from several processes."""
    if not configured():
        return
    lock = _deps["get_conn"]()
    try:
        cur = lock.cursor()
        cur.execute("SELECT pg_try_advisory_lock(%s);", (_LOCK_KEY,))
        got = cur.fetchone()[0]
        lock.commit()
        if not got:
            return
        with _Db() as c:
            # Cut off in the middle of a call: it may have gone out, so it's never sent again
            c.execute("UPDATE broadcast_recipients SET status = 'unknown', error = 'נקטע באמצע' WHERE status = 'sending';")
        while True:
            with _Db() as c:
                c.execute("SELECT id, text, created_by FROM broadcast_campaigns WHERE status = 'sending' ORDER BY id LIMIT 1;")
                camp = c.fetchone()
            if not camp or not _send_campaign(*camp, wait=wait):
                return
    finally:
        lock.close()                                      # closing the connection releases the lock


def _send_campaign(cid, text, owner, wait):
    """True when this campaign ended and the next one may start; False to leave the rest for later."""
    failures = 0
    while True:
        with _Db() as cur:
            cur.execute("SELECT status FROM broadcast_campaigns WHERE id = %s;", (cid,))
            if cur.fetchone()[0] != "sending":            # he wrote "עצור"
                return True
            cur.execute("""UPDATE broadcast_recipients r SET status = 'skipped', error = 'הוסר מהרשימה'
                           WHERE campaign_id = %s AND status = 'pending' AND NOT EXISTS
                             (SELECT 1 FROM broadcast_contacts c WHERE c.phone = r.phone AND c.consent = 'yes');""", (cid,))
            cur.execute("SELECT phone FROM broadcast_recipients WHERE campaign_id = %s AND status = 'pending' ORDER BY phone LIMIT 1;", (cid,))
            r = cur.fetchone()
            if not r:
                cur.execute("UPDATE broadcast_campaigns SET status = 'done' WHERE id = %s AND status = 'sending';", (cid,))
                break
            cur.execute("""SELECT COUNT(DISTINCT phone) FROM broadcast_recipients
                           WHERE sent_at > NOW() - INTERVAL '24 hours' AND status <> 'pending';""")
            if cur.fetchone()[0] >= _daily_limit():
                return False
            phone = r[0]
            cur.execute("UPDATE broadcast_recipients SET status = 'sending', sent_at = NOW() WHERE campaign_id = %s AND phone = %s;", (cid, phone))
        try:
            wamid = ((_post(_template(phone, text)).get("messages") or [{}])[0]).get("id")
            _mark(cid, phone, "sent", wamid=wamid)
            failures = 0
        except Exception as e:
            code, detail = _error(e)
            if code in _PERSON_ERRORS:
                _mark(cid, phone, "failed", f"{code} {detail}")
                if code == "131050":
                    _remove(phone, "חסם הודעות פרסום בוואטסאפ")
            elif code in _LATER_ERRORS:
                _mark(cid, phone, "pending", f"{code} {detail}")
                return False
            elif code:                                    # the token, the template, the payment: the same for everyone
                _mark(cid, phone, "pending", f"{code} {detail}")
                _stop(cid, owner, _HINTS.get(code, f"{code} {detail}"))
                return True
            else:                                         # no clear answer from Meta: it may have gone out
                _mark(cid, phone, "unknown", detail)
                failures += 1
                if failures >= 3:
                    _stop(cid, owner, "אין תשובה מוואטסאפ")
                    return True
        time.sleep(wait)
    n = _counts(cid)
    _deps["log"]("whatsapp", f"{n['out']} לקוחות", "הודעה ללקוחות: " + text[:40], True)
    _say(owner, f"✅ סיימתי. ההודעה נשלחה ל-{n['out']} לקוחות." + _problems(n) + "\n\nבעוד כמה דקות אפשר לכתוב *מצב* ולראות כמה קיבלו וכמה קראו.")
    return True


def _mark(cid, phone, status, error=None, wamid=None):
    with _Db() as cur:
        cur.execute("""UPDATE broadcast_recipients SET status = %s, error = %s, wamid = COALESCE(%s, wamid)
                       WHERE campaign_id = %s AND phone = %s;""", (status, error, wamid, cid, phone))


def _stop(cid, owner, why):
    with _Db() as cur:
        cur.execute("UPDATE broadcast_campaigns SET status = 'stopped', error = %s WHERE id = %s AND status = 'sending' RETURNING id;", (why[:300], cid))
        if not cur.fetchone():
            return                                        # already stopped, and already told
    n = _counts(cid)
    _deps["log"]("whatsapp", "בוט ההודעות", "שליחה ללקוחות נעצרה", False, why)
    text = f"⚠️ השליחה ללקוחות נעצרה: {why}.\nנשלחו {n['out']}, ועוד {n['pending']} מחכים. אחרי שמתקנים, כותבים לבוט *המשך*."
    _say(owner, text)
    _deps["alert"](text, "השליחה ללקוחות בוואטסאפ נעצרה")


def _counts(cid):
    with _Db() as cur:
        cur.execute("SELECT status, COUNT(*) FROM broadcast_recipients WHERE campaign_id = %s GROUP BY status;", (cid,))
        n = dict(cur.fetchall())
    d = {k: n.get(k, 0) for k in ("pending", "sending", "sent", "delivered", "read", "failed", "skipped", "unknown")}
    d["pending"] += d["sending"]
    d["out"] = d["sent"] + d["delivered"] + d["read"]
    return d


def _problems(n):
    out = []
    if n["failed"]:
        out.append(f"ל-{n['failed']} לא הצלחתי לשלוח")
    if n["unknown"]:
        out.append(f"ב-{n['unknown']} לא ברור אם זה הגיע, ולא אשלח להם שוב")
    if n["skipped"]:
        out.append(f"{n['skipped']} ביקשו הסרה בינתיים")
    return ("\n" + ", ".join(out) + ".") if out else ""


def _kick():
    threading.Thread(target=_safe_send, daemon=True).start()


def _safe_send():
    try:
        send_pending()
    except Exception as e:
        print(f"[BROADCAST] sending failed: {e}")


def tick():
    """Every few minutes: goes on with what waited for the daily limit or was cut off by a restart."""
    if configured() and _good_hour():
        _safe_send()


# --- Contacts and consent ---

def _remove(phone, source):
    """Never written to again. Kept in the table, so sharing the contact again doesn't bring it back."""
    with _Db() as cur:
        cur.execute("""INSERT INTO broadcast_contacts (phone, consent, consent_source, consent_at) VALUES (%s, 'no', %s, NOW())
                       ON CONFLICT (phone) DO UPDATE SET consent = 'no', consent_source = EXCLUDED.consent_source, consent_at = NOW();""",
                    (phone, source))


def _mobile(p):
    """The number if WhatsApp can have it: any foreign number, or an Israeli mobile (not a landline or a short code)."""
    n = _deps["number"](p)
    if n.startswith("9720"):                              # +972 (0)54-...
        n = "972" + n[4:]
    if n.startswith("972"):
        return n if re.fullmatch(r"9725\d{8}", n) else ""
    return n if 10 <= len(n) <= 15 else ""


def _add_contacts(owner, people, batch):
    """people: [(name, [phones])]. New ones wait until he says they agreed."""
    known, removed, no_phone, waiting = 0, [], [], []
    with _Db() as cur:
        for name, phones in people:
            nums = list(dict.fromkeys(n for n in map(_mobile, phones) if n))
            if not nums:
                no_phone.append(name or "ללא שם")
                continue
            phone = nums[0]                               # one message per person, even with two numbers
            cur.execute("""INSERT INTO broadcast_contacts (phone, name, batch) VALUES (%s, %s, %s)
                           ON CONFLICT (phone) DO UPDATE SET name = COALESCE(EXCLUDED.name, broadcast_contacts.name),
                             batch = CASE WHEN broadcast_contacts.consent = 'pending' THEN EXCLUDED.batch ELSE broadcast_contacts.batch END
                           RETURNING consent;""", (phone, (name or "").strip()[:80] or None, batch))
            consent = cur.fetchone()[0]
            if consent == "yes":
                known += 1
            elif consent == "no":
                removed.append(name or phone)
            elif phone not in waiting:
                waiting.append(phone)
    lines = []
    if waiting:
        lines.append(f"📇 קיבלתי {len(waiting)} אנשי קשר חדשים." if len(waiting) > 1 else "📇 קיבלתי איש קשר חדש.")
    if known:
        lines.append(f"{known} כבר היו ברשימה.")
    if removed:
        lines.append("ביקשו הסרה, ולכן לא אשלח להם: " + ", ".join(removed[:10]) + ("..." if len(removed) > 10 else "") + ".")
    if no_phone:
        lines.append("בלי מספר נייד: " + ", ".join(no_phone[:10]) + ("..." if len(no_phone) > 10 else "") + ".")
    if not waiting:
        return _say(owner, "\n".join(lines) or "לא מצאתי כאן מספרי טלפון.")
    lines.append("\nהם אמרו לך שהם מסכימים לקבל פרסומות בוואטסאפ? לפי החוק מותר לשלוח רק למי שהסכים.")
    _say(owner, "\n".join(lines), [(f"agree:{batch}", "כן, הסכימו"), (f"notyet:{batch}", "עוד לא")])


def join_url():
    """WhatsApp, opened on this bot with the "I want updates" message ready. "" until the bot got its first message."""
    from urllib.parse import quote
    with _Db() as cur:
        cur.execute("SELECT value FROM settings WHERE key = 'broadcast_number';")
        r = cur.fetchone()
    return f"https://wa.me/{r[0]}?text={quote(JOIN_TEXT)}" if configured() and r and r[0] else ""


def _join_help():
    return ("כדי להצטרף, הלקוח פותח את הקישור הזה ושולח את ההודעה שמוכנה שם. הוא נרשם לבד:\n"
            f"{_deps['site']}/join\n\n"
            "אפשר להראות אותו בחנות (גם כקוד QR), או לתת למי שמדבר איתך.")


def _audience(cur):
    cur.execute("SELECT consent, COUNT(*) FROM broadcast_contacts GROUP BY consent;")
    n = dict(cur.fetchall())
    return n.get("yes", 0), n.get("pending", 0), n.get("no", 0)


# --- What he writes ---

def _one_line(text):
    """Meta doesn't accept line breaks or runs of spaces inside a template's variable."""
    out = ""
    for line in (re.sub(r"\s+", " ", l).strip() for l in (text or "").splitlines()):
        if line:
            out += ((" " if out[-1] in ".,:;!?" else " · ") if out else "") + line
    return out


def _draft(owner, text):
    text = _one_line(text)
    if len(text) > MAX_TEXT:
        return _say(owner, f"ההודעה ארוכה מדי ({len(text)} תווים). אפשר עד {MAX_TEXT}. לקצר ולשלוח לי שוב?")
    with _Db() as cur:
        yes, pending, _ = _audience(cur)
        if yes:
            cur.execute("UPDATE broadcast_campaigns SET status = 'cancelled' WHERE status = 'draft' AND created_by = %s;", (owner,))
            cur.execute("INSERT INTO broadcast_campaigns (text, created_by) VALUES (%s, %s) RETURNING id;", (text, owner))
            cid = cur.fetchone()[0]
            # The list is fixed now, so what he approves is what goes out
            cur.execute("INSERT INTO broadcast_recipients (campaign_id, phone) SELECT %s, phone FROM broadcast_contacts WHERE consent = 'yes';", (cid,))
    if not yes:
        more = f" יש {pending} שעוד לא אישרו." if pending else ""
        return _say(owner, "עוד אין ברשימה לקוחות שהסכימו לקבל הודעות." + more + " משתפים איתי אנשי קשר, או נותנים להם קישור הרשמה.\n\n" + _join_help())
    who = f"ל-{yes} לקוחות" if yes > 1 else "ללקוח אחד"
    days = f", ב-{-(-yes // _daily_limit())} ימים" if yes > _daily_limit() else ""
    _say(owner, f"כך זה ייראה:\n\n{TEMPLATE_BODY.replace('{{1}}', text)}\n\n———\nיישלח {who}{days}. עלות: בערך ${max(yes * PRICE_USD, 0.01):.2f}. לשלוח?",
         [(f"send:{cid}", "✅ לשלוח"), (f"cancel:{cid}", "❌ לבטל")])


def _approve(owner, cid):
    with _Db() as cur:
        # One atomic step: a second tap, or a tap on an old preview, does nothing
        cur.execute("""UPDATE broadcast_campaigns SET status = 'sending', approved_at = NOW()
                       WHERE id = %s AND created_by = %s AND status = 'draft' AND created_at > NOW() - INTERVAL '24 hours' RETURNING id;""", (cid, owner))
        ok = cur.fetchone()
        if not ok:
            cur.execute("SELECT status FROM broadcast_campaigns WHERE id = %s AND created_by = %s;", (cid, owner))
            r = cur.fetchone()
    if ok:
        _say(owner, "📤 שולח עכשיו. אכתוב לך כשאסיים. כדי לעצור באמצע כותבים *עצור*.")
        return _kick()
    status = r[0] if r else None
    _say(owner, {"sending": "ההודעה הזו כבר בשליחה 🙂", "done": "ההודעה הזו כבר נשלחה 🙂", "stopped": "השליחה הזו נעצרה. כדי להמשיך אותה כותבים *המשך*.",
                 "cancelled": "ההודעה הזו בוטלה. אפשר לכתוב לי אותה שוב."}.get(status, "עבר יותר מיום מאז שהכנתי את ההודעה. לכתוב לי אותה שוב?"))


def _last(owner, statuses):
    with _Db() as cur:
        cur.execute("SELECT id, text, status, error FROM broadcast_campaigns WHERE created_by = %s AND status = ANY(%s) ORDER BY id DESC LIMIT 1;", (owner, statuses))
        return cur.fetchone()


def _status(owner):
    c = _last(owner, ["sending", "stopped", "done"])
    if not c:
        return _say(owner, "עוד לא נשלחה אף הודעה.")
    n = _counts(c[0])
    head = {"sending": "📤 בשליחה", "stopped": "⏸ נעצרה", "done": "✅ נשלחה"}[c[2]]
    lines = [f"{head}: {c[1][:80]}", f"נשלחו: {n['out']}. הגיעו לטלפון: {n['delivered'] + n['read']}. נקראו: {n['read']}."]
    if n["pending"]:
        lines.append(f"מחכים: {n['pending']}." + (" מטא מגבילה כמה אנשים אפשר ביום, ואמשיך לבד." if c[2] == "sending" else " כדי להמשיך כותבים *המשך*."))
    if c[2] == "stopped" and c[3]:
        lines.append(f"סיבה: {c[3]}.")
    _say(owner, "\n".join(lines) + _problems(n))


def _owner_text(owner, text, msg_id):
    text = (text or "").strip()
    word = re.sub(r"[\s.!?*\"']+", " ", text).strip()
    if not word:
        return _say(owner, HELP)
    if word in ("עזרה", "היי", "הי", "שלום", "תפריט", "בוקר טוב", "ערב טוב", "תודה"):
        return _say(owner, HELP)
    if word in ("רשימה", "כמה", "לקוחות"):
        with _Db() as cur:
            yes, pending, no = _audience(cur)
        return _say(owner, f"👥 {yes} לקוחות יקבלו הודעות.\n{pending} מחכים לאישור שהם מסכימים.\n{no} ביקשו הסרה.")
    if word == "מצב":
        return _status(owner)
    if word == "קישור":
        return _say(owner, _join_help())
    if word in ("שלח", "לשלוח", "תשלח", "כן", "מאשר", "אישור", "בטל", "לבטל", "לא"):
        c = _last(owner, ["draft"])
        if not c:
            return _say(owner, "אין הודעה שמחכה לאישור. כותבים לי מה לשלוח, ואני מראה איך זה ייראה.")
        return _cancel(owner, c[0]) if word in ("בטל", "לבטל", "לא") else _approve(owner, c[0])
    if word in ("עצור", "תעצור", "עצירה"):
        with _Db() as cur:
            cur.execute("UPDATE broadcast_campaigns SET status = 'stopped', error = 'עצרת אותה' WHERE created_by = %s AND status = 'sending' RETURNING id;", (owner,))
            hit = cur.fetchone()
        return _status(owner) if hit else _say(owner, "אין כרגע שליחה פעילה.")
    if word in ("המשך", "תמשיך", "להמשיך"):
        c = _last(owner, ["stopped"])
        if not c:
            return _say(owner, "אין שליחה שנעצרה.")
        with _Db() as cur:
            cur.execute("UPDATE broadcast_campaigns SET status = 'sending', error = NULL WHERE id = %s AND status = 'stopped';", (c[0],))
        _say(owner, "📤 ממשיך לשלוח למי שעוד לא קיבל.")
        return _kick()
    m = re.fullmatch(r"(?:הסר|להסיר|תסיר|מחק)\s+(\+?[\d\s()-]{9,})", text)
    if m:
        phone = _mobile(m.group(1))
        if not phone:
            return _say(owner, "המספר לא נראה תקין. למשל: הסר 0541234567")
        _remove(phone, f"הוסר על ידי {_mask(owner)}")
        return _say(owner, f"הסרתי את {phone}. לא אשלח לו יותר הודעות.")
    if re.match(r"(?:הסר|להסיר|תסיר)(?:\s|$)", text):
        return _say(owner, "כדי להסיר מישהו כותבים את המספר שלו, למשל: הסר 0541234567")
    m = re.fullmatch(r"(?:הוסף|תוסיף|להוסיף)\s+(.*?)\s*(\+?\d[\d\s()-]{8,})", text)
    if m:
        return _add_contacts(owner, [(m.group(1), [m.group(2)])], msg_id)
    _draft(owner, text)


def _cancel(owner, cid):
    with _Db() as cur:
        cur.execute("UPDATE broadcast_campaigns SET status = 'cancelled' WHERE id = %s AND created_by = %s AND status = 'draft' RETURNING id;", (cid, owner))
        ok = cur.fetchone()
    _say(owner, "ביטלתי. לא נשלח כלום." if ok else "ההודעה הזו כבר לא מחכה לאישור. כדי לעצור שליחה כותבים *עצור*.")


def _owner_button(owner, bid):
    action, _, arg = (bid or "").partition(":")
    if action == "send" and arg.isdigit():
        return _approve(owner, int(arg))
    if action == "cancel" and arg.isdigit():
        return _cancel(owner, int(arg))
    if action == "agree":
        with _Db() as cur:
            cur.execute("""UPDATE broadcast_contacts SET consent = 'yes', consent_at = NOW(), consent_source = %s
                           WHERE batch = %s AND consent = 'pending';""", (f"אישור של {_mask(owner)} שהלקוח הסכים", arg))
            n = cur.rowcount
            yes = _audience(cur)[0]
        return _say(owner, (f"👍 הוספתי {n}. " if n else "הם כבר טופלו. ") + f"יש עכשיו {yes} לקוחות ברשימה.\nאפשר לכתוב לי מה לשלוח.")
    if action == "notyet":
        return _say(owner, "בסדר, שמרתי אותם ולא אשלח להם עד שיסכימו.\n\n" + _join_help())


# --- What customers write ---

_OUT = re.compile(r"הסר|הסיר|תסיר|להסיר|תוריד|הורד|תפסיק|הפסיק|לא רוצה|לא מעוני|stop|unsubscribe|remove", re.I)


def _customer(phone, text):
    if _OUT.search(text or ""):
        _remove(phone, "הלקוח ביקש הסרה בהודעה")
        return _say(phone, "הוסרת מהרשימה ולא יישלחו אליך עוד הודעות פרסום. אפשר לחזור בכל רגע במילה: הצטרפות")
    clean = re.sub(r"[\s.!]+", " ", text or "").strip()
    if clean in ("הצטרפות", "להצטרף", "הצטרף", JOIN_TEXT):
        with _Db() as cur:
            cur.execute("""INSERT INTO broadcast_contacts (phone, consent, consent_source, consent_at) VALUES (%s, 'yes', %s, NOW())
                           ON CONFLICT (phone) DO UPDATE SET consent = 'yes', consent_source = EXCLUDED.consent_source, consent_at = NOW();""",
                        (phone, "הלקוח נרשם בעצמו: " + clean))
        return _say(phone, "נרשמת לעדכונים ומבצעים מ-Bake & Party 🎉\nלהסרה בכל רגע כותבים: הסר")
    with _Db() as cur:                                    # anything else: one answer a day, so it never turns into a loop
        cur.execute("""UPDATE broadcast_contacts SET replied_at = NOW() WHERE phone = %s
                       AND (replied_at IS NULL OR replied_at < NOW() - INTERVAL '24 hours') RETURNING phone;""", (phone,))
        hit = cur.fetchone()
    if hit:
        _say(phone, "תודה על ההודעה! המספר הזה רק שולח עדכונים, ולא קוראים כאן הודעות. לשאלות ולהזמנות: bakeparty.co.il\nלהסרה מהרשימה כותבים: הסר")


# --- Webhook ---

def is_mine(value):
    pid = phone_id()
    return bool(pid) and str(((value or {}).get("metadata") or {}).get("phone_number_id") or "") == pid


def handle_value(value, messages):
    """One webhook event of this number. messages: its messages that weren't handled before."""
    if not configured():
        return
    number = "".join(ch for ch in str((value.get("metadata") or {}).get("display_phone_number") or "") if ch.isdigit())
    if number and messages:
        _safely(_save_number, number)
    for st in value.get("statuses") or []:
        _safely(_handle_status, st)
    for p in value.get("user_preferences") or []:         # "stop" pressed in WhatsApp's own menu
        if p.get("value") == "stop":
            phone = _sender(p.get("wa_id"), p.get("user_id"))
            if phone:
                _safely(_remove, phone, "עצר הודעות פרסום בהגדרות וואטסאפ")
    for m in messages:
        _safely(_handle_message, m)


def _save_number(number):
    with _Db() as cur:                                    # for the /join link
        cur.execute("""INSERT INTO settings (key, value) VALUES ('broadcast_number', %s) ON CONFLICT (key) DO UPDATE
                       SET value = EXCLUDED.value WHERE settings.value <> EXCLUDED.value;""", (number,))


def _safely(fn, *args):
    try:
        fn(*args)
    except Exception as e:
        print(f"[BROADCAST] {fn.__name__} failed: {e}")
        _deps["log"]("whatsapp", "בוט ההודעות", "טיפול באירוע נכנס", False, str(e)[:200])


def _sender(number, user_id):
    """The phone number; for someone who hides it, the one we already know by their WhatsApp id."""
    phone = _deps["number"](number)
    if phone or not user_id:
        return phone
    with _Db() as cur:
        cur.execute("SELECT phone FROM broadcast_contacts WHERE wa_user_id = %s;", (user_id,))
        r = cur.fetchone()
    return r[0] if r else ""


def _handle_message(m):
    phone = _sender(m.get("from"), m.get("from_user_id"))
    if not phone:
        return _deps["log"]("whatsapp", "בוט ההודעות", "הודעה ממספר מוסתר", False, "לא ידוע מי כתב, ולכן לא טופל")
    kind = m.get("type")
    text = (m.get("text") or {}).get("body") if kind == "text" else (m.get("button") or {}).get("text") if kind == "button" else ""
    if phone not in owners():
        return _customer(phone, text)
    if kind == "contacts":
        people = [((c.get("name") or {}).get("formatted_name"), [p.get("wa_id") or p.get("phone") for p in c.get("phones") or []])
                  for c in m.get("contacts") or []]
        return _add_contacts(phone, people, m.get("id"))
    if kind == "interactive":
        return _owner_button(phone, ((m.get("interactive") or {}).get("button_reply") or {}).get("id"))
    if kind == "text":
        return _owner_text(phone, text, m.get("id"))
    if kind not in ("reaction", "system"):
        _say(phone, "אני שולח ללקוחות רק הודעות כתובות, בלי תמונות או הקלטות. לכתוב לי את ההודעה?")


_RANK = {"sent": 1, "delivered": 2, "read": 3}


def _handle_status(st, retry=True):
    status, wamid = st.get("status"), st.get("id")
    if not wamid or status not in (*_RANK, "failed"):
        return
    err = (st.get("errors") or [{}])[0]
    code = str(err.get("code", ""))
    with _Db() as cur:
        cur.execute("""SELECT r.campaign_id, r.phone, r.status, c.created_by FROM broadcast_recipients r
                       JOIN broadcast_campaigns c ON c.id = r.campaign_id WHERE r.wamid = %s FOR UPDATE OF r;""", (wamid,))
        r = cur.fetchone()
        if r:
            cid, phone, now, owner = r
            if status == "failed":
                # No way to pay: nobody got it, so it waits with the others until that is fixed
                cur.execute("UPDATE broadcast_recipients SET status = %s, error = %s WHERE wamid = %s;",
                            ("pending" if code == "131042" else "failed", f"{code} {err.get('title') or err.get('message') or ''}"[:200], wamid))
            elif _RANK[status] > _RANK.get(now, 0):       # they may arrive out of order
                cur.execute("UPDATE broadcast_recipients SET status = %s WHERE wamid = %s;", (status, wamid))
            if st.get("recipient_user_id"):
                cur.execute("UPDATE broadcast_contacts SET wa_user_id = %s WHERE phone = %s;", (st["recipient_user_id"], phone))
    if not r:
        if retry:                                         # Meta can report before the send was saved
            time.sleep(2)
            _handle_status(st, retry=False)
        return
    if status == "failed" and code == "131050":
        _remove(phone, "חסם הודעות פרסום בוואטסאפ")
    if status == "failed" and code == "131042":
        with _Db() as cur:
            cur.execute("UPDATE broadcast_campaigns SET status = 'sending' WHERE id = %s AND status = 'done';", (cid,))
        _stop(cid, owner, _HINTS[code])
