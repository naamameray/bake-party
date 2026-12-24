"""Dad's WhatsApp bot for messages to customers. A separate number from the product bot.

He shares contacts from his phone with the bot, writes what to send, sees a preview and presses "לשלוח".
The bot sends it as a template approved by Meta. Anyone can answer "הסר" and is never written to again, even if
their contact is shared a second time; only they themselves can join back.

There are three kinds of messages:
- A thank-you after a purchase ("תודה"), to everyone he shared who didn't ask to be removed. The owner decided it
  needs no agreement in advance. Its text is fixed, with no offer in it. The owner chose to add the links page.
- A holiday greeting ("חג שמח..."), in his own words, only to people who agreed to more messages.
- A promotion, with whatever he writes, only to people who agreed to get promotions (Israeli Communications Law, section 30A).

A greeting or a promotion can have one photo. Meta approves a separate template for that, with the same text and an image
header: the same name with "_photo" at the end (shop_greeting_photo, shop_update_photo).

A customer who writes to the bot is asked what they need, picks a line from a list, and gets only that answer. Only
someone who asks to talk to the shop is passed on, to all the owners. The bot never
writes first by itself.

Same webhook address as the product bot. Off until these are set in Railway:
  BROADCAST_PHONE_NUMBER_ID  the Phone number ID of this bot's own number
  BROADCAST_OWNERS           who may send, e.g. "0541234567,0529876543"
Only when the number belongs to another Meta app: BROADCAST_TOKEN and BROADCAST_APP_SECRET (otherwise WHATSAPP_*).
Optional: BROADCAST_TEMPLATE (default shop_update), BROADCAST_THANKS_TEMPLATE (shop_thanks_links once Meta
approved it, until then shop_thanks), BROADCAST_WABA_ID (the WhatsApp account, to follow what Meta approves),
BROADCAST_GREETING_TEMPLATE (shop_greeting), BROADCAST_TEMPLATE_LANG (he), BROADCAST_DAILY_LIMIT (250,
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
# The same for the thank-you template, which has no variable, and a quick-reply button "הסר". No offer in it: that would make it an ad
THANKS_BODY = ("שלום, כאן Bake & Party מגבעת שמואל.\nתודה שקניתם אצלנו! שמחנו לראות אתכם.\n\n"
               "לא רוצים לקבל מאיתנו הודעות? לוחצים על הכפתור הסר.")

# Used by itself once Meta approves it (shop_thanks_links); until then the one above
THANKS_LINKS_BODY = THANKS_BODY.replace("\n\nלא רוצים", "\n\nלכל שאלה, כל הקישורים שלנו כאן: www.bakeparty.co.il/links\n\nלא רוצים")

GREETING_BODY = "שלום, כאן Bake & Party מגבעת שמואל.\n{{1}}\n\nלא רוצים לקבל מאיתנו הודעות? לוחצים על הכפתור הסר."
BUTTON = "\n[ הסר ]"                      # how the template's button looks in the preview
THANKS_LABEL = "תודה על הקנייה"

HELP = ("היי! אני שולח הודעות ללקוחות שלך 📣\n\n"
        "🙏 *תודה על קנייה:* משתפים איתי את איש הקשר של הלקוח (📎 ← איש קשר, אפשר כמה ביחד), או כותבים רק את המספר, ואני מכין הודעת תודה.\n"
        "🕎 *ברכה לחג:* כותבים אותה במילים שלכם, למשל: חג שמח לכל הלקוחות שלנו!\n"
        "🎉 *מבצע או עדכון:* כותבים לי מה לשלוח.\n"
        "📷 *עם תמונה:* שולחים לי תמונה, ובכיתוב שלה מה לכתוב בברכה או במבצע.\n"
        "ברכות ומבצעים יוצאים רק למי שהסכים לקבל עוד הודעות.\n\n"
        "תמיד אני מראה קודם איך זה ייראה, ורק אחרי לחיצה על \"לשלוח\" זה יוצא.\n\n"
        "עוד מילים שאני מבין:\n"
        "• *רשימה*: כל אנשי הקשר, שמות ומספרים\n"
        "• *מצב*: מה קרה עם ההודעה האחרונה\n"
        "• *קישור*: קישור שלקוחות נרשמים דרכו לבד\n"
        "• *הסר 0541234567*: להוריד מישהו מהרשימה\n"
        "• *עצור* / *המשך*: לעצור שליחה באמצע, או להמשיך אותה")

SCHEMA = """
    CREATE TABLE IF NOT EXISTS broadcast_contacts (
        phone          TEXT PRIMARY KEY,                  -- international digits, 972541234567
        name           TEXT,
        consent        TEXT NOT NULL DEFAULT 'pending',   -- to greetings and promotions: pending / yes / no ('no': asked to be removed, gets nothing at all)
        consent_source TEXT,                              -- who said so and how, kept as proof
        consent_at     TIMESTAMPTZ,
        batch          TEXT,                              -- the message this contact was shared in
        wa_user_id     TEXT,                              -- WhatsApp's id, for people who hide their number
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
    ALTER TABLE broadcast_contacts ADD COLUMN IF NOT EXISTS thanks_due BOOLEAN NOT NULL DEFAULT FALSE;  -- shared since their last thank-you
    ALTER TABLE broadcast_campaigns ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'promo';        -- promo / greeting / thanks
    ALTER TABLE broadcast_campaigns ADD COLUMN IF NOT EXISTS image TEXT;                                -- WhatsApp's id of the photo, kept there for 30 days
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
          "132012": "התבנית במטא שונה מזו שבקוד (עם תמונה או בלי)",
          "131037": "מטא עוד לא אישרה את השם של הבוט, ולכן הוא לא יכול לשלוח",
          "132015": "מטא השהתה את התבנית", "132016": "מטא חסמה את התבנית"}

WABA_ID = "1072279995265468"      # the bot's WhatsApp account in Meta
_META = {"APPROVED": "✅ אושר", "AVAILABLE_WITHOUT_REVIEW": "⏳ עוד לא אושר סופית", "PENDING": "⏳ בבדיקה", "PENDING_REVIEW": "⏳ בבדיקה",
         "REJECTED": "❌ נדחה", "DECLINED": "❌ נדחה", "PAUSED": "⏸️ הושהה", "DISABLED": "❌ נחסם", "EXPIRED": "❌ פג תוקף", "NONE": "❌ לא הוגש לבדיקה"}
_META_NAMES = {"name": "השם של הבוט", "new_name": "השם החדש של הבוט", "shop_thanks": "הודעת התודה", "shop_thanks_links": "הודעת התודה עם הקישור", "shop_greeting": "ברכה לחג",
               "shop_greeting_photo": "ברכה עם תמונה", "shop_update": "מבצע", "shop_update_photo": "מבצע עם תמונה"}

_LOCK_KEY = 7203155               # Postgres advisory lock: one sender at a time, also during a deploy
_deps = {}


def setup(get_conn, request, upload, number, log, alert, tell, site, shop):
    """get_conn: a new database connection. request(method, url, body, token=): a Graph API call. upload(name, bytes, phone_id=, token=): a file to WhatsApp, returns its id. number: phone -> digits.
    log: the notification log. alert(text, subject): tells the shop's manager when sending is stuck. tell(missed, reached, text, subject): another way
    to the owners this bot couldn't reach. site: https://... shop(): address, phone, today, hours."""
    _deps.update(get_conn=get_conn, request=request, upload=upload, number=number, log=log, alert=alert, tell=tell, site=site, shop=shop)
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
    # The "+" matters: without it Meta may add the country code of the bot's own number, which isn't Israeli
    body = {"messaging_product": "whatsapp", **body, "to": "+" + body["to"].lstrip("+")}
    return _deps["request"]("POST", f"{GRAPH}/{phone_id()}/messages", body, token=_token())


def _say(to, text, buttons=None, image=None, rows=None):
    """A free-text message: only inside the 24 hours after that person wrote. buttons: [(id, title)]. image: shown above the buttons.
    rows: [(id, title, description)], up to 10, in a list that opens with a tap."""
    body = {"to": to, "type": "text", "text": {"body": text[:4000]}}
    if buttons:
        body = {"to": to, "type": "interactive", "interactive": {
            "type": "button", "body": {"text": text[:1024]},
            "action": {"buttons": [{"type": "reply", "reply": {"id": i, "title": t}} for i, t in buttons]}}}
        if image:
            body["interactive"]["header"] = {"type": "image", "image": {"id": image}}
    if rows:                                              # WhatsApp's limits: title 24 characters, description 72, button 20
        body = {"to": to, "type": "interactive", "interactive": {
            "type": "list", "body": {"text": text[:1024]},
            "action": {"button": "לבחירה", "sections": [{"rows": [{"id": i, "title": t, "description": d} for i, t, d in rows]}]}}}
    try:
        _post(body)
        return True
    except Exception as e:
        code, why = _error(e)
        _deps["log"]("whatsapp", _mask(to), "בוט ההודעות: " + text[:40], False, f"{code} {why}")
        if code == "131037":
            with _Db() as cur:
                cur.execute("INSERT INTO settings (key, value) VALUES ('broadcast_blocked', '1') ON CONFLICT (key) DO NOTHING;")
        return False


def _check_blocked():
    """While Meta blocks the bot until its name is approved: tries to write to the owners. Meta's own status fields don't say
    reliably that sending works, so the first message that goes through is the news. Quiet while it fails."""
    with _Db() as cur:
        cur.execute("SELECT 1 FROM settings WHERE key = 'broadcast_blocked';")
        if not cur.fetchone():
            return
    sent = False
    for o in _owners_here():
        try:
            _post({"to": o, "type": "text", "text": {"body": "✅ מטא הסירה את החסימה, ואני שוב יכול לשלוח ולענות."}})
            sent = True
        except Exception:
            pass
    if sent:
        with _Db() as cur:
            cur.execute("DELETE FROM settings WHERE key = 'broadcast_blocked';")


def _thanks():
    """(the template's name, its text) of the thank-you."""
    name = os.environ.get("BROADCAST_THANKS_TEMPLATE", "").strip()
    if not name:
        with _Db() as cur:
            cur.execute("SELECT 1 FROM settings WHERE key = 'broadcast_meta:shop_thanks_links' AND value = 'APPROVED';")
            name = "shop_thanks_links" if cur.fetchone() else "shop_thanks"
    return name, THANKS_LINKS_BODY if name == "shop_thanks_links" else THANKS_BODY


def _template(to, kind, text, image=None):
    env, default = ("BROADCAST_GREETING_TEMPLATE", "shop_greeting") if kind == "greeting" else ("BROADCAST_TEMPLATE", "shop_update")
    t = {"name": _thanks()[0] if kind == "thanks" else (os.environ.get(env, "").strip() or default) + ("_photo" if image else ""),
         "language": {"code": os.environ.get("BROADCAST_TEMPLATE_LANG", "").strip() or "he"}}
    if kind != "thanks":
        t["components"] = [{"type": "body", "parameters": [{"type": "text", "text": text}]}]
        if image:
            t["components"].insert(0, {"type": "header", "parameters": [{"type": "image", "image": {"id": image}}]})
    return {"to": to, "type": "template", "template": t}


def _agreed(kind):
    """The consent values that allow this kind of message."""
    return ["yes", "pending"] if kind == "thanks" else ["yes"]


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
                c.execute("SELECT id, kind, text, image, created_by FROM broadcast_campaigns WHERE status = 'sending' ORDER BY id LIMIT 1;")
                camp = c.fetchone()
            if not camp or not _send_campaign(*camp, wait=wait):
                return
    finally:
        lock.close()                                      # closing the connection releases the lock


def _send_campaign(cid, kind, text, image, owner, wait):
    """True when this campaign ended and the next one may start; False to leave the rest for later."""
    failures = 0
    while True:
        with _Db() as cur:
            cur.execute("SELECT status FROM broadcast_campaigns WHERE id = %s;", (cid,))
            if cur.fetchone()[0] != "sending":            # he wrote "עצור"
                return True
            cur.execute("""UPDATE broadcast_recipients r SET status = 'skipped', error = 'הוסר מהרשימה'
                           WHERE campaign_id = %s AND status = 'pending' AND NOT EXISTS
                             (SELECT 1 FROM broadcast_contacts c WHERE c.phone = r.phone AND c.consent = ANY(%s));""", (cid, _agreed(kind)))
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
            wamid = ((_post(_template(phone, kind, text, image)).get("messages") or [{}])[0]).get("id")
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
        if status in ("sent", "unknown"):
            cur.execute("""UPDATE broadcast_contacts SET thanks_due = FALSE WHERE phone = %s
                           AND (SELECT kind FROM broadcast_campaigns WHERE id = %s) = 'thanks';""", (phone, cid))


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
        _safely(_check_meta)
        _safely(_check_blocked)
        _safe_send()


def _check_meta():
    """What Meta says about the bot's name and templates. The owner is told when something changes."""
    waba = os.environ.get("BROADCAST_WABA_ID", "").strip() or WABA_ID
    try:
        me = _deps["request"]("GET", f"{GRAPH}/{phone_id()}?fields=name_status,new_name_status", token=_token())
        found = {"name": me.get("name_status") or "NONE"}
        if me.get("new_name_status"):                     # only while a change of name is waiting or was just decided
            found["new_name"] = me["new_name_status"]
        for t in _deps["request"]("GET", f"{GRAPH}/{waba}/message_templates?fields=name,status&limit=100", token=_token()).get("data") or []:
            if t.get("name") in _META_NAMES:
                found[t["name"]] = t.get("status") or ""
        found["error"] = ""
    except Exception as e:
        found = {"error": " ".join(_error(e))[:200]}
    news = []
    with _Db() as cur:
        for name, status in found.items():
            cur.execute("SELECT 1 FROM settings WHERE key = %s;", (f"broadcast_meta:{name}",))
            known = cur.fetchone()
            cur.execute("""INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                           WHERE settings.value <> EXCLUDED.value RETURNING 1;""", (f"broadcast_meta:{name}", status))
            if cur.fetchone() and name != "error" and status != "AVAILABLE_WITHOUT_REVIEW" and (
                    known or name == "name" or not status.startswith("PENDING")):
                news.append(f"{_META_NAMES[name]}: {_META.get(status, status)}")
            elif name == "error" and status and cur.rowcount:
                _deps["log"]("whatsapp", "בוט ההודעות", "בדיקה מה מטא אישרה", False, status)
    if news:
        _deps["alert"]("📋 עדכון ממטא על בוט ההודעות:\n" + "\n".join(news), "עדכון ממטא על בוט ההודעות")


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
    """people: [(name, [phones])]: customers who bought. Shows him the thank-you for everyone still waiting for one."""
    good, removed, no_phone = set(), [], []
    with _Db() as cur:
        for name, phones in people:
            nums = list(dict.fromkeys(n for n in map(_mobile, phones) if n))
            if not nums:
                no_phone.append(name or "ללא שם")
                continue
            phone = nums[0]                               # one message per person, even with two numbers
            cur.execute("""INSERT INTO broadcast_contacts (phone, name, batch, thanks_due) VALUES (%s, %s, %s, TRUE)
                           ON CONFLICT (phone) DO UPDATE SET name = COALESCE(EXCLUDED.name, broadcast_contacts.name),
                             thanks_due = TRUE, batch = EXCLUDED.batch
                           RETURNING consent;""", (phone, (name or "").strip()[:80] or None, batch))
            if cur.fetchone()[0] == "no":
                removed.append(name or phone)
            else:
                good.add(phone)
    lines = []
    if good:
        lines.append(f"📇 קיבלתי {len(good)} אנשי קשר." if len(good) > 1 else "📇 קיבלתי איש קשר אחד.")
    if removed:
        lines.append("ביקשו הסרה, ולכן לא אשלח להם: " + ", ".join(removed[:10]) + ("..." if len(removed) > 10 else "") + ".")
    if no_phone:
        lines.append("בלי מספר נייד: " + ", ".join(no_phone[:10]) + ("..." if len(no_phone) > 10 else "") + ".")
    if not good:
        return _say(owner, "\n".join(lines) or "לא מצאתי כאן מספרי טלפון.")
    _draft(owner, "thanks", THANKS_LABEL, "\n".join(lines), batch)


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


def _list(owner):
    """Everyone the bot knows, newest first, in as many messages as it takes."""
    with _Db() as cur:
        cur.execute("SELECT consent, name, phone FROM broadcast_contacts ORDER BY created_at DESC, phone;")
        people = cur.fetchall()
    if not people:
        return _say(owner, "עוד אין אנשי קשר. משתפים איתי איש קשר, או כותבים לי מספר.")
    lines = [f"👥 {len(people)} אנשי קשר"]
    for consent, title in (("yes", "✅ הסכימו גם לברכות ולמבצעים"), ("pending", "🙏 מקבלים רק תודה"), ("no", "🚫 ביקשו הסרה")):
        group = [(name, phone) for c, name, phone in people if c == consent]
        if group:
            lines += ["", f"*{title} ({len(group)}):*"]
            lines += [f"• {' '.join((name or 'ללא שם').split())}: {_local(phone)}" for name, phone in group]
    part = ""
    for line in lines:
        if len(part) + len(line) > 3500:                  # WhatsApp takes up to 4096 characters in a message
            if not _say(owner, part):
                return
            part = ""
        part += line + "\n"
    _say(owner, part.strip())


def _local(phone):
    return f"0{phone[3:5]}-{phone[5:]}" if phone.startswith("972") else "+" + phone


# --- What he writes ---

def _one_line(text):
    """Meta doesn't accept line breaks or runs of spaces inside a template's variable."""
    out = ""
    for line in (re.sub(r"\s+", " ", l).strip() for l in (text or "").splitlines()):
        if line:
            out += ((" " if out[-1] in ".,:;!?" else " · ") if out else "") + line
    return out


_photos = {}                      # owner -> (WhatsApp's id of the photo he just sent, when): it goes with the next message he writes


def _take_photo(owner):
    image, at = _photos.pop(owner, (None, 0))
    return image if time.time() - at < 1800 else None


def _owner_photo(owner, media, msg_id):
    try:
        info = _deps["request"]("GET", f"{GRAPH}/{media['id']}", token=_token())
        data = _deps["request"]("GET", info["url"], raw=True, token=_token())
        # Uploaded again: the id of a photo someone sent us expires after a week
        ext = "png" if "png" in (info.get("mime_type") or "") else "jpg"
        image = _deps["upload"](f"photo.{ext}", data, phone_id=phone_id(), token=_token())
    except Exception as e:
        _deps["log"]("whatsapp", "בוט ההודעות", "קבלת תמונה", False, " ".join(_error(e)))
        return _say(owner, "לא הצלחתי לקבל את התמונה. לשלוח אותה שוב?")
    _photos[owner] = (image, time.time())
    if (media.get("caption") or "").strip():
        return _owner_text(owner, media["caption"], msg_id)
    _say(owner, "📷 קיבלתי את התמונה. מה לכתוב איתה? (תמונה אחת בכל הודעה)")


def _draft(owner, kind, text, intro="", batch=None):
    """intro: shown above the preview. batch: contacts he just shared, who can also be marked as agreeing to promotions."""
    thanks = kind == "thanks"
    text = _one_line(text)
    if len(text) > MAX_TEXT:
        return _say(owner, f"ההודעה ארוכה מדי ({len(text)} תווים). אפשר עד {MAX_TEXT}. לקצר ולשלוח לי שוב?")
    image = _take_photo(owner)
    if thanks and image:
        image, intro = None, (intro + "\n" if intro else "") + "הודעת התודה קבועה ויוצאת בלי תמונה."
    with _Db() as cur:
        _, pending, _ = _audience(cur)
        # A thank-you goes to whoever was shared since their last one, not to the whole list each time
        cur.execute("SELECT phone FROM broadcast_contacts WHERE consent = ANY(%s) AND (thanks_due OR NOT %s);", (_agreed(kind), thanks))
        phones = [r[0] for r in cur.fetchall()]
        if phones:
            cur.execute("UPDATE broadcast_campaigns SET status = 'cancelled' WHERE status = 'draft' AND created_by = %s;", (owner,))
            cur.execute("INSERT INTO broadcast_campaigns (kind, text, image, created_by) VALUES (%s, %s, %s, %s) RETURNING id;", (kind, text, image, owner))
            cid = cur.fetchone()[0]
            # The list is fixed now, so what he approves is what goes out
            cur.executemany("INSERT INTO broadcast_recipients (campaign_id, phone) VALUES (%s, %s);", [(cid, p) for p in phones])
    n = len(phones)
    if not n:
        if thanks:
            return _say(owner, "אין כרגע למי לשלוח תודה: כולם כבר קיבלו. אחרי קנייה משתפים איתי את איש הקשר של הלקוח.")
        more = f" יש {pending} אנשי קשר שלא סומנו כמסכימים, ולהם אפשר לשלוח רק *תודה*." if pending else ""
        return _say(owner, "עוד אין ברשימה לקוחות שהסכימו לקבל עוד הודעות." + more + "\n\n" + _join_help())
    who = f"ל-{n} לקוחות" if n > 1 else "ללקוח אחד"
    if thanks:
        who += " שעוד לא קיבלו תודה על הקנייה" if n > 1 else " שעוד לא קיבל תודה על הקנייה"
    days = f", ב-{-(-n // _daily_limit())} ימים" if n > _daily_limit() else ""
    body = (_thanks()[1] if kind == "thanks" else GREETING_BODY if kind == "greeting" else TEMPLATE_BODY).replace("{{1}}", text)
    buttons = [(f"send:{cid}", "✅ לשלוח"), (f"cancel:{cid}", "❌ לבטל")]
    if batch:
        buttons.append((f"agree:{batch}", "הסכימו לעוד הודעות"))
    _say(owner, (intro + "\n\n" if intro else "") + f"כך זה ייראה:\n\n{body}{'' if kind == 'promo' else BUTTON}\n\n———\nיישלח {who}{days}. עלות: {'עד ' if thanks else ''}בערך ${max(n * PRICE_USD, 0.01):.2f}. לשלוח?", buttons, image)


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


_THANKS = re.compile(r"תודה (רבה )?(ש|על )")
_GREETING = re.compile(r"חג .{0,20}שמח|חנוכה שמח|פורים שמח|פסח (כשר|שמח)|שנה טובה|שנה מתוקה|חתימה טובה|מועדים לשמחה|חג אורים|עצמאות שמח|שבת שלום|שבוע טוב")
_OFFER = re.compile(r"\d|₪|%|מבצע|הנחה|קופון|מתנה|חדש|בואו|http|www", re.I)


def _owner_text(owner, text, msg_id):
    text = (text or "").strip()
    word = re.sub(r"[\s.!?*\"']+", " ", text).strip()
    if not word:
        return _say(owner, HELP)
    if word in ("עזרה", "היי", "הי", "שלום", "תפריט", "בוקר טוב", "ערב טוב"):
        return _say(owner, HELP)
    if word in ("רשימה", "כמה", "לקוחות"):
        return _list(owner)
    if _GREETING.search(text) and not _OFFER.search(text):
        return _draft(owner, "greeting", text)
    if word == "תודה" or _THANKS.match(text) and len(text) <= 80 and not _OFFER.search(text):
        return _draft(owner, "thanks", THANKS_LABEL)   # his own words of thanks also become the fixed text, shown in the preview
    if word == "מצב":
        return _status(owner)
    if word == "קישור":
        return _say(owner, _join_help())
    if word in ("שלח", "לשלוח", "תשלח", "כן", "מאשר", "אישור", "בטל", "לבטל", "לא"):
        c = _last(owner, ["draft"])
        if word in ("בטל", "לבטל", "לא") and _take_photo(owner) and not c:
            return _say(owner, "ביטלתי. לא נשלח כלום.")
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
    # Only numbers, one or several (also "תודה 054-1234567"): the quick way to thank someone who isn't saved
    parts = [p.strip() for p in re.split(r"[,\n]+", re.sub(r"^תודה\s*(?:ל-?)?\s*(?=[+\d])", "", text)) if p.strip()]
    if all(re.fullmatch(r"\+?\d[\d\s()-]{8,16}", p) for p in parts):
        return _add_contacts(owner, [(None if _mobile(p) else p, [p]) for p in parts], msg_id)
    m = re.fullmatch(r"(?:הוסף|תוסיף|להוסיף)\s+(.*?)\s*(\+?\d[\d\s()-]{8,})", text)
    if m:
        return _add_contacts(owner, [(m.group(1), [m.group(2)])], msg_id)
    _draft(owner, "promo", text)


def _cancel(owner, cid):
    with _Db() as cur:
        cur.execute("UPDATE broadcast_campaigns SET status = 'cancelled' WHERE id = %s AND created_by = %s AND status = 'draft' RETURNING kind;", (cid, owner))
        ok = cur.fetchone()
        if ok and ok[0] == "thanks":                      # they don't join the next thank-you; sharing them again brings them back
            cur.execute("""UPDATE broadcast_contacts SET thanks_due = FALSE WHERE phone IN
                           (SELECT phone FROM broadcast_recipients WHERE campaign_id = %s);""", (cid,))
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
                           WHERE batch = %s AND consent = 'pending';""", (f"אישור של {_mask(owner)} שהלקוח הסכים לברכות ולפרסומות", arg))
            n = cur.rowcount
        return _say(owner, (f"👍 סימנתי ש-{n} הסכימו לקבל גם ברכות ומבצעים." if n else "הם כבר מסומנים 🙂")
                    + (" הודעת התודה עוד מחכה ללחיצה על \"לשלוח\"." if _last(owner, ["draft"]) else ""))


# --- What customers write ---

_OUT = re.compile(r"הסר|הסיר|תסיר|להסיר|תוריד|הורד|תפסיק|הפסיק|לא רוצה|לא מעוני|stop|unsubscribe|remove", re.I)


# What a customer can pick from: (id, title, description)
MENU = [("sugar", "🖼️ דף סוכר", "הדפסת תמונה לעוגה"),
        ("hours", "🕒 שעות פתיחה", "היום ובשאר השבוע"),
        ("address", "📍 כתובת וניווט", "איך מגיעים לחנות"),
        ("prices", "💰 מחירים ומוצרים", "כל מה שיש בחנות"),
        ("order", "🛒 הזמנה", "איסוף מהחנות או משלוח"),
        ("contact", "📞 טלפון ומייל", "להתקשר או לשלוח מייל"),
        ("talk", "💬 לדבר איתנו", "נחזור אליך בוואטסאפ")]
_HELLO = re.compile(r"(?:היי+|הי|הלו|אהלן|שלום( לכם)?|תפריט|בוקר (טוב|אור)|צהריים טובים|ערב טוב|לילה טוב|מה (נשמע|שלומכם|קורה)|hi|hello|hey|[\s,?🙂😊👋🏻🏼🏽🏾🏿])+", re.I)
_BYE = re.compile(r"(?:תודה( רבה)?( לכם)?|מעולה|סבבה|אוקיי?|[\s,❤️💛🙏🏻🏼🏽🏾🏿👍😊🥰])+")
_HOURS = re.compile(r"שעות|פתוח|סגור|עד מתי")
_ADDRESS = re.compile(r"כתובת|איפה (אתם|החנות)|איך מגיעים")
_SUGAR = re.compile(r"ד[ףפ]י? סוכר|הדפס|להדפיס")
_PRICES = re.compile(r"מחיר|כמה (זה )?עול")
_TALK = re.compile(r"נציג|לדבר (עם|אית)|בן ?אדם|תתקשר|תחזרו|שתחזרו|חזרו אל")
WINDOW = 23.5 * 3600              # WhatsApp delivers a free text only within 24 hours of that person's last message
MAX_ANSWERS = 15                  # automatic answers a day to one customer, so two bots can't talk to each other forever
_talks = {}                       # customer -> {"at", "answers", "talking": asked to talk to the shop, "wrote": what he wrote before asking}
_forwarded = {}                   # customer -> [when, how many messages were passed on since]


def _pass_on(phone, name, text):
    """Nobody reads this number's chats, so the owners get what the customer wrote (up to 20 messages a day from each)."""
    now = time.time()
    f = _forwarded.get(phone)
    if not f or now - f[0] > 86400:
        f = _forwarded[phone] = [now, 0]
    f[1] += 1
    if f[1] <= 20:
        _tell_owners(f"💬 {name or 'לקוח'} רוצה לדבר איתכם:\n{(text or 'תמונה או הקלטה')[:500]}\n\nלענות מהוואטסאפ שלך: https://wa.me/{phone}",
                     "לקוח רוצה לדבר איתכם")


def _owners_here():
    """The owners who wrote to this bot in the last day, so it may write to them freely."""
    with _Db() as cur:
        cur.execute("SELECT key FROM settings WHERE key LIKE 'broadcast_last_in:%%' AND value::numeric > %s;", (time.time() - WINDOW,))
        here = {k.split(":")[1] for k, in cur.fetchall()}
    return [o for o in owners() if o in here]


def _tell_owners(text, subject):
    """From this bot, to each owner who wrote to it in the last day. main.py finds another way to reach the others."""
    reached = [o for o in _owners_here() if _say(o, text)]
    _deps["tell"]([o for o in owners() if o not in reached], reached, text, subject)


def _customer(phone, text, name=None, pick=None):
    if _OUT.search(text or ""):
        _remove(phone, "הלקוח ביקש הסרה בהודעה")
        return _say(phone, "הוסרת מהרשימה ולא יישלחו אליך עוד הודעות. אפשר לחזור בכל רגע במילה: הצטרפות")
    clean = re.sub(r"[\s.!]+", " ", text or "").strip()
    if clean in ("הצטרפות", "להצטרף", "הצטרף", JOIN_TEXT):
        with _Db() as cur:
            cur.execute("""INSERT INTO broadcast_contacts (phone, consent, consent_source, consent_at) VALUES (%s, 'yes', %s, NOW())
                           ON CONFLICT (phone) DO UPDATE SET consent = 'yes', consent_source = EXCLUDED.consent_source, consent_at = NOW();""",
                        (phone, "הלקוח נרשם בעצמו: " + clean))
        return _say(phone, "נרשמת לעדכונים ומבצעים מ-Bake & Party 🎉\nלהסרה בכל רגע כותבים: הסר")
    now = time.time()
    for p in [p for p, t in _talks.items() if now - t["at"] > 86400]:
        _talks.pop(p, None)
    talk = _talks.setdefault(phone, {"at": now, "answers": 0, "talking": False, "wrote": []})

    def answer(text, **kw):
        talk["answers"] += 1
        if talk["answers"] <= MAX_ANSWERS:
            _say(phone, text, **kw)

    def info(*topics):
        answer("\n\n".join(_info(t) for t in topics) + f"\n\n———\nאם תרצו משהו נוסף, כל הקישורים שלנו כאן:\n{_deps['site']}/links",
               buttons=[("talk", "💬 לדבר איתנו"), ("menu", "📋 עוד אפשרויות")])

    if pick == "menu":
        return answer("במה עוד אפשר לעזור?", rows=MENU)
    if pick and pick != "talk":
        return info(pick)
    if not pick:
        if _HELLO.fullmatch(clean):
            return answer("היי, כאן Bake & Party 🎂\nבמה אפשר לעזור?", rows=MENU)
        if _BYE.fullmatch(clean):
            return answer("בשמחה! 💛")
        if talk["talking"]:
            return _pass_on(phone, name, text)
        talk["wrote"] = (talk["wrote"] + [text or "תמונה או הקלטה"])[-5:]     # goes to the owners only if he asks to talk
    if pick == "talk" or _TALK.search(clean):
        wrote, talk["wrote"], talk["talking"] = talk["wrote"], [], True
        _pass_on(phone, name, "\n".join(wrote) or "(עוד לא כתב במה מדובר)")
        return answer("העברנו את ההודעה שלך ונחזור אליך 💛\nאפשר להוסיף כאן עוד פרטים." if wrote else
                      "בשמחה! נחזור אליך 💛\nאפשר לכתוב כאן במה מדובר, וזה יעבור אלינו.")
    topics = [t for t, words in (("sugar", _SUGAR), ("prices", _PRICES), ("hours", _HOURS), ("address", _ADDRESS)) if words.search(clean)]
    if topics and len(clean) <= 100:
        return info(*topics[:2])
    answer("היי, כאן Bake & Party 🎂\nבמה אפשר לעזור?\n\nכדי שנענה לך אישית, בוחרים ברשימה \"לדבר איתנו\", ומה שכתבת יעבור אלינו.", rows=MENU)


def _info(topic):
    """The answer to one line of the list."""
    shop, site = _deps["shop"](), _deps["site"]
    if topic == "sugar":
        return ("🖼️ *הדפסה על דף סוכר*\n"
                + (f"שולחים את התמונה ואת הגודל של העוגה למייל (לא כאן בצ'אט):\n{shop['email']}\n\n" if shop["email"]
                   else f"לפרטים מתקשרים: {shop['phone']}\n\n")          # WhatsApp makes the address a link that opens a new email
                + f"איך מניחים את הדף על העוגה:\n{site}/guide/sugar-sheet")
    if topic == "hours":
        return f"🕒 *שעות פתיחה*\nהיום: {shop['today']}\n\n{shop['hours']}"
    if topic == "address":
        return f"📍 *הכתובת שלנו*\n{shop['address']}\n\nלניווט:\n{shop['map']}"
    if topic == "prices":
        return f"💰 *מחירים ומוצרים*\nכל המוצרים והמחירים באתר:\n{site}"
    if topic == "order":
        return f"🛒 *הזמנה*\nלאיסוף מהחנות, מזמינים באתר:\n{site}" + (f"\n\nלמשלוח עד הבית, מזמינים בוולט:\n{shop['wolt']}" if shop["wolt"] else "")
    return f"📞 *טלפון ומייל*\n{shop['phone']}" + (f"\n{shop['email']}" if shop["email"] else "")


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
    names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in value.get("contacts") or []}
    for m in messages:
        _safely(_handle_message, m, names.get(m.get("from")))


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


def _picked(m):
    """What a customer tapped: a line of the list, or a button under an answer."""
    tap = m.get("interactive") or {}
    tap = (tap.get("list_reply") or tap.get("button_reply") or {}).get("id")
    return tap if tap in ["menu"] + [i for i, _, _ in MENU] else None


def _handle_message(m, name=None):
    phone = _sender(m.get("from"), m.get("from_user_id"))
    if not phone:
        return _deps["log"]("whatsapp", "בוט ההודעות", "הודעה ממספר מוסתר", False, "לא ידוע מי כתב, ולכן לא טופל")
    kind = m.get("type")
    text = (m.get("text") or {}).get("body") if kind == "text" else (m.get("button") or {}).get("text") if kind == "button" else ""
    if phone not in owners():
        return None if kind in ("reaction", "system") else _customer(phone, text, name, _picked(m))
    with _Db() as cur:                                    # so we know if a message can reach him now
        cur.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;",
                    (f"broadcast_last_in:{phone}", str(int(time.time()))))
    if kind == "contacts":
        people = [((c.get("name") or {}).get("formatted_name"), [p.get("wa_id") or p.get("phone") for p in c.get("phones") or []])
                  for c in m.get("contacts") or []]
        return _add_contacts(phone, people, m.get("id"))
    if kind == "interactive":
        return _owner_button(phone, ((m.get("interactive") or {}).get("button_reply") or {}).get("id"))
    if kind == "text":
        return _owner_text(phone, text, m.get("id"))
    if kind == "image":
        return _owner_photo(phone, m.get("image") or {}, m.get("id"))
    if kind not in ("reaction", "system"):
        _say(phone, "אני שולח ללקוחות רק טקסט ותמונות, בלי סרטונים, קבצים או הקלטות. לכתוב לי את ההודעה?")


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
