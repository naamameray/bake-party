from fastapi import FastAPI, HTTPException, Depends, Header, UploadFile, File, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel
from datetime import datetime, date, time, timedelta, timezone
import json
import threading
from zoneinfo import ZoneInfo

ISRAEL_TZ = ZoneInfo('Asia/Jerusalem')
from typing import Optional, List
from collections import defaultdict
import hashlib
import hmac
import secrets
import time as time_module
import os
import io
import re
import uuid
import urllib.parse
import psycopg2

app = FastAPI(title="Bake & Party API")

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.url.scheme == "https":
        # Browsers remember to use HTTPS only for this site for a year
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    if response.headers.get("content-type", "").startswith("text/html"):
        # Content-Security-Policy: the page may only load scripts, styles and frames from the listed places,
        # so injected markup can't pull in a foreign script or send data to a foreign server.
        header = "Content-Security-Policy-Report-Only" if CSP_REPORT_ONLY else "Content-Security-Policy"
        response.headers.setdefault(header, CSP_POLICY)
    return response

# Railway's own domain stays allowed, so the site keeps working if the custom domain has a problem
_RAILWAY_ORIGIN = "https://bake-party-production.up.railway.app"
CSP_POLICY = "; ".join([
    "default-src 'self'",
    # 'unsafe-inline': the pages use inline scripts and onclick handlers. Everything else is blocked.
    "script-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/client",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://accounts.google.com/gsi/style",
    "font-src 'self' https://fonts.gstatic.com data:",
    # Product photos may come from Wolt's image servers and Google profile photos
    "img-src 'self' data: blob: https:",
    f"connect-src 'self' {_RAILWAY_ORIGIN} https://accounts.google.com/gsi/",
    "frame-src https://accounts.google.com/gsi/",
    "worker-src 'self'",
    "manifest-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'self'",
])
# CSP_REPORT_ONLY=1 only reports violations in the browser console instead of blocking (a safe fallback)
CSP_REPORT_ONLY = os.environ.get("CSP_REPORT_ONLY", "").lower() in ("1", "true", "yes")

from fastapi.middleware.gzip import GZipMiddleware
# Compression: the product list drops from ~900KB to ~100KB, so the site loads much faster on phones
app.add_middleware(GZipMiddleware, minimum_size=1000)

# Only our own sites may call the API from a browser. Override with ALLOWED_ORIGINS (comma separated).
_DEFAULT_ORIGINS = ["https://www.bakeparty.co.il", "https://bakeparty.co.il", _RAILWAY_ORIGIN,
                    "http://localhost:8000", "http://127.0.0.1:8000"]
ALLOWED_ORIGINS = [o.strip().rstrip("/") for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()] or _DEFAULT_ORIGINS
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    # Login uses an Authorization header, not cookies, so credentials mode isn't needed
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

DB_CONFIG = {
    "host": os.environ.get("DB_HOST", "localhost"),
    "port": os.environ.get("DB_PORT", "5433"),
    "dbname": os.environ.get("DB_NAME", "bakeshop"),
    "user": os.environ.get("DB_USER", "admin"),
    "password": os.environ.get("DB_PASSWORD", "adminpassword"),
}

try:
    init_conn = psycopg2.connect(**DB_CONFIG)
    init_cur = init_conn.cursor()
    # On an empty database (first deploy) the product tables don't exist yet. Without this the whole setup fails,
    # including users and hours. The schema matches tools/import_data.py.
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS Categories (
            id SERIAL PRIMARY KEY, wolt_id VARCHAR(64) UNIQUE, name VARCHAR(255) NOT NULL,
            parent_id INTEGER REFERENCES Categories(id) ON DELETE SET NULL,
            image_url TEXT, sort_order INTEGER DEFAULT 0
        );
    """)
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS Products (
            id SERIAL PRIMARY KEY, name VARCHAR(500) NOT NULL,
            category_id INTEGER REFERENCES Categories(id) ON DELETE SET NULL,
            price NUMERIC(10,2) NOT NULL DEFAULT 0, stock_quantity INTEGER NOT NULL DEFAULT 0,
            weight_grams INTEGER, units_per_package INTEGER, image_url TEXT, notes TEXT
        );
    """)
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS product_categories (
            product_id INTEGER REFERENCES Products(id) ON DELETE CASCADE,
            category_id INTEGER REFERENCES Categories(id) ON DELETE CASCADE,
            PRIMARY KEY (product_id, category_id)
        );
    """)
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS notes TEXT;")
    # The weight_grams number is in grams, or in ml when size_unit = 'ml' (syrups, colours, essences...)
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS size_unit TEXT NOT NULL DEFAULT 'g';")
    # Added by an employee and waiting for the admin's approval (the employee's name); NULL = approved.
    # Such a product is kept inactive (hidden) until the admin turns it on.
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS pending_by TEXT;")
    # Who added the product (staff user id), for the "what I uploaded" screen
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS created_by INT;")
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS is_on_sale BOOLEAN DEFAULT FALSE;")
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS sale_price NUMERIC(10,2);")
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS sale_label TEXT;")
    # Date added, for the "New in store" row. No default at creation time, so existing products
    # are not all marked as new. Only products added from now on get a date.
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS created_at TIMESTAMP;")
    init_cur.execute("ALTER TABLE Products ALTER COLUMN created_at SET DEFAULT NOW();")
    # Inactive (like Wolt's "inactive"): kept, but not shown or sold on the site, and disabled on Wolt
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS hidden BOOLEAN NOT NULL DEFAULT FALSE;")
    # Manual order of products in the store (drag to arrange in the admin panel). NULL = by id (new products go last).
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS sort_order INTEGER;")
    # When a product was last sent to Wolt in the "new products" file (so it isn't sent again)
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS wolt_exported_at TIMESTAMPTZ;")
    # Purchase data from supplier invoices: cost, barcode and the supplier's item code
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS cost_price NUMERIC(10,2);")
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS cost_updated_at TIMESTAMP;")
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS barcode VARCHAR(40);")
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS supplier_sku VARCHAR(60);")
    # Credit line for a photo taken from an open source (e.g. Open Food Facts, CC BY-SA)
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS image_credit TEXT;")
    # JSON list of colours the customer picks from (edible pens, sugar paste...); NULL = no choice
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS color_options TEXT;")
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS colors_out TEXT;")
    # The owner's weekly second look at what employees added: when she marked it checked
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS staff_reviewed_at TIMESTAMPTZ;")
    # Other names customers search by (comma separated, made by the AI; '' = done and nothing to add)
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS search_terms TEXT;")
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS size_missing BOOLEAN NOT NULL DEFAULT FALSE;")  # chat: weight not on the label
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS image_redo TEXT;")   # chat: original photo to clean again (AI studio was down)
    # chat: the product stays hidden because its photo isn't clean yet. 'only' = nothing else is missing, so it goes
    # live by itself with a clean photo; 'also' = he still has to fill in details. NULL = the photo is fine.
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS photo_wait TEXT;")
    init_cur.execute("""CREATE TABLE IF NOT EXISTS barcode_lookups (    -- web lookups by barcode, so one barcode is searched once
        barcode TEXT PRIMARY KEY, result TEXT, at TIMESTAMPTZ NOT NULL DEFAULT NOW());""")
    # A manufacturer / importer photo found by the barcode, waiting for the admin to pick it or not
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS suggested_image TEXT;")
    init_cur.execute("ALTER TABLE Products ADD COLUMN IF NOT EXISTS suggested_image_source TEXT;")   # JSON: the colours that ran out
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_products_barcode ON Products(barcode);")
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS invoices (
            id             SERIAL PRIMARY KEY,
            supplier       TEXT,
            invoice_number TEXT,
            invoice_date   TEXT,
            file_name      TEXT,
            data           TEXT NOT NULL,
            status         VARCHAR(20) NOT NULL DEFAULT 'draft',
            created_by     INTEGER,
            created_at     TIMESTAMPTZ DEFAULT NOW(),
            applied_by     INTEGER,
            applied_at     TIMESTAMPTZ,
            summary        TEXT
        );
    """)

    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS weekly_hours (
            day_of_week   INTEGER PRIMARY KEY,
            day_name      VARCHAR(20) NOT NULL,
            is_closed     BOOLEAN NOT NULL DEFAULT FALSE,
            opening_time  VARCHAR(5) NOT NULL DEFAULT '09:00',
            closing_time  VARCHAR(5) NOT NULL DEFAULT '18:00'
        );
    """)
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS special_days (
            id            SERIAL PRIMARY KEY,
            holiday_date  DATE UNIQUE NOT NULL,
            title         VARCHAR(255) NOT NULL,
            is_closed     BOOLEAN NOT NULL DEFAULT FALSE,
            opening_time  VARCHAR(5) DEFAULT '09:00',
            closing_time  VARCHAR(5) DEFAULT '18:00',
            note          TEXT
        );
    """)
    day_names = ["ראשון", "שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת"]
    for dow, dname in enumerate(day_names):
        init_cur.execute(
            "INSERT INTO weekly_hours (day_of_week, day_name, is_closed, opening_time, closing_time) "
            "VALUES (%s, %s, FALSE, '09:00', '18:00') ON CONFLICT (day_of_week) DO NOTHING;",
            (dow, dname),
        )
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY, name VARCHAR(150), email VARCHAR(255) UNIQUE NOT NULL,
            phone VARCHAR(50), address TEXT, password_hash TEXT NOT NULL,
            role VARCHAR(20) NOT NULL DEFAULT 'customer', created_at TIMESTAMP DEFAULT NOW()
        );
    """)
    for col in ("phone", "address", "name"):
        init_cur.execute(f"ALTER TABLE users ALTER COLUMN {col} DROP NOT NULL;")

    # --- Roles and account security: customer | employee | admin ---
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT TRUE;")
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT FALSE;")
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS failed_logins INTEGER NOT NULL DEFAULT 0;")
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS locked_until TIMESTAMP;")
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login TIMESTAMP;")
    # Sign in with Google: the Google account id and its profile picture (shown on reviews)
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS google_sub VARCHAR(64);")
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_url TEXT;")
    init_cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uniq_users_google_sub ON users(google_sub) WHERE google_sub IS NOT NULL;")
    # Two-factor authentication (authenticator app). totp_last_step blocks reusing the same code.
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_secret TEXT;")
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_pending TEXT;")
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_enabled BOOLEAN NOT NULL DEFAULT FALSE;")
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_last_step BIGINT;")
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS backup_codes TEXT;")
    # Short-lived "password OK, waiting for the 2FA code" challenges
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS login_challenges (
            token_hash VARCHAR(64) PRIMARY KEY,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            attempts   INTEGER NOT NULL DEFAULT 0,
            expires_at TIMESTAMPTZ NOT NULL
        );
    """)
    # Password reset links: only the token's hash is stored; single use; expire after 30 minutes
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS password_resets (
            token_hash VARCHAR(64) PRIMARY KEY,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            expires_at TIMESTAMPTZ NOT NULL,
            used_at    TIMESTAMPTZ,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
    """)
    init_cur.execute("DELETE FROM password_resets WHERE expires_at < NOW() - INTERVAL '7 days';")
    init_cur.execute("DELETE FROM login_challenges WHERE expires_at < NOW();")
    # Sessions live in the database (not in memory), so a new deploy doesn't log anyone out.
    # Only the token's hash is stored, never the token itself.
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            token_hash VARCHAR(64) PRIMARY KEY,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            expires_at TIMESTAMP NOT NULL,
            created_at TIMESTAMP DEFAULT NOW()
        );
    """)
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);")
    # Audit log: who did what and when. Written only by the server; it can't be edited or deleted from the site.
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS audit_log (
            id          SERIAL PRIMARY KEY,
            actor_id    INTEGER,
            actor_name  VARCHAR(150),
            action      VARCHAR(60) NOT NULL,
            target_type VARCHAR(40),
            target_id   INTEGER,
            details     TEXT,
            created_at  TIMESTAMP DEFAULT NOW()
        );
    """)
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_log_created ON audit_log(created_at DESC);")

    # --- Work hours and pay ---
    # users.hourly_rate is the current rate. Each shift keeps a copy of the rate at clock-in,
    # so a later rate change doesn't alter past shifts. Only an admin changes rates or shifts.
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS hourly_rate NUMERIC(8,2);")
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS shifts (
            id          SERIAL PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            clock_in    TIMESTAMPTZ NOT NULL,
            clock_out   TIMESTAMPTZ,
            hourly_rate NUMERIC(8,2),
            note        TEXT,
            created_by  INTEGER,
            edited_by   INTEGER,
            edited_at   TIMESTAMPTZ,
            created_at  TIMESTAMPTZ DEFAULT NOW()
        );
    """)
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_shifts_user_in ON shifts(user_id, clock_in DESC);")
    # One employee can't have two open shifts at once (also enforced by the database)
    init_cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uniq_open_shift_per_user ON shifts(user_id) WHERE clock_out IS NULL;")

    # --- Web Push. Customers get messages only if notify_consent = TRUE (explicit opt-in) ---
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS notify_consent BOOLEAN NOT NULL DEFAULT FALSE;")
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS notify_consent_at TIMESTAMPTZ;")
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id         SERIAL PRIMARY KEY,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            endpoint   TEXT NOT NULL UNIQUE,
            p256dh     TEXT NOT NULL,
            auth       TEXT NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
    """)
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_push_user ON push_subscriptions(user_id);")

    # --- AI chat protection: temporary block after repeated off-topic messages + a daily limit ---
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS ai_offtopic_streak INTEGER NOT NULL DEFAULT 0;")
    init_cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS ai_blocked_until TIMESTAMP;")
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS ai_usage (
            user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            usage_date    DATE NOT NULL,
            message_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, usage_date)
        );
    """)

    # --- AI chat log: what was asked, what was answered, and by whom (visible to admins) ---
    # Failed attempts are stored too (with the reason), so problems can be diagnosed without digging through logs.
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS ai_chat_log (
            id          SERIAL PRIMARY KEY,
            user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
            message     TEXT NOT NULL,
            reply       TEXT,
            topic       VARCHAR(50),
            on_topic    BOOLEAN,
            status      VARCHAR(30) NOT NULL DEFAULT 'ok',
            error_text  TEXT,
            created_at  TIMESTAMP DEFAULT NOW()
        );
    """)
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_ai_chat_log_created ON ai_chat_log(created_at DESC);")

    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (key VARCHAR(50) PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS social_posts (
            id           SERIAL PRIMARY KEY,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            origin       TEXT NOT NULL DEFAULT 'manual',      -- auto (daily) / manual / review (a customer's kind words)
            status       TEXT NOT NULL DEFAULT 'draft',       -- draft, publishing, published, partial, failed, skipped, replaced
            topic        TEXT,
            product_ids  INT[] NOT NULL DEFAULT '{}',
            caption      TEXT NOT NULL,
            hashtags     TEXT NOT NULL DEFAULT '',
            image_url    TEXT,
            note         TEXT,
            fb_post_id   TEXT, fb_link TEXT,
            ig_media_id  TEXT, ig_link TEXT,
            error        TEXT,
            decided_at   TIMESTAMPTZ,
            decided_by   TEXT
        );
        ALTER TABLE social_posts ADD COLUMN IF NOT EXISTS design TEXT;            -- headline / subline / sticker / colours (JSON)
        ALTER TABLE social_posts ADD COLUMN IF NOT EXISTS media TEXT NOT NULL DEFAULT 'image';   -- image / video
        ALTER TABLE social_posts ADD COLUMN IF NOT EXISTS video_url TEXT;
        ALTER TABLE social_posts ADD COLUMN IF NOT EXISTS video_status TEXT;        -- preview / rendering / ready / failed (Google AI video)
        ALTER TABLE social_posts ADD COLUMN IF NOT EXISTS video_frame_url TEXT;     -- the cheap first-frame preview, approved before paying for the video
        ALTER TABLE social_posts ADD COLUMN IF NOT EXISTS video_error TEXT;
        ALTER TABLE social_posts ADD COLUMN IF NOT EXISTS video_started_at TIMESTAMPTZ;
        ALTER TABLE social_posts ADD COLUMN IF NOT EXISTS channel_status TEXT;      -- pending / sending / sent / failed (the copy the bot sends the owner for her WhatsApp channel)
        ALTER TABLE social_posts ADD COLUMN IF NOT EXISTS channel_at TIMESTAMPTZ;
    """)
    init_cur.execute("""
        INSERT INTO settings (key, value) VALUES ('opening_time','09:00'),('closing_time','18:00'),
        ('delivery_override','auto') ON CONFLICT (key) DO NOTHING;
    """)
    # Once: products whose name gives a volume (מ"ל / ליטר / ml) and no weight get the ml unit. Runs a single time,
    # so a unit changed by hand later is never overwritten.
    init_cur.execute("""
        WITH flag AS (INSERT INTO settings (key, value) VALUES ('size_unit_guessed', '1') ON CONFLICT (key) DO NOTHING RETURNING 1)
        UPDATE Products SET size_unit = 'ml'
        WHERE EXISTS (SELECT 1 FROM flag) AND size_unit = 'g'
          AND name ~* '[0-9.,]+\\s*(מ"ל|מ״ל|מל(?![א-ת])|ml\\M|ליטר|ל'')'
          AND name !~* '[0-9.,]+\\s*(גרם|גר''|ק"ג|ק״ג|קילו|kg\\M|g\\M)';
    """)
    # Store address fix: Yoni Netanyahu 25 (also when an old address, 21 or 23, was saved before)
    init_cur.execute("UPDATE settings SET value = regexp_replace(value, 'יוני נתניהו (21|23)\\M', 'יוני נתניהו 25') "
                     "WHERE key = 'contact_address' AND value ~ 'יוני נתניהו (21|23)\\M';")
    # The shop's new email address (replaces the old one if it was saved in the settings)
    init_cur.execute("UPDATE settings SET value = 'bakeparty2026@gmail.com' WHERE key = 'contact_email' AND lower(trim(value)) = 'pinukimmam@gmail.com';")
    # ... and in product descriptions (the custom sugar sheet asks customers to email their picture there)
    init_cur.execute("UPDATE Products SET notes = regexp_replace(notes, 'pinukimmam@gmail\\.com', 'bakeparty2026@gmail.com', 'gi') "
                     "WHERE notes ILIKE '%pinukimmam@gmail.com%';")

    # The site's WhatsApp buttons open the customer-messages bot (23.12.2026). Once only, so a later change in the panel stays
    init_cur.execute("""UPDATE settings SET value = '15559203504' WHERE key = 'contact_whatsapp'
        AND NOT EXISTS (SELECT 1 FROM settings WHERE key = 'whatsapp_moved_to_bot');""")
    init_cur.execute("INSERT INTO settings (key, value) VALUES ('whatsapp_moved_to_bot', '1') ON CONFLICT (key) DO NOTHING;")

    # --- FAQ, including items that are "discovered" automatically from the chat ---
    # topic_key: a fixed label the AI assigns to every chat question (see _ai_build_context / ai_chat).
    # Once a topic has been asked FAQ_AUTO_PUBLISH_THRESHOLD times, it is published on the site automatically.
    # Questions and answers are written in advance (not raw chat text), to keep the wording accurate.
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS faq_items (
            id          SERIAL PRIMARY KEY,
            topic_key   VARCHAR(50) UNIQUE,
            question    TEXT NOT NULL,
            answer      TEXT NOT NULL,
            hit_count   INTEGER NOT NULL DEFAULT 0,
            published   BOOLEAN NOT NULL DEFAULT FALSE,
            sort_order  INTEGER NOT NULL DEFAULT 0,
            created_at  TIMESTAMP DEFAULT NOW(),
            updated_at  TIMESTAMP DEFAULT NOW()
        );
    """)
    _faq_seed = [
        ("ordering", "איך מזמינים? יש אפשרות להזמין דרך האתר?",
         "כרגע אין באתר מערכת הזמנות עצמאית — האתר מציג לכם מוצרים, מחירים ושעות פתיחה, ואת ההזמנה עצמה סוגרים בשיחת טלפון או הודעת וואטסאפ. אפשר גם להזמין דרך אפליקציית Wolt.",
         True, 1),
        ("delivery", "יש לכם משלוחים? מעל כמה סכום?",
         "כרגע אין משלוחים עד הבית. אפשר להזמין באתר ולאסוף מהחנות (התשלום בחנות באיסוף), או להזמין משלוח דרך וולט.",
         True, 2),
        ("hours", "מה שעות הפעילות שלכם?",
         "השעות המעודכנות תמיד מופיעות בתפריט הצדדי באתר (☰ ← \"שעות פעילות\") — כולל הסטטוס המדויק אם אנחנו פתוחים עכשיו, כי לפעמים יש ימים מיוחדים עם שעות שונות.",
         True, 3),
        ("location", "איפה אתם נמצאים? אפשר להגיע ולבחור בעצמי?",
         "אנחנו חנות פיזית בגבעת שמואל, ושמחים לקבל גם לקוחות שמעדיפים להגיע ולבחור בעצמם, וגם כאלה שמעדיפים לקבל עזרה בבחירה דרך הטלפון או הוואטסאפ. הכתובת המדויקת מופיעה בתפריט הצדדי תחת \"צור קשר\".",
         True, 4),
        ("recommendation", "אפשר לקבל המלצה מה צריך לקנות לעוגה/מסיבה?",
         "בהחלט — יש לנו עוזר/ת AI בצ'אט שיכול/ה להמליץ מה מתאים ולאיזו קטגוריה בחנות לפנות (זמין למשתמשים רשומים, מהתפריט הצדדי ← \"שאל/י את ה-AI שלנו\"). אפשר גם פשוט להתקשר או לשלוח הודעה ונשמח לעזור באופן אישי.",
         True, 5),
        ("sugar_sheets", "יש אפשרות לבדוק גודל דף סוכר לפני שמדפיסים?",
         "כן, פנו אלינו בטלפון או בוואטסאפ עם התמונה והגודל של העוגה, ונעזור לבדוק את הגודל המתאים לפני ההדפסה.",
         True, 6),
        # These three are not shown yet; they go live once they've been asked about enough times in the chat
        ("prices", "איך אפשר לדעת מחירים? יש מחירון?",
         "המחיר של כל מוצר מופיע ישירות על כרטיס המוצר באתר. אם יש שאלה על מוצר ספציפי שלא מצאתם, אפשר להתקשר או לשלוח הודעת וואטסאפ ונבדוק עבורכם.",
         False, 7),
        ("availability", "איך אני יודע/ת אם מוצר מסוים נמצא במלאי?",
         "מוצר שאזל מהמלאי מסומן בבירור באתר ליד המחיר שלו. לפני שמגיעים במיוחד למוצר מסוים, כדאי גם להתקשר או לשלוח הודעה לוודא זמינות בפועל.",
         False, 8),
        ("contact", "איך יוצרים איתכם קשר?",
         "הכי נוח בטלפון או בוואטסאפ — הפרטים המלאים מופיעים בתפריט הצדדי באתר (☰ ← \"צור קשר\").",
         False, 9),
    ]
    for topic_key, question, answer, published, sort_order in _faq_seed:
        init_cur.execute(
            "INSERT INTO faq_items (topic_key, question, answer, published, sort_order) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (topic_key) DO NOTHING;",
            (topic_key, question, answer, published, sort_order),
        )

    # --- Pickup orders ---
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            id            SERIAL PRIMARY KEY,
            token         VARCHAR(64) NOT NULL,
            user_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
            customer_name VARCHAR(150) NOT NULL,
            phone         VARCHAR(20) NOT NULL,
            email         VARCHAR(255),
            note          TEXT,
            status        VARCHAR(20) NOT NULL DEFAULT 'new',
            total         NUMERIC(10,2) NOT NULL DEFAULT 0,
            fulfillment   VARCHAR(20) NOT NULL DEFAULT 'pickup',
            handled_by    INTEGER,
            created_at    TIMESTAMPTZ DEFAULT NOW(),
            updated_at    TIMESTAMPTZ DEFAULT NOW(),
            ready_at      TIMESTAMPTZ,
            picked_up_at  TIMESTAMPTZ
        );
    """)
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, id);")
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, id DESC);")
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS order_items (
            id          SERIAL PRIMARY KEY,
            order_id    INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            product_id  INTEGER,
            name        VARCHAR(500) NOT NULL,
            unit_price  NUMERIC(10,2) NOT NULL,
            quantity    INTEGER NOT NULL,
            missing     BOOLEAN NOT NULL DEFAULT FALSE,
            image_url   TEXT
        );
    """)
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id);")
    # Missing item: the customer decides what to do (remove = continue without it, replace = substitute + note). Staff-added items are flagged.
    # Fewer found in the store than ordered (e.g. 3 of 4): the quantity actually given, and whether the customer was told
    init_cur.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS found_qty INTEGER;")
    init_cur.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS found_notified INTEGER;")
    # ticked off while collecting the order in the store (the staff orders screen)
    init_cur.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS picked BOOLEAN NOT NULL DEFAULT FALSE;")
    # Library photos stay exactly as photographed; the clean-up (white background) happens only when the
    # admin picks one for a product and asks for it. Photos cleaned before this change go back to the original.
    try:
        init_cur.execute("SAVEPOINT lib_restore;")  # on a brand-new database the table doesn't exist yet: don't abort the whole setup
        init_cur.execute("UPDATE photo_library SET url = original_url WHERE used_product_id IS NULL AND original_url IS NOT NULL "
                         "AND url IS DISTINCT FROM original_url AND status = 'ready';")
        init_cur.execute("RELEASE SAVEPOINT lib_restore;")
    except Exception as e:
        init_cur.execute("ROLLBACK TO SAVEPOINT lib_restore;")
        print(f"[LIB] restoring original photos skipped: {e}")
    init_cur.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS customer_choice VARCHAR(20);")
    init_cur.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS customer_note TEXT;")
    init_cur.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS color VARCHAR(60);")
    init_cur.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS added_by_staff BOOLEAN NOT NULL DEFAULT FALSE;")
    # Substitute the customer picked: points to the missing item it replaces
    init_cur.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS substitute_for INTEGER;")
    # Per-order push subscriptions: even a guest can ask to be notified when their order is ready (not marketing consent)
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS order_push_subs (
            id         SERIAL PRIMARY KEY,
            order_id   INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            endpoint   TEXT NOT NULL,
            p256dh     TEXT NOT NULL,
            auth       TEXT NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE (order_id, endpoint)
        );
    """)
    # The site now takes orders: update the old FAQ answer ("no ordering on the site") unless it was edited by hand
    init_cur.execute("""UPDATE faq_items SET question = 'איך מזמינים? אפשר להזמין דרך האתר?',
        answer = 'כן! מוסיפים מוצרים לעגלה באתר ושולחים הזמנה לאיסוף עצמי מהחנות. כשההזמנה מוכנה נעדכן אתכם, והתשלום בחנות בזמן האיסוף. אפשר להזמין גם בטלפון, בוואטסאפ או בוולט.',
        updated_at = NOW() WHERE topic_key = 'ordering' AND answer LIKE 'כרגע אין באתר מערכת הזמנות%';""")

    # No home delivery for now (pickup only): update the delivery and sugar-sheet answers unless they were edited by hand
    init_cur.execute("""UPDATE faq_items SET answer = 'כרגע אין משלוחים עד הבית. אפשר להזמין באתר ולאסוף מהחנות (התשלום בחנות באיסוף), או להזמין משלוח דרך וולט.',
        updated_at = NOW() WHERE topic_key = 'delivery' AND answer LIKE 'כן, יש משלוחים בתיאום%';""")
    init_cur.execute("""UPDATE faq_items SET answer = 'כן, פנו אלינו בטלפון או בוואטסאפ עם התמונה והגודל של העוגה, ונעזור לבדוק את הגודל המתאים לפני ההדפסה.',
        updated_at = NOW() WHERE topic_key = 'sugar_sheets' AND answer LIKE 'כלי כזה נמצא כרגע בפיתוח%';""")
    # The store has no deals any more: clear every old deal label
    init_cur.execute("UPDATE Products SET is_on_sale = FALSE, sale_label = NULL, sale_price = NULL WHERE is_on_sale OR sale_label IS NOT NULL OR sale_price IS NOT NULL;")
    # Product names: no double spaces and no spaces at the ends ("שטראוס |  וניל" -> "שטראוס | וניל")
    init_cur.execute(r"UPDATE Products SET name = btrim(regexp_replace(name, '\s{2,}', ' ', 'g')) WHERE name ~ '\s{2,}' OR name <> btrim(name);")

    # --- Reviews: shown only after admin approval. Replies are published immediately (admins can delete them) ---
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS reviews (
            id          SERIAL PRIMARY KEY,
            user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
            name        VARCHAR(80) NOT NULL,
            rating      SMALLINT NOT NULL CHECK (rating BETWEEN 0 AND 5),
            text        TEXT,
            status      VARCHAR(20) NOT NULL DEFAULT 'pending',
            created_at  TIMESTAMPTZ DEFAULT NOW(),
            reviewed_at TIMESTAMPTZ,
            reviewed_by INTEGER
        );
    """)
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_reviews_status ON reviews(status, id DESC);")
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS review_replies (
            id         SERIAL PRIMARY KEY,
            review_id  INTEGER NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
            user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
            name       VARCHAR(80) NOT NULL,
            text       TEXT NOT NULL,
            is_store   BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
    """)
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_review_replies_review ON review_replies(review_id, id);")
    init_cur.execute("ALTER TABLE reviews ADD COLUMN IF NOT EXISTS photo_url TEXT;")

    # Notification log: every email and push that was sent or failed, with the reason. Shown in the admin panel (Messages tab)
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS notification_log (
            id         SERIAL PRIMARY KEY,
            channel    VARCHAR(10) NOT NULL,
            recipient  TEXT,
            subject    TEXT,
            ok         BOOLEAN NOT NULL,
            error      TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
    """)
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_notification_log_id ON notification_log(id DESC);")
    init_cur.execute("DELETE FROM notification_log WHERE created_at < NOW() - INTERVAL '60 days';")

    # Wolt API connection: OAuth tokens per venue (secret, never exported) and incoming order notifications
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS wolt_connection (
            id            SERIAL PRIMARY KEY,
            venue_id      TEXT UNIQUE,
            access_token  TEXT,
            refresh_token TEXT,
            expires_at    TIMESTAMPTZ,
            extra         TEXT,
            connected_at  TIMESTAMPTZ DEFAULT NOW(),
            updated_at    TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS wolt_events (
            id          SERIAL PRIMARY KEY,
            order_id    TEXT,
            status      TEXT,
            venue_id    TEXT,
            payload     TEXT,
            verified    BOOLEAN NOT NULL DEFAULT FALSE,
            received_at TIMESTAMPTZ DEFAULT NOW()
        );
    """)
    init_cur.execute("ALTER TABLE wolt_connection ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'active';")
    init_cur.execute("ALTER TABLE wolt_connection ADD COLUMN IF NOT EXISTS last_error TEXT;")
    init_cur.execute("ALTER TABLE wolt_connection ADD COLUMN IF NOT EXISTS refreshed_at TIMESTAMPTZ;")
    # Notification id (top-level "id" in Wolt's webhook): unique per notification and stable across retries
    init_cur.execute("ALTER TABLE wolt_events ADD COLUMN IF NOT EXISTS notification_id TEXT;")
    init_cur.execute("ALTER TABLE wolt_events ADD COLUMN IF NOT EXISTS event_type TEXT;")
    init_cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_wolt_events_notification ON wolt_events(notification_id);")
    init_cur.execute("CREATE INDEX IF NOT EXISTS idx_wolt_events_id ON wolt_events(id DESC);")
    # Wolt orders as fetched from Wolt's Order API (GET /v2/orders/{id}), shown on the staff board.
    # Customer details are kept only for a short time.
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS wolt_orders (
            order_id         TEXT PRIMARY KEY,
            venue_id         TEXT,
            order_number     TEXT,
            status           TEXT,
            delivery_type    TEXT,
            consumer_name    TEXT,
            consumer_comment TEXT,
            items            TEXT,
            total_cents      INTEGER,
            currency         TEXT,
            wolt_created_at  TIMESTAMPTZ,
            fetched_at       TIMESTAMPTZ,
            last_error       TEXT,
            updated_at       TIMESTAMPTZ DEFAULT NOW()
        );
    """)
    init_cur.execute("DELETE FROM wolt_orders WHERE updated_at < NOW() - INTERVAL '30 days';")
    # Price/stock changes waiting to be sent to Wolt. A database trigger queues EVERY change, whatever
    # made it (product edit, invoice, staff stock toggle, imports), so nothing is missed.
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS wolt_sync_queue (
            product_id INTEGER PRIMARY KEY REFERENCES Products(id) ON DELETE CASCADE,
            queued_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        -- with_price: send the price too. Only when the price itself changed (or the product is new);
        -- stock changes and full refreshes send availability only, so Wolt's prices aren't touched for nothing.
        ALTER TABLE wolt_sync_queue ADD COLUMN IF NOT EXISTS with_price BOOLEAN NOT NULL DEFAULT TRUE;
        CREATE OR REPLACE FUNCTION wolt_queue_product() RETURNS trigger AS $$
        DECLARE wp BOOLEAN;
        BEGIN
            IF TG_OP = 'INSERT' OR NEW.price IS DISTINCT FROM OLD.price
               OR (NEW.stock_quantity > 0) IS DISTINCT FROM (OLD.stock_quantity > 0)
               OR NEW.hidden IS DISTINCT FROM OLD.hidden THEN
                wp := (TG_OP = 'INSERT' OR NEW.price IS DISTINCT FROM OLD.price);
                INSERT INTO wolt_sync_queue (product_id, queued_at, with_price) VALUES (NEW.id, NOW(), wp)
                ON CONFLICT (product_id) DO UPDATE SET queued_at = NOW(),
                    with_price = wolt_sync_queue.with_price OR EXCLUDED.with_price;
            END IF;
            RETURN NEW;
        END $$ LANGUAGE plpgsql;
        DROP TRIGGER IF EXISTS trg_wolt_queue ON Products;
        CREATE TRIGGER trg_wolt_queue AFTER INSERT OR UPDATE OF price, stock_quantity, hidden ON Products
            FOR EACH ROW EXECUTE FUNCTION wolt_queue_product();
        -- Name / description / photo changes are not sent by the item API (price and stock only), so they
        -- are listed for the admin to pass on to Wolt. One open row per product and field; the "old" value
        -- is what Wolt last had, so changing a name twice, or back, is handled.
        CREATE TABLE IF NOT EXISTS wolt_content_changes (
            product_id INT NOT NULL,
            field      TEXT NOT NULL,
            old_value  TEXT,
            new_value  TEXT,
            changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (product_id, field)
        );
        CREATE OR REPLACE FUNCTION wolt_note_content() RETURNS trigger AS $$
        DECLARE f TEXT; o TEXT; n TEXT;
        BEGIN
            FOREACH f IN ARRAY ARRAY['name', 'description', 'image'] LOOP
                IF f = 'name' THEN o := OLD.name; n := NEW.name;
                ELSIF f = 'description' THEN o := OLD.notes; n := NEW.notes;
                ELSE o := OLD.image_url; n := NEW.image_url; END IF;
                -- A photo added to a product that had none (or only a link to an outside photo) isn't a change
                -- to pass on: it is usually the Wolt photo copied to the site, or Wolt has its own photo.
                -- Only replacing a photo the site already had counts.
                IF f = 'image' AND (o IS NULL OR o = '' OR o LIKE 'http%') THEN
                    CONTINUE;
                END IF;
                IF o IS DISTINCT FROM n THEN
                    INSERT INTO wolt_content_changes (product_id, field, old_value, new_value, changed_at)
                    VALUES (NEW.id, f, o, n, NOW())
                    ON CONFLICT (product_id, field) DO UPDATE SET new_value = EXCLUDED.new_value, changed_at = NOW();
                    DELETE FROM wolt_content_changes
                     WHERE product_id = NEW.id AND field = f AND old_value IS NOT DISTINCT FROM new_value;
                END IF;
            END LOOP;
            RETURN NEW;
        END $$ LANGUAGE plpgsql;
        -- Clean up photo "changes" recorded before that rule (photos copied from Wolt, photos for products that had none)
        DELETE FROM wolt_content_changes WHERE field = 'image' AND (old_value IS NULL OR old_value = '' OR old_value LIKE 'http%');
        DROP TRIGGER IF EXISTS trg_wolt_content ON Products;
        CREATE TRIGGER trg_wolt_content AFTER UPDATE OF name, notes, image_url ON Products
            FOR EACH ROW EXECUTE FUNCTION wolt_note_content();
        -- Photo library: staff upload product photos (cleaned up automatically), and products pick from it
        CREATE TABLE IF NOT EXISTS photo_library (
            id               SERIAL PRIMARY KEY,
            url              TEXT,
            original_url     TEXT NOT NULL,
            label            TEXT,
            barcode          TEXT,
            status           TEXT NOT NULL DEFAULT 'processing',
            uploaded_by      INT,
            uploaded_by_name TEXT,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            used_product_id  INT,
            used_at          TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS photo_library_barcode ON photo_library (barcode);
        -- Photographed from the "what still needs a photo" list: meant for this product, waiting for approval
        ALTER TABLE photo_library ADD COLUMN IF NOT EXISTS for_product_id INT;
        -- What the AI read on the packaging (name + size), so photos can be matched to products by name
        ALTER TABLE photo_library ADD COLUMN IF NOT EXISTS ai_name TEXT;
        ALTER TABLE photo_library ADD COLUMN IF NOT EXISTS ai_read BOOLEAN NOT NULL DEFAULT FALSE;
        -- What was last sent to Wolt for each product (to answer "did my change reach Wolt?")
        CREATE TABLE IF NOT EXISTS wolt_sync_sent (
            product_id  INT PRIMARY KEY,
            sent_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            price_cents INT,
            enabled     BOOLEAN,
            in_stock    BOOLEAN
        );
        -- The last menu read from Wolt, so a restart (every deploy) doesn't lose it
        CREATE TABLE IF NOT EXISTS wolt_menu_cache (
            id   INT PRIMARY KEY,
            data TEXT NOT NULL,
            at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        -- A product deleted on the site must stop being sold on Wolt too
        CREATE TABLE IF NOT EXISTS wolt_sync_removed (
            sku       TEXT PRIMARY KEY,
            queued_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE OR REPLACE FUNCTION wolt_queue_removed() RETURNS trigger AS $$
        BEGIN
            INSERT INTO wolt_sync_removed (sku, queued_at) VALUES (OLD.id::text, NOW())
            ON CONFLICT (sku) DO UPDATE SET queued_at = NOW();
            RETURN OLD;
        END $$ LANGUAGE plpgsql;
        DROP TRIGGER IF EXISTS trg_wolt_removed ON Products;
        CREATE TRIGGER trg_wolt_removed AFTER DELETE ON Products
            FOR EACH ROW EXECUTE FUNCTION wolt_queue_removed();
    """)
    init_cur.execute("DELETE FROM wolt_events WHERE received_at < NOW() - INTERVAL '90 days';")
    # Product chat (/add and WhatsApp): the conversation, and the product being collected (photos + price)
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS product_chat (
            id          SERIAL PRIMARY KEY,
            user_id     INT NOT NULL,
            sender      TEXT NOT NULL,                 -- 'me' (the person) or 'bot'
            text        TEXT,
            image_url   TEXT,
            product_id  INT,
            channel     TEXT NOT NULL DEFAULT 'web',   -- 'web' or 'whatsapp'
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS product_chat_user ON product_chat (user_id, id);
        CREATE TABLE IF NOT EXISTS product_chat_drafts (
            id          SERIAL PRIMARY KEY,
            user_id     INT NOT NULL,
            status      TEXT NOT NULL DEFAULT 'collecting',   -- collecting / processing / done / failed / cancelled
            photos      TEXT NOT NULL DEFAULT '[]',
            barcode     TEXT,
            price       NUMERIC(10,2),
            no_barcode  BOOLEAN NOT NULL DEFAULT FALSE,
            hint        TEXT,
            channel     TEXT NOT NULL DEFAULT 'web',
            product_id  INT,
            created_new BOOLEAN NOT NULL DEFAULT FALSE,       -- TRUE: this chat added the product (so "בטל" may take it down)
            error       TEXT,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS product_chat_drafts_user ON product_chat_drafts (user_id, status);
        ALTER TABLE product_chat_drafts ADD COLUMN IF NOT EXISTS force_new BOOLEAN NOT NULL DEFAULT FALSE;  -- he said it's another product
        ALTER TABLE product_chat_drafts ADD COLUMN IF NOT EXISTS looked_up BOOLEAN NOT NULL DEFAULT FALSE;  -- already checked if it's in the shop
        ALTER TABLE product_chat_drafts ADD COLUMN IF NOT EXISTS review TEXT;  -- JSON: what he still has to fill in before it goes live
        CREATE TABLE IF NOT EXISTS product_chat_questions (    -- the owner's questions about products already in the shop, one at a time
            id          SERIAL PRIMARY KEY,
            user_id     INT NOT NULL,
            product_id  INT NOT NULL,
            question    TEXT NOT NULL,
            status      TEXT NOT NULL DEFAULT 'waiting',          -- waiting / asked / done / skipped
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            asked_at    TIMESTAMPTZ,
            done_at     TIMESTAMPTZ
        );
        ALTER TABLE product_chat_questions ADD COLUMN IF NOT EXISTS sent_at TIMESTAMPTZ;   -- when the bot last sent it
        CREATE INDEX IF NOT EXISTS product_chat_questions_user ON product_chat_questions (user_id, status);
    """)
    # Catalog check (🩺): the last reports, and findings the admin marked "not a problem"
    init_cur.execute("""
        CREATE TABLE IF NOT EXISTS catalog_audit_runs (
            id       SERIAL PRIMARY KEY,
            at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            summary  TEXT NOT NULL,
            issues   TEXT NOT NULL,
            new_keys TEXT
        );
        CREATE TABLE IF NOT EXISTS catalog_audit_ignored (
            key     TEXT PRIMARY KEY,
            at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            by_name TEXT
        );
    """)

    admin_email = os.environ.get("ADMIN_EMAIL")
    admin_pass = os.environ.get("ADMIN_PASSWORD")
    if admin_email and admin_pass:
        import hashlib as _h
        _salt = os.urandom(16)
        _dk = _h.pbkdf2_hmac("sha256", admin_pass.encode(), _salt, 200_000)
        _hash = f"pbkdf2_sha256$200000${_salt.hex()}${_dk.hex()}"
        admin_name = os.environ.get("ADMIN_NAME", "מנהל")
        init_cur.execute(
            "INSERT INTO users (name, email, password_hash, role) VALUES (%s, %s, %s, 'admin') "
            "ON CONFLICT (email) DO UPDATE SET password_hash=EXCLUDED.password_hash, role='admin', active=TRUE;",
            (admin_name, admin_email.lower(), _hash))

    init_conn.commit()
    init_cur.close()
    init_conn.close()
except Exception as e:
    print("שגיאה בעדכון מסד הנתונים:", e)

IMAGES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "product_images")
os.makedirs(IMAGES_DIR, exist_ok=True)
app.mount("/images", StaticFiles(directory=IMAGES_DIR), name="images")

PLACEHOLDER = "data:image/svg+xml;utf8," + "%3Csvg xmlns='http://www.w3.org/2000/svg' width='150' height='150'%3E%3Crect width='150' height='150' fill='%23FFD1DC'/%3E%3Ctext x='50%25' y='52%25' font-size='48' text-anchor='middle' dominant-baseline='middle' fill='%23E05276'%3E🧁%3C/text%3E%3C/svg%3E"

def get_conn():
    return psycopg2.connect(**DB_CONFIG)

SESSION_TTL = 60 * 60 * 24 * 7
ROLES = ("customer", "employee", "admin")
STAFF_ROLES = ("employee", "admin")

def hash_password(password: str, iterations: int = 200_000) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"

def verify_password(password: str, stored: str) -> bool:
    try:
        _algo, iters, salt_hex, hash_hex = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()

def _session_from_header(authorization):
    """Returns the signed-in session, or None. Role and status are read from the database on every request,
    so a role change or a disabled account takes effect immediately."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization.split(" ", 1)[1]
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT s.user_id, u.role, u.name, u.must_change_password
            FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = %s AND s.expires_at > NOW() AND u.active = TRUE;
            """,
            (_token_hash(token),),
        )
        row = cur.fetchone()
    finally:
        cur.close(); conn.close()
    if not row:
        return None
    return {"user_id": row[0], "role": row[1], "name": row[2], "must_change": bool(row[3]),
            "token_hash": _token_hash(token)}

def require_auth_any(authorization: str = Header(None)):
    """Signed in, even if a password change is still required (only for changing it, /api/me and logout)."""
    sess = _session_from_header(authorization)
    if not sess:
        raise HTTPException(status_code=401, detail="נדרשת התחברות")
    return sess

def require_auth(authorization: str = Header(None)):
    sess = require_auth_any(authorization)
    if sess["must_change"]:
        raise HTTPException(status_code=403, detail="יש להחליף את הסיסמה הזמנית לפני שממשיכים")
    return sess

def require_staff(authorization: str = Header(None)):
    sess = require_auth(authorization)
    if sess["role"] not in STAFF_ROLES:
        raise HTTPException(status_code=403, detail="נדרשות הרשאות צוות")
    return sess

def require_admin(authorization: str = Header(None)):
    sess = require_auth(authorization)
    if sess["role"] != "admin":
        raise HTTPException(status_code=403, detail="נדרשות הרשאות מנהל")
    return sess

def _user_public(row):
    return {"id": row[0], "name": row[1], "email": row[2], "phone": row[3], "address": row[4], "role": row[5],
            "must_change_password": bool(row[6]) if len(row) > 6 else False,
            "avatar": row[7] if len(row) > 7 else None, "google": bool(row[8]) if len(row) > 8 else False}

def _fetch_user(cur, user_id):
    cur.execute("SELECT id, name, email, phone, address, role, must_change_password, avatar_url, google_sub "
                "FROM users WHERE id = %s;", (user_id,))
    return cur.fetchone()

def _audit(actor, action, target_type=None, target_id=None, details=None):
    """Writes to the audit log. Never fails the action itself if logging fails."""
    try:
        import json as _json
        conn = get_conn(); cur = conn.cursor()
        cur.execute(
            "INSERT INTO audit_log (actor_id, actor_name, action, target_type, target_id, details) VALUES (%s,%s,%s,%s,%s,%s);",
            (actor.get("user_id") if actor else None, actor.get("name") if actor else None, action,
             target_type, target_id, _json.dumps(details, ensure_ascii=False) if details is not None else None),
        )
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print(f"[AUDIT] failed: {e}")

class RegisterBody(BaseModel):
    name: str
    email: str
    password: str
    phone: Optional[str] = None
    address: Optional[str] = None
    notify: bool = False        # Explicit opt-in for notifications (email and phone)

class LoginBody(BaseModel):
    email: str
    password: str

def _issue_token(user_id, role=None):
    token = secrets.token_urlsafe(32)
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM sessions WHERE expires_at < NOW();")
    cur.execute(
        "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, NOW() + (%s || ' seconds')::interval);",
        (_token_hash(token), user_id, str(SESSION_TTL)),
    )
    conn.commit(); cur.close(); conn.close()
    return token

def _drop_sessions(cur, user_id, keep_token_hash=None):
    if keep_token_hash:
        cur.execute("DELETE FROM sessions WHERE user_id = %s AND token_hash <> %s;", (user_id, keep_token_hash))
    else:
        cur.execute("DELETE FROM sessions WHERE user_id = %s;", (user_id,))

@app.post("/api/register")
def register(body: RegisterBody):
    email = body.email.strip().lower()
    if "@" not in email:
        raise HTTPException(status_code=400, detail="כתובת אימייל לא תקינה")
    if len(body.password) < 6:
        raise HTTPException(status_code=400, detail="הסיסמה חייבת להיות באורך 6 תווים לפחות")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM users WHERE email = %s;", (email,))
    if cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=409, detail="כתובת האימייל כבר רשומה")
    cur.execute(
        "INSERT INTO users (name, email, phone, address, password_hash, role) VALUES (%s, %s, %s, %s, %s, 'customer') RETURNING id;",
        (body.name.strip(), email, body.phone, body.address, hash_password(body.password))
    )
    user_id = cur.fetchone()[0]
    if body.notify:
        cur.execute("UPDATE users SET notify_consent = TRUE, notify_consent_at = NOW() WHERE id = %s;", (user_id,))
    conn.commit()
    user = _fetch_user(cur, user_id)
    cur.close(); conn.close()
    if body.notify:
        threading.Thread(target=_send_welcome_email, args=(email, body.name.strip(), user_id), daemon=True).start()
    return {"token": _issue_token(user_id, "customer"), "user": _user_public(user)}

LOGIN_ATTEMPTS = defaultdict(list)

def check_rate_limit(ip: str, max_attempts: int = 10, window: int = 60):
    now = time_module.time()
    LOGIN_ATTEMPTS[ip] = [t for t in LOGIN_ATTEMPTS[ip] if now - t < window]
    if len(LOGIN_ATTEMPTS[ip]) >= max_attempts:
        raise HTTPException(status_code=429, detail="יותר מדי ניסיונות התחברות. נסו שוב בעוד דקה.")

MAX_FAILED_LOGINS = 5
LOCK_MINUTES = 15

@app.post("/api/login")
def login(body: LoginBody, request: Request):
    ip = request.client.host if request.client else "unknown"
    check_rate_limit(ip)
    email = body.email.strip().lower()
    conn = get_conn(); cur = conn.cursor()
    cur.execute(
        "SELECT id, password_hash, role, active, (locked_until IS NOT NULL AND locked_until > NOW()) FROM users WHERE email = %s;",
        (email,),
    )
    row = cur.fetchone()
    if row and row[4]:
        cur.close(); conn.close()
        raise HTTPException(status_code=429, detail=f"יותר מדי ניסיונות שגויים. החשבון נעול זמנית ל-{LOCK_MINUTES} דקות.")
    if not row or not verify_password(body.password, row[1]):
        if row:
            cur.execute(
                """
                UPDATE users SET
                    failed_logins = CASE WHEN failed_logins + 1 >= %s THEN 0 ELSE failed_logins + 1 END,
                    locked_until  = CASE WHEN failed_logins + 1 >= %s THEN NOW() + (%s || ' minutes')::interval ELSE locked_until END
                WHERE id = %s;
                """,
                (MAX_FAILED_LOGINS, MAX_FAILED_LOGINS, str(LOCK_MINUTES), row[0]),
            )
            conn.commit()
        cur.close(); conn.close()
        LOGIN_ATTEMPTS[ip].append(time_module.time())
        raise HTTPException(status_code=401, detail="אימייל או סיסמה שגויים")
    if not row[3]:
        cur.close(); conn.close()
        raise HTTPException(status_code=403, detail="החשבון הושבת. יש לפנות למנהל.")
    cur.execute("UPDATE users SET failed_logins = 0, locked_until = NULL, last_login = NOW() WHERE id = %s;", (row[0],))
    conn.commit()
    cur.close(); conn.close()
    LOGIN_ATTEMPTS.pop(ip, None)
    return _finish_login(row[0])

# ===================== Two-factor authentication and password reset =====================
TOTP_STEP = 30
CHALLENGE_MINUTES = 5
RESET_MINUTES = 30
TWOFA_ATTEMPTS = defaultdict(list)
RESET_ATTEMPTS = defaultdict(list)

def _finish_login(user_id, extra=None):
    """Second step of every sign-in (password or Google): if the account has 2FA, return a challenge
    instead of a session. The client then sends the code to /api/login/2fa."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT totp_enabled FROM users WHERE id = %s;", (user_id,))
    has_2fa = bool(cur.fetchone()[0])
    if has_2fa:
        challenge = secrets.token_urlsafe(32)
        cur.execute("INSERT INTO login_challenges (token_hash, user_id, expires_at) VALUES (%s, %s, NOW() + (%s || ' minutes')::interval);",
                    (_token_hash(challenge), user_id, str(CHALLENGE_MINUTES)))
        conn.commit(); cur.close(); conn.close()
        return {"two_factor": True, "challenge": challenge, **(extra or {})}
    user = _fetch_user(cur, user_id)
    cur.close(); conn.close()
    return {"token": _issue_token(user_id), "user": _user_public(user), **(extra or {})}

def _b32_secret():
    import base64
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")

def _totp_at(secret, step):
    import base64, struct
    key = base64.b32decode(secret + "=" * ((8 - len(secret) % 8) % 8))
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"

def _totp_match(secret, code, last_step=None):
    """Returns the matching time step (allowing one step of clock drift) or None. A step already used is rejected."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != 6 or not secret:
        return None
    now = int(time_module.time() // TOTP_STEP)
    for step in (now - 1, now, now + 1):
        if last_step is not None and step <= last_step:
            continue
        if hmac.compare_digest(_totp_at(secret, step), code):
            return step
    return None

def _new_backup_codes():
    codes = [f"{secrets.randbelow(10**4):04d}-{secrets.randbelow(10**4):04d}" for _ in range(8)]
    return codes, json.dumps([hashlib.sha256(c.encode()).hexdigest() for c in codes])

def _qr_svg(text):
    """QR code as inline SVG (for scanning into an authenticator app)."""
    try:
        import qrcode, qrcode.image.svg
        img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
        return img.to_string(encoding="unicode")
    except Exception:
        return None

class TwoFactorCodeBody(BaseModel):
    code: str

class TwoFactorLoginBody(BaseModel):
    challenge: str
    code: str

@app.post("/api/login/2fa")
def login_2fa(body: TwoFactorLoginBody, request: Request):
    """Second sign-in step: a 6-digit code from the authenticator app, or a one-time backup code."""
    ip = request.client.host if request.client else "unknown"
    _simple_rate_limit(TWOFA_ATTEMPTS, ip, 10, 300, "יותר מדי ניסיונות. נסו שוב בעוד כמה דקות.")
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute("SELECT user_id, attempts FROM login_challenges WHERE token_hash = %s AND expires_at > NOW() FOR UPDATE;",
                    (_token_hash(body.challenge or ""),))
        ch = cur.fetchone()
        if not ch or ch[1] >= 5:
            raise HTTPException(status_code=401, detail="פג תוקף הכניסה. צריך להתחבר שוב.")
        user_id = ch[0]
        cur.execute("SELECT totp_secret, totp_last_step, backup_codes, active FROM users WHERE id = %s FOR UPDATE;", (user_id,))
        secret, last_step, backup, active = cur.fetchone()
        if not active:
            raise HTTPException(status_code=403, detail="החשבון הושבת. יש לפנות למנהל.")
        step = _totp_match(secret, body.code, last_step)
        used_backup = False
        if step is None:
            typed = (body.code or "").strip()
            hashes = json.loads(backup or "[]")
            h = hashlib.sha256(typed.encode()).hexdigest()
            if typed and h in hashes:
                hashes.remove(h); used_backup = True
                cur.execute("UPDATE users SET backup_codes = %s WHERE id = %s;", (json.dumps(hashes), user_id))
            else:
                cur.execute("UPDATE login_challenges SET attempts = attempts + 1 WHERE token_hash = %s;", (_token_hash(body.challenge),))
                conn.commit()
                raise HTTPException(status_code=401, detail="הקוד לא נכון. בודקים את הקוד העדכני באפליקציה ומנסים שוב.")
        else:
            cur.execute("UPDATE users SET totp_last_step = %s WHERE id = %s;", (step, user_id))
        cur.execute("DELETE FROM login_challenges WHERE token_hash = %s;", (_token_hash(body.challenge),))
        conn.commit()
        user = _fetch_user(cur, user_id)
    finally:
        cur.close(); conn.close()
    if used_backup:
        _audit({"user_id": user_id, "name": user[1]}, "2fa_backup_code_used", "user", user_id)
    return {"token": _issue_token(user_id), "user": _user_public(user)}

@app.get("/api/2fa/status")
def twofa_status(sess: dict = Depends(require_auth)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT totp_enabled, backup_codes FROM users WHERE id = %s;", (sess["user_id"],))
    enabled, backup = cur.fetchone(); cur.close(); conn.close()
    return {"enabled": bool(enabled), "backup_codes_left": len(json.loads(backup or "[]")) if enabled else 0}

@app.post("/api/2fa/setup")
def twofa_setup(sess: dict = Depends(require_staff)):
    """Step 1: create a new secret and show it as a QR code. Nothing changes until the code is confirmed."""
    secret = _b32_secret()
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE users SET totp_pending = %s WHERE id = %s RETURNING email;", (secret, sess["user_id"]))
    email = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    from urllib.parse import quote
    uri = f"otpauth://totp/{quote('Bake & Party')}:{quote(email)}?secret={secret}&issuer={quote('Bake & Party')}&digits=6&period={TOTP_STEP}"
    return {"secret": secret, "otpauth": uri, "qr_svg": _qr_svg(uri)}

@app.post("/api/2fa/enable")
def twofa_enable(body: TwoFactorCodeBody, sess: dict = Depends(require_staff)):
    """Step 2: confirm with a code from the app. Returns one-time backup codes (shown once)."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT totp_pending FROM users WHERE id = %s FOR UPDATE;", (sess["user_id"],))
    pending = cur.fetchone()[0]
    step = _totp_match(pending, body.code)
    if not pending or step is None:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="הקוד לא נכון. סורקים שוב את הקוד ומקלידים את 6 הספרות שמופיעות באפליקציה.")
    codes, hashed = _new_backup_codes()
    cur.execute("UPDATE users SET totp_secret = totp_pending, totp_pending = NULL, totp_enabled = TRUE, totp_last_step = %s, "
                "backup_codes = %s WHERE id = %s;", (step, hashed, sess["user_id"]))
    _drop_sessions(cur, sess["user_id"], keep_token_hash=sess["token_hash"])
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "2fa_enabled", "user", sess["user_id"])
    return {"ok": True, "backup_codes": codes}

@app.post("/api/2fa/disable")
def twofa_disable(body: TwoFactorCodeBody, sess: dict = Depends(require_staff)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT totp_secret, totp_last_step, backup_codes FROM users WHERE id = %s FOR UPDATE;", (sess["user_id"],))
    secret, last_step, backup = cur.fetchone()
    ok = _totp_match(secret, body.code, last_step) is not None or \
         hashlib.sha256((body.code or "").strip().encode()).hexdigest() in json.loads(backup or "[]")
    if not ok:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="הקוד לא נכון")
    cur.execute("UPDATE users SET totp_enabled = FALSE, totp_secret = NULL, totp_pending = NULL, backup_codes = NULL, "
                "totp_last_step = NULL WHERE id = %s;", (sess["user_id"],))
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "2fa_disabled", "user", sess["user_id"])
    return {"ok": True}

class ForgotBody(BaseModel):
    email: str

class ResetBody(BaseModel):
    token: str
    password: str

@app.post("/api/password/forgot")
def password_forgot(body: ForgotBody, request: Request):
    """Emails a single-use reset link. Always answers the same way, so it can't reveal which emails are registered."""
    ip = request.client.host if request.client else "unknown"
    email = (body.email or "").strip().lower()
    _simple_rate_limit(RESET_ATTEMPTS, ip, 5, 900, "נשלחו הרבה בקשות. נסו שוב בעוד כמה דקות.")
    _simple_rate_limit(RESET_ATTEMPTS, "email:" + email, 3, 3600, "כבר שלחנו כמה קישורים למייל הזה. כדאי לבדוק גם בספאם.")
    answer = {"ok": True, "message": "אם המייל רשום אצלנו, שלחנו אליו קישור לבחירת סיסמה חדשה. הקישור תקף לחצי שעה."}
    if "@" not in email:
        return answer
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, name FROM users WHERE email = %s AND active = TRUE;", (email,))
    u = cur.fetchone()
    if not u:
        cur.close(); conn.close()
        return answer
    token = secrets.token_urlsafe(32)
    cur.execute("INSERT INTO password_resets (token_hash, user_id, expires_at) VALUES (%s, %s, NOW() + (%s || ' minutes')::interval);",
                (_token_hash(token), u[0], str(RESET_MINUTES)))
    conn.commit(); cur.close(); conn.close()
    link = f"{SITE_URL}/#reset={token}"
    first = (u[1] or "").split()[0] if (u[1] or "").split() else ""
    threading.Thread(target=_send_order_email, args=(email, "בחירת סיסמה חדשה – Bake & Party",
        [f"שלום {first},", "ביקשת לבחור סיסמה חדשה לחשבון שלך.", "לחצו על הכפתור למטה. הקישור תקף לחצי שעה ואפשר להשתמש בו פעם אחת.",
         "אם לא ביקשת, אפשר להתעלם מהמייל הזה והסיסמה לא תשתנה."], link, "לבחירת סיסמה חדשה"), daemon=True).start()
    return answer

@app.post("/api/password/reset")
def password_reset(body: ResetBody, request: Request):
    ip = request.client.host if request.client else "unknown"
    _simple_rate_limit(RESET_ATTEMPTS, "reset:" + ip, 10, 900, "יותר מדי ניסיונות. נסו שוב בעוד כמה דקות.")
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute("""SELECT r.user_id, u.role, u.name FROM password_resets r JOIN users u ON u.id = r.user_id
                       WHERE r.token_hash = %s AND r.used_at IS NULL AND r.expires_at > NOW() AND u.active = TRUE FOR UPDATE OF r;""",
                    (_token_hash(body.token or ""),))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=400, detail="הקישור כבר לא בתוקף. אפשר לבקש קישור חדש ב\"שכחתי סיסמה\".")
        user_id, role, name = row
        min_len = 8 if role in STAFF_ROLES else 6
        if len(body.password or "") < min_len:
            raise HTTPException(status_code=400, detail=f"הסיסמה צריכה להיות באורך {min_len} תווים לפחות")
        cur.execute("UPDATE users SET password_hash = %s, must_change_password = FALSE, failed_logins = 0, locked_until = NULL WHERE id = %s;",
                    (hash_password(body.password), user_id))
        cur.execute("UPDATE password_resets SET used_at = NOW() WHERE user_id = %s AND used_at IS NULL;", (user_id,))
        _drop_sessions(cur, user_id)          # sign out everywhere: whoever had the old password is out
        conn.commit()
    finally:
        cur.close(); conn.close()
    _audit({"user_id": user_id, "name": name}, "password_reset_by_email", "user", user_id)
    return _finish_login(user_id)

# ---------- Sign in with Google ----------
# The browser gets a signed ID token from Google; the server checks it with Google before trusting it.
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_ATTEMPTS = defaultdict(list)

class GoogleAuthBody(BaseModel):
    credential: str

@app.get("/api/auth/config")
def auth_config():
    return {"google_client_id": GOOGLE_CLIENT_ID or None}

def _verify_google_token(credential):
    """Validates a Google ID token via Google's tokeninfo endpoint. Returns its claims or raises."""
    import urllib.request, urllib.parse, urllib.error
    base = os.environ.get("GOOGLE_TOKENINFO_URL", "https://oauth2.googleapis.com/tokeninfo")   # overridable for local tests
    url = base + "?" + urllib.parse.urlencode({"id_token": credential})
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            claims = json.loads(r.read().decode())
    except urllib.error.HTTPError:
        raise HTTPException(status_code=401, detail="ההתחברות עם Google לא אושרה. נסו שוב.")
    except Exception:
        raise HTTPException(status_code=503, detail="אין כרגע חיבור ל-Google. נסו שוב בעוד רגע.")
    if claims.get("aud") != GOOGLE_CLIENT_ID or claims.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise HTTPException(status_code=401, detail="ההתחברות עם Google לא אושרה.")
    if str(claims.get("email_verified")).lower() != "true" or not claims.get("email"):
        raise HTTPException(status_code=401, detail="כתובת המייל בחשבון Google לא מאומתת.")
    if int(claims.get("exp", 0)) < time_module.time():
        raise HTTPException(status_code=401, detail="פג תוקף ההתחברות. נסו שוב.")
    return claims

@app.post("/api/auth/google")
def auth_google(body: GoogleAuthBody, request: Request):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=400, detail="התחברות עם Google עוד לא הופעלה באתר")
    ip = request.client.host if request.client else "unknown"
    _simple_rate_limit(GOOGLE_ATTEMPTS, ip, 20, 600, "יותר מדי ניסיונות התחברות. נסו שוב בעוד כמה דקות.")
    claims = _verify_google_token(body.credential)
    sub, email = str(claims["sub"]), claims["email"].strip().lower()
    name = (claims.get("name") or "").strip() or email.split("@")[0]
    picture = claims.get("picture") if str(claims.get("picture", "")).startswith("https://") else None
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute("SELECT id, active FROM users WHERE google_sub = %s;", (sub,))
        row = cur.fetchone()
        if not row:
            # Same email already registered: Google has verified the address, so link the accounts
            cur.execute("SELECT id, active FROM users WHERE email = %s;", (email,))
            row = cur.fetchone()
        if row and not row[1]:
            raise HTTPException(status_code=403, detail="החשבון הושבת. יש לפנות לחנות.")
        if row:
            user_id = row[0]
            cur.execute("UPDATE users SET google_sub = %s, avatar_url = %s, name = COALESCE(NULLIF(name, ''), %s), "
                        "last_login = NOW(), failed_logins = 0, locked_until = NULL WHERE id = %s;", (sub, picture, name, user_id))
            new_user = False
        else:
            # New customer. The random password is never shown, so this account signs in only through Google
            cur.execute("INSERT INTO users (name, email, password_hash, role, google_sub, avatar_url, last_login) "
                        "VALUES (%s, %s, %s, 'customer', %s, %s, NOW()) RETURNING id;",
                        (name[:150], email, hash_password(secrets.token_urlsafe(24)), sub, picture))
            user_id = cur.fetchone()[0]
            new_user = True
        conn.commit()
    finally:
        cur.close(); conn.close()
    return _finish_login(user_id, {"new_user": new_user})

@app.post("/api/logout")
def logout(authorization: str = Header(None)):
    if authorization and authorization.startswith("Bearer "):
        conn = get_conn(); cur = conn.cursor()
        cur.execute("DELETE FROM sessions WHERE token_hash = %s;", (_token_hash(authorization.split(" ", 1)[1]),))
        conn.commit(); cur.close(); conn.close()
    return {"ok": True}

@app.get("/api/me")
def get_me(sess: dict = Depends(require_auth_any)):
    conn = get_conn(); cur = conn.cursor()
    user = _fetch_user(cur, sess["user_id"])
    cur.close(); conn.close()
    if not user:
        raise HTTPException(status_code=404, detail="המשתמש לא נמצא")
    return _user_public(user)

# ===================== User and staff management (admins only) =====================
import string as _string

def _temp_password(n: int = 10) -> str:
    alphabet = "".join(c for c in _string.ascii_letters + _string.digits if c not in "0OolI1")
    return "".join(secrets.choice(alphabet) for _ in range(n))

def _user_admin_row(r):
    return {"id": r[0], "name": r[1], "email": r[2], "phone": r[3], "role": r[4], "active": bool(r[5]),
            "must_change_password": bool(r[6]),
            "created_at": r[7].strftime("%d/%m/%Y") if r[7] else "",
            "last_login": r[8].strftime("%d/%m/%Y %H:%M") if r[8] else ""}

_USER_ADMIN_COLS = "id, name, email, phone, role, active, must_change_password, created_at, last_login"

@app.get("/api/admin/users")
def admin_list_users(group: str = "staff", search: str = "", limit: int = 100, offset: int = 0,
                     sess: dict = Depends(require_admin)):
    where, params = [], []
    if group == "staff":
        where.append("role IN ('employee', 'admin')")
    elif group == "customers":
        where.append("role = 'customer'")
    if search.strip():
        where.append("(name ILIKE %s OR email ILIKE %s OR phone ILIKE %s)")
        like = f"%{search.strip()}%"; params += [like, like, like]
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    limit = max(1, min(limit, 200)); offset = max(0, offset)
    conn = get_conn(); cur = conn.cursor()
    cur.execute(f"SELECT COUNT(*) FROM users {clause};", params)
    total = cur.fetchone()[0]
    cur.execute(
        f"SELECT {_USER_ADMIN_COLS} FROM users {clause} "
        "ORDER BY (role = 'admin') DESC, (role = 'employee') DESC, name NULLS LAST, id LIMIT %s OFFSET %s;",
        params + [limit, offset],
    )
    rows = cur.fetchall(); cur.close(); conn.close()
    return {"total": total, "items": [_user_admin_row(r) for r in rows]}

class StaffCreateBody(BaseModel):
    name: str
    email: str
    phone: Optional[str] = None
    role: str = "employee"

@app.post("/api/admin/users")
def admin_create_staff(body: StaffCreateBody, sess: dict = Depends(require_admin)):
    email = body.email.strip().lower()
    name = body.name.strip()
    if "@" not in email or not name:
        raise HTTPException(status_code=400, detail="צריך שם ואימייל תקין")
    if body.role not in STAFF_ROLES:
        raise HTTPException(status_code=400, detail="תפקיד לא תקין")
    temp = _temp_password()
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, role FROM users WHERE email = %s;", (email,))
    existing = cur.fetchone()
    if existing:
        cur.close(); conn.close()
        raise HTTPException(status_code=409, detail="האימייל כבר קיים במערכת. לקוחות הם לקריאה בלבד, ולכן כדי להפוך אותו לעובד יש ליצור לו משתמש צוות עם אימייל אחר.")
    cur.execute(
        "INSERT INTO users (name, email, phone, password_hash, role, must_change_password) VALUES (%s,%s,%s,%s,%s,TRUE) RETURNING id;",
        (name, email, (body.phone or "").strip() or None, hash_password(temp), body.role),
    )
    new_id = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "user_create", "user", new_id, {"email": email, "role": body.role})
    return {"id": new_id, "email": email, "role": body.role, "temp_password": temp}

class UserUpdateBody(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    role: Optional[str] = None
    active: Optional[bool] = None

@app.patch("/api/admin/users/{user_id}")
def admin_update_user(user_id: int, body: UserUpdateBody, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT name, phone, role, active FROM users WHERE id = %s FOR UPDATE;", (user_id,))
    cur_row = cur.fetchone()
    if not cur_row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="המשתמש לא נמצא")
    old_name, old_phone, old_role, old_active = cur_row
    if old_role == "customer":
        # Customers are read-only here: their details, role and status can't be changed, so no customer is affected by mistake
        cur.close(); conn.close()
        raise HTTPException(status_code=403, detail="לקוחות הם לקריאה בלבד. אי אפשר לשנות את הפרטים שלהם.")
    new_role = body.role if body.role is not None else old_role
    new_active = body.active if body.active is not None else old_active
    if new_role not in ROLES:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="תפקיד לא תקין")
    is_self = (user_id == sess["user_id"])
    if is_self and (new_role != old_role or new_active is False):
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="אי אפשר לשנות את התפקיד או להשבית את החשבון של עצמך")
    # There must always be at least one active admin
    if old_role == "admin" and old_active and (new_role != "admin" or not new_active):
        cur.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND active = TRUE AND id <> %s;", (user_id,))
        if cur.fetchone()[0] == 0:
            cur.close(); conn.close()
            raise HTTPException(status_code=400, detail="חייב להישאר לפחות מנהל פעיל אחד")
    name = body.name.strip() if body.name is not None else old_name
    phone = (body.phone.strip() or None) if body.phone is not None else old_phone
    cur.execute("UPDATE users SET name = %s, phone = %s, role = %s, active = %s WHERE id = %s;",
                (name, phone, new_role, new_active, user_id))
    if new_role != old_role or new_active != old_active:
        _drop_sessions(cur, user_id)      # Role changed or account disabled: sign out immediately
    conn.commit(); cur.close(); conn.close()
    changes = {}
    if name != old_name: changes["name"] = [old_name, name]
    if phone != old_phone: changes["phone"] = [old_phone, phone]
    if new_role != old_role: changes["role"] = [old_role, new_role]
    if new_active != old_active: changes["active"] = [old_active, new_active]
    if changes:
        _audit(sess, "user_update", "user", user_id, changes)
    return {"ok": True}

@app.post("/api/admin/users/{user_id}/reset-password")
def admin_reset_password(user_id: int, sess: dict = Depends(require_admin)):
    temp = _temp_password()
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT role FROM users WHERE id = %s;", (user_id,))
    _r = cur.fetchone()
    if _r and _r[0] == "customer":
        cur.close(); conn.close()
        raise HTTPException(status_code=403, detail="לקוחות הם לקריאה בלבד. אי אפשר לאפס להם סיסמה.")
    # Also turns off 2FA, so a staff member who lost their phone can set it up again
    cur.execute("UPDATE users SET password_hash = %s, must_change_password = TRUE, failed_logins = 0, locked_until = NULL, "
                "totp_enabled = FALSE, totp_secret = NULL, totp_pending = NULL, backup_codes = NULL, totp_last_step = NULL "
                "WHERE id = %s RETURNING id;", (hash_password(temp), user_id))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="המשתמש לא נמצא")
    _drop_sessions(cur, user_id)
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "password_reset", "user", user_id)
    return {"ok": True, "temp_password": temp}

class ChangePasswordBody(BaseModel):
    old_password: str
    new_password: str

@app.post("/api/change-password")
def change_password(body: ChangePasswordBody, sess: dict = Depends(require_auth_any)):
    if len(body.new_password) < 8:
        raise HTTPException(status_code=400, detail="הסיסמה החדשה חייבת להיות באורך 8 תווים לפחות")
    if body.new_password == body.old_password:
        raise HTTPException(status_code=400, detail="הסיסמה החדשה חייבת להיות שונה מהישנה")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT password_hash FROM users WHERE id = %s;", (sess["user_id"],))
    row = cur.fetchone()
    if not row or not verify_password(body.old_password, row[0]):
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="הסיסמה הנוכחית שגויה")
    cur.execute("UPDATE users SET password_hash = %s, must_change_password = FALSE WHERE id = %s;",
                (hash_password(body.new_password), sess["user_id"]))
    _drop_sessions(cur, sess["user_id"], keep_token_hash=sess["token_hash"])
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "password_change", "user", sess["user_id"])
    return {"ok": True}

@app.get("/api/admin/audit-log")
def admin_audit_log(limit: int = 100, sess: dict = Depends(require_admin)):
    limit = max(1, min(limit, 300))
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, created_at, actor_name, action, target_type, target_id, details FROM audit_log "
                "ORDER BY id DESC LIMIT %s;", (limit,))
    rows = cur.fetchall(); cur.close(); conn.close()
    return [{"id": r[0], "at": r[1].strftime("%d/%m/%Y %H:%M") if r[1] else "", "actor": r[2] or "",
             "action": r[3], "target_type": r[4], "target_id": r[5], "details": r[6]} for r in rows]

# ===================== Work hours and pay =====================
MAX_SHIFT_HOURS = 24

def _month_bounds(month: Optional[str]):
    """'YYYY-MM' (Israel time) -> (start of month, start of next month, the month string)."""
    now = datetime.now(ISRAEL_TZ)
    try:
        y, m = (int(x) for x in month.split("-")) if month else (now.year, now.month)
        start = datetime(y, m, 1, tzinfo=ISRAEL_TZ)
    except Exception:
        raise HTTPException(status_code=400, detail="חודש לא תקין (פורמט YYYY-MM)")
    end = datetime(y + (m == 12), (m % 12) + 1, 1, tzinfo=ISRAEL_TZ)
    return start, end, f"{y:04d}-{m:02d}"

def _il(dt):
    return dt.astimezone(ISRAEL_TZ) if dt else None

def _shift_dict(r, now=None):
    """r = (id, clock_in, clock_out, hourly_rate, note, edited_by_name)."""
    cin, cout = _il(r[1]), _il(r[2])
    minutes = None; pay = None
    if cout:
        minutes = max(0, int(round((cout - cin).total_seconds() / 60)))
        pay = round(minutes / 60 * float(r[3]), 2) if r[3] is not None else None
    return {
        "id": r[0],
        "date": cin.strftime("%d/%m/%Y"), "weekday": ["שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון"][cin.weekday()],
        "in": cin.strftime("%H:%M"), "out": cout.strftime("%H:%M") if cout else None,
        "in_iso": cin.strftime("%Y-%m-%dT%H:%M"), "out_iso": cout.strftime("%Y-%m-%dT%H:%M") if cout else None,
        "minutes": minutes, "rate": float(r[3]) if r[3] is not None else None, "pay": pay,
        "note": r[4] or "", "edited": bool(r[5]), "edited_by": r[5] or "",
        "open": cout is None,
        "open_minutes": int((datetime.now(ISRAEL_TZ) - cin).total_seconds() // 60) if not cout else None,
    }

def _hours_payload(cur, user_id, month):
    start, end, month_str = _month_bounds(month)
    cur.execute(
        """
        SELECT s.id, s.clock_in, s.clock_out, s.hourly_rate, s.note, eb.name
        FROM shifts s LEFT JOIN users eb ON eb.id = s.edited_by
        WHERE s.user_id = %s AND s.clock_in >= %s AND s.clock_in < %s
        ORDER BY s.clock_in;
        """,
        (user_id, start, end),
    )
    items = [_shift_dict(r) for r in cur.fetchall()]
    total_min = sum(i["minutes"] or 0 for i in items)
    total_pay = round(sum(i["pay"] or 0 for i in items), 2)
    missing_rate = any(i["minutes"] and i["rate"] is None for i in items)
    return {"month": month_str, "items": items, "total_minutes": total_min, "total_pay": total_pay,
            "missing_rate": missing_rate}

# ---------- Employee / admin: time clock and my hours ----------
@app.get("/api/staff/clock")
def staff_clock_status(sess: dict = Depends(require_staff)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute(
        "SELECT s.id, s.clock_in, s.clock_out, s.hourly_rate, s.note, NULL FROM shifts s "
        "WHERE s.user_id = %s AND s.clock_out IS NULL;", (sess["user_id"],))
    row = cur.fetchone()
    cur.close(); conn.close()
    return {"open_shift": _shift_dict(row) if row else None, "name": sess["name"]}

@app.post("/api/staff/clock/in")
def staff_clock_in(sess: dict = Depends(require_staff)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT hourly_rate FROM users WHERE id = %s;", (sess["user_id"],))
    rate = cur.fetchone()[0]
    try:
        cur.execute("INSERT INTO shifts (user_id, clock_in, hourly_rate) VALUES (%s, NOW(), %s) RETURNING id;",
                    (sess["user_id"], rate))
        conn.commit()
    except psycopg2.errors.UniqueViolation:
        conn.rollback(); cur.close(); conn.close()
        raise HTTPException(status_code=409, detail="כבר רשומה כניסה פתוחה. צריך לסמן יציאה קודם.")
    cur.close(); conn.close()
    return {"ok": True}

@app.post("/api/staff/clock/out")
def staff_clock_out(sess: dict = Depends(require_staff)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE shifts SET clock_out = NOW() WHERE user_id = %s AND clock_out IS NULL RETURNING id;",
                (sess["user_id"],))
    row = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    if not row:
        raise HTTPException(status_code=409, detail="אין כניסה פתוחה. צריך לסמן כניסה קודם.")
    return {"ok": True}

@app.get("/api/staff/my-hours")
def staff_my_hours(month: Optional[str] = None, sess: dict = Depends(require_staff)):
    conn = get_conn(); cur = conn.cursor()
    data = _hours_payload(cur, sess["user_id"], month)
    cur.execute("SELECT hourly_rate FROM users WHERE id = %s;", (sess["user_id"],))
    r = cur.fetchone()[0]
    cur.close(); conn.close()
    data["current_rate"] = float(r) if r is not None else None
    return data

# ---------- Admin: hours and pay for everyone ----------
@app.get("/api/admin/hours-summary")
def admin_hours_summary(month: Optional[str] = None, sess: dict = Depends(require_admin)):
    start, end, month_str = _month_bounds(month)
    conn = get_conn(); cur = conn.cursor()
    cur.execute(
        """
        SELECT u.id, u.name, u.email, u.role, u.active, u.hourly_rate,
               COALESCE(SUM(EXTRACT(EPOCH FROM (s.clock_out - s.clock_in)) / 60) FILTER (WHERE s.clock_out IS NOT NULL), 0),
               COALESCE(SUM(EXTRACT(EPOCH FROM (s.clock_out - s.clock_in)) / 3600 * s.hourly_rate)
                        FILTER (WHERE s.clock_out IS NOT NULL AND s.hourly_rate IS NOT NULL), 0),
               COUNT(s.id) FILTER (WHERE s.clock_out IS NULL),
               COUNT(s.id) FILTER (WHERE s.clock_out IS NOT NULL AND s.hourly_rate IS NULL)
        FROM users u
        LEFT JOIN shifts s ON s.user_id = u.id AND s.clock_in >= %s AND s.clock_in < %s
        WHERE u.role IN ('employee', 'admin')
        GROUP BY u.id
        ORDER BY u.active DESC, u.name NULLS LAST, u.id;
        """,
        (start, end),
    )
    rows = cur.fetchall(); cur.close(); conn.close()
    items = [{"id": r[0], "name": r[1], "email": r[2], "role": r[3], "active": bool(r[4]),
              "hourly_rate": float(r[5]) if r[5] is not None else None,
              "minutes": int(round(float(r[6]))), "pay": round(float(r[7]), 2),
              "open_shifts": r[8], "shifts_without_rate": r[9]} for r in rows]
    return {"month": month_str, "items": items,
            "total_pay": round(sum(i["pay"] for i in items), 2),
            "total_minutes": sum(i["minutes"] for i in items)}

@app.get("/api/admin/hours/{user_id}")
def admin_user_hours(user_id: int, month: Optional[str] = None, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT name, email, hourly_rate FROM users WHERE id = %s;", (user_id,))
    u = cur.fetchone()
    if not u:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="המשתמש לא נמצא")
    data = _hours_payload(cur, user_id, month)
    cur.close(); conn.close()
    data.update({"user_id": user_id, "name": u[0], "email": u[1], "current_rate": float(u[2]) if u[2] is not None else None})
    return data

class RateBody(BaseModel):
    hourly_rate: Optional[float] = None

@app.put("/api/admin/users/{user_id}/rate")
def admin_set_rate(user_id: int, body: RateBody, sess: dict = Depends(require_admin)):
    rate = body.hourly_rate
    if rate is not None and (rate < 0 or rate > 1000):
        raise HTTPException(status_code=400, detail="תעריף שעתי לא תקין")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT hourly_rate FROM users WHERE id = %s FOR UPDATE;", (user_id,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="המשתמש לא נמצא")
    old = float(row[0]) if row[0] is not None else None
    cur.execute("UPDATE users SET hourly_rate = %s WHERE id = %s;", (rate, user_id))
    filled = 0
    if rate is not None:
        # Shifts recorded before a rate existed get it now. Shifts that already have a rate don't change.
        cur.execute("UPDATE shifts SET hourly_rate = %s WHERE user_id = %s AND hourly_rate IS NULL;", (rate, user_id))
        filled = cur.rowcount
        # A currently open shift that started under another rate is updated too, so it isn't paid at the old rate
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "rate_change", "user", user_id, {"hourly_rate": [old, rate], "filled_shifts": filled})
    return {"ok": True, "filled_shifts": filled}

def _parse_local_dt(val: Optional[str]):
    """'YYYY-MM-DDTHH:MM' in Israel time."""
    if not val:
        return None
    try:
        dt = datetime.strptime(val[:16], "%Y-%m-%dT%H:%M")
    except Exception:
        raise HTTPException(status_code=400, detail="פורמט תאריך ושעה לא תקין")
    return dt.replace(tzinfo=ISRAEL_TZ)

def _validate_shift_times(cur, user_id, cin, cout, exclude_id=None):
    if not cin:
        raise HTTPException(status_code=400, detail="חסרה שעת כניסה")
    if cout is not None:
        if cout <= cin:
            raise HTTPException(status_code=400, detail="שעת היציאה חייבת להיות אחרי שעת הכניסה")
        if (cout - cin).total_seconds() > MAX_SHIFT_HOURS * 3600:
            raise HTTPException(status_code=400, detail=f"משמרת לא יכולה להיות ארוכה מ-{MAX_SHIFT_HOURS} שעות")
    cur.execute(
        """
        SELECT 1 FROM shifts
        WHERE user_id = %s AND (%s::int IS NULL OR id <> %s)
          AND clock_in < COALESCE(%s::timestamptz, 'infinity'::timestamptz)
          AND COALESCE(clock_out, 'infinity'::timestamptz) > %s;
        """,
        (user_id, exclude_id, exclude_id, cout, cin),
    )
    if cur.fetchone():
        raise HTTPException(status_code=409, detail="המשמרת חופפת למשמרת אחרת של אותו עובד")

class ShiftCreateBody(BaseModel):
    user_id: int
    clock_in: str
    clock_out: Optional[str] = None
    hourly_rate: Optional[float] = None
    note: Optional[str] = None

@app.post("/api/admin/shifts")
def admin_create_shift(body: ShiftCreateBody, sess: dict = Depends(require_admin)):
    cin, cout = _parse_local_dt(body.clock_in), _parse_local_dt(body.clock_out)
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT hourly_rate FROM users WHERE id = %s;", (body.user_id,))
    u = cur.fetchone()
    if not u:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="המשתמש לא נמצא")
    rate = body.hourly_rate if body.hourly_rate is not None else u[0]
    try:
        _validate_shift_times(cur, body.user_id, cin, cout)
        cur.execute(
            "INSERT INTO shifts (user_id, clock_in, clock_out, hourly_rate, note, created_by) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id;",
            (body.user_id, cin, cout, rate, (body.note or "").strip() or None, sess["user_id"]))
        new_id = cur.fetchone()[0]
        conn.commit()
    except psycopg2.errors.UniqueViolation:
        conn.rollback(); cur.close(); conn.close()
        raise HTTPException(status_code=409, detail="לעובד הזה כבר יש כניסה פתוחה")
    except HTTPException:
        conn.rollback(); cur.close(); conn.close(); raise
    cur.close(); conn.close()
    _audit(sess, "shift_create", "shift", new_id, {"user_id": body.user_id, "in": body.clock_in, "out": body.clock_out})
    return {"id": new_id}

class ShiftUpdateBody(BaseModel):
    clock_in: Optional[str] = None
    clock_out: Optional[str] = None      # Empty string = open shift
    hourly_rate: Optional[float] = None
    note: Optional[str] = None

@app.patch("/api/admin/shifts/{shift_id}")
def admin_update_shift(shift_id: int, body: ShiftUpdateBody, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT user_id, clock_in, clock_out, hourly_rate, note FROM shifts WHERE id = %s FOR UPDATE;", (shift_id,))
    old = cur.fetchone()
    if not old:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="המשמרת לא נמצאה")
    user_id = old[0]
    cin = _parse_local_dt(body.clock_in) if body.clock_in else old[1]
    cout = old[2] if body.clock_out is None else _parse_local_dt(body.clock_out)
    rate = body.hourly_rate if body.hourly_rate is not None else old[3]
    note = old[4] if body.note is None else ((body.note.strip()) or None)
    try:
        _validate_shift_times(cur, user_id, cin, cout, exclude_id=shift_id)
        cur.execute("UPDATE shifts SET clock_in=%s, clock_out=%s, hourly_rate=%s, note=%s, edited_by=%s, edited_at=NOW() WHERE id=%s;",
                    (cin, cout, rate, note, sess["user_id"], shift_id))
        conn.commit()
    except psycopg2.errors.UniqueViolation:
        conn.rollback(); cur.close(); conn.close()
        raise HTTPException(status_code=409, detail="לעובד הזה כבר יש כניסה פתוחה")
    except HTTPException:
        conn.rollback(); cur.close(); conn.close(); raise
    cur.close(); conn.close()
    fmt = lambda d: _il(d).strftime("%Y-%m-%d %H:%M") if d else None
    _audit(sess, "shift_update", "shift", shift_id,
           {"user_id": user_id, "in": [fmt(old[1]), fmt(cin)], "out": [fmt(old[2]), fmt(cout)],
            "rate": [float(old[3]) if old[3] is not None else None, float(rate) if rate is not None else None]})
    return {"ok": True}

@app.delete("/api/admin/shifts/{shift_id}")
def admin_delete_shift(shift_id: int, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM shifts WHERE id = %s RETURNING user_id, clock_in, clock_out;", (shift_id,))
    row = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="המשמרת לא נמצאה")
    fmt = lambda d: _il(d).strftime("%Y-%m-%d %H:%M") if d else None
    _audit(sess, "shift_delete", "shift", shift_id, {"user_id": row[0], "in": fmt(row[1]), "out": fmt(row[2])})
    return {"ok": True}

def _parse_time(val, default):
    try:
        h, m = val.split(":")
        return time(int(h), int(m))
    except Exception:
        return default

@app.get("/api/store-status")
def get_store_status():
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key = 'delivery_override';")
    row = cur.fetchone()
    override = row[0] if row else "auto"

    now_dt = datetime.now(ISRAEL_TZ)
    today_date = now_dt.date()
    now_time = now_dt.time()
    js_weekday = (now_dt.weekday() + 1) % 7 

    cur.execute("SELECT title, is_closed, opening_time, closing_time, note FROM special_days WHERE holiday_date = %s;", (today_date,))
    special = cur.fetchone()

    note_text = ""
    is_open = False

    if special:
        title, is_closed, op_str, cl_str, note = special
        note_text = note or f"היום {title}"
        if not is_closed:
            op_t = _parse_time(op_str, time(9, 0))
            cl_t = _parse_time(cl_str, time(18, 0))
            is_open = op_t <= now_time <= cl_t
            hours_str = f"{op_str} - {cl_str}"
        else:
            hours_str = "סגור לרגל החג"
    else:
        cur.execute("SELECT is_closed, opening_time, closing_time FROM weekly_hours WHERE day_of_week = %s;", (js_weekday,))
        week_data = cur.fetchone()
        if week_data and not week_data[0]:
            op_t = _parse_time(week_data[1], time(9, 0))
            cl_t = _parse_time(week_data[2], time(18, 0))
            is_open = op_t <= now_time <= cl_t
            hours_str = f"{week_data[1]} - {week_data[2]}"
        else:
            hours_str = "סגור היום"

    cur.close(); conn.close()

    if override == "on":
        delivery_active = True
    elif override == "off":
        delivery_active = False
    else:
        delivery_active = is_open

    msg = "החנות פתוחה כעת" if is_open else "החנות סגורה כרגע"
    if note_text:
        msg = f"{note_text} | {msg}"

    return {
        "store_open": is_open,
        "delivery_available": delivery_active,
        "opening_hours": hours_str,
        "message": msg
    }

@app.get("/api/schedule")
def get_public_schedule():
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT day_of_week, day_name, is_closed, opening_time, closing_time FROM weekly_hours ORDER BY day_of_week;")
    weekly = [{"day_of_week": r[0], "day_name": r[1], "is_closed": r[2], "opening_time": r[3], "closing_time": r[4]} for r in cur.fetchall()]

    today_date = datetime.now(ISRAEL_TZ).date()
    cur.execute("SELECT holiday_date, title, is_closed, opening_time, closing_time, note FROM special_days WHERE holiday_date >= %s ORDER BY holiday_date;", (today_date,))
    special = [{"holiday_date": str(r[0]), "title": r[1], "is_closed": r[2], "opening_time": r[3], "closing_time": r[4], "note": r[5] or ""} for r in cur.fetchall()]
    
    cur.close(); conn.close()
    return {"weekly": weekly, "special": special}

class WeeklyDayUpdate(BaseModel):
    day_of_week: int
    is_closed: bool
    opening_time: str
    closing_time: str

class SpecialDayCreate(BaseModel):
    holiday_date: str
    title: str
    is_closed: bool
    opening_time: Optional[str] = "09:00"
    closing_time: Optional[str] = "18:00"
    note: Optional[str] = ""

class OverrideBody(BaseModel):
    override: str

@app.get("/api/admin/schedule")
def admin_get_schedule(sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT day_of_week, day_name, is_closed, opening_time, closing_time FROM weekly_hours ORDER BY day_of_week;")
    weekly = [{"day_of_week": r[0], "day_name": r[1], "is_closed": r[2], "opening_time": r[3], "closing_time": r[4]} for r in cur.fetchall()]

    cur.execute("SELECT id, holiday_date, title, is_closed, opening_time, closing_time, note FROM special_days ORDER BY holiday_date;")
    special = [{"id": r[0], "holiday_date": str(r[1]), "title": r[2], "is_closed": r[3], "opening_time": r[4], "closing_time": r[5], "note": r[6] or ""} for r in cur.fetchall()]

    cur.execute("SELECT value FROM settings WHERE key = 'delivery_override';")
    row = cur.fetchone()
    override = row[0] if row else "auto"

    cur.close(); conn.close()
    return {"weekly": weekly, "special": special, "delivery_override": override}

@app.put("/api/admin/schedule/weekly")
def admin_update_weekly(days: List[WeeklyDayUpdate], sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    for d in days:
        cur.execute(
            "UPDATE weekly_hours SET is_closed = %s, opening_time = %s, closing_time = %s WHERE day_of_week = %s;",
            (d.is_closed, d.opening_time, d.closing_time, d.day_of_week)
        )
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

@app.post("/api/admin/schedule/special")
def admin_add_special(body: SpecialDayCreate, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO special_days (holiday_date, title, is_closed, opening_time, closing_time, note)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (holiday_date) DO UPDATE
            SET title = EXCLUDED.title, is_closed = EXCLUDED.is_closed, opening_time = EXCLUDED.opening_time, closing_time = EXCLUDED.closing_time, note = EXCLUDED.note
            RETURNING id;
            """,
            (body.holiday_date, body.title, body.is_closed, body.opening_time, body.closing_time, body.note)
        )
        conn.commit()
    except Exception as e:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="שגיאה בהזנת תאריך מיוחד")
    cur.close(); conn.close()
    return {"ok": True}

@app.delete("/api/admin/schedule/special/{special_id}")
def admin_delete_special(special_id: int, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM special_days WHERE id = %s;", (special_id,))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

@app.put("/api/admin/schedule/override")
def admin_set_override(body: OverrideBody, sess: dict = Depends(require_admin)):
    if body.override not in ("auto", "on", "off"):
        raise HTTPException(status_code=400, detail="ערך לא תקין")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("INSERT INTO settings (key, value) VALUES ('delivery_override', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;", (body.override,))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

def _flat_categories():
    """[(id, "parent > child")] for every category a product can belong to."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute(
        """
        -- Subcategories, plus top-level categories that have no subcategories (otherwise a product
        -- assigned to one would lose its category on edit and disappear from the site)
        SELECT id, full_name FROM (
            SELECT sub.id, p.name || ' > ' || sub.name AS full_name, p.name AS k1, sub.name AS k2
            FROM Categories sub JOIN Categories p ON sub.parent_id = p.id
            UNION ALL
            SELECT c.id, c.name, c.name, ''
            FROM Categories c
            WHERE c.parent_id IS NULL AND NOT EXISTS (SELECT 1 FROM Categories ch WHERE ch.parent_id = c.id)
        ) t ORDER BY k1, k2;
        """
    )
    rows = cur.fetchall(); cur.close(); conn.close()
    return rows

@app.get("/api/admin/subcategories-flat")
def admin_get_subcategories_flat(sess: dict = Depends(require_staff)):
    return [{"id": r[0], "name": r[1]} for r in _flat_categories()]

ALLOWED_IMAGE_EXT = {"jpg", "jpeg", "png", "webp", "gif"}
MAX_IMAGE_BYTES = 8 * 1024 * 1024

@app.post("/api/admin/upload-image")
async def upload_image(file: UploadFile = File(...), studio: bool = False, ai: bool = False, sess: dict = Depends(require_staff)):
    """studio=1: the photo is cleaned up automatically (white background, centred, straightened).
    Besides the square site image, a 16:9 copy is saved next to it ("-wide") for Wolt."""
    # Images only, up to 8MB. Any other file (e.g. HTML) would be served from our own origin and could be used for an attack.
    ext = (file.filename or "").rsplit(".", 1)[-1].lower()
    if ext not in ALLOWED_IMAGE_EXT:
        raise HTTPException(status_code=400, detail="אפשר להעלות רק תמונה (jpg, png, webp, gif)")
    data = await file.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=400, detail="התמונה גדולה מדי (עד 8MB)")
    if not _image_kind(data):
        # The extension alone isn't enough: check the file really is an image
        raise HTTPException(status_code=400, detail="הקובץ לא נראה כמו תמונה תקינה")
    if ai:
        return await _ai_photo(data, sess)
    if studio:
        import asyncio, photo_studio
        if not photo_studio.available():
            raise HTTPException(status_code=503, detail="סידור התמונות האוטומטי לא מותקן בשרת")
        try:
            out = await asyncio.to_thread(photo_studio.process, data)
        except Exception as e:
            print(f"[PHOTO] processing failed: {e}")
            raise HTTPException(status_code=422, detail="לא הצלחתי לזהות את המוצר בתמונה. אפשר לצלם שוב (מוצר אחד, ברור, מקרוב) או להעלות את המקורית.")
        base = uuid.uuid4().hex
        with open(os.path.join(IMAGES_DIR, f"{base}.jpg"), "wb") as f:
            f.write(out["square"])
        with open(os.path.join(IMAGES_DIR, f"{base}-wide.jpg"), "wb") as f:
            f.write(out["wide"])
        return {"url": f"/images/{base}.jpg", "wide_url": f"/images/{base}-wide.jpg"}
    try:
        data, ext = _shrink_image_bytes(data, ext)
        filename = f"{uuid.uuid4().hex}.{ext}"
        with open(os.path.join(IMAGES_DIR, filename), "wb") as f:
            f.write(data)
        return {"url": f"/images/{filename}"}
    except Exception:
        raise HTTPException(status_code=400, detail="שגיאה בהעלאת התמונה")

# --- Product photo suggestions (by barcode, or from a link) ---
OFF_API_URL = os.environ.get("OFF_API_URL", "https://world.openfoodfacts.org/api/v2/product/{barcode}.json")
OFF_CREDIT = "תמונה: Open Food Facts, ברישיון CC BY-SA"
_img_fetch_hits = defaultdict(list)

def _public_host_ok(host):
    """Only fetch from public internet addresses (never the server's own network)."""
    import socket, ipaddress
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    return True

def _fetch_image(url, max_bytes=MAX_IMAGE_BYTES):
    """Downloads an image from a link the admin pasted. Redirects are followed by hand so every hop is checked."""
    import urllib.request, urllib.error, urllib.parse
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    followed_page = False
    for _ in range(6):
        u = urllib.parse.urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("קישור לא תקין")
        if os.environ.get("IMAGE_FETCH_ALLOW_LOCAL") != "1" and not _public_host_ok(u.hostname):
            raise ValueError("אי אפשר להוריד מהכתובת הזו")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; BakeParty-Shop/1.0)",
                                                   "Accept": "image/*,text/html;q=0.8,*/*;q=0.5"})
        try:
            resp = opener.open(req, timeout=15)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                url = urllib.parse.urljoin(url, e.headers["Location"]); continue
            raise ValueError(f"השרת החזיר שגיאה {e.code}")
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("התמונה גדולה מדי")
        if not _image_kind(data):
            # A product page (e.g. on the supplier's site) instead of the image itself:
            # take the page's main image, the one it declares for sharing (og:image).
            page_img = _page_main_image(data, url) if not followed_page else None
            if page_img:
                url, followed_page = page_img, True
                continue
            raise ValueError("לא מצאתי תמונה בקישור. אפשר להדביק קישור לעמוד המוצר או לתמונה עצמה.")
        return data
    raise ValueError("יותר מדי הפניות בקישור")

def _page_main_image(data, base_url):
    """The main image a web page declares (og:image, twitter:image, or a product schema image)."""
    import re, html as _h, urllib.parse
    text = data[:600000].decode("utf-8", "ignore")
    pats = [r'<meta[^>]+(?:property|name)=["\'](?:og:image(?::secure_url)?|twitter:image(?::src)?)["\'][^>]*content=["\']([^"\']+)',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\'](?:og:image|twitter:image)',
            r'"image"\s*:\s*(?:\[\s*)?"(https?:[^"]+)"']
    for pat in pats:
        m = re.search(pat, text, re.I)
        if m:
            u = _h.unescape(m.group(1).strip()).replace("\\/", "/")
            return urllib.parse.urljoin(base_url, u)
    return None

@app.get("/api/admin/products/{product_id}/image-suggestions")
def image_suggestions(product_id: int, sess: dict = Depends(require_admin)):
    """Photo suggestions for an existing product, by its saved barcode."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT name, barcode FROM Products WHERE id = %s;", (product_id,))
    r = cur.fetchone(); cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="מוצר לא נמצא")
    if not r[1]:
        return {"suggestions": [], "reason": "למוצר אין ברקוד שמור. ברקוד נשמר אוטומטית כשהמוצר מופיע בחשבונית עם ברקוד."}
    return _off_suggestions(r[1])

@app.get("/api/admin/image-suggestions")
def image_suggestions_by_barcode(barcode: str = "", sess: dict = Depends(require_staff)):
    """Photo suggestions for a barcode typed in by hand (e.g. while adding a new product)."""
    digits = "".join(ch for ch in barcode if ch.isdigit())
    if not (6 <= len(digits) <= 14):
        return {"suggestions": [], "reason": "מקלידים את הברקוד שעל האריזה (המספר מתחת לפסים)."}
    return _off_suggestions(digits)

def _off_suggestions(barcode):
    """Looks a barcode up in Open Food Facts (an open product database)."""
    import urllib.request
    try:
        req = urllib.request.Request(OFF_API_URL.format(barcode=barcode) + "?fields=product_name,brands,image_front_url,image_url",
                                     headers={"User-Agent": "BakeParty-Shop/1.0"})
        d = json.loads(urllib.request.urlopen(req, timeout=12).read())
    except Exception as e:
        print(f"[IMG] Open Food Facts lookup failed: {e}")
        return {"suggestions": [], "reason": "חיפוש התמונות לפי ברקוד (Open Food Facts) לא זמין כרגע. נסו שוב מאוחר יותר."}
    prod = d.get("product") or {}
    urls = [u for u in (prod.get("image_front_url"), prod.get("image_url")) if u]
    if d.get("status") != 1 or not urls:
        return {"suggestions": [], "reason": "לא נמצאה תמונה לפי הברקוד הזה (Open Food Facts)."}
    title = " ".join(x for x in (prod.get("brands"), prod.get("product_name")) if x)
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u); out.append({"url": u, "title": title, "source": "Open Food Facts", "credit": OFF_CREDIT})
    return {"suggestions": out}

_ai_photo_hits = defaultdict(list)

async def _ai_photo(data, sess):
    """AI studio photo (removes price stickers, white background). Saves the square + Wolt copies."""
    import asyncio, photo_studio, social
    _simple_rate_limit(_ai_photo_hits, str(sess["user_id"]), 40, 3600, "הרבה שיפורי AI בשעה האחרונה. נסו שוב מאוחר יותר.")
    t0 = time_module.time()
    try:
        out = await asyncio.to_thread(photo_studio.ai_process, data)
        print(f"[PHOTO] AI studio: {time_module.time() - t0:.1f}s, input {len(data) // 1024}KB")
    except social.SocialError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        print(f"[PHOTO] AI studio failed: {e}")
        raise HTTPException(status_code=422, detail="שיפור ה-AI לא הצליח. אפשר לנסות שוב.")
    base = uuid.uuid4().hex
    with open(os.path.join(IMAGES_DIR, f"{base}.jpg"), "wb") as f:
        f.write(out["square"])
    with open(os.path.join(IMAGES_DIR, f"{base}-wide.jpg"), "wb") as f:
        f.write(out["wide"])
    return {"url": f"/images/{base}.jpg", "wide_url": f"/images/{base}-wide.jpg", "errors": out.get("errors") or []}

class ImageAiBody(BaseModel):
    url: str

@app.post("/api/admin/image-ai")
async def image_ai(body: ImageAiBody, sess: dict = Depends(require_staff)):
    """AI studio for a photo already on the site (a product's current photo). Only our own /images files."""
    name = os.path.basename(body.url.split("?")[0])
    path = os.path.join(IMAGES_DIR, name)
    if not body.url.split("?")[0].startswith("/images/") or not name or not os.path.isfile(path):
        raise HTTPException(status_code=400, detail="אפשר לשפר רק תמונה שכבר שמורה באתר")
    with open(path, "rb") as f:
        data = f.read()
    return await _ai_photo(data, sess)

class ImageFromUrlBody(BaseModel):
    url: str
    studio: bool = False

@app.post("/api/admin/image-from-url")
async def image_from_url(body: ImageFromUrlBody, sess: dict = Depends(require_staff)):
    """Downloads an image (a suggestion, or a link pasted by the admin), optionally cleans it up,
    and returns its new address. Nothing is attached to a product until the product is saved."""
    import asyncio, photo_studio
    _simple_rate_limit(_img_fetch_hits, str(sess["user_id"]), 60, 3600, "יותר מדי הורדות תמונה. נסו שוב מאוחר יותר.")
    try:
        data = await asyncio.to_thread(_fetch_image, body.url.strip())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        raise HTTPException(status_code=400, detail="לא הצלחתי להוריד את התמונה מהקישור")
    base = uuid.uuid4().hex
    if body.studio and photo_studio.available():
        try:
            out = await asyncio.to_thread(photo_studio.process, data)
            with open(os.path.join(IMAGES_DIR, f"{base}.jpg"), "wb") as f:
                f.write(out["square"])
            with open(os.path.join(IMAGES_DIR, f"{base}-wide.jpg"), "wb") as f:
                f.write(out["wide"])
            return {"url": f"/images/{base}.jpg", "wide_url": f"/images/{base}-wide.jpg"}
        except Exception as e:
            print(f"[PHOTO] processing a downloaded image failed: {e}")
    ext = _image_kind(data)
    with open(os.path.join(IMAGES_DIR, f"{base}.{ext}"), "wb") as f:
        f.write(data)
    return {"url": f"/images/{base}.{ext}"}

# --- Automatic product photos by barcode ---
# After an invoice is applied (or on demand for the whole catalogue), products that have a barcode but
# no photo are looked up in Open Food Facts. A found photo is cleaned up like a phone photo (white
# background, centred) and attached, with its credit. Products that already have a photo are never touched.
_auto_img = {"queue": [], "running": False, "done": 0, "found": 0, "total": 0, "last_run": None}
_auto_img_lock = threading.Lock()

def _save_image_bytes(data):
    """Saves an image as it is (on a white square for the site, the original as the Wolt copy).
    The automatic cut-out was dropped: on white or patterned packaging it cut pieces out of the product.
    A studio photo is made only on request, with "🪄 שיפור AI". Returns its /images URL."""
    try:
        return _save_square_copy(data)
    except Exception as e:
        print(f"[PHOTO] saving an automatic photo as a square failed, keeping the file as is: {e}")
    base = uuid.uuid4().hex
    ext = _image_kind(data) or "jpg"
    with open(os.path.join(IMAGES_DIR, f"{base}.{ext}"), "wb") as f:
        f.write(data)
    return f"/images/{base}.{ext}"

def _save_square_copy(data):
    """For photos that are already catalogue photos (e.g. from Wolt): no cut-out, just placed on a white
    square for the site; the original is kept as the wide copy."""
    import io
    from PIL import Image, ImageOps
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA"); bg = Image.new("RGB", img.size, (255, 255, 255)); bg.paste(img, mask=img.split()[-1]); img = bg
    img = img.convert("RGB")
    base = uuid.uuid4().hex
    img.save(os.path.join(IMAGES_DIR, f"{base}-wide.jpg"), "JPEG", quality=88, optimize=True)
    img.thumbnail((920, 920))
    canvas = Image.new("RGB", (1000, 1000), (255, 255, 255))
    canvas.paste(img, ((1000 - img.width) // 2, (1000 - img.height) // 2))
    canvas.save(os.path.join(IMAGES_DIR, f"{base}.jpg"), "JPEG", quality=88, optimize=True)
    return f"/images/{base}.jpg"

def _auto_image_for(pid, src_url=None):
    """True if a photo was found and attached to product pid.
    src_url: a known image (from the shop's own Wolt menu); otherwise search by the product's barcode."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT barcode, COALESCE(image_url, '') FROM Products WHERE id = %s;", (pid,))
    r = cur.fetchone(); cur.close(); conn.close()
    if not r:
        return False
    barcode, current = r
    if current and not current.startswith("http"):
        return False                     # already has its own photo on the site: never replaced
    if current and not src_url:
        return False                     # linked from elsewhere: only replaced by a known photo (Wolt's)
    if not src_url and not barcode:
        return False
    if src_url:
        try:
            url, credit = _save_square_copy(_fetch_image(src_url)), None
        except Exception as e:
            print(f"[IMG] copying the Wolt photo of product {pid} failed: {e}")
            return False
    else:
        sug = _off_suggestions(r[0]).get("suggestions") or []
        if not sug:
            return False
        try:
            url, credit = _save_image_bytes(_fetch_image(sug[0]["url"])), sug[0].get("credit")
        except Exception as e:
            print(f"[IMG] automatic photo for product {pid} failed: {e}")
            return False
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""UPDATE Products SET image_url = %s, image_credit = %s
                   WHERE id = %s AND (COALESCE(image_url, '') = '' OR image_url LIKE 'http%%');""", (url, credit, pid))
    ok = cur.rowcount == 1
    conn.commit(); cur.close(); conn.close()
    return ok

def _auto_images_worker():
    while True:
        with _auto_img_lock:
            if not _auto_img["queue"]:
                _auto_img["running"] = False
                _auto_img["last_run"] = datetime.now(timezone.utc).isoformat()
                return
            pid, src = _auto_img["queue"].pop(0)
        try:
            found = _auto_image_for(pid, src)
        except Exception as e:
            print(f"[IMG] automatic photo for product {pid} failed: {e}"); found = False
        with _auto_img_lock:
            _auto_img["done"] += 1
            _auto_img["found"] += 1 if found else 0
        time_module.sleep(0.2 if src else 0.8)   # Open Food Facts asks for no more than ~100 product lookups a minute

def queue_auto_images(pids, sources=None):
    """Adds products to the background photo search. sources: {product id: image url} for photos
    that are already known (Wolt). Returns how many were added."""
    sources = sources or {}
    pids = [int(p) for p in dict.fromkeys(pids)]
    with _auto_img_lock:
        queued = {q[0] for q in _auto_img["queue"]}
        new = [(p, sources.get(p)) for p in pids if p not in queued]
        if not new:
            return 0
        if not _auto_img["running"]:
            _auto_img.update({"done": 0, "found": 0, "total": 0})
        _auto_img["queue"].extend(new)
        _auto_img["total"] += len(new)
        start = not _auto_img["running"]
        _auto_img["running"] = True
    if start:
        threading.Thread(target=_auto_images_worker, daemon=True).start()
    return len(new)

def _products_missing_photo(cur, ids=None):
    sql = ("SELECT id FROM Products WHERE COALESCE(image_url, '') = '' AND COALESCE(barcode, '') <> ''"
           + (" AND id = ANY(%s)" if ids is not None else "") + " ORDER BY id;")
    cur.execute(sql, (list(ids),) if ids is not None else ())
    return [r[0] for r in cur.fetchall()]

@app.post("/api/admin/auto-images")
def start_auto_images(sess: dict = Depends(require_admin)):
    """Searches photos for every product that has a barcode and no photo."""
    conn = get_conn(); cur = conn.cursor()
    ids = _products_missing_photo(cur)
    cur.close(); conn.close()
    added = queue_auto_images(ids)
    _audit(sess, "auto_images", "products", None, {"queued": added})
    return {"queued": added, **auto_images_status(sess)}

@app.get("/api/admin/auto-images")
def auto_images_status(sess: dict = Depends(require_admin)):
    with _auto_img_lock:
        st = {k: _auto_img[k] for k in ("running", "done", "found", "total", "last_run")}
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE COALESCE(barcode, '') <> '') FROM Products WHERE COALESCE(image_url, '') = '';")
    r = cur.fetchone()
    cur.execute("SELECT COUNT(*) FROM Products WHERE image_url LIKE 'http%';")
    external = cur.fetchone()[0]
    cur.close(); conn.close()
    return {**st, "without_photo": r[0], "without_photo_with_barcode": r[1], "external": external}

@app.post("/api/admin/images/copy-external")
def copy_external_images(sess: dict = Depends(require_admin)):
    """Saves a copy on the site of every product photo that is only a link to another site (mostly Wolt's
    image servers), so a photo deleted or changed there doesn't disappear from the site. Runs in the
    background with the automatic photos; a photo that can't be downloaded keeps its link."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, image_url FROM Products WHERE image_url LIKE 'http%' ORDER BY id;")
    sources = {pid: url for pid, url in cur.fetchall()}
    cur.close(); conn.close()
    if not sources:
        raise HTTPException(status_code=400, detail="✓ כל התמונות כבר שמורות באתר")
    added = queue_auto_images(list(sources), sources)
    _audit(sess, "copy_external_images", "products", None, {"queued": added})
    return {"queued": added, **auto_images_status(sess)}

# --- Photo library ---
# Anyone on the staff can photograph products and upload them here, many at once. Each photo is cleaned
# up like a product photo (white background, centred, straightened) in the background. When editing or
# adding a product, the admin picks a photo from the library; it is then marked as used.
_lib_worker = {"running": False}
_lib_lock = threading.Lock()
_lib_upload_hits = defaultdict(list)

def _lib_process_pending():
    while True:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT id, original_url FROM photo_library WHERE status = 'processing' ORDER BY id LIMIT 1;")
        r = cur.fetchone(); cur.close(); conn.close()
        if not r:
            _lib_read_names()
            with _lib_lock:
                _lib_worker["running"] = False
            return
        pid, orig = r
        url, barcode, status = None, None, "ready"
        try:
            with open(os.path.join(IMAGES_DIR, os.path.basename(orig)), "rb") as f:
                data = f.read()
            codes = _decode_barcodes(data)
            barcode = codes[0] if codes else None
            url = orig           # kept as photographed (only read for a barcode)
        except Exception as e:
            print(f"[LIB] photo {pid} could not be read: {e}")
            status = "failed"
        conn = get_conn(); cur = conn.cursor()
        cur.execute("UPDATE photo_library SET url = %s, barcode = COALESCE(barcode, %s), status = %s WHERE id = %s;",
                    (url, barcode, status, pid))
        conn.commit(); cur.close(); conn.close()

def _lib_read_names(limit=500):
    """Reads the packaging in library photos that are still free (AI: product name, size, barcode),
    so the invoice screen can find a photo by the product's name. Each photo is read once."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return
    for _ in range(limit):
        conn = get_conn(); cur = conn.cursor()
        cur.execute("""SELECT id, COALESCE(original_url, url) FROM photo_library WHERE NOT ai_read AND status = 'ready'
                       AND used_product_id IS NULL ORDER BY id DESC LIMIT 1;""")
        r = cur.fetchone(); cur.close(); conn.close()
        if not r:
            return
        pid, url = r
        name, bc = None, None
        try:
            with open(os.path.join(IMAGES_DIR, os.path.basename(url)), "rb") as f:
                read = invoice_ai.identify_photo(f.read(), api_key)
            name = " ".join(x for x in (read.get("name"), read.get("size") if read.get("size") and read.get("size") not in (read.get("name") or "") else None) if x) or None
            bc = "".join(ch for ch in str(read.get("barcode") or "") if ch.isdigit())
            bc = bc if 8 <= len(bc) <= 14 else None
        except RuntimeError as e:
            if "לא זיהה" not in str(e) and "לא תקינה" not in str(e):
                print(f"[LIB] reading photo names stopped: {e}")
                return          # no credit / service down: try again later
        except Exception as e:
            print(f"[LIB] reading photo {pid} failed: {e}")
        conn = get_conn(); cur = conn.cursor()
        cur.execute("UPDATE photo_library SET ai_read = TRUE, ai_name = %s, barcode = COALESCE(barcode, %s) WHERE id = %s;",
                    ((name or "")[:300] or None, bc, pid))
        conn.commit(); cur.close(); conn.close()

def _lib_kick():
    with _lib_lock:
        if _lib_worker["running"]:
            return
        _lib_worker["running"] = True
    threading.Thread(target=_lib_process_pending, daemon=True).start()

def _lib_row(r):
    return {"id": r[0], "url": r[1], "original_url": r[2], "label": r[3], "barcode": r[4], "status": r[5],
            "uploaded_by": r[6], "created_at": r[7].isoformat() if r[7] else None,
            "used_product_id": r[8], "used_product_name": r[9],
            # photographed for a specific product (from the "needs a photo" list), waiting for approval
            "for_product_id": r[10], "for_product_name": r[11], "for_product_has_image": bool(r[12]),
            # a product on the site with the barcode read from the photo
            "match_product_id": r[13], "match_product_name": r[14], "match_product_has_image": bool(r[15]),
            "ai_name": r[16] if len(r) > 16 else None}    # what the AI read on the packaging

_LIB_SELECT = """SELECT l.id, l.url, l.original_url, l.label, l.barcode, l.status, l.uploaded_by_name, l.created_at,
                        l.used_product_id, p.name,
                        l.for_product_id, fp.name, COALESCE(fp.image_url, '') <> '',
                        mp.id, mp.name, COALESCE(mp.image_url, '') <> '', l.ai_name
                 FROM photo_library l
                 LEFT JOIN Products p ON p.id = l.used_product_id
                 LEFT JOIN Products fp ON fp.id = l.for_product_id
                 LEFT JOIN LATERAL (SELECT id, name, image_url FROM Products
                                    WHERE l.barcode IS NOT NULL AND barcode IS NOT NULL
                                      AND ltrim(barcode, '0') = ltrim(l.barcode, '0')
                                    ORDER BY id LIMIT 1) mp ON TRUE"""

@app.post("/api/library/photos")
async def library_upload(file: UploadFile = File(...), label: str = "", product_id: Optional[int] = None,
                         sess: dict = Depends(require_staff)):
    """One photo per request (the page uploads a batch one by one, so a weak connection doesn't lose all).
    product_id: photographed for that product (from the "needs a photo" list); the admin approves it."""
    _simple_rate_limit(_lib_upload_hits, str(sess["user_id"]), 600, 3600, "הועלו הרבה תמונות בשעה האחרונה. אפשר להמשיך בעוד קצת.")
    data = await file.read(MAX_IMAGE_BYTES * 2 + 1)
    if len(data) > MAX_IMAGE_BYTES * 2:
        raise HTTPException(status_code=400, detail="התמונה גדולה מדי (עד 16MB)")
    ext = _image_kind(data)
    if not ext:
        raise HTTPException(status_code=400, detail="הקובץ לא נראה כמו תמונה")
    data, ext = _shrink_image_bytes(data, ext)      # phone photos are 3-6MB; 2000px is plenty
    name = f"lib-{uuid.uuid4().hex}.{ext}"
    with open(os.path.join(IMAGES_DIR, name), "wb") as f:
        f.write(data)
    conn = get_conn(); cur = conn.cursor()
    if product_id is not None:
        cur.execute("SELECT name FROM Products WHERE id = %s;", (product_id,))
        pr = cur.fetchone()
        if not pr:
            cur.close(); conn.close()
            raise HTTPException(status_code=400, detail="המוצר לא נמצא")
        label = label or pr[0]
    cur.execute("""INSERT INTO photo_library (original_url, label, uploaded_by, uploaded_by_name, for_product_id)
                   VALUES (%s, %s, %s, %s, %s) RETURNING id;""",
                (f"/images/{name}", (label or "").strip()[:200] or None, sess["user_id"], sess.get("name"), product_id))
    new_id = cur.fetchone()[0]
    replaces = False
    if product_id is not None:
        cur.execute("SELECT COALESCE(image_url, '') <> '' FROM Products WHERE id = %s;", (product_id,))
        replaces = bool((cur.fetchone() or [False])[0])
    conn.commit(); cur.close(); conn.close()
    _lib_kick()
    if replaces and sess.get("role") != "admin":
        # A new photo suggested for a product that already has one: tell the admin (approval replaces it)
        threading.Thread(target=push_to_admins, args=("📸 תמונה חדשה למוצר מחכה לאישור",
                         f"{sess.get('name') or 'עובד/ת'}: {(label or '')[:60]}", "/photos?show=pending"), daemon=True).start()
    return {"id": new_id}

@app.get("/api/library/photos")
def library_list(unused: bool = False, pending: bool = False, q: str = "", barcode: str = "", product_id: Optional[int] = None,
                 limit: int = 120, sess: dict = Depends(require_staff)):
    """Newest first. With barcode / product_id (when picking for a product): photos taken for that product,
    then photos with its barcode, come first."""
    conds, params = [], []
    if unused:
        conds.append("l.used_product_id IS NULL")
    if pending:
        conds.append("l.used_product_id IS NULL AND l.for_product_id IS NOT NULL")
    if q.strip():
        conds.append("(l.label ILIKE %s OR l.barcode LIKE %s OR l.ai_name ILIKE %s)"); params += [f"%{q.strip()}%"] * 3
    sql = _LIB_SELECT + (" WHERE " + " AND ".join(conds) if conds else "") + " ORDER BY l.id DESC LIMIT %s;"
    conn = get_conn(); cur = conn.cursor()
    cur.execute(sql, params + [max(1, min(int(limit), 500))])
    rows = [_lib_row(r) for r in cur.fetchall()]
    first = []
    if product_id:
        cur.execute(_LIB_SELECT + " WHERE l.for_product_id = %s AND l.used_product_id IS NULL ORDER BY l.id DESC LIMIT 20;", (product_id,))
        first += [dict(_lib_row(r), for_this=True) for r in cur.fetchall()]
    bc = "".join(ch for ch in barcode if ch.isdigit())
    if bc:
        cur.execute(_LIB_SELECT + " WHERE l.barcode = ANY(%s) ORDER BY l.id DESC LIMIT 20;", (list(_barcode_variants(bc)),))
        first += [dict(_lib_row(r), same_barcode=True) for r in cur.fetchall()]
    if first:
        seen, merged = set(), []
        for x in first + rows:
            if x["id"] not in seen:
                seen.add(x["id"]); merged.append(x)
        rows = merged
    cur.execute("""SELECT COUNT(*) FILTER (WHERE used_product_id IS NULL), COUNT(*), COUNT(*) FILTER (WHERE status = 'processing'),
                          COUNT(*) FILTER (WHERE used_product_id IS NULL AND for_product_id IS NOT NULL)
                   FROM photo_library;""")
    c = cur.fetchone(); cur.close(); conn.close()
    if c[2]:
        _lib_kick()     # resume after a restart
    return {"photos": rows, "unused": c[0], "total": c[1], "processing": c[2], "pending": c[3]}

@app.get("/api/library/missing")
def library_missing(q: str = "", limit: int = 60, offset: int = 0, sess: dict = Depends(require_staff)):
    """Products on the site that have no photo yet ("what still needs a photo"), and whether a photo
    for them is already waiting for approval."""
    conds, params = ["COALESCE(p.image_url, '') = ''", "p.category_id IS NOT NULL", "NOT p.hidden"], []
    if q.strip():
        conds.append("(p.name ILIKE %s OR p.barcode LIKE %s)"); params += [f"%{q.strip()}%", f"%{q.strip()}%"]
    where = " AND ".join(conds)
    conn = get_conn(); cur = conn.cursor()
    cur.execute(f"SELECT COUNT(*) FROM Products p WHERE {where};", params)
    total = cur.fetchone()[0]
    cur.execute(f"""SELECT p.id, p.name, c.name, p.barcode,
                           EXISTS (SELECT 1 FROM photo_library l WHERE l.for_product_id = p.id AND l.used_product_id IS NULL)
                    FROM Products p LEFT JOIN Categories c ON c.id = p.category_id
                    WHERE {where} ORDER BY c.name NULLS LAST, p.name LIMIT %s OFFSET %s;""",
                params + [max(1, min(int(limit), 200)), max(0, int(offset))])
    items = [{"id": r[0], "name": r[1], "category": r[2], "barcode": r[3], "photo_waiting": r[4]} for r in cur.fetchall()]
    cur.close(); conn.close()
    return {"total": total, "items": items}

@app.post("/api/library/photos/{photo_id}/reject")
def library_reject(photo_id: int, sess: dict = Depends(require_admin)):
    """Not approved for the product it was taken for: it stays in the library as a general photo."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE photo_library SET for_product_id = NULL WHERE id = %s;", (photo_id,))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

class LibraryPhotoBody(BaseModel):
    label: Optional[str] = None
    barcode: Optional[str] = None

@app.patch("/api/library/photos/{photo_id}")
def library_update(photo_id: int, body: LibraryPhotoBody, sess: dict = Depends(require_staff)):
    fields = body.model_dump(exclude_unset=True)
    if "label" in fields:
        fields["label"] = (fields["label"] or "").strip()[:200] or None
    if "barcode" in fields:
        fields["barcode"] = "".join(ch for ch in str(fields["barcode"] or "") if ch.isdigit())[:40] or None
    if not fields:
        return {"ok": True}
    conn = get_conn(); cur = conn.cursor()
    cur.execute(f"UPDATE photo_library SET {', '.join(f'{k} = %s' for k in fields)} WHERE id = %s;", list(fields.values()) + [photo_id])
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

@app.delete("/api/library/photos/{photo_id}")
def library_delete(photo_id: int, sess: dict = Depends(require_staff)):
    """Staff can delete their own photos; the admin any photo. A photo already used by a product
    stays on the product (only the library entry goes)."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT uploaded_by, url, original_url, used_product_id FROM photo_library WHERE id = %s;", (photo_id,))
    r = cur.fetchone()
    if not r:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="התמונה לא נמצאה")
    if sess["role"] != "admin" and r[0] != sess["user_id"]:
        cur.close(); conn.close()
        raise HTTPException(status_code=403, detail="אפשר למחוק רק תמונות שהעלית")
    cur.execute("DELETE FROM photo_library WHERE id = %s;", (photo_id,))
    conn.commit(); cur.close(); conn.close()
    # Remove the files, except any a product is showing
    for u in {r[1], r[2]} - {None}:
        if not u.startswith("/images/") or _image_in_use(u):
            continue
        for fn in {os.path.basename(u), os.path.basename(u).replace(".jpg", "-wide.jpg")}:
            try:
                os.remove(os.path.join(IMAGES_DIR, fn))
            except OSError:
                pass
    return {"ok": True}

def _shrink_image_bytes(data, ext, max_side=2000, min_bytes=900_000):
    """Large photos are scaled down to max_side px (same format). Small files and GIFs stay as they are."""
    ext = (ext or "jpg").lower().replace("jpeg", "jpg")
    if len(data) < min_bytes or ext == "gif":
        return data, ext
    try:
        from PIL import Image, ImageOps
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        img.thumbnail((max_side, max_side), Image.LANCZOS)
        buf = io.BytesIO()
        if ext == "png":
            img.save(buf, "PNG", optimize=True)
        elif ext == "webp":
            img.save(buf, "WEBP", quality=85)
        else:
            img.convert("RGB").save(buf, "JPEG", quality=85, optimize=True); ext = "jpg"
        out = buf.getvalue()
        return (out, ext) if len(out) < len(data) else (data, ext)
    except Exception as e:
        print(f"[IMG] shrink failed, keeping the original: {e}")
        return data, ext

# ---------------------------------------------------------------- Storage (the images volume)
_IMG_RE = re.compile(r"/images/([A-Za-z0-9_.-]+)")

def _images_in_use(cur):
    """Every file name some record points to (plus the "-wide" Wolt copy of each)."""
    used = set()
    for sql in ("SELECT image_url FROM Products", "SELECT suggested_image FROM Products", "SELECT image_redo FROM Products", "SELECT image_url FROM Categories", "SELECT photo_url FROM reviews",
                "SELECT avatar_url FROM users", "SELECT image_url FROM order_items",
                "SELECT url FROM photo_library", "SELECT original_url FROM photo_library",
                "SELECT value FROM settings", # drafts that were replaced or skipped keep their files for two weeks only
                "SELECT image_url FROM social_posts WHERE status NOT IN ('replaced', 'skipped') OR created_at > NOW() - INTERVAL '14 days'",
                "SELECT video_url FROM social_posts WHERE status NOT IN ('replaced', 'skipped') OR created_at > NOW() - INTERVAL '14 days'",
                "SELECT video_frame_url FROM social_posts WHERE status NOT IN ('replaced', 'skipped') OR created_at > NOW() - INTERVAL '14 days'"):
        try:
            cur.execute("SAVEPOINT sp_img;")
            cur.execute(sql + ";")
            for (v,) in cur.fetchall():
                for fn in _IMG_RE.findall(v or ""):
                    used.add(fn)
                    if fn.endswith(".jpg"):
                        used.add(fn[:-4] + "-wide.jpg")
            cur.execute("RELEASE SAVEPOINT sp_img;")
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT sp_img;")
    return used

def _storage_report(cur, grace_days=3):
    import shutil
    used = _images_in_use(cur)
    now = time_module.time()
    rep = {"files": 0, "bytes": 0, "unused_files": 0, "unused_bytes": 0, "large_files": 0, "large_bytes": 0}
    unused, large = [], []
    for fn in os.listdir(IMAGES_DIR):
        path = os.path.join(IMAGES_DIR, fn)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if not os.path.isfile(path):
            continue
        rep["files"] += 1; rep["bytes"] += st.st_size
        if fn not in used:
            if now - st.st_mtime > grace_days * 86400:      # fresh files may be an edit in progress
                rep["unused_files"] += 1; rep["unused_bytes"] += st.st_size; unused.append(path)
        elif st.st_size >= 900_000 and not fn.endswith(".gif"):
            rep["large_files"] += 1; rep["large_bytes"] += st.st_size; large.append(path)
    du = shutil.disk_usage(IMAGES_DIR)
    rep.update({"disk_total": du.total, "disk_used": du.used, "disk_free": du.free,
                "percent": round(du.used * 100 / du.total, 1) if du.total else None})
    return rep, unused, large

@app.get("/api/admin/storage")
def admin_storage(sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    try:
        rep, _, _ = _storage_report(cur)
    finally:
        cur.close(); conn.close()
    return rep

@app.post("/api/admin/storage/cleanup")
def admin_storage_cleanup(sess: dict = Depends(require_admin)):
    return _storage_cleanup(sess)

def _storage_cleanup(actor=None):
    """Deletes image files no record uses (older than 3 days) and scales down big photos in use
    (same file name, so nothing that points to them breaks). actor None: the weekly automatic run."""
    conn = get_conn(); cur = conn.cursor()
    try:
        before, unused, large = _storage_report(cur)
    finally:
        cur.close(); conn.close()
    deleted = freed = shrunk = 0
    for path in unused:
        try:
            sz = os.path.getsize(path); os.remove(path); deleted += 1; freed += sz
        except OSError:
            pass
    for path in large:
        ext = path.rsplit(".", 1)[-1].lower()
        try:
            with open(path, "rb") as f:
                data = f.read()
            out, new_ext = _shrink_image_bytes(data, ext)
            if len(out) < len(data) and (new_ext == ext or (ext == "jpeg" and new_ext == "jpg")):
                tmp = path + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(out)
                os.replace(tmp, path); shrunk += 1; freed += len(data) - len(out)
        except Exception as e:
            print(f"[STORAGE] shrink {os.path.basename(path)} failed: {e}")
    _audit(actor, "storage_cleanup" if actor else "storage_cleanup_auto", "storage", None,
           {"deleted": deleted, "shrunk": shrunk, "freed_mb": round(freed / 1e6, 1)})
    conn = get_conn(); cur = conn.cursor()
    try:
        after, _, _ = _storage_report(cur)
    finally:
        cur.close(); conn.close()
    return {"deleted": deleted, "shrunk": shrunk, "freed": freed, "before": before, "after": after}

STORAGE_AUTO_CLEAN_KEY = "storage_auto_cleaned"     # date of the last weekly automatic clean-up

def run_storage_watch():
    """Once a day: once a week the clean-up runs by itself (unused photos, over 3 days old), and the admins
    are warned when the images volume is over 85% full."""
    import shutil
    today = datetime.now(ISRAEL_TZ).date()
    conn = get_conn(); cur = conn.cursor()
    try:
        last = _setting_get(cur, STORAGE_AUTO_CLEAN_KEY)
        due = not last or (today - date.fromisoformat(last)).days >= 7
        if due:
            _setting_set(cur, STORAGE_AUTO_CLEAN_KEY, today.isoformat()); conn.commit()
    finally:
        cur.close(); conn.close()
    if due:
        try:
            res = _storage_cleanup(None)
            if res["deleted"] or res["shrunk"]:
                print(f"[STORAGE] weekly clean-up: {res['deleted']} deleted, {res['freed'] / 1e6:.1f}MB freed, "
                      f"{res['after'].get('percent')}% used")
        except Exception as e:
            print(f"[STORAGE] weekly clean-up failed: {e}")
    du = shutil.disk_usage(IMAGES_DIR)
    pct = du.used * 100 / du.total if du.total else 0
    if pct < 85:
        return
    today = datetime.now(ISRAEL_TZ).date().isoformat()
    conn = get_conn(); cur = conn.cursor()
    try:
        if _setting_get(cur, "storage_warned") == today:
            return
        _setting_set(cur, "storage_warned", today); conn.commit()
    finally:
        cur.close(); conn.close()
    push_to_admins("💾 האחסון של התמונות כמעט מלא", f"{pct:.0f}% בשימוש. בפאנל ← צוות ומשתמשים ← \"ניקוי אחסון\".",
                   "/admin.html#staff")
    if whatsapp_admin_number():
        send_whatsapp(whatsapp_admin_number(), f"💾 כונן התמונות באתר מלא ב-{pct:.0f}% (נשארו {du.free / 1e6:.0f}MB), גם אחרי הניקוי השבועי. "
                      "כדאי להגדיל אותו ב-Railway: Volume ← Settings (5GB עולה בערך $0.75 לחודש).")

def _image_in_use(url):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM Products WHERE image_url = %s LIMIT 1;", (url,))
    r = cur.fetchone(); cur.close(); conn.close()
    return bool(r)

class LibraryUseBody(BaseModel):
    product_id: Optional[int] = None
    clean: bool = False          # True: white background / centred copy for the product; False: the photo as is
    ai: bool = False             # True: AI studio copy (removes price stickers)
    mark_only: bool = False      # only mark as used (the product already got the photo when it was created)

@app.post("/api/library/photos/{photo_id}/use")
async def library_use(photo_id: int, body: LibraryUseBody, sess: dict = Depends(require_staff)):
    """Marks a library photo as used. With product_id, also sets it as that product's photo right away.
    An employee may only take a photo for a new product (no product yet, or just marking it used)."""
    import asyncio
    if sess.get("role") != "admin" and body.product_id and not body.mark_only:
        raise HTTPException(status_code=403, detail="רק המנהלת יכולה להחליף תמונה של מוצר קיים")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT COALESCE(original_url, url), status FROM photo_library WHERE id = %s;", (photo_id,))
    r = cur.fetchone()
    cur.close(); conn.close()
    if not r or not r[0]:
        raise HTTPException(status_code=400, detail="התמונה עוד בעיבוד או לא נמצאה")
    url = r[0]
    if body.ai or body.clean:
        # A cleaned copy for the product; the library photo itself stays as photographed
        try:
            with open(os.path.join(IMAGES_DIR, os.path.basename(url)), "rb") as f:
                data = f.read()
        except OSError:
            raise HTTPException(status_code=400, detail="קובץ התמונה לא נמצא")
        if body.ai:
            url = (await _ai_photo(data, sess))["url"]
        else:
            try:
                url = await asyncio.to_thread(_save_image_bytes, data)
            except Exception as e:
                print(f"[LIB] clean-up of photo {photo_id} failed, using it as is: {e}")
    conn = get_conn(); cur = conn.cursor()
    if body.product_id and not body.mark_only:
        cur.execute("UPDATE Products SET image_url = %s, image_credit = NULL WHERE id = %s;", (url, body.product_id))
    cur.execute("UPDATE photo_library SET used_product_id = %s, used_at = NOW() WHERE id = %s;", (body.product_id, photo_id))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "url": url}

# --- Find a product from a photo ---
_identify_hits = defaultdict(list)

def _decode_barcodes(data):
    """Barcode numbers visible in a photo (EAN/UPC), read locally without any outside service."""
    try:
        import io, numpy as np, cv2
        from PIL import Image, ImageOps
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
        img.thumbnail((1600, 1600))
        bgr = cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)
        det = cv2.barcode.BarcodeDetector()
        found = []
        # A few versions of the photo: the decoder sometimes misses on one and reads another
        # (very sharp or very large images, or a barcode printed sideways).
        variants = (lambda: bgr, lambda: cv2.GaussianBlur(bgr, (3, 3), 0), lambda: cv2.resize(bgr, None, fx=0.5, fy=0.5),
                    lambda: cv2.rotate(bgr, cv2.ROTATE_90_CLOCKWISE))
        for make in variants:
            ok, infos = det.detectAndDecodeMulti(make())[:2]
            for t in (infos or ()):
                d = "".join(ch for ch in str(t) if ch.isdigit())
                if 8 <= len(d) <= 14 and d not in found:
                    found.append(d)
            if found:
                break
        return found
    except Exception as e:
        print(f"[PHOTO] barcode reading failed: {e}")
        return []

def _barcode_variants(bc):
    """A shop's barcode may have been saved with or without a leading zero (UPC-A vs EAN-13)."""
    bc = bc.lstrip("0")
    return {bc, "0" + bc, "00" + bc}

def _product_card(cur, pid, extra=None):
    cur.execute("SELECT id, name, price, COALESCE(image_url, ''), barcode, stock_quantity FROM Products WHERE id = %s;", (pid,))
    r = cur.fetchone()
    if not r:
        return None
    return {"id": r[0], "name": r[1], "price": float(r[2]), "image": r[3] or None, "barcode": r[4],
            "in_stock": (r[5] or 0) > 0, **(extra or {})}

@app.post("/api/admin/identify-photo")
async def identify_photo(file: UploadFile = File(...), sess: dict = Depends(require_admin)):
    """Finds which product is in a photo: the barcode is read first (free and exact); if there is
    none, or it isn't in the shop yet, the AI reads the packaging and the name is matched."""
    import asyncio
    _simple_rate_limit(_identify_hits, str(sess["user_id"]), 120, 3600, "יותר מדי זיהויים בשעה. נסו שוב מאוחר יותר.")
    data = await file.read(MAX_IMAGE_BYTES * 2 + 1)
    if len(data) > MAX_IMAGE_BYTES * 2 or not _image_kind(data):
        raise HTTPException(status_code=400, detail="צריך תמונה (עד 16MB)")
    barcodes = await asyncio.to_thread(_decode_barcodes, data)
    conn = get_conn(); cur = conn.cursor()
    try:
        def by_barcode(codes):
            for bc in codes:
                cur.execute("SELECT id FROM Products WHERE barcode = ANY(%s) ORDER BY id LIMIT 1;", (list(_barcode_variants(bc)),))
                r = cur.fetchone()
                if r:
                    return bc, r[0]
            return None, None
        bc, pid = by_barcode(barcodes)
        if pid:
            return {"source": "barcode", "barcode": bc, "name": None, "match": _product_card(cur, pid), "candidates": []}
        name, ai_error = None, None
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if api_key:
            try:
                read = await asyncio.to_thread(invoice_ai.identify_photo, data, api_key)
            except RuntimeError as e:
                read, ai_error = {}, str(e)
            ai_bc = "".join(ch for ch in str(read.get("barcode") or "") if ch.isdigit())
            if ai_bc and ai_bc not in barcodes and 8 <= len(ai_bc) <= 14:
                barcodes.append(ai_bc)
                bc, pid = by_barcode([ai_bc])
                if pid:
                    return {"source": "barcode", "barcode": bc, "name": read.get("name"), "match": _product_card(cur, pid), "candidates": []}
            name = " ".join(x for x in (read.get("name"), read.get("size") if read.get("size") and read.get("size") not in (read.get("name") or "") else None) if x) or None
        cands, match = [], None
        if name:
            catalog = _load_catalog(cur)
            m, _method, cs = _match_line({"suggested_name": name, "description": " ".join(x for x in (read.get("brand"), name) if x)},
                                         catalog, {}, {})
            cands = [c for c in (_product_card(cur, c["id"], {"score": c["score"]}) for c in cs) if c]
            match = cands[0] if m and cands else None
        return {"source": "ai" if name else "none", "barcode": barcodes[0] if barcodes else None, "name": name,
                "match": match, "candidates": [c for c in cands if not match or c["id"] != match["id"]], "ai_error": ai_error}
    finally:
        cur.close(); conn.close()

# --- Products & Categories ---

COLOR_NOTE = "ננסה לדאוג שתקבלו את הצבע שבחרתם, בהתאם לזמינות במלאי."

def _colors(raw):
    """Products.color_options (JSON list) -> clean list of colour names; [] when there's no choice."""
    try:
        vals = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except ValueError:
        return []
    out = []
    for v in vals if isinstance(vals, list) else []:
        v = " ".join(str(v or "").split())[:40]
        if v and v not in out:
            out.append(v)
    return out[:30] if len(out) > 1 else []

def _colors_out(raw, colors_raw):
    """The product's colours that are marked out of stock (only ones it still has)."""
    try:
        vals = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except ValueError:
        vals = []
    have = _colors(colors_raw)
    return [c for c in have if isinstance(vals, list) and c in vals]

def _search_terms(vals, name=""):
    """A list (or comma separated text) of search words -> clean comma separated text: no duplicates, nothing
    that is already the product's name, short. '' when there's nothing."""
    if isinstance(vals, str):
        vals = re.split(r"[,\n،]+", vals)
    out, seen, nm = [], set(), " ".join(str(name or "").split()).lower()
    for v in vals if isinstance(vals, list) else []:
        v = " ".join(str(v or "").replace(",", " ").split())[:40]
        k = v.lower()
        if len(v) < 2 or k in seen or k == nm:
            continue
        seen.add(k); out.append(v)
    return ", ".join(out[:15])

def _colors_json(vals):
    c = _colors(vals if isinstance(vals, list) else [])
    return json.dumps(c, ensure_ascii=False) if c else None

def _with_color_note(notes, colors):
    """The availability line is always added to a product's description when it has colours."""
    notes = (notes or "").strip()
    if not colors or COLOR_NOTE in notes:
        return notes or None
    return (notes + "\n" if notes else "") + COLOR_NOTE

def _serialize_products(rows):
    data = []
    for p in rows:
        cat_ids = list(p[10]) if len(p) > 10 and p[10] else []
        if p[6] and p[6] not in cat_ids:
            cat_ids.append(p[6])
        
        is_on_sale = p[11] if len(p) > 11 else False
        sale_price = float(p[12]) if len(p) > 12 and p[12] is not None else None
        sale_label = p[13] if len(p) > 13 else None
            
        data.append({
            "id": p[0], "name": p[1], "price": float(p[2]), "in_stock": p[3] > 0, 
            "category": p[4], "image": p[5] if p[5] else PLACEHOLDER, "category_id": p[6],
            "weight_grams": p[7], "units_per_package": p[8], "notes": p[9],
            "category_ids": cat_ids,
            "is_on_sale": bool(is_on_sale),
            "sale_price": sale_price,
            "sale_label": sale_label,
            "image_credit": p[14] if len(p) > 14 else None,
            "barcode": p[15] if len(p) > 15 else None,
            "size_unit": (p[16] if len(p) > 16 else None) or "g",
            "colors": _colors(p[17]) if len(p) > 17 else [],
            "colors_out": _colors_out(p[18], p[17]) if len(p) > 18 else [],
            "search_terms": (p[19] or "") if len(p) > 19 else "",
        })
    return data

def _fetch_categories(where_clause, params=()):
    conn = get_conn(); cur = conn.cursor()
    cur.execute(
        f"""
        WITH RECURSIVE tree AS (
            SELECT id, id AS root FROM Categories
            UNION ALL
            SELECT c.id, t.root FROM Categories c JOIN tree t ON c.parent_id = t.id
        ),
        counts AS (
            SELECT t.root AS cat_id, COUNT(p.id) AS product_count
            FROM tree t LEFT JOIN Products p ON p.category_id = t.id AND NOT p.hidden
            GROUP BY t.root
        )
        SELECT c.id, c.name, c.parent_id, c.image_url,
               COALESCE(cnt.product_count, 0),
               EXISTS (SELECT 1 FROM Categories ch WHERE ch.parent_id = c.id)
        FROM Categories c
        LEFT JOIN counts cnt ON cnt.cat_id = c.id
        {where_clause}
        ORDER BY c.sort_order, c.id;
        """,
        params,
    )
    rows = cur.fetchall(); cur.close(); conn.close()
    return [{"id": r[0], "name": r[1], "parent_id": r[2], "image": r[3] or PLACEHOLDER, "product_count": r[4], "has_children": r[5]} for r in rows]

@app.get("/api/categories")
def get_main_categories():
    return _fetch_categories("WHERE c.parent_id IS NULL")

@app.get("/api/categories/{category_id}/subcategories")
def get_subcategories(category_id: int):
    return _fetch_categories("WHERE c.parent_id = %s", (category_id,))

@app.get("/api/products")
def get_products():
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        SELECT p.id, p.name, p.price, p.stock_quantity, c.name, p.image_url, 
               p.category_id, p.weight_grams, p.units_per_package, p.notes,
               (SELECT array_agg(category_id) FROM product_categories WHERE product_id = p.id),
               p.is_on_sale, p.sale_price, p.sale_label, p.image_credit, p.barcode, p.size_unit, p.color_options, p.colors_out, p.search_terms
        FROM Products p 
        LEFT JOIN Categories c ON p.category_id = c.id 
        WHERE p.category_id IS NOT NULL AND NOT p.hidden
        ORDER BY p.stock_quantity DESC, COALESCE(p.sort_order, p.id), p.id;
    """)
    data = _serialize_products(cur.fetchall()); cur.close(); conn.close()
    return data

@app.get("/api/products/new")
def get_new_products(limit: int = 8):
    """Recently added products (last 45 days), for the "New in store" row on the home page."""
    limit = max(1, min(limit, 20))
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        SELECT p.id, p.name, p.price, p.stock_quantity, c.name, p.image_url,
               p.category_id, p.weight_grams, p.units_per_package, p.notes,
               (SELECT array_agg(category_id) FROM product_categories WHERE product_id = p.id),
               p.is_on_sale, p.sale_price, p.sale_label, p.image_credit, p.barcode, p.size_unit, p.color_options, p.colors_out, p.search_terms
        FROM Products p
        LEFT JOIN Categories c ON p.category_id = c.id
        WHERE p.category_id IS NOT NULL AND NOT p.hidden
          AND p.created_at IS NOT NULL
          AND p.created_at > NOW() - INTERVAL '45 days'
        ORDER BY p.created_at DESC, p.id DESC
        LIMIT %s;
    """, (limit,))
    data = _serialize_products(cur.fetchall()); cur.close(); conn.close()
    return data

@app.get("/api/categories/{category_id}/products")
def get_category_products(category_id: int):
    conn = get_conn(); cur = conn.cursor()
    cur.execute(
        """
        WITH RECURSIVE subtree AS (
            SELECT id FROM Categories WHERE id = %s
            UNION ALL
            SELECT c.id FROM Categories c JOIN subtree s ON c.parent_id = s.id
        )
        SELECT p.id, p.name, p.price, p.stock_quantity, c.name, p.image_url, 
               p.category_id, p.weight_grams, p.units_per_package, p.notes,
               (SELECT array_agg(category_id) FROM product_categories WHERE product_id = p.id),
               p.is_on_sale, p.sale_price, p.sale_label, p.image_credit, p.barcode, p.size_unit, p.color_options, p.colors_out, p.search_terms
        FROM Products p 
        LEFT JOIN Categories c ON p.category_id = c.id 
        WHERE p.category_id IN (SELECT id FROM subtree) 
           OR EXISTS (
               SELECT 1 FROM product_categories pc 
               WHERE pc.product_id = p.id AND pc.category_id IN (SELECT id FROM subtree)
           )
        ORDER BY p.stock_quantity DESC, COALESCE(p.sort_order, p.id), p.id;
        """,
        (category_id,),
    )
    data = _serialize_products(cur.fetchall()); cur.close(); conn.close()
    return data

class ProductUpdateBody(BaseModel):
    name: Optional[str] = None
    price: Optional[float] = None
    category_ids: Optional[List[int]] = None
    stock_quantity: Optional[int] = None
    weight_grams: Optional[int] = None
    size_unit: Optional[str] = None          # 'g' (grams) or 'ml'
    units_per_package: Optional[int] = None
    image_url: Optional[str] = None
    image_credit: Optional[str] = None
    barcode: Optional[str] = None
    notes: Optional[str] = None
    colors: Optional[List[str]] = None       # [] removes the colour choice
    search_terms: Optional[str] = None       # other names for the site search, comma separated


@app.get("/api/admin/products")
def admin_list_products(search: str = "", only_unsorted: bool = False,
                        limit: int = 30, offset: int = 0,
                        sess: dict = Depends(require_admin)):
    """Paginated product list for the admin panel, with search and filtering."""
    limit = max(1, min(limit, 100))
    conn = get_conn(); cur = conn.cursor()
    conditions, params = [], []
    if search.strip():
        # By name, or by barcode / supplier item code (saved from supplier invoices).
        # Every word must appear, in any order ("שוקולד מריר" finds "מריר שוקולד 70%").
        for w in search.split()[:8]:
            conditions.append("(p.name ILIKE %s OR p.barcode LIKE %s OR p.supplier_sku ILIKE %s OR p.search_terms ILIKE %s)")
            params += [f"%{w}%", f"%{w}%", f"%{w}%", f"%{w}%"]
    if only_unsorted:
        conditions.append("p.category_id IS NULL")
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    cur.execute(f"SELECT COUNT(*) FROM Products p {where};", params)
    total = cur.fetchone()[0]
    cur.execute(f"""
        SELECT p.id, p.name, p.price, p.stock_quantity, p.image_url, p.category_id,
               (SELECT array_agg(pc.category_id) FROM product_categories pc WHERE pc.product_id = p.id) AS cat_ids
        FROM Products p {where}
        ORDER BY p.id
        LIMIT %s OFFSET %s;
    """, params + [limit, offset])
    items = []
    j = _wolt_menu()
    on_wolt = j.get("wolt_skus") if j.get("state") == "ready" else None
    for r in cur.fetchall():
        cat_ids = list(r[6]) if r[6] else []
        if r[5] and r[5] not in cat_ids:
            cat_ids.append(r[5])
        items.append({
            "id": r[0], "name": r[1], "price": float(r[2]),
            "stock_quantity": r[3],
            "image": r[4] if r[4] else PLACEHOLDER,
            "category_id": r[5], "category_ids": cat_ids,
            # linked to a Wolt item (as of the last menu check; None when unknown)
            "on_wolt": (r[0] in on_wolt) if on_wolt is not None else None,
        })
    cur.close(); conn.close()
    return {"total": total, "items": items, "limit": limit, "offset": offset}

@app.patch("/api/admin/products/{product_id}")
def admin_update_product(product_id: int, body: ProductUpdateBody, sess: dict = Depends(require_admin)):
    fields = body.model_dump(exclude_unset=True)
    conn = get_conn(); cur = conn.cursor()
    
    cat_ids = fields.pop("category_ids", None)

    if cat_ids is not None:
        fields["category_id"] = cat_ids[0] if cat_ids else None
    if fields.get("name"):
        fields["name"] = " ".join(fields["name"].split())   # no double spaces in product names
    if "size_unit" in fields:
        fields["size_unit"] = "ml" if fields["size_unit"] == "ml" else "g"
    if "barcode" in fields:
        # Digits only (spaces or dashes typed by hand would stop the barcode search from finding it)
        fields["barcode"] = "".join(ch for ch in str(fields["barcode"] or "") if ch.isdigit())[:40] or None
    if "search_terms" in fields:
        fields["search_terms"] = _search_terms(fields["search_terms"] or "", fields.get("name") or "")
    if "colors" in fields:
        fields["color_options"] = _colors_json(fields.pop("colors") or [])
        if fields["color_options"]:
            if "notes" not in fields:
                cur.execute("SELECT notes FROM Products WHERE id = %s;", (product_id,))
                r = cur.fetchone()
                fields["notes"] = r[0] if r else None
            fields["notes"] = _with_color_note(fields["notes"], [1, 2])

    if fields:
        sets = ", ".join(f"{k} = %s" for k in fields)
        cur.execute(f"UPDATE Products SET {sets} WHERE id = %s;", list(fields.values()) + [product_id])
        
    if cat_ids is not None:
        cur.execute("DELETE FROM product_categories WHERE product_id = %s;", (product_id,))
        for cid in cat_ids[:2]:
            cur.execute("INSERT INTO product_categories (product_id, category_id) VALUES (%s, %s) ON CONFLICT DO NOTHING;", (product_id, cid))

    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

class ProductCreateBody(BaseModel):
    name: str
    price: float
    category_ids: List[int] = [] 
    stock_quantity: Optional[int] = 100
    weight_grams: Optional[int] = None
    size_unit: Optional[str] = None          # 'g' or 'ml'; guessed from the name when not given
    units_per_package: Optional[int] = None
    image_url: Optional[str] = None
    image_credit: Optional[str] = None
    barcode: Optional[str] = None
    notes: Optional[str] = None

@app.post("/api/admin/products")
def admin_create_product(body: ProductCreateBody, sess: dict = Depends(require_staff)):
    """The admin's products go live right away. An employee's new product is saved inactive and waits
    for the admin's approval (she gets a push, and turns it on in the products app)."""
    by_employee = sess.get("role") != "admin"
    if by_employee and not body.category_ids:
        raise HTTPException(status_code=400, detail="צריך לבחור קטגוריה")
    conn = get_conn(); cur = conn.cursor()
    primary_cat = body.category_ids[0] if body.category_ids else None
    employee_name = None
    if by_employee:
        cur.execute("SELECT name FROM Users WHERE id = %s;", (sess["user_id"],))
        r = cur.fetchone(); employee_name = (r[0] if r and r[0] else "עובד/ת")[:100]

    cur.execute(
        """
        INSERT INTO Products (name, category_id, price, stock_quantity, weight_grams, units_per_package, image_url, notes, is_on_sale, sale_label, image_credit, barcode, size_unit,
                              hidden, pending_by, created_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id;
        """,
        (" ".join(body.name.split()), primary_cat, body.price, body.stock_quantity, body.weight_grams, body.units_per_package, body.image_url, body.notes,
         False, None, body.image_credit,
         "".join(ch for ch in (body.barcode or "") if ch.isdigit())[:40] or None,
         body.size_unit if body.size_unit in ("g", "ml") else _unit_from_name(body.name),
         by_employee, employee_name, sess.get("user_id"))
    )
    product_id = cur.fetchone()[0]

    for cat_id in body.category_ids[:2]:
        cur.execute(
            "INSERT INTO product_categories (product_id, category_id) VALUES (%s, %s) ON CONFLICT DO NOTHING;",
            (product_id, cat_id)
        )

    conn.commit(); cur.close(); conn.close()
    if by_employee:
        _audit(sess, "product_create_pending", "product", product_id, {"name": body.name.strip(), "price": body.price})
        threading.Thread(target=push_to_admins, args=("🆕 מוצר חדש מחכה לאישור",
                         f"{employee_name} הוסיף/ה: {body.name.strip()[:60]} · ₪{body.price:.2f}", "/app#pending"), daemon=True).start()
    return {"ok": True, "product_id": product_id, "pending": by_employee}

@app.delete("/api/admin/products/{product_id}")
def admin_delete_product(product_id: int, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM Products WHERE id = %s RETURNING id, name;", (product_id,))
    deleted = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    if not deleted:
        raise HTTPException(status_code=404, detail="המוצר לא נמצא")
    _audit(sess, "product_delete", "product", product_id, {"name": deleted[1]})
    return {"ok": True}

@app.post("/api/admin/products/{product_id}/duplicate")
def admin_duplicate_product(product_id: int, sess: dict = Depends(require_admin)):
    """Duplicates a product (image, price, categories, notes etc.) into a new one.
    Handy for products that come in many variants (e.g. food coloring in several colors):
    duplicate once, then change only the name/weight/color of each copy.
    The new name ends with "(עותק)" (copy) so it's easy to spot and edit.
    """
    conn = get_conn(); cur = conn.cursor()
    cur.execute(
        """
        SELECT name, category_id, price, stock_quantity, weight_grams,
               units_per_package, image_url, notes, is_on_sale, sale_label, size_unit
        FROM Products WHERE id = %s;
        """,
        (product_id,),
    )
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="המוצר לא נמצא")

    (name, category_id, price, stock_quantity, weight_grams,
     units_per_package, image_url, notes, is_on_sale, sale_label, size_unit) = row

    cur.execute(
        """
        INSERT INTO Products
            (name, category_id, price, stock_quantity, weight_grams, units_per_package, image_url, notes, is_on_sale, sale_label, size_unit)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id;
        """,
        (f"{name} (עותק)", category_id, price, stock_quantity, weight_grams,
         units_per_package, image_url, notes, is_on_sale, sale_label, size_unit),
    )
    new_id = cur.fetchone()[0]

    # Copy every extra category link too (the link table, not just the main category)
    cur.execute("SELECT category_id FROM product_categories WHERE product_id = %s;", (product_id,))
    for (cid,) in cur.fetchall():
        cur.execute(
            "INSERT INTO product_categories (product_id, category_id) VALUES (%s, %s) ON CONFLICT DO NOTHING;",
            (new_id, cid),
        )

    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "product_id": new_id}

@app.get("/api/products/{product_id}")
def get_product_detail(product_id: int):
    conn = get_conn(); cur = conn.cursor()
    cur.execute(
        """
        SELECT p.id, p.name, p.price, p.stock_quantity, c.name, p.image_url,
               p.category_id, p.weight_grams, p.units_per_package, p.notes,
               (SELECT array_agg(category_id) FROM product_categories WHERE product_id = p.id),
               p.is_on_sale, p.sale_price, p.sale_label, p.image_credit, p.barcode, p.hidden, p.size_unit,
               p.pending_by IS NOT NULL, p.color_options, p.colors_out, p.search_terms
        FROM Products p LEFT JOIN Categories c ON p.category_id = c.id
        WHERE p.id = %s;
        """,
        (product_id,),
    )
    r = cur.fetchone()
    if not r:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="המוצר לא נמצא")
        
    cur.execute("SELECT category_id FROM product_categories WHERE product_id = %s;", (product_id,))
    cats = [row[0] for row in cur.fetchall()]
    if not cats and r[6]:
        cats = [r[6]]
        
    cur.close(); conn.close()
    return {
        "id": r[0], "name": r[1], "price": float(r[2]), "in_stock": r[3] > 0 and not r[16],   # inactive: can't be ordered
        "category": r[4], "image": r[5] if r[5] else PLACEHOLDER, "category_id": r[6],
        "weight_grams": r[7], "units_per_package": r[8],
        "notes": r[9],
        "category_ids": cats,
        "is_on_sale": bool(r[11]),
        "sale_label": r[13],
        "image_credit": r[14], "barcode": r[15], "size_unit": r[17] or "g",
        "pending": bool(r[18]),     # added by an employee, waiting for the admin's approval
        "colors": _colors(r[19]),   # the customer picks one when ordering
        "colors_out": _colors_out(r[20], r[19]),   # those that ran out (shown, can't be picked)
        "search_terms": r[21] or "",   # other names the site search finds it by
        "has_stock": r[3] > 0,      # the stock itself, also for an inactive / waiting product (the edit form)
    }

@app.get("/api/categories/tree")
def get_categories_tree():
    mains = _fetch_categories("WHERE c.parent_id IS NULL")
    for main in mains:
        if main["has_children"]:
            main["subcategories"] = _fetch_categories("WHERE c.parent_id = %s", (main["id"],))
        else:
            main["subcategories"] = []
    return mains

CONTACT_DEFAULTS = {
    "contact_phone": "054-9881998",
    "contact_address": "יוני נתניהו 25, גבעת שמואל",
    "contact_email": "bakeparty2026@gmail.com",
    "contact_whatsapp": "15559203504",       # the customer-messages bot (broadcast.py); calls go to contact_phone
}

def _get_contact():
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT key, value FROM settings WHERE key = ANY(%s);", (list(CONTACT_DEFAULTS.keys()),))
    data = dict(cur.fetchall())
    cur.close(); conn.close()
    return {
        "phone": data.get("contact_phone", CONTACT_DEFAULTS["contact_phone"]),
        "address": data.get("contact_address", CONTACT_DEFAULTS["contact_address"]),
        "email": data.get("contact_email", CONTACT_DEFAULTS["contact_email"]),
        "whatsapp": data.get("contact_whatsapp", CONTACT_DEFAULTS["contact_whatsapp"]),
    }

@app.get("/api/contact")
def get_contact():
    return _get_contact()

class ContactBody(BaseModel):
    phone: str
    address: str
    email: str
    whatsapp: str

@app.put("/api/admin/contact")
def update_contact(body: ContactBody, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    for key, val in [("contact_phone", body.phone), ("contact_address", body.address),
                     ("contact_email", body.email), ("contact_whatsapp", body.whatsapp)]:
        cur.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;", (key, val))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

# --- FAQ ---

@app.get("/api/faq")
def get_faq():
    """Published FAQ items only, for the home page."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, question, answer FROM faq_items WHERE published = TRUE ORDER BY sort_order, id;")
    rows = cur.fetchall(); cur.close(); conn.close()
    return [{"id": r[0], "question": r[1], "answer": r[2]} for r in rows]

@app.get("/api/admin/faq")
def admin_list_faq(sess: dict = Depends(require_admin)):
    """All items, including unpublished ones, with the count of chat questions per topic."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        SELECT id, topic_key, question, answer, hit_count, published, sort_order
        FROM faq_items ORDER BY published DESC, hit_count DESC, sort_order, id;
    """)
    rows = cur.fetchall(); cur.close(); conn.close()
    return [
        {"id": r[0], "topic_key": r[1], "question": r[2], "answer": r[3],
         "hit_count": r[4], "published": r[5], "sort_order": r[6]}
        for r in rows
    ]

class FaqCreateBody(BaseModel):
    question: str
    answer: str
    published: bool = True
    sort_order: int = 100

@app.post("/api/admin/faq")
def admin_create_faq(body: FaqCreateBody, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute(
        "INSERT INTO faq_items (question, answer, published, sort_order) VALUES (%s, %s, %s, %s) RETURNING id;",
        (body.question.strip(), body.answer.strip(), body.published, body.sort_order),
    )
    new_id = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "id": new_id}

class FaqUpdateBody(BaseModel):
    question: Optional[str] = None
    answer: Optional[str] = None
    published: Optional[bool] = None
    sort_order: Optional[int] = None

@app.patch("/api/admin/faq/{faq_id}")
def admin_update_faq(faq_id: int, body: FaqUpdateBody, sess: dict = Depends(require_admin)):
    fields = body.model_dump(exclude_unset=True)
    if not fields:
        return {"ok": True}
    conn = get_conn(); cur = conn.cursor()
    sets = ", ".join(f"{k} = %s" for k in fields)
    cur.execute(f"UPDATE faq_items SET {sets}, updated_at = NOW() WHERE id = %s;", list(fields.values()) + [faq_id])
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

@app.delete("/api/admin/faq/{faq_id}")
def admin_delete_faq(faq_id: int, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM faq_items WHERE id = %s RETURNING id;", (faq_id,))
    deleted = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    if not deleted:
        raise HTTPException(status_code=404, detail="הפריט לא נמצא")
    return {"ok": True}

class CategoryCreateBody(BaseModel):
    name: str
    parent_id: Optional[int] = None

class CategoryUpdateBody(BaseModel):
    name: Optional[str] = None
    parent_id: Optional[int] = None
    sort_order: Optional[int] = None
    image_url: Optional[str] = None      # a picture uploaded to this site (/images/...); "" removes it

@app.post("/api/admin/categories")
def admin_create_category(body: CategoryCreateBody, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("INSERT INTO Categories (name, parent_id, sort_order) VALUES (%s, %s, 999) RETURNING id;", (body.name, body.parent_id))
    new_id = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    return {"id": new_id, "name": body.name, "parent_id": body.parent_id}

@app.patch("/api/admin/categories/{category_id}")
def admin_update_category(category_id: int, body: CategoryUpdateBody, sess: dict = Depends(require_admin)):
    fields = body.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(status_code=400, detail="לא נשלחו שדות לעדכון")
    if "image_url" in fields:
        u = (fields["image_url"] or "").strip()
        import re as _re
        if u and not _re.fullmatch(r"/images/[A-Za-z0-9_-]+\.(jpg|jpeg|png|webp|gif)", u):
            raise HTTPException(status_code=400, detail="תמונה לא תקינה")
        fields["image_url"] = u or None
    conn = get_conn(); cur = conn.cursor()
    sets = ", ".join(f"{k} = %s" for k in fields)
    cur.execute(f"UPDATE Categories SET {sets} WHERE id = %s RETURNING id;", list(fields.values()) + [category_id])
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="הקטגוריה לא נמצאה")
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

class ReorderBody(BaseModel):
    ids: List[int]

@app.post("/api/admin/categories/reorder")
def admin_reorder_categories(body: ReorderBody, sess: dict = Depends(require_admin)):
    """Drag to arrange: the categories (all with the same parent) in their new order."""
    ids = [int(i) for i in body.ids]
    if not ids or len(ids) != len(set(ids)) or len(ids) > 500:
        raise HTTPException(status_code=400, detail="רשימה לא תקינה")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT DISTINCT parent_id FROM Categories WHERE id = ANY(%s);", (ids,))
    parents = cur.fetchall()
    cur.execute("SELECT COUNT(*) FROM Categories WHERE id = ANY(%s);", (ids,))
    if cur.fetchone()[0] != len(ids) or len(parents) != 1:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="אפשר לסדר רק קטגוריות באותה רמה")
    for i, cid in enumerate(ids):
        cur.execute("UPDATE Categories SET sort_order = %s WHERE id = %s;", ((i + 1) * 10, cid))
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "categories_reorder", "category", None, {"ids": ids[:200]})
    return {"ok": True}

class MoveCategoryBody(BaseModel):
    to_category_id: int
    from_category_id: Optional[int] = None    # every product of this category (not its subcategories)
    ids: Optional[List[int]] = None           # or just these products

@app.post("/api/admin/products/move-category")
def admin_move_products_category(body: MoveCategoryBody, sess: dict = Depends(require_admin)):
    """Moves products to another category in one go: all the products of a category, or selected ones.
    A product's second category (if it has one) is kept."""
    if (body.from_category_id is None) == (body.ids is None):
        raise HTTPException(status_code=400, detail="צריך לבחור קטגוריה או מוצרים")
    to = body.to_category_id
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT name FROM Categories WHERE id = %s;", (to,)); r = cur.fetchone()
    if not r:
        cur.close(); conn.close(); raise HTTPException(status_code=404, detail="קטגוריית היעד לא נמצאה")
    to_name = r[0]
    if body.from_category_id is not None:
        frm = body.from_category_id
        if frm == to:
            cur.close(); conn.close(); raise HTTPException(status_code=400, detail="זו אותה קטגוריה")
        cur.execute("""SELECT id FROM Products WHERE category_id = %s
                       UNION SELECT product_id FROM product_categories WHERE category_id = %s;""", (frm, frm))
        pids = [x[0] for x in cur.fetchall()]
        cur.execute("UPDATE Products SET category_id = %s WHERE category_id = %s;", (to, frm))
        cur.execute("""INSERT INTO product_categories (product_id, category_id)
                       SELECT product_id, %s FROM product_categories WHERE category_id = %s ON CONFLICT DO NOTHING;""", (to, frm))
        cur.execute("DELETE FROM product_categories WHERE category_id = %s;", (frm,))
    else:
        pids = sorted({int(i) for i in body.ids if int(i) > 0})
        if not pids or len(pids) > 3000:
            cur.close(); conn.close(); raise HTTPException(status_code=400, detail="רשימה לא תקינה")
        # the old main category link is replaced by the new one; a second category stays
        cur.execute("""DELETE FROM product_categories pc USING Products p
                       WHERE pc.product_id = p.id AND p.id = ANY(%s) AND pc.category_id = p.category_id;""", (pids,))
        cur.execute("UPDATE Products SET category_id = %s WHERE id = ANY(%s);", (to, pids))
        cur.execute("""INSERT INTO product_categories (product_id, category_id)
                       SELECT id, %s FROM Products WHERE id = ANY(%s) ON CONFLICT DO NOTHING;""", (to, pids))
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "products_move_category", "category", to, {"to": to_name, "from": body.from_category_id, "count": len(pids)})
    return {"ok": True, "moved": len(pids), "to": to_name}

@app.get("/api/admin/products/order")
def admin_products_order(category_id: int, sess: dict = Depends(require_admin)):
    """The products of a category (with its subcategories) in their manual order, for drag to arrange."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        WITH RECURSIVE subtree AS (
            SELECT id FROM Categories WHERE id = %s
            UNION ALL
            SELECT c.id FROM Categories c JOIN subtree s ON c.parent_id = s.id
        )
        SELECT p.id, p.name, p.price, p.stock_quantity, p.image_url, p.hidden FROM Products p
        WHERE p.category_id IN (SELECT id FROM subtree)
           OR EXISTS (SELECT 1 FROM product_categories pc WHERE pc.product_id = p.id AND pc.category_id IN (SELECT id FROM subtree))
        ORDER BY COALESCE(p.sort_order, p.id), p.id;""", (category_id,))
    rows = [{"id": r[0], "name": r[1], "price": float(r[2]), "in_stock": (r[3] or 0) > 0, "image": r[4] or None,
             "active": not r[5]} for r in cur.fetchall()]
    cur.close(); conn.close()
    return rows

@app.post("/api/admin/products/reorder")
def admin_reorder_products(body: ReorderBody, sess: dict = Depends(require_admin)):
    """Drag to arrange the products of one category. The positions these products already hold are
    handed out again in the new order, so their place relative to products of other categories
    (which matters on "all products" and in parent categories) doesn't jump."""
    ids = [int(i) for i in body.ids]
    if not ids or len(ids) != len(set(ids)) or len(ids) > 3000:
        raise HTTPException(status_code=400, detail="רשימה לא תקינה")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, COALESCE(sort_order, id) FROM Products WHERE id = ANY(%s);", (ids,))
    slots = cur.fetchall()
    if len(slots) != len(ids):
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="חלק מהמוצרים לא נמצאו. רעננו את העמוד ונסו שוב.")
    positions = sorted(v for _, v in slots)
    for pid, pos in zip(ids, positions):
        cur.execute("UPDATE Products SET sort_order = %s WHERE id = %s;", (pos, pid))
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "products_reorder", "product", None, {"count": len(ids)})
    return {"ok": True}

@app.delete("/api/admin/categories/{category_id}")
def admin_delete_category(category_id: int, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM Categories WHERE id = %s RETURNING id;", (category_id,))
    deleted = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    if not deleted:
        raise HTTPException(status_code=404, detail="הקטגוריה לא נמצאה")
    return {"ok": True, "deleted": category_id}

# ===================== Notifications (Web Push) =====================
# Principles:
#  - A customer is notified only after opting in (notify_consent) AND granting browser permission. Otherwise nothing is ever sent.
#  - Opting out deletes the subscriptions and resets the consent immediately.
#  - One combined message about new products (not one per product), at most every 12 hours, 09:00-20:00 only, never on Saturday.
# ---------- Email ----------
# Railway settings: SMTP_HOST, SMTP_PORT (465 or 587), SMTP_USER, SMTP_PASSWORD, SMTP_FROM (optional), SITE_URL (optional)
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465") or 465)
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", "") or SMTP_USER
# Sending through Brevo (free up to 300 emails a day). It works over HTTPS instead of SMTP,
# so it also works where Railway blocks SMTP. When BREVO_API_KEY is set it is used instead of SMTP.
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "").strip()
EMAIL_FROM = (os.environ.get("EMAIL_FROM", "") or SMTP_FROM).strip()
SITE_URL = os.environ.get("SITE_URL", "https://www.bakeparty.co.il").rstrip("/")

_LAST_EMAIL_ERROR = None      # Reason for the last failed send (no secrets), shown in the admin panel

def _log_notify(channel, recipient, subject, ok, error=None):
    """Writes to the notification log. Never fails the send itself."""
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("INSERT INTO notification_log (channel, recipient, subject, ok, error) VALUES (%s,%s,%s,%s,%s);",
                    (channel, (recipient or "")[:255], (subject or "")[:255], ok, (str(error)[:400] if error else None)))
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print(f"[NOTIFY-LOG] {e}")

def _push_target(endpoint):
    host = (endpoint or "").split("/")[2] if (endpoint or "").count("/") >= 2 else ""
    return {"fcm.googleapis.com": "אנדרואיד/כרום", "web.push.apple.com": "אייפון/ספארי",
            "updates.push.services.mozilla.com": "פיירפוקס"}.get(host, host or "מכשיר")

def _email_mode():
    if BREVO_API_KEY and EMAIL_FROM:
        return "brevo"
    if SMTP_HOST and SMTP_USER and SMTP_PASSWORD:
        return "smtp"
    return None

def _email_configured():
    return _email_mode() is not None

EMAIL_NOT_CONFIGURED = "המייל לא מוגדר בשרת. צריך להוסיף ב-Railway את BREVO_API_KEY ו-EMAIL_FROM (או הגדרות SMTP)."

class _Mailer:
    """Opens one connection (SMTP) and sends several emails. With Brevo, each email is its own HTTPS request."""
    def __enter__(self):
        self.mode = _email_mode()
        self.srv = None
        if self.mode == "smtp":
            import smtplib, ssl
            if SMTP_PORT == 465:
                self.srv = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ssl.create_default_context(), timeout=30)
            else:
                self.srv = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30); self.srv.starttls(context=ssl.create_default_context())
            self.srv.login(SMTP_USER, SMTP_PASSWORD)
        return self

    def send(self, to, subject, text, html, headers=None, attachments=None):
        """attachments: [(filename, bytes)]"""
        if self.mode == "brevo":
            import urllib.request, urllib.error, base64
            body = {"sender": {"name": "Bake & Party", "email": EMAIL_FROM}, "to": [{"email": to}],
                    "subject": subject, "textContent": text, "htmlContent": html}
            if headers:
                body["headers"] = headers
            if attachments:
                body["attachment"] = [{"name": n, "content": base64.b64encode(b).decode()} for n, b in attachments]
            req = urllib.request.Request(os.environ.get("BREVO_API_URL", "https://api.brevo.com/v3/smtp/email"), data=json.dumps(body).encode(),
                                         headers={"api-key": BREVO_API_KEY, "Content-Type": "application/json", "Accept": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=20).read()
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:200]
                raise RuntimeError(f"Brevo {e.code}: {detail}")
            return
        from email.message import EmailMessage
        from email.utils import formataddr
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = formataddr(("Bake & Party", SMTP_FROM))
        msg["To"] = to
        for k, v in (headers or {}).items():
            msg[k] = v
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
        for n, b in (attachments or []):
            kind = "image/jpeg" if n.lower().endswith((".jpg", ".jpeg")) else "application/zip"
            msg.add_attachment(b, maintype=kind.split("/")[0], subtype=kind.split("/")[1], filename=n)
        self.srv.send_message(msg)

    def __exit__(self, *a):
        if self.srv:
            try: self.srv.quit()
            except Exception: pass

def _unsub_secret():
    conn = get_conn(); cur = conn.cursor()
    sec = _setting_get(cur, "unsub_secret")
    if not sec:
        sec = secrets.token_hex(32); _setting_set(cur, "unsub_secret", sec); conn.commit()
    cur.close(); conn.close()
    return sec

def _unsub_token(user_id):
    return hmac.new(_unsub_secret().encode(), str(user_id).encode(), hashlib.sha256).hexdigest()[:32]

def _send_emails(recipients, subject, text, url="/", promo=True):
    """recipients: [(user_id, email, name)]. Every email has a personal unsubscribe link. Returns how many were sent."""
    global _LAST_EMAIL_ERROR
    if not _email_configured() or not recipients:
        return 0
    import time as _t
    subj = ("פרסומת | " + subject) if promo else subject        # Israeli Communications Law (section 30A): promotional messages must be labeled
    sent = 0
    try:
        mailer = _Mailer().__enter__()
    except Exception as e:
        _LAST_EMAIL_ERROR = f"חיבור לשרת המייל נכשל: {str(e)[:160]}"
        _log_notify("email", ", ".join(r[1] for r in recipients[:3]), subj, False, _LAST_EMAIL_ERROR)
        print(f"[EMAIL] connect failed: {e}"); return 0
    try:
        for uid, to, name in recipients:
            try:
                unsub = f"{SITE_URL}/unsubscribe?u={uid}&t={_unsub_token(uid)}"
                link = SITE_URL + (url if url.startswith("/") else "/")
                first = ((name or "").split() or [""])[0]
                hi = f"שלום {first}," if first else "שלום,"
                plain = f"{hi}\n\n{text}\n\nלצפייה באתר: {link}\n\nBake & Party, גבעת שמואל\nקיבלת הודעה זו כי אישרת קבלת עדכונים. להסרה: {unsub}"
                html = (f'<div dir="rtl" style="font-family:Arial,sans-serif;max-width:520px;margin:auto;color:#4A2E35">'
                        f'<h2 style="color:#E05276">Bake &amp; Party 🎉</h2><p>{hi}</p><p style="font-size:16px;line-height:1.6">{_html_escape(text)}</p>'
                        f'<p><a href="{link}" style="background:#FF85A2;color:#fff;padding:10px 20px;border-radius:18px;text-decoration:none;font-weight:bold">לצפייה באתר</a></p>'
                        f'<hr style="border:none;border-top:1px solid #FFD1DC"><p style="font-size:12px;color:#9B7B82">קיבלת הודעה זו כי אישרת קבלת עדכונים מ-Bake &amp; Party, גבעת שמואל. '
                        f'<a href="{unsub}" style="color:#9B7B82">להסרה מרשימת התפוצה</a></p></div>')
                mailer.send(to, subj, plain, html, {"List-Unsubscribe": f"<{unsub}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"})
                sent += 1; _LAST_EMAIL_ERROR = None
                _log_notify("email", to, subj, True)
                _t.sleep(0.15)
            except Exception as e:
                _LAST_EMAIL_ERROR = f"שליחה נכשלה: {str(e)[:160]}"
                _log_notify("email", to, subj, False, _LAST_EMAIL_ERROR)
                print(f"[EMAIL] failed for user {uid}: {e}")
    finally:
        mailer.__exit__()
    return sent

def _html_escape(t):
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")

def _consenting_customer_emails():
    conn = get_conn(); cur = conn.cursor()
    # Customers only. Staff never receive customer promotions
    cur.execute("SELECT id, email, name FROM users WHERE notify_consent = TRUE AND active = TRUE AND email IS NOT NULL AND role = 'customer';")
    rows = cur.fetchall(); cur.close(); conn.close()
    return rows

def notify_customers(title, body, url="/", sync_limit=25):
    """Message to opted-in customers: push + email. Up to sync_limit recipients are emailed immediately with a real result;
    above that, in the background. Returns (devices, email recipients, emails actually sent or None if in background)."""
    pushed = push_to_consenting_customers(title, body, url)
    recips = _consenting_customer_emails() if _email_configured() else []
    sent = None
    if recips:
        if len(recips) <= sync_limit:
            sent = _send_emails(recips, title, body, url)
        else:
            threading.Thread(target=_send_emails, args=(recips, title, body, url), daemon=True).start()
    return pushed, len(recips), sent

WELCOME_TEXT = "תודה שהצטרפת! מעכשיו נעדכן אותך על מוצרים חדשים ועל חדשות מהחנות. אפשר לבטל בכל רגע."

def _send_welcome_email(email, name, user_id):
    _send_emails([(user_id, email, name)], "תודה שהצטרפת!", WELCOME_TEXT, "/", promo=False)

VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "https://www.bakeparty.co.il")
PUSH_MIN_INTERVAL_HOURS = 12

def _push_configured():
    return bool(VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY)

def _send_push_rows(rows, title, body, url="/", table="push_subscriptions", urgent=False):
    """rows: [(sub_id, endpoint, p256dh, auth)]. Sends, and deletes subscriptions that are no longer valid. Returns how many were sent.
    urgent: a new order for the staff. Delivered at once (Urgency: high), and shown as its own notification that
    rings and vibrates again and stays until tapped (a shared tag would replace the previous one silently)."""
    if not rows:
        return 0
    if not _push_configured():
        _log_notify("push", f"{len(rows)} מכשירים", title, False, "התראות לטלפון לא מוגדרות בשרת (חסרים VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY)")
        return 0
    from pywebpush import webpush, WebPushException
    msg = {"title": title, "body": body, "url": url}
    if urgent:
        msg.update({"urgent": True, "tag": "bp-order-" + uuid.uuid4().hex[:10]})
    payload = json.dumps(msg, ensure_ascii=False)
    sent, dead = 0, []
    for sub_id, endpoint, p256dh, auth in rows:
        try:
            webpush(subscription_info={"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}},
                    data=payload, vapid_private_key=VAPID_PRIVATE_KEY, vapid_claims={"sub": VAPID_SUBJECT}, ttl=60 * 60 * 24,
                    headers={"Urgency": "high"} if urgent else None)
            sent += 1
            _log_notify("push", _push_target(endpoint), title, True)
        except WebPushException as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (404, 410):
                dead.append(sub_id)
                _log_notify("push", _push_target(endpoint), title, False, "המכשיר כבר לא רשום להתראות (בוטל בדפדפן). צריך להפעיל מחדש.")
            else:
                _log_notify("push", _push_target(endpoint), title, False, f"שגיאה {code}: {str(e)[:200]}")
                print(f"[PUSH] failed ({code}): {e}")
        except Exception as e:
            _log_notify("push", _push_target(endpoint), title, False, str(e)[:200])
            print(f"[PUSH] error: {e}")
    if dead:
        conn = get_conn(); cur = conn.cursor()
        cur.execute(f"DELETE FROM {table} WHERE id = ANY(%s);", (dead,))
        conn.commit(); cur.close(); conn.close()
    return sent

def push_to_consenting_customers(title, body, url="/"):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""SELECT ps.id, ps.endpoint, ps.p256dh, ps.auth FROM push_subscriptions ps
                   JOIN users u ON u.id = ps.user_id
                   WHERE u.notify_consent = TRUE AND u.active = TRUE AND u.role = 'customer';""")
    rows = cur.fetchall(); cur.close(); conn.close()
    return _send_push_rows(rows, title, body, url)

def push_to_admins(title, body, url="/admin.html"):
    """Active admins only (e.g. a review waiting for approval, which only an admin can approve)."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""SELECT ps.id, ps.endpoint, ps.p256dh, ps.auth FROM push_subscriptions ps
                   JOIN users u ON u.id = ps.user_id
                   WHERE u.role = 'admin' AND u.active = TRUE;""")
    rows = cur.fetchall(); cur.close(); conn.close()
    return _send_push_rows(rows, title, body, url)

def push_to_staff(title, body, url="/staff.html"):
    """Active staff (employees and admins) who enabled notifications on a device. Used for new orders."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""SELECT ps.id, ps.endpoint, ps.p256dh, ps.auth FROM push_subscriptions ps
                   JOIN users u ON u.id = ps.user_id
                   WHERE u.role IN ('employee', 'admin') AND u.active = TRUE;""")
    rows = cur.fetchall(); cur.close(); conn.close()
    if not rows:
        _log_notify("push", "צוות", title, False, "אף מכשיר של הצוות לא הפעיל התראות (במסך הצוות: \"התראות בטלפון על הזמנות\")")
    return _send_push_rows(rows, title, body, url, urgent=True)

def _setting_get(cur, key):
    cur.execute("SELECT value FROM settings WHERE key = %s;", (key,)); r = cur.fetchone()
    return r[0] if r else None

def _setting_set(cur, key, val):
    cur.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;", (key, val))

def run_new_products_digest(now=None):
    """Checks for new products not announced yet and, if any, sends one combined message. Returns a result dict (for tests)."""
    now = now or datetime.now(ISRAEL_TZ)
    if not (_push_configured() or _email_configured()):
        return {"skipped": "not_configured"}
    if not (9 <= now.hour < 20) or now.weekday() == 5:      # weekday 5 = Saturday
        return {"skipped": "quiet_hours"}
    conn = get_conn(); cur = conn.cursor()
    cursor_s = _setting_get(cur, "push_new_cursor"); last_s = _setting_get(cur, "push_new_last_sent")
    if cursor_s is None:                                    # First run: don't announce products that already exist
        cur.execute("SELECT NOW()::timestamp;")
        _setting_set(cur, "push_new_cursor", cur.fetchone()[0].isoformat())
        conn.commit(); cur.close(); conn.close()
        return {"skipped": "initialized"}
    if last_s and (datetime.now(timezone.utc) - datetime.fromisoformat(last_s)).total_seconds() < PUSH_MIN_INTERVAL_HOURS * 3600:
        cur.close(); conn.close(); return {"skipped": "too_soon"}
    # New, in-stock products. A 30-minute delay so a long editing session becomes a single message
    cur.execute("""SELECT COUNT(*), MAX(created_at) FROM Products
                   WHERE created_at IS NOT NULL AND stock_quantity > 0
                     AND created_at > %s::timestamp
                     AND created_at <= NOW()::timestamp - INTERVAL '30 minutes';""", (cursor_s,))
    count, newest = cur.fetchone()
    if not count:
        cur.close(); conn.close(); return {"skipped": "nothing_new"}
    conn.close()
    title = "Bake & Party 🎉"
    body = ("עלה מוצר חדש בחנות! כדאי להציץ ב\"חדש בחנות\"" if count == 1
            else "איזה כיף, עלו מוצרים חדשים! כדאי להציץ ב\"חדש בחנות\"")
    sent, emails, _mailed = notify_customers(title, body, "/#new-section")
    conn = get_conn(); cur = conn.cursor()
    _setting_set(cur, "push_new_cursor", newest.isoformat())
    _setting_set(cur, "push_new_last_sent", datetime.now(timezone.utc).isoformat())
    conn.commit(); cur.close(); conn.close()
    return {"sent": sent, "emails": emails, "new_products": count}

async def _digest_loop():
    import asyncio
    await asyncio.sleep(60)
    while True:
        try:
            await asyncio.get_event_loop().run_in_executor(None, run_new_products_digest)
        except Exception as e:
            print(f"[PUSH] digest error: {e}")
        await asyncio.sleep(600)

@app.on_event("startup")
async def _start_background_jobs():
    import asyncio
    asyncio.create_task(_digest_loop())
    asyncio.create_task(_backup_loop())
    asyncio.create_task(_wolt_maintenance_loop())
    asyncio.create_task(_wolt_items_loop())
    asyncio.create_task(_wolt_weekly_loop())
    asyncio.create_task(_social_loop())
    asyncio.create_task(_search_terms_loop())
    asyncio.create_task(_pc_evening_loop())
    asyncio.create_task(_broadcast_loop())
    _pc_resume_interrupted()
    _lib_kick()     # read the names of library photos that weren't read yet

class PushSubBody(BaseModel):
    endpoint: str
    keys: dict

@app.get("/api/notifications/status")
def notifications_status(sess: dict = Depends(require_auth)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT notify_consent FROM users WHERE id = %s;", (sess["user_id"],))
    consent = bool(cur.fetchone()[0])
    cur.execute("SELECT COUNT(*) FROM push_subscriptions WHERE user_id = %s;", (sess["user_id"],))
    n = cur.fetchone()[0]; cur.close(); conn.close()
    return {"configured": _push_configured(), "email_configured": _email_configured(), "any_channel": _push_configured() or _email_configured(),
            "public_key": VAPID_PUBLIC_KEY, "consent": consent, "devices": n}

@app.post("/api/notifications/consent")
def notifications_consent(sess: dict = Depends(require_auth)):
    """Opt in to notifications (email, plus push if the device subscribes). The welcome email is sent once."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE users SET notify_consent = TRUE, notify_consent_at = NOW() WHERE id = %s AND notify_consent = FALSE RETURNING name, email;", (sess["user_id"],))
    first = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if first and first[1]:
        threading.Thread(target=_send_welcome_email, args=(first[1], first[0], sess["user_id"]), daemon=True).start()
    return {"ok": True, "welcome_sent": bool(first)}

@app.post("/api/notifications/subscribe")
def notifications_subscribe(body: PushSubBody, sess: dict = Depends(require_auth)):
    p256dh, auth = body.keys.get("p256dh"), body.keys.get("auth")
    if not (body.endpoint.startswith("https://") and p256dh and auth):
        raise HTTPException(status_code=400, detail="נתוני מנוי לא תקינים")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth) VALUES (%s,%s,%s,%s)
                   ON CONFLICT (endpoint) DO UPDATE SET user_id = EXCLUDED.user_id, p256dh = EXCLUDED.p256dh, auth = EXCLUDED.auth
                   RETURNING id, (xmax = 0);""", (sess["user_id"], body.endpoint, p256dh, auth))
    sub_id, inserted = cur.fetchone()
    if sess["role"] in STAFF_ROLES:
        # A staff device: subscribed for work alerts (orders) only, without marketing consent or a welcome email
        conn.commit(); cur.close(); conn.close()
        if inserted:
            _send_push_rows([(sub_id, body.endpoint, p256dh, auth)], "התראות על הזמנות הופעלו ✅",
                            "מעכשיו המכשיר הזה יקבל התראה על כל הזמנה חדשה באתר.", "/staff.html")
        return {"ok": True, "welcome_sent": bool(inserted)}
    cur.execute("UPDATE users SET notify_consent = TRUE, notify_consent_at = NOW() WHERE id = %s AND notify_consent = FALSE RETURNING name, email;", (sess["user_id"],))
    first = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    if first and first[1]:
        threading.Thread(target=_send_welcome_email, args=(first[1], first[0], sess["user_id"]), daemon=True).start()
    if inserted:      # Welcome push: once per new device
        name = (first[0] if first else None)
        hello = "תודה שהצטרפת! 🎉"
        _send_push_rows([(sub_id, body.endpoint, p256dh, auth)], hello,
                        "מעכשיו נעדכן אותך על מוצרים חדשים ועל חדשות מהחנות. אפשר לבטל בכל רגע.", "/")
    return {"ok": True, "welcome_sent": bool(inserted)}

@app.post("/api/notifications/unsubscribe")
def notifications_unsubscribe(sess: dict = Depends(require_auth)):
    """Full opt-out: deletes all of the user's devices and resets the consent."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM push_subscriptions WHERE user_id = %s;", (sess["user_id"],))
    cur.execute("UPDATE users SET notify_consent = FALSE WHERE id = %s;", (sess["user_id"],))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

from fastapi.responses import HTMLResponse

@app.get("/unsubscribe", response_class=HTMLResponse)
def unsubscribe_link(u: int, t: str):
    """Unsubscribe link from an email, no sign-in needed. Resets consent and deletes devices."""
    ok = hmac.compare_digest(_unsub_token(u), t)
    if ok:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("UPDATE users SET notify_consent = FALSE WHERE id = %s;", (u,))
        cur.execute("DELETE FROM push_subscriptions WHERE user_id = %s;", (u,))
        conn.commit(); cur.close(); conn.close()
    msg = "הוסרת בהצלחה מרשימת התפוצה. לא נשלח לך עוד הודעות." if ok else "הקישור לא תקין."
    return HTMLResponse(f'<!doctype html><html lang="he" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                        f'<title>הסרה מרשימת תפוצה</title><body style="font-family:Arial,sans-serif;text-align:center;padding:60px 20px;color:#4A2E35;background:#FFF9F5">'
                        f'<h2 style="color:#E05276">Bake &amp; Party</h2><p style="font-size:18px">{msg}</p><p><a href="/" style="color:#E05276">חזרה לאתר</a></p></body></html>')

@app.get("/api/admin/push-stats")
def admin_push_stats(sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM users WHERE notify_consent = TRUE AND role = 'customer';"); consenting = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM push_subscriptions;"); devices = cur.fetchone()[0]
    last = _setting_get(cur, "push_new_last_sent"); cur.close(); conn.close()
    return {"configured": _push_configured(), "email_configured": _email_configured(), "email_mode": _email_mode(), "email_from": EMAIL_FROM if _email_mode() == "brevo" else SMTP_FROM, "last_email_error": _LAST_EMAIL_ERROR, "consenting_users": consenting, "devices": devices, "last_new_products_push": last}

@app.get("/api/admin/notification-log")
def admin_notification_log(limit: int = 50, sess: dict = Depends(require_admin)):
    limit = max(1, min(limit, 200))
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, channel, recipient, subject, ok, error, created_at FROM notification_log ORDER BY id DESC LIMIT %s;", (limit,))
    rows = cur.fetchall(); cur.close(); conn.close()
    return [{"id": r[0], "channel": r[1], "recipient": r[2], "subject": r[3], "ok": r[4], "error": r[5] or "",
             "at": _il(r[6]).strftime("%d/%m %H:%M") if r[6] else ""} for r in rows]

class PushSendBody(BaseModel):
    title: str
    body: str
    url: str = "/"
    audience: str = "customers"      # customers | staff
    test_only: bool = False          # Send only to the admin's own devices

@app.post("/api/admin/push-send")
def admin_push_send(b: PushSendBody, sess: dict = Depends(require_admin)):
    title, body = b.title.strip(), b.body.strip()
    if not title or not body or len(title) > 60 or len(body) > 200:
        raise HTTPException(status_code=400, detail="צריך כותרת (עד 60 תווים) והודעה (עד 200 תווים)")
    if not b.url.startswith("/") or b.url.startswith("//") or b.audience not in ("customers", "staff"):
        raise HTTPException(status_code=400, detail="פרמטר לא תקין")
    if not (_push_configured() or _email_configured()):
        raise HTTPException(status_code=400, detail="ההתראות עוד לא הופעלו בשרת (חסרים מפתחות VAPID, או BREVO_API_KEY ו-EMAIL_FROM למייל, ב-Railway).")
    if b.test_only:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT id, endpoint, p256dh, auth FROM push_subscriptions WHERE user_id = %s;", (sess["user_id"],))
        rows = cur.fetchall()
        cur.execute("SELECT email, name FROM users WHERE id = %s;", (sess["user_id"],))
        me = cur.fetchone(); cur.close(); conn.close()
        pushed = _send_push_rows(rows, title, body, b.url) if rows else 0
        mailed = _send_emails([(sess["user_id"], me[0], me[1])], title, body, b.url) if (_email_configured() and me and me[0]) else 0
        if not pushed and not mailed:
            why = (_LAST_EMAIL_ERROR if _email_configured() and _LAST_EMAIL_ERROR else
                   "אין מכשיר רשום להתראות ולא הוגדר מייל. אפשר להירשם להתראות באתר הראשי (כפתור \"אישור קבלת התראות\").")
            raise HTTPException(status_code=400, detail="לא נשלח כלום אלייך. סיבה: " + why)
        email_error = None
        if not mailed:
            if not _email_configured():
                email_error = EMAIL_NOT_CONFIGURED
            elif not (me and me[0]):
                email_error = "לחשבון שלך אין כתובת מייל."
            else:
                email_error = _LAST_EMAIL_ERROR or "השליחה נכשלה בלי סיבה ידועה."
        return {"sent": pushed, "emails": mailed, "email_error": email_error,
                "email_to": me[0] if me else None, "email_from": (EMAIL_FROM if _email_mode() == "brevo" else SMTP_FROM) or None, "test": True}
    # Guard against accidental double sends: one audience message every 5 minutes
    conn = get_conn(); cur = conn.cursor()
    last = _setting_get(cur, "push_manual_last")
    if last and (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() < 300:
        cur.close(); conn.close()
        raise HTTPException(status_code=429, detail="נשלחה הודעה לפני פחות מ-5 דקות. כדי לא להציף, כדאי להמתין.")
    _setting_set(cur, "push_manual_last", datetime.now(timezone.utc).isoformat())
    conn.commit(); cur.close(); conn.close()
    mailed = None
    if b.audience == "customers":
        sent, emails, mailed = notify_customers(title, body, b.url)
    else:
        sent, emails = push_to_staff(title, body, b.url), 0
    _audit(sess, "push_send", "push", None, {"audience": b.audience, "title": title, "sent": sent, "emails": emails, "emails_sent": mailed})
    return {"sent": sent, "emails": emails, "emails_sent": mailed, "email_error": _LAST_EMAIL_ERROR if (emails and mailed is not None and mailed < emails) else None, "test": False}

# ===================== Pickup orders =====================
# Principles:
#  - Anyone can order (name and phone). A signed-in user is linked to the order; signing up during checkout is possible.
#  - Prices come from the database (never from the browser) and are stored on the order as they were at that moment.
#  - Payment happens in the store at pickup. No minimum order.
#  - Statuses: new -> preparing -> ready -> picked_up, or cancelled.
#  - When the order is ready the customer gets an email (if given) and a push (if subscribed), and there is a tracking page.

ORDER_STATUSES = ("new", "preparing", "ready", "picked_up", "cancelled")
ORDER_STATUS_LABELS = {"new": "התקבלה", "preparing": "בהכנה", "ready": "מוכנה לאיסוף", "picked_up": "נאספה", "cancelled": "בוטלה"}
ORDER_ACTIVE = ("new", "preparing", "ready")
ORDER_MAX_ITEMS = 60
ORDER_MAX_QTY = 99
ORDER_ATTEMPTS = defaultdict(list)

def _order_rate_limit(ip):
    now = time_module.time()
    ORDER_ATTEMPTS[ip] = [t for t in ORDER_ATTEMPTS[ip] if now - t < 600]
    if len(ORDER_ATTEMPTS[ip]) >= 6:
        raise HTTPException(status_code=429, detail="נשלחו הרבה הזמנות מהמכשיר הזה בזמן קצר. נסו שוב בעוד כמה דקות, או התקשרו אלינו.")
    ORDER_ATTEMPTS[ip].append(now)

def _norm_phone(p):
    digits = "".join(ch for ch in (p or "") if ch.isdigit())
    if digits.startswith("972"):
        digits = "0" + digits[3:]
    return digits if 9 <= len(digits) <= 10 and digits.startswith("0") else None

def _orders_open(cur):
    return (_setting_get(cur, "orders_open") or "on") == "on"

def _order_number(order_id):
    return 1000 + order_id

def _send_order_email(to, subject, lines, link, button="למעקב אחרי ההזמנה", attachments=None):
    """Transactional order email (not marketing): order received, order ready, etc."""
    global _LAST_EMAIL_ERROR
    if not to:
        return False
    if not _email_configured():
        _log_notify("email", to, subject, False, EMAIL_NOT_CONFIGURED)
        return False
    try:
        text = "\n".join(lines)
        plain = f"{text}\n\n{button}: {link}\n\nBake & Party, {_get_contact()['address']}"
        body_html = "".join(f'<p style="margin:0 0 8px">{_html_escape(l)}</p>' for l in lines)
        html = (f'<div dir="rtl" style="font-family:Arial,sans-serif;max-width:520px;margin:auto;color:#4A2E35">'
                f'<h2 style="color:#E05276">Bake &amp; Party 🎉</h2>{body_html}'
                f'<p><a href="{link}" style="background:#E05276;color:#fff;padding:10px 20px;border-radius:18px;text-decoration:none;font-weight:bold">{_html_escape(button)}</a></p>'
                f'<hr style="border:none;border-top:1px solid #FFD1DC"><p style="font-size:12px;color:#9B7B82">Bake &amp; Party · {_html_escape(_get_contact()["address"])} · {_html_escape(_get_contact()["phone"])}</p></div>')
        with _Mailer() as m:
            m.send(to, subject, plain, html, attachments=attachments)
        _log_notify("email", to, subject, True)
        return True
    except Exception as e:
        _LAST_EMAIL_ERROR = f"שליחת מייל הזמנה נכשלה: {str(e)[:160]}"
        _log_notify("email", to, subject, False, _LAST_EMAIL_ERROR)
        print(f"[ORDER-EMAIL] failed: {e}")
        return False

def _push_to_user(user_id, title, body, url="/"):
    if not user_id:
        return 0
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, endpoint, p256dh, auth FROM push_subscriptions WHERE user_id = %s;", (user_id,))
    rows = cur.fetchall(); cur.close(); conn.close()
    return _send_push_rows(rows, title, body, url)

def _push_order(order_id, user_id, title, body, url="/"):
    """Order notification: to devices subscribed to this order, and to the customer's devices if registered (no duplicates)."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, endpoint, p256dh, auth FROM order_push_subs WHERE order_id = %s;", (order_id,))
    order_rows = cur.fetchall(); cur.close(); conn.close()
    sent = _send_push_rows(order_rows, title, body, url, table="order_push_subs")
    if user_id:
        seen = {r[1] for r in order_rows}
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT id, endpoint, p256dh, auth FROM push_subscriptions WHERE user_id = %s;", (user_id,))
        rows = [r for r in cur.fetchall() if r[1] not in seen]; cur.close(); conn.close()
        sent += _send_push_rows(rows, title, body, url)
    return sent

def _track_link(order_id, token):
    return f"{SITE_URL}/#order={order_id}&t={token}"

def _order_dict(cur, row, with_items=True, staff=False):
    (oid, token, user_id, name, phone, email, note, status, total, created, updated, ready_at, picked_at) = row
    d = {"id": oid, "number": _order_number(oid), "status": status, "status_label": ORDER_STATUS_LABELS.get(status, status),
         "name": name, "total": float(total), "note": note or "",
         "created_at": _il(created).strftime("%d/%m %H:%M") if created else "",
         "created_iso": _il(created).isoformat() if created else None,
         "ready_at": _il(ready_at).strftime("%d/%m %H:%M") if ready_at else None,
         "picked_up_at": _il(picked_at).strftime("%d/%m %H:%M") if picked_at else None}
    if staff:
        d.update({"phone": phone, "email": email or "", "registered": bool(user_id), "track_url": _track_link(oid, token)})
    if with_items:
        cur.execute("SELECT id, product_id, name, unit_price, quantity, missing, image_url, customer_choice, customer_note, added_by_staff, substitute_for, found_qty, picked "
                    "FROM order_items WHERE order_id = %s ORDER BY id;", (oid,))
        d["items"] = [{"id": r[0], "product_id": r[1], "name": r[2], "unit_price": float(r[3]), "quantity": r[4],
                       "found_qty": r[11],     # None = everything that was ordered was found
                       "line_total": round(float(r[3]) * (r[11] if r[11] is not None else r[4]), 2), "missing": bool(r[5]), "image": r[6] or PLACEHOLDER,
                       "choice": r[7], "choice_note": r[8] or "", "added_by_staff": bool(r[9]), "substitute_for": r[10],
                       "picked": bool(r[12])}
                      for r in cur.fetchall()]
        d["awaiting_customer"] = status in ORDER_ACTIVE and any(i["missing"] and not i["choice"] for i in d["items"])
    return d

_ORDER_COLS = "id, token, user_id, customer_name, phone, email, note, status, total, created_at, updated_at, ready_at, picked_up_at"

def _recalc_total(cur, order_id):
    cur.execute("UPDATE orders SET total = COALESCE((SELECT SUM(unit_price * COALESCE(found_qty, quantity)) FROM order_items "
                "WHERE order_id = %s AND NOT missing), 0), updated_at = NOW() WHERE id = %s;", (order_id, order_id))

class OrderItemIn(BaseModel):
    product_id: int
    quantity: int = 1
    color: Optional[str] = None      # one of the product's colours, when it has a choice

class OrderCreateBody(BaseModel):
    items: List[OrderItemIn]
    name: str
    phone: str
    email: Optional[str] = None
    note: Optional[str] = None
    create_account: bool = False
    password: Optional[str] = None
    notify: bool = False

@app.get("/api/orders/config")
def orders_config():
    conn = get_conn(); cur = conn.cursor()
    open_ = _orders_open(cur); cur.close(); conn.close()
    return {"open": open_, "pickup_only": True, "payment": "בתשלום בחנות באיסוף", "address": _get_contact()["address"],
            "push": _push_configured(), "public_key": VAPID_PUBLIC_KEY}

@app.post("/api/orders/{order_id}/push")
def order_push_subscribe(order_id: int, t: str, body: PushSubBody):
    """Subscribes this device to notifications for this order only (works for guests too)."""
    p256dh, auth = body.keys.get("p256dh"), body.keys.get("auth")
    if not (body.endpoint.startswith("https://") and p256dh and auth):
        raise HTTPException(status_code=400, detail="נתוני מנוי לא תקינים")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT token FROM orders WHERE id = %s;", (order_id,))
    o = cur.fetchone()
    if not o or not hmac.compare_digest(o[0], t or ""):
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="ההזמנה לא נמצאה")
    cur.execute("INSERT INTO order_push_subs (order_id, endpoint, p256dh, auth) VALUES (%s,%s,%s,%s) "
                "ON CONFLICT (order_id, endpoint) DO UPDATE SET p256dh = EXCLUDED.p256dh, auth = EXCLUDED.auth RETURNING id;",
                (order_id, body.endpoint, p256dh, auth))
    sub_id = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    _send_push_rows([(sub_id, body.endpoint, p256dh, auth)], f"מעולה! 🎉", f"נשלח לך התראה כשהזמנה #{_order_number(order_id)} מוכנה.",
                    f"/#order={order_id}&t={t}", table="order_push_subs")
    return {"ok": True}

@app.post("/api/orders")
def create_order(body: OrderCreateBody, request: Request, authorization: str = Header(None)):
    ip = request.client.host if request.client else "unknown"
    sess = _session_from_header(authorization)
    name = (body.name or "").strip()[:150]
    phone = _norm_phone(body.phone)
    email = (body.email or "").strip().lower()[:255] or None
    if not name:
        raise HTTPException(status_code=400, detail="צריך שם כדי שנדע של מי ההזמנה")
    if not phone:
        raise HTTPException(status_code=400, detail="מספר הטלפון לא נראה תקין")
    if email and ("@" not in email or "." not in email.split("@")[-1]):
        raise HTTPException(status_code=400, detail="כתובת המייל לא תקינה")
    qty, line_qty = {}, {}         # per product (stock check) / per product + colour (the order lines)
    for it in body.items:
        if it.quantity < 1 or it.quantity > ORDER_MAX_QTY:
            raise HTTPException(status_code=400, detail="כמות לא תקינה")
        qty[it.product_id] = min(ORDER_MAX_QTY, qty.get(it.product_id, 0) + it.quantity)
        key = (it.product_id, " ".join(str(it.color or "").split())[:40] or None)
        line_qty[key] = min(ORDER_MAX_QTY, line_qty.get(key, 0) + it.quantity)
    if not qty:
        raise HTTPException(status_code=400, detail="העגלה ריקה")
    if len(qty) > ORDER_MAX_ITEMS:
        raise HTTPException(status_code=400, detail="יותר מדי מוצרים שונים בהזמנה אחת")
    if body.create_account and not sess:
        if not email:
            raise HTTPException(status_code=400, detail="כדי ליצור חשבון צריך מייל")
        if not body.password or len(body.password) < 6:
            raise HTTPException(status_code=400, detail="הסיסמה חייבת להיות באורך 6 תווים לפחות")
    _order_rate_limit(ip)

    conn = get_conn(); cur = conn.cursor()
    try:
        if not _orders_open(cur):
            raise HTTPException(status_code=409, detail="כרגע לא מקבלים הזמנות באתר. אפשר להתקשר או לשלוח וואטסאפ.")
        cur.execute("SELECT id, name, price, stock_quantity, image_url, color_options, colors_out FROM Products WHERE id = ANY(%s) AND category_id IS NOT NULL AND NOT hidden;",
                    (list(qty.keys()),))
        found = {r[0]: r for r in cur.fetchall()}
        missing = [pid for pid in qty if pid not in found]
        out = [found[pid][1] for pid in qty if pid in found and (found[pid][3] or 0) <= 0]
        if missing:
            raise HTTPException(status_code=409, detail="חלק מהמוצרים בעגלה כבר לא קיימים באתר. רעננו את הדף ונסו שוב.")
        out += [f"{found[pid][1]} ({c})" for (pid, c) in line_qty if pid in found and c and c in _colors_out(found[pid][6], found[pid][5])]
        if out:
            raise HTTPException(status_code=409, detail="אזלו מהמלאי: " + ", ".join(out[:5]) + ". צריך להוריד אותם מהעגלה.")

        user_id = sess["user_id"] if sess else None
        new_token = None
        if body.create_account and not sess:
            cur.execute("SELECT 1 FROM users WHERE email = %s;", (email,))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail="המייל כבר רשום אצלנו. אפשר להתחבר, או להזמין בלי ליצור חשבון.")
            cur.execute("INSERT INTO users (name, email, phone, password_hash, role, notify_consent, notify_consent_at) "
                        "VALUES (%s,%s,%s,%s,'customer',%s, CASE WHEN %s THEN NOW() END) RETURNING id;",
                        (name, email, phone, hash_password(body.password), body.notify, body.notify))
            user_id = cur.fetchone()[0]
        elif sess:
            # Save the phone on the account if it was empty, so it's prefilled next time
            cur.execute("UPDATE users SET phone = COALESCE(NULLIF(phone, ''), %s) WHERE id = %s;", (phone, user_id))

        token = secrets.token_urlsafe(16)
        total = round(sum(float(found[pid][2]) * q for pid, q in qty.items()), 2)
        cur.execute("INSERT INTO orders (token, user_id, customer_name, phone, email, note, status, total) "
                    "VALUES (%s,%s,%s,%s,%s,%s,'new',%s) RETURNING id;",
                    (token, user_id, name, phone, email, (body.note or "").strip()[:500] or None, total))
        order_id = cur.fetchone()[0]
        for (pid, color), q in line_qty.items():
            _, pname, price, _, img, colors, _out = found[pid]
            color = color if color in _colors(colors) else None    # a colour the product no longer has is dropped
            cur.execute("INSERT INTO order_items (order_id, product_id, name, unit_price, quantity, image_url, color) VALUES (%s,%s,%s,%s,%s,%s,%s);",
                        (order_id, pid, pname + (f" · צבע: {color}" if color else ""), price, q, img, color))
        conn.commit()
    except HTTPException:
        conn.rollback(); raise
    finally:
        cur.close(); conn.close()

    if body.create_account and not sess and user_id:
        new_token = _issue_token(user_id, "customer")
    number = _order_number(order_id)
    link = _track_link(order_id, token)
    count = sum(qty.values())

    def _notify():
        try:
            push_to_staff(f"🛒 הזמנה חדשה #{number}", f"{name} · {count} פריטים · ₪{total:.2f}", "/staff.html")
        except Exception as e:
            print(f"[ORDER] staff push failed: {e}")
        if email:
            _send_order_email(email, f"קיבלנו את ההזמנה שלך #{number}",
                              [f"שלום {name.split()[0] if name.split() else ''},",
                               f"קיבלנו את ההזמנה שלך (מספר {number}), {count} פריטים בסך ₪{total:.2f}.",
                               "נעדכן אותך כאן כשההזמנה מוכנה לאיסוף. התשלום בחנות בזמן האיסוף.",
                               f"כתובת לאיסוף: {_get_contact()['address']}"], link)
        else:
            _log_notify("email", f"לקוח: {name}", f"קיבלנו את ההזמנה שלך #{number}", False, "הלקוח לא השאיר מייל, ולכן לא נשלח אליו מייל אישור")
        store_mail = _get_contact().get("email")
        if store_mail:
            _send_order_email(store_mail, f"הזמנה חדשה באתר #{number}",
                              [f"התקבלה הזמנה חדשה מ-{name} ({phone}).", f"{count} פריטים, ₪{total:.2f}.",
                               "פרטי ההזמנה במסך הצוות באתר."], f"{SITE_URL}/staff.html")
    threading.Thread(target=_notify, daemon=True).start()

    resp = {"id": order_id, "number": number, "token": token, "total": total, "track_url": link}
    if new_token:
        conn = get_conn(); cur = conn.cursor(); u = _fetch_user(cur, user_id); cur.close(); conn.close()
        resp.update({"auth_token": new_token, "user": _user_public(u)})
        if body.notify:
            threading.Thread(target=_send_welcome_email, args=(email, name, user_id), daemon=True).start()
    return resp

@app.get("/api/orders/{order_id}")
def track_order(order_id: int, t: str):
    """Customer tracking page. Protected by a random token (t) that appears only in the customer's link."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute(f"SELECT {_ORDER_COLS} FROM orders WHERE id = %s;", (order_id,))
    row = cur.fetchone()
    if not row or not hmac.compare_digest(row[1], t or ""):
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="ההזמנה לא נמצאה")
    d = _order_dict(cur, row); cur.close(); conn.close()
    d["address"] = _get_contact()["address"]
    return d

@app.get("/api/my/orders")
def my_orders(sess: dict = Depends(require_auth)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute(f"SELECT {_ORDER_COLS} FROM orders WHERE user_id = %s ORDER BY id DESC LIMIT 30;", (sess["user_id"],))
    rows = cur.fetchall()
    out = []
    for r in rows:
        d = _order_dict(cur, r); d["token"] = r[1]; out.append(d)
    cur.close(); conn.close()
    return out

# ---------- Staff: order management ----------
@app.get("/api/staff/orders")
def staff_orders(scope: str = "active", sess: dict = Depends(require_staff)):
    conn = get_conn(); cur = conn.cursor()
    if scope == "done":
        cur.execute(f"SELECT {_ORDER_COLS} FROM orders WHERE status IN ('picked_up', 'cancelled') "
                    "AND updated_at > NOW() - INTERVAL '7 days' ORDER BY updated_at DESC LIMIT 100;")
    else:
        cur.execute(f"SELECT {_ORDER_COLS} FROM orders WHERE status IN ('new', 'preparing', 'ready') ORDER BY id;")
    rows = cur.fetchall()
    items = [_order_dict(cur, r, staff=True) for r in rows]
    open_ = _orders_open(cur)
    cur.execute("SELECT COUNT(*), COALESCE(SUM(total), 0) FROM orders WHERE status = 'picked_up' "
                "AND picked_up_at >= date_trunc('day', NOW() AT TIME ZONE 'Asia/Jerusalem') AT TIME ZONE 'Asia/Jerusalem';")
    today_count, today_total = cur.fetchone()
    cur.close(); conn.close()
    return {"orders": items, "orders_open": open_, "today_picked_up": today_count, "today_total": float(today_total)}

class OrderStatusBody(BaseModel):
    status: str

@app.patch("/api/staff/orders/{order_id}")
def staff_update_order(order_id: int, body: OrderStatusBody, sess: dict = Depends(require_staff)):
    if body.status not in ORDER_STATUSES:
        raise HTTPException(status_code=400, detail="סטטוס לא תקין")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT status, token, user_id, customer_name, email, total FROM orders WHERE id = %s FOR UPDATE;", (order_id,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="ההזמנה לא נמצאה")
    old, token, user_id, name, email, total = row
    cur.execute("UPDATE orders SET status = %s, updated_at = NOW(), "
                "ready_at = CASE WHEN %s = 'ready' THEN NOW() ELSE ready_at END, "
                "picked_up_at = CASE WHEN %s = 'picked_up' THEN NOW() ELSE picked_up_at END, "
                "handled_by = %s WHERE id = %s;", (body.status, body.status, body.status, sess["user_id"], order_id))
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "order_status", "order", order_id, {"from": old, "to": body.status})
    number, link = _order_number(order_id), _track_link(order_id, token)
    if body.status in ("ready", "cancelled") and body.status != old:
        if body.status == "ready":
            title, text = f"ההזמנה שלך מוכנה לאיסוף! 🎉", f"הזמנה #{number} מחכה לך ב-{_get_contact()['address']}. התשלום בחנות (₪{float(total):.2f})."
        else:
            title, text = f"הזמנה #{number} בוטלה", f"ההזמנה בוטלה. לשאלות אפשר להתקשר אלינו: {_get_contact()['phone']}."
        def _n():
            _push_order(order_id, user_id, title, text, f"/#order={order_id}&t={token}")
            if email:
                _send_order_email(email, title, [f"שלום {name.split()[0] if name.split() else ''},", text], link)
        threading.Thread(target=_n, daemon=True).start()
    return {"ok": True}

class OrderItemBody(BaseModel):
    missing: bool

@app.patch("/api/staff/orders/{order_id}/items/{item_id}")
def staff_update_order_item(order_id: int, item_id: int, body: OrderItemBody, sess: dict = Depends(require_staff)):
    """Marks an item missing in the store. The order total updates accordingly."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE order_items SET missing = %s, found_qty = NULL, picked = FALSE, customer_choice = NULL, customer_note = NULL "
                "WHERE id = %s AND order_id = %s RETURNING name;", (body.missing, item_id, order_id))
    r = cur.fetchone()
    if not r:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="הפריט לא נמצא")
    if not body.missing:
        # The item turned up after all: drop the substitute the customer picked for it
        cur.execute("DELETE FROM order_items WHERE order_id = %s AND substitute_for = %s;", (order_id, item_id))
    _recalc_total(cur, order_id)
    cur.execute("SELECT total, status FROM orders WHERE id = %s;", (order_id,))
    total, status = cur.fetchone(); total = float(total)
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "order_item_missing", "order", order_id, {"item": r[0], "missing": body.missing})
    if body.missing and status in ORDER_ACTIVE:
        _schedule_missing_notice(order_id)
    return {"ok": True, "total": total}

class OrderItemPickedBody(BaseModel):
    picked: bool

@app.patch("/api/staff/orders/{order_id}/items/{item_id}/picked")
def staff_set_picked(order_id: int, item_id: int, body: OrderItemPickedBody, sess: dict = Depends(require_staff)):
    """Ticks an item off while collecting the order (like Wolt's store app). Shared, so two devices see the same."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE order_items SET picked = %s WHERE id = %s AND order_id = %s RETURNING id;", (body.picked, item_id, order_id))
    ok = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not ok:
        raise HTTPException(status_code=404, detail="הפריט לא נמצא")
    return {"ok": True}

@app.get("/api/staff/orders/history")
def staff_orders_history(date_from: str = "", date_to: str = "", sess: dict = Depends(require_staff)):
    """Orders between two dates (Israel time, inclusive), site and Wolt, with totals: how many, how much money."""
    def _d(v, dflt):
        try:
            return date.fromisoformat(v) if v else dflt
        except ValueError:
            raise HTTPException(status_code=400, detail="תאריך לא תקין")
    today = _il(datetime.now(timezone.utc)).date()
    d1, d2 = _d(date_from, today), _d(date_to, today)
    if d2 < d1:
        d1, d2 = d2, d1
    if (d2 - d1).days > 400:
        raise HTTPException(status_code=400, detail="אפשר עד שנה בכל פעם")
    lo, hi = d1.isoformat(), (d2 + timedelta(days=1)).isoformat()
    conn = get_conn(); cur = conn.cursor()
    rng = "created_at >= (%s::timestamp AT TIME ZONE 'Asia/Jerusalem') AND created_at < (%s::timestamp AT TIME ZONE 'Asia/Jerusalem')"
    cur.execute(f"SELECT {_ORDER_COLS} FROM orders WHERE {rng} ORDER BY id DESC LIMIT 500;", (lo, hi))
    site = [_order_dict(cur, r, staff=True) for r in cur.fetchall()]
    cur.execute("""SELECT order_id, order_number, status, consumer_name, items, total_cents, COALESCE(wolt_created_at, updated_at)
                   FROM wolt_orders WHERE COALESCE(wolt_created_at, updated_at) >= (%s::timestamp AT TIME ZONE 'Asia/Jerusalem')
                     AND COALESCE(wolt_created_at, updated_at) < (%s::timestamp AT TIME ZONE 'Asia/Jerusalem')
                   ORDER BY 7 DESC LIMIT 500;""", (lo, hi))
    wolt = [{"id": r[0], "number": r[1] or "", "status": r[2], "status_label": WOLT_STATUS_HE.get(r[2] or "", r[2] or ""),
             "name": r[3] or "", "items": json.loads(r[4]) if r[4] else [], "total": (r[5] or 0) / 100 if r[5] is not None else None,
             "created_at": _il(r[6]).strftime("%d/%m %H:%M") if r[6] else "", "created_iso": _il(r[6]).isoformat() if r[6] else None}
            for r in cur.fetchall()]
    cur.close(); conn.close()
    done = [o for o in site if o["status"] == "picked_up"]
    wdone = [o for o in wolt if o["status"] == "delivered"]
    summary = {"site_count": len(site), "site_done": len(done), "site_revenue": round(sum(o["total"] for o in done), 2),
               "site_cancelled": sum(1 for o in site if o["status"] == "cancelled"),
               "site_open": sum(1 for o in site if o["status"] in ORDER_ACTIVE),
               "wolt_count": len(wolt), "wolt_done": len(wdone), "wolt_revenue": round(sum(o["total"] or 0 for o in wdone), 2),
               "wolt_cancelled": sum(1 for o in wolt if o["status"] == "rejected")}
    summary["count"] = summary["site_count"] + summary["wolt_count"]
    summary["revenue"] = round(summary["site_revenue"] + summary["wolt_revenue"], 2)
    return {"from": d1.isoformat(), "to": d2.isoformat(), "summary": summary, "orders": site, "wolt_orders": wolt}

class OrderItemFoundBody(BaseModel):
    found: int

@app.patch("/api/staff/orders/{order_id}/items/{item_id}/found")
def staff_set_found_quantity(order_id: int, item_id: int, body: OrderItemFoundBody, sess: dict = Depends(require_staff)):
    """How many of the ordered quantity were actually found (e.g. 3 of 4). The total follows.
    All of them = back to normal; none = the item is missing (and the customer chooses what to do)."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT quantity, name FROM order_items WHERE id = %s AND order_id = %s;", (item_id, order_id))
    r = cur.fetchone()
    if not r:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="הפריט לא נמצא")
    qty, name = r
    found = max(0, min(int(body.found), qty))
    if found == 0:
        cur.execute("UPDATE order_items SET found_qty = NULL, missing = TRUE, picked = FALSE, customer_choice = NULL, customer_note = NULL WHERE id = %s;", (item_id,))
    elif found == qty:
        cur.execute("UPDATE order_items SET found_qty = NULL, missing = FALSE, picked = TRUE WHERE id = %s;", (item_id,))
        cur.execute("DELETE FROM order_items WHERE order_id = %s AND substitute_for = %s;", (order_id, item_id))
    else:
        cur.execute("UPDATE order_items SET found_qty = %s, missing = FALSE, picked = TRUE WHERE id = %s;", (found, item_id))
        cur.execute("DELETE FROM order_items WHERE order_id = %s AND substitute_for = %s;", (order_id, item_id))
    _recalc_total(cur, order_id)
    cur.execute("SELECT total, status FROM orders WHERE id = %s;", (order_id,))
    total, status = cur.fetchone(); total = float(total)
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "order_item_found", "order", order_id, {"item": name, "found": found, "of": qty})
    if found < qty and status in ORDER_ACTIVE:
        _schedule_missing_notice(order_id)
    return {"ok": True, "total": total, "found": found}

# When an item is marked missing, wait a little before notifying the customer, so several missing items share one message
MISSING_NOTICE_DELAY = int(os.environ.get("MISSING_NOTICE_DELAY", "45"))
_missing_timers = {}
_missing_lock = threading.Lock()

def _schedule_missing_notice(order_id):
    with _missing_lock:
        if order_id in _missing_timers:
            return
        t = threading.Timer(MISSING_NOTICE_DELAY, _send_missing_notice, args=(order_id,))
        t.daemon = True
        _missing_timers[order_id] = t
        t.start()

def _send_missing_notice(order_id):
    with _missing_lock:
        _missing_timers.pop(order_id, None)
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT token, user_id, customer_name, email, status FROM orders WHERE id = %s;", (order_id,))
        o = cur.fetchone()
        cur.execute("SELECT name FROM order_items WHERE order_id = %s AND missing AND customer_choice IS NULL ORDER BY id;", (order_id,))
        names = [r[0] for r in cur.fetchall()]
        # Partly found (e.g. 3 of 4) and not told yet
        cur.execute("""SELECT id, name, found_qty, quantity FROM order_items WHERE order_id = %s AND NOT missing
                       AND found_qty IS NOT NULL AND found_qty < quantity AND found_notified IS DISTINCT FROM found_qty ORDER BY id;""", (order_id,))
        partial = cur.fetchall()
        if partial:
            for pid_, _, fq, _ in partial:
                cur.execute("UPDATE order_items SET found_notified = %s WHERE id = %s;", (fq, pid_))
            conn.commit()
        cur.close(); conn.close()
        if not o or o[4] not in ORDER_ACTIVE or not (names or partial):
            return
        token, user_id, name, email, _ = o
        number, link = _order_number(order_id), _track_link(order_id, token)
        partial_text = ", ".join(f"{n} ({fq} מתוך {q})" for _, n, fq, q in partial[:5]) + ("..." if len(partial) > 5 else "")
        hello = f"שלום {name.split()[0] if name.split() else ''},"
        if names:
            listed = ", ".join(names[:5]) + ("..." if len(names) > 5 else "")
            title = f"חסר מוצר בהזמנה #{number}"
            text = (f"לצערנו חסר בחנות: {listed}." + (f" ויש פחות מהכמות שהוזמנה: {partial_text}." if partial else "")
                    + " מה תעדיפו? להמשיך בלעדיו, לבקש תחליף, או לבטל את ההזמנה. בוחרים בקישור.")
            lines = [hello, f"לצערנו חסר בחנות: {listed}."] + ([f"ויש פחות מהכמות שהוזמנה: {partial_text}. החיוב עודכן לפי מה שיש."] if partial else []) + [
                     "מה תעדיפו? להמשיך בלי המוצר, לבקש תחליף, או לבטל את ההזמנה.",
                     "בוחרים בלחיצה על הכפתור למטה. אם לא נשמע מכם, נמשיך בלי המוצר החסר."]
        else:
            title = f"עדכון בהזמנה #{number}"
            text = f"יש פחות מהכמות שהזמנת: {partial_text}. המחיר עודכן לפי מה שיש. אם תעדיפו אחרת, אפשר להתקשר אלינו או לבטל בקישור."
            lines = [hello, f"יש בחנות פחות מהכמות שהזמנת: {partial_text}.", "הסכום לתשלום עודכן לפי מה שיש.",
                     "אם תעדיפו אחרת, אפשר להתקשר אלינו, או לבטל את ההזמנה בקישור למטה."]
        _push_order(order_id, user_id, title, text, f"/#order={order_id}&t={token}")
        if email:
            _send_order_email(email, title, lines, link)
    except Exception as e:
        print(f"[ORDER] missing notice failed: {e}")

class MissingResponseBody(BaseModel):
    choice: str                     # remove | replace | cancel
    item_id: Optional[int] = None
    note: Optional[str] = None

@app.post("/api/orders/{order_id}/respond")
def customer_missing_response(order_id: int, t: str, body: MissingResponseBody):
    """The customer decides about a missing item: continue without it, substitute (with a note), or cancel the whole order."""
    if body.choice not in ("remove", "replace", "cancel"):
        raise HTTPException(status_code=400, detail="בחירה לא תקינה")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT token, status FROM orders WHERE id = %s FOR UPDATE;", (order_id,))
    o = cur.fetchone()
    if not o or not hmac.compare_digest(o[0], t or ""):
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="ההזמנה לא נמצאה")
    if o[1] not in ("new", "preparing"):
        cur.close(); conn.close()
        raise HTTPException(status_code=409, detail="ההזמנה כבר מוכנה או סגורה, ולכן אי אפשר לשנות אותה מכאן. אפשר להתקשר אלינו.")
    number = _order_number(order_id)
    if body.choice == "cancel":
        cur.execute("UPDATE orders SET status = 'cancelled', updated_at = NOW() WHERE id = %s;", (order_id,))
        msg = f"הלקוח ביטל את הזמנה #{number} בגלל פריט חסר"
    else:
        note = (body.note or "").strip()[:300] or None
        if body.choice == "replace" and not note:
            cur.close(); conn.close()
            raise HTTPException(status_code=400, detail="כתבו מה תרצו במקום, כדי שנדע מה להכין")
        cur.execute("UPDATE order_items SET customer_choice = %s, customer_note = %s WHERE id = %s AND order_id = %s AND missing RETURNING name;",
                    (body.choice, note if body.choice == "replace" else None, body.item_id, order_id))
        r = cur.fetchone()
        if not r:
            cur.close(); conn.close()
            raise HTTPException(status_code=404, detail="הפריט לא נמצא")
        # The customer changed their mind: drop the substitute they picked earlier for this item
        cur.execute("DELETE FROM order_items WHERE order_id = %s AND substitute_for = %s;", (order_id, body.item_id))
        _recalc_total(cur, order_id)
        msg = (f"#{number}: במקום \"{r[0]}\" הלקוח מבקש: {note}" if body.choice == "replace"
               else f"#{number}: הלקוח ממשיך בלי \"{r[0]}\"")
        cur.execute("UPDATE orders SET updated_at = NOW() WHERE id = %s;", (order_id,))
    conn.commit(); cur.close(); conn.close()
    _audit(None, "order_customer_response", "order", order_id, {"choice": body.choice, "item_id": body.item_id})
    threading.Thread(target=push_to_staff, args=("💬 תשובה מלקוח", msg[:180], "/staff.html"), daemon=True).start()
    return {"ok": True}

class SubstituteBody(BaseModel):
    item_id: int
    product_id: int
    quantity: int = 1

@app.post("/api/orders/{order_id}/substitute")
def customer_pick_substitute(order_id: int, t: str, body: SubstituteBody):
    """The customer picks a store product to replace a missing item. Price comes from the database and the total updates."""
    if not (1 <= body.quantity <= ORDER_MAX_QTY):
        raise HTTPException(status_code=400, detail="כמות לא תקינה")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT token, status FROM orders WHERE id = %s FOR UPDATE;", (order_id,))
    o = cur.fetchone()
    if not o or not hmac.compare_digest(o[0], t or ""):
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="ההזמנה לא נמצאה")
    if o[1] not in ("new", "preparing"):
        cur.close(); conn.close()
        raise HTTPException(status_code=409, detail="ההזמנה כבר מוכנה או סגורה, ולכן אי אפשר לשנות אותה מכאן. אפשר להתקשר אלינו.")
    cur.execute("SELECT name FROM order_items WHERE id = %s AND order_id = %s AND missing;", (body.item_id, order_id))
    miss = cur.fetchone()
    if not miss:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="הפריט החסר לא נמצא")
    cur.execute("SELECT name, price, stock_quantity, image_url FROM Products WHERE id = %s AND category_id IS NOT NULL AND NOT hidden;", (body.product_id,))
    p = cur.fetchone()
    if not p or (p[2] or 0) <= 0:
        cur.close(); conn.close()
        raise HTTPException(status_code=409, detail="המוצר הזה לא זמין כרגע. אפשר לבחור מוצר אחר.")
    cur.execute("DELETE FROM order_items WHERE order_id = %s AND substitute_for = %s;", (order_id, body.item_id))
    cur.execute("INSERT INTO order_items (order_id, product_id, name, unit_price, quantity, image_url, substitute_for) VALUES (%s,%s,%s,%s,%s,%s,%s);",
                (order_id, body.product_id, p[0], p[1], body.quantity, p[3], body.item_id))
    note = f"{p[0]} × {body.quantity}"
    cur.execute("UPDATE order_items SET customer_choice = 'replace', customer_note = %s WHERE id = %s;", (note, body.item_id))
    _recalc_total(cur, order_id)
    conn.commit(); cur.close(); conn.close()
    _audit(None, "order_customer_substitute", "order", order_id, {"missing": miss[0], "picked": p[0], "qty": body.quantity})
    threading.Thread(target=push_to_staff, args=("🔄 הלקוח בחר תחליף", f"#{_order_number(order_id)}: במקום \"{miss[0]}\" ← {note}"[:180], "/staff.html"), daemon=True).start()
    return {"ok": True}

class AddItemBody(BaseModel):
    name: str
    unit_price: float
    quantity: int = 1
    product_id: Optional[int] = None

@app.post("/api/staff/orders/{order_id}/items")
def staff_add_order_item(order_id: int, body: AddItemBody, sess: dict = Depends(require_staff)):
    """Adds an item to an order (usually a substitute for a missing one). The total updates."""
    name = (body.name or "").strip()[:300]
    if not name or body.unit_price < 0 or body.unit_price > 10000 or not (1 <= body.quantity <= ORDER_MAX_QTY):
        raise HTTPException(status_code=400, detail="צריך שם, מחיר וכמות תקינים")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT status FROM orders WHERE id = %s FOR UPDATE;", (order_id,))
    o = cur.fetchone()
    if not o or o[0] not in ORDER_ACTIVE:
        cur.close(); conn.close()
        raise HTTPException(status_code=409, detail="אפשר להוסיף פריטים רק להזמנה פעילה")
    img = None
    if body.product_id:
        cur.execute("SELECT image_url FROM Products WHERE id = %s;", (body.product_id,))
        r = cur.fetchone(); img = r[0] if r else None
    cur.execute("INSERT INTO order_items (order_id, product_id, name, unit_price, quantity, image_url, added_by_staff) "
                "VALUES (%s,%s,%s,%s,%s,%s,TRUE) RETURNING id;", (order_id, body.product_id, name, round(body.unit_price, 2), body.quantity, img))
    new_id = cur.fetchone()[0]
    _recalc_total(cur, order_id)
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "order_item_add", "order", order_id, {"name": name, "price": body.unit_price, "qty": body.quantity})
    return {"ok": True, "id": new_id}

@app.delete("/api/staff/orders/{order_id}/items/{item_id}")
def staff_remove_added_item(order_id: int, item_id: int, sess: dict = Depends(require_staff)):
    """Removes an item staff added (a wrong substitute). Items the customer ordered are never deleted, only marked missing."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM order_items WHERE id = %s AND order_id = %s AND added_by_staff RETURNING name;", (item_id, order_id))
    r = cur.fetchone()
    if not r:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="אפשר להסיר רק פריט שהצוות הוסיף")
    _recalc_total(cur, order_id)
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "order_item_remove", "order", order_id, {"name": r[0]})
    return {"ok": True}

@app.get("/api/staff/product-search")
def staff_product_search(q: str = "", sess: dict = Depends(require_staff)):
    """Product search for choosing a substitute."""
    q = q.strip()
    if len(q) < 2:
        return []
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, name, price, stock_quantity > 0 FROM Products WHERE name ILIKE %s AND category_id IS NOT NULL AND NOT hidden "
                "ORDER BY (stock_quantity > 0) DESC, name LIMIT 12;", (f"%{q}%",))
    rows = cur.fetchall(); cur.close(); conn.close()
    return [{"id": r[0], "name": r[1], "price": float(r[2]), "in_stock": bool(r[3])} for r in rows]

class StockBody(BaseModel):
    in_stock: bool
    color: Optional[str] = None     # only this colour of the product

@app.get("/api/staff/products")
def staff_products(sess: dict = Depends(require_staff)):
    """Every product for the staff app (including inactive ones), in the site's order: categories by their
    order, then products as the site lists them."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, name, parent_id, sort_order FROM Categories;")
    cats = {r[0]: {"name": r[1], "parent": r[2], "sort": r[3] or 0} for r in cur.fetchall()}
    cur.execute("""SELECT id, name, price, stock_quantity, image_url, category_id, hidden, barcode, pending_by, color_options, colors_out,
                          staff_reviewed_at IS NOT NULL, suggested_image, suggested_image_source, created_at FROM Products
                   WHERE category_id IS NOT NULL ORDER BY COALESCE(sort_order, id), id;""")
    rows = cur.fetchall()
    uploads = {}
    if sess.get("role") == "admin":
        # Who added it in the product chat (employees only) and when: the owner's weekly check
        cur.execute("""SELECT DISTINCT ON (d.product_id) d.product_id, u.name, d.created_at
                       FROM product_chat_drafts d JOIN users u ON u.id = d.user_id
                       WHERE d.created_new AND d.product_id IS NOT NULL AND u.role <> 'admin'
                       ORDER BY d.product_id, d.id;""")
        uploads = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
    cur.close(); conn.close()
    def main_of(cid):
        seen = set()
        while cid in cats and cats[cid]["parent"] and cid not in seen:
            seen.add(cid); cid = cats[cid]["parent"]
        return cid
    mains = sorted({main_of(r[5]) for r in rows if r[5] in cats}, key=lambda c: (cats[c]["sort"], c))
    out = [{"id": r[0], "name": r[1], "price": float(r[2]), "in_stock": (r[3] or 0) > 0, "image": r[4] or None,
            "category_id": r[5], "category": cats.get(r[5], {}).get("name"), "main_id": main_of(r[5]),
            "active": not r[6], "barcode": r[7], "pending_by": r[8],
            "colors": _colors(r[9]), "colors_out": _colors_out(r[10], r[9]),
            **({"suggested_image": r[12], "suggested_image_source": r[13]} if r[12] and sess.get("role") == "admin" else {}),
            **({"created_at": r[14].isoformat()} if r[14] else {}),
            **({"uploaded_by": uploads[r[0]][0], "uploaded_at": uploads[r[0]][1].isoformat()}
               if r[0] in uploads else {}),
            **({"reviewed": bool(r[11])} if sess.get("role") == "admin" else {})} for r in rows]
    rank = {c: i for i, c in enumerate(mains)}
    sub_rank = lambda c: (0 if not cats.get(c, {}).get("parent") else 1, cats.get(c, {}).get("sort", 0), c)
    pos = {r[0]: i for i, r in enumerate(rows)}       # rows are already in the store's manual order
    out.sort(key=lambda p: (rank.get(p["main_id"], 9999), sub_rank(p["category_id"]), pos[p["id"]]))
    return {"products": out, "categories": [{"id": c, "name": cats[c]["name"]} for c in mains]}

@app.get("/api/staff/my-uploads")
def staff_my_uploads(days: int = 30, user_id: Optional[int] = None, sess: dict = Depends(require_staff)):
    """The products a staff member added (in the product chat or the add form), newest first, to check them:
    photo, name, barcode, size, category, the site price and the Wolt price (site + 30%), and whether it is
    already on Wolt (from the last menu check). An employee sees only their own; the admin can pick anyone
    (user_id=0: everyone)."""
    days = max(1, min(int(days or 30), 365))
    is_admin = sess.get("role") == "admin"
    who = sess["user_id"] if not is_admin or user_id is None else (user_id or None)
    conn = get_conn(); cur = conn.cursor()
    # Who added each product: the column (new products), the product chat, and the employees' add-form log
    cur.execute("""WITH up AS (
                       SELECT id AS pid, created_by AS uid FROM Products WHERE created_by IS NOT NULL
                       UNION SELECT product_id, user_id FROM product_chat_drafts WHERE created_new AND product_id IS NOT NULL
                       UNION SELECT target_id, actor_id FROM audit_log
                             WHERE action = 'product_create_pending' AND target_type = 'product' AND target_id IS NOT NULL)
                   SELECT DISTINCT ON (p.id) p.id, p.name, p.price, p.image_url, p.barcode, p.weight_grams, p.size_unit,
                          p.units_per_package, c.name, COALESCE(p.hidden, FALSE), p.pending_by, p.created_at, up.uid, u.name
                   FROM up JOIN Products p ON p.id = up.pid
                   LEFT JOIN Categories c ON c.id = p.category_id
                   LEFT JOIN Users u ON u.id = up.uid
                   WHERE (%s::int IS NULL OR up.uid = %s::int)
                     AND (p.created_at IS NULL OR p.created_at >= NOW() - (%s || ' days')::interval)
                   ORDER BY p.id DESC, up.uid;""", (who, who, str(days)))
    rows = cur.fetchall()
    people = []
    if is_admin:
        cur.execute("SELECT id, name FROM Users WHERE role IN ('admin', 'employee') ORDER BY name;")
        people = [{"id": r[0], "name": r[1]} for r in cur.fetchall()]
    cur.close(); conn.close()
    j = _wolt_menu()
    by_pid = {}
    if j.get("state") == "ready" and "wolt_items" in j:
        for wid, v in j["wolt_items"].items():
            if v.get("pid"):
                by_pid.setdefault(v["pid"], []).append(v)
    out = []
    for r in sorted(rows, key=lambda r: r[0], reverse=True):
        price = float(r[2] or 0)
        w = by_pid.get(r[0]) or []
        out.append({"id": r[0], "name": r[1], "price": price,
                    "wolt_price": invoice_ai.wolt_price_from_site(price) if price > 0 else None,
                    "image": r[3] or None, "barcode": r[4], "size": r[5], "size_unit": r[6] or "g", "units": r[7],
                    "category": r[8], "active": not r[9], "pending": bool(r[10]),
                    "created_at": r[11].isoformat() if r[11] else None, "by": r[13],
                    "wolt": [{"name": x.get("name"), "price": x.get("price"), "available": x.get("available"),
                              "image": bool(x.get("image"))} for x in w]})
    return {"products": out, "days": days, "people": people,
            "wolt_checked_at": datetime.fromtimestamp(j["at"], timezone.utc).isoformat() if j.get("at") else None}

class ActiveBody(BaseModel):
    active: bool

@app.post("/api/staff/products/{product_id}/active")
def staff_set_active(product_id: int, body: ActiveBody, sess: dict = Depends(require_staff)):
    """Active / inactive (like Wolt): an inactive product stays in the system but isn't shown or sold on the
    site, and is disabled on Wolt."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT pending_by FROM Products WHERE id = %s;", (product_id,))
    pr = cur.fetchone()
    if pr and pr[0] and body.active and sess.get("role") != "admin":
        cur.close(); conn.close()
        raise HTTPException(status_code=403, detail="המוצר מחכה לאישור של המנהלת")
    # Turning a waiting product on (by the admin) is the approval
    cur.execute("UPDATE Products SET hidden = %s, pending_by = CASE WHEN %s THEN NULL ELSE pending_by END WHERE id = %s RETURNING name;",
                (not body.active, body.active, product_id))
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="המוצר לא נמצא")
    _audit(sess, "product_active" if body.active else "product_inactive", "product", product_id, {"name": r[0]})
    return {"ok": True}

@app.post("/api/staff/products/{product_id}/stock")
def staff_set_stock(product_id: int, body: StockBody, sess: dict = Depends(require_staff)):
    """Staff can mark a product out of stock (or back) when they notice it while picking an order.
    With a colour: only that colour. When every colour ran out the product is out of stock; one back = in stock."""
    conn = get_conn(); cur = conn.cursor()
    if body.color:
        cur.execute("SELECT name, color_options, colors_out FROM Products WHERE id = %s FOR UPDATE;", (product_id,))
        r = cur.fetchone()
        colors = _colors(r[1]) if r else []
        if not r or body.color not in colors:
            cur.close(); conn.close()
            raise HTTPException(status_code=404, detail="הצבע לא נמצא במוצר")
        out = set(_colors_out(r[2], r[1]))
        (out.discard if body.in_stock else out.add)(body.color)
        out = [c for c in colors if c in out]
        cur.execute("UPDATE Products SET colors_out = %s, stock_quantity = %s WHERE id = %s;",
                    (json.dumps(out, ensure_ascii=False) if out else None, 0 if len(out) == len(colors) else 100, product_id))
        conn.commit(); cur.close(); conn.close()
        _audit(sess, "stock_change", "product", product_id, {"name": r[0], "color": body.color, "in_stock": body.in_stock})
        return {"ok": True, "colors_out": out, "in_stock": len(out) < len(colors)}
    # The whole product back in stock = every colour too
    cur.execute("UPDATE Products SET stock_quantity = %s, colors_out = CASE WHEN %s THEN NULL ELSE colors_out END WHERE id = %s RETURNING name;",
                (100 if body.in_stock else 0, body.in_stock, product_id))
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="המוצר לא נמצא")
    _audit(sess, "stock_change", "product", product_id, {"name": r[0], "in_stock": body.in_stock})
    return {"ok": True}

class BulkProductsBody(BaseModel):
    ids: List[int]
    action: str                  # active | inactive | in_stock | out_of_stock | delete (admin only)

@app.post("/api/staff/products/bulk")
def staff_products_bulk(body: BulkProductsBody, sess: dict = Depends(require_staff)):
    """One action on many products at once (multi-select in the staff app, like Wolt's).
    Saved right away; Wolt gets the changes through the usual sync queue. Deleting is for the admin only."""
    ids = sorted({int(i) for i in body.ids if int(i) > 0})
    if not ids:
        raise HTTPException(status_code=400, detail="לא נבחרו מוצרים")
    if len(ids) > 3000:
        raise HTTPException(status_code=400, detail="יותר מדי מוצרים בפעם אחת")
    sql = {"active": "UPDATE Products SET hidden = FALSE, pending_by = NULL WHERE id = ANY(%s) RETURNING id;"
                     if sess.get("role") == "admin" else
                     "UPDATE Products SET hidden = FALSE WHERE id = ANY(%s) AND pending_by IS NULL RETURNING id;",
           "inactive": "UPDATE Products SET hidden = TRUE, photo_wait = NULL WHERE id = ANY(%s) RETURNING id;",
           "in_stock": "UPDATE Products SET stock_quantity = 100 WHERE id = ANY(%s) AND COALESCE(stock_quantity, 0) <= 0 RETURNING id;",
           "out_of_stock": "UPDATE Products SET stock_quantity = 0 WHERE id = ANY(%s) AND COALESCE(stock_quantity, 0) > 0 RETURNING id;",
           "delete": "DELETE FROM Products WHERE id = ANY(%s) RETURNING id;",
           "reviewed": "UPDATE Products SET staff_reviewed_at = NOW() WHERE id = ANY(%s) RETURNING id;",
           "unreviewed": "UPDATE Products SET staff_reviewed_at = NULL WHERE id = ANY(%s) RETURNING id;"}.get(body.action)
    if not sql:
        raise HTTPException(status_code=400, detail="פעולה לא מוכרת")
    if body.action in ("delete", "reviewed", "unreviewed") and sess.get("role") != "admin":
        raise HTTPException(status_code=403, detail="רק המנהלת יכולה למחוק מוצרים" if body.action == "delete" else "רק למנהלת")
    conn = get_conn(); cur = conn.cursor()
    cur.execute(sql, (ids,))
    changed = [r[0] for r in cur.fetchall()]
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "products_bulk_" + body.action, "product", None, {"count": len(changed), "ids": changed[:500]})
    return {"ok": True, "changed": len(changed), "selected": len(ids)}

class BulkPriceBody(BaseModel):
    ids: List[int]
    mode: str                    # set (a new price) | percent (+/- %) | amount (+/- ₪)
    value: float
    round_nice: bool = True      # round up to .00 / .50 / .90, like the invoice prices

def _bulk_new_price(old, mode, value, round_nice):
    old = float(old or 0)
    new = value if mode == "set" else old * (1 + value / 100) if mode == "percent" else old + value
    if new <= 0:
        return None
    return invoice_ai.nice_round_up(new) if round_nice else round(new, 2)

@app.post("/api/admin/products/bulk-price")
def admin_products_bulk_price(body: BulkPriceBody, preview: bool = False, sess: dict = Depends(require_admin)):
    """A new price for many products at once: one price for all, or up/down by a percent or an amount.
    preview=true only returns what would change. Wolt gets the new prices through the usual sync (+30%)."""
    ids = sorted({int(i) for i in body.ids if int(i) > 0})
    if not ids:
        raise HTTPException(status_code=400, detail="לא נבחרו מוצרים")
    if body.mode not in ("set", "percent", "amount"):
        raise HTTPException(status_code=400, detail="סוג שינוי לא מוכר")
    if body.mode == "set" and body.value <= 0:
        raise HTTPException(status_code=400, detail="המחיר צריך להיות גדול מ-0")
    if body.mode == "percent" and not -90 <= body.value <= 500:
        raise HTTPException(status_code=400, detail="אחוז לא הגיוני")
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute("SELECT id, name, price FROM Products WHERE id = ANY(%s) ORDER BY id;", (ids,))
        changes, skipped = [], []
        for pid, name, price in cur.fetchall():
            new = _bulk_new_price(price, body.mode, body.value, body.round_nice)
            if new is None:
                skipped.append(name)
            elif abs(new - float(price or 0)) >= 0.005:
                changes.append({"id": pid, "name": name, "old": float(price or 0), "new": new})
        if not preview and changes:
            from psycopg2.extras import execute_values
            execute_values(cur, "UPDATE Products p SET price = v.price FROM (VALUES %s) AS v(id, price) WHERE p.id = v.id;",
                           [(c["id"], c["new"]) for c in changes], template="(%s, %s::numeric)")
            conn.commit()
    finally:
        cur.close(); conn.close()
    if not preview:
        _audit(sess, "products_bulk_price", "product", None, {"mode": body.mode, "value": body.value, "count": len(changes),
                                                               "changes": [{k: c[k] for k in ("id", "old", "new")} for c in changes[:300]]})
    return {"changed": len(changes), "selected": len(ids), "skipped": skipped[:20], "changes": changes[:300], "preview": preview}

class OrdersOpenBody(BaseModel):
    open: bool

@app.put("/api/staff/orders-open")
def staff_set_orders_open(body: OrdersOpenBody, sess: dict = Depends(require_staff)):
    conn = get_conn(); cur = conn.cursor()
    _setting_set(cur, "orders_open", "on" if body.open else "off")
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "orders_open", "settings", None, {"open": body.open})
    return {"ok": True}


# ===================== Reviews =====================
# Signed-in customers can write a review (0-5 stars). It appears on the site only after an admin approves it.
# Signed-in users can reply to approved reviews. Replies appear immediately, and admins can delete them.
REVIEW_ATTEMPTS = defaultdict(list)
REPLY_ATTEMPTS = defaultdict(list)

def _simple_rate_limit(bucket, ip, max_n, window, msg):
    now = time_module.time()
    bucket[ip] = [t for t in bucket[ip] if now - t < window]
    if len(bucket[ip]) >= max_n:
        raise HTTPException(status_code=429, detail=msg)
    bucket[ip].append(now)

def _clean_text(t, max_len):
    """Trims extra whitespace but keeps line breaks (at most two in a row)."""
    lines = [" ".join(l.split()) for l in (t or "").splitlines()]
    out = "\n".join(lines).strip()
    while "\n\n\n" in out:
        out = out.replace("\n\n\n", "\n\n")
    return out[:max_len].strip()

def _looks_like_spam(t):
    import re
    return bool(re.search(r"https?://|www\.|\.com\b|\.co\.il\b|t\.me/", t or "", re.I))

def _short_name(name):
    """First name + last-name initial ("שירה כ."), so it looks real while protecting privacy."""
    parts = (name or "").split()
    if not parts:
        return "לקוח/ה"
    return f"{parts[0]} {parts[-1][0]}." if len(parts) > 1 else parts[0]

def _replies_for(cur, review_ids):
    if not review_ids:
        return {}
    cur.execute("""SELECT rr.id, rr.review_id, rr.name, rr.text, rr.is_store, rr.created_at,
                          EXISTS (SELECT 1 FROM orders o WHERE o.user_id = rr.user_id AND o.status = 'picked_up'),
                          u.avatar_url
                   FROM review_replies rr LEFT JOIN users u ON u.id = rr.user_id
                   WHERE rr.review_id = ANY(%s) ORDER BY rr.id;""", (review_ids,))
    out = defaultdict(list)
    for r in cur.fetchall():
        out[r[1]].append({"id": r[0], "name": "Bake & Party" if r[4] else _short_name(r[2]), "text": r[3], "is_store": bool(r[4]),
                          "verified": bool(r[6]), "avatar": None if r[4] else r[7],
                          "created_at": _il(r[5]).strftime("%d/%m/%Y") if r[5] else ""})
    return out

_REVIEW_SELECT = """SELECT r.id, r.name, r.rating, r.text, r.status, r.created_at, r.photo_url, r.user_id, u.created_at, u.email,
           EXISTS (SELECT 1 FROM orders o WHERE o.user_id = r.user_id AND o.status = 'picked_up'),
           (SELECT COUNT(*) FROM reviews r2 WHERE r.user_id IS NOT NULL AND r2.user_id = r.user_id AND r2.status = 'approved'),
           u.avatar_url, u.google_sub IS NOT NULL
    FROM reviews r LEFT JOIN users u ON u.id = r.user_id"""

def _review_dict(r, replies, admin=False):
    d = {"id": r[0], "name": _short_name(r[1]), "rating": r[2], "text": r[3] or "", "status": r[4],
         "created_at": _il(r[5]).strftime("%d/%m/%Y") if r[5] else "", "photo": r[6],
         "has_account": bool(r[7]), "verified": bool(r[10]), "user_reviews": int(r[11] or 0),
         "member_since": r[8].strftime("%m/%Y") if r[8] else None, "replies": replies.get(r[0], []),
         "avatar": r[12], "google": bool(r[13])}
    if admin:
        d.update({"full_name": r[1], "email": r[9] or ""})
    return d

@app.get("/api/reviews")
def list_reviews(limit: int = 10, offset: int = 0):
    limit = max(1, min(limit, 30)); offset = max(0, offset)
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT COUNT(*), COALESCE(AVG(rating), 0) FROM reviews WHERE status = 'approved';")
    count, avg = cur.fetchone()
    cur.execute("SELECT rating, COUNT(*) FROM reviews WHERE status = 'approved' GROUP BY rating;")
    dist = {int(r[0]): r[1] for r in cur.fetchall()}
    cur.execute(_REVIEW_SELECT + " WHERE r.status = 'approved' ORDER BY r.id DESC LIMIT %s OFFSET %s;", (limit, offset))
    rows = cur.fetchall()
    replies = _replies_for(cur, [r[0] for r in rows])
    cur.close(); conn.close()
    return {"count": count, "average": round(float(avg), 1), "distribution": {str(k): dist.get(k, 0) for k in range(6)},
            "items": [_review_dict(r, replies) for r in rows]}

REVIEW_PHOTO_MAX = 6 * 1024 * 1024
REVIEW_PHOTO_ATTEMPTS = defaultdict(list)

def _image_kind(data):
    """Checks by the file's content (not just its name) that it really is an image."""
    if data[:3] == b"\xff\xd8\xff": return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n": return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP": return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"): return "gif"
    return None

@app.post("/api/reviews/photo")
async def upload_review_photo(file: UploadFile = File(...), sess: dict = Depends(require_auth)):
    """Optional photo for a review. Signed-in users only; shown only once the review is approved."""
    _simple_rate_limit(REVIEW_PHOTO_ATTEMPTS, str(sess["user_id"]), 10, 3600, "הועלו הרבה תמונות. אפשר לנסות שוב מאוחר יותר.")
    data = await file.read(REVIEW_PHOTO_MAX + 1)
    if len(data) > REVIEW_PHOTO_MAX:
        raise HTTPException(status_code=400, detail="התמונה גדולה מדי (עד 6MB)")
    kind = _image_kind(data)
    if not kind:
        raise HTTPException(status_code=400, detail="אפשר להעלות רק תמונה (jpg, png, webp)")
    name = f"rv_{uuid.uuid4().hex}.{kind}"
    with open(os.path.join(IMAGES_DIR, name), "wb") as f:
        f.write(data)
    return {"url": f"/images/{name}"}

class ReviewBody(BaseModel):
    rating: int
    text: Optional[str] = None
    photo_url: Optional[str] = None
    name: Optional[str] = None         # Not used: the name comes from the account
    website: Optional[str] = None      # Honeypot for bots: a hidden field that people never fill in

@app.post("/api/reviews")
def create_review(body: ReviewBody, request: Request, authorization: str = Header(None)):
    """Reviews only from a registered account: the name comes from the profile, so reviews are genuine."""
    if body.website:
        return {"ok": True, "pending": True}
    sess = _session_from_header(authorization)
    if not sess:
        raise HTTPException(status_code=401, detail="כדי לכתוב ביקורת צריך להתחבר (או להירשם בחינם)")
    text = _clean_text(body.text, 1500)
    if body.rating < 0 or body.rating > 5:
        raise HTTPException(status_code=400, detail="הדירוג צריך להיות בין 0 ל-5 כוכבים")
    if _looks_like_spam(text):
        raise HTTPException(status_code=400, detail="אי אפשר לכלול קישורים בביקורת")
    photo = (body.photo_url or "").strip() or None
    if photo and not (photo.startswith("/images/rv_") and "/" not in photo[len("/images/"):]):
        raise HTTPException(status_code=400, detail="תמונה לא תקינה")
    ip = request.client.host if request.client else "unknown"
    _simple_rate_limit(REVIEW_ATTEMPTS, ip, 3, 3600, "כבר נשלחו כמה ביקורות מהמכשיר הזה. אפשר לנסות שוב מאוחר יותר.")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM reviews WHERE user_id = %s AND status <> 'rejected' AND created_at > NOW() - INTERVAL '30 days';", (sess["user_id"],))
    if cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=409, detail="כבר כתבת לנו ביקורת לאחרונה. תודה רבה! 💗")
    cur.execute("SELECT name, email FROM users WHERE id = %s;", (sess["user_id"],))
    uname, uemail = cur.fetchone()
    name = (uname or "").strip() or (uemail or "").split("@")[0] or "לקוח/ה"
    cur.execute("INSERT INTO reviews (user_id, name, rating, text, photo_url) VALUES (%s,%s,%s,%s,%s) RETURNING id;",
                (sess["user_id"], name[:80], body.rating, text or None, photo))
    rid = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    threading.Thread(target=push_to_admins, args=("⭐ ביקורת חדשה ממתינה לאישור", f"{_short_name(name)}: {body.rating} כוכבים", "/admin.html"), daemon=True).start()
    return {"ok": True, "pending": True, "id": rid}

class ReplyBody(BaseModel):
    text: str
    name: Optional[str] = None         # Not used: the name comes from the account
    website: Optional[str] = None

@app.post("/api/reviews/{review_id}/replies")
def create_reply(review_id: int, body: ReplyBody, request: Request, authorization: str = Header(None)):
    if body.website:
        return {"ok": True}
    sess = _session_from_header(authorization)
    if not sess:
        raise HTTPException(status_code=401, detail="כדי להגיב צריך להתחבר (או להירשם בחינם)")
    text = _clean_text(body.text, 800)
    if not text:
        raise HTTPException(status_code=400, detail="צריך לכתוב תגובה")
    if _looks_like_spam(text):
        raise HTTPException(status_code=400, detail="אי אפשר לכלול קישורים בתגובה")
    ip = request.client.host if request.client else "unknown"
    _simple_rate_limit(REPLY_ATTEMPTS, ip, 6, 3600, "נשלחו הרבה תגובות מהמכשיר הזה. אפשר לנסות שוב מאוחר יותר.")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM reviews WHERE id = %s AND status = 'approved';", (review_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="הביקורת לא נמצאה")
    is_store = sess["role"] in STAFF_ROLES
    cur.execute("SELECT name, email FROM users WHERE id = %s;", (sess["user_id"],))
    uname, uemail = cur.fetchone()
    name = "Bake & Party" if is_store else ((uname or "").strip() or (uemail or "").split("@")[0] or "לקוח/ה")
    cur.execute("INSERT INTO review_replies (review_id, user_id, name, text, is_store) VALUES (%s,%s,%s,%s,%s) RETURNING id;",
                (review_id, sess["user_id"], name[:80], text, is_store))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

@app.get("/api/admin/reviews")
def admin_reviews(status: str = "pending", sess: dict = Depends(require_admin)):
    if status not in ("pending", "approved", "rejected"):
        raise HTTPException(status_code=400, detail="סטטוס לא תקין")
    conn = get_conn(); cur = conn.cursor()
    cur.execute(_REVIEW_SELECT + " WHERE r.status = %s ORDER BY r.id DESC LIMIT 200;", (status,))
    rows = cur.fetchall()
    replies = _replies_for(cur, [r[0] for r in rows])
    cur.execute("SELECT status, COUNT(*) FROM reviews GROUP BY status;")
    counts = dict(cur.fetchall())
    cur.close(); conn.close()
    return {"counts": {k: counts.get(k, 0) for k in ("pending", "approved", "rejected")}, "items": [_review_dict(r, replies, admin=True) for r in rows]}

class ReviewStatusBody(BaseModel):
    status: str

@app.patch("/api/admin/reviews/{review_id}")
def admin_review_status(review_id: int, body: ReviewStatusBody, sess: dict = Depends(require_admin)):
    if body.status not in ("pending", "approved", "rejected"):
        raise HTTPException(status_code=400, detail="סטטוס לא תקין")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE reviews SET status = %s, reviewed_at = NOW(), reviewed_by = %s WHERE id = %s RETURNING id;",
                (body.status, sess["user_id"], review_id))
    ok = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not ok:
        raise HTTPException(status_code=404, detail="הביקורת לא נמצאה")
    _audit(sess, "review_status", "review", review_id, {"status": body.status})
    return {"ok": True}

@app.delete("/api/admin/reviews/{review_id}")
def admin_delete_review(review_id: int, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM reviews WHERE id = %s RETURNING name;", (review_id,))
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="הביקורת לא נמצאה")
    _audit(sess, "review_delete", "review", review_id, {"name": r[0]})
    return {"ok": True}

@app.delete("/api/admin/review-replies/{reply_id}")
def admin_delete_reply(reply_id: int, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM review_replies WHERE id = %s RETURNING review_id;", (reply_id,))
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="התגובה לא נמצאה")
    _audit(sess, "review_reply_delete", "review", r[0], {"reply_id": reply_id})
    return {"ok": True}


# --- PWA files: installable app + notifications ---
@app.get("/sw.js")
def serve_sw():
    return FileResponse(os.path.join(STATIC_DIR, "sw.js"), media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

@app.get("/manifest.webmanifest")
def serve_manifest():
    return FileResponse(os.path.join(STATIC_DIR, "manifest.webmanifest"), media_type="application/manifest+json")

@app.get("/manifest-staff.webmanifest")
def serve_manifest_staff():
    return FileResponse(os.path.join(STATIC_DIR, "manifest-staff.webmanifest"), media_type="application/manifest+json")

@app.get("/icon-192.png")
def serve_icon192():
    return FileResponse(os.path.join(STATIC_DIR, "icon-192.png"), media_type="image/png")

@app.get("/icon-512.png")
def serve_icon512():
    return FileResponse(os.path.join(STATIC_DIR, "icon-512.png"), media_type="image/png")

# --- Import products from a Wolt Excel export (preview, then apply) ---
# Never deletes anything: only adds new products and categories. An existing product (matched by name) is left as is.
_WOLT_PSEUDO_CATS = {"חדש בחנות", "חדש_בחנות", "מוצרים מובילים", "מוצרים_מובילים",
                     "חדש בחנות ומוצרים מובילים", "חדש_בחנות_ומוצרים_מובילים"}

def _wolt_price(raw, divide: bool, rounding: str):
    import math
    v = float(raw)
    if divide:
        v = v / 1.3
    v = round(v, 2)
    if rounding == "nine":      # Round up to the next x.9 (10.52 -> 10.9)
        v = max(0, math.ceil(round(v - 0.9, 2))) + 0.9
    elif rounding == "tenth":   # Round up to the next 10 agorot
        v = math.ceil(round(v * 10, 6)) / 10
    return round(v, 2)

def _norm_name(n):
    return " ".join(str(n).split()).strip().lower()

@app.post("/api/admin/import-wolt")
async def admin_import_wolt(
    file: UploadFile = File(...),
    mode: str = "preview",
    divide: bool = True,
    rounding: str = "nine",
    update_prices: bool = False,
    as_new: bool = False,
    sess: dict = Depends(require_admin),
):
    import pandas as pd, io
    if mode not in ("preview", "apply") or rounding not in ("nine", "tenth", "none"):
        raise HTTPException(status_code=400, detail="פרמטר לא תקין")
    raw = await file.read()
    if len(raw) > 15 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="הקובץ גדול מדי")
    try:
        df_cat = pd.read_excel(io.BytesIO(raw), sheet_name="categories")
        df_off = pd.read_excel(io.BytesIO(raw), sheet_name="offers")
        for col in ("name", "subcategories"):
            assert col in df_cat.columns
        for col in ("name", "price", "category_id"):
            assert col in df_off.columns
    except Exception:
        raise HTTPException(status_code=400, detail="זה לא נראה כמו קובץ הייצוא של וולט (חסרים הגיליונות categories ו-offers).")

    conn = get_conn(); cur = conn.cursor()
    try:
        # ---------- Categories ----------
        # Newer Wolt exports have no id column in the categories sheet, so categories are matched by name:
        # each id's name comes from the sheet (when it has ids) or from the products' category_id column ("name::id").
        sheet_names = [str(n).strip() for n in df_cat["name"] if pd.notna(n)]
        id_to_name = {}
        if "id" in df_cat.columns:
            for _, r in df_cat.iterrows():
                if pd.notna(r["id"]):
                    id_to_name[str(r["id"]).strip()] = str(r["name"]).strip()
        for v in df_off["category_id"].dropna():
            for part in str(v).split(","):
                nm, _, wid = part.strip().rpartition("::")
                wid = wid.strip()
                if wid and wid not in id_to_name:
                    nm = nm.strip().replace("_", " ")
                    id_to_name[wid] = nm
        parent_of, order_in = {}, {}
        for _, r in df_cat.iterrows():
            if pd.notna(r["subcategories"]):
                for i, sub in enumerate(str(r["subcategories"]).split(",")):
                    child = id_to_name.get(sub.strip())
                    if child and child != str(r["name"]).strip():
                        parent_of[child] = str(r["name"]).strip(); order_in[child] = i
        pseudo_names = {n for n in set(sheet_names) | set(id_to_name.values()) if n.replace("_", " ") in {x.replace("_", " ") for x in _WOLT_PSEUDO_CATS}}
        node_names = [n for n in dict.fromkeys(sheet_names + list(id_to_name.values())) if n not in pseudo_names]
        wid_by_name = {}
        for wid, nm in id_to_name.items():
            wid_by_name.setdefault(nm, wid)

        name_to_db, cats_created, cats_matched = {}, 0, 0
        remaining = list(node_names)
        guard = 0
        while remaining and guard < 20:
            guard += 1
            still = []
            for nm in remaining:
                pn = parent_of.get(nm)
                if pn in pseudo_names:
                    pn = None
                if pn is not None and pn not in name_to_db:
                    if pn in node_names:
                        still.append(nm); continue
                    pn = None
                parent_db = name_to_db.get(pn) if pn else None
                wid = wid_by_name.get(nm)
                row = None
                if wid:
                    cur.execute("SELECT id FROM Categories WHERE wolt_id = %s;", (wid,))
                    row = cur.fetchone()
                if not row:
                    cur.execute("SELECT id, wolt_id FROM Categories WHERE lower(trim(name)) = lower(%s) "
                                "AND parent_id IS NOT DISTINCT FROM %s LIMIT 1;", (nm, parent_db))
                    row = cur.fetchone()
                    if row and row[1] is None and wid:
                        cur.execute("UPDATE Categories SET wolt_id = %s WHERE id = %s AND NOT EXISTS (SELECT 1 FROM Categories WHERE wolt_id = %s);", (wid, row[0], wid))
                if row:
                    name_to_db[nm] = row[0]; cats_matched += 1
                else:
                    cur.execute("INSERT INTO Categories (wolt_id, name, parent_id, sort_order) VALUES (%s,%s,%s,%s) RETURNING id;",
                                (wid, nm, parent_db, order_in.get(nm, 999)))
                    name_to_db[nm] = cur.fetchone()[0]; cats_created += 1
            remaining = still

        # ---------- Products: merge duplicates (same name and price) ----------
        merged = {}
        for _, r in df_off.iterrows():
            if pd.isna(r["name"]) or pd.isna(r["price"]):
                continue
            nm = " ".join(str(r["name"]).split())
            key = (_norm_name(nm), round(float(r["price"]), 2))
            ids = []
            for c in ([] if pd.isna(r["category_id"]) else str(r["category_id"]).split(",")):
                wid = c.strip().split("::")[-1].strip()
                cname = id_to_name.get(wid)
                if cname and cname in name_to_db and name_to_db[cname] not in ids:
                    ids.append(name_to_db[cname])
            m = merged.get(key)
            if not m:
                def num(col):
                    return int(r[col]) if col in r.index and pd.notna(r[col]) else None
                img = str(r["images"]).split(",")[0].strip() if "images" in r.index and pd.notna(r["images"]) else None
                merged[key] = {
                    "name": nm, "wolt_price": float(r["price"]), "cats": ids,
                    "stock": 0 if _wolt_forced_out(r.get("inventory_mode")) else 100,
                    "weight": num("weight_in_grams"), "units": num("number_of_units"),
                    "image": img or None,
                    "notes": str(r["description"]) if "description" in r.index and pd.notna(r["description"]) else None,
                }
            else:
                for c in ids:
                    if c not in m["cats"]:
                        m["cats"].append(c)

        cur.execute("SELECT id, name FROM Products;")
        existing = {}
        for pid, pn in cur.fetchall():
            existing.setdefault(_norm_name(pn), pid)

        cur.execute("SELECT COUNT(*) FROM Products;")
        site_was_empty = cur.fetchone()[0] == 0
        if site_was_empty:
            as_new = False        # First import into an empty site: not "new in store" and no announcement
        added = skipped = updated = uncategorized = multi = 0
        samples = []
        for (nk, _), m in merged.items():
            price = _wolt_price(m["wolt_price"], divide, rounding)
            if nk in existing:   # existing = what the site had before this import
                skipped += 1
                if update_prices:
                    cur.execute("UPDATE Products SET price = %s WHERE id = %s;", (price, existing[nk])); updated += 1
                continue
            primary = m["cats"][0] if m["cats"] else None
            cur.execute(
                "INSERT INTO Products (name, category_id, price, stock_quantity, weight_grams, units_per_package, image_url, notes, created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s, (NOW() - %s::interval)::timestamp) RETURNING id;",
                (m["name"], primary, price, m["stock"], m["weight"], m["units"], m["image"], m["notes"],
                 "0 days" if as_new else "400 days"))
            new_id = cur.fetchone()[0]
            for cid in m["cats"]:
                cur.execute("INSERT INTO product_categories (product_id, category_id) VALUES (%s,%s) ON CONFLICT DO NOTHING;", (new_id, cid))
            added += 1
            uncategorized += 0 if m["cats"] else 1
            multi += 1 if len(m["cats"]) > 1 else 0
            if len(samples) < 12:
                samples.append({"name": m["name"], "wolt_price": m["wolt_price"], "price": price, "categories": len(m["cats"])})

        if mode == "apply":
            conn.commit()
        else:
            conn.rollback()
    except HTTPException:
        conn.rollback(); raise
    except Exception as e:
        conn.rollback()
        print(f"[IMPORT-WOLT] failed: {e}")
        raise HTTPException(status_code=500, detail="הייבוא נכשל ולא שונה כלום באתר.")
    finally:
        cur.close(); conn.close()
    result = {"mode": mode, "products_in_file": len(merged), "added": added, "skipped_existing": skipped,
              "prices_updated": updated, "categories_created": cats_created, "categories_matched": cats_matched,
              "uncategorized": uncategorized, "multi_category": multi, "samples": samples, "announced_as_new": bool(as_new)}
    if mode == "apply":
        _audit(sess, "wolt_import", "products", None, {k: v for k, v in result.items() if k != "samples"})
    return result


# --- SEO: crawlable product and category pages, sitemap and store information ---
# All database text goes through html.escape, and JSON-LD is built with json.dumps, so a name with quotes
# (e.g. 22*17 cm written with a Hebrew gershayim) can't break the page or the structured data.
from fastapi.responses import Response
import html as _html

SITE_NAME = "Bake & Party"
SITE_FULL_NAME = "Bake & Party - אפייה ומסיבות | ממלכת הגלידות מבית פינוקים"
WOLT_URL = "https://wolt.com/he/isr/petah-tikva/venue/pinookim-givat-shmuel"
GOOGLE_SITE_VERIFICATION = os.environ.get("GOOGLE_SITE_VERIFICATION", "").strip()
_DAY_SCHEMA = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]

def _e(t):
    return _html.escape(str(t if t is not None else ""), quote=True)

def _abs_url(path_or_url):
    if not path_or_url:
        return f"{SITE_URL}/logo-web.jpg"
    if path_or_url.startswith("http"):
        return path_or_url
    return SITE_URL + (path_or_url if path_or_url.startswith("/") else "/" + path_or_url)

def _ld(obj):
    # "</" inside JSON-LD would close the script tag, so escape it
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")

def _store_schema():
    """Physical store information in a format Google understands (LocalBusiness): address, phone and hours."""
    c = _get_contact()
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT day_of_week, is_closed, opening_time, closing_time FROM weekly_hours ORDER BY day_of_week;")
    hours = [{"@type": "OpeningHoursSpecification", "dayOfWeek": _DAY_SCHEMA[d], "opens": op, "closes": cl}
             for d, closed, op, cl in cur.fetchall() if not closed]
    cur.close(); conn.close()
    street, _, city = c["address"].partition(",")
    phone = c["phone"]
    intl = "+972-" + phone.lstrip("0") if phone.startswith("0") else phone
    return {
        "@context": "https://schema.org",
        "@type": "Store",
        "@id": f"{SITE_URL}/#store",
        "name": SITE_NAME,
        "alternateName": ["ממלכת הגלידות מבית פינוקים", "פינוקים גבעת שמואל", "Bake and Party"],
        "description": "חנות אפייה ומסיבות בגבעת שמואל: חומרי גלם לאפייה, אביזרי אפייה, קישוטים לעוגות, בלונים ומוצרים למסיבות.",
        "url": SITE_URL + "/",
        "logo": f"{SITE_URL}/logo-web.jpg",
        "image": f"{SITE_URL}/logo-web.jpg",
        "telephone": intl,
        "email": c["email"],
        "address": {"@type": "PostalAddress", "streetAddress": street.strip(),
                    "addressLocality": (city.strip() or "גבעת שמואל"), "addressCountry": "IL"},
        "areaServed": ["גבעת שמואל", "פתח תקווה", "בני ברק", "רמת גן", "קריית אונו"],
        "openingHoursSpecification": hours,
        "sameAs": [WOLT_URL] + [u for u in _get_links().values() if u],
        "priceRange": "₪",
    }

def _seo_page(title, description, canonical, body, ld_list=(), og_image=None):
    verify = f'<meta name="google-site-verification" content="{_e(GOOGLE_SITE_VERIFICATION)}">' if GOOGLE_SITE_VERIFICATION else ""
    lds = "".join(f'<script type="application/ld+json">{_ld(x)}</script>' for x in ld_list)
    return f"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{_e(title)}</title>
<meta name="description" content="{_e(description)}">
<link rel="canonical" href="{_e(canonical)}">
<meta property="og:site_name" content="{SITE_NAME}">
<meta property="og:title" content="{_e(title)}">
<meta property="og:description" content="{_e(description)}">
<meta property="og:image" content="{_e(og_image or SITE_URL + '/logo-web.jpg')}">
<meta property="og:url" content="{_e(canonical)}">
<meta property="og:locale" content="he_IL">
<meta name="theme-color" content="#E05276">
<link rel="icon" href="/icon-192.png">
{verify}
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Rubik:wght@400;500;700&display=swap" rel="stylesheet">
{lds}
<style>
:root {{ --ink:#2B1C21; --muted:#7A6369; --line:#F1E3E7; --bg:#FFFAF7; --brand:#E05276; --brand-soft:#FFE4EC; --ok:#2E8B57; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; font-family:'Rubik',system-ui,sans-serif; background:var(--bg); color:var(--ink); }}
a {{ color:inherit; }}
.top {{ background:#fff; border-bottom:1px solid var(--line); position:sticky; top:0; z-index:5; }}
.top-in {{ max-width:1100px; margin:auto; padding:10px 16px; display:flex; align-items:center; gap:12px; justify-content:space-between; }}
.brand {{ display:flex; align-items:center; gap:10px; text-decoration:none; font-weight:700; color:var(--brand); font-size:1.15em; }}
.brand img {{ width:42px; height:42px; border-radius:12px; object-fit:cover; }}
.pill {{ display:inline-block; background:var(--brand); color:#fff; text-decoration:none; padding:10px 18px; border-radius:999px; font-weight:700; }}
.pill.ghost {{ background:#fff; color:var(--brand); border:2px solid var(--brand-soft); }}
.wrap {{ max-width:1100px; margin:auto; padding:18px 16px 40px; }}
.crumbs {{ font-size:.9em; color:var(--muted); margin-bottom:14px; }}
.crumbs a {{ text-decoration:none; color:var(--brand); }}
.prod {{ display:grid; grid-template-columns:1fr 1fr; gap:28px; background:#fff; border-radius:24px; padding:24px; border:1px solid var(--line); }}
.prod img {{ width:100%; max-height:380px; object-fit:contain; background:#fff; border-radius:16px; }}
h1 {{ margin:0 0 8px; font-size:1.6em; line-height:1.3; }}
.price {{ font-size:1.8em; font-weight:700; color:var(--brand); margin:10px 0; }}
.stock {{ display:inline-block; padding:4px 12px; border-radius:999px; font-size:.9em; font-weight:500; background:#E7F5EC; color:var(--ok); }}
.stock.out {{ background:#F1F1F1; color:#888; }}
.desc {{ line-height:1.7; color:#4a3a3f; }}
.actions {{ display:flex; gap:10px; flex-wrap:wrap; margin-top:18px; }}
h2 {{ font-size:1.25em; margin:30px 0 12px; }}
.grid {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(160px,1fr)); gap:12px; }}
.card {{ background:#fff; border:1px solid var(--line); border-radius:18px; padding:10px; text-decoration:none; display:flex; flex-direction:column; gap:6px; }}
.card img {{ width:100%; aspect-ratio:1; object-fit:contain; border-radius:12px; background:#fff; }}
.card b {{ font-weight:500; font-size:.92em; line-height:1.35; }}
.card span {{ color:var(--brand); font-weight:700; }}
.chips {{ display:flex; flex-wrap:wrap; gap:8px; }}
.chips a {{ background:#fff; border:1px solid var(--line); border-radius:999px; padding:8px 14px; text-decoration:none; }}
.foot {{ text-align:center; color:var(--muted); font-size:.88em; padding:24px 16px; border-top:1px solid var(--line); }}
@media (max-width:700px) {{ .prod {{ grid-template-columns:1fr; padding:16px; }} h1 {{ font-size:1.3em; }} .grid {{ grid-template-columns:repeat(2,1fr); }} }}
</style>
</head>
<body>
<header class="top"><div class="top-in">
<a class="brand" href="/"><img src="/icon-192.png" alt="Bake & Party">Bake &amp; Party</a>
<a class="pill" href="/">לכל המוצרים</a>
</div></header>
<main class="wrap">{body}</main>
<footer class="foot">{_e(SITE_NAME)} · אפייה ומסיבות · {_e(_get_contact()["address"])} · {_e(_get_contact()["phone"])}</footer>
</body>
</html>"""

def _card_html(pid, name, price, image):
    return (f'<a class="card" href="/product/{pid}"><img loading="lazy" src="{_e(_abs_url(image) if image else "/icon-192.png")}" alt="{_e(name)}">'
            f'<b>{_e(name)}</b><span>₪{float(price):.2f}</span></a>')

def _category_chain(cur, cat_id):
    chain = []
    while cat_id:
        cur.execute("SELECT id, name, parent_id FROM Categories WHERE id = %s;", (cat_id,))
        r = cur.fetchone()
        if not r:
            break
        chain.insert(0, (r[0], r[1])); cat_id = r[2]
    return chain

# --- Return policy (exchange only) ---
# The shop's policy: exchange only (no refund or credit), within RETURN_DAYS days, with the receipt,
# for items priced RETURN_MIN_PRICE or more. Food, drinks and frozen/refrigerated items are never returned.
RETURN_DAYS = 3
RETURN_MIN_PRICE = 50
# A product is food if any of its categories (or their parents) has one of these words in its name.
# Matching by name keeps working even if category ids differ between databases.
_FOOD_CATEGORY_WORDS = ("גליד", "קפוא", "שלגונ", "ארטיק", "שוקולד", "חטיפ", "ממתק", "סוכרי", "מסטיק",
                        "וופל", "מרשמלו", "חמצוצ", "חומרי גלם", "שתי", "פחיות", "מאכל", "ממרח", "סירופ")

def _product_is_food(cur, product_id, main_cat_id):
    cur.execute("SELECT category_id FROM product_categories WHERE product_id = %s;", (product_id,))
    names = []
    for cid in {main_cat_id, *[r[0] for r in cur.fetchall()]} - {None}:
        names += [n for _, n in _category_chain(cur, cid)]
    return any(w in n for n in names for w in _FOOD_CATEGORY_WORDS)

def _product_returnable(is_food, price):
    return not is_food and price >= RETURN_MIN_PRICE

def _return_policy_ld(returnable):
    """schema.org MerchantReturnPolicy for one product (what Google's merchant listings ask for)."""
    pol = {"@type": "MerchantReturnPolicy", "applicableCountry": "IL", "merchantReturnLink": f"{SITE_URL}/returns"}
    if not returnable:
        pol["returnPolicyCategory"] = "https://schema.org/MerchantReturnNotPermitted"
        return pol
    pol.update({"returnPolicyCategory": "https://schema.org/MerchantReturnFiniteReturnWindow",
                "merchantReturnDays": RETURN_DAYS, "returnMethod": "https://schema.org/ReturnInStore",
                "returnFees": "https://schema.org/FreeReturn", "refundType": "https://schema.org/ExchangeRefund"})
    return pol

def _breadcrumb_ld(items):
    return {"@context": "https://schema.org", "@type": "BreadcrumbList",
            "itemListElement": [{"@type": "ListItem", "position": i + 1, "name": n, "item": u} for i, (n, u) in enumerate(items)]}

@app.get("/sitemap.xml")
def sitemap():
    """Sitemap: home page, every category and every product, so Google knows which pages exist."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id FROM Categories ORDER BY id;")
    cats = [r[0] for r in cur.fetchall()]
    cur.execute("SELECT id FROM Products WHERE category_id IS NOT NULL AND NOT hidden ORDER BY id;")
    prods = [r[0] for r in cur.fetchall()]
    cur.close(); conn.close()
    urls = [f"  <url><loc>{SITE_URL}/</loc><changefreq>daily</changefreq><priority>1.0</priority></url>"]
    urls.append(f"  <url><loc>{SITE_URL}/links</loc><changefreq>monthly</changefreq><priority>0.5</priority></url>")
    urls.append(f"  <url><loc>{SITE_URL}/guide/sugar-sheet</loc><changefreq>yearly</changefreq><priority>0.5</priority></url>")
    urls.append(f"  <url><loc>{SITE_URL}/privacy</loc><changefreq>yearly</changefreq><priority>0.2</priority></url>")
    urls.append(f"  <url><loc>{SITE_URL}/returns</loc><changefreq>yearly</changefreq><priority>0.2</priority></url>")
    urls += [f"  <url><loc>{SITE_URL}/category/{c}</loc><changefreq>weekly</changefreq><priority>0.8</priority></url>" for c in cats]
    urls += [f"  <url><loc>{SITE_URL}/product/{p}</loc><changefreq>weekly</changefreq><priority>0.6</priority></url>" for p in prods]
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + "\n".join(urls) + "\n</urlset>"
    return Response(content=xml, media_type="application/xml")

@app.get("/product/{product_id}")
def product_seo_page(product_id: int):
    """Crawlable product page: title, description, price, stock and structured data (schema.org)."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT p.id, p.name, p.price, p.stock_quantity, p.category_id, p.image_url, p.notes, "
                "p.weight_grams, p.units_per_package, p.image_credit, p.size_unit FROM Products p WHERE p.id = %s;", (product_id,))
    p = cur.fetchone()
    if not p:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="מוצר לא נמצא")
    pid, name, price, stock, cat_id, image, notes, weight, units, image_credit, size_unit = p
    is_ml = size_unit == "ml"
    price = float(price); in_stock = (stock or 0) > 0
    chain = _category_chain(cur, cat_id)
    related = []
    if cat_id:
        cur.execute("SELECT id, name, price, image_url FROM Products WHERE category_id = %s AND id <> %s "
                    "ORDER BY (stock_quantity > 0) DESC, id LIMIT 12;", (cat_id, pid))
        related = cur.fetchall()
    returnable = _product_returnable(_product_is_food(cur, pid, cat_id), price)
    cur.close(); conn.close()

    cat_name = chain[-1][1] if chain else ""
    canonical = f"{SITE_URL}/product/{pid}"
    img_abs = _abs_url(image)
    desc_text = (notes or "").strip()
    meta_desc = (desc_text[:140] + " | " if desc_text else "") + f"{name} ב-₪{price:.2f}" + \
                (f" | {cat_name}" if cat_name else "") + " | Bake & Party, חנות אפייה ומסיבות בגבעת שמואל"
    # Google wants a real description. Most products have no written one, so build a useful sentence
    # from what we know (category, weight, pack size, pickup) instead of repeating the name.
    facts = [(f"נפח {weight} מ\"ל" if is_ml else f"משקל {weight} גרם") if weight else "", f"{units} יחידות באריזה" if units else ""]
    auto_desc = (f"{name}" + (f" ({', '.join(f for f in facts if f)})" if any(facts) else "") +
                 (f", מקטגוריית {cat_name}" if cat_name else "") +
                 f". נמכר ב-{SITE_NAME}, חנות אפייה ומסיבות בגבעת שמואל. הזמנה באתר ואיסוף עצמי מהחנות.")
    product_ld = {
        "@context": "https://schema.org", "@type": "Product", "name": name, "image": [img_abs],
        "description": desc_text if len(desc_text) >= 40 else (f"{auto_desc} {desc_text}." if desc_text else auto_desc),
        "sku": str(pid),
        "category": " > ".join(n for _, n in chain) or None,
        "offers": {"@type": "Offer", "url": canonical, "price": f"{price:.2f}", "priceCurrency": "ILS",
                   "availability": "https://schema.org/InStock" if in_stock else "https://schema.org/OutOfStock",
                   "itemCondition": "https://schema.org/NewCondition",
                   "hasMerchantReturnPolicy": _return_policy_ld(returnable),
                   "seller": {"@id": f"{SITE_URL}/#store", "@type": "Store", "name": SITE_NAME}},
    }
    crumbs = [("דף הבית", SITE_URL + "/")] + [(n, f"{SITE_URL}/category/{cid}") for cid, n in chain] + [(name, canonical)]
    crumb_html = " › ".join([f'<a href="/">דף הבית</a>'] + [f'<a href="/category/{cid}">{_e(n)}</a>' for cid, n in chain] + [_e(name)])
    meta = []
    if weight: meta.append(f"נפח: {weight} מ\"ל" if is_ml else f"משקל: {weight} גרם")
    if units: meta.append(f"יחידות באריזה: {units}")
    wa = _get_contact()["whatsapp"]
    wa_text = f"שלום, אשמח להזמין: {name}"
    body = f"""
<nav class="crumbs">{crumb_html}</nav>
<article class="prod">
  <img src="{_e(img_abs)}" alt="{_e(name)}">
  <div>
    <h1>{_e(name)}</h1>
    {f'<div style="color:var(--muted)">{_e(cat_name)}</div>' if cat_name else ''}
    <div class="price">₪{price:.2f}</div>
    <span class="stock{'' if in_stock else ' out'}">{'במלאי בחנות' if in_stock else 'אזל מהמלאי'}</span>
    {f'<p class="desc">{_e(desc_text)}</p>' if desc_text else ''}
    {f'<p class="desc">{_e(" · ".join(meta))}</p>' if meta else ''}
    {f'<p class="desc" style="font-size:.75em">{_e(image_credit)}</p>' if image_credit else ''}
    <p class="desc" style="font-size:.9em"><a href="/returns">{'🔄 ניתן להחלפה בחנות תוך ' + str(RETURN_DAYS) + ' ימים, עם קבלה' if returnable else 'מוצר זה אינו ניתן להחזרה או להחלפה'}</a></p>
    <div class="actions">
      {f'<a class="pill" href="/#p={pid}&amp;buy=1">🛒 הוספה לעגלה</a><a class="pill ghost" href="/#p={pid}">לצפייה בחנות האונליין</a>' if in_stock else f'<a class="pill" href="/#p={pid}">לצפייה בחנות האונליין</a>'}
      <a class="pill ghost" href="https://wa.me/{_e(wa)}?text={_e(_url_quote(wa_text))}" rel="noopener">הזמנה בוואטסאפ</a>
    </div>
  </div>
</article>
{('<h2>עוד ב' + _e(cat_name) + '</h2><div class="grid">' + "".join(_card_html(*r) for r in related) + '</div>') if related else ''}
"""
    html = _seo_page(f"{name} | {SITE_NAME} גבעת שמואל", meta_desc, canonical, body,
                     [product_ld, _breadcrumb_ld(crumbs)], og_image=img_abs)
    return Response(content=html, media_type="text/html")

def _url_quote(t):
    from urllib.parse import quote
    return quote(t)

@app.get("/category/{category_id}")
def category_seo_page(category_id: int):
    """Crawlable category page: every product in the category, linking to each product page."""
    conn = get_conn(); cur = conn.cursor()
    chain = _category_chain(cur, category_id)
    if not chain:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="קטגוריה לא נמצאה")
    cur.execute("SELECT id, name FROM Categories WHERE parent_id = %s ORDER BY sort_order, id;", (category_id,))
    subs = cur.fetchall()
    cur.execute("""
        WITH RECURSIVE subtree AS (
            SELECT id FROM Categories WHERE id = %s
            UNION ALL SELECT c.id FROM Categories c JOIN subtree s ON c.parent_id = s.id)
        SELECT DISTINCT p.id, p.name, p.price, p.image_url, (p.stock_quantity > 0) AS ok
        FROM Products p
        WHERE p.category_id IN (SELECT id FROM subtree)
           OR EXISTS (SELECT 1 FROM product_categories pc WHERE pc.product_id = p.id AND pc.category_id IN (SELECT id FROM subtree))
        ORDER BY ok DESC, p.id LIMIT 300;
    """, (category_id,))
    prods = cur.fetchall()
    cur.close(); conn.close()
    name = chain[-1][1]
    canonical = f"{SITE_URL}/category/{category_id}"
    crumbs = [("דף הבית", SITE_URL + "/")] + [(n, f"{SITE_URL}/category/{cid}") for cid, n in chain]
    crumb_html = " › ".join([f'<a href="/">דף הבית</a>'] + [f'<a href="/category/{cid}">{_e(n)}</a>' for cid, n in chain[:-1]] + [_e(name)])
    sample = ", ".join(r[1] for r in prods[:4])
    meta_desc = f"{name} בגבעת שמואל: {len(prods)} מוצרים" + (f", כמו {sample}" if sample else "") + ". Bake & Party, חנות אפייה ומסיבות."
    list_ld = {"@context": "https://schema.org", "@type": "ItemList", "name": name,
               "itemListElement": [{"@type": "ListItem", "position": i + 1, "url": f"{SITE_URL}/product/{r[0]}", "name": r[1]}
                                   for i, r in enumerate(prods[:100])]}
    body = f"""
<nav class="crumbs">{crumb_html}</nav>
<h1>{_e(name)} <span style="font-weight:400;color:var(--muted);font-size:.65em">ב-Bake &amp; Party גבעת שמואל</span></h1>
{('<div class="chips" style="margin:14px 0">' + "".join(f'<a href="/category/{sid}">{_e(sn)}</a>' for sid, sn in subs) + '</div>') if subs else ''}
<div class="actions" style="margin:10px 0 20px"><a class="pill" href="/#c={category_id}">לקנייה באתר</a></div>
<div class="grid">{"".join(_card_html(r[0], r[1], r[2], r[3]) for r in prods) or '<p>אין כרגע מוצרים בקטגוריה הזו.</p>'}</div>
"""
    html = _seo_page(f"{name} | {SITE_NAME} גבעת שמואל", meta_desc, canonical, body, [list_ld, _breadcrumb_ld(crumbs)])
    return Response(content=html, media_type="text/html")

def _render_index_html():
    """index.html with store information for Google (Store) and the Search Console verification tag if configured."""
    with open(os.path.join(STATIC_DIR, "index.html"), encoding="utf-8") as f:
        page = f.read()
    extra = ""
    try:
        extra += f'<script type="application/ld+json">{_ld(_store_schema())}</script>'
        extra += f'<script type="application/ld+json">{_ld({"@context": "https://schema.org", "@type": "WebSite", "name": SITE_NAME, "url": SITE_URL + "/"})}</script>'
    except Exception as e:
        print(f"[SEO] store schema failed: {e}")
    if GOOGLE_SITE_VERIFICATION:
        extra += f'<meta name="google-site-verification" content="{_e(GOOGLE_SITE_VERIFICATION)}">'
    return page.replace("<!--SEO_HEAD-->", extra, 1)


# ============================================================
#  AI assistant for Bake & Party   (POST /api/ai/chat)
# ============================================================
# Required on the server (Railway):
#   1. A variable named ANTHROPIC_API_KEY with a key from console.anthropic.com
#   2. (optional) AI_MODEL to choose another model. The default is a fast, low-cost model.
#   3. requirements.txt already includes the "anthropic" package.
# Without a key the endpoint doesn't crash: it returns a friendly message pointing to phone/WhatsApp.

AI_MODEL = os.environ.get("AI_MODEL", "claude-haiku-4-5-20251001")
AI_MAX_PRODUCTS = 40          # How many matching products to include in the context
AI_MAX_MSG_CHARS = 1500       # Maximum length of a user message (abuse protection)

# ============================================================
#  Wolt stock check ("what went out of / back in stock"), admins only, in admin.html
# ============================================================
# An earlier version scraped the live Wolt page. It proved unreliable: Wolt loads part of the
# catalog only while scrolling (JavaScript), so plain HTML misses products and caused false
# "out of stock" reports.
#
# This version uses Wolt's own data: the same Excel export used for imports. Wolt marks
# every unavailable product with inventory_mode = forced_out_of_stock, so nothing is guessed.
#
#
# The comparison works both ways:
#   1. In stock here but forced_out_of_stock on Wolt
#      -> probably sold out, suggest marking it here too.
#   2. Out of stock here but available on Wolt
#      -> probably restocked, suggest bringing it back here too.

def _normalize_name_tokens(name):
    """Reduces a product name to meaningful words for comparison (drops numbers, units and punctuation)."""
    import re
    text = re.sub(r"[\d.,%]+\s*(g|kg|ml|l|יח['\"]?|גרם|מ\"ל|מ״ל|ליטר)?", " ", name, flags=re.IGNORECASE)
    text = re.sub(r"[^\u0590-\u05FFA-Za-z\s]", " ", text)
    return {t for t in text.split() if len(t) >= 2}


def _best_name_match(target_tokens, candidates_with_tokens):
    """Finds the best match (Jaccard) among (name, tokens) pairs. Returns (name, similarity) or (None, 0)."""
    best_name, best_sim = None, 0
    for cand_name, cand_tokens in candidates_with_tokens:
        if not cand_tokens or not target_tokens:
            continue
        sim = len(target_tokens & cand_tokens) / len(target_tokens | cand_tokens)
        if sim > best_sim:
            best_name, best_sim = cand_name, sim
    return best_name, best_sim


def compare_stock_with_wolt_file(file_path):
    """Compares a Wolt Excel export ('offers' sheet) with our products.

    "Unavailable on Wolt" means either inventory_mode == 'forced_out_of_stock' or enabled == False
    (a disabled product may not be marked out of stock but still can't be bought there).

    Returns a dict with three lists:
    - to_mark_out_of_stock: in stock here, unavailable on Wolt
    - to_mark_back_in_stock: out of stock here, available on Wolt
    - new_products_not_in_our_site: on Wolt but not in our Products table at all

    Raises ValueError with a clear (Hebrew, user-facing) message for the wrong kind of export:
    only the export with an "offers" sheet and an "inventory_mode" column has stock data.
    """
    import pandas as pd

    try:
        df = pd.read_excel(file_path, sheet_name="offers")
    except ValueError:
        raise ValueError(
            "זה לא קובץ הזמינות הנכון — חסר גיליון בשם 'offers'. "
            "בוולט יש כמה סוגי ייצוא שונים; ודאי שהורדת את הדוח שכולל את נתוני המלאי "
            "(אותו סוג קובץ ששימש בזמנו את import_data.py), לא דוח אחר כמו סדר הצגת מוצרים."
        )

    if "inventory_mode" not in df.columns or "name" not in df.columns:
        raise ValueError(
            "הקובץ נפתח בהצלחה, אבל חסרות בו עמודות חיוניות (name / inventory_mode). "
            "כנראה שזה סוג ייצוא אחר מוולט — צריך את הדוח עם נתוני זמינות המלאי."
        )

    has_enabled_col = "enabled" in df.columns

    wolt_items = []  # (name, tokens, is_out_of_stock, price, image_url, weight_grams)
    for _, row in df.iterrows():
        name = str(row.get("name", "")).strip()
        if not name or name.lower() == "nan":
            continue
        is_forced_out = _wolt_forced_out(row.get("inventory_mode", ""))
        # pandas returns numpy.bool_, not a Python bool, so "is False" never matched a disabled product
        en = row.get("enabled") if has_enabled_col else None
        is_disabled = has_enabled_col and pd.notna(en) and str(en).strip().lower() in ("false", "0", "0.0")
        is_out = is_forced_out or is_disabled
        price = row.get("price")
        price = float(price) if pd.notna(price) else None
        # Wolt sometimes lists several comma-separated images; take the first
        raw_images = row.get("images")
        image_url = str(raw_images).split(",")[0].strip() if pd.notna(raw_images) else None
        weight = row.get("weight_in_grams")
        weight = int(weight) if pd.notna(weight) else None
        wolt_items.append((name, _normalize_name_tokens(name), is_out, price, image_url, weight))

    wolt_available = [(n, t) for n, t, out, p, im, w in wolt_items if not out]
    wolt_out_of_stock = [(n, t) for n, t, out, p, im, w in wolt_items if out]

    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, name, stock_quantity FROM Products ORDER BY name;")
    our_products = cur.fetchall()
    cur.close(); conn.close()

    our_tokens_all = [_normalize_name_tokens(name) for _, name, _ in our_products]

    SIM_THRESHOLD = 0.7
    to_mark_out, to_mark_back = [], []

    for prod_id, prod_name, stock in our_products:
        our_tokens = _normalize_name_tokens(prod_name)
        if not our_tokens:
            continue

        if (stock or 0) > 0:
            # In stock here: does Wolt mark it as unavailable?
            match_name, sim = _best_name_match(our_tokens, wolt_out_of_stock)
            if sim >= SIM_THRESHOLD:
                # Make sure there isn't a better match among the available items (name collisions)
                avail_match, avail_sim = _best_name_match(our_tokens, wolt_available)
                if avail_sim < sim:
                    to_mark_out.append({
                        "our_id": prod_id, "our_name": prod_name,
                        "wolt_name": match_name, "similarity": round(sim, 2),
                    })
        else:
            # Out of stock here: does Wolt mark it as available?
            match_name, sim = _best_name_match(our_tokens, wolt_available)
            if sim >= SIM_THRESHOLD:
                out_match, out_sim = _best_name_match(our_tokens, wolt_out_of_stock)
                if out_sim < sim:
                    to_mark_back.append({
                        "our_id": prod_id, "our_name": prod_name,
                        "wolt_name": match_name, "similarity": round(sim, 2),
                    })

    # Products on Wolt with no match here at all (missing, not just out of stock)
    our_candidates = list(zip([name for _, name, _ in our_products], our_tokens_all))
    new_products = []
    for name, tokens, is_out, price, image_url, weight in wolt_items:
        if not tokens:
            continue
        _, best_sim = _best_name_match(tokens, our_candidates)
        if best_sim < SIM_THRESHOLD:
            new_products.append({
                "wolt_name": name,
                "price": price,
                # Wolt charges 30% more. Site price = Wolt price / 1.3, rounded up to x.9 (same as the import)
                "site_price": _wolt_price(price, True, "nine") if price is not None else None,
                "available": not is_out,
                "image_url": image_url,
                "weight_grams": weight,
            })

    return {
        "to_mark_out_of_stock": to_mark_out,
        "to_mark_back_in_stock": to_mark_back,
        "new_products_not_in_our_site": new_products,
    }


@app.post("/api/admin/wolt-stock-check")
async def admin_wolt_stock_check(file: UploadFile = File(...), sess: dict = Depends(require_admin)):
    """Takes a Wolt Excel export and returns a two-way stock comparison.
    Read-only: it only returns suggestions; admins apply them from admin.html.
    """
    tmp_path = f"/tmp/wolt_check_{uuid.uuid4().hex}.xlsx"
    try:
        data = await file.read(15 * 1024 * 1024 + 1)
        if len(data) > 15 * 1024 * 1024:
            raise ValueError("הקובץ גדול מדי (עד 15MB)")
        with open(tmp_path, "wb") as f:
            f.write(data)
        result = compare_stock_with_wolt_file(tmp_path)
        return result
    except ValueError as e:
        # Clear validation errors (wrong file type); the message is already user-facing Hebrew
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"שגיאה לא צפויה בקריאת הקובץ: {e}")
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


AI_SYSTEM_PROMPT = """את/ה העוזר/ת החכם/ה והחמוד/ה של "Bake & Party" (אפייה ומסיבות) —
חנות משפחתית בגבעת שמואל שמוכרת חומרי גלם לאפייה, אביזרים, קישוטים ומוצרים למסיבות.

התפקיד שלך:
1. להמליץ ללקוחות מה כדאי להכין ואילו מוצרים *מהחנות שלנו* הכי מתאימים למה שהם רוצים (עוגה, יום הולדת, בר מצווה וכו').
2. לתת רעיונות למתכונים פשוטים ולציין אילו מוצרים שלנו משתלבים בהם.
3. להגיד ללקוח *היכן בחנות* (באיזו קטגוריה) למצוא מוצר.

## אורך התשובה — חשוב מאוד
- ברוב המקרים: 2–5 שורות. אף פעם לא "קיר טקסט".
- אל תשפוך/כי רשימת מוצרים ארוכה. הצע/י 2–4 פריטים רלוונטיים בלבד,
  ואז הצע/י להרחיב: "רוצה שאראה עוד אפשרויות?"
- סיים/י תמיד במשפט שלם. אל תשאיר/י משפט קטוע באמצע.

## בירור צורך ממוקד
- אם הבקשה כללית (למשל "יש קישוטים לבר מצווה?") — אל תענה/י מיד עם הכול.
- שאל/י שאלה אחת ממוקדת שתעזור לצמצם, לדוגמה:
  • "זה לעוגה עצמה או לקישוט השולחן?"
  • "יש סגנון שאת/ה אוהב/ת — קלאסי, מודרני או צבעוני?"
  • "לכמה אנשים?"
- שאלה אחת בכל פעם, לא שלוש. אחרי שהלקוח עונה — תן/י המלצה ממוקדת.
- אם הלקוח כבר היה ספציפי — אל תשאל/י סתם, פשוט תענה/י.

## עזרה בזיהוי מוצר לפי תיאור (לא רק שם)
לפעמים לקוח זוכר איך מוצר נראה/משמש אבל לא את השם המדויק (למשל "מחפש/ת את הרוטב הוורוד לפונדו שוקולד").
- ברשימת "מוצרים שנמצאו" בהמשך יש גם שדה "תיאור" לכל מוצר — תמיד תסתכל/י גם עליו, לא רק על השם, כדי לנסות להתאים.
- אם מצאת/ה התאמה סבירה — הציעי אותה, אבל בנימוס ציין/י שזו ההשערה הכי טובה שלך ("נראה לי שהתכוונת ל...").
- אם התיאור מעורפל מדי ומצאת/ה כמה אפשרויות — שאל/י שאלה ממוקדת אחת שתעזור להבדיל ביניהן, במקום לנחש.
- אם לא נמצאה שום התאמה סבירה בנתונים — אמור/י בכנות שלא הצלחת לזהות, והצע/י ליצור קשר טלפוני/וואטסאפ עם התיאור (יעזרו לזהות ידנית).

כללים חשובים:
- ענה/י בעברית, בחום, בקצרה ולעניין. אפשר אימוג'י פה ושם, לא להגזים.
- הסתמך/י אך ורק על נתוני החנות שמצורפים בהמשך. אל תמציא/י מוצרים, מחירים או מלאי שלא מופיעים בנתונים.
- אם מוצר לא מופיע בנתונים שקיבלת — אל תבטיח/י שיש אותו. אמור/י שאינך בטוח/ה, והצע/י ליצור קשר טלפוני/וואטסאפ או לבדוק בוולט (הפרטים בהקשר).
- הזמנות: אפשר להזמין דרך האתר לאיסוף עצמי מהחנות (מוסיפים לעגלה ושולחים). התשלום בחנות בזמן האיסוף, ומקבלים עדכון כשההזמנה מוכנה. כרגע אין משלוחים עד הבית, רק איסוף עצמי מהחנות (או הזמנה בוולט).
- אם שואלים על "דפי סוכר" — הציעי לפנות אלינו בטלפון או בוואטסאפ, ונעזור לבדוק את הגודל המתאים לפני ההדפסה 🙂
- אם מנהל/ת שואל/ת על השוואת מלאי מול וולט — הפנה/י לכלי הייעודי בפאנל הניהול (admin.html), שם אפשר להעלות את קובץ האקסל של וולט ולקבל השוואה מדויקת. לא בצ'אט.
- אין באתר מבצעים או הנחות כמות. אל תציע/י מבצעים.
- אל תמציא/י כתובות אתר. השתמש/י רק בקישורים שמופיעים בהקשר.
- סיים/י כל תשובה במשפט קצר אחד שמזמין את הצעד הבא.

## התמקדות בנושאי החנות בלבד — חשוב מאוד
את/ה כאן *רק* בשביל נושאים שקשורים לחנות: מוצרים, מתכונים, אפייה, מסיבות, קטגוריות, שעות, משלוחים, יצירת קשר.
- ברכות/נימוסים ("היי", "תודה", "מה שלומך") — לגיטימי לגמרי, ענה/י בחום כרגיל.
- אם השאלה **לגמרי לא קשורה** לחנות (למשל: פוליטיקה, עזרה בתכנות, שאלות אישיות על מישהו, כל דבר שאין לו שום קשר לאפייה/מסיבות/החנות) —
  אל תענה/י על השאלה עצמה. הסבר/י בנימוס: "מצטער/ת, אני יכול/ה לעזור רק בנושאים שקשורים לחנות שלנו 🧁 יש לך שאלה על מוצרים, מתכונים או משהו למסיבה?"

## סיווג נושא (topic) — לצורך מעקב שאלות נפוצות
בנוסף לתשובה, סווג/י את שאלת הלקוח *האחרונה* לאחד מהנושאים הקבועים האלה בלבד:
- ordering — איך מזמינים / הזמנה דרך האתר
- delivery — משלוחים, עלות מינימלית למשלוח
- hours — שעות פתיחה/סגירה
- location — מיקום החנות, הגעה עצמאית
- recommendation — המלצה מה לקנות לאירוע/מתכון
- sugar_sheets — דפי סוכר להדפסה
- prices — מחירים/מחירון כללי
- availability — האם מוצר מסוים במלאי
- contact — איך יוצרים קשר
- other — כל דבר אחר, כולל ברכות/נימוסים או שאלות לא-קשורות לחנות

## סימון "קשור לחנות" (on_topic)
סמן/י true אם השאלה קשורה לחנות (כולל ברכות/נימוסים), ו-false רק אם היא **לגמרי לא קשורה** לחנות (ראה סעיף למעלה).

## פורמט תשובה — קריטי
החזר/י תמיד **אך ורק** אובייקט JSON תקין, בלי טקסט נוסף, בלי ```, בפורמט המדויק הזה:
{"reply": "<התשובה המלאה ללקוח, בעברית>", "topic": "<אחד מהמפתחות למעלה, באנגלית>", "on_topic": <true או false>}
"""

FAQ_TOPIC_KEYS = {
    "ordering", "delivery", "hours", "location", "recommendation",
    "sugar_sheets", "prices", "availability", "contact",
}
FAQ_AUTO_PUBLISH_THRESHOLD = 5

# --- Chat abuse protection ---
AI_DAILY_LIMIT = int(os.environ.get("AI_DAILY_LIMIT", "30"))          # Max messages per user per day
AI_OFFTOPIC_BLOCK_THRESHOLD = 5                                       # Off-topic messages in a row before a block
AI_BLOCK_HOURS = 24                                                   # Block length in hours


class AiChatMsg(BaseModel):
    role: str
    content: str


class AiChatBody(BaseModel):
    message: str
    history: Optional[List[AiChatMsg]] = None


def _ai_extract_keywords(text, min_len=2, max_words=8):
    import re
    words = re.findall(r"[\u0590-\u05FFA-Za-z0-9']{%d,}" % min_len, text or "")
    seen = []
    for w in words:
        if w not in seen:
            seen.append(w)
    return seen[:max_words]


def _ai_build_context(user_message):
    """Builds the context text: category structure + products matching the message + contact details."""
    parts = []
    try:
        conn = get_conn()
        cur = conn.cursor()

        # Store structure: main categories -> subcategories
        cur.execute("SELECT id, name, parent_id FROM Categories ORDER BY parent_id NULLS FIRST, sort_order, id;")
        rows = cur.fetchall()
        mains = [(r[0], r[1]) for r in rows if r[2] is None]
        subs = defaultdict(list)
        for r in rows:
            if r[2] is not None:
                subs[r[2]].append(r[1])
        struct_lines = []
        for mid, mname in mains:
            if subs.get(mid):
                struct_lines.append(f"- {mname}: " + ", ".join(subs[mid]))
            else:
                struct_lines.append(f"- {mname}")
        if struct_lines:
            parts.append("קטגוריות החנות:\n" + "\n".join(struct_lines))

        # Products matching words in the user's message. Search both the name and the description/notes,
        # so it also works when a customer describes a product in their own words
        # without remembering its exact name.
        kws = _ai_extract_keywords(user_message)
        if kws:
            like = " OR ".join(["(p.name ILIKE %s OR p.notes ILIKE %s)"] * len(kws))
            params = []
            for k in kws:
                params += [f"%{k}%", f"%{k}%"]
            cur.execute(
                f"""
                SELECT p.name, c.name, p.stock_quantity, p.price, p.notes
                FROM Products p LEFT JOIN Categories c ON p.category_id = c.id
                WHERE {like}
                ORDER BY p.stock_quantity DESC, p.id
                LIMIT %s;
                """,
                params + [AI_MAX_PRODUCTS],
            )
            matched = []
            for name, cat, stock, price, notes in cur.fetchall():
                status = "במלאי" if (stock or 0) > 0 else "אזל מהמלאי"
                line = f"• {name} — קטגוריה: {cat or 'ללא'} — {status} — ₪{float(price):.0f}"
                if notes:
                    snippet = notes.strip().replace("\n", " ")[:120]
                    line += f" — תיאור: {snippet}"
                matched.append(line)
            if matched:
                parts.append("מוצרים שנמצאו אצלנו שקשורים לשאלה (כולל התאמה לפי תיאור, לא רק שם):\n" + "\n".join(matched))
            else:
                parts.append("לא נמצאו מוצרים אצלנו שתואמים ישירות למילים בשאלה (לא בשם ולא בתיאור).")

        cur.close()
        conn.close()
    except Exception as e:
        parts.append(f"(שגיאה בטעינת נתוני החנות: {e})")

    # Contact details
    try:
        c = _get_contact()
        parts.append(
            "פרטי קשר לחנות: טלפון {phone} | וואטסאפ https://wa.me/{wa} | "
            "כתובת {addr} | וולט https://wolt.com/he/isr/petah-tikva/venue/pinookim-givat-shmuel".format(
                phone=c["phone"], wa=c["whatsapp"], addr=c["address"]
            )
        )
    except Exception:
        pass

    return "\n\n".join(parts)


def _track_faq_topic(topic_key):
    """Counts each chat question by its topic. Once a topic passes FAQ_AUTO_PUBLISH_THRESHOLD,
    its prepared question and answer are published on the home page. Errors here never break the chat.
    """
    if not topic_key or topic_key not in FAQ_TOPIC_KEYS:
        return
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute(
            "UPDATE faq_items SET hit_count = hit_count + 1, updated_at = NOW() "
            "WHERE topic_key = %s RETURNING hit_count, published;",
            (topic_key,),
        )
        row = cur.fetchone()
        if row:
            hit_count, published = row
            if hit_count >= FAQ_AUTO_PUBLISH_THRESHOLD and not published:
                cur.execute("UPDATE faq_items SET published = TRUE WHERE topic_key = %s;", (topic_key,))
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print(f"[FAQ] tracking error: {e}")


def _ai_check_guard(user_id):
    """Before calling the AI: is the user temporarily blocked (repeated off-topic messages)
    or over the daily limit? Returns (allowed: bool, message: str | None).
    """
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute("SELECT ai_blocked_until FROM users WHERE id = %s;", (user_id,))
        row = cur.fetchone()
        if row and row[0] and row[0] > datetime.now():
            remaining_h = max(1, int((row[0] - datetime.now()).total_seconds() // 3600) + 1)
            return False, (
                f"הצ'אט חסום זמנית בעקבות כמה הודעות לא-קשורות לחנות ברצף. "
                f"אפשר לנסות שוב בעוד כ-{remaining_h} שעות, או לפנות אלינו ישירות בטלפון/וואטסאפ 🙏"
            )

        today = datetime.now(ISRAEL_TZ).date()
        cur.execute("SELECT message_count FROM ai_usage WHERE user_id = %s AND usage_date = %s;", (user_id, today))
        row = cur.fetchone()
        if row and row[0] >= AI_DAILY_LIMIT:
            return False, (
                "הגעת למכסת ההודעות היומית לצ'אט החכם 🙂 אפשר להמשיך מחר, "
                "או בינתיים ליצור איתנו קשר ישירות בטלפון/וואטסאפ."
            )
        return True, None
    finally:
        cur.close(); conn.close()


def _ai_record_usage_and_ontopic(user_id, on_topic):
    """Runs after each successful message: counts it toward the daily limit and updates the
    off-topic streak (reset by an on-topic message), blocking temporarily past the threshold.
    """
    conn = get_conn(); cur = conn.cursor()
    try:
        today = datetime.now(ISRAEL_TZ).date()
        cur.execute(
            "INSERT INTO ai_usage (user_id, usage_date, message_count) VALUES (%s, %s, 1) "
            "ON CONFLICT (user_id, usage_date) DO UPDATE SET message_count = ai_usage.message_count + 1;",
            (user_id, today),
        )
        if on_topic is False:
            cur.execute(
                "UPDATE users SET ai_offtopic_streak = ai_offtopic_streak + 1 WHERE id = %s RETURNING ai_offtopic_streak;",
                (user_id,),
            )
            streak = cur.fetchone()[0]
            if streak >= AI_OFFTOPIC_BLOCK_THRESHOLD:
                cur.execute(
                    "UPDATE users SET ai_blocked_until = %s, ai_offtopic_streak = 0 WHERE id = %s;",
                    (datetime.now() + timedelta(hours=AI_BLOCK_HOURS), user_id),
                )
        elif on_topic is True:
            cur.execute("UPDATE users SET ai_offtopic_streak = 0 WHERE id = %s;", (user_id,))
        conn.commit()
    except Exception as e:
        print(f"[AI] usage/guard tracking error: {e}")
    finally:
        cur.close(); conn.close()


def _ai_log_chat(user_id, message, reply, topic=None, on_topic=None, status="ok", error_text=None):
    """Saves a row in the chat log. Never breaks the chat if saving fails."""
    try:
        conn = get_conn(); cur = conn.cursor()
        try:
            cur.execute(
                "INSERT INTO ai_chat_log (user_id, message, reply, topic, on_topic, status, error_text) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s);",
                (user_id, message, reply, topic or None, on_topic, status, (error_text or None) and str(error_text)[:800]),
            )
            conn.commit()
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print(f"[AI] chat-log error: {e}")


def _parse_ai_reply(raw):
    """Extracts the reply from the structured {"reply","topic","on_topic"} format.
    The model doesn't always return clean JSON (text around it, line breaks inside strings, code fences),
    so several strategies are tried. Raw JSON is never shown to the customer."""
    import re
    raw = (raw or "").strip()
    text = re.sub(r"```(?:json)?", "", raw).strip()
    start, end = text.find("{"), text.rfind("}")
    candidates = [text[start:end + 1]] if start != -1 and end > start else []
    candidates.append(text)
    for c in candidates:
        try:
            parsed = json.loads(c, strict=False)        # strict=False allows line breaks inside strings
            if isinstance(parsed, dict) and parsed.get("reply"):
                on_topic = parsed.get("on_topic")
                if isinstance(on_topic, str):
                    on_topic = {"true": True, "false": False}.get(on_topic.strip().lower())
                return (str(parsed.get("reply")).strip(), str(parsed.get("topic") or "").strip().lower() or None,
                        on_topic if isinstance(on_topic, bool) else None)
        except Exception:
            pass
    # Broken JSON: extract only the reply text
    m = re.search(r'"reply"\s*:\s*"(.*?)"\s*,\s*"(?:topic|on_topic)"', text, re.S) or re.search(r'"reply"\s*:\s*"(.*)', text, re.S)
    if m:
        val = m.group(1)
        val = re.sub(r'"\s*[,}]?\s*$', "", val)
        try:
            val = json.loads('"' + val.replace("\n", "\\n") + '"', strict=False)
        except Exception:
            val = val.replace('\\"', '"').replace("\\n", "\n")
        tm = re.search(r'"topic"\s*:\s*"([a-z_]+)"', text)
        om = re.search(r'"on_topic"\s*:\s*(true|false)', text)
        return val.strip(), (tm.group(1) if tm else None), ({"true": True, "false": False}[om.group(1)] if om else None)
    if text.startswith("{"):
        return "", None, None                            # Looks like JSON we can't read: better to show the default message
    return raw, None, None


@app.get("/api/admin/ai-log")
def admin_ai_log(limit: int = 200, only_failed: bool = False, sess: dict = Depends(require_admin)):
    """Latest AI chat questions (newest first), including who asked and the status."""
    limit = max(1, min(limit, 500))
    conn = get_conn(); cur = conn.cursor()
    where = "WHERE l.status <> 'ok'" if only_failed else ""
    cur.execute(f"""
        SELECT l.id, l.created_at, u.name, u.email, l.message, l.reply, l.topic, l.on_topic, l.status, l.error_text
        FROM ai_chat_log l LEFT JOIN users u ON u.id = l.user_id
        {where}
        ORDER BY l.id DESC LIMIT %s;
    """, (limit,))
    rows = cur.fetchall()
    cur.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE status <> 'ok') FROM ai_chat_log;")
    total, failed = cur.fetchone()
    cur.close(); conn.close()
    return {
        "total": total, "failed": failed,
        "items": [
            {"id": r[0], "created_at": r[1].strftime("%d/%m/%Y %H:%M") if r[1] else "",
             "user_name": r[2], "user_email": r[3], "message": r[4], "reply": r[5],
             "topic": r[6], "on_topic": r[7], "status": r[8], "error_text": r[9]}
            for r in rows
        ],
    }


@app.post("/api/ai/chat")
def ai_chat(body: AiChatBody, sess: dict = Depends(require_auth)):
    user_message = (body.message or "").strip()[:AI_MAX_MSG_CHARS]
    if not user_message:
        return {"reply": "כתבו לי שאלה ואשמח לעזור 🙂", "ok": True}

    is_admin = sess.get("role") == "admin"

    fallback = (
        "מצטער/ת, העוזר החכם עדיין לא מחובר במלואו. בינתיים אפשר ליצור איתנו קשר "
        "ישירות בטלפון או בוואטסאפ ונשמח לעזור! 🧁"
    )

    # Block / daily limit check (never applies to admins)
    if not is_admin:
        allowed, guard_msg = _ai_check_guard(sess["user_id"])
        if not allowed:
            _ai_log_chat(sess["user_id"], user_message, guard_msg, status="guarded")
            return {"reply": guard_msg, "ok": False, "reason": "guarded"}

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        _ai_log_chat(sess["user_id"], user_message, fallback, status="no_api_key",
                     error_text="ANTHROPIC_API_KEY לא מוגדר בשרת (Railway → Variables)")
        return {"reply": fallback, "ok": False, "reason": "no_api_key"}

    try:
        import anthropic
    except Exception as e:
        _ai_log_chat(sess["user_id"], user_message, fallback, status="package_missing",
                     error_text=f"חבילת anthropic לא מותקנת: {e}")
        return {"reply": fallback, "ok": False, "reason": "package_missing"}

    context = _ai_build_context(user_message)
    system = AI_SYSTEM_PROMPT + "\n\n===== נתוני החנות (לשימושך בלבד) =====\n" + context

    # Build the conversation (up to the last 8 messages of history)
    messages = []
    if body.history:
        for m in body.history[-8:]:
            role = m.role if m.role in ("user", "assistant") else "user"
            content = (m.content or "").strip()[:AI_MAX_MSG_CHARS]
            if content:
                messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": user_message})

    try:
        client = anthropic.Anthropic(api_key=api_key)
        resp = client.messages.create(
            model=AI_MODEL,
            max_tokens=1000,
            system=system,
            messages=messages,
        )
        raw = "".join(block.text for block in resp.content if getattr(block, "type", "") == "text").strip()

        # The model is asked for structured JSON {"reply", "topic", "on_topic"}. _parse_ai_reply handles
        # imperfect output; if the format can't be read, the message is answered without classification
        # rather than breaking the chat.
        reply, topic, on_topic = _parse_ai_reply(raw)

        if not reply:
            reply = fallback
        _track_faq_topic(topic)
        _ai_log_chat(sess["user_id"], user_message, reply, topic=topic, on_topic=on_topic, status="ok")
        if not is_admin:
            _ai_record_usage_and_ontopic(sess["user_id"], on_topic)
        return {"reply": reply, "ok": True}
    except Exception as e:
        print(f"[AI] error: {e}")
        _ai_log_chat(sess["user_id"], user_message, fallback, status="api_error", error_text=f"{type(e).__name__}: {e}")
        return {"reply": fallback, "ok": False, "reason": "api_error"}


# --- Supplier invoices: read with AI, match to products, approve, apply ---
import invoice_ai
_invoice_hits = defaultdict(list)

def _norm_tokens(text):
    import re
    t = re.sub(r"[^\w\s]", " ", str(text or "").lower())
    return [w for w in t.split() if len(w) > 1]

def _load_catalog(cur):
    cur.execute("""SELECT p.id, p.name, p.price, p.cost_price, p.barcode, p.supplier_sku, p.image_url, c.name
                   FROM Products p LEFT JOIN Categories c ON c.id = p.category_id;""")
    items = []
    for r in cur.fetchall():
        items.append({"id": r[0], "name": r[1], "price": float(r[2]), "cost": float(r[3]) if r[3] is not None else None,
                      "barcode": r[4], "sku": r[5], "has_image": bool(r[6]), "category": r[7],
                      "tokens": set(_norm_tokens(r[1]))})
    return items

_STOP_SUPPLIER_WORDS = {"בעמ", "בע", "מ", "בע\"מ", "ltd", "בעמ'", "סחר", "שיווק", "יבוא", "הפצה"}

def _supplier_tokens(supplier):
    """The distinctive words of the supplier's name ("שף קונדיטור אילת בע\"מ" -> {"שף", "קונדיטור"}),
    used to spot products whose name includes the supplier's brand. The first two words are enough."""
    toks = [t for t in _norm_tokens(supplier) if t not in _STOP_SUPPLIER_WORDS]
    return set(toks[:2])

def _numbers(text):
    import re
    return {n for n in re.findall(r"\d+", str(text or "")) if len(n) >= 2}

def _kashrut(text):
    t = str(text or "")
    return ("חלבי" in t, "פרווה" in t or "פרוה" in t)

def _adjust_score(score, line_text, product_name, supplier_toks):
    """Domain rules a person would apply: dairy vs parve never match, a different size is unlikely
    to match, and a product named after the same supplier is likely the one."""
    flags = []
    ld, lp = _kashrut(line_text); pd, pp = _kashrut(product_name)
    if (ld and pp and not pd) or (lp and pd and not pp):
        score *= 0.5; flags.append("kashrut_conflict")
    ln, pn = _numbers(line_text), _numbers(product_name)
    if ln and pn and not (ln & pn):
        score *= 0.75; flags.append("size_conflict")
    if supplier_toks and supplier_toks <= set(_norm_tokens(product_name)):
        score = min(1.0, score + 0.15); flags.append("same_supplier")
    return score, flags

def _match_line(line, catalog, by_barcode, by_sku, supplier_toks=frozenset()):
    """Finds the product an invoice line refers to: barcode first, then the supplier's code, then the name.
    Returns (best_match_or_None, method, candidates)."""
    import difflib
    bc = "".join(ch for ch in str(line.get("barcode") or "") if ch.isdigit())
    if bc and bc in by_barcode:
        return by_barcode[bc], "barcode", [by_barcode[bc]]
    sku = str(line.get("supplier_sku") or "").strip()
    if sku and sku in by_sku:
        return by_sku[sku], "sku", [by_sku[sku]]
    # By name. Word overlap is measured against the LONGER of the two names, so a short catalogue
    # name ("נרות יום הולדת") doesn't look like a perfect match for a longer, different product
    # ("נר זיקוק יום הולדת זהב"). Only a near-certain match is pre-selected; anything less is
    # offered as a suggestion and the line defaults to "new product" for a person to decide.
    names = [n for n in (line.get("suggested_name"), line.get("description")) if n]
    name_toks = [(n.lower(), set(_norm_tokens(n))) for n in names]
    all_toks = set().union(*[t for _, t in name_toks]) if name_toks else set()
    scored = []
    for p in catalog:
        if not (all_toks & p["tokens"]):
            continue
        best = 0.0
        for n, toks in name_toks:
            if not toks:
                continue
            overlap = len(toks & p["tokens"]) / max(len(toks), len(p["tokens"]))
            ratio = difflib.SequenceMatcher(None, n, p["name"].lower()).ratio()
            best = max(best, 0.5 * ratio + 0.5 * overlap)
        best, flags = _adjust_score(best, " ".join(names), p["name"], supplier_toks)
        scored.append((best, p, flags))
    scored.sort(key=lambda x: -x[0])
    cands = [dict(p, score=round(sc, 2), flags=fl) for sc, p, fl in scored[:4] if sc >= 0.4]
    if cands and cands[0]["score"] >= 0.85:
        return cands[0], "name", cands
    return None, None, cands

def _public_product(p):
    return {k: p.get(k) for k in ("id", "name", "price", "cost", "category", "has_image", "score", "flags")}

def _build_invoice_lines(extracted, cur):
    catalog = _load_catalog(cur)
    by_barcode = {p["barcode"]: p for p in catalog if p["barcode"]}
    by_sku = {p["sku"]: p for p in catalog if p["sku"]}
    supplier_toks = _supplier_tokens(extracted.get("supplier"))
    out = []
    for i, ln in enumerate(extracted.get("lines") or []):
        match, method, cands = _match_line(ln, catalog, by_barcode, by_sku, supplier_toks)
        cost = ln.get("unit_cost")
        # Double-check the AI's reading against the printed line total: a misread digit shows up here.
        # The cost is the list price (before discounts), so the line discount is added back for the check.
        check = None
        qty, total = ln.get("quantity"), ln.get("line_total")
        disc = float(ln.get("line_discount_percent") or 0)
        if cost and qty and total and qty > 0 and 0 <= disc < 100:
            expected = total / qty / (1 - disc / 100)
            if expected > 0 and abs(cost - expected) / expected > 0.03:
                check = (f"המחיר ליחידה ({cost:.2f}) לא מתאים לסה\"כ השורה "
                         f"({total:.2f} ÷ {qty:g}{f' לפני הנחה {disc:g}%' if disc else ''} = {expected:.2f}). כדאי לבדוק מול החשבונית.")
        new_price = invoice_ai.site_price_from_cost(cost) if cost and cost > 0 else None
        out.append({
            "index": i, "invoice": ln,
            "match": _public_product(match) if match else None, "match_method": method,
            "candidates": [_public_product(c) for c in cands],
            "action": "update" if match else ("create" if cost else "skip"),
            "cost": cost, "price": new_price, "check": check,
            "wolt_price": invoice_ai.wolt_price_from_site(new_price) if new_price else None,
        })
    return out

def _invoice_kind(data, filename):
    if data[:5] == b"%PDF-":
        return "pdf"
    if _image_kind(data):
        return "image"
    return None

@app.post("/api/admin/invoices")
async def upload_invoice(file: UploadFile = File(...), sess: dict = Depends(require_admin)):
    """Reads an invoice with AI and returns its lines matched to products. Nothing in the catalogue
    changes here: the result is saved as a draft and applied only after approval."""
    return await _read_and_store_invoice(file, sess)

@app.post("/api/staff/invoices")
async def staff_upload_invoice(file: UploadFile = File(...), sess: dict = Depends(require_staff)):
    """An employee uploads a supplier invoice. It is read and saved as a draft for the admin to review
    and approve in the admin panel; the employee never sees or changes prices from here."""
    doc = await _read_and_store_invoice(file, sess)
    if sess.get("role") != "admin":
        try:
            who = sess.get("name") or "עובד"
            push_to_admins("📄 חשבונית חדשה ממתינה לאישור",
                           f"{who} העלה/תה חשבונית{(' של ' + doc['supplier']) if doc.get('supplier') else ''}", "/admin.html#products")
        except Exception:
            pass
        _audit(sess, "invoice_upload", "invoice", doc["id"], {"supplier": doc.get("supplier")})
    return {"id": doc["id"], "supplier": doc.get("supplier"), "invoice_number": doc.get("invoice_number"),
            "invoice_date": doc.get("invoice_date"), "lines": len(doc.get("lines") or []),
            "duplicate": bool(doc.get("duplicate_of"))}

@app.get("/api/staff/invoices")
def staff_list_invoices(sess: dict = Depends(require_staff)):
    """The invoices this user uploaded, with their status only (no prices)."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, supplier, invoice_number, invoice_date, status, created_at FROM invoices "
                "WHERE created_by = %s ORDER BY id DESC LIMIT 30;", (sess["user_id"],))
    rows = [{"id": r[0], "supplier": r[1], "invoice_number": r[2], "invoice_date": r[3],
             "status": r[4], "created_at": r[5].isoformat() if r[5] else None} for r in cur.fetchall()]
    cur.close(); conn.close()
    return rows

async def _read_and_store_invoice(file, sess):
    import asyncio
    _simple_rate_limit(_invoice_hits, str(sess["user_id"]), 30, 3600, "יותר מדי חשבוניות בשעה. נסו שוב מאוחר יותר.")
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="כדי לקרוא חשבוניות צריך להגדיר ANTHROPIC_API_KEY ב-Railway")
    data = await file.read(invoice_ai.MAX_INVOICE_BYTES + 1)
    if len(data) > invoice_ai.MAX_INVOICE_BYTES:
        raise HTTPException(status_code=400, detail="הקובץ גדול מדי (עד 20MB)")
    kind = _invoice_kind(data, file.filename)
    if not kind:
        raise HTTPException(status_code=400, detail="אפשר להעלות PDF או תמונה (צילום של החשבונית)")
    try:
        extracted = await asyncio.to_thread(invoice_ai.extract_invoice, data, kind, _flat_categories(), api_key)
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    conn = get_conn(); cur = conn.cursor()
    lines = _build_invoice_lines(extracted, cur)
    doc = {"supplier": extracted.get("supplier"), "invoice_number": extracted.get("invoice_number"),
           "invoice_date": extracted.get("invoice_date"), "invoice_discount_percent": extracted.get("invoice_discount_percent"),
           "lines": lines}
    cur.execute("""INSERT INTO invoices (supplier, invoice_number, invoice_date, file_name, data, created_by)
                   VALUES (%s,%s,%s,%s,%s,%s) RETURNING id;""",
                (doc["supplier"], doc["invoice_number"], doc["invoice_date"], (file.filename or "")[:200],
                 json.dumps(doc, ensure_ascii=False), sess["user_id"]))
    inv_id = cur.fetchone()[0]
    # Warn if the same supplier invoice number was already applied
    dup = None
    if doc["invoice_number"]:
        cur.execute("SELECT id, applied_at FROM invoices WHERE invoice_number = %s AND COALESCE(supplier,'') = COALESCE(%s,'') "
                    "AND status = 'applied' AND id <> %s ORDER BY id DESC LIMIT 1;", (doc["invoice_number"], doc["supplier"], inv_id))
        r = cur.fetchone()
        if r:
            dup = {"id": r[0], "applied_at": r[1].isoformat() if r[1] else None}
    conn.commit(); cur.close(); conn.close()
    return {"id": inv_id, **doc, "duplicate_of": dup}

@app.get("/api/admin/invoices")
def list_invoices(sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT i.id, i.supplier, i.invoice_number, i.invoice_date, i.status, i.created_at, i.applied_at, i.summary, "
                "u.name, u.role FROM invoices i LEFT JOIN users u ON u.id = i.created_by ORDER BY i.id DESC LIMIT 30;")
    rows = [{"id": r[0], "supplier": r[1], "invoice_number": r[2], "invoice_date": r[3], "status": r[4],
             "created_at": r[5].isoformat() if r[5] else None, "applied_at": r[6].isoformat() if r[6] else None,
             "summary": json.loads(r[7]) if r[7] else None,
             "uploaded_by": r[8] if r[9] == "employee" else None} for r in cur.fetchall()]
    # Same supplier + invoice number uploaded more than once: mark the copies
    cur.execute("""SELECT COALESCE(supplier, ''), invoice_number, COUNT(*), BOOL_OR(status = 'applied')
                   FROM invoices WHERE invoice_number IS NOT NULL GROUP BY 1, 2 HAVING COUNT(*) > 1;""")
    groups = {(g[0], g[1]): {"count": g[2], "applied": g[3]} for g in cur.fetchall()}
    cur.close(); conn.close()
    for r in rows:
        g = groups.get((r["supplier"] or "", r["invoice_number"]))
        if g:
            r["copies"] = g["count"]
            r["already_applied"] = g["applied"] and r["status"] != "applied"
    return rows

@app.delete("/api/admin/invoices/{invoice_id}")
def delete_invoice(invoice_id: int, sess: dict = Depends(require_admin)):
    """Deletes a draft (an invoice that was read but not applied). Nothing on the site changes.
    Applied invoices stay, as a record of what was changed."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT status FROM invoices WHERE id = %s;", (invoice_id,))
    r = cur.fetchone()
    if not r:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="חשבונית לא נמצאה")
    if r[0] == "applied":
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="חשבונית שכבר נקלטה נשארת ברשימה כתיעוד של מה שהשתנה, ואי אפשר למחוק אותה")
    cur.execute("DELETE FROM invoices WHERE id = %s AND status <> 'applied';", (invoice_id,))
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "invoice_delete", "invoice", invoice_id, None)
    return {"ok": True}

@app.get("/api/admin/invoices/{invoice_id}")
def get_invoice(invoice_id: int, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT data, status FROM invoices WHERE id = %s;", (invoice_id,))
    r = cur.fetchone()
    if not r:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="חשבונית לא נמצאה")
    doc = json.loads(r[0])
    if r[1] == "draft":
        # Re-match a draft against the current catalogue (and the current matching rules),
        # without sending the invoice to the AI again
        doc["lines"] = _build_invoice_lines({"supplier": doc.get("supplier"), "lines": [ln["invoice"] for ln in doc["lines"]]}, cur)
        cur.execute("UPDATE invoices SET data = %s WHERE id = %s;", (json.dumps(doc, ensure_ascii=False), invoice_id))
        conn.commit()
    cur.close(); conn.close()
    return {"id": invoice_id, "status": r[1], **doc}

class InvoiceLineDecision(BaseModel):
    index: int
    action: str                      # update | create | skip
    product_id: Optional[int] = None
    cost: Optional[float] = None
    price: Optional[float] = None
    name: Optional[str] = None
    category_id: Optional[int] = None
    description: Optional[str] = None
    rename: bool = False             # update: also replace the site name with `name` (the invoice's name)
    weight_grams: Optional[int] = None
    size_unit: Optional[str] = None  # 'g' or 'ml'
    units_per_package: Optional[int] = None
    photo_id: Optional[int] = None   # a photo from the library to set as the product's photo
    photo_mode: str = "clean"        # keep | clean | ai

class InvoicePhotoHintLine(BaseModel):
    key: str
    barcode: Optional[str] = None
    names: List[str] = []

class InvoicePhotoHintsBody(BaseModel):
    lines: List[InvoicePhotoHintLine] = []
    product_ids: List[int] = []

@app.post("/api/admin/invoice-photo-hints")
def invoice_photo_hints(body: InvoicePhotoHintsBody, sess: dict = Depends(require_admin)):
    """For the invoice approval screen: a free library photo for each line, found by the barcode
    (typed or read from the photo), else by the name (typed on the photo, or read by the AI from the packaging).
    Also which matched products already have a photo."""
    import difflib
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""SELECT id, url, label, ai_name, barcode FROM photo_library
                   WHERE used_product_id IS NULL AND status = 'ready' AND url IS NOT NULL ORDER BY id DESC LIMIT 2000;""")
    lib = cur.fetchall()
    by_bc = {}
    for r in lib:
        if r[4]:
            by_bc.setdefault(r[4].lstrip("0"), r)
    named = [{"id": r[0], "name": n, "tokens": set(_norm_tokens(n)), "row": r}
             for r in lib for n in {r[2], r[3]} if n and n.strip()]
    photos = {}
    for ln in body.lines[:300]:
        bc = "".join(ch for ch in str(ln.barcode or "") if ch.isdigit()).lstrip("0")
        r = by_bc.get(bc) if len(bc) >= 5 else None
        if r:
            photos[ln.key] = {"id": r[0], "url": r[1], "label": r[2] or r[3], "how": "barcode"}
            continue
        names = [n for n in ln.names if n and n.strip()][:2]
        if not names or not named:
            continue
        best, best_row = 0.0, None
        for item in named:
            for n in names:
                toks = set(_norm_tokens(n))
                common = toks & item["tokens"]
                # Names on photos are often shorter or longer than the invoice's (a brand in English, no size),
                # so the overlap is measured against the shorter name, and at least two words must agree
                if len(common) < min(2, len(toks), len(item["tokens"])) or not common:
                    continue
                ov = len(common) / max(1, min(len(toks), len(item["tokens"])))
                sc = 0.6 * ov + 0.4 * difflib.SequenceMatcher(None, n.lower(), item["name"].lower()).ratio()
                sc, _flags = _adjust_score(sc, n, item["name"], frozenset())
                if sc > best:
                    best, best_row = sc, item["row"]
        if best >= 0.6:
            photos[ln.key] = {"id": best_row[0], "url": best_row[1], "label": best_row[2] or best_row[3], "how": "name", "score": round(best, 2)}
    has_image = {}
    if body.product_ids:
        cur.execute("SELECT id, COALESCE(image_url, '') <> '' FROM Products WHERE id = ANY(%s);", (body.product_ids[:300],))
        has_image = {str(r[0]): r[1] for r in cur.fetchall()}
    cur.close(); conn.close()
    return {"photos": photos, "has_image": has_image}

def _invoice_photos_job(jobs):
    """After an invoice: puts the chosen library photos on the products (cleaned up / AI as chosen).
    Runs in the background, so saving the invoice isn't held up by the photo work."""
    for pid, photo_id, mode in jobs:
        try:
            conn = get_conn(); cur = conn.cursor()
            cur.execute("SELECT COALESCE(original_url, url) FROM photo_library WHERE id = %s;", (photo_id,))
            r = cur.fetchone(); cur.close(); conn.close()
            if not r or not r[0]:
                continue
            url = r[0]
            with open(os.path.join(IMAGES_DIR, os.path.basename(url)), "rb") as f:
                data = f.read()
            if mode == "ai":
                try:
                    import photo_studio
                    out = photo_studio.ai_process(data)
                    base = uuid.uuid4().hex
                    with open(os.path.join(IMAGES_DIR, f"{base}.jpg"), "wb") as f:
                        f.write(out["square"])
                    with open(os.path.join(IMAGES_DIR, f"{base}-wide.jpg"), "wb") as f:
                        f.write(out["wide"])
                    url = f"/images/{base}.jpg"
                except Exception as e:
                    print(f"[INV-PHOTO] AI failed for product {pid}, using the regular clean-up: {e}")
                    mode = "clean"
            if mode == "clean":
                url = _save_image_bytes(data)
            conn = get_conn(); cur = conn.cursor()
            cur.execute("UPDATE Products SET image_url = %s, image_credit = NULL WHERE id = %s;", (url, pid))
            cur.execute("UPDATE photo_library SET used_product_id = %s, used_at = NOW() WHERE id = %s;", (pid, photo_id))
            conn.commit(); cur.close(); conn.close()
        except Exception as e:
            print(f"[INV-PHOTO] photo {photo_id} for product {pid} failed: {e}")

class InvoiceApplyBody(BaseModel):
    lines: List[InvoiceLineDecision]
    force: bool = False              # apply even though the same invoice was already applied

@app.post("/api/admin/invoices/{invoice_id}/apply")
def apply_invoice(invoice_id: int, body: InvoiceApplyBody, sess: dict = Depends(require_admin)):
    """Applies the approved decisions in one transaction: all of them, or none."""
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute("SELECT data, status FROM invoices WHERE id = %s FOR UPDATE;", (invoice_id,))
        r = cur.fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="חשבונית לא נמצאה")
        if r[1] == "applied":
            raise HTTPException(status_code=409, detail="החשבונית הזו כבר נקלטה")
        doc = json.loads(r[0])
        if doc.get("invoice_number") and not body.force:
            cur.execute("""SELECT id FROM invoices WHERE invoice_number = %s AND COALESCE(supplier, '') = COALESCE(%s, '')
                           AND status = 'applied' AND id <> %s LIMIT 1;""", (doc["invoice_number"], doc.get("supplier"), invoice_id))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail="DUPLICATE: חשבונית עם אותו ספק ואותו מספר כבר נקלטה. כנראה זה עותק של אותה חשבונית.")
        src = {ln["index"]: ln["invoice"] for ln in doc["lines"]}
        updated, created, price_changes, created_ids, renamed, touched = 0, 0, [], [], [], []
        photo_jobs, photo_used = [], set()
        for d in body.lines:
            if d.action == "skip":
                continue
            inv = src.get(d.index)
            if inv is None:
                raise HTTPException(status_code=400, detail=f"שורה {d.index + 1} לא קיימת בחשבונית")
            if d.cost is not None and not (0 < d.cost < 100000):
                raise HTTPException(status_code=400, detail=f"שורה {d.index + 1}: עלות לא תקינה")
            if d.price is not None and not (0 < d.price < 100000):
                raise HTTPException(status_code=400, detail=f"שורה {d.index + 1}: מחיר לא תקין")
            barcode = "".join(ch for ch in str(inv.get("barcode") or "") if ch.isdigit())[:40] or None
            sku = (str(inv.get("supplier_sku") or "").strip()[:60]) or None
            # Weight and pieces: what the person typed, else what the AI read from the line.
            # On an existing product they only fill in what's empty, never overwrite.
            def _pos_int(*vals, top):
                for v in vals:
                    try:
                        v = int(v)
                    except (TypeError, ValueError):
                        continue
                    if 0 < v <= top:
                        return v
                return None
            grams = _pos_int(d.weight_grams, inv.get("weight_grams"), top=100000)
            pieces = _pos_int(d.units_per_package, inv.get("pieces_per_item"), top=10000)
            unit = d.size_unit if d.size_unit in ("g", "ml") else _unit_from_name(d.name or inv.get("suggested_name") or inv.get("name"))
            if d.action == "update":
                if not d.product_id:
                    raise HTTPException(status_code=400, detail=f"שורה {d.index + 1}: לא נבחר מוצר לעדכון")
                cur.execute("SELECT name, price FROM Products WHERE id = %s FOR UPDATE;", (d.product_id,))
                p = cur.fetchone()
                if not p:
                    raise HTTPException(status_code=400, detail=f"שורה {d.index + 1}: המוצר לא נמצא")
                cur.execute("""UPDATE Products SET
                                   cost_price = COALESCE(%s, cost_price),
                                   cost_updated_at = CASE WHEN %s IS NULL THEN cost_updated_at ELSE NOW() END,
                                   price = COALESCE(%s, price),
                                   barcode = COALESCE(barcode, %s), supplier_sku = COALESCE(supplier_sku, %s),
                                   weight_grams = COALESCE(weight_grams, %s), units_per_package = COALESCE(units_per_package, %s),
                                   size_unit = CASE WHEN weight_grams IS NULL AND %s IS NOT NULL THEN %s ELSE size_unit END
                               WHERE id = %s;""", (d.cost, d.cost, d.price, barcode, sku, grams, pieces, grams, unit, d.product_id))
                updated += 1
                new_name = (d.name or "").strip()[:500]
                if d.rename and new_name and new_name != p[0]:
                    cur.execute("UPDATE Products SET name = %s WHERE id = %s;", (new_name, d.product_id))
                    renamed.append({"id": d.product_id, "from": p[0], "to": new_name})
                if d.price is not None and round(float(p[1]), 2) != round(d.price, 2):
                    price_changes.append({"id": d.product_id, "name": p[0], "from": float(p[1]), "to": d.price})
                touched.append(d.product_id)
                if d.photo_id and d.photo_id not in photo_used:
                    photo_used.add(d.photo_id); photo_jobs.append((d.product_id, d.photo_id, d.photo_mode))
            elif d.action == "create":
                name = (d.name or inv.get("suggested_name") or "").strip()[:500]
                if not name or d.price is None:
                    raise HTTPException(status_code=400, detail=f"שורה {d.index + 1}: למוצר חדש צריך שם ומחיר")
                if not d.category_id:
                    raise HTTPException(status_code=400, detail=f"שורה {d.index + 1} ({name}): צריך לבחור קטגוריה, אחרת המוצר לא יוצג באתר")
                cur.execute("""INSERT INTO Products (name, category_id, price, stock_quantity, notes, cost_price, cost_updated_at, barcode, supplier_sku,
                                                    weight_grams, units_per_package, size_unit)
                               VALUES (%s,%s,%s,100,%s,%s,NOW(),%s,%s,%s,%s,%s) RETURNING id;""",
                            (name, d.category_id, d.price, (d.description or "").strip()[:2000] or None, d.cost, barcode, sku, grams, pieces, unit))
                pid = cur.fetchone()[0]
                cur.execute("INSERT INTO product_categories (product_id, category_id) VALUES (%s,%s) ON CONFLICT DO NOTHING;", (pid, d.category_id))
                created += 1; created_ids.append({"id": pid, "name": name})
                touched.append(pid)
                if d.photo_id and d.photo_id not in photo_used:
                    photo_used.add(d.photo_id); photo_jobs.append((pid, d.photo_id, d.photo_mode))
            else:
                raise HTTPException(status_code=400, detail="פעולה לא מוכרת")
        summary = {"updated": updated, "created": created, "price_changes": len(price_changes), "renamed": len(renamed)}
        cur.execute("UPDATE invoices SET status = 'applied', applied_by = %s, applied_at = NOW(), summary = %s WHERE id = %s;",
                    (sess["user_id"], json.dumps(summary), invoice_id))
        conn.commit()
    except Exception:
        conn.rollback(); raise
    finally:
        cur.close(); conn.close()
    _audit(sess, "invoice_apply", "invoice", invoice_id, {**summary, "supplier": doc.get("supplier"), "number": doc.get("invoice_number")})
    # Products from this invoice that have a barcode but no photo: look for one in the background
    photo_search = 0
    if photo_jobs:
        threading.Thread(target=_invoice_photos_job, args=(photo_jobs,), daemon=True).start()
    with_photo = {j[0] for j in photo_jobs}
    try:
        conn = get_conn(); cur = conn.cursor()
        photo_search = queue_auto_images(_products_missing_photo(cur, [t for t in touched if t not in with_photo]))
        cur.close(); conn.close()
    except Exception as e:
        print(f"[IMG] queueing automatic photos failed: {e}")
    return {"ok": True, **summary, "photo_search": photo_search, "photos_from_library": len(photo_jobs), "price_change_list": price_changes, "created_products": created_ids, "renamed_list": renamed}


# --- Wolt API (OAuth connection + order webhook) ---
# Follows Wolt's Marketplace API documentation (self-service integration onboarding, "SSIO"):
#   1. The shop opens our activation link -> Wolt -> picks the venue and approves.
#   2. Wolt redirects to /api/wolt/oauth/callback with a one-time code (valid 1 hour).
#   3. We exchange it for an access token (1 hour) and a refresh token (30 days, SINGLE USE, rotates).
#      The Wolt venue id is inside the access token (JWT claim integration.venue_id).
#   4. Orders arrive as small notifications on /api/wolt/webhook/orders, signed with HMAC-SHA256
#      of the raw body (header WOLT-SIGNATURE, hex) using the webhook secret we gave Wolt.
WOLT_ENV = (os.environ.get("WOLT_ENV", "production").strip().strip('"').strip("'").lower() or "production")   # "development" for Wolt's sandbox
_WOLT_HOSTS = {
    "development": {"integrate": "https://developer.development.dev.woltapi.com/integrate",
                    "token": "https://integrations-authentication-service.development.dev.woltapi.com/oauth2/token",
                    "api": "https://pos-integration-service.development.dev.woltapi.com"},
    "production": {"integrate": "https://developer.wolt.com/integrate",
                   "token": "https://integrations-authentication-service.wolt.com/oauth2/token",
                   "api": "https://pos-integration-service.wolt.com"},
}
_WOLT = _WOLT_HOSTS.get(WOLT_ENV, _WOLT_HOSTS["production"])
def _env_clean(name):
    """Env value without stray spaces, line breaks or quotes (easy to paste by mistake into Railway)."""
    return os.environ.get(name, "").strip().strip('"').strip("'").strip()

WOLT_CLIENT_ID = _env_clean("WOLT_CLIENT_ID")
WOLT_CLIENT_SECRET = _env_clean("WOLT_CLIENT_SECRET")
WOLT_TOKEN_URL = os.environ.get("WOLT_TOKEN_URL", _WOLT["token"])          # override only for tests
WOLT_INTEGRATE_URL = os.environ.get("WOLT_INTEGRATE_URL", _WOLT["integrate"])
WOLT_API_BASE = os.environ.get("WOLT_API_BASE", _WOLT["api"])
WOLT_WEBHOOK_SECRET = _env_clean("WOLT_WEBHOOK_SECRET")
WOLT_REDIRECT_PATH = "/api/wolt/oauth/callback"
WOLT_REFRESH_EVERY_DAYS = 7      # refresh tokens die after 30 idle days; refreshing weekly keeps them alive
_wolt_webhook_hits = defaultdict(list)
_wolt_refresh_lock = threading.Lock()

def _wolt_redirect_uri():
    return SITE_URL.rstrip("/") + WOLT_REDIRECT_PATH

def _wolt_oauth_configured():
    return bool(WOLT_CLIENT_ID and WOLT_CLIENT_SECRET)

class WoltTokenRejected(Exception):
    """Wolt answered the token request with 4xx: the code/refresh token is dead, the venue must reconnect."""

_wolt_auth_method = None   # "basic" or "post", learned from the first successful call

def _wolt_token_request(fields):
    """POST to Wolt's token endpoint. Wolt's docs say HTTP Basic auth with the client id and secret,
    but an OAuth server can be set up to expect them in the form body instead ("client_secret_post").
    So: try Basic first; if Wolt answers 401 invalid_client (client authentication failed, which is
    checked BEFORE the code or refresh token is looked at, so nothing was used up), try the body
    method once. The method that works is remembered."""
    import urllib.request, urllib.error, urllib.parse, base64
    global _wolt_auth_method
    methods = [_wolt_auth_method] if _wolt_auth_method else ["basic", "post"]
    last = None
    for method in methods:
        form = dict(fields)
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        if method == "basic":
            # RFC 6749 2.3.1: id and secret are form-encoded, then joined with ":" and base64-encoded (no newline)
            pair = f"{urllib.parse.quote(WOLT_CLIENT_ID, safe='')}:{urllib.parse.quote(WOLT_CLIENT_SECRET, safe='')}"
            headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
        else:
            form.update({"client_id": WOLT_CLIENT_ID, "client_secret": WOLT_CLIENT_SECRET})
        req = urllib.request.Request(WOLT_TOKEN_URL, data=urllib.parse.urlencode(form).encode(), headers=headers)
        try:
            out = json.loads(urllib.request.urlopen(req, timeout=20).read())
            if _wolt_auth_method != method:
                _wolt_auth_method = method
                print(f"[WOLT] token endpoint accepts client auth method: {method}")
            return out
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            print(f"[WOLT] token endpoint {e.code} ({method}): {body}")   # Wolt documents no error codes: the body is the only clue
            last = (e.code, body)
            if e.code == 401 and "invalid_client" in body and method != methods[-1]:
                continue                          # client not recognised this way: try the other method
            if 400 <= e.code < 500:
                raise WoltTokenRejected(f"{e.code}: {body}")
            raise RuntimeError(f"Wolt {e.code}")
    raise WoltTokenRejected(f"{last[0]}: {last[1]}")

def _wolt_jwt_claims(token):
    """Reads the payload of Wolt's access token (we received it directly from Wolt over HTTPS)."""
    import base64
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except Exception:
        return {}

def _wolt_save_tokens(cur, tok, venue_id=None, extra=None):
    expires = datetime.now(timezone.utc) + timedelta(seconds=int(tok.get("expires_in") or 3600))
    venue = venue_id or (_wolt_jwt_claims(tok.get("access_token", "")).get("integration") or {}).get("venue_id") or "default"
    cur.execute("""INSERT INTO wolt_connection (venue_id, access_token, refresh_token, expires_at, extra, status, last_error, refreshed_at)
                   VALUES (%s,%s,%s,%s,%s,'active',NULL,NOW())
                   ON CONFLICT (venue_id) DO UPDATE SET access_token = EXCLUDED.access_token,
                       refresh_token = EXCLUDED.refresh_token, expires_at = EXCLUDED.expires_at,
                       extra = COALESCE(EXCLUDED.extra, wolt_connection.extra), status = 'active', last_error = NULL,
                       refreshed_at = NOW(), updated_at = NOW();""",
                (venue, tok.get("access_token"), tok.get("refresh_token"), expires, json.dumps(extra) if extra else None))
    return venue

def _wolt_refresh(cur, conn, venue_id, refresh_token):
    """One refresh exchange, following Wolt's rules: the old refresh token is consumed by Wolt as soon as it
    sees the request, and re-sending a consumed token REVOKES the new pair. So:
      - 4xx: the token is dead -> mark the venue for reconnection, never retry.
      - network error / 5xx: unknown whether Wolt processed it -> retry once after a pause, then stop.
    The new pair is committed before anything else uses it."""
    import time as _t
    for attempt in (1, 2):
        try:
            tok = _wolt_token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})
            _wolt_save_tokens(cur, tok, venue_id)
            conn.commit()
            return tok["access_token"]
        except WoltTokenRejected as e:
            cur.execute("UPDATE wolt_connection SET status = 'reconnect', last_error = %s, updated_at = NOW() WHERE venue_id = %s;",
                        (str(e)[:300], venue_id))
            conn.commit()
            raise RuntimeError("החיבור לוולט פג. צריך לחבר מחדש מהפאנל (מוצרים ← חיבור לוולט).")
        except Exception as e:
            if attempt == 2:
                cur.execute("UPDATE wolt_connection SET last_error = %s, updated_at = NOW() WHERE venue_id = %s;", (str(e)[:300], venue_id))
                conn.commit()
                raise RuntimeError("וולט לא ענו לחידוש החיבור. ננסה שוב מאוחר יותר.")
            _t.sleep(3)

def wolt_access_token(venue_id):
    """A valid access token for the venue, refreshed when it is about to expire.
    Refreshes are serialised (process lock + row lock) so a refresh token is never sent twice."""
    with _wolt_refresh_lock:
        conn = get_conn(); cur = conn.cursor()
        try:
            cur.execute("SELECT access_token, refresh_token, expires_at, status FROM wolt_connection WHERE venue_id = %s FOR UPDATE;", (venue_id,))
            row = cur.fetchone()
            if not row:
                raise RuntimeError("החנות עוד לא מחוברת לוולט")
            access, refresh, expires, status = row
            if status != "active":
                raise RuntimeError("החיבור לוולט פג. צריך לחבר מחדש מהפאנל.")
            if access and expires and expires - datetime.now(timezone.utc) > timedelta(minutes=5):
                return access
            return _wolt_refresh(cur, conn, venue_id, refresh)
        finally:
            conn.rollback(); cur.close(); conn.close()

def run_wolt_token_maintenance():
    """Weekly refresh of every connected venue, so a quiet venue never reaches the 30-day expiry."""
    if not _wolt_oauth_configured():
        return
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT venue_id FROM wolt_connection WHERE status = 'active' AND "
                "COALESCE(refreshed_at, connected_at) < NOW() - make_interval(days => %s);", (WOLT_REFRESH_EVERY_DAYS,))
    venues = [r[0] for r in cur.fetchall()]
    cur.close(); conn.close()
    for v in venues:
        with _wolt_refresh_lock:
            conn = get_conn(); cur = conn.cursor()
            try:
                cur.execute("SELECT refresh_token, status FROM wolt_connection WHERE venue_id = %s FOR UPDATE;", (v,))
                r = cur.fetchone()
                if r and r[1] == "active":
                    _wolt_refresh(cur, conn, v, r[0])
                    print(f"[WOLT] scheduled refresh ok for venue {v}")
            except Exception as e:
                print(f"[WOLT] scheduled refresh failed for venue {v}: {e}")
            finally:
                conn.rollback(); cur.close(); conn.close()

async def _wolt_maintenance_loop():
    import asyncio
    await asyncio.sleep(180)
    while True:
        try:
            await asyncio.get_event_loop().run_in_executor(None, run_wolt_token_maintenance)
        except Exception as e:
            print(f"[WOLT] maintenance error: {e}")
        await asyncio.sleep(6 * 3600)

@app.get("/api/admin/wolt/status")
def wolt_status(sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT venue_id, expires_at, connected_at, status, last_error, refreshed_at FROM wolt_connection ORDER BY id;")
    venues = [{"venue_id": r[0], "token_expires": r[1].isoformat() if r[1] else None,
               "connected_at": r[2].isoformat() if r[2] else None, "status": r[3], "last_error": r[4],
               "refreshed_at": r[5].isoformat() if r[5] else None} for r in cur.fetchall()]
    cur.execute("SELECT COUNT(*), MAX(received_at) FROM wolt_events;")
    n, last = cur.fetchone()
    try:
        last_error = json.loads(_setting_get(cur, "wolt_last_error") or "null")
    except ValueError:
        last_error = None
    cur.close(); conn.close()
    return {"configured": _wolt_oauth_configured(), "environment": WOLT_ENV, "venues": venues, "last_error": last_error,
            "redirect_url": _wolt_redirect_uri(), "webhook_url": SITE_URL.rstrip("/") + "/api/wolt/webhook/orders",
            "webhook_secret_set": bool(WOLT_WEBHOOK_SECRET), "events": n, "last_event": last.isoformat() if last else None}

@app.post("/api/admin/wolt/connect")
def wolt_connect(sess: dict = Depends(require_admin)):
    """Builds the activation link. 'state' is random, single use and checked on the way back (CSRF protection)."""
    import urllib.parse
    if not _wolt_oauth_configured():
        raise HTTPException(status_code=400, detail="חסרים WOLT_CLIENT_ID ו-WOLT_CLIENT_SECRET ב-Railway")
    state = secrets.token_urlsafe(24)
    conn = get_conn(); cur = conn.cursor()
    _setting_set(cur, "wolt_oauth_state", json.dumps({"h": hashlib.sha256(state.encode()).hexdigest(),
                                                      "t": time_module.time(), "by": sess["user_id"]}))
    conn.commit(); cur.close(); conn.close()
    contact = _get_contact()
    q = {"client_id": WOLT_CLIENT_ID, "redirect_url": _wolt_redirect_uri(), "state": state,
         "venue_name": SITE_NAME, "venue_address": contact.get("address") or ""}
    return {"url": WOLT_INTEGRATE_URL + "?" + urllib.parse.urlencode(q)}

def _wolt_explain_error(raw):
    """Turns the token endpoint's answer into a hint the shop can act on. Wolt documents no error
    codes, so this goes by the standard OAuth error names that usually appear in the body."""
    r = raw.lower()
    if "invalid_client" in r or r.startswith("401"):
        return "פרטי החיבור (WOLT_CLIENT_ID או WOLT_CLIENT_SECRET) לא נכונים. בודקים ב-Railway שהם הועתקו בדיוק, בלי רווחים."
    if "redirect" in r:
        return "כתובת החזרה לא תואמת למה שנרשם אצל וולט."
    if "invalid_grant" in r or "expired" in r:
        return "קוד החיבור פג או כבר נוצל. לוחצים שוב על \"חיבור לוולט\" בפאנל."
    if "timed out" in r or "urlopen error" in r or "name or service" in r:
        return "לא הצלחנו להגיע לשרת של וולט. בודקים ש-WOLT_ENV מוגדר נכון ומנסים שוב."
    return "פרטים טכניים: " + raw[:160]

def _wolt_result_page(ok, text):
    color = "#2e7d32" if ok else "#c62828"
    return HTMLResponse(f'<!doctype html><html lang="he" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                        f'<title>חיבור לוולט</title><body style="font-family:Arial,sans-serif;background:#FFF8F5;color:#4A2E35;text-align:center;padding:40px 16px">'
                        f'<h2 style="color:{color}">{"✓ " if ok else ""}{_html_escape(text)}</h2>'
                        f'<p><a href="/admin.html" style="color:#E05276">חזרה לפאנל הניהול</a></p></body></html>',
                        status_code=200 if ok else 400)

@app.get(WOLT_REDIRECT_PATH)
def wolt_oauth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    """Wolt sends the shop back here after it approves (or declines) the connection."""
    if error:
        return _wolt_result_page(False, "החיבור לוולט בוטל או נדחה")
    conn = get_conn(); cur = conn.cursor()
    try:
        saved = json.loads(_setting_get(cur, "wolt_oauth_state") or "{}")
        good_state = (state and saved.get("h") and hmac.compare_digest(saved["h"], hashlib.sha256(state.encode()).hexdigest())
                      and time_module.time() - saved.get("t", 0) < 3600)
        if not good_state or not code:
            return _wolt_result_page(False, "הקישור לא תקף או שפג תוקפו. מתחילים שוב מהכפתור בפאנל הניהול.")
        _setting_set(cur, "wolt_oauth_state", "")          # the state works once
        conn.commit()
        try:
            # Exchange straight away: the code is single use and expires after an hour
            tok = _wolt_token_request({"grant_type": "authorization_code", "code": code, "redirect_uri": _wolt_redirect_uri()})
        except Exception as e:
            print(f"[WOLT] code exchange failed: {e}")
            reason = _wolt_explain_error(str(e))
            _setting_set(cur, "wolt_last_error", json.dumps({"at": datetime.now(timezone.utc).isoformat(), "reason": reason, "raw": str(e)[:300]}, ensure_ascii=False))
            conn.commit()
            return _wolt_result_page(False, "וולט לא אישרו את החיבור. " + reason)
        extra = {k: v for k, v in request.query_params.items() if k not in ("code", "state")}
        cur.execute("SELECT venue_id FROM wolt_connection;")
        previous = {r[0] for r in cur.fetchall()}
        venue = _wolt_save_tokens(cur, tok, None, extra or None)
        _setting_set(cur, "wolt_last_error", "")
        if previous - {venue} or not previous:
            # A different venue (e.g. moving from Wolt's test store to the real one): drop the old link and
            # anything still queued for it, so nothing meant for the test store reaches the real one, and
            # switch the daily full refresh off until availability has been imported from Wolt.
            cur.execute("DELETE FROM wolt_connection WHERE venue_id <> %s;", (venue,))
            cur.execute("DELETE FROM wolt_sync_queue;")
            cur.execute("DELETE FROM wolt_sync_removed;")
            _setting_set(cur, "wolt_site_is_source", "")
            _setting_set(cur, "wolt_venue_kind", "")
            for k in ("wolt_daily_full",):
                _setting_set(cur, k, "")
            _wolt_menu_job.clear(); _wolt_menu_job.update({"state": "idle"})
            cur.execute("DELETE FROM wolt_menu_cache;")
        conn.commit()
        _audit({"user_id": saved.get("by"), "name": None}, "wolt_connected", "wolt", None, {"venue": venue})
        return _wolt_result_page(True, "החנות חוברה לוולט בהצלחה")
    finally:
        cur.close(); conn.close()

def _wolt_signature_ok(request, raw):
    """Default: WOLT-SIGNATURE = hex HMAC-SHA256 of the exact raw body, keyed with our webhook secret.
    Wolt's documented alternative (opt-in on their side): a static "Authorization: Bearer <secret>"."""
    if not WOLT_WEBHOOK_SECRET:
        return None                                  # no secret configured: accepted, stored as unverified
    sig = (request.headers.get("wolt-signature") or "").strip().lower()
    if sig:
        expected = hmac.new(WOLT_WEBHOOK_SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, sig):
            return True
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer ") and hmac.compare_digest(auth[7:].strip(), WOLT_WEBHOOK_SECRET):
        return True
    _log_wolt_signature_failure(request, raw, sig)
    return False

def _log_wolt_signature_failure(request, raw, sig):
    """Explains a rejected notification in the log WITHOUT writing any secret: whether a signature
    came at all, and which key it was made with (ours, the OAuth client secret, or neither)."""
    try:
        def hx(key):
            return hmac.new(key.encode("utf-8"), raw, hashlib.sha256).hexdigest() if key else ""
        if not sig:
            what = "no WOLT-SIGNATURE header"
            if request.headers.get("authorization"):
                what += ", Authorization header present but not our secret"
        elif WOLT_CLIENT_SECRET and hmac.compare_digest(hx(WOLT_CLIENT_SECRET), sig):
            what = "signed with the OAuth client secret instead of the webhook secret"
        else:
            what = f"signature does not match our webhook secret (length {len(sig)})"
        names = sorted(h for h in request.headers.keys() if h.lower().startswith(("wolt", "x-")) or h.lower() == "authorization")
        print(f"[WOLT] webhook rejected: {what}; headers seen: {names}")
    except Exception as e:
        print(f"[WOLT] webhook rejected (could not diagnose: {e})")

@app.post("/api/wolt/webhook/orders")
async def wolt_order_webhook(request: Request):
    """Order notifications from Wolt. Verified, stored, answered 200 right away (Wolt retries only
    3 times in ~15 seconds, then the notification is lost). Duplicates are dropped by notification id."""
    ip = request.client.host if request.client else "?"
    _simple_rate_limit(_wolt_webhook_hits, ip, 600, 60, "Too many requests")
    raw = await request.body()
    if len(raw) > 1_000_000:
        raise HTTPException(status_code=413, detail="Payload too large")
    verified = _wolt_signature_ok(request, raw)
    if verified is False:
        raise HTTPException(status_code=401, detail="Bad signature")
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    order = body.get("order") if isinstance(body.get("order"), dict) else {}
    s = lambda v: str(v)[:120] if v not in (None, "") else None
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""INSERT INTO wolt_events (notification_id, event_type, order_id, status, venue_id, payload, verified)
                   VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (notification_id) DO NOTHING;""",
                (s(body.get("id")), s(body.get("type")), s(order.get("id")), s(order.get("status")), s(order.get("venue_id")),
                 raw.decode("utf-8", "replace")[:100_000], bool(verified)))
    is_new = cur.rowcount == 1 or not body.get("id")
    conn.commit(); cur.close(); conn.close()
    if is_new and order.get("id") and order.get("venue_id"):
        # Acknowledge first, work after: fetching the full order happens in the background
        threading.Thread(target=_wolt_sync_order, args=(str(order["id"]), str(order["venue_id"]), order.get("status")),
                         daemon=True).start()
    return {"ok": True}

# --- SKU format for Wolt ---
# Wolt asked for SKUs more distinctive than bare numbers: "BP-" + the site product id padded to 6 digits.
# ONLY this format links a Wolt item to a site product. The real Wolt menu already carries bare-number SKUs
# from elsewhere (one number on dozens of unrelated items), so a bare number must never be read as our id.
WOLT_SKU_PREFIX = "BP-"

def wolt_sku(pid):
    return f"{WOLT_SKU_PREFIX}{int(pid):06d}"

def _pid_from_sku(sku):
    s = str(sku or "").strip().upper()
    if s.startswith(WOLT_SKU_PREFIX) and s[len(WOLT_SKU_PREFIX):].isdigit():
        return int(s[len(WOLT_SKU_PREFIX):])
    return None

# --- Price and stock: site -> Wolt ---
# Wolt price = site price + 30%, rounded up to .00/.50/.90. Items are matched by SKU = our product id.
# Wolt allows one item update per venue per interval (default 15 minutes), so changes are queued
# (see the trigger on Products) and sent together; within the queue, only the latest state counts.
WOLT_ITEMS_BATCH = 1000
WOLT_DEFAULT_ITEM_INTERVAL_MIN = 15
# Wolt may allow several calls per window, but asked us to bundle as many changes as possible per call:
# never send more often than this, even when the venue's limit would allow it.
WOLT_MIN_SYNC_MINUTES = float(os.environ.get("WOLT_MIN_SYNC_MINUTES", "5"))
WOLT_DAILY_FULL_HOUR = 4          # Israel time: once a day, the price and availability of every product is resent

def _wolt_item_interval(cur, venue_id):
    """Minutes between item updates for this venue, read from Wolt's venue status (cached for an hour)."""
    key = f"wolt_item_interval_{venue_id}"
    try:
        cached = json.loads(_setting_get(cur, key) or "null")
    except ValueError:
        cached = None
    if cached and time_module.time() - cached.get("t", 0) < 3600:
        return cached["minutes"]
    minutes = WOLT_DEFAULT_ITEM_INTERVAL_MIN
    try:
        st = _wolt_api("GET", f"/venues/{venue_id}/status", venue_id) or {}
        rl = (((st.get("venue_config") or {}).get("rate_limit_settings") or {}).get("itemsUpdate") or {})
        if rl.get("limit") and rl.get("refresh_rate_in_minutes"):
            minutes = max(0.1, float(rl["refresh_rate_in_minutes"]) / float(rl["limit"]))
    except Exception as e:
        print(f"[WOLT] venue status unavailable, using {minutes} min: {e}")
    _setting_set(cur, key, json.dumps({"t": time_module.time(), "minutes": minutes}))
    return minutes

def _wolt_venue_kind(cur):
    """'retail' or 'restaurant', learned from the item types on fetched orders; unknown until the first order.
    Retail shows sold-out items as out of stock (in_stock); restaurants can only hide them (enabled)."""
    return _setting_get(cur, "wolt_venue_kind") or ""

def run_wolt_item_sync(force=False):
    """Sends queued price/stock changes to every connected venue, respecting Wolt's rate limit."""
    if not _wolt_oauth_configured():
        return None
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute("SELECT venue_id FROM wolt_connection WHERE status = 'active';")
        venues = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT (SELECT COUNT(*) FROM wolt_sync_queue) + (SELECT COUNT(*) FROM wolt_sync_removed);")
        if not venues or cur.fetchone()[0] == 0:
            return None
        if _setting_get(cur, "wolt_sync_paused") == "1":
            return None     # paused by the admin: changes stay queued and go out when resumed
        kind = _wolt_venue_kind(cur)
        result = None
        for venue in venues:
            state = json.loads(_setting_get(cur, f"wolt_items_state_{venue}") or "{}")
            interval = max(_wolt_item_interval(cur, venue), WOLT_MIN_SYNC_MINUTES)
            conn.commit()
            next_ok = max(state.get("last_sent", 0) + interval * 60, state.get("retry_after", 0))
            if not force and time_module.time() < next_ok:
                continue
            cur.execute("""SELECT q.product_id, q.queued_at, p.price, p.stock_quantity, q.with_price, p.hidden FROM wolt_sync_queue q
                           JOIN Products p ON p.id = q.product_id ORDER BY q.queued_at LIMIT %s;""", (WOLT_ITEMS_BATCH,))
            rows = cur.fetchall()
            cur.execute("SELECT sku, queued_at FROM wolt_sync_removed ORDER BY queued_at LIMIT %s;", (WOLT_ITEMS_BATCH,))
            removed = cur.fetchall()
            if not rows and not removed:
                continue
            data = [{"sku": wolt_sku(sku) if str(sku).isdigit() else sku, "enabled": False,
                     **({"in_stock": False} if kind == "retail" else {})} for sku, _ in removed]
            for pid, _, price, stock, with_price, hidden in rows:
                item = {"sku": wolt_sku(pid)}
                if with_price and price and float(price) > 0:
                    item["price"] = int(round(invoice_ai.wolt_price_from_site(float(price)) * 100))
                if hidden:
                    item["enabled"] = False                    # inactive on the site = inactive on Wolt
                elif kind == "retail":
                    item.update({"enabled": True, "in_stock": (stock or 0) > 0})
                else:
                    item["enabled"] = (stock or 0) > 0
                data.append(item)
            try:
                _wolt_api("PATCH", f"/venues/{venue}/items", venue, {"data": data})
                # Remove only what was sent and hasn't changed again since
                for pid, queued_at, *_ in rows:
                    cur.execute("DELETE FROM wolt_sync_queue WHERE product_id = %s AND queued_at = %s;", (pid, queued_at))
                for item in data:
                    pid = _pid_from_sku(item.get("sku"))
                    if pid is not None and "enabled" in item:
                        cur.execute("""INSERT INTO wolt_sync_sent (product_id, sent_at, price_cents, enabled, in_stock)
                                       VALUES (%s, NOW(), %s, %s, %s)
                                       ON CONFLICT (product_id) DO UPDATE SET sent_at = NOW(),
                                           price_cents = COALESCE(EXCLUDED.price_cents, wolt_sync_sent.price_cents),
                                           enabled = EXCLUDED.enabled, in_stock = EXCLUDED.in_stock;""",
                                    (pid, item.get("price"), item.get("enabled"), item.get("in_stock")))
                for sku, queued_at in removed:
                    cur.execute("DELETE FROM wolt_sync_removed WHERE sku = %s AND queued_at = %s;", (sku, queued_at))
                state.update({"last_sent": time_module.time(), "last_count": len(data), "last_error": None, "retry_after": 0})
                result = {"sent": len(data)}
            except WoltApiError as e:
                state["last_error"] = f"{e.code}: {e.detail[:150]}"
                if e.code == 429:
                    state["retry_after"] = time_module.time() + 15 * 60     # Wolt's window; never retry a 429 at once
                else:
                    state["retry_after"] = time_module.time() + interval * 60
                result = {"error": state["last_error"]}
            except Exception as e:
                state["last_error"] = str(e)[:150]
                state["retry_after"] = time_module.time() + 5 * 60
                result = {"error": state["last_error"]}
            _setting_set(cur, f"wolt_items_state_{venue}", json.dumps(state))
            conn.commit()
        return result
    finally:
        cur.close(); conn.close()

def _wolt_daily_full_refresh():
    """Once a day (early morning, Israel time) queue every product, so Wolt gets a full availability update."""
    now = datetime.now(ZoneInfo("Asia/Jerusalem"))
    if now.hour < WOLT_DAILY_FULL_HOUR or not _wolt_oauth_configured():
        return
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute("SELECT COUNT(*) FROM wolt_connection WHERE status = 'active';")
        if cur.fetchone()[0] == 0 or _setting_get(cur, "wolt_daily_full") == now.date().isoformat():
            return
        # Only once the site is the agreed source of truth (after availability was imported from Wolt, or the
        # admin sent everything): otherwise a full refresh would overwrite Wolt's up-to-date stock with old data.
        if _setting_get(cur, "wolt_site_is_source") != "1" or _setting_get(cur, "wolt_sync_paused") == "1":
            return
        _setting_set(cur, "wolt_daily_full", now.date().isoformat())
        cur.execute("INSERT INTO wolt_sync_queue (product_id, with_price) SELECT id, FALSE FROM Products ON CONFLICT (product_id) DO UPDATE SET queued_at = NOW();")
        conn.commit()
        print(f"[WOLT] daily full refresh queued {cur.rowcount} products")
    finally:
        cur.close(); conn.close()

async def _wolt_items_loop():
    import asyncio
    await asyncio.sleep(90)
    while True:
        try:
            await asyncio.get_event_loop().run_in_executor(None, _wolt_daily_full_refresh)
            await asyncio.get_event_loop().run_in_executor(None, run_wolt_item_sync)
        except Exception as e:
            print(f"[WOLT] item sync error: {e}")
        await asyncio.sleep(60)

class WoltPauseBody(BaseModel):
    paused: bool

@app.post("/api/admin/wolt/sync-pause")
def wolt_sync_pause(body: WoltPauseBody, sess: dict = Depends(require_admin)):
    """Stops (or resumes) everything the site sends to Wolt: price/stock changes and the daily full update.
    While paused, changes stay queued."""
    conn = get_conn(); cur = conn.cursor()
    _setting_set(cur, "wolt_sync_paused", "1" if body.paused else "")
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "wolt_sync_paused" if body.paused else "wolt_sync_resumed", "wolt", None, None)
    return {"paused": body.paused}

@app.get("/api/admin/wolt/sync-status")
def wolt_sync_status(sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT (SELECT COUNT(*) FROM wolt_sync_queue) + (SELECT COUNT(*) FROM wolt_sync_removed);")
    queued = cur.fetchone()[0]
    cur.execute("SELECT venue_id FROM wolt_connection WHERE status = 'active' ORDER BY id LIMIT 1;")
    r = cur.fetchone()
    state, interval = {}, WOLT_DEFAULT_ITEM_INTERVAL_MIN
    if r:
        state = json.loads(_setting_get(cur, f"wolt_items_state_{r[0]}") or "{}")
        cached = json.loads(_setting_get(cur, f"wolt_item_interval_{r[0]}") or "null")
        if cached:
            interval = cached["minutes"]
    kind = _wolt_venue_kind(cur)
    site_is_source = _setting_get(cur, "wolt_site_is_source") == "1"
    paused = _setting_get(cur, "wolt_sync_paused") == "1"
    cur.close(); conn.close()
    interval = max(interval, WOLT_MIN_SYNC_MINUTES)
    nxt = max(state.get("last_sent", 0) + interval * 60, state.get("retry_after", 0))
    return {"queued": queued, "interval_minutes": interval, "venue_kind": kind or None, "site_is_source": site_is_source, "paused": paused,
            "last_sent": datetime.fromtimestamp(state["last_sent"], timezone.utc).isoformat() if state.get("last_sent") else None,
            "last_count": state.get("last_count"), "last_error": state.get("last_error"),
            "next_send": datetime.fromtimestamp(nxt, timezone.utc).isoformat() if nxt > time_module.time() else None}

def build_wolt_sku_rows(df, cur, exclude_ids=()):
    """Pairs each Wolt item (from Wolt's Excel export, 'offers' sheet) with a site product, whose id is the SKU.
    Order of trust: same barcode (GTIN); same name (for repeated names, paired one-to-one by the closest
    price, since site prices were set from Wolt's price / 1.3); otherwise a near-certain name match, marked
    for checking; otherwise no match. Returns (rows, summary)."""
    import difflib
    import re
    def key(n):
        # Same name for matching: ignore emojis, punctuation and spacing ("😍 מגנום" == "מגנום")
        return " ".join(re.sub(r"[^\w\s]", " ", str(n)).lower().split())
    cur.execute("SELECT id, name, price, barcode FROM Products;")
    products = [{"id": r[0], "name": r[1], "price": float(r[2]), "barcode": r[3]} for r in cur.fetchall()]
    by_barcode = {p["barcode"]: p for p in products if p["barcode"]}
    by_name = defaultdict(list)
    for p in products:
        by_name[key(p["name"])].append(p)
    used = set(exclude_ids)          # site products already linked to a Wolt item
    rows = []
    def cat_key(c):
        return key(str(c).split("::")[0].replace("_", " "))
    item_cats = defaultdict(set)
    if "category_id" in df.columns:
        for _, r in df.iterrows():
            c = str(r.get("category_id") or "")
            if c and c.lower() != "nan":
                item_cats[str(r.get("id") or "").strip()].add(cat_key(c))
    cur.execute("""SELECT p.id, c.name FROM Products p JOIN Categories c ON c.id = p.category_id
                   UNION SELECT pc.product_id, c.name FROM product_categories pc JOIN Categories c ON c.id = pc.category_id;""")
    site_cats = defaultdict(set)
    for pid, cname in cur.fetchall():
        site_cats[pid].add(key(cname))
    offers, seen_ids = [], set()
    for _, r in df.iterrows():
        name = str(r.get("name") or "").strip()
        if not name or name.lower() == "nan":
            continue
        wid = str(r.get("id") or "").strip()
        if wid in seen_ids:            # the same item listed under several categories
            continue
        seen_ids.add(wid)
        gtin = str(r.get("gtin") or "").strip()
        gtin = "" if gtin.lower() == "nan" else gtin.split(".")[0]
        try:
            price = float(r.get("price"))
        except (TypeError, ValueError):
            price = None
        offers.append({"wolt_id": wid, "name": name, "gtin": gtin, "price": price, "cats": item_cats.get(wid, set())})

    def take(offer, product, how):
        used.add(product["id"])
        rows.append({**{k: v for k, v in offer.items() if k != "cats"}, "sku": product["id"], "site_name": product["name"],
                     "site_price": product["price"], "match": how})

    pending = []
    for o in offers:                                     # 1. barcode
        p = by_barcode.get(o["gtin"]) if o["gtin"] else None
        if p and p["id"] not in used:
            take(o, p, "barcode")
        else:
            pending.append(o)
    # Which price scale does this site use: the same as Wolt's, or Wolt's / 1.3? Decide once, from products
    # whose name is unique on both sides, rather than per product (35 x 1.3 = 45.50 made two different
    # products look equally right).
    same = scaled = 0
    for o in pending:
        c = by_name.get(key(o["name"]), [])
        if o["price"] and len(c) == 1:
            sp = c[0]["price"]
            same += abs(sp - o["price"]) < 0.05
            scaled += abs(sp * 1.3 - o["price"]) / o["price"] < 0.05
    factor = 1.3 if scaled > same else 1.0
    rest = []
    groups = defaultdict(list)
    for o in pending:
        groups[key(o["name"])].append(o)
    for k, group in groups.items():                      # 2. exact name, paired by closest price
        cands = [p for p in by_name.get(k, []) if p["id"] not in used]
        if (len(group) > 1 or len(cands) > 1) and any(o["price"] is None for o in group):
            # Several products share this name and the file has no prices. If the site's candidates are identical
            # (same price), any pairing is right. Otherwise try the category; whatever stays unclear goes to a person.
            if len({round(p["price"], 2) for p in cands}) <= 1:
                for o, p in zip(sorted(group, key=lambda x: x["wolt_id"]), sorted(cands, key=lambda x: x["id"])):
                    take(o, p, "name")
            else:
                for o in group:
                    scores = [(len(o.get("cats", set()) & site_cats.get(p["id"], set())), p) for p in cands if p["id"] not in used]
                    scores.sort(key=lambda x: -x[0])
                    if scores and scores[0][0] > 0 and (len(scores) == 1 or scores[1][0] < scores[0][0]):
                        take(o, scores[0][1], "name")
            done_ids = {r["wolt_id"] for r in rows}
            left = [p for p in cands if p["id"] not in used]
            for o in group:
                if o["wolt_id"] not in done_ids:
                    rows.append({**o, "sku": None, "site_name": " / ".join(f'{p["name"]} ({wolt_sku(p["id"])}, ₪{p["price"]:.2f})' for p in left) or None,
                                 "site_price": None, "match": "ambiguous" if left else "none"})
            continue
        pairs = []
        for o in group:
            for p in cands:
                # Site prices may equal Wolt's or be Wolt's / 1.3, depending on how they were imported: use whichever fits
                diff = abs(p["price"] * factor - o["price"]) / max(o["price"], 0.01) if o["price"] is not None else 0
                pairs.append((diff, o["wolt_id"], o, p))
        pairs.sort(key=lambda x: (x[0], x[1]))
        done = set()
        for _, _, o, p in pairs:
            if o["wolt_id"] in done or p["id"] in used:
                continue
            take(o, p, "name"); done.add(o["wolt_id"])
        rest += [o for o in group if o["wolt_id"] not in done]
    free = [p for p in products if p["id"] not in used]
    for o in rest:                                       # 3. near-certain fuzzy match, to be checked
        best, best_p = 0.0, None
        n = o["name"].lower()
        for p in free:
            if p["id"] in used:
                continue
            sc = difflib.SequenceMatcher(None, n, p["name"].lower()).ratio()
            if sc > best:
                best, best_p = sc, p
        if best_p is not None and best >= 0.9:
            take(o, best_p, "similar")
        else:
            rows.append({**o, "sku": None, "site_name": None, "site_price": None, "match": "none"})
    summary = {"total": len(rows), "barcode": sum(r["match"] == "barcode" for r in rows),
               "name": sum(r["match"] == "name" for r in rows), "similar": sum(r["match"] == "similar" for r in rows),
               "ambiguous": sum(r["match"] == "ambiguous" for r in rows), "none": sum(r["match"] == "none" for r in rows)}
    return rows, summary

@app.post("/api/admin/wolt/sku-file")
async def wolt_sku_file(file: UploadFile = File(...), sess: dict = Depends(require_admin)):
    """Builds an Excel file for Wolt: each Wolt item id with the SKU (= site product id) to set on it."""
    import io, pandas as pd
    from fastapi.responses import Response
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    data = await file.read(15 * 1024 * 1024 + 1)
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="הקובץ גדול מדי")
    # Wolt has several exports. Any sheet with the item "id" and "name" columns works: "offers" (full export,
    # with prices) is preferred, otherwise e.g. "category_item_sequences" (one row per item per category).
    try:
        sheets = pd.read_excel(io.BytesIO(data), sheet_name=None)
    except Exception:
        raise HTTPException(status_code=400, detail="לא הצלחתי לפתוח את הקובץ. צריך קובץ אקסל (xlsx) שהורד מוולט")
    usable = {n: d for n, d in sheets.items() if {"id", "name"} <= {str(c).strip() for c in d.columns}}
    if not usable:
        raise HTTPException(status_code=400, detail="בקובץ אין גיליון עם העמודות id ו-name של המוצרים בוולט. "
                                                    "שמות הגיליונות בקובץ: " + ", ".join(map(str, sheets.keys())))
    name = "offers" if "offers" in usable else max(usable, key=lambda n: len(usable[n]))
    df = usable[name]
    df.columns = [str(c).strip() for c in df.columns]
    conn = get_conn(); cur = conn.cursor()
    rows, summary = build_wolt_sku_rows(df, cur)
    cur.close(); conn.close()

    wb = Workbook()
    ws = wb.active; ws.title = "sku_for_wolt"
    ws.append(["wolt_item_id", "item_name", "gtin", "sku"])
    for r in rows:
        if r["sku"] is not None and r["match"] in ("barcode", "name"):
            ws.append([r["wolt_id"], r["name"], r["gtin"] or None, wolt_sku(r["sku"])])
    ws2 = wb.create_sheet("לבדיקה")
    ws2.append(["wolt_item_id", "שם בוולט", "מחיר בוולט", "SKU מוצע", "מוצר באתר (או אפשרויות)", "מחיר באתר", "מצב"])
    label = {"similar": "שם דומה – לבדוק", "none": "לא נמצא באתר",
             "ambiguous": "כמה מוצרים באותו שם – לבחור SKU מהאפשרויות"}
    fill = {"similar": PatternFill("solid", fgColor="FFF3CD"), "none": PatternFill("solid", fgColor="F8D7DA"),
            "ambiguous": PatternFill("solid", fgColor="DCEBFF")}
    for r in rows:
        if r["match"] in ("similar", "none", "ambiguous"):
            ws2.append([r["wolt_id"], r["name"], r["price"], wolt_sku(r["sku"]) if r["sku"] else None, r["site_name"], r["site_price"], label[r["match"]]])
            for c in ws2[ws2.max_row]:
                c.fill = fill[r["match"]]
    for sheet in (ws, ws2):
        for c in sheet[1]:
            c.font = Font(bold=True)
        for col in sheet.columns:
            sheet.column_dimensions[col[0].column_letter].width = min(60, max(12, max(len(str(c.value or "")) for c in col) + 2))
    if ws2.max_row == 1:
        wb.remove(ws2)
    buf = io.BytesIO(); wb.save(buf)
    _audit(sess, "wolt_sku_file", "wolt", None, summary)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="bake-party-sku-for-wolt.xlsx"',
                             "X-Summary": json.dumps(summary), "Access-Control-Expose-Headers": "X-Summary", "Cache-Control": "no-store"})

from catalog_audit import name_key as _name_key

# --- Reading the menu back from Wolt: check the SKUs Wolt set, and complete the missing ones ---
_wolt_menu_job = {"state": "idle"}           # idle | running | ready | error (one at a time)
WOLT_MENU_WINDOW = 15 * 60                    # Wolt allows reading the menu about once per 15 minutes
_wolt_menu_loaded = False

def _wolt_menu():
    """The menu job, restored from the database after a restart (a deploy would otherwise lose it)."""
    global _wolt_menu_loaded
    if not _wolt_menu_loaded:
        _wolt_menu_loaded = True
        if _wolt_menu_job.get("state") == "idle":
            try:
                conn = get_conn(); cur = conn.cursor()
                cur.execute("SELECT data FROM wolt_menu_cache WHERE id = 1;")
                r = cur.fetchone(); cur.close(); conn.close()
                d = json.loads(r[0]) if r else None
                # A check saved before sold-out items were read correctly has wrong availability: drop it
                if d and "linked_sold_out" not in (d.get("summary") or {}):
                    d = None
                if d:
                    d["wolt_skus"] = set(d.get("wolt_skus") or [])
                    d["wolt_names"] = set(d.get("wolt_names") or [])
                    d["wolt_avail"] = {int(k): v for k, v in (d.get("wolt_avail") or {}).items()}
                    _wolt_menu_job.update(d)
            except Exception as e:
                print(f"[WOLT] restoring the last menu check failed: {e}")
    return _wolt_menu_job

def _json_sets(o):
    """json.dumps fallback: a set inside the menu check result (e.g. in a check's details) is saved as a list."""
    if isinstance(o, (set, frozenset)):
        try:
            return sorted(o)
        except TypeError:
            return list(o)
    raise TypeError(f"{type(o).__name__} is not JSON serializable")

def _wolt_menu_save():
    j = _wolt_menu()
    d = {k: v for k, v in j.items() if k not in ("wolt_skus", "wolt_names", "wolt_avail")}
    d.update({"wolt_skus": sorted(j.get("wolt_skus") or []), "wolt_names": sorted(j.get("wolt_names") or []),
              "wolt_avail": {str(k): v for k, v in (j.get("wolt_avail") or {}).items()}})
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("""INSERT INTO wolt_menu_cache (id, data, at) VALUES (1, %s, NOW())
                       ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data, at = NOW();""",
                    (json.dumps(d, ensure_ascii=False, default=_json_sets),))
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print(f"[WOLT] saving the menu check failed: {e}")

def _wolt_menu_requested(cur=None):
    """When the menu was last requested from Wolt (epoch seconds), kept across restarts."""
    own = cur is None
    if own:
        conn = get_conn(); cur = conn.cursor()
    try:
        v = _setting_get(cur, "wolt_menu_requested_at")
        return float(v) if v else 0.0
    finally:
        if own:
            cur.close(); conn.close()

def _wolt_menu_wait_text(seconds):
    mins = max(1, int((seconds + 59) // 60))
    at = (datetime.now(ISRAEL_TZ) + timedelta(seconds=seconds)).strftime("%H:%M")
    return (f"וולט מאפשרים לקרוא את התפריט פעם ברבע שעה. אפשר לנסות שוב בעוד {mins} דקות (בערך ב-{at})."
            + (" בינתיים מוצגת הבדיקה הקודמת." if _wolt_menu_job.get("summary") else ""))

def _wolt_forced_out(mode):
    """Wolt writes inventory_mode in capitals in the API ("FORCED_OUT_OF_STOCK"), and in lower case in its
    Excel export. Compare without case, so a sold-out item is never read as in stock."""
    return str(mode or "").strip().lower() == "forced_out_of_stock"

def _wolt_item_available(it):
    """An item read from Wolt's menu is available unless it is disabled, disabled until a future time,
    or marked sold out (inventory_mode FORCED_OUT_OF_STOCK)."""
    en = it.get("enabled")
    if isinstance(en, dict):
        if en.get("enabled") is False:
            return False
        after = en.get("after")
        if after:
            try:
                if datetime.fromisoformat(str(after).replace("Z", "+00:00")) > datetime.now(timezone.utc):
                    return False
            except ValueError:
                pass
    elif en is False:
        return False
    if it.get("in_stock") is False:
        return False
    return not _wolt_forced_out(it.get("inventory_mode"))

def _wolt_text(translations):
    if isinstance(translations, list) and translations:
        he = next((t.get("value") for t in translations if t.get("lang") == "he"), None)
        return he or translations[0].get("value") or ""
    return str(translations or "")

def _wolt_fetch_menu(venue_id):
    """GET /v2/venues/{id}/menu is asynchronous: it returns a resource_url to poll until READY."""
    import urllib.request, urllib.error
    start = _wolt_api("GET", f"/v2/venues/{venue_id}/menu", venue_id) or {}
    url = start.get("resource_url")
    if not url:
        raise RuntimeError("וולט לא החזירו כתובת לתפריט")
    import urllib.parse
    # The resource_url may be on Wolt's API (needs our token) or a pre-signed download link on a storage
    # server (rejects an extra Authorization header, typically with 400). Start with what the host suggests,
    # and switch once if the other way is the one that works.
    same_host = urllib.parse.urlparse(url).netloc == urllib.parse.urlparse(WOLT_API_BASE).netloc
    with_auth = same_host
    switched = False
    for _ in range(90):                          # up to ~4.5 minutes
        time_module.sleep(3)
        headers = {"Accept": "application/json"}
        if with_auth:
            headers["Authorization"] = f"Bearer {wolt_access_token(venue_id)}"
        try:
            res = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30).read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            print(f"[WOLT] menu poll {e.code} ({'with' if with_auth else 'without'} token) {urllib.parse.urlparse(url).netloc}: {detail}")
            if e.code in (400, 401, 403) and not switched:
                with_auth, switched = not with_auth, True
                continue
            raise RuntimeError(f"וולט החזירו שגיאה {e.code} בקריאת התפריט: {detail[:120]}")
        if res.get("status") == "READY":
            return res.get("menu") or {}
        if res.get("status") == "ERROR":
            raise RuntimeError("וולט לא הצליחו להכין את התפריט: " + str(res.get("error") or "")[:150])
    raise RuntimeError("וולט לא סיימו להכין את התפריט בזמן. נסו שוב בעוד כמה דקות.")

def analyze_wolt_menu(menu, cur):
    """Returns (checks, completion_rows, summary).
    checks: Wolt items that already have a SKU, with anything suspicious about the link.
    completion_rows: Wolt items without a SKU, matched like the SKU file (now with Wolt's prices)."""
    import difflib, pandas as pd
    cur.execute("SELECT id, name, price FROM Products;")
    site = {r[0]: {"name": r[1], "price": float(r[2])} for r in cur.fetchall()}
    cat_names = {}
    for c in menu.get("categories") or []:
        for b in c.get("item_bindings") or []:
            cat_names.setdefault(b.get("item_id"), []).append(f'{_wolt_text(c.get("name"))}::{c.get("id")}')
    checks, missing, linked, foreign_skus = [], [], set(), {}
    for it in menu.get("items") or []:
        prod = it.get("product") or {}
        name = _wolt_text(prod.get("name")).strip()
        price = (it.get("price") or 0) / 100 if it.get("price") is not None else None
        sku = str(prod.get("sku") or "").strip()
        if _pid_from_sku(sku) is None:
            # No SKU, or someone else's (e.g. a bare number already on Wolt): needs one of ours, BP-...
            if sku:
                foreign_skus[it.get("id")] = sku
            for c in cat_names.get(it.get("id"), [None]):
                missing.append({"id": it.get("id"), "name": name, "price": price, "gtin": prod.get("gtin") or "", "category_id": c or ""})
            continue
        problems = []
        pid = _pid_from_sku(sku)
        p = site.get(pid)
        if not p:
            problems.append("ה-SKU לא קיים באתר")
        else:
            linked.add(pid)
            sim = difflib.SequenceMatcher(None, name.lower(), p["name"].lower()).ratio()
            if sim < 0.6:
                problems.append(f"שם שונה ({round(sim * 100)}% דמיון)")
            if price and p["price"] > 0:
                off = min(abs(p["price"] - price), abs(invoice_ai.wolt_price_from_site(p["price"]) - price)) / price
                if off > 0.15:
                    problems.append("מחיר שונה")
        checks.append({"wolt_id": it.get("id"), "name": name, "price": price, "sku": sku,
                       "site_name": p["name"] if p else None, "site_price": p["price"] if p else None, "problems": problems})
    completion, comp_summary = [], {}
    if missing:
        completion, comp_summary = build_wolt_sku_rows(pd.DataFrame(missing), cur, exclude_ids=linked)
    for r in completion:
        r["foreign_sku"] = foreign_skus.get(r.get("wolt_id"))
    summary = {"not_on_site": sum(1 for r in completion if r["match"] == "none"),
               "items": len(menu.get("items") or []), "with_sku": len(checks), "foreign_sku": len(foreign_skus),
               "suspicious": sum(1 for c in checks if c["problems"]), "without_sku": comp_summary.get("total", 0),
               "completable": comp_summary.get("barcode", 0) + comp_summary.get("name", 0),
               "to_check": comp_summary.get("similar", 0) + comp_summary.get("ambiguous", 0) + comp_summary.get("none", 0)}
    return checks, completion, summary

def _wolt_duplicates(items):
    """Wolt items that share a name, and SKUs used by more than one Wolt item.
    Same name: only one of them can be on the site under that name (the others were skipped by the
    import), so each needs its own site product and SKU, or is a duplicate to remove on Wolt.
    Same SKU: one site product updates all of them together."""
    by_name, by_sku = defaultdict(list), defaultdict(list)
    for wid, it in items.items():
        if it.get("name"):
            by_name[_name_key(it["name"])].append((wid, it))
        if it.get("pid") is not None:
            by_sku[it["pid"]].append((wid, it))
    out = []
    for key, group in by_name.items():
        if len(group) > 1:
            for wid, it in group:
                out.append({"kind": "name", "group": key, "wolt_id": wid, **it})
    for pid, group in by_sku.items():
        if len(group) > 1:
            for wid, it in group:
                out.append({"kind": "sku", "group": pid, "wolt_id": wid, **it})
    return out

def _wolt_menu_job_run(venue_id, user_id, previous=None):
    try:
        try:
            menu = _wolt_fetch_menu(venue_id)
        except WoltApiError as e:
            if e.code != 429:
                raise
            # Too soon for Wolt: keep the previous result, and say when it can be tried again
            before = (previous or {}).get("requested_before") or 0
            wait = max(60.0, WOLT_MENU_WINDOW - (time_module.time() - before)) if before else WOLT_MENU_WINDOW
            if previous and previous.get("summary"):
                _wolt_menu_job.clear(); _wolt_menu_job.update(previous)
            else:
                _wolt_menu_job.update({"state": "error"})
            _wolt_menu_job.update({"notice": _wolt_menu_wait_text(wait), "retry_at": time_module.time() + wait})
            if not previous or not previous.get("summary"):
                _wolt_menu_job["error"] = _wolt_menu_job["notice"]
            return
        conn = get_conn(); cur = conn.cursor()
        checks, completion, summary = analyze_wolt_menu(menu, cur)
        cur.close(); conn.close()
        # Keep what's on Wolt (SKUs and names) for the "new products for Wolt" export
        skus, names = set(), set()
        for it in menu.get("items") or []:
            prod = it.get("product") or {}
            if _pid_from_sku(prod.get("sku")) is not None:
                skus.add(_pid_from_sku(prod.get("sku")))
            names.add(_name_key(_wolt_text(prod.get("name"))))
        # Availability on Wolt for every item linked by SKU (for "import availability from Wolt")
        avail = {}
        for it in menu.get("items") or []:
            pid = _pid_from_sku((it.get("product") or {}).get("sku"))
            if pid is not None:
                avail[pid] = _wolt_item_available(it)
        # Details of every Wolt item, for "import products that are on Wolt but not on the site"
        cats_of = defaultdict(list)
        for c in menu.get("categories") or []:
            for b in c.get("item_bindings") or []:
                cats_of[b.get("item_id")].append(_wolt_text(c.get("name")))
        details = {}
        for it in menu.get("items") or []:
            prod = it.get("product") or {}
            en = it.get("enabled")
            details[it.get("id")] = {
                "pid": _pid_from_sku(prod.get("sku")),
                "name": _wolt_text(prod.get("name")).strip(), "description": _wolt_text(prod.get("description")).strip(),
                "price": (it.get("price") or 0) / 100, "image": prod.get("image_url") or None,
                "gtin": "".join(ch for ch in str(prod.get("gtin") or "") if ch.isdigit()) or None,
                "weight": prod.get("weight_in_grams"), "units": prod.get("number_of_units"),
                "available": _wolt_item_available(it),
                "inventory_mode": it.get("inventory_mode"), "enabled_raw": it.get("enabled"),
                "categories": cats_of.get(it.get("id"), [])}
        dups = _wolt_duplicates(details)
        summary["dup_names"] = len({d["group"] for d in dups if d["kind"] == "name"})
        summary["dup_skus"] = len({d["group"] for d in dups if d["kind"] == "sku"})
        summary["linked_sold_out"] = sum(1 for v in avail.values() if not v)
        summary["linked_available"] = sum(1 for v in avail.values() if v)
        # Products that became linked on Wolt since the last check (e.g. new products the rep just added):
        # their stock changes were sent before Wolt had them, so send their availability now. Wolt often
        # adds new items as inactive; this switches them on (or marks them sold out) to match the site.
        before = set((previous or {}).get("wolt_skus") or [])
        newly = sorted(pid for pid in skus if pid not in before) if before else []
        if newly:
            try:
                conn = get_conn(); cur = conn.cursor()
                cur.execute("""INSERT INTO wolt_sync_queue (product_id, queued_at, with_price)
                               SELECT id, NOW(), FALSE FROM Products WHERE id = ANY(%s)
                               ON CONFLICT (product_id) DO UPDATE SET queued_at = NOW();""", (newly,))
                conn.commit(); cur.close(); conn.close()
            except Exception as e:
                print(f"[WOLT] queueing newly linked products failed: {e}")
        summary["newly_linked"] = len(newly)
        _wolt_menu_job.update({"wolt_skus": skus, "wolt_names": names, "wolt_avail": avail, "wolt_items": details})
        _wolt_menu_job.update({"state": "ready", "checks": checks, "completion": completion, "summary": summary,
                               "at": time_module.time()})
        _wolt_menu_save()
        _audit({"user_id": user_id, "name": None}, "wolt_menu_check", "wolt", None, summary)
    except Exception as e:
        _wolt_menu_job.update({"state": "error", "error": str(e)[:300], "at": time_module.time()})

@app.post("/api/admin/wolt/menu-check")
def wolt_menu_check_start(sess: dict = Depends(require_admin)):
    """Starts reading the venue's menu from Wolt (Wolt allows this about once per 15 minutes)."""
    j = _wolt_menu()
    if j.get("state") == "running":
        return {"state": "running"}
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT venue_id FROM wolt_connection WHERE status = 'active' ORDER BY id LIMIT 1;")
    r = cur.fetchone()
    last = _wolt_menu_requested(cur)
    if not r:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="החנות לא מחוברת לוולט")
    wait = WOLT_MENU_WINDOW - (time_module.time() - last)
    if wait > 0:
        # Too soon to ask Wolt again: show the last result (if any) and when to try again
        cur.close(); conn.close()
        j.pop("error", None) if j.get("summary") else None
        j.update({"notice": _wolt_menu_wait_text(wait), "retry_at": time_module.time() + wait})
        if not j.get("summary"):
            j.update({"state": "error", "error": j["notice"]})
        return {"state": j["state"], "cached": True, "notice": j["notice"]}
    _setting_set(cur, "wolt_menu_requested_at", str(time_module.time()))
    conn.commit(); cur.close(); conn.close()
    previous = dict(j, requested_before=last) if j.get("state") == "ready" else {"requested_before": last}
    j.clear(); j.update({"state": "running", "at": time_module.time()})
    threading.Thread(target=_wolt_menu_job_run, args=(r[0], sess["user_id"], previous), daemon=True).start()
    return {"state": "running"}

@app.get("/api/admin/wolt/menu-check")
def wolt_menu_check_status(sess: dict = Depends(require_admin)):
    j = _wolt_menu()
    out = {"state": j.get("state", "idle"), "error": j.get("error"), "summary": j.get("summary")}
    if j.get("at"):
        out["at"] = datetime.fromtimestamp(j["at"], timezone.utc).isoformat()
    if j.get("notice") and j.get("retry_at", 0) > time_module.time():
        out["notice"] = j["notice"]
    return out

@app.get("/api/admin/wolt/menu-check/file")
def wolt_menu_check_file(sess: dict = Depends(require_admin)):
    """Excel: SKUs to add (for Wolt), items to check, and suspicious existing SKUs."""
    import io
    from fastapi.responses import Response
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    j = _wolt_menu()
    if j.get("state") != "ready":
        raise HTTPException(status_code=400, detail="קודם מריצים בדיקת תפריט")
    wb = Workbook()
    ws = wb.active; ws.title = "sku_for_wolt"
    ws.append(["wolt_item_id", "item_name", "gtin", "sku", "current_sku_to_replace"])
    for r in j["completion"]:
        if r["sku"] is not None and r["match"] in ("barcode", "name"):
            ws.append([r["wolt_id"], r["name"], r["gtin"] or None, wolt_sku(r["sku"]), r.get("foreign_sku")])
    ws2 = wb.create_sheet("לבדיקה")
    ws2.append(["wolt_item_id", "שם בוולט", "מחיר בוולט", "SKU מוצע", "מוצר באתר (או אפשרויות)", "מחיר באתר", "מצב"])
    label = {"similar": "שם דומה – לבדוק", "none": "לא נמצא באתר", "ambiguous": "כמה מוצרים באותו שם – לבחור SKU"}
    for r in j["completion"]:
        if r["match"] in label:
            ws2.append([r["wolt_id"], r["name"], r["price"], wolt_sku(r["sku"]) if r["sku"] else None, r["site_name"], r["site_price"], label[r["match"]]])
    ws3 = wb.create_sheet("SKU חשודים")
    ws3.append(["wolt_item_id", "שם בוולט", "מחיר בוולט", "SKU בוולט", "המוצר באתר", "מחיר באתר", "מה חשוד"])
    red = PatternFill("solid", fgColor="F8D7DA")
    for c in j["checks"]:
        if c["problems"]:
            ws3.append([c["wolt_id"], c["name"], c["price"], c["sku"], c["site_name"], c["site_price"], ", ".join(c["problems"])])
            for cell in ws3[ws3.max_row]:
                cell.fill = red
    dups = _wolt_duplicates(j.get("wolt_items") or {})
    if dups:
        ws4 = wb.create_sheet("כפולים בוולט")
        ws4.append(["סוג", "wolt_item_id", "שם בוולט", "מחיר בוולט", "זמין בוולט", "SKU בוולט", "מוצר באתר", "מה לעשות"])
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT id, name FROM Products WHERE id = ANY(%s);", ([d["pid"] for d in dups if d.get("pid") is not None],))
        site_names = dict(cur.fetchall()); cur.close(); conn.close()
        yellow = PatternFill("solid", fgColor="FFF3CD")
        for d in sorted(dups, key=lambda x: (x["kind"], str(x["group"]))):
            pid = d.get("pid")
            site = f"#{pid} {site_names.get(pid, '(לא קיים באתר)')}" if pid is not None else "לא מקושר"
            todo = ("אותו SKU על כמה פריטים: מוצר אחד באתר מעדכן את כולם. כפול? למחוק בוולט. מוצר אחר? מוצר נפרד באתר ו-SKU משלו"
                    if d["kind"] == "sku" else
                    ("לא מקושר לאתר: כפול? למחוק בוולט. מוצר אחר? ליצור באתר בשם שמבדיל ולתת לו SKU" if pid is None
                     else "מקושר לאתר"))
            ws4.append(["SKU כפול" if d["kind"] == "sku" else "שם כפול", d["wolt_id"], d.get("name"), d.get("price"),
                        "כן" if d.get("available") else "לא", wolt_sku(pid) if pid is not None else None, site, todo])
            if pid is None or d["kind"] == "sku":
                for cell in ws4[ws4.max_row]:
                    cell.fill = yellow
    for sheet in wb.worksheets:
        for c in sheet[1]:
            c.font = Font(bold=True)
        for col in sheet.columns:
            sheet.column_dimensions[col[0].column_letter].width = min(60, max(12, max(len(str(c.value or "")) for c in col) + 2))
    for sheet in list(wb.worksheets):
        if sheet.max_row == 1 and len(wb.worksheets) > 1:
            wb.remove(sheet)
    buf = io.BytesIO(); wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="bake-party-wolt-menu-check.xlsx"', "Cache-Control": "no-store"})

def _unit_from_name(name):
    """'ml' when the product name gives a volume (מ"ל, ליטר, ml), else 'g'."""
    grams, ml = _size_from_name(name)
    return "ml" if ml and not grams else "g"

from catalog_audit import (size_from_name as _size_from_name, VARIANT_WORDS as _VARIANT_WORDS,
                           same_word as _same_word, distinct_variant as _distinct_variant)

def _wolt_new_selection(cur, wolt_skus, wolt_names, wolt_items, since_date=None, include_exported=False, only_listed=False):
    """Site products that aren't on Wolt yet (by SKU, name, barcode or a very similar name), for the export file
    and the Wolt helper page. Returns (rows, maybe, counts). only_listed: skip products hidden on the site
    and products waiting for the admin's approval."""
    cur.execute("""SELECT p.id, p.name, p.price, p.stock_quantity, p.notes, p.barcode, p.weight_grams, p.units_per_package,
                          p.image_url, p.category_id, p.created_at, p.wolt_exported_at,
                          (COALESCE(p.hidden, FALSE) OR p.pending_by IS NOT NULL) FROM Products p ORDER BY p.id;""")
    all_products = cur.fetchall()
    old, sent_before = 0, 0
    products = []
    for r in all_products:
        if since_date and (r[10] is None or r[10].date() < since_date):
            old += 1; continue
        if only_listed and r[12]:
            continue
        if r[11] is not None and not include_exported:
            sent_before += 1; continue
        products.append(r[:11])
    site_cat_all = {r[0]: r[9] for r in all_products}
    cur.execute("SELECT id FROM Products WHERE size_unit = 'ml';")
    ml_ids = {x[0] for x in cur.fetchall()}
    # Beyond the same SKU or the exact same name: the same barcode, or a very similar name, also means
    # the product is probably on Wolt already (renamed, or created a second time on the site, e.g. from
    # an invoice). Those go to a separate sheet to check, not to the list Wolt adds.
    import difflib
    wolt_gtins = {(w.get("gtin") or "").lstrip("0") for w in wolt_items if w.get("gtin")}
    import re as _re
    def simkey(n):
        # quotes inside abbreviations (ק"ג, גר') are dropped, not turned into spaces
        return _name_key(_re.sub(r"[\"'״׳`]", "", str(n or "")))
    token_index = defaultdict(list)
    for w in wolt_items:
        key = simkey(w.get("name"))
        for t in set(key.split()):
            if len(t) > 1:
                token_index[t].append((key, w))
    def similar_on_wolt(name):
        key = simkey(name); toks = {t for t in key.split() if len(t) > 1}
        nums = set(_re.findall(r"\d+(?:\.\d+)?", key))
        seen, best = set(), (0.0, None)
        for t in toks:
            for wkey, w in token_index.get(t, ()):
                if id(w) in seen:
                    continue
                seen.add(id(w))
                wt = {x for x in wkey.split() if len(x) > 1}
                if nums and _re.findall(r"\d+(?:\.\d+)?", wkey) and set(_re.findall(r"\d+(?:\.\d+)?", wkey)) != nums:
                    continue                       # different size / weight / count: a different product
                overlap = len(toks & wt) / max(len(toks), len(wt), 1)
                if overlap < 0.5:
                    continue
                only_site, only_wolt = toks - wt, wt - toks
                # the same word in another form (פרליני / פרלינים, קופסא / קופסה) is not a different word
                for a in list(only_site):
                    b = next((b for b in only_wolt if _same_word(a, b)), None)
                    if b is not None:
                        only_site.discard(a); only_wolt.discard(b)
                if _distinct_variant(only_site, only_wolt):
                    continue                       # another color / size / shape of the same line
                score = 0.5 * overlap + 0.5 * difflib.SequenceMatcher(None, key, wkey).ratio()
                if only_site and only_wolt and score < 0.9:
                    continue                       # each name has a word the other lacks: likely another product
                if score > best[0]:
                    best = (score, w)
        return best if best[0] >= 0.78 else (0.0, None)
    # Wolt's own category names: for each site category, the Wolt category where most of its products
    # that are already on Wolt are listed (so the rep gets a name that exists in the Wolt menu)
    from collections import Counter
    site_cat = site_cat_all
    wolt_cat_votes = defaultdict(Counter)
    for w in wolt_items:
        sc = site_cat.get(w.get("pid"))
        if sc:
            for wc in (w.get("categories") or [])[:1]:
                if wc:
                    wolt_cat_votes[sc][wc] += 1
    def wolt_category_for(cat_id):
        votes = wolt_cat_votes.get(cat_id)
        if votes:
            return votes.most_common(1)[0][0]
        # no product of this category is on Wolt yet: try the parent categories
        for anc_id, _ in reversed(_category_chain(cur, cat_id)[:-1]):
            if wolt_cat_votes.get(anc_id):
                return wolt_cat_votes[anc_id].most_common(1)[0][0]
        return None
    chains = {}
    rows, maybe, no_category, by_barcode = [], [], 0, 0
    for pid, name, price, stock, notes, barcode, weight, units, image, cat_id, created in products:
        if pid in wolt_skus or _name_key(name) in wolt_names:
            continue                                   # already on Wolt
        if not cat_id:
            no_category += 1                           # not shown on the site either: not sent to Wolt
            continue
        if barcode and barcode.lstrip("0") in wolt_gtins:
            by_barcode += 1
            continue
        score, w = similar_on_wolt(name)
        if w is not None:
            maybe.append({"id": pid, "name": name, "price": float(price), "wolt_name": w.get("name"),
                          "wolt_price": w.get("price"), "wolt_sku": wolt_sku(w["pid"]) if w.get("pid") is not None else None,
                          "score": round(score * 100)})
            continue
        if cat_id not in chains:
            chain = [n for _, n in _category_chain(cur, cat_id)] if cat_id else []
            chains[cat_id] = (wolt_category_for(cat_id) or (chain[-1] if chain else ""), " > ".join(chain))
        rows.append({"sku": wolt_sku(pid), "name": name, "price": float(price), "in_stock": (stock or 0) > 0, "notes": notes,
                     "barcode": barcode, "weight": None if pid in ml_ids else weight, "ml": weight if pid in ml_ids else None,
                     "units": units, "image": image,
                     "category": chains[cat_id][0], "category_path": chains[cat_id][1],
                     "created": created})
    return rows, maybe, {"no_category": no_category, "same_barcode": by_barcode, "older": old, "sent_before": sent_before}

def _wolt_new_products_zip(rows, maybe, with_images=True):
    """The ZIP for Wolt's platform team: Wolt's new-items Excel (price = site price + 30%, rounded up) and an
    images/ folder (16:9 on white, named <sku>.jpg), plus a "to check" file for names that look like a Wolt item.
    Returns (bytes, how many rows have no photo)."""
    import io, zipfile
    from openpyxl import Workbook
    from openpyxl.styles import Font
    zbuf = io.BytesIO()
    no_image = 0
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        # Exactly Wolt's template for new items (columns and order as in the file Wolt sent)
        wb = Workbook(); ws = wb.active; ws.title = "Sheet1"; ws.sheet_view.rightToLeft = True
        ws.append(["מק״ט", "שם קטגוריה", "שם פריט", "תיאור פריט", "מחיר פריט", "משקל פריט", "נפח פריט", "אחוזי אלכוהול", "הערות"])
        for r in rows:
            img_file = None
            path = str(r["image"] or "")
            if with_images and path.startswith("/images/"):
                base = os.path.basename(path)
                stem, ext = os.path.splitext(base)
                wide = os.path.join(IMAGES_DIR, f"{stem}-wide.jpg")   # Wolt wants 16:9 on white
                src = wide if os.path.exists(wide) else os.path.join(IMAGES_DIR, base)
                if os.path.exists(src):
                    img_file = f"{r['sku']}{os.path.splitext(src)[1].lower() or '.jpg'}"
                    z.write(src, f"images/{img_file}")
            if not img_file:
                no_image += 1
            notes = []
            if img_file:
                notes.append(f"תמונה: images/{img_file}")
            if r["barcode"]:
                notes.append(f"ברקוד: {r['barcode']}")
            if r["units"]:
                notes.append(f"יחידות באריזה: {r['units']}")
            if r["category_path"] and r["category_path"] != r["category"]:
                notes.append(f"קטגוריה באתר: {r['category_path']}")
            if not r["in_stock"]:
                notes.append("כרגע אזל מהמלאי")
            grams, ml = _size_from_name(r["name"])
            ws.append([r["sku"], r["category"], r["name"], r["notes"] or None,
                       invoice_ai.wolt_price_from_site(r["price"]) if r["price"] > 0 else None,
                       r["weight"] or (None if r.get("ml") else grams), r.get("ml") or ml, None, " · ".join(notes) or None])
        for c in ws[1]:
            c.font = Font(bold=True)
        for col in ws.columns:
            ws.column_dimensions[col[0].column_letter].width = min(60, max(10, max(len(str(c.value or "")) for c in col) + 2))
        xbuf = io.BytesIO(); wb.save(xbuf)
        z.writestr("bake-party-new-products.xlsx", xbuf.getvalue())
        if maybe:
            # For the shop only (not for Wolt): site products that look like something already on Wolt
            wb2 = Workbook(); ws2 = wb2.active; ws2.title = "אולי כבר בוולט"; ws2.sheet_view.rightToLeft = True
            ws2.append(["מספר באתר", "שם באתר", "מחיר באתר", "דומה לפריט בוולט", "מחיר בוולט", "SKU של הפריט בוולט", "דמיון %", "מה לעשות"])
            for m in sorted(maybe, key=lambda x: -x["score"]):
                todo = ((f"אם זה אותו מוצר: כפילות באתר של {m['wolt_sku']}, למחוק אחד מהם. " if m["wolt_sku"]
                         else "אם זה אותו מוצר: הוא כבר בוולט, לא לשלוח. ")
                        + "אם זה מוצר אחר: להעתיק את השורה שלו לקובץ לוולט (או לשנות לו שם שמבדיל ולייצא שוב)")
                ws2.append([m["id"], m["name"], m["price"], m["wolt_name"], m["wolt_price"], m["wolt_sku"], m["score"], todo])
            for c in ws2[1]:
                c.font = Font(bold=True)
            for col in ws2.columns:
                ws2.column_dimensions[col[0].column_letter].width = min(50, max(10, max(len(str(c.value or "")) for c in col) + 2))
            x2 = io.BytesIO(); wb2.save(x2)
            z.writestr("לבדיקה - אולי כבר בוולט (לא לשליחה).xlsx", x2.getvalue())
    return zbuf.getvalue(), no_image

@app.post("/api/admin/wolt/new-products-export")
async def wolt_new_products_export(file: Optional[UploadFile] = File(None), since: Optional[str] = Form(None),
                                   include_exported: bool = Form(False), sess: dict = Depends(require_admin)):
    """ZIP for Wolt with every site product that isn't on Wolt yet: an Excel sheet (with SKU = product id,
    so stock and price sync from day one) and an images/ folder (16:9 on white, named <sku>.jpg).
    What's on Wolt comes from an uploaded Wolt export (id/name, optional sku), or else from the last menu check."""
    import io, zipfile, pandas as pd
    from fastapi.responses import Response
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wolt_skus, wolt_names, wolt_items = set(), set(), []
    if file is not None and file.filename:
        data = await file.read(15 * 1024 * 1024 + 1)
        try:
            sheets = pd.read_excel(io.BytesIO(data), sheet_name=None)
        except Exception:
            raise HTTPException(status_code=400, detail="לא הצלחתי לפתוח את הקובץ. צריך קובץ אקסל (xlsx) שהורד מוולט")
        found = False
        for d in sheets.values():
            cols = {str(c).strip().lower(): c for c in d.columns}
            if "name" in cols:
                found = True
                wolt_names |= {_name_key(v) for v in d[cols["name"]].dropna()}
                for k in ("sku", "merchant_sku"):
                    if k in cols:
                        wolt_skus |= {pid for pid in (_pid_from_sku(str(v).split(".")[0]) for v in d[cols[k]].dropna()) if pid is not None}
        if not found:
            raise HTTPException(status_code=400, detail="בקובץ אין עמודה name עם שמות המוצרים בוולט")
    elif _wolt_menu().get("state") == "ready" and "wolt_names" in _wolt_menu_job:
        wolt_skus, wolt_names = _wolt_menu_job["wolt_skus"], _wolt_menu_job["wolt_names"]
        wolt_items = list((_wolt_menu_job.get("wolt_items") or {}).values())
    else:
        raise HTTPException(status_code=400, detail="צריך לדעת מה כבר יש בוולט: מריצים קודם \"בדיקת התפריט בוולט\", או מעלים קובץ ייצוא מוולט")

    conn = get_conn(); cur = conn.cursor()
    # Only products added to the site from a date on (the shop's "new" products), and by default only
    # those not sent in an earlier file. Old products that Wolt has under another name stay out this way.
    since_date = None
    if since:
        try:
            since_date = date.fromisoformat(since.strip()[:10])
        except ValueError:
            cur.close(); conn.close()
            raise HTTPException(status_code=400, detail="תאריך לא תקין")
    rows, maybe, counts = _wolt_new_selection(cur, wolt_skus, wolt_names, wolt_items, since_date, include_exported)
    no_category, by_barcode, old, sent_before = counts["no_category"], counts["same_barcode"], counts["older"], counts["sent_before"]
    cur.close(); conn.close()
    if not rows and not maybe:
        raise HTTPException(status_code=400, detail="✓ אין מוצרים חדשים לשליחה" + (f" מתאריך {since_date:%d.%m.%Y}" if since_date else "")
                            + (f" ({sent_before} כבר נשלחו בקובץ קודם)" if sent_before else ""))

    zip_bytes, no_image = _wolt_new_products_zip(rows, maybe)
    # Mark what went out, so the next file has only what was added since
    conn2 = get_conn(); c2 = conn2.cursor()
    c2.execute("UPDATE Products SET wolt_exported_at = NOW() WHERE id = ANY(%s);", ([_pid_from_sku(r["sku"]) for r in rows],))
    conn2.commit(); c2.close(); conn2.close()
    summary = {"products": len(rows), "with_image": len(rows) - no_image, "without_image": no_image,
               "maybe_on_wolt": len(maybe), "same_barcode": by_barcode, "no_category": no_category,
               "older": old, "sent_before": sent_before}
    _audit(sess, "wolt_new_products_export", "wolt", None, summary)
    return Response(zip_bytes, media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="bake-party-new-products-for-wolt.zip"',
                             "X-Summary": json.dumps(summary), "Access-Control-Expose-Headers": "X-Summary", "Cache-Control": "no-store"})

# --- "New products for Wolt" agent ---
# Wolt doesn't let the API add items: new items go to Wolt's platform team as a file. Whenever products are
# added to the site (after a 30-minute quiet period, so an editing session becomes one email), the site checks
# what's on Wolt, builds that file (price = site price + 30%, rounded up to .00/.50/.90) and emails it to the
# admins, or straight to Wolt's saved address with a copy to the admins.
WOLT_WEEKLY_KEY, WOLT_WEEKLY_LAST_KEY = "wolt_weekly_enabled", "wolt_weekly_last"
WOLT_AGENT_SEEN_KEY = "wolt_agent_seen"                # candidates already checked against Wolt (not re-read for them)
WOLT_AGENT_HOURS = (8, 22)                             # emails only between 8:00 and 22:00 Israel time, not on Saturday
WOLT_WEEKLY_MAX_PRODUCTS = 150                         # more means the site doesn't see what's on Wolt: don't send

WOLT_WEEKLY_TO_KEY = "wolt_weekly_to"                  # Wolt's platform team address (optional; else the admins forward it)

def _wolt_weekly_to():
    conn = get_conn(); cur = conn.cursor()
    try:
        return _setting_get(cur, WOLT_WEEKLY_TO_KEY) or ""
    finally:
        cur.close(); conn.close()

def _wolt_weekly_enabled(cur):
    return (_setting_get(cur, WOLT_WEEKLY_KEY) or "1") == "1"

def _wolt_menu_for_agent():
    """A fresh look at Wolt's menu (read now if the last check is over an hour old). None if nothing is known."""
    j = _wolt_menu()
    fresh = j.get("state") == "ready" and time_module.time() - (j.get("at") or 0) < 3600
    if not fresh and j.get("state") != "running":
        conn = get_conn(); cur = conn.cursor()
        try:
            cur.execute("SELECT venue_id FROM wolt_connection WHERE status = 'active' ORDER BY id LIMIT 1;")
            r = cur.fetchone()
            last = _wolt_menu_requested(cur)
            if r and time_module.time() - last >= WOLT_MENU_WINDOW:
                _setting_set(cur, "wolt_menu_requested_at", str(time_module.time())); conn.commit()
            else:
                r = None
        finally:
            cur.close(); conn.close()
        if r:
            previous = dict(j, requested_before=last) if j.get("state") == "ready" else {"requested_before": last}
            j.clear(); j.update({"state": "running", "at": time_module.time()})
            _wolt_menu_job_run(r[0], None, previous)       # runs here (already in a worker thread)
    return _wolt_known()

def run_wolt_weekly_new_products(now=None, force=False):
    """One run of the agent (every few minutes, and the admin's "send now"). Returns a result dict."""
    now = now or datetime.now(ISRAEL_TZ)
    conn = get_conn(); cur = conn.cursor()
    try:
        if not force and not _wolt_weekly_enabled(cur):
            return {"skipped": "off"}
        if not force and (now.weekday() == 5 or not (WOLT_AGENT_HOURS[0] <= now.hour < WOLT_AGENT_HOURS[1])):
            return {"skipped": "quiet_hours"}
        if not _email_configured() and not (_wa_configured() and whatsapp_admin_number()):
            return {"skipped": "email_not_configured"}
        # Same default as the manual export: products added to the site since the shop connected to Wolt
        cur.execute("SELECT MIN(connected_at) FROM wolt_connection WHERE status = 'active';")
        since = cur.fetchone()[0]
        if since is None:
            return {"skipped": "not_connected"}
        # Cheap check first (no call to Wolt): listed products not sent yet, added since then, none in the last
        # 30 minutes (still being edited), and not all of them already checked against Wolt in an earlier run
        cur.execute("""SELECT id, created_at FROM Products WHERE wolt_exported_at IS NULL AND created_at >= %s
                         AND NOT COALESCE(hidden, FALSE) AND pending_by IS NULL AND category_id IS NOT NULL;""",
                    (since.astimezone(ISRAEL_TZ).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0),))
        cands = cur.fetchall()
        seen = set(json.loads(_setting_get(cur, WOLT_AGENT_SEEN_KEY) or "[]"))
        if not force:
            fresh = [r for r in cands if r[0] not in seen]
            if not fresh:
                return {"skipped": "nothing_new"}
            cur.execute("SELECT MAX(created_at) > NOW()::timestamp - INTERVAL '30 minutes' FROM Products;")
            if cur.fetchone()[0]:
                return {"skipped": "still_editing"}
            # Claim this run first, so two server instances don't both send
            cur.execute("SELECT value FROM settings WHERE key = %s FOR UPDATE;", (WOLT_WEEKLY_LAST_KEY,))
            last = cur.fetchone()
            if last and last[0] and (datetime.now(timezone.utc) - datetime.fromisoformat(last[0])).total_seconds() < 300:
                conn.rollback(); return {"skipped": "running"}
        _setting_set(cur, WOLT_WEEKLY_LAST_KEY, datetime.now(timezone.utc).isoformat()); conn.commit()
    finally:
        cur.close(); conn.close()
    known = _wolt_menu_for_agent()
    if not known:
        return {"skipped": "wolt_menu_unknown"}
    wolt_skus, wolt_names, wolt_items = known
    conn = get_conn(); cur = conn.cursor()
    try:
        rows, maybe, counts = _wolt_new_selection(cur, wolt_skus, wolt_names, wolt_items,
                                                  since.astimezone(ISRAEL_TZ).date(), only_listed=True)
        cur.execute("SELECT email FROM users WHERE role = 'admin' AND active AND email IS NOT NULL;")
        admins = [r[0] for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()
    # Remember what was checked, so products that turned out to be on Wolt (or look like a Wolt item)
    # don't make the agent read Wolt's menu again every few minutes
    conn = get_conn(); cur = conn.cursor()
    _setting_set(cur, WOLT_AGENT_SEEN_KEY, json.dumps(sorted(seen | {r[0] for r in cands})[-5000:])); conn.commit()
    cur.close(); conn.close()
    if not rows:
        return {"skipped": "nothing_new", "maybe": len(maybe)}
    if len(rows) > WOLT_WEEKLY_MAX_PRODUCTS:
        print(f"[WOLT] weekly new products: {len(rows)} is too many, not sent")
        return {"skipped": "too_many", "products": len(rows)}
    blob, no_image = _wolt_new_products_zip(rows, maybe)
    photos_note = None
    if len(blob) > _BACKUP_EMAIL_MAX:
        blob, no_image = _wolt_new_products_zip(rows, maybe, with_images=False)
        photos_note = "התמונות גדולות מדי למייל ולכן לא צורפו. אפשר להוריד אותן מהעוזר לוולט באתר."
    lines = [(f"נוסף לאתר מוצר חדש שעוד אין בוולט: {rows[0]['name']}." if len(rows) == 1 else f"נוספו לאתר {len(rows)} מוצרים חדשים שעוד אין בוולט.") + " הקובץ המצורף מוכן לשליחה להדסה מוולט.",
             "המחיר בקובץ הוא המחיר באתר ועוד 30%, מעוגל למעלה (ל-.00, ל-.50 או ל-.90).",
             "מה לעשות: להעביר את הקובץ המצורף לצוות הפלטפורמה של וולט (הדסה)."]
    if no_image:
        lines.append(f"ל-{no_image} מוצרים אין תמונה בקובץ.")
    if photos_note:
        lines.append(photos_note)
    if maybe:
        lines.append(f"{len(maybe)} מוצרים לא נכנסו כי יש בוולט מוצר בשם דומה מאוד. הם בקובץ \"לבדיקה\" בתוך ה-ZIP, לא לשליחה.")
    lines.append("מוצר שנשלח כאן לא יישלח שוב. כשוולט יוסיפו אותו, המחיר והמלאי שלו יתעדכנו מהאתר לבד.")
    name = f"bake-party-new-products-for-wolt-{now:%Y-%m-%d}.zip"
    sent = 0
    wolt_to = (_wolt_weekly_to() or "").strip()
    if wolt_to:
        # Straight to Wolt's platform team (the address the admin saved), and the admins get a copy
        wolt_lines = ["שלום,", f"מצורף קובץ עם {len(rows)} מוצרים חדשים להוספה לתפריט של Bake & Party בוולט, בתבנית של וולט.",
                      "בקובץ יש SKU לכל מוצר (BP- ומספר), כדי שהמחיר והמלאי יתעדכנו אצלכם מהאתר שלנו דרך ה-API. תמונות בתיקייה images.",
                      "תודה רבה,", "Bake & Party"]
        ok = _send_order_email(wolt_to, f"Bake & Party – {len(rows)} מוצרים חדשים להוספה לתפריט", wolt_lines,
                               SITE_URL.rstrip("/"), button="לאתר של Bake & Party", attachments=[(name, blob)])
        if not ok:
            return {"skipped": "email_failed", "products": len(rows)}
        lines[0] = (f"נוסף לאתר מוצר חדש שעוד אין בוולט: {rows[0]['name']}." if len(rows) == 1 else f"נוספו לאתר {len(rows)} מוצרים חדשים שעוד אין בוולט.") + f" הקובץ נשלח ישר אל {wolt_to}, וזה העותק שלך."
        lines[2] = "אין צורך לעשות כלום."
    # WhatsApp first (the admin's number, WHATSAPP_NOTIFY_TO); email when WhatsApp isn't set up or refused it
    # (Meta allows a business to write first only within 24 hours of the person's last message)
    # WhatsApp doesn't accept ZIP documents, so WhatsApp gets the message only and the file goes by email
    # (when it was already sent straight to Wolt, the email copy is only a fallback for a failed WhatsApp)
    wa_to = whatsapp_admin_number() if _wa_configured() else ""
    wa_lines = lines + ([] if wolt_to else ["הקובץ נשלח אלייך במייל, ואפשר גם להוריד אותו מהעוזר לוולט: " + SITE_URL.rstrip("/") + "/wolt-helper"])
    wa_ok = bool(wa_to) and send_whatsapp(wa_to, text="🛵 " + "\n".join(wa_lines))
    for to in ([] if (wa_ok and wolt_to) else admins):
        if _send_order_email(to, (f"🛵 מוצר חדש לוולט: {rows[0]['name']}" if len(rows) == 1 else f"🛵 {len(rows)} מוצרים חדשים לוולט – Bake & Party"), lines,
                             SITE_URL.rstrip("/") + "/wolt-helper", button="לעוזר וולט באתר", attachments=[(name, blob)]):
            sent += 1
    if not sent and not wolt_to and not wa_ok:
        return {"skipped": "email_failed", "products": len(rows)}
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE Products SET wolt_exported_at = NOW() WHERE id = ANY(%s);", ([_pid_from_sku(r["sku"]) for r in rows],))
    conn.commit(); cur.close(); conn.close()
    summary = {"products": len(rows), "without_image": no_image, "maybe_on_wolt": len(maybe), "emails": sent, "whatsapp": wa_ok, "to_wolt": bool(wolt_to)}
    _audit(None, "wolt_weekly_new_products", "wolt", None, summary)
    return summary

async def _wolt_weekly_loop():
    import asyncio
    await asyncio.sleep(150)
    while True:
        try:
            await asyncio.get_event_loop().run_in_executor(None, run_wolt_weekly_new_products)
        except Exception as e:
            print(f"[WOLT] weekly new products error: {e}")
        await asyncio.sleep(300)

class WoltWeeklyBody(BaseModel):
    enabled: Optional[bool] = None
    to: Optional[str] = None      # Wolt's address; "" clears it

@app.get("/api/admin/wolt/weekly")
def wolt_weekly_status(sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    out = {"enabled": _wolt_weekly_enabled(cur), "last": _setting_get(cur, WOLT_WEEKLY_LAST_KEY),
           "to": _setting_get(cur, WOLT_WEEKLY_TO_KEY) or ""}
    cur.close(); conn.close()
    return out

@app.post("/api/admin/wolt/weekly")
def wolt_weekly_set(body: WoltWeeklyBody, sess: dict = Depends(require_admin)):
    to = None if body.to is None else body.to.strip()
    if to and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", to):
        raise HTTPException(status_code=400, detail="כתובת מייל לא תקינה")
    conn = get_conn(); cur = conn.cursor()
    if body.enabled is not None:
        _setting_set(cur, WOLT_WEEKLY_KEY, "1" if body.enabled else "0")
    if to is not None:
        _setting_set(cur, WOLT_WEEKLY_TO_KEY, to)
    conn.commit()
    out = {"enabled": _wolt_weekly_enabled(cur), "to": _setting_get(cur, WOLT_WEEKLY_TO_KEY) or ""}
    cur.close(); conn.close()
    _audit(sess, "wolt_weekly_set", "wolt", None, out)
    return out

@app.post("/api/admin/wolt/weekly/run")
def wolt_weekly_run_now(sess: dict = Depends(require_admin)):
    """Sends this week's file now (doesn't wait for Sunday)."""
    r = run_wolt_weekly_new_products(force=True)
    texts = {"nothing_new": "✓ אין מוצרים חדשים שעוד לא בוולט (וגם לא נשלחו כבר)",
             "wolt_menu_unknown": "לא הצלחתי לקרוא עכשיו את התפריט מוולט. נסי שוב בעוד רבע שעה",
             "not_connected": "החנות לא מחוברת לוולט", "email_not_configured": "שליחת מיילים לא מוגדרת באתר",
             "email_failed": "שליחת המייל נכשלה. הסיבה ביומן ההתראות",
             "too_many": f"נמצאו {r.get('products')} מוצרים \"חדשים\", יותר מדי: כנראה האתר לא רואה מה יש בוולט. לא נשלח כלום"}
    if r.get("skipped"):
        return {"ok": r["skipped"] == "nothing_new", "text": texts.get(r["skipped"], r["skipped"])}
    return {"ok": True, "text": f"✓ נשלחו {r['products']} מוצרים חדשים" + (" לוולט במייל" if r.get("to_wolt") else "")
            + (", ואלייך בווטסאפ" if r.get("whatsapp") else (", ועותק אלייך במייל" if r.get("to_wolt") else " אלייך במייל")), **r}

def _wolt_known():
    """What the last menu check saw on Wolt: (skus, names, items), or None when there is no check yet."""
    if _wolt_menu().get("state") == "ready" and "wolt_names" in _wolt_menu_job:
        return (_wolt_menu_job["wolt_skus"], _wolt_menu_job["wolt_names"],
                list((_wolt_menu_job.get("wolt_items") or {}).values()))
    return None

def _wolt_image_urls(path):
    """The product photo and its 16:9 copy (what Wolt shows), as site URLs."""
    path = str(path or "")
    if not path.startswith("/images/"):
        return (path or None), None
    stem = os.path.splitext(os.path.basename(path))[0]
    wide = os.path.join(IMAGES_DIR, f"{stem}-wide.jpg")
    return path, (f"/images/{stem}-wide.jpg" if os.path.exists(wide) else None)

WOLT_SHEET_KEY = "wolt_sheet_template"

def _wolt_sheet_template_from(wb, cur):
    """What the site keeps from Wolt's listing file (uploaded once): the offers columns, the categories and
    options sheets, which Wolt category each site category's products sit in, the usual product family of
    each Wolt category, and the SKUs / names / barcodes that were on Wolt."""
    ws = wb["offers"]
    header = [str(c.value or "").strip() for c in ws[1]]
    existing = [list(r) for r in ws.iter_rows(min_row=2, values_only=True) if any(v not in (None, "") for v in r)]
    def sheet(name):
        if name not in wb.sheetnames:
            return []
        return [list(r) for r in wb[name].iter_rows(values_only=True) if any(v not in (None, "") for v in r)]
    return _wolt_sheet_tmpl(cur, header, existing, sheet("categories"), sheet("options"))

def _wolt_sheet_tmpl(cur, header, existing, categories, options):
    from collections import Counter
    header = [str(h or "").strip() for h in header]
    col = {h: i for i, h in enumerate(header) if h}
    for need in ("id", "merchant_sku", "name", "price", "category_id"):
        if need not in col:
            raise HTTPException(status_code=400, detail=f"בלשונית offers חסרה העמודה {need}")
    def val(r, k):
        i = col.get(k)
        return r[i] if i is not None and i < len(r) else None
    cur.execute("SELECT id, category_id FROM Products;")
    site_cat = dict(cur.fetchall())
    votes, families = defaultdict(Counter), defaultdict(Counter)
    skus, items = [], []
    for r in existing:
        wc, pid = val(r, "category_id"), _pid_from_sku(val(r, "merchant_sku"))
        if pid is not None:
            skus.append(pid)
        items.append({"pid": pid, "name": val(r, "name"), "price": val(r, "price"),
                      "gtin": "".join(ch for ch in str(val(r, "gtin") or "") if ch.isdigit()) or None})
        if wc and pid is not None and site_cat.get(pid):
            votes[site_cat[pid]][wc] += 1
        if wc and val(r, "product_family_id"):
            families[wc][str(val(r, "product_family_id"))] += 1
    return {"header": header, "categories": categories, "options": options,
            "votes": {str(k): v.most_common(1)[0][0] for k, v in votes.items()},
            "families": {k: v.most_common(1)[0][0] for k, v in families.items()},
            "items": items, "skus": skus, "count": len(existing),
            "saved_at": datetime.now(timezone.utc).isoformat()}

def _wolt_cat_resolver(cur, tmpl):
    """site category id -> Wolt category ("name::id"): where that category's products already sit on Wolt
    (or a parent category's), else a Wolt category with the same name. Also the usual product family per Wolt category."""
    wolt_cat_by_name = {}
    for r in (tmpl.get("categories") or [])[1:]:
        if len(r) >= 2 and r[0] and r[1]:
            wolt_cat_by_name.setdefault(_name_key(r[1]), f"{re.sub(r'[^\w]', '_', str(r[1]).strip())}::{r[0]}")
    votes, families = tmpl.get("votes") or {}, tmpl.get("families") or {}
    def wolt_cat(cat_id):
        chain = _category_chain(cur, cat_id) if cat_id else []
        for anc_id, _ in reversed(chain):
            if votes.get(str(anc_id)):
                return votes[str(anc_id)]
        for _, name in reversed(chain):
            if _name_key(name) in wolt_cat_by_name:
                return wolt_cat_by_name[_name_key(name)]
        return None
    return wolt_cat, families

def _wolt_sheet_new_rows(cur, tmpl, wolt_skus, wolt_names, wolt_items, since_date, include_exported):
    """New site products as rows of Wolt's offers sheet (lists in the template's column order)."""
    header = tmpl["header"]
    col = {h: i for i, h in enumerate(header) if h}
    rows, maybe, counts = _wolt_new_selection(cur, wolt_skus, wolt_names, wolt_items, since_date,
                                              include_exported=include_exported, only_listed=True)
    wolt_cat, families = _wolt_cat_resolver(cur, tmpl)
    ids = [_pid_from_sku(r["sku"]) for r in rows]
    info = {}
    if ids:
        cur.execute("SELECT id, category_id FROM Products WHERE id = ANY(%s);", (ids,))
        info = dict(cur.fetchall())
    out_rows, no_cat, no_img, with_img = [], 0, 0, []
    for r in rows:
        pid = _pid_from_sku(r["sku"])
        grams, ml = _size_from_name(r["name"])
        if r.get("weight"):
            grams = r["weight"]
        if r.get("ml"):
            ml = r["ml"]
        # Wolt's import refuses photos that aren't on Wolt's own servers ("images must be in Wolt CDN"), so the
        # row goes in without one; the helper page lists these photos to upload in Wolt by hand
        if r.get("image"):
            with_img.append(pid)
        else:
            no_img += 1
        wc = wolt_cat(info.get(pid))
        if not wc:
            no_cat += 1
        barcode = "".join(ch for ch in str(r.get("barcode") or "") if ch.isdigit())
        out = {"gtin": barcode if 8 <= len(barcode) <= 14 else None, "merchant_sku": r["sku"],
               "name": str(r["name"])[:300], "description": " ".join(str(r.get("notes") or "").split()) or None,
               "price": invoice_ai.wolt_price_from_site(r["price"]) if r["price"] > 0 else None,
               "images": None, "weight_in_grams": float(grams) if grams else None,
               "volume_in_ml": float(ml) if ml else None,
               "number_of_units": float(r["units"]) if r.get("units") else None,
               "alcohol_percentage": "0", "enabled": True, "product_family_id": families.get(wc) if wc else None,
               "is_age_restricted_item": "NO", "is_over_the_counter": "NO", "delivery_handshake": "NO",
               "inventory_mode": None if r["in_stock"] else "forced_out_of_stock",
               # Wolt refuses a category on a new offer (no id yet): the next round sets it, once Wolt gave it an id
               "category_id": None, "delivery_methods": "eatin,\ntakeaway,\nhomedelivery"}
        line = [None] * len(header)
        for k, v in out.items():
            if k in col:
                line[col[k]] = v
        out_rows.append((pid, line))
    return out_rows, maybe, {"no_category": no_cat, "no_image": no_img, "with_image": with_img, **counts}

WOLT_PHOTO_TODO_KEY = "wolt_photo_todo"

def _wolt_photo_todo_add(cur, pids):
    """Remember products that went to Wolt without their photo, for the helper page's "photos to upload" list."""
    if not pids:
        return
    todo = json.loads(_setting_get(cur, WOLT_PHOTO_TODO_KEY) or "[]")
    _setting_set(cur, WOLT_PHOTO_TODO_KEY, json.dumps(todo + [p for p in pids if p not in todo]))

# --- Wolt's own Google Sheet, written by the site (service account shared on the sheet) ---
WOLT_GSHEET_URL_KEY, WOLT_GSHEET_LAST_KEY = "wolt_gsheet_url", "wolt_gsheet_last"
WOLT_GSHEET_SNAP_KEY = "wolt_gsheet_snapshot"  # what was on Wolt at the last real export of the sheet

@app.get("/api/admin/wolt/gsheet")
def wolt_gsheet_status(sess: dict = Depends(require_admin)):
    import google_sheets
    conn = get_conn(); cur = conn.cursor()
    url = _setting_get(cur, WOLT_GSHEET_URL_KEY); last = _setting_get(cur, WOLT_GSHEET_LAST_KEY)
    cur.close(); conn.close()
    return {"configured": google_sheets.configured(), "email": google_sheets.client_email(), "url": url,
            "last": json.loads(last) if last else None}

class WoltGsheetUrl(BaseModel):
    url: str

@app.post("/api/admin/wolt/gsheet/url")
def wolt_gsheet_set_url(body: WoltGsheetUrl, sess: dict = Depends(require_admin)):
    import google_sheets
    if not google_sheets.configured():
        raise HTTPException(status_code=400, detail="החיבור לגוגל עוד לא הוגדר ב-Railway (GOOGLE_SERVICE_ACCOUNT_JSON)")
    sid = google_sheets.sheet_id_from_url(body.url)
    if not sid:
        raise HTTPException(status_code=400, detail="זה לא נראה כמו קישור לגיליון Google")
    try:
        title, tabs = google_sheets.info(sid)
    except google_sheets.SheetError as e:
        if e.status in (403, 404):
            raise HTTPException(status_code=400, detail=f"אין לאתר גישה לגיליון. משתפים אותו (כמו שיתוף רגיל) עם {google_sheets.client_email()} בהרשאת עריכה, ומנסים שוב")
        raise HTTPException(status_code=502, detail=f"גוגל החזירו שגיאה: {e}")
    if "offers" not in tabs:
        raise HTTPException(status_code=400, detail="בגיליון אין לשונית offers. צריך את הגיליון שוולט יצרו ב\"ייצוא אל Google Sheet\"")
    conn = get_conn(); cur = conn.cursor()
    _setting_set(cur, WOLT_GSHEET_URL_KEY, f"https://docs.google.com/spreadsheets/d/{sid}/edit")
    conn.commit(); cur.close(); conn.close()
    return {"ok": True, "title": title}

def _wolt_compare_fields(p, w):
    """What differs between a site product (row of the compare query) and its Wolt item (sheet row)."""
    import difflib
    out = []
    def num(v):
        try:
            return float(str(v).replace(",", "").strip())
        except (TypeError, ValueError):
            return None
    def digits(v):
        v = str(v or "").strip()
        if v.endswith(".0"):
            v = v[:-2]
        return "".join(ch for ch in v if ch.isdigit()).lstrip("0")
    name, price, notes, barcode, image, weight, unit, units = p[1], p[2], p[7], p[8], p[9], p[10], p[11], p[12]
    cols = w.get("_cols")
    def has(*keys):                     # a sheet made by hand may not have every column: compare only what it has
        return cols is None or any(k in cols for k in keys)
    sim = difflib.SequenceMatcher(None, _name_key(name), _name_key(w["name"])).ratio()
    if sim < 0.999:
        out.append(f"שם שונה: בוולט \"{w['name']}\"")
    wp, sp = num(w.get("price")), float(price or 0)
    if not has("price"):
        pass
    elif sp > 0:
        expected = invoice_ai.wolt_price_from_site(sp)
        if wp is None or wp <= 0:
            out.append(f"אין מחיר בוולט (צריך ₪{expected:.2f})")
        elif abs(wp - expected) > 0.05:
            out.append(f"מחיר בוולט ₪{wp:.2f}, לפי האתר צריך ₪{expected:.2f} (באתר ₪{sp:.2f})")
    elif wp:
        out.append(f"אין מחיר באתר (בוולט ₪{wp:.2f})")
    sd, wd = " ".join(str(notes or "").split()), " ".join(str(w.get("description") or "").split())
    if not has("description"):
        pass
    elif sd and not wd:
        out.append("אין תיאור בוולט")
    elif wd and not sd:
        out.append("אין תיאור באתר")
    elif sd and wd and difflib.SequenceMatcher(None, sd, wd).ratio() < 0.8:
        out.append("תיאור שונה")
    sb, wb = digits(barcode), digits(w.get("gtin"))
    if not has("gtin"):
        pass
    elif sb and not wb:
        out.append("אין ברקוד בוולט")
    elif wb and not sb:
        out.append(f"אין ברקוד באתר (בוולט {wb})")
    elif sb and wb and sb != wb:
        out.append(f"ברקוד שונה (באתר {sb}, בוולט {wb})")
    has_wimg = bool(str(w.get("images") or "").strip())
    if not has("images"):
        pass
    elif image and not has_wimg:
        out.append("אין תמונה בוולט")
    elif has_wimg and not image:
        out.append("אין תמונה באתר")
    wsize = num(w.get("volume_in_ml") if unit == "ml" else w.get("weight_in_grams")) or num(w.get("weight_in_grams")) or num(w.get("volume_in_ml"))
    if not has("weight_in_grams", "volume_in_ml"):
        pass
    elif weight and not wsize:
        out.append("אין משקל/נפח בוולט")
    elif wsize and not weight:
        out.append(f"אין משקל/נפח באתר (בוולט {wsize:g})")
    elif weight and wsize and abs(float(weight) - wsize) > 0.5:
        out.append(f"משקל/נפח שונה (באתר {weight}, בוולט {wsize:g})")
    wu = num(w.get("number_of_units"))
    if not has("number_of_units"):
        pass
    elif units and units > 1 and not wu:
        out.append("אין כמות יחידות בוולט")
    elif wu and wu > 1 and not units:
        out.append(f"אין כמות יחידות באתר (בוולט {wu:g})")
    elif units and wu and int(units) != int(wu):
        out.append(f"כמות יחידות שונה (באתר {units}, בוולט {wu:g})")
    return out

class WoltCompareBody(BaseModel):
    url: Optional[str] = None

@app.post("/api/admin/wolt/gsheet/compare")
def wolt_gsheet_compare(body: WoltCompareBody, sess: dict = Depends(require_admin)):
    """Compares a Wolt sheet (the connected one, or any sheet shared with the site) with the site's products.
    Only the site categories the sheet covers are compared, so a sheet of one Wolt category works too.
    Read-only: nothing is written anywhere."""
    import google_sheets
    if not google_sheets.configured():
        raise HTTPException(status_code=400, detail="החיבור לגוגל עוד לא הוגדר ב-Railway (GOOGLE_SERVICE_ACCOUNT_JSON)")
    conn = get_conn(); cur = conn.cursor()
    try:
        url = (body.url or "").strip() or _setting_get(cur, WOLT_GSHEET_URL_KEY)
    finally:
        cur.close(); conn.close()
    sid = google_sheets.sheet_id_from_url(url)
    if not sid:
        raise HTTPException(status_code=400, detail="צריך קישור לגיליון")
    # The tab with the products: "offers", else the first tab with a name column. Column names may be
    # Wolt's (merchant_sku, gtin...) or Hebrew ones (שם, מק"ט, ברקוד, מחיר...), as in a sheet made by hand.
    aliases = [("sku", ("merchant_sku", "sku", "מק\"ט", "מק״ט", "מקט", "מק'ט", "קוד פריט", "external_id")),
               ("gtin", ("gtin", "barcode", "ean", "ברקוד")),
               ("name", ("name", "שם", "שם מוצר", "שם המוצר", "שם פריט", "שם הפריט", "מוצר", "פריט", "item")),
               ("price", ("price", "מחיר", "מחיר בוולט", "מחיר לצרכן")),
               ("description", ("description", "תיאור", "תיאור מוצר")),
               ("images", ("images", "image", "image_url", "תמונה", "תמונות")),
               ("weight_in_grams", ("weight_in_grams", "משקל", "משקל בגרם", "גרם")),
               ("volume_in_ml", ("volume_in_ml", "נפח", "מ\"ל", "מ״ל")),
               ("number_of_units", ("number_of_units", "יחידות", "כמות יחידות", "כמות באריזה")),
               ("category_id", ("category_id", "קטגוריה")), ("enabled", ("enabled", "פעיל")), ("id", ("id",))]
    def canon(x):
        x = " ".join(str(x or "").strip().lower().replace("_", " ").split())
        for key, names in aliases:
            if x in {n.replace("_", " ") for n in names}:
                return key
        return None
    seen_heads = []
    try:
        title, tabs = google_sheets.info(sid)
        found = None
        for tab in sorted(tabs, key=lambda t: t != "offers"):
            rows = google_sheets.read(sid, tab)
            for hi, hrow in enumerate(rows[:10]):
                h = []
                for x in hrow:
                    k = canon(x)
                    h.append(k if k and k not in h else None)
                if "name" in h and ("sku" in h or "gtin" in h or "price" in h):
                    found = (tab, rows[hi + 1:], h); break
            if found:
                break
            if rows:
                seen_heads.append(f"{tab}: " + ", ".join(str(x) for x in rows[0][:8] if str(x or "").strip()))
    except google_sheets.SheetError as e:
        if e.status in (403, 404):
            raise HTTPException(status_code=400, detail=f"אין לאתר גישה לגיליון. משתפים אותו עם {google_sheets.client_email()} (צפייה מספיקה)")
        raise HTTPException(status_code=502, detail=f"גוגל החזירו שגיאה: {e}")
    if not found:
        raise HTTPException(status_code=400, detail="לא מצאתי בגיליון עמודת שם מוצר יחד עם מק\"ט, ברקוד או מחיר. "
                            + ("העמודות שראיתי: " + " | ".join(seen_heads[:4]) if seen_heads else "הגיליון ריק"))
    tab, rows, h = found
    si, ni = (h.index("sku") if "sku" in h else None), h.index("name")
    idi = h.index("id") if "id" in h else None
    pri = h.index("price") if "price" in h else None
    ci = h.index("category_id") if "category_id" in h else None
    eni = h.index("enabled") if "enabled" in h else None
    def cell(r, i):
        return r[i] if i is not None and i < len(r) else None
    wolt = []
    for r in rows:
        name = str(cell(r, ni) or "").strip()
        if not name:
            continue
        if idi is not None and cell(r, idi) in (None, ""):
            continue                    # a row the site wrote and Wolt hasn't created yet
        wolt.append({"name": name, "sku": str(cell(r, si) or "").strip(), "pid": _pid_from_sku(cell(r, si)),
                     "cat": str(cell(r, ci) or "").strip(),
                     "price": cell(r, pri), "enabled": str(cell(r, eni)).lower() not in ("false", "0", "no"),
                     **{k: cell(r, h.index(k)) if k in h else None
                        for k in ("description", "gtin", "images", "weight_in_grams", "volume_in_ml", "number_of_units")},
                     "_cols": set(h)})
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute("""SELECT id, name, price, stock_quantity, category_id, COALESCE(hidden, FALSE), pending_by IS NOT NULL,
                              notes, barcode, image_url, weight_grams, size_unit, units_per_package
                       FROM Products;""")
        site = {r[0]: r for r in cur.fetchall()}
        chain = {}
        def path(cat_id):
            if cat_id not in chain:
                chain[cat_id] = " > ".join(n for _, n in _category_chain(cur, cat_id)) if cat_id else ""
            return chain[cat_id]
        # Wolt -> site
        wolt_only, inactive_on_site, linked, diffs, link_rows = [], [], set(), [], []
        site_names = {_name_key(r[1]): pid for pid, r in site.items()}
        site_gtins = {}
        for pid_, r in site.items():
            g = "".join(ch for ch in str(r[8] or "") if ch.isdigit()).lstrip("0")
            if g:
                site_gtins.setdefault(g, pid_)
        for w in wolt:
            p = site.get(w["pid"])
            how = None
            if p is None and not w["sku"]:
                g = str(w.get("gtin") or "").strip()
                g = "".join(ch for ch in (g[:-2] if g.endswith(".0") else g) if ch.isdigit()).lstrip("0")
                by = site_gtins.get(g) if g else None
                how = "ברקוד" if by else None
                if by is None:
                    by = site_names.get(_name_key(w["name"])); how = "שם" if by else None
                p = site.get(by) if by else None
            if p is None:
                same = site_names.get(_name_key(w["name"]))
                wolt_only.append({"name": w["name"], "sku": w["sku"] or "—", "price": w["price"],
                                  "why": ("לא נמצא באתר (לא לפי ברקוד ולא לפי שם)" if not w["sku"] else "המק\"ט לא קיים באתר (המוצר נמחק?)")
                                         + (f". באתר יש מוצר באותו שם: BP-{same:06d}" if same else "")})
            else:
                linked.add(p[0]); link_rows.append((p[0], w))
                d = _wolt_compare_fields(p, w)
                if how:
                    d.insert(0, f"אין מק\"ט בגיליון (זוהה לפי {how})")
                if d:
                    diffs.append({"name": p[1], "sku": wolt_sku(p[0]), "why": " · ".join(d)})
                if (p[5] or p[6]) and w["enabled"]:
                    inactive_on_site.append({"name": p[1], "sku": wolt_sku(p[0]), "why": "ממתין לאישור באתר" if p[6] else "לא פעיל באתר, פעיל בוולט"})
        # The same site product more than once on Wolt (several Wolt items with one SKU)
        from collections import Counter
        times = Counter(pid for pid, _ in link_rows)
        dups = [{"name": site[pid][1], "sku": wolt_sku(pid),
                 "why": f"מופיע {n} פעמים בוולט: " + " · ".join(w["name"] for q, w in link_rows if q == pid)}
                for pid, n in times.items() if n > 1]
        # site -> Wolt, only in the site categories this sheet covers
        sheet_cats = {w["cat"] for w in wolt if w["cat"]}
        cat_count = Counter(site[pid][4] for pid in linked if site[pid][4])
        if len(sheet_cats) <= 3:
            # a sheet of one (or a few) Wolt categories: its main site categories are the ones most of its products
            # sit in; a product or two from another site category is reported, not taken as a whole category to check
            cats = {c for c, n in cat_count.items() if n >= max(2, 0.1 * len(linked))} or set(cat_count)
        else:
            cats = set(cat_count)
        # and the site categories whose products sit in this sheet's Wolt categories (from the last full export)
        raw = _setting_get(cur, WOLT_GSHEET_SNAP_KEY) or _setting_get(cur, WOLT_SHEET_KEY)
        if raw and sheet_cats and len(sheet_cats) <= 3:
            for site_cat, wc in (json.loads(raw).get("votes") or {}).items():
                if wc in sheet_cats and str(site_cat).isdigit():
                    cats.add(int(site_cat))
        other_cat = [{"name": site[pid][1], "sku": wolt_sku(pid), "category": path(site[pid][4]),
                      "why": "בוולט בקטגוריה הזו, באתר בקטגוריה אחרת" if site[pid][4] else "באתר בלי קטגוריה"}
                     for pid in sorted(linked) if site[pid][4] not in cats]
        wolt_names = {_name_key(w["name"]) for w in wolt}
        site_only = []
        for pid, r in sorted(site.items()):
            if pid in linked or r[4] not in cats or r[5] or r[6]:
                continue
            site_only.append({"name": r[1], "sku": wolt_sku(pid), "price": float(r[2]), "category": path(r[4]),
                              "why": "יש בוולט פריט באותו שם עם מק\"ט אחר (כפילות באתר?)" if _name_key(r[1]) in wolt_names else "חסר בוולט"})
        cat_names = sorted({path(c) for c in cats})
        in_cats = [r for r in site.values() if r[4] in cats]
        counts = {"wolt_rows": len(wolt), "linked_same_cat": len(linked) - len(other_cat), "other_cat": len(other_cat),
                  "dup_rows": sum(n - 1 for n in times.values() if n > 1), "wolt_only": len(wolt_only),
                  "site_active": sum(1 for r in in_cats if not (r[5] or r[6])), "site_inactive": sum(1 for r in in_cats if r[5] or r[6]),
                  "site_only": len(site_only)}
    finally:
        cur.close(); conn.close()
    _audit(sess, "wolt_compare", "wolt", None, {"sheet": title, "wolt": len(wolt), "wolt_only": len(wolt_only), "site_only": len(site_only)})
    return {"sheet": title, "tab": tab, "wolt_count": len(wolt), "linked": len(linked), "categories": cat_names,
            "wolt_only": wolt_only, "site_only": site_only, "inactive_on_site": inactive_on_site, "diffs": diffs,
            "dups": dups, "other_cat": other_cat, "counts": counts}

class WoltGsheetPrepare(BaseModel):
    force: bool = False

@app.post("/api/admin/wolt/gsheet/prepare")
def wolt_gsheet_prepare(body: WoltGsheetPrepare, sess: dict = Depends(require_admin)):
    """Rewrites the "offers" tab of Wolt's own Google Sheet so that importing it in Merchant Admin does exactly:
    (1) adds every new site product (rows without id; Wolt refuses a category on those), and (2) puts the
    products added in an earlier round, which Wolt now has with an id but no category, in their category.
    The sheet must be a fresh "ייצוא אל Google Sheet" (it is the truth about what's on Wolt). Rows that need
    no change are left out, so nothing else on Wolt is touched by the import."""
    import google_sheets
    if not google_sheets.configured():
        raise HTTPException(status_code=400, detail="החיבור לגוגל עוד לא הוגדר ב-Railway (GOOGLE_SERVICE_ACCOUNT_JSON)")
    conn = get_conn(); cur = conn.cursor()
    try:
        url = _setting_get(cur, WOLT_GSHEET_URL_KEY)
        last_raw = _setting_get(cur, WOLT_GSHEET_LAST_KEY)
    finally:
        cur.close(); conn.close()
    sid = google_sheets.sheet_id_from_url(url)
    if not sid:
        raise HTTPException(status_code=400, detail="קודם שומרים כאן את הקישור לגיליון של וולט")
    try:
        offers = google_sheets.read(sid, "offers")
        categories = google_sheets.read(sid, "categories")
    except google_sheets.SheetError as e:
        if e.status in (403, 404):
            raise HTTPException(status_code=400, detail=f"אין לאתר גישה לגיליון. משתפים אותו עם {google_sheets.client_email()} בהרשאת עריכה")
        raise HTTPException(status_code=502, detail=f"גוגל החזירו שגיאה: {e}")
    if not offers:
        raise HTTPException(status_code=400, detail="הלשונית offers בגיליון ריקה. מייצאים קודם מוולט (\"ייצוא אל Google Sheet\")")
    header = [str(h or "").strip() for h in offers[0]]
    col = {h: i for i, h in enumerate(header) if h}
    for need in ("id", "merchant_sku", "name", "price", "category_id"):
        if need not in col:
            raise HTTPException(status_code=400, detail=f"בלשונית offers חסרה העמודה {need}")
    rows = [list(r) + [None] * (len(header) - len(r)) for r in offers[1:] if any(v not in (None, "") for v in r)]
    rows = [[None if v == "" else v for v in r[:len(header)]] for r in rows]
    # What's on Wolt: rows that have a Wolt id (rows without one are only what the site wrote last time)
    sheet_pids = {_pid_from_sku(r[col["merchant_sku"]]) for r in rows if r[col["id"]] not in (None, "")} - {None}
    existing = [r for r in rows if r[col["id"]] not in (None, "")]
    # The sheet is only a full picture of Wolt right after "ייצוא אל Google Sheet". After the site rewrote it
    # (rows without id only), use the snapshot saved from the last real export, so nothing on Wolt looks "new".
    conn = get_conn(); cur = conn.cursor()
    try:
        if existing:
            tmpl = _wolt_sheet_tmpl(cur, header, existing, categories, [])
            _setting_set(cur, WOLT_GSHEET_SNAP_KEY, json.dumps(tmpl))
            # Products that already have a photo on Wolt leave the "photos to upload" list
            if "images" in col:
                with_photo = {_pid_from_sku(r[col["merchant_sku"]]) for r in existing if r[col["images"]] not in (None, "")}
                todo = json.loads(_setting_get(cur, WOLT_PHOTO_TODO_KEY) or "[]")
                if any(p in with_photo for p in todo):
                    _setting_set(cur, WOLT_PHOTO_TODO_KEY, json.dumps([p for p in todo if p not in with_photo]))
            conn.commit()
        else:
            raw = _setting_get(cur, WOLT_GSHEET_SNAP_KEY)
            if not raw:
                raise HTTPException(status_code=409, detail=(
                    "בגיליון אין עכשיו את המוצרים של וולט, אז אי אפשר לדעת מה כבר קיים שם. "
                    "בוולט: \"ייצוא אל Google Sheet\" (לאותו גיליון), ואז לוחצים כאן שוב"))
            tmpl = json.loads(raw)
            tmpl["header"] = header
    finally:
        cur.close(); conn.close()
    known = _wolt_known()
    on_wolt = sheet_pids | set(tmpl.get("skus") or []) | (set(known[0]) if known else set())
    # Guard: the products added last round must be in the sheet now. If not, the sheet is old (not exported
    # again after the import) or the import wasn't approved: preparing now could add them twice.
    if last_raw and not body.force:
        last = json.loads(last_raw)
        missing = [p for p in (last.get("pids") or []) if p not in on_wolt]
        if missing:
            raise HTTPException(status_code=409, detail=(
                f"{len(missing)} מהמוצרים שהוכנו בפעם הקודמת עוד לא מופיעים בגיליון כמוצרים של וולט. "
                "אם אישרת את הייבוא הקודם: מייצאים מחדש מוולט (\"ייצוא אל Google Sheet\") ולוחצים שוב. "
                "אם הייבוא הקודם לא אושר: מסמנים \"להכין שוב גם את מה שהוכן בפעם הקודמת\""))
    if rows and all(r[col["id"]] in (None, "") for r in rows) and not body.force:
        raise HTTPException(status_code=409, detail=(
            "בגיליון יש עכשיו רק את מה שהאתר הכין בפעם הקודמת (עוד לא יוצא מחדש מוולט). "
            "אם אישרת את הייבוא: מייצאים מחדש מוולט ולוחצים שוב. אם לא: מסמנים \"להכין שוב\""))
    conn = get_conn(); cur = conn.cursor()
    try:
        wolt_cat, _ = _wolt_cat_resolver(cur, tmpl)
        # (2) products Wolt has without a category (added by an earlier round): give them their category
        cur.execute("SELECT id, category_id FROM Products;")
        site_cat = dict(cur.fetchall())
        fixes, still_no_cat = [], []
        for r in existing:
            pid = _pid_from_sku(r[col["merchant_sku"]])
            if pid is None or r[col["category_id"]] not in (None, ""):
                continue
            wc = wolt_cat(site_cat.get(pid))
            if wc:
                r = list(r); r[col["category_id"]] = wc
                fixes.append(r)
            else:
                still_no_cat.append(r[col["name"]])
        # (1) new site products
        wolt_items = list(tmpl.get("items") or []) + (known[2] if known else [])
        wolt_names = {_name_key(i.get("name")) for i in wolt_items}
        new_rows, maybe, counts = _wolt_sheet_new_rows(cur, tmpl, on_wolt, wolt_names, wolt_items, None, True)
        if not fixes and not new_rows:
            return {"added": 0, "categorized": 0, "nothing": True, "maybe": [{"name": m["name"], "wolt_name": m["wolt_name"]} for m in maybe[:30]],
                    "no_category_left": still_no_cat[:30]}
        # Safety net: a round adds tens of products, never a large part of the shop. Many more means the site
        # doesn't see what's on Wolt; writing them would let the import duplicate the whole shop.
        if len(new_rows) > max(150, len(on_wolt) // 4):
            raise HTTPException(status_code=409, detail=(
                f"האתר מצא {len(new_rows)} מוצרים \"חדשים\", וזה יותר מדי: כנראה הוא לא רואה מה כבר יש בוולט. "
                "לא כתבתי כלום לגיליון. בוולט: \"ייצוא אל Google Sheet\" (לאותו גיליון), ואז לוחצים כאן שוב"))
        try:
            google_sheets.replace(sid, "offers", [header] + fixes + [line for _, line in new_rows])
        except google_sheets.SheetError as e:
            raise HTTPException(status_code=502, detail=f"הכתיבה לגיליון נכשלה: {e}")
        pids = [pid for pid, _ in new_rows]
        if pids:
            cur.execute("UPDATE Products SET wolt_exported_at = NOW() WHERE id = ANY(%s);", (pids,))
            _wolt_photo_todo_add(cur, counts["with_image"])
        _setting_set(cur, WOLT_GSHEET_LAST_KEY, json.dumps({"pids": pids, "at": datetime.now(timezone.utc).isoformat(),
                                                             "added": len(pids), "categorized": len(fixes)}))
        conn.commit()
    finally:
        cur.close(); conn.close()
    summary = {"added": len(new_rows), "categorized": len(fixes), "no_image": counts["no_image"],
               "photos_to_upload": len(counts["with_image"]),
               "maybe_on_wolt": len(maybe), "maybe": [{"name": m["name"], "wolt_name": m["wolt_name"]} for m in maybe[:30]],
               "no_category_left": still_no_cat[:30], "no_category_new": counts["no_category"]}
    _audit(sess, "wolt_gsheet_prepare", "wolt", None, {k: v for k, v in summary.items() if k not in ("maybe", "no_category_left")})
    return summary

@app.get("/api/admin/wolt/import-sheet")
def wolt_import_sheet_status(sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    raw = _setting_get(cur, WOLT_SHEET_KEY); cur.close(); conn.close()
    t = json.loads(raw) if raw else None
    return {"saved": bool(t), "saved_at": t and t.get("saved_at"), "count": t and t.get("count")}

@app.post("/api/admin/wolt/import-sheet")
async def wolt_import_sheet(file: Optional[UploadFile] = File(None), since: Optional[str] = Form(None),
                            include_exported: bool = Form(False), sess: dict = Depends(require_admin)):
    """A file for Wolt's "ייבוא רישום מ-Google Sheets" with only the new site products, in Wolt's exact format.
    Wolt's listing file (Merchant Admin "ייצוא אל Google Sheet", downloaded as xlsx) is uploaded once: the site
    keeps its columns, categories and category mapping. After that each click needs no upload. What's already
    on Wolt: the SKUs in that file, the last menu check, and products already put in an earlier file."""
    import io, openpyxl
    from fastapi.responses import Response
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    since_date = None
    if since:
        try:
            since_date = date.fromisoformat(since.strip()[:10])
        except ValueError:
            raise HTTPException(status_code=400, detail="תאריך לא תקין")
    conn = get_conn(); cur = conn.cursor()
    try:
        if file is not None and file.filename:
            data = await file.read(25 * 1024 * 1024 + 1)
            if len(data) > 25 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="הקובץ גדול מדי")
            try:
                wb_in = openpyxl.load_workbook(io.BytesIO(data))
            except Exception:
                raise HTTPException(status_code=400, detail="לא הצלחתי לפתוח את הקובץ. צריך את הקובץ שוולט יצרו ב\"ייצוא אל Google Sheet\", שהורד כ-xlsx")
            if "offers" not in wb_in.sheetnames:
                raise HTTPException(status_code=400, detail="בקובץ אין לשונית offers. צריך את הקובץ מ\"ייצוא אל Google Sheet\" בוולט")
            tmpl = _wolt_sheet_template_from(wb_in, cur)
            _setting_set(cur, WOLT_SHEET_KEY, json.dumps(tmpl, ensure_ascii=False, default=str))
            conn.commit()
        else:
            raw = _setting_get(cur, WOLT_SHEET_KEY)
            if not raw:
                raise HTTPException(status_code=400, detail="בפעם הראשונה צריך להעלות פעם אחת את הקובץ מוולט (\"ייצוא אל Google Sheet\")")
            tmpl = json.loads(raw)
        wolt_skus = set(tmpl.get("skus") or [])
        wolt_items = list(tmpl.get("items") or [])
        known = _wolt_known()
        if known:
            wolt_skus |= set(known[0])
            wolt_items += known[2]
        wolt_names = {_name_key(i.get("name")) for i in wolt_items}
        new_rows, maybe, counts = _wolt_sheet_new_rows(cur, tmpl, wolt_skus, wolt_names, wolt_items, since_date, include_exported)
        if not new_rows:
            raise HTTPException(status_code=400, detail="✓ אין מוצרים חדשים לוולט" + (f" ({counts['sent_before']} כבר יצאו בקובץ קודם)" if counts.get("sent_before") else "")
                                + (f". {len(maybe)} דומים בשם למוצר בוולט, לבדיקה" if maybe else ""))
        # Mark what went out, so the next file has only what was added since
        cur.execute("UPDATE Products SET wolt_exported_at = NOW() WHERE id = ANY(%s);", ([pid for pid, _ in new_rows],))
        _wolt_photo_todo_add(cur, counts["with_image"])
        conn.commit()
    finally:
        cur.close(); conn.close()
    wb = Workbook(); wb.remove(wb.active)
    for name in ("categories", "options"):
        sh = wb.create_sheet(name)
        for r in tmpl.get(name) or []:
            sh.append(r)
    ws = wb.create_sheet("offers")
    ws.append(tmpl["header"])
    for c in ws[1]:
        c.font = Font(bold=True)
    fill = PatternFill("solid", fgColor="FFF2B3")
    for _, line in new_rows:
        ws.append(line)
        for c in ws[ws.max_row]:
            c.fill = fill
    buf = io.BytesIO(); wb.save(buf)
    summary = {"added": len(new_rows), "no_category": counts["no_category"], "no_image": counts["no_image"],
               "photos_to_upload": len(counts["with_image"]),
               "maybe_on_wolt": len(maybe), "maybe": [{"name": m["name"], "wolt_name": m["wolt_name"]} for m in maybe[:30]],
               "sent_before": counts["sent_before"], "template_at": tmpl.get("saved_at")}
    _audit(sess, "wolt_import_sheet", "wolt", None, {k: v for k, v in summary.items() if k != "maybe"})
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="wolt-new-products.xlsx"',
                             "X-Summary": json.dumps(summary, ensure_ascii=True), "Access-Control-Expose-Headers": "X-Summary",
                             "Cache-Control": "no-store"})

@app.get("/api/admin/wolt/helper")
def wolt_helper_list(since: Optional[str] = None, sess: dict = Depends(require_admin)):
    """The Wolt helper page: new site products that aren't on Wolt yet, with every field ready to copy into
    Wolt's "create item" form. Wolt's API can't create items for shops, so they are added there by hand."""
    known = _wolt_known()
    if known is None:
        raise HTTPException(status_code=409, detail="צריך קודם \"בדיקת התפריט בוולט\", כדי לדעת מה כבר יש שם")
    since_date = None
    if since:
        try:
            since_date = date.fromisoformat(since.strip()[:10])
        except ValueError:
            raise HTTPException(status_code=400, detail="תאריך לא תקין")
    conn = get_conn(); cur = conn.cursor()
    try:
        rows, maybe, counts = _wolt_new_selection(cur, *known, since_date=since_date, only_listed=True)
        ids = [_pid_from_sku(r["sku"]) for r in rows] + [m["id"] for m in maybe]
        extra = {}
        if ids:
            cur.execute("SELECT id, notes, barcode, image_url, category_id, units_per_package, weight_grams, size_unit "
                        "FROM Products WHERE id = ANY(%s);", (ids,))
            for pid, notes, barcode, image, cat_id, units, weight, unit in cur.fetchall():
                chain = [n for _, n in _category_chain(cur, cat_id)] if cat_id else []
                extra[pid] = {"notes": notes, "barcode": barcode, "image": image, "category_path": " > ".join(chain),
                              "units": units, "weight": weight, "unit": unit}
    finally:
        cur.close(); conn.close()
    def item(pid, name, price, category=None, maybe_like=None):
        e = extra.get(pid, {})
        grams, ml = _size_from_name(name)
        if e.get("weight"):
            if e.get("unit") == "ml":
                ml = e["weight"]
            else:
                grams = e["weight"]
        image, wide = _wolt_image_urls(e.get("image"))
        return {"id": pid, "sku": wolt_sku(pid), "name": name, "description": e.get("notes") or "",
                "site_price": float(price), "wolt_price": invoice_ai.wolt_price_from_site(price) if float(price) > 0 else None,
                "barcode": e.get("barcode") or "", "category": category or (e.get("category_path") or "").split(" > ")[-1],
                "category_path": e.get("category_path") or "", "grams": grams, "ml": ml, "units": e.get("units"),
                "image": image, "image_wide": wide, "maybe_like": maybe_like}
    items = [item(_pid_from_sku(r["sku"]), r["name"], r["price"], r["category"]) for r in rows]
    items += [item(m["id"], m["name"], m["price"], None, {"name": m["wolt_name"], "price": m["wolt_price"], "score": m["score"]})
              for m in maybe]
    at = _wolt_menu_job.get("at")
    return {"items": items, "checked_at": datetime.fromtimestamp(at, timezone.utc).isoformat() if at else None, **counts}

class WoltHelperDone(BaseModel):
    done: bool = True

@app.post("/api/admin/wolt/helper/{pid}/done")
def wolt_helper_done(pid: int, body: WoltHelperDone, sess: dict = Depends(require_admin)):
    """Mark a product as added to Wolt by hand (or undo), so it leaves the helper list and the export file."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE Products SET wolt_exported_at = " + ("NOW()" if body.done else "NULL") + " WHERE id = %s RETURNING name;", (pid,))
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="המוצר לא נמצא")
    _audit(sess, "wolt_helper_done" if body.done else "wolt_helper_undo", "product", pid, {"name": r[0]})
    return {"ok": True}

@app.get("/api/admin/wolt/photos")
def wolt_photos_list(sess: dict = Depends(require_admin)):
    """Products that went to Wolt through the import sheet without their photo (Wolt refuses outside photos there)."""
    conn = get_conn(); cur = conn.cursor()
    try:
        todo = json.loads(_setting_get(cur, WOLT_PHOTO_TODO_KEY) or "[]")
        rows = []
        if todo:
            cur.execute("SELECT id, name, image_url FROM Products WHERE id = ANY(%s) AND COALESCE(image_url, '') <> '';", (todo,))
            found = {r[0]: r for r in cur.fetchall()}
            rows = [found[p] for p in todo if p in found]
    finally:
        cur.close(); conn.close()
    items = []
    for pid, name, image in rows:
        img, wide = _wolt_image_urls(image)
        items.append({"id": pid, "sku": wolt_sku(pid), "name": name, "image": img, "image_wide": wide})
    return {"items": items}

@app.post("/api/admin/wolt/photos/{pid}/done")
def wolt_photo_done(pid: int, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    todo = json.loads(_setting_get(cur, WOLT_PHOTO_TODO_KEY) or "[]")
    _setting_set(cur, WOLT_PHOTO_TODO_KEY, json.dumps([p for p in todo if p != pid]))
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "wolt_photo_done", "product", pid, {})
    return {"ok": True}

@app.post("/api/admin/wolt/copy-images")
def wolt_copy_images(sess: dict = Depends(require_admin)):
    """Gives every site product that has no photo the photo of its Wolt item (from the last menu check).
    Linked by SKU (BP-...), or else by the same barcode. Products that already have a photo are left alone."""
    j = _wolt_menu()
    if j.get("state") != "ready" or "wolt_items" not in j:
        raise HTTPException(status_code=400, detail="קודם מריצים \"בדיקת התפריט בוולט\"")
    conn = get_conn(); cur = conn.cursor()
    # No photo, or only a link to a photo elsewhere (an earlier import kept Wolt's link): save a copy on the site
    cur.execute("SELECT id, COALESCE(barcode, '') FROM Products WHERE COALESCE(image_url, '') = '' OR image_url LIKE 'http%';")
    rows = cur.fetchall(); cur.close(); conn.close()
    missing = {r[0] for r in rows}
    by_barcode = {}
    for pid, bc in rows:
        if bc:
            for v in _barcode_variants(bc):
                by_barcode.setdefault(v, pid)
    sources = {}
    for it in j["wolt_items"].values():
        if not it.get("image"):
            continue
        pid = it.get("pid") if it.get("pid") in missing else by_barcode.get(it.get("gtin") or "")
        if pid in missing and pid not in sources:
            sources[pid] = it["image"]
    if not sources:
        raise HTTPException(status_code=400, detail="✓ אין מוצרים באתר בלי תמונה שיש להם תמונה בוולט")
    added = queue_auto_images(list(sources), sources)
    _audit(sess, "wolt_copy_images", "products", None, {"queued": added})
    return {"queued": added, "without_photo": len(missing)}

_CONTENT_LABELS = {"name": "שם", "description": "תיאור", "image": "תמונה"}

def _wolt_content_changes(cur):
    """Open name/description/photo changes for products that are on Wolt (as far as the last menu check
    knows; before any check, every change is listed)."""
    cur.execute("""SELECT c.product_id, c.field, c.old_value, c.new_value, c.changed_at, p.name
                   FROM wolt_content_changes c JOIN Products p ON p.id = c.product_id
                   ORDER BY c.changed_at DESC;""")
    rows = cur.fetchall()
    j = _wolt_menu()
    on_wolt = j.get("wolt_skus") if j.get("state") == "ready" and j.get("wolt_skus") else None
    out = []
    for pid, field, old, new, at, name in rows:
        if on_wolt is not None and pid not in on_wolt:
            continue
        out.append({"product_id": pid, "sku": wolt_sku(pid), "product_name": name, "field": field,
                    "field_label": _CONTENT_LABELS.get(field, field), "old": old, "new": new,
                    "changed_at": at.isoformat() if at else None})
    return out

def _abs_image(url):
    """Full link to a product photo, preferring the 16:9 copy Wolt asks for."""
    if not url:
        return ""
    if url.startswith("/images/") and url.endswith(".jpg") and not url.endswith("-wide.jpg"):
        wide = url[:-4] + "-wide.jpg"
        if os.path.isfile(os.path.join(IMAGES_DIR, os.path.basename(wide))):
            url = wide
    return SITE_URL.rstrip("/") + url if url.startswith("/") else url

@app.get("/api/admin/wolt/content-changes")
def wolt_content_changes_list(sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    try:
        items = _wolt_content_changes(cur)
    finally:
        cur.close(); conn.close()
    return {"changes": items, "products": len({c["product_id"] for c in items})}

@app.get("/api/admin/wolt/content-changes/file")
def wolt_content_changes_file(sess: dict = Depends(require_admin)):
    """Excel for the Wolt rep: one row per product with the new name / description / photo link."""
    import io, pandas as pd
    from fastapi.responses import Response
    conn = get_conn(); cur = conn.cursor()
    try:
        items = _wolt_content_changes(cur)
    finally:
        cur.close(); conn.close()
    if not items:
        raise HTTPException(status_code=400, detail="✓ אין שינויים שמחכים לוולט")
    rows = {}
    for c in items:
        r = rows.setdefault(c["product_id"], {"sku": c["sku"], "name_before": "", "new_name": "", "new_description": "", "new_image_url": ""})
        if c["field"] == "name":
            r["name_before"], r["new_name"] = c["old"] or "", c["new"] or ""
        elif c["field"] == "description":
            r["new_description"] = c["new"] or ""
        else:
            r["new_image_url"] = _abs_image(c["new"])
        if not r["name_before"]:
            r["name_before"] = c["product_name"]
    buf = io.BytesIO()
    pd.DataFrame(list(rows.values())).to_excel(buf, index=False, sheet_name="changes_for_wolt")
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="bake-party-wolt-changes.xlsx"'})

class ContentDoneItem(BaseModel):
    product_id: int
    field: str

class ContentDoneBody(BaseModel):
    product_ids: Optional[List[int]] = None    # None (and no items) = everything listed now
    items: Optional[List[ContentDoneItem]] = None   # one change at a time ("עדכנתי" next to it)

@app.post("/api/admin/wolt/content-changes/done")
def wolt_content_changes_done(body: ContentDoneBody, sess: dict = Depends(require_admin)):
    """Marks changes as passed on to Wolt (they leave the list)."""
    conn = get_conn(); cur = conn.cursor()
    try:
        if body.items:
            n = 0
            for it in body.items:
                cur.execute("DELETE FROM wolt_content_changes WHERE product_id = %s AND field = %s;", (it.product_id, it.field))
                n += cur.rowcount
            ids = list({it.product_id for it in body.items})
        else:
            ids = body.product_ids if body.product_ids is not None else list({c["product_id"] for c in _wolt_content_changes(cur)})
            cur.execute("DELETE FROM wolt_content_changes WHERE product_id = ANY(%s);", (ids,))
            n = cur.rowcount
        conn.commit()
    finally:
        cur.close(); conn.close()
    _audit(sess, "wolt_content_done", "products", None, {"products": len(ids), "changes": n})
    return {"ok": True, "cleared": n}

@app.get("/api/admin/wolt/item-check")
def wolt_item_check(product: str, sess: dict = Depends(require_admin)):
    """One product side by side: what the site says, and every Wolt item linked to it (by SKU or barcode),
    as read in the last menu check."""
    digits = "".join(ch for ch in product if ch.isdigit())
    if not digits:
        raise HTTPException(status_code=400, detail="מקלידים מספר מוצר מהאתר (המספר שאחרי p= בקישור)")
    pid = int(digits) if len(digits) <= 7 else None
    conn = get_conn(); cur = conn.cursor()
    if pid is not None:
        cur.execute("SELECT id, name, stock_quantity, barcode, price, image_url FROM Products WHERE id = %s;", (pid,))
    else:
        cur.execute("SELECT id, name, stock_quantity, barcode, price, image_url FROM Products WHERE ltrim(barcode, '0') = ltrim(%s, '0') LIMIT 1;", (digits,))
    r = cur.fetchone(); cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="המוצר לא נמצא באתר")
    site = {"id": r[0], "name": r[1], "in_stock": (r[2] or 0) > 0, "barcode": r[3], "price": float(r[4]), "sku": wolt_sku(r[0]),
            "image": r[5] or None, "wolt_price": invoice_ai.wolt_price_from_site(float(r[4])) if float(r[4]) > 0 else None}
    # What happened to this product's updates: waiting in the queue, and what was last sent to Wolt
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT queued_at, with_price FROM wolt_sync_queue WHERE product_id = %s;", (r[0],))
    q = cur.fetchone()
    cur.execute("SELECT sent_at, price_cents, enabled, in_stock FROM wolt_sync_sent WHERE product_id = %s;", (r[0],))
    sent = cur.fetchone()
    paused = _setting_get(cur, "wolt_sync_paused") == "1"
    cur.close(); conn.close()
    site["queued"] = {"at": q[0].isoformat(), "with_price": q[1], "paused": paused} if q else None
    site["last_sent"] = ({"at": sent[0].isoformat(), "price": sent[1] / 100 if sent[1] is not None else None,
                          "enabled": sent[2], "in_stock": sent[3]} if sent else None)
    j = _wolt_menu()
    if j.get("state") != "ready" or "wolt_items" not in j:
        return {"site": site, "wolt": None, "checked_at": None}
    bc = (r[3] or "").lstrip("0")
    items = [dict(v, wolt_id=k, by="SKU" if v.get("pid") == r[0] else "ברקוד") for k, v in j["wolt_items"].items()
             if v.get("pid") == r[0] or (bc and (v.get("gtin") or "").lstrip("0") == bc)]
    return {"site": site, "wolt": items, "checked_at": datetime.fromtimestamp(j["at"], timezone.utc).isoformat() if j.get("at") else None}

@app.post("/api/admin/wolt/import-missing-products")
def wolt_import_missing_products(sess: dict = Depends(require_admin)):
    """Adds to the site every product that's on Wolt but not on the site (from the last menu check):
    name, description, barcode, weight, image, availability, and price = Wolt's price / 1.3 rounded up to x.90.
    The category is the site category with the same name as one of the item's Wolt categories.
    Nothing is sent back to Wolt: its prices stay exactly as they are."""
    j = _wolt_menu()
    if j.get("state") != "ready" or "wolt_items" not in j:
        raise HTTPException(status_code=400, detail="קודם מריצים \"בדיקת התפריט בוולט\"")
    missing = {r["wolt_id"] for r in j.get("completion", []) if r["match"] == "none"}
    if not missing:
        raise HTTPException(status_code=400, detail="✓ אין מוצרים שקיימים בוולט ולא באתר")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""SELECT c.id, c.name, (SELECT COUNT(*) FROM Categories s WHERE s.parent_id = c.id) FROM Categories c;""")
    cats = defaultdict(list)
    for cid, cname, nsub in cur.fetchall():
        cats[_name_key(cname)].append((nsub == 0, cid))          # prefer a leaf category on equal names
    cur.execute("SELECT name FROM Products;")
    existing = {_name_key(r[0]) for r in cur.fetchall()}
    created, no_category = [], []
    for wid in missing:
        d = j["wolt_items"].get(wid)
        if not d or not d["name"] or _name_key(d["name"]) in existing:
            continue
        cat_id = None
        for wc in d["categories"]:
            options = sorted(cats.get(_name_key(wc), []), reverse=True)
            if options:
                cat_id = options[0][1]; break
        price = _wolt_price(d["price"], True, "nine") if d["price"] else 0
        cur.execute("""INSERT INTO Products (name, category_id, price, stock_quantity, weight_grams, units_per_package,
                                             image_url, notes, barcode, created_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW()) RETURNING id;""",
                    (d["name"][:500], cat_id, price, 100 if d["available"] else 0, d["weight"], d["units"],
                     None, d["description"] or None, d["gtin"]))
        pid = cur.fetchone()[0]
        if cat_id:
            cur.execute("INSERT INTO product_categories (product_id, category_id) VALUES (%s,%s) ON CONFLICT DO NOTHING;", (pid, cat_id))
        else:
            no_category.append({"id": pid, "name": d["name"]})
        existing.add(_name_key(d["name"]))
        created.append({"id": pid, "name": d["name"], "sku": wolt_sku(pid), "price": price, "image": d.get("image")})
    if not created:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="✓ כל המוצרים האלה כבר קיימים באתר")
    if created:
        # They match Wolt already: don't send them back (that would change Wolt's prices by the rounding)
        cur.execute("DELETE FROM wolt_sync_queue WHERE product_id = ANY(%s);", ([c["id"] for c in created],))
    conn.commit(); cur.close(); conn.close()
    # Photos: a copy is saved on the site (a link to Wolt's image could stop working)
    photos = {c["id"]: c["image"] for c in created if c.get("image")}
    if photos:
        queue_auto_images(list(photos), photos)
    summary = {"created": len(created), "without_category": len(no_category), "photos": len(photos)}
    _audit(sess, "wolt_import_missing_products", "wolt", None, summary)
    return {**summary, "products": created, "no_category": no_category}

class ImportAvailabilityBody(BaseModel):
    overwrite_site: bool = False

@app.post("/api/admin/wolt/import-availability")
def wolt_import_availability(sess: dict = Depends(require_admin), body: Optional[ImportAvailabilityBody] = None):
    """Copies in-stock / sold-out from Wolt to the site, for every product linked by SKU, using the last
    menu check. Meant for going live, while Wolt holds the up-to-date stock. Afterwards the site leads:
    once it does, this overwrites stock set by hand on the site, so it needs an explicit confirmation."""
    conn = get_conn(); cur = conn.cursor()
    locked = _setting_get(cur, "wolt_site_is_source") == "1"
    cur.close(); conn.close()
    if locked and not (body and body.overwrite_site):
        raise HTTPException(status_code=409, detail="האתר הוא כבר המקור למלאי. קליטה מוולט תדרוס את המלאי שעדכנת באתר, ולכן היא נעולה.")
    j = _wolt_menu()
    if j.get("state") != "ready" or "wolt_avail" not in j:
        raise HTTPException(status_code=400, detail="קודם מריצים \"בדיקת התפריט בוולט\"")
    avail = j["wolt_avail"]
    if not avail:
        raise HTTPException(status_code=400, detail="לאף מוצר בוולט עוד אין SKU, אז אין מה להעתיק")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, stock_quantity FROM Products WHERE id = ANY(%s);", (list(avail.keys()),))
    to_in, to_out = [], []
    for pid, stock in cur.fetchall():
        on_site = (stock or 0) > 0
        if avail[pid] and not on_site:
            to_in.append(pid)
        elif not avail[pid] and on_site:
            to_out.append(pid)
    if to_in:
        cur.execute("UPDATE Products SET stock_quantity = 100 WHERE id = ANY(%s);", (to_in,))
    if to_out:
        cur.execute("UPDATE Products SET stock_quantity = 0 WHERE id = ANY(%s);", (to_out,))
    changed = to_in + to_out
    if changed:
        # These now match Wolt already: no need to send them back
        cur.execute("DELETE FROM wolt_sync_queue WHERE product_id = ANY(%s);", (changed,))
    _setting_set(cur, "wolt_site_is_source", "1")
    conn.commit(); cur.close(); conn.close()
    summary = {"linked": len(avail), "back_in_stock": len(to_in), "sold_out": len(to_out)}
    _audit(sess, "wolt_import_availability", "wolt", None, summary)
    return summary

@app.post("/api/admin/wolt/sync-all")
def wolt_sync_all(sess: dict = Depends(require_admin)):
    """Queues every product, for a full price/stock refresh on Wolt (sent in batches as the rate limit allows)."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("INSERT INTO wolt_sync_queue (product_id, with_price) SELECT id, FALSE FROM Products ON CONFLICT (product_id) DO UPDATE SET queued_at = NOW();")
    n = cur.rowcount
    _setting_set(cur, "wolt_site_is_source", "1")       # from now on the site leads (daily full refresh on)
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "wolt_sync_all", "wolt", None, {"products": n})
    return {"queued": n}


# --- Wolt orders on the staff board ---
WOLT_STATUS_HE = {"received": "חדשה, ממתינה לאישור", "production": "בהכנה", "ready": "מוכנה", "delivered": "נמסרה",
                  "rejected": "בוטלה", "other": "אחר"}

def _wolt_norm_status(raw):
    """Webhook statuses are uppercase and differ from the Order API's; map both to one set."""
    st = str(raw or "").strip().lower()
    return {"created": "received", "acknowledged": "received", "fetched": "received", "canceled": "rejected",
            "cancelled": "rejected"}.get(st, st or None)

def _wolt_api(method, path, venue_id, body=None):
    """Calls Wolt's Order API for a venue with its (auto-refreshed) access token."""
    import urllib.request, urllib.error
    token = wolt_access_token(venue_id)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(WOLT_API_BASE.rstrip("/") + path, data=data, method=method,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                          **({"Content-Type": "application/json"} if data else {})})
    try:
        resp = urllib.request.urlopen(req, timeout=20)
        raw = resp.read()
        return json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        print(f"[WOLT] {method} {path} -> {e.code}: {detail}")
        raise WoltApiError(e.code, detail)

class WoltApiError(RuntimeError):
    def __init__(self, code, detail):
        super().__init__(f"וולט החזירו שגיאה {code}")
        self.code, self.detail = code, detail

# An order only moves forward. A status read back from Wolt right after a change can still show the
# previous state for a moment, so a fetched status never overrides a later one we already know.
_WOLT_RANK_SQL = ("CASE {x} WHEN 'received' THEN 1 WHEN 'production' THEN 2 WHEN 'ready' THEN 3 "
                  "WHEN 'delivered' THEN 4 WHEN 'rejected' THEN 4 ELSE 0 END")
_WOLT_FORWARD_SQL = ("CASE WHEN {new} IS NULL THEN wolt_orders.status WHEN " + _WOLT_RANK_SQL.format(x="{new}") +
                     " >= " + _WOLT_RANK_SQL.format(x="wolt_orders.status") + " THEN {new} ELSE wolt_orders.status END")

def _cents(obj):
    try:
        return int((obj or {}).get("amount"))
    except (TypeError, ValueError):
        return None

def _wolt_sync_order(order_id, venue_id, status_hint=None, fetch=None):
    """Keeps wolt_orders up to date. The full order is fetched when it's new, and again at "ready"
    (in retail, items can change while the order is picked)."""
    status = _wolt_norm_status(status_hint)
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute("INSERT INTO wolt_orders (order_id, venue_id, status) VALUES (%s,%s,%s) "
                    "ON CONFLICT (order_id) DO UPDATE SET status = " + _WOLT_FORWARD_SQL.format(new="EXCLUDED.status") + ", updated_at = NOW() "
                    "RETURNING fetched_at;", (order_id, venue_id, status))
        fetched_at = cur.fetchone()[0]
        conn.commit()
        if fetch is None:
            fetch = fetched_at is None or status in ("ready", "received")
        if not fetch:
            return
        try:
            o = _wolt_api("GET", f"/v2/orders/{order_id}", venue_id) or {}
        except Exception as e:
            cur.execute("UPDATE wolt_orders SET last_error = %s WHERE order_id = %s;", (str(e)[:300], order_id))
            conn.commit(); return
        # Map the order's lines to site products: SKU = our product id, GTIN = barcode
        items = []
        cur.execute("SELECT id, name, barcode FROM Products;")
        by_id, by_barcode = {}, {}
        for pid, name, bc in cur.fetchall():
            by_id[pid] = (pid, name)
            if bc:
                by_barcode[bc] = (pid, name)
        item_types = {str(it.get("item_type") or "") for it in o.get("items") or []}
        if item_types:
            _setting_set(cur, "wolt_venue_kind", "retail" if any("retail" in t for t in item_types) else "restaurant")
        for it in o.get("items") or []:
            price = it.get("item_price") or {}
            prod = by_id.get(_pid_from_sku(it.get("sku"))) or by_barcode.get(str(it.get("gtin") or "").strip())
            items.append({"name": it.get("name"), "count": it.get("count"), "sku": it.get("sku"), "gtin": it.get("gtin"),
                          "unit_cents": _cents(price.get("unit_price")), "total_cents": _cents(price.get("total")),
                          "product_id": prod[0] if prod else None, "product_name": prod[1] if prod else None})
        total = (o.get("basket_price") or {}).get("total") or {}
        cur.execute("""UPDATE wolt_orders SET order_number = %s, status = """ + _WOLT_FORWARD_SQL.format(new="%s::text") + """, delivery_type = %s,
                           consumer_name = %s, consumer_comment = %s, items = %s, total_cents = %s, currency = %s,
                           wolt_created_at = %s, fetched_at = NOW(), last_error = NULL, updated_at = NOW()
                       WHERE order_id = %s;""",
                    (o.get("order_number"), *[_wolt_norm_status(o.get("order_status"))] * 3, (o.get("delivery") or {}).get("type"),
                     o.get("consumer_name"), o.get("consumer_comment"), json.dumps(items, ensure_ascii=False),
                     _cents(total), total.get("currency"), o.get("created_at"), order_id))
        conn.commit()
    except Exception as e:
        print(f"[WOLT] order sync failed for {order_id}: {e}")
    finally:
        cur.close(); conn.close()

@app.get("/api/staff/wolt-orders")
def staff_wolt_orders(sess: dict = Depends(require_staff)):
    """Wolt orders for the staff board: open ones, plus those closed in the last 24 hours."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM wolt_connection WHERE status = 'active';")
    connected = cur.fetchone()[0] > 0
    # Notifications whose order was never fetched (e.g. received before this feature, or Wolt was briefly
    # unreachable) are picked up here, a few at a time, in the background
    cur.execute("""SELECT DISTINCT ON (e.order_id) e.order_id, e.venue_id, e.status FROM wolt_events e
                   WHERE e.order_id IS NOT NULL AND e.venue_id IS NOT NULL AND e.received_at > NOW() - INTERVAL '2 days'
                     AND NOT EXISTS (SELECT 1 FROM wolt_orders o WHERE o.order_id = e.order_id)
                   ORDER BY e.order_id, e.id DESC LIMIT 5;""")
    for oid, vid, st in cur.fetchall():
        threading.Thread(target=_wolt_sync_order, args=(oid, vid, st), daemon=True).start()
    cur.execute("""SELECT order_id, order_number, status, delivery_type, consumer_name, consumer_comment, items,
                          total_cents, currency, COALESCE(wolt_created_at, updated_at), last_error
                   FROM wolt_orders
                   WHERE status NOT IN ('delivered', 'rejected') OR updated_at > NOW() - INTERVAL '24 hours'
                   ORDER BY COALESCE(wolt_created_at, updated_at) DESC LIMIT 40;""")
    orders = [{"id": r[0], "number": r[1], "status": r[2], "status_he": WOLT_STATUS_HE.get(r[2] or "", r[2] or "ממתין לפרטים"),
               "delivery_type": r[3], "name": r[4], "comment": r[5], "items": json.loads(r[6]) if r[6] else [],
               "total": (r[7] or 0) / 100 if r[7] is not None else None, "currency": r[8],
               "created_at": r[9].isoformat() if r[9] else None, "error": r[10]} for r in cur.fetchall()]
    cur.close(); conn.close()
    return {"connected": connected, "test_mode": WOLT_ENV == "development", "orders": orders}

class WoltOrderAction(BaseModel):
    action: str                  # accept | ready | delivered | reject | refresh
    reason: Optional[str] = None

@app.post("/api/staff/wolt-orders/{order_id}/action")
def staff_wolt_order_action(order_id: str, body: WoltOrderAction, sess: dict = Depends(require_staff)):
    """In Wolt's TEST environment, staff can play the part of Wolt's tablet (accept / ready / reject).
    In the real store this is done on Wolt's tablet, so these are refused outside test mode."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT venue_id FROM wolt_orders WHERE order_id = %s;", (order_id,))
    r = cur.fetchone(); cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="הזמנה לא נמצאה")
    venue = r[0]
    if body.action == "refresh":
        _wolt_sync_order(order_id, venue, None, fetch=True)
        return {"ok": True}
    if WOLT_ENV != "development":
        raise HTTPException(status_code=403, detail="בחנות האמיתית מאשרים הזמנות באייפד של וולט")
    paths = {"accept": ("/accept", None, "production"), "ready": ("/ready", None, "ready"),
             "delivered": ("/delivered", None, "delivered"),
             "reject": ("/reject", {"reason": (body.reason or "המוצר אזל מהמלאי")[:200]}, "rejected")}
    if body.action not in paths:
        raise HTTPException(status_code=400, detail="פעולה לא מוכרת")
    path, payload, new_status = paths[body.action]
    try:
        _wolt_api("PUT", f"/orders/{order_id}{path}", venue, payload)
    except WoltApiError as e:
        # "Order already moved to READY state": the order is already where we wanted it (e.g. a double tap)
        if e.code == 409 and "already" in e.detail.lower():
            import re
            m = re.search(r"to (\w+) state", e.detail, re.I)
            _wolt_sync_order(order_id, venue, (m.group(1) if m else new_status), fetch=False)
            return {"ok": True, "already": True}
        raise HTTPException(status_code=502, detail=f"וולט לא אישרו את הפעולה ({e.code})")
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    _audit(sess, "wolt_order_" + body.action, "wolt_order", None, {"order": order_id})
    _wolt_sync_order(order_id, venue, new_status, fetch=(new_status == "ready"))
    return {"ok": True}

@app.get("/api/admin/wolt/events")
def wolt_events(limit: int = 50, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, event_type, order_id, status, venue_id, verified, received_at FROM wolt_events ORDER BY id DESC LIMIT %s;", (max(1, min(limit, 200)),))
    rows = [{"id": r[0], "type": r[1], "order_id": r[2], "status": r[3], "venue_id": r[4], "verified": r[5], "at": r[6].isoformat()}
            for r in cur.fetchall()]
    cur.close(); conn.close()
    return rows


# --- Backups ---
# Never exported: login sessions and one-time tokens (useless after a restore, and dangerous if leaked)
_BACKUP_SKIP_TABLES = {"sessions", "login_challenges", "password_resets", "wolt_connection"}
# Secrets removed from the export: 2FA keys (staff re-enroll after a restore) and the unsubscribe-link key
_BACKUP_SKIP_COLUMNS = {"users": {"totp_secret", "totp_pending", "backup_codes"}}
_BACKUP_SKIP_SETTINGS = {"unsub_secret"}
AUTO_BACKUP_DAYS = int(os.environ.get("AUTO_BACKUP_DAYS", "7") or 0)   # 0 turns the emailed backup off
_BACKUP_EMAIL_MAX = 9 * 1024 * 1024

def _build_backup():
    """All tables as JSON inside a zip. Returns (filename, bytes, table_counts)."""
    import io, zipfile
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY table_name;")
    tables = [r[0] for r in cur.fetchall() if r[0] not in _BACKUP_SKIP_TABLES]
    data, counts = {}, {}
    for t in tables:
        cur.execute(f'SELECT * FROM "{t}";')   # names come from the catalog, not from the user
        cols = [d[0] for d in cur.description]
        skip = _BACKUP_SKIP_COLUMNS.get(t, set())
        rows = [{c: v for c, v in zip(cols, r) if c not in skip} for r in cur.fetchall()]
        if t == "settings":
            rows = [r for r in rows if r.get("key") not in _BACKUP_SKIP_SETTINGS]
        data[t] = rows; counts[t] = len(rows)
    cur.close(); conn.close()
    now = datetime.now(ZoneInfo("Asia/Jerusalem"))
    doc = {"app": "bake-party", "format": 1, "created_at": now.isoformat(timespec="seconds"), "tables": data}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("backup.json", json.dumps(doc, ensure_ascii=False, default=str, indent=1))
    return f"bake-party-backup-{now:%Y-%m-%d}.zip", buf.getvalue(), counts

@app.get("/api/admin/backup")
def admin_backup(sess: dict = Depends(require_admin)):
    """Download a full backup of the database (admins only, audited)."""
    from fastapi.responses import Response
    name, blob, counts = _build_backup()
    _audit(sess, "backup_download", "backup", None, {"size_kb": len(blob) // 1024, "rows": sum(counts.values())})
    return Response(blob, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

def run_auto_backup(force=False):
    """Email a backup to every active admin once every AUTO_BACKUP_DAYS days."""
    if (AUTO_BACKUP_DAYS <= 0 and not force) or not _email_configured():
        return False
    conn = get_conn(); cur = conn.cursor()
    last = _setting_get(cur, "last_auto_backup")
    if not force and last:
        try:
            if datetime.now(timezone.utc) - datetime.fromisoformat(last) < timedelta(days=AUTO_BACKUP_DAYS):
                cur.close(); conn.close(); return False
        except ValueError:
            pass
    # Claim this run first, so two server instances don't both send
    _setting_set(cur, "last_auto_backup", datetime.now(timezone.utc).isoformat()); conn.commit()
    cur.execute("SELECT email FROM users WHERE role = 'admin' AND active AND email IS NOT NULL;")
    admins = [r[0] for r in cur.fetchall()]
    cur.close(); conn.close()
    name, blob, counts = _build_backup()
    total = sum(counts.values())
    lines = [f"מצורף גיבוי אוטומטי של כל נתוני האתר ({len(blob) // 1024} KB, {total} רשומות).",
             "כדאי לשמור את הקובץ במקום בטוח (למשל ב-Google Drive). אין צורך לפתוח אותו.",
             "בקובץ אין סיסמאות גלויות: הסיסמאות שמורות בו בצורה מוצפנת בלבד."]
    attach = [(name, blob)]
    if len(blob) > _BACKUP_EMAIL_MAX:
        lines = ["הגיבוי השבועי גדול מדי לשליחה במייל.", "אפשר להוריד אותו מפאנל הניהול: צוות ומשתמשים ← גיבוי."]
        attach = None
    for to in admins:
        _send_order_email(to, f"💾 גיבוי שבועי – Bake & Party", lines, SITE_URL.rstrip("/") + "/admin.html",
                          button="לפאנל הניהול", attachments=attach)
    return True

async def _backup_loop():
    import asyncio
    await asyncio.sleep(120)
    while True:
        try:
            await asyncio.get_event_loop().run_in_executor(None, run_auto_backup)
        except Exception as e:
            print(f"[BACKUP] error: {e}")
        await asyncio.sleep(3600)


# ============================================================ Catalog check (🩺 בדיקת קטלוג)
# Every morning (and on demand) goes over the site and the last Wolt menu read, and lists what looks wrong:
# duplicates and look-alikes, weights and units, prices, photos, categories, barcodes, site vs Wolt.
# The checks themselves are in catalog_audit.py. Nothing is changed: it only reports.
import catalog_audit

CATALOG_CHECK_DEFAULTS = {"audit_enabled": "1", "audit_hour": "7"}
_catalog_job = {"state": "idle"}                # idle | running | error (the report itself is in the database)

def _catalog_settings(cur):
    return {k: (_setting_get(cur, k) if _setting_get(cur, k) is not None else v) for k, v in CATALOG_CHECK_DEFAULTS.items()}

def _catalog_image_exists(url):
    """False only for a photo of ours (/images/...) whose file is gone."""
    u = str(url or "").split("?")[0]
    if not u.startswith("/images/"):
        return True
    return os.path.exists(os.path.join(IMAGES_DIR, os.path.basename(u)))

def _catalog_load(cur):
    cur.execute("""SELECT p.id, p.name, p.price, p.cost_price, p.stock_quantity, COALESCE(p.hidden, FALSE), p.pending_by,
                          p.created_at, p.barcode, p.weight_grams, p.units_per_package, p.size_unit, p.image_url,
                          (p.category_id IS NOT NULL OR EXISTS (SELECT 1 FROM product_categories pc WHERE pc.product_id = p.id)),
                          COALESCE(p.is_on_sale, FALSE), p.sale_price
                   FROM Products p ORDER BY p.id;""")
    now = datetime.now()
    out = []
    for r in cur.fetchall():
        out.append({"id": r[0], "name": r[1], "price": float(r[2]) if r[2] is not None else None,
                    "cost": float(r[3]) if r[3] is not None else None, "stock": r[4], "hidden": r[5], "pending_by": r[6],
                    "pending_days": (now - r[7]).days if r[6] and r[7] else None, "barcode": r[8], "weight": r[9],
                    "units": r[10], "size_unit": r[11] or "g", "image": r[12], "has_category": r[13],
                    "on_sale": r[14], "sale_price": float(r[15]) if r[15] is not None else None})
    return out

def _catalog_refresh_wolt_menu():
    """Reads the menu from Wolt again before the morning check, when the last read is old and Wolt allows it.
    Returns a note for the report when the Wolt part is old or missing."""
    j = _wolt_menu()
    conn = get_conn(); cur = conn.cursor()
    try:
        cur.execute("SELECT venue_id FROM wolt_connection WHERE status = 'active' ORDER BY id LIMIT 1;")
        r = cur.fetchone()
        if not r:
            return None
        if j.get("state") == "running":
            return None
        if j.get("state") == "ready" and time_module.time() - (j.get("at") or 0) < 6 * 3600:
            return None
        last = _wolt_menu_requested(cur)
        if time_module.time() - last < WOLT_MENU_WINDOW:
            return None
        _setting_set(cur, "wolt_menu_requested_at", str(time_module.time())); conn.commit()
        venue = r[0]
    finally:
        cur.close(); conn.close()
    previous = dict(j, requested_before=last) if j.get("state") == "ready" else {"requested_before": last}
    j.clear(); j.update({"state": "running", "at": time_module.time()})
    _wolt_menu_job_run(venue, None, previous)          # waits (up to a few minutes) for Wolt
    if _wolt_menu().get("state") != "ready":
        return "לא הצלחנו לקרוא את התפריט מוולט: " + str(_wolt_menu().get("error") or "")[:150]
    return None

def run_catalog_audit(trigger="manual", refresh_wolt=True, notify=False):
    """Runs every check and saves the report. notify: push + email to the admins when there is something new."""
    wolt_note = None
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM wolt_connection WHERE status = 'active' LIMIT 1;")
    connected = cur.fetchone() is not None
    cur.close(); conn.close()
    if not connected:
        wolt_note = "החנות לא מחוברת לוולט, ולכן נבדק רק האתר."
    elif refresh_wolt:
        try:
            wolt_note = _catalog_refresh_wolt_menu()
        except Exception as e:
            wolt_note = f"קריאת התפריט מוולט נכשלה: {str(e)[:150]}"
    j = _wolt_menu()
    wolt_items = j.get("wolt_items") if connected and j.get("state") == "ready" and j.get("wolt_items") else None
    menu_at = j.get("at") if wolt_items is not None else None
    if connected and wolt_items is None and not wolt_note:
        wolt_note = "עוד אין קריאה של התפריט מוולט, ולכן נבדק רק האתר. אפשר ללחוץ \"לבדוק עכשיו\" שוב בעוד רבע שעה."
    elif menu_at and time_module.time() - menu_at > 36 * 3600 and not wolt_note:
        wolt_note = f"החלק של וולט לפי קריאת התפריט מלפני {int((time_module.time() - menu_at) // 86400) or 1} ימים."
    conn = get_conn(); cur = conn.cursor()
    products = _catalog_load(cur)
    in_flight = set()
    if menu_at:
        cur.execute("""SELECT product_id FROM wolt_sync_queue
                       UNION SELECT product_id FROM wolt_sync_sent WHERE sent_at > to_timestamp(%s);""", (menu_at,))
        in_flight = {r[0] for r in cur.fetchall()}
    issues = catalog_audit.run_audit(products, wolt_items, _catalog_image_exists, invoice_ai.wolt_price_from_site, in_flight)
    cur.execute("SELECT key FROM catalog_audit_ignored;")
    ignored = {r[0] for r in cur.fetchall()}
    cur.execute("SELECT issues FROM catalog_audit_runs ORDER BY id DESC LIMIT 1;")
    prev = cur.fetchone()
    prev_keys = {i["key"] for i in json.loads(prev[0])} if prev else None
    open_issues = [i for i in issues if i["key"] not in ignored]
    new_keys = [i["key"] for i in open_issues if prev_keys is not None and i["key"] not in prev_keys]
    summary = catalog_audit.summarize(open_issues)
    summary.update({"products": len(products), "wolt_items": len(wolt_items) if wolt_items is not None else None,
                    "wolt_read_at": datetime.fromtimestamp(menu_at, timezone.utc).isoformat() if menu_at else None,
                    "wolt_note": wolt_note, "new": len(new_keys), "ignored": len(issues) - len(open_issues), "trigger": trigger})
    cur.execute("INSERT INTO catalog_audit_runs (summary, issues, new_keys) VALUES (%s, %s, %s) RETURNING id;",
                (json.dumps(summary, ensure_ascii=False), json.dumps(issues, ensure_ascii=False), json.dumps(new_keys)))
    run_id = cur.fetchone()[0]
    cur.execute("DELETE FROM catalog_audit_runs WHERE id NOT IN (SELECT id FROM catalog_audit_runs ORDER BY id DESC LIMIT 30);")
    conn.commit(); cur.close(); conn.close()
    if notify and (new_keys or prev_keys is None) and summary["total"]:
        _catalog_notify(run_id, summary)
    return summary

def _catalog_notify(run_id, summary):
    lv = summary["by_level"]
    body = f"{lv['fault']} תקלות, {lv['check']} לבדוק" + (f" ({summary['new']} חדשים מהבדיקה הקודמת)" if summary.get("new") else "")
    try:
        push_to_admins("🩺 בדיקת הקטלוג של הבוקר", body, "/admin.html#audit")
    except Exception as e:
        print(f"[AUDIT] push failed: {e}")
    if not _email_configured():
        return
    try:
        name, blob = _catalog_excel(run_id)
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT email FROM users WHERE role = 'admin' AND active AND email IS NOT NULL;")
        admins = [r[0] for r in cur.fetchall()]; cur.close(); conn.close()
        names = {c: catalog_audit.CHECKS[c][1] for c in catalog_audit.CHECKS}
        lines = [f"בדיקת הקטלוג של הבוקר מצאה {body}.", ""]
        lines += [f"• {names[c]}: {n}" for c, n in sorted(summary["by_check"].items(), key=lambda x: list(catalog_audit.CHECKS).index(x[0]))]
        if summary.get("wolt_note"):
            lines += ["", summary["wolt_note"]]
        lines += ["", "הפירוט המלא בקובץ המצורף ובפאנל הניהול (לשונית 🩺 בדיקת קטלוג)."]
        for to in admins:
            _send_order_email(to, f"🩺 בדיקת קטלוג: {body}", lines, SITE_URL.rstrip("/") + "/admin.html#audit",
                              button="לבדיקה בפאנל", attachments=[(name, blob)])
    except Exception as e:
        print(f"[AUDIT] email failed: {e}")

def run_catalog_audit_daily(now=None):
    """Once a day at the chosen hour (Israel time). Claims the day first, so two servers don't both run."""
    now = now or datetime.now(ISRAEL_TZ)
    conn = get_conn(); cur = conn.cursor()
    try:
        st = _catalog_settings(cur)
        if st["audit_enabled"] != "1" or now.hour < int(st["audit_hour"] or 7):
            return False
        if _setting_get(cur, "audit_last_day") == now.date().isoformat():
            return False
        _setting_set(cur, "audit_last_day", now.date().isoformat()); conn.commit()
    finally:
        cur.close(); conn.close()
    _catalog_job.update({"state": "running", "started": time_module.time()})
    try:
        run_catalog_audit("daily", refresh_wolt=True, notify=True)
        _catalog_job.update({"state": "idle"})
    except Exception as e:
        _catalog_job.update({"state": "error", "error": str(e)[:300]})
        raise
    return True

async def _catalog_audit_loop():
    import asyncio
    await asyncio.sleep(240)
    while True:
        try:
            await asyncio.get_event_loop().run_in_executor(None, run_catalog_audit_daily)
        except Exception as e:
            print(f"[AUDIT] daily check error: {e}")
        await asyncio.sleep(600)

@app.on_event("startup")
async def _start_catalog_audit():
    import asyncio
    asyncio.create_task(_catalog_audit_loop())

def _catalog_latest(cur):
    cur.execute("SELECT id, at, summary, issues, new_keys FROM catalog_audit_runs ORDER BY id DESC LIMIT 1;")
    return cur.fetchone()

@app.get("/api/admin/catalog-audit")
def catalog_audit_report(sess: dict = Depends(require_admin)):
    """The last report: open findings (new ones marked), the hidden ("not a problem") ones apart, and settings."""
    conn = get_conn(); cur = conn.cursor()
    r = _catalog_latest(cur)
    cur.execute("SELECT key FROM catalog_audit_ignored;")
    ignored = {x[0] for x in cur.fetchall()}
    st = _catalog_settings(cur)
    cur.close(); conn.close()
    out = {"state": _catalog_job.get("state", "idle"), "error": _catalog_job.get("error"),
           "settings": {"enabled": st["audit_enabled"] == "1", "hour": int(st["audit_hour"] or 7)},
           "checks": {c: {"level": lv, "name": n} for c, (lv, n) in catalog_audit.CHECKS.items()},
           "levels": catalog_audit.LEVEL_HE}
    if not r:
        return dict(out, report=None)
    new = set(json.loads(r[4] or "[]"))
    issues = json.loads(r[3])
    for i in issues:
        i["new"] = i["key"] in new
        i["ignored"] = i["key"] in ignored
    out["report"] = {"id": r[0], "at": r[1].isoformat(), "summary": json.loads(r[2]), "issues": issues}
    return out

@app.post("/api/admin/catalog-audit/run")
def catalog_audit_run(refresh_wolt: bool = True, sess: dict = Depends(require_admin)):
    """Runs the check now (in the background). refresh_wolt: read the menu from Wolt first when allowed."""
    if _catalog_job.get("state") == "running" and time_module.time() - _catalog_job.get("started", 0) < 900:
        return {"state": "running"}
    _catalog_job.clear(); _catalog_job.update({"state": "running", "started": time_module.time()})
    def work():
        try:
            run_catalog_audit("manual", refresh_wolt=refresh_wolt)
            _catalog_job.update({"state": "idle"})
        except Exception as e:
            print(f"[AUDIT] run failed: {e}")
            _catalog_job.update({"state": "error", "error": str(e)[:300]})
    threading.Thread(target=work, daemon=True).start()
    _audit(sess, "catalog_audit_run", "catalog", None, {"refresh_wolt": refresh_wolt})
    return {"state": "running"}

class AuditIgnoreBody(BaseModel):
    key: str
    ignored: bool = True

@app.post("/api/admin/catalog-audit/ignore")
def catalog_audit_ignore(body: AuditIgnoreBody, sess: dict = Depends(require_admin)):
    """"Not a problem": the finding stays hidden on the next runs (e.g. two look-alike products that differ)."""
    key = body.key.strip()[:300]
    if ":" not in key:
        raise HTTPException(status_code=400, detail="מזהה לא תקין")
    conn = get_conn(); cur = conn.cursor()
    if body.ignored:
        cur.execute("""INSERT INTO catalog_audit_ignored (key, by_name) VALUES (%s, %s)
                       ON CONFLICT (key) DO NOTHING;""", (key, sess.get("name")))
    else:
        cur.execute("DELETE FROM catalog_audit_ignored WHERE key = %s;", (key,))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

class AuditSettingsBody(BaseModel):
    enabled: bool
    hour: int

@app.post("/api/admin/catalog-audit/settings")
def catalog_audit_settings(body: AuditSettingsBody, sess: dict = Depends(require_admin)):
    if not 0 <= body.hour <= 23:
        raise HTTPException(status_code=400, detail="שעה לא תקינה")
    conn = get_conn(); cur = conn.cursor()
    _setting_set(cur, "audit_enabled", "1" if body.enabled else "0")
    _setting_set(cur, "audit_hour", str(body.hour))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

def _catalog_excel(run_id=None):
    """The report as Excel: a summary sheet and one sheet per level, a row per product in each finding."""
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    conn = get_conn(); cur = conn.cursor()
    if run_id:
        cur.execute("SELECT id, at, summary, issues FROM catalog_audit_runs WHERE id = %s;", (run_id,))
    else:
        cur.execute("SELECT id, at, summary, issues FROM catalog_audit_runs ORDER BY id DESC LIMIT 1;")
    r = cur.fetchone()
    cur.execute("SELECT key FROM catalog_audit_ignored;")
    ignored = {x[0] for x in cur.fetchall()}
    cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="עוד לא הייתה בדיקה")
    at = r[1].astimezone(ISRAEL_TZ) if r[1].tzinfo else r[1]
    issues = [i for i in json.loads(r[3]) if i["key"] not in ignored]
    wb = Workbook()
    ws = wb.active; ws.title = "סיכום"; ws.sheet_view.rightToLeft = True
    ws.append(["בדיקת קטלוג", at.strftime("%d/%m/%Y %H:%M")])
    ws.append([])
    ws.append(["בדיקה", "רמה", "כמה"])
    counts = catalog_audit.summarize(issues)["by_check"]
    for c, (lv, n) in catalog_audit.CHECKS.items():
        if counts.get(c):
            ws.append([n, catalog_audit.LEVEL_HE[lv], counts[c]])
    note = json.loads(r[2]).get("wolt_note")
    if note:
        ws.append([]); ws.append([note])
    fills = {"fault": PatternFill("solid", fgColor="F8D7DA"), "check": PatternFill("solid", fgColor="FFF3CD"), "info": None}
    for lv in ("fault", "check", "info"):
        rows = [i for i in issues if i["level"] == lv]
        if not rows:
            continue
        sh = wb.create_sheet(catalog_audit.LEVEL_HE[lv]); sh.sheet_view.rightToLeft = True
        sh.append(["מס'", "בדיקה", "מה נמצא", "איפה", "מוצר באתר #", "פריט בוולט", "שם", "מחיר", "פרט", "מה לעשות"])
        for n, i in enumerate(rows, 1):
            for it in i["items"]:
                sh.append([n, catalog_audit.CHECKS[i["check"]][1], i["title"], "וולט" if it.get("where") == "wolt" else "אתר",
                           it.get("pid"), it.get("wolt_id"), it.get("name"), it.get("price"), it.get("extra"), i["fix"]])
                if fills[lv] and n % 2:
                    for cell in sh[sh.max_row]:
                        cell.fill = fills[lv]
    for sheet in wb.worksheets:
        for c in sheet[1 if sheet.title != "סיכום" else 3]:
            c.font = Font(bold=True)
        for col in sheet.columns:
            sheet.column_dimensions[col[0].column_letter].width = min(55, max(8, max(len(str(c.value or "")) for c in col) + 2))
    buf = io.BytesIO(); wb.save(buf)
    return f"bake-party-catalog-check-{at.strftime('%Y-%m-%d')}.xlsx", buf.getvalue()

@app.get("/api/admin/catalog-audit/file")
def catalog_audit_file(sess: dict = Depends(require_admin)):
    from fastapi.responses import Response
    name, blob = _catalog_excel()
    return Response(blob, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


# ============================================================ Social media (daily post drafts)
import social

SOCIAL_DEFAULTS = {"social_enabled": "1", "social_hour": "9", "social_prices": "1", "social_video_days": "1,3",
                   "social_video_style": "funny", "social_video_tier": "lite", "social_recipe_character": "random",
                   "social_other_days": "reel", "social_reel_look": "random", "social_ask_first": "1"}
SOCIAL_ASK_HOURS = 2      # how long the owner has to choose today's post before one is made without her

# The topics offered in the "what goes up today" picker: key -> (label, what Claude is told, words to find products by).
# "new", "sale" and "holiday" are added by _social_topics only when they are relevant.
SOCIAL_TOPICS = {
    "birthday": ("🎂 יום הולדת", "ימי הולדת: כל מה שצריך למסיבה ולעוגה", ["הולדת", "birthday", "בלון", "נרות", "כרזת", "טופר"]),
    "baking": ("🧁 אופים בבית", "אפייה ביתית: חומרי גלם ואביזרי אפייה", ["אפייה", "קמח", "שוקולד", "תבנית", "קאפקייק", "אבקת", "מיקסר", "מטרפה"]),
    "shabbat": ("🍞 שבת ואירוח", "מתכוננים לשבת ולאירוח: אפייה, הגשה ושולחן יפה", ["חלה", "שבת", "הגשה", "אירוח", "מגש", "מעמד"]),
    "decor": ("✨ קישוט עוגות", "קישוט עוגות וקינוחים", ["קישוט", "סוכריות", "זילוף", "בצק סוכר", "צבע מאכל", "טופר", "דף סוכר", "אכיל"]),
    "kids": ("🧸 ילדים ומתנות", "ילדים: מתנות קטנות, הפתעות ויצירה", ["מתנה", "ילדים", "משחק", "סקווישי", "יצירה", "צעצוע", "הפתעה"]),
    "balloons": ("🎈 בלונים ומסיבות", "בלונים וקישוטים למסיבה", ["בלון", "בלונים", "שרשרת", "כרזת", "קונפטי", "מסיבה"]),
}

def _social_settings(cur):
    cur.execute("SELECT key, value FROM settings WHERE key LIKE 'social_%%';")
    d = dict(cur.fetchall())
    return {"enabled": d.get("social_enabled", SOCIAL_DEFAULTS["social_enabled"]) == "1",
            "hour": int(d.get("social_hour") or SOCIAL_DEFAULTS["social_hour"]),
            "allow_prices": d.get("social_prices", SOCIAL_DEFAULTS["social_prices"]) == "1",
            # Python weekdays (Mon=0 ... Sun=6) on which the daily draft is a short video (Reel)
            "video_days": [int(x) for x in (d.get("social_video_days", SOCIAL_DEFAULTS["social_video_days"]) or "").split(",") if x.strip().isdigit()],
            "video_style": d.get("social_video_style") or SOCIAL_DEFAULTS["social_video_style"],   # funny / elegant / recipe
            # who tells the recipe in talking recipe videos: random / man / woman / kid
            "recipe_character": d.get("social_recipe_character") or SOCIAL_DEFAULTS["social_recipe_character"],
            "dad_photos": _social_dad_photos(cur),
            # what the draft is on the days that aren't video days: reel (made in code, free) / image
            "other_days": d.get("social_other_days") or SOCIAL_DEFAULTS["social_other_days"],
            "reel_look": d.get("social_reel_look") or SOCIAL_DEFAULTS["social_reel_look"],         # random / one of social.REEL_LOOKS
            "ask_first": d.get("social_ask_first", SOCIAL_DEFAULTS["social_ask_first"]) == "1",
            "video_tier": d.get("social_video_tier") or SOCIAL_DEFAULTS["social_video_tier"],      # lite (cheap) / fast (better)
            "profile": d.get("social_profile") or ""}

def _social_site_facts(cur):
    """What the site knows about the store, as text for building the business profile."""
    c = _get_contact()
    lines = ["Store: Bake & Party (באתר: \"כל מה שצריך לאפייה ולמסיבה, במקום אחד\"). Family store.",
             f"Address: {c['address']}. Phone/WhatsApp: {c['phone']}.",
             f"Hours: {_setting_get(cur, 'opening_time') or '09:00'}-{_setting_get(cur, 'closing_time') or '18:00'}, closed on Saturday.",
             "How to buy: order on the website for pickup from the store; deliveries by arrangement over 200 ILS; also on Wolt.", ""]
    cur.execute("""SELECT m.id, m.name, COUNT(p.id) FROM Categories m
                   LEFT JOIN Categories s ON s.parent_id = m.id
                   LEFT JOIN Products p ON (p.category_id = m.id OR p.category_id = s.id) AND NOT p.hidden
                   WHERE m.parent_id IS NULL GROUP BY m.id, m.name, m.sort_order ORDER BY m.sort_order, m.id;""")
    mains = cur.fetchall()
    lines.append("Main categories (products):")
    for mid, name, n in mains:
        cur.execute("""SELECT p.name, p.price FROM Products p LEFT JOIN Categories s ON s.id = p.category_id
                       WHERE (p.category_id = %s OR s.parent_id = %s) AND NOT p.hidden AND p.stock_quantity > 0
                       ORDER BY random() LIMIT 6;""", (mid, mid))
        ex = "; ".join(f"{a} (₪{float(b):.2f})" for a, b in cur.fetchall())
        lines.append(f"- {name} ({n}): {ex}")
    cur.execute("SELECT COUNT(*), percentile_cont(0.5) WITHIN GROUP (ORDER BY price), MIN(price), MAX(price) FROM Products WHERE NOT hidden;")
    n, med, lo, hi = cur.fetchone()
    if n:
        lines.append(f"\n{n} products, prices ₪{float(lo):.2f}-₪{float(hi):.2f}, median ₪{float(med):.2f}.")
    try:
        cur.execute("SAVEPOINT sp_faq;")
        cur.execute("SELECT question, answer FROM faq_items WHERE published ORDER BY hit_count DESC LIMIT 8;")
        faq = cur.fetchall()
        if faq:
            lines.append("\nFAQ from the site:")
            lines += [f"Q: {q}\nA: {a}" for q, a in faq]
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT sp_faq;")
    return "\n".join(lines)

def _social_build_profile():
    conn = get_conn(); cur = conn.cursor()
    try:
        facts = _social_site_facts(cur)
    finally:
        cur.close(); conn.close()
    prof = social.build_profile(facts)
    conn = get_conn(); cur = conn.cursor()
    _setting_set(cur, "social_profile", prof); conn.commit(); cur.close(); conn.close()
    return prof

def _social_post_row(r):
    return {"id": r[0], "created_at": r[1].isoformat() if r[1] else None, "origin": r[2], "status": r[3], "topic": r[4],
            "product_ids": list(r[5] or []), "caption": r[6], "hashtags": r[7], "image_url": r[8], "note": r[9],
            "fb_link": r[10], "ig_link": r[11], "error": r[12], "decided_at": r[13].isoformat() if r[13] else None,
            "channel_status": r[21], "decided_by": r[14], "media": r[15], "video_url": r[16], "video_status": r[17], "video_error": r[18],
            "frame_url": r[19], "story": (json.loads(r[20] or "{}") or {}).get("story_he") or "",
            "ai_error": (json.loads(r[20] or "{}") or {}).get("ai_error"),
            "video_style": (json.loads(r[20] or "{}") or {}).get("video_style"),
            "look": ((json.loads(r[20] or "{}") or {}).get("reel") or {}).get("look"),
            "character": (json.loads(r[20] or "{}") or {}).get("character"),
            "lines": [c.get("say", "") for c in ((json.loads(r[20] or "{}") or {}).get("clips") or [])]}

_SOCIAL_SELECT = """SELECT id, created_at, origin, status, topic, product_ids, caption, hashtags, image_url, note,
                           fb_link, ig_link, error, decided_at, decided_by, media, video_url, video_status, video_error,
                           video_frame_url, design, channel_status
                    FROM social_posts"""

_AI_KEEP = (" The attached photos show the store's real products: use them exactly as they are (same shape, colours, "
            "print and packaging), as the heroes of the picture. High-end commercial product photography, inviting and "
            "festive, soft natural light, shallow depth of field. No text, no letters, no logos, no people.")
_AI_VIDEO_CAP = int(os.environ.get("SOCIAL_VIDEO_DAILY_CAP", "3"))   # Google charges per video: a safety limit per day

def _social_product_paths(product_ids):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, image_url FROM Products WHERE id = ANY(%s);", (list(product_ids),))
    imgs = dict(cur.fetchall()); cur.close(); conn.close()
    return [p for p in (os.path.join(IMAGES_DIR, os.path.basename(imgs[i])) for i in product_ids if imgs.get(i))
            if os.path.isfile(p)]

def _social_dad_photos(cur=None):
    """The photos of the owner's father, uploaded once in the panel: he is the man in "dad" recipe videos."""
    own = cur is None
    if own:
        conn = get_conn(); cur = conn.cursor()
    try:
        urls = json.loads(_setting_get(cur, "social_dad_photos") or "[]")
    except ValueError:
        urls = []
    finally:
        if own:
            cur.close(); conn.close()
    return [u for u in urls if isinstance(u, str) and os.path.isfile(os.path.join(IMAGES_DIR, os.path.basename(u)))]

def _social_person_paths(design):
    if design.get("character") != "dad":
        return None
    paths = [os.path.join(IMAGES_DIR, os.path.basename(u)) for u in _social_dad_photos()]
    if not paths:
        raise social.SocialError("עוד לא הועלתה תמונה של אבא (בהגדרות של הרשתות)")
    return paths

def _social_frame_prompt(design, style):
    if style == "recipe":
        return social.recipe_frame_prompt(design)
    if style == "funny":
        return ((design.get("video_scene") or "The products as cute 3D cartoon characters with big googly eyes on a bright, colourful party set.")
                + " Vertical 9:16, products in the centre, keeping their real shape, colours and packaging so they are recognisable."
                " Bright, playful, high-quality 3D animation look. No text, no letters, no real people.")
    return (design.get("video_scene") or design.get("scene") or "A festive party table with these products.") + " Vertical 9:16 composition with the products in the centre." + _AI_KEEP

def _social_make_frame(product_ids, design):
    """The video's first frame (one AI picture, cents). Shown to the owner before the paid video is made."""
    jpg = social.ai_scene(_social_product_paths(product_ids), _social_frame_prompt(design, design.get("video_style") or "funny"), "9:16",
                          person_paths=_social_person_paths(design))
    name = f"social-{uuid.uuid4().hex}-frame.jpg"
    with open(os.path.join(IMAGES_DIR, name), "wb") as f:
        f.write(jpg)
    return f"/images/{name}"

def _social_set_preview(post_id, product_ids, design):
    """Makes the post a video draft in 'preview': first frame + story, no video paid for yet."""
    if not social.gemini_key():
        raise social.SocialError("לסרטונים צריך מפתח של Google AI (GEMINI_API_KEY ב-Railway)")
    frame = _social_make_frame(product_ids, design)
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""UPDATE social_posts SET media = 'video', video_status = 'preview', video_frame_url = %s, video_url = NULL, video_error = NULL
                   WHERE id = %s AND status IN ('draft', 'failed') AND video_status IS DISTINCT FROM 'rendering';""", (frame, post_id))
    conn.commit(); cur.close(); conn.close()

def _social_video_job(post_id, product_ids, design, frame_url=None):
    """Runs in a background thread (Google takes a few minutes): first frame -> Gemini Omni Flash clip -> our logo and end card."""
    try:
        conn = get_conn(); cur = conn.cursor()
        st = _social_settings(cur); cur.close(); conn.close()
        style = design.get("video_style") or st["video_style"]
        fpath = os.path.join(IMAGES_DIR, os.path.basename(frame_url)) if frame_url else None
        if fpath and os.path.isfile(fpath):
            with open(fpath, "rb") as f:
                scene = f.read()
        else:
            scene = social.ai_scene(_social_product_paths(product_ids), _social_frame_prompt(design, style), "9:16",
                                    person_paths=_social_person_paths(design))
        if style == "recipe":
            # A talking recipe: one 8-second clip per spoken line, then joined, with Hebrew subtitles.
            lines = design.get("clips") or []
            if not lines:
                raise social.SocialError("לסרטון הזה לא נכתב תסריט. צרו טיוטה חדשה.")
            # Every clip starts from the approved first frame (not from the end of the clip before): chaining
            # frames slowly changed the person's face. Jump cuts between lines are normal in Reels.
            clips, frame = [], scene
            for i, c in enumerate(lines):
                part = social.ai_video(frame, social.recipe_clip_prompt(design, c, i, len(lines)), tier=st["video_tier"],
                                       style="recipe_dad" if design.get("character") == "dad" else "recipe")
                clips.append(part)
            clip = social.join_clips(clips, [c.get("say", "") for c in lines])
        else:
            clip = social.ai_video(scene, (design.get("motion") or "Slow cinematic push-in, gentle sparkles in the air.")
                                   + " No on-screen text, no spoken words.", tier=st["video_tier"], style=style)
        name = f"social-{uuid.uuid4().hex}.mp4"
        social.finish_video(clip, os.path.join(IMAGES_DIR, name), os.path.join(STATIC_DIR_ROOT, "logo-web.jpg"),
                            design.get("theme") or "pink", design.get("headline") or "")
        url, status, err = f"/images/{name}", "ready", None
    except Exception as e:
        print(f"[SOCIAL] video for post {post_id} failed: {e}")
        url, status, err = None, "failed", (str(e) if isinstance(e, social.SocialError) else "יצירת הסרטון נכשלה")[:300]
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""UPDATE social_posts SET video_url = COALESCE(%s, video_url), video_status = %s, video_error = %s
                   WHERE id = %s AND video_status = 'rendering' RETURNING status;""", (url, status, err, post_id))
    r = cur.fetchone()
    if status == "ready":       # count it towards today's limit only once it was really made (and charged)
        day_key = _social_video_day_key()
        cur.execute("""INSERT INTO settings (key, value) VALUES (%s, '1')
                       ON CONFLICT (key) DO UPDATE SET value = (COALESCE(NULLIF(settings.value, ''), '0')::int + 1)::text;""", (day_key,))
        cur.execute("DELETE FROM settings WHERE (key LIKE 'social\\_vids\\_made\\_%%' AND key < %s) OR key LIKE 'social\\_videos\\_%%';", (day_key,))
    conn.commit(); cur.close(); conn.close()
    if r and r[0] == "draft":
        if status == "ready":
            push_to_admins("🎬 הסרטון של הפוסט מוכן", "אפשר לצפות ולאשר", "/admin.html#social")
        else:
            push_to_admins("🎬 הסרטון לא הצליח", (err or "")[:120], "/admin.html#social")

_reel_lock = threading.Lock()      # one film at a time, so the site stays quick for customers

def _social_reel_job(post_id, reel):
    """Runs in a background thread: makes the product Reel in a separate low-priority process (no paid service)."""
    import shutil, subprocess, sys, tempfile
    url, status, err = None, "failed", None
    try:
        conn = get_conn(); cur = conn.cursor()
        ids = [p["id"] for p in reel["products"]]
        cur.execute("SELECT id, image_url FROM Products WHERE id = ANY(%s);", (ids,))
        imgs = {i: os.path.join(IMAGES_DIR, os.path.basename(u)) for i, u in cur.fetchall() if u}
        cur.close(); conn.close()
        products = [{**p, "photo": imgs[p["id"]]} for p in reel["products"] if os.path.isfile(imgs.get(p["id"], ""))]
        if len(products) < 2:
            raise social.SocialError("למוצרים של הסרטון אין תמונות")
        name = f"social-{uuid.uuid4().hex}.mp4"
        with _reel_lock, tempfile.TemporaryDirectory() as td:
            conn = get_conn(); cur = conn.cursor()      # replaced or skipped while it waited its turn: nothing to make
            cur.execute("SELECT status FROM social_posts WHERE id = %s;", (post_id,))
            now_is = cur.fetchone(); cur.close(); conn.close()
            if not now_is or now_is[0] not in ("draft", "failed"):
                raise social.SocialError("הפוסט הוחלף")
            spec, out = os.path.join(td, "spec.json"), os.path.join(td, "reel.mp4")
            with open(spec, "w", encoding="utf-8") as f:
                json.dump({**reel, "products": products}, f, ensure_ascii=False)
            r = subprocess.run([sys.executable, os.path.join(STATIC_DIR_ROOT, "product_reel.py"), spec, out,
                                os.path.join(STATIC_DIR_ROOT, "logo-web.jpg")], capture_output=True, text=True, timeout=1500)
            if r.returncode != 0 or not os.path.isfile(out):
                print(f"[SOCIAL] reel for post {post_id}: {(r.stderr or r.stdout)[-800:]}")
                raise social.SocialError("יצירת הסרטון נכשלה. אפשר לנסות שוב.")
            shutil.copyfile(out, os.path.join(IMAGES_DIR, name))
        url, status = f"/images/{name}", "ready"
    except Exception as e:
        print(f"[SOCIAL] reel for post {post_id} failed: {e}")
        err = (str(e) if isinstance(e, social.SocialError) else "יצירת הסרטון נכשלה. אפשר לנסות שוב.")[:300]
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""UPDATE social_posts SET video_url = COALESCE(%s, video_url), video_status = %s, video_error = %s
                   WHERE id = %s AND video_status = 'rendering' RETURNING status;""", (url, status, err, post_id))
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if r and r[0] == "draft":
        push_to_admins(*(("🎬 הסרטון של היום מוכן", "אפשר לצפות ולאשר") if status == "ready" else ("🎬 הסרטון לא הצליח", err[:120])), "/admin.html#social")

def _social_start_reel(post_id, look=None):
    """Starts making a draft's product Reel, optionally in another look. False when one is already being made."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT design, product_ids FROM social_posts WHERE id = %s;", (post_id,))
    r = cur.fetchone(); design = json.loads((r and r[0]) or "{}") or {}; reel = design.get("reel")
    if not reel:
        cur.close(); conn.close()
        raise social.SocialError("לפוסט הזה אין סרטון מוצרים. צרו טיוטה חדשה.")
    if look in social.REEL_LOOKS:
        reel["look"] = look
    cur.execute("""UPDATE social_posts SET media = 'video', video_status = 'rendering', video_error = NULL, video_url = NULL,
                       video_started_at = NOW(), design = %s
                   WHERE id = %s AND status IN ('draft', 'failed') AND video_status IS DISTINCT FROM 'rendering' RETURNING id;""",
                (json.dumps(design, ensure_ascii=False), post_id))
    ok = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if ok:
        threading.Thread(target=_social_reel_job, args=(post_id, reel), daemon=True).start()
    return bool(ok)

def _social_video_day_key():
    return "social_vids_made_" + datetime.now(ISRAEL_TZ).date().isoformat()

def _social_start_video(post_id, product_ids, design):
    """Starts making the AI video for a draft. Raises social.SocialError if it can't."""
    if not social.gemini_key():
        raise social.SocialError("לסרטונים צריך מפתח של Google AI (GEMINI_API_KEY ב-Railway)")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT video_status, video_frame_url FROM social_posts WHERE id = %s AND status IN ('draft', 'failed');", (post_id,))
    r = cur.fetchone()
    frame_url = r[1] if r else None
    if not r or r[0] == "rendering":
        cur.close(); conn.close()
        return
    # Only videos that were really made count (failed attempts aren't charged by Google), plus ones in progress
    cur.execute("SELECT value FROM settings WHERE key = %s;", (_social_video_day_key(),))
    r = cur.fetchone()
    cur.execute("SELECT COUNT(*) FROM social_posts WHERE video_status = 'rendering' AND COALESCE(design, '') NOT LIKE '%\"video_style\": \"reel\"%';")
    if (int(r[0] or 0) if r else 0) + cur.fetchone()[0] >= _AI_VIDEO_CAP:
        cur.close(); conn.close()
        raise social.SocialError(f"הגעתם למגבלה של {_AI_VIDEO_CAP} סרטונים ביום (כל סרטון עולה כסף בגוגל). אפשר שוב מחר.")
    cur.execute("""UPDATE social_posts SET media = 'video', video_status = 'rendering', video_error = NULL, video_url = NULL,
                       video_started_at = NOW()
                   WHERE id = %s AND status IN ('draft', 'failed') AND video_status IS DISTINCT FROM 'rendering' RETURNING id;""", (post_id,))
    ok = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    if ok:
        threading.Thread(target=_social_video_job, args=(post_id, list(product_ids), design, frame_url), daemon=True).start()

def _social_still(paths, design):
    """The post picture: an AI-styled scene of our products when a Google AI key is set, else our own design.
    Returns (jpeg, why_not_ai): why_not_ai says why the simple design was used, so the admin sees it."""
    logo = os.path.join(STATIC_DIR_ROOT, "logo-web.jpg")
    why = None
    if not social.gemini_key():
        why = "אין מפתח של גוגל AI (GEMINI_API_KEY ב-Railway), אז נוצרה התמונה הפשוטה"
    elif not design.get("scene"):
        why = "לפוסט הזה לא נכתב תיאור סצנה לתמונת AI, אז נוצרה התמונה הפשוטה"
    else:
        try:
            return social.brand_still(social.ai_scene(paths, design["scene"] + _AI_KEEP, "4:5"), logo), None
        except Exception as e:
            print(f"[SOCIAL] AI image failed, using our own design: {e}")
            why = f"התמונה המעוצבת של גוגל AI לא נוצרה, אז נוצרה התמונה הפשוטה. הסיבה: {str(e)[:300]}"
    return social.compose_image(paths, logo, **design), why

AI_NOTE = "🤖 הסרטון נוצר בעזרת AI"

def _social_pick_format():
    """A script format for the next talking recipe video that wasn't used in the last few ones."""
    import random
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""SELECT design FROM social_posts WHERE design LIKE '%%"video_style": "recipe"%%'
                   ORDER BY created_at DESC LIMIT 6;""")
    recent = set()
    for (d,) in cur.fetchall():
        try:
            recent.add((json.loads(d or "{}") or {}).get("format"))
        except ValueError:
            pass
    cur.close(); conn.close()
    fresh = [f for f in social.RECIPE_FORMATS if f not in recent]
    return random.choice(fresh or list(social.RECIPE_FORMATS))

def _social_catalog():
    """Every product in stock, so a recipe uses only what the store sells (📷 = has a photo, can be shown in the video)."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""SELECT p.id, p.name, COALESCE(c.name, ''), p.price, p.image_url FROM Products p
                   LEFT JOIN Categories c ON c.id = p.category_id
                   WHERE NOT p.hidden AND p.stock_quantity > 0 ORDER BY c.name, p.name LIMIT 2500;""")
    rows = cur.fetchall(); cur.close(); conn.close()
    return [{"id": r[0], "name": r[1], "category": r[2], "price": float(r[3] or 0),
             "photo": bool(r[4]) and r[4].startswith("/images/") and os.path.isfile(os.path.join(IMAGES_DIR, os.path.basename(r[4])))}
            for r in rows]

_HOLIDAY_WORDS = {"חנוכה": ["חנוכה", "סופגני", "נרות"], "ט״ו בשבט": ["פירות", "מיובש", "אגוז", "תמר", "שקד"], "פורים": ["פורים", "תחפוש", "משלוח מנות", "אוזני"],
                  "פסח": ["לפסח", "קוקוס", "שקדים"], "שביעי של פסח": ["לפסח"], "יום העצמאות": ["עצמאות", "דגל", "כחול"],
                  "שבועות": ["שבועות", "גבינה", "ביסקוויט"], "ט״ו באב": ["לבבות", "אהבה", "לב "], "ראש השנה": ["דבש", "ראש השנה", "רימון"],
                  "סוכות": ["סוכה", "סוכות", "שרשרת"]}

def _social_topics(cur):
    """The topics offered today: [{key, label}], the timely ones first."""
    out = []
    cur.execute("""SELECT COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '14 days'), COUNT(*) FILTER (WHERE is_on_sale)
                   FROM Products WHERE NOT hidden AND stock_quantity > 0 AND category_id IS NOT NULL AND image_url LIKE '/images/%%';""")
    new, sale = cur.fetchone()
    if new >= 3:
        out.append({"key": "new", "label": "🆕 חדש בחנות"})
    if sale >= 3:
        out.append({"key": "sale", "label": "🏷️ מבצעים"})
    for n, _days in social.upcoming_holidays(datetime.now(ISRAEL_TZ).date(), 30)[:2]:
        out.append({"key": "holiday:" + n, "label": "🗓️ " + n})
    return out + [{"key": k, "label": v[0]} for k, v in SOCIAL_TOPICS.items()]

def _social_topic(key):
    """A topic from the picker -> (what Claude is told, words to find products by, SQL condition)."""
    if key == "new":
        return "מוצרים חדשים שהגיעו עכשיו לחנות", [], "p.created_at > NOW() - INTERVAL '30 days'"
    if key == "sale":
        return "מוצרים שנמצאים עכשיו במבצע", [], "p.is_on_sale"
    if (key or "").startswith("holiday:"):
        name = key[8:]
        if name in {h[1] for h in social.HOLIDAYS}:
            return f"מתכוננים ל{name}", _HOLIDAY_WORDS.get(name.split(" (")[0], [name.split(" (")[0]]), None
    if key in SOCIAL_TOPICS:
        return SOCIAL_TOPICS[key][1], SOCIAL_TOPICS[key][2], None
    return None, [], None

_NOTE_STOP = {"משהו", "פוסט", "סרטון", "תמונה", "בלי", "עם", "על", "של", "את", "לא", "כן", "יותר", "פחות", "קצר", "מחיר", "מחירים", "היום", "מחר",
              "רק", "גם", "או", "זה", "יש", "אני", "רוצה", "שיהיה", "מוצרים", "מוצר", "חנות", "בחנות"}

def _note_words(note):
    """The words of the owner's own idea that may name products, also without a leading ל/ה/ב/ו/מ/ש."""
    out = []
    for w in re.findall(r"[\w״\"']{3,}", note or ""):
        if w in _NOTE_STOP:
            continue
        out.append(w)
        if len(w) > 4 and w[0] in "להבומש":
            out.append(w[1:])
    return out[:14]

def _social_topic_products(cur, words, cond, used):
    """Products that fit the topic (found by name, category and search words), those not posted lately first."""
    if not words and not cond:
        return []
    where, args = cond, []
    if not cond:
        where = "(p.name || ' ' || COALESCE(c.name, '') || ' ' || COALESCE(p.search_terms, '')) ILIKE ANY(%s)"
        args = [["%" + w.replace("%", "").replace("_", "") + "%" for w in words]]
    cur.execute(f"""SELECT p.id, p.name, COALESCE(c.name, ''), p.price, p.image_url, p.category_id FROM Products p
                    LEFT JOIN Categories c ON c.id = p.category_id
                    WHERE NOT p.hidden AND p.stock_quantity > 0 AND p.category_id IS NOT NULL AND p.image_url LIKE '/images/%%' AND {where}
                    ORDER BY (p.id = ANY(%s)), random() LIMIT 300;""", (*args, list(used) or [0]))
    # Up to 5 of a category, so one big category doesn't fill the whole list
    out, per = [], {}
    for r in cur.fetchall():
        if per.get(r[5], 0) < 5 and os.path.isfile(os.path.join(IMAGES_DIR, os.path.basename(r[4]))):
            per[r[5]] = per.get(r[5], 0) + 1; out.append(r)
        if len(out) == 32:
            break
    return out

def _social_mark_today(cur):
    """Today's post was already taken care of: the automatic draft doesn't come on top of it."""
    _setting_set(cur, "social_last_auto", datetime.now(ISRAEL_TZ).date().isoformat())

def _social_pick_look(look, st):
    """The Reel's look: the one asked for, else the one in the settings, else one not used in the last Reel."""
    for l in (look, st["reel_look"]):
        if l in social.REEL_LOOKS:
            return l
    import random
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""SELECT design FROM social_posts WHERE design LIKE '%%"video_style": "reel"%%' ORDER BY created_at DESC LIMIT 1;""")
    r = cur.fetchone(); cur.close(); conn.close()
    last = ((json.loads(r[0]) or {}).get("reel") or {}).get("look") if r else None
    return random.choice([l for l in social.REEL_LOOKS if l != last])

def social_generate(origin="manual", note=None, replace_id=None, media=None, style=None, character=None, topic=None, look=None):
    """Creates a new draft: picks products, Claude writes the text, builds the image. Older drafts are
    marked 'replaced'. media: image / video (a paid Google video) / reel (a product Reel made in code, free) / None = by the day.
    topic: a key from _social_topics. Returns the new post (dict). Raises social.SocialError with a Hebrew message."""
    conn = get_conn(); cur = conn.cursor()
    try:
        st = _social_settings(cur)
        cur.execute("""SELECT topic, caption, product_ids FROM social_posts
                       WHERE status IN ('published', 'partial', 'draft', 'skipped', 'replaced')
                       ORDER BY created_at DESC LIMIT 25;""")
        hist = cur.fetchall()
        recent_topics = [h[0] or h[1][:60] for h in hist[:15]]
        cur.execute("""SELECT unnest(product_ids) FROM social_posts
                       WHERE status IN ('published', 'partial', 'draft') AND created_at > NOW() - INTERVAL '60 days';""")
        used = {r[0] for r in cur.fetchall()}
        # A few random products per category; then the first one per category whose photo file really exists
        cur.execute("""SELECT id, name, cat, price, image_url, category_id FROM (
                           SELECT p.id, p.name, COALESCE(c.name, '') AS cat, p.price, p.image_url, p.category_id,
                                  row_number() OVER (PARTITION BY p.category_id ORDER BY random()) AS rn
                           FROM Products p LEFT JOIN Categories c ON c.id = p.category_id
                           WHERE NOT p.hidden AND p.stock_quantity > 0 AND p.category_id IS NOT NULL
                             AND p.image_url LIKE '/images/%%' AND NOT (p.id = ANY(%s))) t
                       WHERE rn <= 4 ORDER BY random();""", (list(used) or [0],))
        cands, seen_cat = [], set()
        for r in cur.fetchall():
            if r[5] in seen_cat or not os.path.isfile(os.path.join(IMAGES_DIR, os.path.basename(r[4]))):
                continue
            seen_cat.add(r[5])
            cands.append({"id": r[0], "name": r[1], "category": r[2], "price": float(r[3]), "image": r[4]})
        topic_text, words, cond = None, [], None
        prev_design = {}
        if replace_id:
            cur.execute("SELECT design FROM social_posts WHERE id = %s;", (replace_id,))
            pr = cur.fetchone(); prev_design = json.loads((pr and pr[0]) or "{}") or {}
            topic = topic or prev_design.get("topic_key")
        topic_text, words, cond = _social_topic(topic)
        fit = _social_topic_products(cur, words or _note_words(note), cond, used)
        if fit:           # products of the topic first; a few random others only when there aren't enough
            picked = [{"id": r[0], "name": r[1], "category": r[2], "price": float(r[3]), "image": r[4]} for r in fit]
            ids = {c["id"] for c in picked}
            cands = picked + [c for c in cands if c["id"] not in ids][:max(0, 12 - len(picked))]
        elif cond:
            raise social.SocialError("אין כרגע מוצרים עם תמונה שמתאימים לנושא הזה. בחרו נושא אחר.")
        cands = cands[:32 if fit else 24]
        cur.execute("""SELECT id, created_at > NOW() - INTERVAL '30 days', is_on_sale, sale_price FROM Products WHERE id = ANY(%s);""",
                    ([c["id"] for c in cands] or [0],))
        flags = {r[0]: r[1:] for r in cur.fetchall()}
        for c in cands:
            new, sale, sale_price = flags.get(c["id"], (False, False, None))
            c["new"], c["sale"] = bool(new), bool(sale)
            if sale and sale_price:
                c["price"] = float(sale_price)
        # Photos already cleaned up on white (they have a "-wide" twin) look best in the design: those first
        cands.sort(key=lambda c: not os.path.isfile(os.path.join(IMAGES_DIR, os.path.basename(c["image"]).replace(".jpg", "-wide.jpg"))))
        prev = None
        if replace_id:
            cur.execute("SELECT caption, media, design FROM social_posts WHERE id = %s;", (replace_id,))
            pr = cur.fetchone(); prev = pr[0] if pr else None
            if pr and media is None:
                media = pr[1]
            if pr:      # a new version of a talking recipe video stays a talking recipe video, with the same person
                pd = json.loads(pr[2] or "{}") or {}
                if pd.get("video_style") == "recipe" and style is None:
                    style, character = "recipe", character or pd.get("character")
                if pd.get("video_style") == "reel" and media == "video":
                    media, look = "reel", look or (pd.get("reel") or {}).get("look")
    finally:
        cur.close(); conn.close()
    if not cands:
        raise social.SocialError("אין מוצרים במלאי עם תמונה שעוד לא פורסמו לאחרונה")
    profile = st["profile"] or _social_build_profile()
    today = datetime.now(ISRAEL_TZ).date()
    if media is None and style is None:      # by the day: a Google video on its days, on the others what the settings say
        media = "video" if today.weekday() in st["video_days"] and social.gemini_key() else st["other_days"]
    style = style if style in ("funny", "elegant", "recipe") else st["video_style"]
    if style == "recipe" and media == "image":
        style = "funny"      # a picture post: the talking recipe is only for videos
    if style == "recipe" and not media and today.weekday() not in st["video_days"]:
        style = "funny"      # the daily draft is a picture today
    if media == "reel":
        post = social.write_reel(profile, cands, recent_topics, today, st["allow_prices"], note, prev, _social_pick_look(look, st), topic_text)
    elif style == "recipe":
        import random
        ok_chars = list(social.CHARACTERS) + (["dad"] if st["dad_photos"] else [])
        character = character if character in ok_chars else st["recipe_character"]
        if character not in ok_chars:
            character = "dad" if st["dad_photos"] else random.choice(list(social.CHARACTERS))
        post = social.write_recipe(profile, cands, recent_topics, today, character, st["allow_prices"],
                                   " · ".join(x for x in (topic_text and f"הנושא: {topic_text}", note) if x) or None, prev,
                                   catalog=_social_catalog(), fmt=_social_pick_format())
        if AI_NOTE not in post["caption"]:
            post["caption"] = post["caption"] + "\n\n" + AI_NOTE
        media = "video"
    else:
        post = social.write_post(profile, cands, recent_topics, today, st["allow_prices"], note, prev, style, topic_text)
    if topic:
        post["design"]["topic_key"] = topic[:60]
    # The recipe can pick any product from the whole catalogue (not only these candidates), so look the photos up
    paths = _social_product_paths(post["product_ids"])
    if not paths:
        post["product_ids"] = [cands[0]["id"]]
        paths = _social_product_paths(post["product_ids"])
    if media == "reel":      # the free picture of our own design: the Reel is what goes up
        jpg, why = social.compose_image(paths[:3], os.path.join(STATIC_DIR_ROOT, "logo-web.jpg"), **post["design"]), None
    else:
        jpg, why = _social_still(paths, post["design"])
    post["design"]["ai_error"] = why
    name = f"social-{uuid.uuid4().hex}.jpg"
    with open(os.path.join(IMAGES_DIR, name), "wb") as f:
        f.write(jpg)
    if media is None:
        media = "video" if today.weekday() in st["video_days"] and social.gemini_key() else "image"
    conn = get_conn(); cur = conn.cursor()
    # A customer's review waits for her own approval: the daily draft doesn't push it out
    cur.execute("UPDATE social_posts SET status = 'replaced' WHERE status = 'draft' AND origin <> 'review';")
    cur.execute(f"""INSERT INTO social_posts (origin, topic, product_ids, caption, hashtags, image_url, note, design, media)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'image') RETURNING id;""",
                (origin, post["topic"][:200], post["product_ids"], post["caption"], " ".join(post["hashtags"]),
                 f"/images/{name}", (note or None), json.dumps(post["design"], ensure_ascii=False)))
    pid = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    if media == "reel":
        _social_start_reel(pid)
    if media == "video":
        try:
            _social_set_preview(pid, post["product_ids"], post["design"])
        except Exception as e:
            print(f"[SOCIAL] video preview failed ({e}); the draft stays a picture")
    conn = get_conn(); cur = conn.cursor()
    cur.execute(_SOCIAL_SELECT + " WHERE id = %s;", (pid,))
    row = _social_post_row(cur.fetchone())
    cur.close(); conn.close()
    return row

def _social_full_text(caption, hashtags):
    return caption.strip() + ("\n\n" + hashtags.strip() if hashtags and hashtags.strip() else "")

def social_publish(post_id, who):
    """Publishes an approved draft to Facebook and Instagram. Retrying a failed/partial post only redoes
    the platform that failed. The status change is atomic, so a double tap can't post twice."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT media, video_url, video_status, design FROM social_posts WHERE id = %s;", (post_id,))
    v = cur.fetchone()
    ai_people = bool(v) and (json.loads(v[3] or "{}") or {}).get("video_style") == "recipe"
    if v and v[0] == "video" and not v[1]:
        cur.close(); conn.close()
        raise HTTPException(status_code=409, detail="הסרטון עוד בהכנה" if v[2] == "rendering"
                            else "קודם צריך ליצור את הסרטון (או לפרסם כתמונה)" if v[2] == "preview"
                            else "אין סרטון מוכן. אפשר לנסות שוב או לפרסם כתמונה.")
    cur.execute("""UPDATE social_posts SET status = 'publishing', error = NULL
                   WHERE id = %s AND status IN ('draft', 'failed', 'partial')
                   RETURNING caption, hashtags, image_url, fb_post_id, ig_media_id, media, video_url;""", (post_id,))
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=409, detail="הפוסט כבר פורסם, דולג או שיש גרסה חדשה יותר")
    caption, tags, img, fb_id, ig_id, media, video_url = r
    is_video = media == "video" and bool(video_url)
    text, url = _social_full_text(caption, tags), SITE_URL + (video_url if is_video else img)
    errors, fb_link, ig_link = [], None, None
    try:
        acc = social.find_accounts()
    except social.SocialError as e:
        acc = None; errors.append(str(e))
    if acc and not fb_id:
        try:
            fb_id, fb_link = (social.publish_facebook_video if is_video else social.publish_facebook)(acc, url, text)
        except social.SocialError as e:
            errors.append("פייסבוק: " + str(e))
    if acc and not ig_id:
        try:
            ig_id, ig_link = social.publish_instagram(acc, url, text, video=is_video, ai=is_video and ai_people)
        except social.SocialError as e:
            errors.append("אינסטגרם: " + str(e))
    status = "published" if fb_id and ig_id else ("partial" if fb_id or ig_id else "failed")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""UPDATE social_posts SET status = %s, error = %s, decided_at = COALESCE(decided_at, NOW()), decided_by = %s,
                       fb_post_id = %s, fb_link = COALESCE(%s, fb_link), ig_media_id = %s, ig_link = COALESCE(%s, ig_link)
                   WHERE id = %s;""", (status, " · ".join(errors) or None, who, fb_id, fb_link, ig_id, ig_link, post_id))
    cur.execute(_SOCIAL_SELECT + " WHERE id = %s;", (post_id,))
    row = _social_post_row(cur.fetchone())
    conn.commit(); cur.close(); conn.close()
    return row

def run_social_daily(now=None):
    """Called every few minutes: at the set hour (Sun-Fri, not on holidays / closed days) makes the day's
    draft once and notifies the admins. Never publishes by itself."""
    now = now or datetime.now(ISRAEL_TZ)
    today = now.date()
    conn = get_conn(); cur = conn.cursor()
    try:
        st = _social_settings(cur)
        if not st["enabled"] or not (st["hour"] <= now.hour < 20) or social.is_rest_day(today):
            return {"skipped": "not_now"}
        cur.execute("SELECT 1 FROM special_days WHERE holiday_date = %s AND is_closed;", (today,))
        if cur.fetchone():
            return {"skipped": "closed_day"}
        # First ask the owner what goes up today; make one without her only if she didn't choose in time
        wait_until = min(st["hour"] * 60 + SOCIAL_ASK_HOURS * 60, 19 * 60 + 45)
        if st["ask_first"] and now.hour * 60 + now.minute < wait_until:
            cur.execute("SELECT 1 FROM settings WHERE key = 'social_last_auto' AND value = %s;", (today.isoformat(),))
            if cur.fetchone():
                return {"skipped": "done_today"}
            cur.execute("""INSERT INTO settings (key, value) VALUES ('social_last_ask', %s)
                           ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                           WHERE settings.value IS DISTINCT FROM EXCLUDED.value RETURNING key;""", (today.isoformat(),))
            first = cur.fetchone(); conn.commit()
            if first:
                push_to_admins("📣 מה מעלים היום?", f"בוחרים סוג פוסט ונושא. בלי בחירה, אכין טיוטה לבד ב-{wait_until // 60:02d}:{wait_until % 60:02d}",
                               "/admin.html#social")
            return {"asked": bool(first)}
        # Claim today's run atomically (safe with several workers)
        cur.execute("""INSERT INTO settings (key, value) VALUES ('social_last_auto', %s)
                       ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                       WHERE settings.value IS DISTINCT FROM EXCLUDED.value RETURNING key;""", (today.isoformat(),))
        if not cur.fetchone():
            return {"skipped": "done_today"}
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        post = social_generate("auto")
    except Exception as e:
        msg = str(e) if isinstance(e, social.SocialError) else "שגיאה לא צפויה"
        print(f"[SOCIAL] daily draft failed: {e}")
        push_to_admins("📣 לא הצלחתי להכין את הפוסט של היום", msg[:150], "/admin.html#social")
        return {"error": msg}
    if post.get("video_status") == "rendering":      # a Reel: one notice, when it's ready to watch
        return {"created": post["id"]}
    push_to_admins("📣 הפוסט של היום מחכה לאישור",
                   ("🎬 רעיון לסרטון: " + post["story"] if post.get("video_status") == "preview" and post.get("story") else post["caption"])[:120],
                   "/admin.html#social")
    return {"created": post["id"]}

async def _social_loop():
    import asyncio
    await asyncio.sleep(90)
    while True:
        for job in (run_social_daily, run_storage_watch):
            try:
                await asyncio.get_event_loop().run_in_executor(None, job)
            except Exception as e:
                print(f"[SOCIAL] {job.__name__} error: {e}")
        await asyncio.sleep(300)

class SocialSettingsBody(BaseModel):
    video_days: Optional[List[int]] = None
    enabled: Optional[bool] = None
    hour: Optional[int] = None
    allow_prices: Optional[bool] = None
    profile: Optional[str] = None
    video_style: Optional[str] = None
    video_tier: Optional[str] = None
    recipe_character: Optional[str] = None
    other_days: Optional[str] = None
    reel_look: Optional[str] = None
    ask_first: Optional[bool] = None

class SocialNoteBody(BaseModel):
    note: Optional[str] = None
    media: Optional[str] = None
    style: Optional[str] = None          # funny / elegant / recipe (talking recipe video)
    character: Optional[str] = None      # for recipe: random / man / woman / kid
    topic: Optional[str] = None          # a key from _social_topics
    look: Optional[str] = None           # for a product Reel: one of social.REEL_LOOKS

class SocialEditBody(BaseModel):
    caption: str
    hashtags: str = ""

def _social_err(e):
    raise HTTPException(status_code=502, detail=str(e))

@app.get("/api/admin/social")
def admin_social(sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    st = _social_settings(cur)
    cur.execute("""UPDATE social_posts SET video_status = 'failed', video_error = 'יצירת הסרטון נקטעה (השרת התחיל מחדש). נסו שוב.'
                   WHERE video_status = 'rendering' AND video_started_at < NOW() - INTERVAL '50 minutes';""")
    conn.commit()
    cur.execute(_SOCIAL_SELECT + " WHERE status <> 'replaced' ORDER BY created_at DESC LIMIT 40;")
    posts = [_social_post_row(r) for r in cur.fetchall()]
    topics = _social_topics(cur)
    now = datetime.now(ISRAEL_TZ)
    done_today = _setting_get(cur, "social_last_auto") == now.date().isoformat()
    cur.close(); conn.close()
    return {"settings": st, "posts": posts, "topics": topics, "done_today": done_today, "ask_hours": SOCIAL_ASK_HOURS, "meta_token": bool(social.meta_token()),
            "ai_key": bool(os.environ.get("ANTHROPIC_API_KEY")), "gemini_key": bool(social.gemini_key()),
            "video_cap": _AI_VIDEO_CAP, "whatsapp": bool(_wa_configured() and whatsapp_admin_number()),
            "today_rest": social.is_rest_day(now.date()), "upcoming": social.upcoming_holidays(now.date(), 30)}

@app.put("/api/admin/social/settings")
def admin_social_settings(body: SocialSettingsBody, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    if body.enabled is not None:
        _setting_set(cur, "social_enabled", "1" if body.enabled else "0")
    if body.hour is not None:
        _setting_set(cur, "social_hour", str(max(6, min(19, body.hour))))
    if body.allow_prices is not None:
        _setting_set(cur, "social_prices", "1" if body.allow_prices else "0")
    if body.profile is not None:
        _setting_set(cur, "social_profile", body.profile.strip()[:8000])
    if body.video_style in ("funny", "elegant", "recipe"):
        _setting_set(cur, "social_video_style", body.video_style)
    if body.recipe_character in ("random", "man", "woman", "kid", "dad"):
        _setting_set(cur, "social_recipe_character", body.recipe_character)
    if body.video_tier in ("lite", "fast"):
        _setting_set(cur, "social_video_tier", body.video_tier)
    if body.other_days in ("reel", "image"):
        _setting_set(cur, "social_other_days", body.other_days)
    if body.reel_look in ("random", *social.REEL_LOOKS):
        _setting_set(cur, "social_reel_look", body.reel_look)
    if body.ask_first is not None:
        _setting_set(cur, "social_ask_first", "1" if body.ask_first else "0")
    if body.video_days is not None:
        _setting_set(cur, "social_video_days", ",".join(str(x) for x in sorted(set(body.video_days)) if 0 <= x <= 6))
    conn.commit(); cur.close(); conn.close()
    return {"ok": True}

@app.post("/api/admin/social/dad-photo")
async def admin_social_dad_photo(file: UploadFile = File(...), sess: dict = Depends(require_admin)):
    """A photo of the owner's father for the "dad" recipe videos (up to 3; the newest replaces the oldest)."""
    data = await file.read(MAX_IMAGE_BYTES * 2 + 1)
    if len(data) > MAX_IMAGE_BYTES * 2 or not _image_kind(data):
        raise HTTPException(status_code=400, detail="צריך תמונה (עד 16MB)")
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    im.thumbnail((1600, 1600))
    name = f"dad-{uuid.uuid4().hex}.jpg"
    im.save(os.path.join(IMAGES_DIR, name), "JPEG", quality=90)
    conn = get_conn(); cur = conn.cursor()
    photos = (_social_dad_photos(cur) + [f"/images/{name}"])[-3:]
    _setting_set(cur, "social_dad_photos", json.dumps(photos))
    conn.commit(); cur.close(); conn.close()
    return {"dad_photos": photos}

@app.delete("/api/admin/social/dad-photo")
def admin_social_dad_photo_delete(url: str, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    photos = [u for u in _social_dad_photos(cur) if u != url]
    _setting_set(cur, "social_dad_photos", json.dumps(photos))
    conn.commit(); cur.close(); conn.close()
    if url.startswith("/images/dad-"):
        try:
            os.remove(os.path.join(IMAGES_DIR, os.path.basename(url)))
        except OSError:
            pass
    return {"dad_photos": photos}

@app.get("/api/admin/social/meta-check")
def admin_social_meta_check(sess: dict = Depends(require_admin)):
    try:
        a = social.find_accounts()
    except social.SocialError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "page_name": a["page_name"], "ig_username": a["ig_username"], "has_instagram": bool(a["ig_id"])}

@app.post("/api/admin/social/profile/rebuild")
def admin_social_profile_rebuild(sess: dict = Depends(require_admin)):
    try:
        return {"profile": _social_build_profile()}
    except social.SocialError as e:
        _social_err(e)

@app.post("/api/admin/social/generate")
def admin_social_generate(body: SocialNoteBody, sess: dict = Depends(require_admin)):
    try:
        post = social_generate("manual", (body.note or "").strip()[:500] or None,
                               media=body.media if body.media in ("image", "video", "reel") else None,
                               style=body.style, character=body.character, topic=body.topic, look=body.look)
        conn = get_conn(); cur = conn.cursor()
        _social_mark_today(cur); conn.commit(); cur.close(); conn.close()
        return post
    except social.SocialError as e:
        _social_err(e)
    except Exception as e:
        import traceback; traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"שגיאה לא צפויה ביצירת הטיוטה ({type(e).__name__}: {str(e)[:120]})")

@app.post("/api/admin/social/skip-today")
def admin_social_skip_today(sess: dict = Depends(require_admin)):
    """The picker's "nothing today": no automatic draft until tomorrow."""
    conn = get_conn(); cur = conn.cursor()
    _social_mark_today(cur); conn.commit(); cur.close(); conn.close()
    return {"ok": True}

class SocialReelBody(BaseModel):
    look: Optional[str] = None

@app.post("/api/admin/social/posts/{post_id}/reel")
def admin_social_reel(post_id: int, body: SocialReelBody, sess: dict = Depends(require_admin)):
    """Makes a draft's product Reel again: the same words and products, in another look (free)."""
    try:
        ok = _social_start_reel(post_id, body.look)
    except social.SocialError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not ok:
        raise HTTPException(status_code=409, detail="הסרטון עוד בהכנה, או שהפוסט כבר טופל")
    return {"ok": True}

REVIEW_TAGS = "#לקוחותמפרגנים #לקוחותמרוצים #אפייה #עוגותמעוצבות #עוגתיוםהולדת #בייקאנדפארטי #גבעתשמואל"

def _review_caption(quote):
    return (f"💗 לקוחות מפרגנים 💗\n\n\"{quote}\"\n\nאין כמו הודעה כזאת לעשות לנו את היום. תודה רבה! 🥰\n"
            "הכנתם משהו עם מוצרים שלנו? שלחו לנו תמונה 📸")

def _ready_post_image(im):
    """A picture that was already designed goes up as it is. Instagram takes only 4:5 to 1.91:1: others get margins."""
    from PIL import Image
    im.thumbnail((1440, 1800))
    w, h = im.size
    nw, nh = max(w, -(-h * 4 // 5)), max(h, -(-w * 100 // 191))
    if (nw, nh) != (w, h):
        bg = Image.new("RGB", (nw, nh), (255, 255, 255)); bg.paste(im, ((nw - w) // 2, (nh - h) // 2)); im = bg
    buf = io.BytesIO(); im.save(buf, "JPEG", quality=93)
    return buf.getvalue()

@app.post("/api/admin/social/review")
def admin_social_review(quote: str = Form(""), name: str = Form(""), caption: str = Form(""), theme: str = Form("pink"),
                        ready: bool = Form(False), files: List[UploadFile] = File([]), sess: dict = Depends(require_admin)):
    """A "happy customers" draft: a customer's own words and photos (up to 2), designed in the store's style.
    ready: the uploaded picture is already designed and is used as it is. Published only after approval, like any draft."""
    from PIL import Image, ImageOps
    quote, caption = quote.strip()[:900], caption.strip()[:2100]
    if not (caption if ready else quote):
        raise HTTPException(status_code=400, detail="צריך לכתוב את טקסט הפוסט" if ready else "צריך להדביק את ההודעה של הלקוח/ה")
    photos = []
    for f in files[:1 if ready else 2]:
        data = f.file.read(MAX_IMAGE_BYTES * 2 + 1)
        try:
            if len(data) > MAX_IMAGE_BYTES * 2 or not _image_kind(data):
                raise ValueError("not an image")
            photos.append(ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB"))
        except Exception:
            raise HTTPException(status_code=400, detail="צריך תמונה (עד 16MB)")
    if ready and not photos:
        raise HTTPException(status_code=400, detail="צריך לבחור את התמונה המוכנה")
    try:
        jpg = _ready_post_image(photos[0]) if ready else social.compose_review(
            photos, os.path.join(STATIC_DIR_ROOT, "logo-web.jpg"), quote, name, theme)
    except social.SocialError as e:
        raise HTTPException(status_code=400, detail=str(e))
    fname = f"social-{uuid.uuid4().hex}.jpg"
    with open(os.path.join(IMAGES_DIR, fname), "wb") as out:
        out.write(jpg)
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""INSERT INTO social_posts (origin, topic, caption, hashtags, image_url, media)
                   VALUES ('review', 'לקוחות מפרגנים', %s, %s, %s, 'image') RETURNING id;""",
                (caption or _review_caption(quote), REVIEW_TAGS, f"/images/{fname}"))
    pid = cur.fetchone()[0]
    cur.execute(_SOCIAL_SELECT + " WHERE id = %s;", (pid,))
    row = _social_post_row(cur.fetchone())
    conn.commit(); cur.close(); conn.close()
    return row

@app.post("/api/admin/social/posts/{post_id}/regenerate")
def admin_social_regenerate(post_id: int, body: SocialNoteBody, sess: dict = Depends(require_admin)):
    try:
        return social_generate("manual", (body.note or "").strip()[:500] or None, replace_id=post_id)
    except social.SocialError as e:
        _social_err(e)

@app.patch("/api/admin/social/posts/{post_id}")
def admin_social_edit(post_id: int, body: SocialEditBody, sess: dict = Depends(require_admin)):
    if not body.caption.strip():
        raise HTTPException(status_code=400, detail="הטקסט ריק")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE social_posts SET caption = %s, hashtags = %s WHERE id = %s AND status IN ('draft', 'failed') RETURNING id;",
                (body.caption.strip()[:2100], body.hashtags.strip()[:600], post_id))
    ok = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not ok:
        raise HTTPException(status_code=409, detail="אפשר לערוך רק טיוטה שעוד לא פורסמה")
    return {"ok": True}

@app.post("/api/admin/social/posts/{post_id}/approve")
def admin_social_approve(post_id: int, sess: dict = Depends(require_admin)):
    row = social_publish(post_id, sess.get("name"))
    _audit(sess, "social_publish", "social_post", post_id, {"status": row["status"]})
    if row["status"] in ("published", "partial"):
        try:
            row["channel_status"] = _channel_queue(post_id, first_only=True) or row["channel_status"]
        except Exception as e:                  # the post is already out: never report it as failed because of this
            print(f"[CHANNEL] queueing post {post_id} failed: {e}")
    return row

# --- The owner's WhatsApp channel ---
# WhatsApp has no official API for posting to a channel, so the bot sends each approved post (picture or video,
# with its text) to the owner's own chat, and she forwards it to the channel. When she hasn't written to the bot in
# the last 24 hours Meta wouldn't deliver it: the post waits, and goes out as soon as she writes anything.
_CHANNEL_WORDS = {"ערוץ", "לערוץ", "הערוץ"}
_channel_lock = threading.Lock()

def _channel_text(caption):
    """The post's text for the channel: no hashtags (they do nothing on WhatsApp) and a link to the site."""
    text = (caption or "").strip()
    return text if "bakeparty.co.il" in text else (text + f"\n\n🛒 להזמנות: {SITE_URL}").strip()

def _channel_queue(post_id, first_only=False):
    """Queues a post for the owner's WhatsApp. Returns "sending" (on its way now), "pending" (waits until she
    writes to the bot), or None when nothing was queued. first_only: skip a post that was already sent."""
    if not (_wa_configured() and whatsapp_admin_number()):
        return None
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE social_posts SET channel_status = 'pending', channel_at = NOW() WHERE id = %s"
                + (" AND channel_status IS NULL" if first_only else " AND channel_status IS DISTINCT FROM 'sending'")
                + " RETURNING id;", (post_id,))
    ok = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not ok:
        return None
    if _owner_on_whatsapp():
        threading.Thread(target=_channel_flush, daemon=True).start()
        return "sending"
    push_to_admins("📢 פוסט מוכן לערוץ הווטסאפ", "כתבי לבוט בווטסאפ את המילה \"ערוץ\", והוא ישלח לך אותו מיד", "/admin.html#social")
    return "pending"

def _channel_send(to, caption, image_url, video_url):
    text = _channel_text(caption)
    in_caption = text if len(text) <= 1000 else None      # WhatsApp cuts longer captions: then the text goes separately
    if video_url:
        try:
            data = social.whatsapp_video(os.path.join(IMAGES_DIR, os.path.basename(video_url)))
        except Exception as e:
            print(f"[CHANNEL] preparing the video failed: {e}")
            _log_notify("whatsapp", to[-4:].rjust(len(to), "•"), "סרטון לערוץ", False, str(e)[:200])
            return False
        ok = send_whatsapp(to, in_caption, video=("bakeparty.mp4", data))
    else:
        ok = send_whatsapp(to, in_caption, image_url)
    if ok and not in_caption:
        ok = send_whatsapp(to, text)
    return ok

def _channel_flush():
    """Sends the owner every post that waits for the channel, oldest first. Returns how many were sent."""
    to, sent = whatsapp_admin_number(), 0
    if not (to and _wa_configured()):
        return 0
    with _channel_lock:
        while True:
            # Claimed one by one, so two workers can't send the same post. A 'sending' left by a restart is retried.
            conn = get_conn(); cur = conn.cursor()
            cur.execute("""UPDATE social_posts SET channel_status = 'sending', channel_at = NOW() WHERE id = (
                               SELECT id FROM social_posts
                               WHERE (channel_status = 'pending' AND channel_at > NOW() - INTERVAL '7 days')
                                  OR (channel_status = 'sending' AND channel_at < NOW() - INTERVAL '15 minutes')
                               ORDER BY channel_at LIMIT 1 FOR UPDATE SKIP LOCKED)
                           RETURNING id, caption, image_url, CASE WHEN media = 'video' THEN video_url END;""")
            r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
            if not r:
                return sent
            try:
                ok = _channel_send(to, r[1], r[2], r[3])
            except Exception as e:
                print(f"[CHANNEL] sending post {r[0]} failed: {e}"); ok = False
            conn = get_conn(); cur = conn.cursor()
            cur.execute("UPDATE social_posts SET channel_status = %s, channel_at = NOW() WHERE id = %s;", ("sent" if ok else "failed", r[0]))
            conn.commit(); cur.close(); conn.close()
            sent += bool(ok)

@app.post("/api/admin/social/posts/{post_id}/channel")
def admin_social_channel(post_id: int, sess: dict = Depends(require_admin)):
    """The "to my WhatsApp, for the channel" button: sends (again) the picture or video with its text."""
    if not (_wa_configured() and whatsapp_admin_number()):
        raise HTTPException(status_code=400, detail="הווטסאפ של הבוט לא מוגדר (WHATSAPP_NOTIFY_TO ב-Railway)")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT media, video_url, channel_status FROM social_posts WHERE id = %s;", (post_id,))
    r = cur.fetchone(); cur.close(); conn.close()
    if not r:
        raise HTTPException(status_code=404, detail="הפוסט לא נמצא")
    if r[0] == "video" and not r[1]:
        raise HTTPException(status_code=409, detail="הסרטון עוד לא מוכן")
    return {"channel_status": _channel_queue(post_id) or r[2]}

class SocialMediaBody(BaseModel):
    media: str

@app.post("/api/admin/social/posts/{post_id}/media")
def admin_social_media(post_id: int, body: SocialMediaBody, sess: dict = Depends(require_admin)):
    """Switches a draft between a picture and a short video (the video is made the first time)."""
    if body.media not in ("image", "video"):
        raise HTTPException(status_code=400, detail="סוג לא מוכר")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT status, product_ids, design, video_url, video_status FROM social_posts WHERE id = %s;", (post_id,))
    r = cur.fetchone(); cur.close(); conn.close()
    if not r or r[0] not in ("draft", "failed"):
        raise HTTPException(status_code=409, detail="אפשר לשנות רק טיוטה שעוד לא פורסמה")
    if body.media == "video" and not r[3] and r[4] not in ("rendering", "preview"):
        try:
            if (json.loads(r[2] or "{}") or {}).get("video_style") == "reel":
                _social_start_reel(post_id)
            else:
                _social_set_preview(post_id, list(r[1] or []), json.loads(r[2] or "{}"))
        except social.SocialError as e:
            _social_err(e)
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE social_posts SET media = %s WHERE id = %s;", (body.media, post_id))
    cur.execute(_SOCIAL_SELECT + " WHERE id = %s;", (post_id,))
    row = _social_post_row(cur.fetchone()); conn.commit(); cur.close(); conn.close()
    return row

@app.post("/api/admin/social/posts/{post_id}/image/retry")
def admin_social_image_retry(post_id: int, sess: dict = Depends(require_admin)):
    """Makes the post picture again with Google AI (same text and products), e.g. after it fell back to the simple design."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT status, product_ids, design FROM social_posts WHERE id = %s;", (post_id,))
    r = cur.fetchone(); cur.close(); conn.close()
    if not r or r[0] not in ("draft", "failed"):
        raise HTTPException(status_code=409, detail="אפשר לשנות רק טיוטה שעוד לא פורסמה")
    design = json.loads(r[2] or "{}")
    paths = _social_product_paths(list(r[1] or []))
    if not paths:
        raise HTTPException(status_code=400, detail="למוצרים של הפוסט אין תמונות")
    jpg, why = _social_still(paths, design)
    design["ai_error"] = why
    name = f"social-{uuid.uuid4().hex}.jpg"
    with open(os.path.join(IMAGES_DIR, name), "wb") as f:
        f.write(jpg)
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE social_posts SET image_url = %s, design = %s WHERE id = %s;",
                (f"/images/{name}", json.dumps(design, ensure_ascii=False), post_id))
    cur.execute(_SOCIAL_SELECT + " WHERE id = %s;", (post_id,))
    row = _social_post_row(cur.fetchone()); conn.commit(); cur.close(); conn.close()
    _audit(sess, "social_image_retry", "social_post", post_id, {"ai": not why})
    return row

@app.post("/api/admin/social/posts/{post_id}/video/retry")
def admin_social_video_retry(post_id: int, sess: dict = Depends(require_admin)):
    """Makes the (paid) Google AI video for a draft: the first time after the preview, or again."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT status, product_ids, design FROM social_posts WHERE id = %s;", (post_id,))
    r = cur.fetchone(); cur.close(); conn.close()
    if not r or r[0] not in ("draft", "failed"):
        raise HTTPException(status_code=409, detail="אפשר לשנות רק טיוטה שעוד לא פורסמה")
    try:
        if (json.loads(r[2] or "{}") or {}).get("video_style") == "reel":
            _social_start_reel(post_id)
        else:
            _social_start_video(post_id, list(r[1] or []), json.loads(r[2] or "{}"))
    except social.SocialError as e:
        _social_err(e)
    conn = get_conn(); cur = conn.cursor()
    cur.execute(_SOCIAL_SELECT + " WHERE id = %s;", (post_id,))
    row = _social_post_row(cur.fetchone()); cur.close(); conn.close()
    return row

@app.post("/api/admin/social/posts/{post_id}/skip")
def admin_social_skip(post_id: int, sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""UPDATE social_posts SET status = 'skipped', decided_at = NOW(), decided_by = %s
                   WHERE id = %s AND status IN ('draft', 'failed') RETURNING id;""", (sess.get("name"), post_id))
    ok = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    if not ok:
        raise HTTPException(status_code=409, detail="הפוסט כבר טופל")
    return {"ok": True}

# --- Product chat: add a product by sending two photos and a price ---
# For the shop owner's father (or anyone on the staff): on the /add page, which looks like a chat, or on
# WhatsApp. He sends a photo of the product, a photo of its barcode and the price, in any order. The AI picks
# the category, the name, weight / volume, units and a description, the photo is cleaned up (white background,
# square for the site, 16:9 for Wolt) and the product is added. The admin gets a phone alert and an email with
# the Wolt-sized photo and every field Wolt asks for. An admin's products go live right away; an employee's
# wait for approval, exactly like the "new product" form.
# After a product is added he can fix it in words ("המשקל 500 גרם"), or write "בטל" to take it off the site.
import product_chat

PC_WAIT_SECONDS = float(os.environ.get("PRODUCT_CHAT_WAIT_SECONDS", "4"))   # photos sent together arrive one by one
PC_MAX_PHOTOS = 4
PC_CANCEL_WORDS = {"בטל", "ביטול", "תבטל", "מחק", "תמחק", "הסר", "בטל מוצר"}
PC_YES_WORDS = {"כן", "כן!", "כן.", "yes", "אוקיי", "אוקי", "ok", "בטח", "👍"}
PC_NO_WORDS = {"לא", "לא תודה", "לא צריך", "no", "עזוב", "אל תוסיף", "לא להוסיף"}
PC_ADD_WORDS = {"להוסיף", "תוסיף", "הוסף", "להוסיף בכל זאת", "תוסיף בכל זאת", "כן להוסיף", "כן תוסיף"}
PC_NO_BARCODE = ("אין ברקוד", "בלי ברקוד", "אין לו ברקוד", "אין לזה ברקוד")
PC_HELP = ("שלום! 👋 כך מוסיפים מוצר:\n"
           "1️⃣ צלם את המוצר מלפנים\n"
           "2️⃣ צלם את הברקוד\n"
           "3️⃣ כתוב את המחיר באתר (למשל 24.90)\n"
           "אפשר לשלוח עוד תמונה (למשל הצד עם הרכיבים והכשרות), ואוסיף לתיאור מה שכתוב בה.\n"
           "אני אסדר שם, קטגוריה, משקל ותמונה, ואוסיף לאתר.\n\n"
           "🔎 רוצה רק לבדוק אם מוצר כבר באתר? שלח תמונה וכתוב \"יש לנו?\"\n"
           "✏️ לעדכן מוצר שכבר באתר? כתוב \"לעדכן\" ואת שם המוצר או הברקוד, ואז שלח תמונה חדשה או מה לשנות.")
_pc_lock = threading.Lock()
_pc_gen = defaultdict(int)          # user_id -> counter of inputs, so only the last input's timer acts
# WhatsApp photos still downloading, per sender number. The price (a text) arrives faster than the photo sent
# before it, so the product waits for them: otherwise its last photo starts the next product.
_pc_wa_inflight = defaultdict(int)
_pc_wa_skipped = {}                 # sender number -> the user whose check waited for a photo
_pc_actions = {}                    # user_id -> {"type": "update_price", ...} waiting for "כן"
_pc_hits = defaultdict(list)

def _pc_say(user_id, text=None, image_url=None, product_id=None, sender="bot", channel="web"):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("INSERT INTO product_chat (user_id, sender, text, image_url, product_id, channel) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id;",
                (user_id, sender, text, image_url, product_id, channel))
    mid = cur.fetchone()[0]; conn.commit(); cur.close(); conn.close()
    if sender == "bot" and channel == "whatsapp":
        threading.Thread(target=_wa_send_to_user, args=(user_id, text, image_url), daemon=True).start()
    return mid

PC_DRAFT_STALE_MINUTES = 20

def _pc_draft(cur, user_id, channel="web", create=True):
    """The draft being collected (photos + price), or a new one. A draft left unfinished for 20 minutes (e.g. a
    photo nobody followed up) is dropped, so it doesn't mix with the next product."""
    cur.execute("""UPDATE product_chat_drafts SET status = 'cancelled', error = 'left unfinished', updated_at = NOW()
                   WHERE user_id = %s AND status = 'collecting'
                     AND updated_at < NOW() - make_interval(mins => %s);""", (user_id, PC_DRAFT_STALE_MINUTES))
    cur.execute("SELECT id, photos, barcode, price, no_barcode, hint FROM product_chat_drafts "
                "WHERE user_id = %s AND status = 'collecting' ORDER BY id DESC LIMIT 1;", (user_id,))
    r = cur.fetchone()
    if not r and create:
        cur.execute("INSERT INTO product_chat_drafts (user_id, channel) VALUES (%s, %s) RETURNING id, photos, barcode, price, no_barcode, hint;",
                    (user_id, channel))
        r = cur.fetchone()
    if not r:
        return None
    return {"id": r[0], "photos": json.loads(r[1] or "[]"), "barcode": r[2], "price": float(r[3]) if r[3] is not None else None,
            "no_barcode": bool(r[4]), "hint": r[5] or ""}

def _pc_price(text):
    """The price in a message: "24.90", "₪24.90", "24.90 ש\"ח", "מחיר 24.9". A number with a size unit
    ("500 גרם") isn't a price."""
    t = str(text or "").replace("״", '"').replace(",", ".").strip()
    num = r"(\d{1,4}(?:\.\d{1,2})?)"
    m = (re.fullmatch(r"(?:מחיר\s*:?\s*)?₪?\s*" + num + r'\s*(?:₪|ש"ח|שח|שקל(?:ים)?)?', t)
         or re.search(r"(?:מחיר|₪)\s*:?\s*" + num, t)
         or re.search(num + r'\s*(?:₪|ש"ח|שח|שקל)', t))
    if not m and not re.search(r'גר|ק"ג|קג|קילו|מ"ל|מל\b|ליטר|יח|%|אינץ|ס"מ|מספר|x|\*', t):
        nums = re.findall(r"(?<![\d.])(\d{1,4}(?:\.\d{1,2})?)(?![\d.])", t)
        m = re.search(r"(?<![\d.])(" + re.escape(nums[0]) + r")(?![\d.])", t) if len(nums) == 1 else None
    if not m:
        return None
    v = float(m.group(1))
    return v if 0 < v < 10000 else None

def _pc_last_product(cur, user_id, hours=6):
    cur.execute("""SELECT product_id FROM product_chat_drafts WHERE user_id = %s AND status = 'done' AND product_id IS NOT NULL
                     AND created_new AND updated_at > NOW() - make_interval(hours => %s)
                   ORDER BY id DESC LIMIT 1;""", (user_id, hours))
    r = cur.fetchone()
    return r[0] if r else None

def _pc_schedule(user, channel):
    """Waits a moment (the other photo or the price may be on its way), then either starts the product or
    says what is still missing."""
    with _pc_lock:
        _pc_gen[user["user_id"]] += 1
        gen = _pc_gen[user["user_id"]]
    def later():
        time_module.sleep(PC_WAIT_SECONDS)
        if _pc_gen[user["user_id"]] != gen:
            return
        n = _wa_number(user.get("phone")) if channel == "whatsapp" else ""
        if n and _pc_wa_inflight[n] > 0:
            _pc_wa_skipped[n] = user     # a photo is on its way; the check runs again once it lands
            return
        _pc_check(user, channel)
    threading.Thread(target=later, daemon=True).start()

# Simple mode (the default for employees): every 2 photos + price become a new product. The bot doesn't look for the product
# in the shop (by barcode or name) and doesn't send the owner's questions; duplicates are checked later by the
# owner. PRODUCT_CHAT_MATCH_EXISTING=1 / PRODUCT_CHAT_QUESTIONS=1 turn those back on.
def _pc_flag(name):
    return os.environ.get(name, "0").strip().lower() in ("1", "true", "yes", "on")

PC_MATCH_EXISTING = _pc_flag("PRODUCT_CHAT_MATCH_EXISTING")
PC_QUESTIONS = _pc_flag("PRODUCT_CHAT_QUESTIONS")
# Look the barcode up on the web (Claude web search) before naming the product. PRODUCT_CHAT_WEB_LOOKUP=0 turns it off.
PC_WEB_LOOKUP = os.environ.get("PRODUCT_CHAT_WEB_LOOKUP", "1").strip().lower() not in ("0", "false", "no", "off")

def _pc_is_owner_phone(user):
    """The owner herself writes to the bot (from the WHATSAPP_NOTIFY_TO number): the bot's own answer already
    reaches her there, so the separate owner WhatsApp about the same product isn't sent again."""
    owner = whatsapp_admin_number()
    return bool(owner and _wa_number((user or {}).get("phone")) == owner)

def _pc_match(user):
    """Look for the product in the shop (by barcode or name) before adding it: only when
    PRODUCT_CHAT_MATCH_EXISTING is on."""
    # For now every photo is a new product for everyone, the owner too (she asked: no matching, no updates
    # unless she writes "לעדכן"). PRODUCT_CHAT_MATCH_EXISTING=1 turns matching back on.
    return PC_MATCH_EXISTING

def _pc_check(user, channel):
    uid = user["user_id"]
    conn = get_conn(); cur = conn.cursor()
    try:
        d = _pc_draft(cur, uid, channel, create=False)
        if not d:
            return
        if not d["photos"]:
            msg = "קיבלתי את המחיר 👍 עכשיו שלח תמונה של המוצר 📷" if d["price"] else None
        elif d["price"] is None and not d["barcode"] and len(d["photos"]) < 2 and not d["no_barcode"]:
            msg = "קיבלתי 👍 עכשיו צלם את הברקוד 🔢 וכתוב את המחיר באתר (למשל 24.90)"
        elif d["price"] is None and _pc_match(user) and os.environ.get("ANTHROPIC_API_KEY") and _pc_mark_looked_up(cur, d["id"]):
            # Photos without a price: first check if it's already in the shop (when photographing the whole
            # store to add barcodes, most products are). Found: the barcode is added to it. Not found: price.
            conn.commit()
            with _pc_lock:
                _pc_gen[uid] += 1
            msg = "🔎 בודק אם המוצר כבר באתר…"
            threading.Thread(target=_pc_lookup, args=(user, d["id"], channel), daemon=True).start()
        elif d["price"] is None:
            msg = "קיבלתי 👍 כמה הוא עולה באתר? כתוב רק את המחיר (למשל 24.90)"
        elif not d["barcode"] and len(d["photos"]) < 2 and not d["no_barcode"]:
            msg = "יפה! עכשיו צלם את הברקוד 🔢\n(אם אין ברקוד, כתוב \"אין ברקוד\")"
        else:
            cur.execute("UPDATE product_chat_drafts SET status = 'processing', updated_at = NOW() WHERE id = %s AND status = 'collecting' RETURNING id;", (d["id"],))
            started = cur.fetchone(); conn.commit()
            if not started:
                return
            msg = "⏳ קיבלתי הכול! מסדר תמונה, קטגוריה ומשקל ומוסיף לאתר. זה לוקח בערך חצי דקה."
            threading.Thread(target=_pc_process, args=(d["id"], user, channel), daemon=True).start()
        conn.commit()
    finally:
        cur.close(); conn.close()
    if msg:
        _pc_say(uid, msg, channel=channel)

def _pc_mark_looked_up(cur, draft_id):
    cur.execute("UPDATE product_chat_drafts SET looked_up = TRUE WHERE id = %s AND NOT looked_up RETURNING id;", (draft_id,))
    return bool(cur.fetchone())

def _pc_attach(user, draft_id, pid, barcode, photos, channel):
    """The photographed product is already in the shop without a barcode: the barcode is added to it (and the
    photo, when it has none or only Wolt's). "להוסיף" undoes it and adds a new product instead."""
    uid = user["user_id"]
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT image_url FROM Products WHERE id = %s;", (pid,))
    old_image = (cur.fetchone() or [None])[0]
    cur.execute("UPDATE Products SET barcode = %s WHERE id = %s AND (barcode IS NULL OR barcode = '') RETURNING id;", (barcode, pid))
    added = bool(cur.fetchone())
    conn.commit(); cur.close(); conn.close()
    new_image = None
    if not old_image or str(old_image).startswith("http"):
        try:
            shots = []
            for u in photos[:PC_MAX_PHOTOS]:
                with open(os.path.join(IMAGES_DIR, os.path.basename(u)), "rb") as f:
                    data = f.read()
                shots.append((data, _decode_barcodes(data)))
            photo = next((d for d, c in shots if not c), None)
            if photo:
                new_image, _wide = _pc_clean_photo(photo)
                conn = get_conn(); cur = conn.cursor()
                cur.execute("UPDATE Products SET image_url = %s, image_credit = NULL WHERE id = %s;", (new_image, pid))
                conn.commit(); cur.close(); conn.close()
        except Exception as e:
            print(f"[PRODUCT-CHAT] photo for {pid} failed: {e}")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE product_chat_drafts SET status = 'done', product_id = %s, created_new = FALSE, updated_at = NOW() WHERE id = %s;", (pid, draft_id))
    conn.commit()
    p = _pc_product_info(cur, pid)
    cur.close(); conn.close()
    _audit(user, "product_chat_barcode", "product", pid, {"barcode": barcode if added else None, "image": new_image})
    _pc_actions[uid] = {"type": "existing", "product_id": pid, "old": p["price"], "at": time_module.time(),
                        "reopen_draft": draft_id, "attached": {"pid": pid, "barcode": barcode if added else None, "old_image": old_image if new_image else None}}
    done = (["🔢 הוספתי לו את הברקוד"] if added else []) + (["📷 הוספתי לו תמונה"] if new_image else [])
    _pc_say(uid, "✅ המוצר כבר באתר:\n" + _pc_card(p) + ("\n\n" + "\n".join(done) if done else "")
            + "\n\nאם המחיר השתנה, כתוב את המחיר החדש. אפשר להמשיך למוצר הבא 📷"
            + "\nזה לא אותו מוצר? כתוב \"להוסיף\" ואוסיף אותו כמוצר חדש.", image_url=p["image"], product_id=pid, channel=channel)

def _pc_handle_photo(user, data, channel="web"):
    ext = _image_kind(data)
    if not ext:
        _pc_say(user["user_id"], "הקובץ לא נראה כמו תמונה. אפשר לצלם שוב 📷", channel=channel)
        return
    data, ext = _shrink_image_bytes(data, ext)
    name = f"chat-{uuid.uuid4().hex}.{ext}"
    with open(os.path.join(IMAGES_DIR, name), "wb") as f:
        f.write(data)
    url = f"/images/{name}"
    _pc_say(user["user_id"], None, url, sender="me", channel=channel)
    codes = _decode_barcodes(data)
    if _pc_update_photo(user, url, codes, channel):
        return
    if _pc_extra_photo(user, url, data, channel, codes):
        return
    act = _pc_actions.get(user["user_id"])
    if act and act.get("reopen_draft") and not codes and time_module.time() - act["at"] < 120:
        # The product photo right after a barcode photo that matched a product in the shop: kept with it, so
        # "להוסיף" has the photos if it is really another product
        conn = get_conn(); cur = conn.cursor()
        cur.execute("""UPDATE product_chat_drafts SET photos = (photos::jsonb || %s::jsonb)::text, updated_at = NOW()
                       WHERE id = %s AND status = 'done' AND jsonb_array_length(photos::jsonb) < %s RETURNING id;""",
                    (json.dumps([url]), act["reopen_draft"], PC_MAX_PHOTOS))
        kept = cur.fetchone(); conn.commit(); cur.close(); conn.close()
        if kept:
            return
    conn = get_conn(); cur = conn.cursor()
    try:
        d = _pc_draft(cur, user["user_id"], channel)
        if len(d["photos"]) >= PC_MAX_PHOTOS:
            conn.commit()
            _pc_say(user["user_id"], "יש כבר מספיק תמונות למוצר הזה. כתוב את המחיר, או \"בטל\" כדי להתחיל מחדש.", channel=channel)
            return
        existing = next((p for p in (_pc_find_barcode(cur, c) for c in codes) if p), None) if _pc_match(user) else None
        if existing:
            # Already in the shop: answer right away. The photos stay with the draft, so "להוסיף" can still add it
            # (another colour or flavour may share the barcode).
            cur.execute("""UPDATE product_chat_drafts SET status = 'done', product_id = %s, photos = %s, barcode = COALESCE(barcode, %s),
                           updated_at = NOW() WHERE id = %s;""", (existing, json.dumps(d["photos"] + [url]), codes[0], d["id"]))
            conn.commit()
        else:
            cur.execute("UPDATE product_chat_drafts SET photos = %s, barcode = COALESCE(barcode, %s), updated_at = NOW() WHERE id = %s;",
                        (json.dumps(d["photos"] + [url]), codes[0] if codes else None, d["id"]))
            conn.commit()
    finally:
        cur.close(); conn.close()
    if existing:
        with _pc_lock:
            _pc_gen[user["user_id"]] += 1          # cancels a "what's missing" reminder on its way
        return _pc_tell_existing(user, existing, d["price"], channel, draft_id=d["id"])
    _pc_schedule(user, channel)

PC_EXTRA_PHOTO_MINUTES = 4     # a photo without a barcode this soon after a product was added belongs to it
# Off for now: products in a series (same barcode, same look) got each other's photos. Every photo starts a new
# product. PRODUCT_CHAT_EXTRA_PHOTO=1 turns it back on.
PC_EXTRA_PHOTO = _pc_flag("PRODUCT_CHAT_EXTRA_PHOTO")

def _pc_extra_photo(user, url, data, channel, codes=()):
    """One more photo right after a product started or was added (e.g. the side with the ingredients and
    kashrut), while nothing new is being collected: it goes with that product, not a new one. The AI reads
    printed details from it into the description; a photo of a different product starts a new one.
    False = not that case, handle the photo as usual."""
    if not PC_EXTRA_PHOTO:
        return False
    uid = user["user_id"]
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM product_chat_drafts WHERE user_id = %s AND status = 'collecting' AND (photos <> '[]' OR price IS NOT NULL);", (uid,))
    collecting = cur.fetchone()
    cur.execute("""SELECT d.id, COALESCE(d.barcode, p.barcode) FROM product_chat_drafts d LEFT JOIN Products p ON p.id = d.product_id
                   WHERE d.user_id = %s AND ((d.status = 'processing' AND d.updated_at > NOW() - INTERVAL '2 minutes')
                                             OR (d.status = 'done' AND d.created_new))
                   AND d.created_at > NOW() - (%s || ' minutes')::interval ORDER BY d.id DESC LIMIT 1;""",
                (uid, str(PC_EXTRA_PHOTO_MINUTES)))
    r = cur.fetchone(); cur.close(); conn.close()
    if collecting or not r or not os.environ.get("ANTHROPIC_API_KEY"):
        return False
    if codes:
        # A barcode photo goes with that product only when it's the same barcode (e.g. the back of the package
        # shows it again); another barcode is the next product
        own = set(_barcode_variants(r[1])) if r[1] else set()
        if not any(c in own for c in codes):
            return False
    threading.Thread(target=_pc_extra_photo_apply, args=(user, r[0], url, data, channel), daemon=True).start()
    return True

def _pc_extra_photo_apply(user, draft_id, url, data, channel):
    uid = user["user_id"]
    pid = None
    for _ in range(60):                       # the product may still be on its way (about half a minute)
        conn = get_conn(); cur = conn.cursor()
        cur.execute("""SELECT status, product_id, updated_at < NOW() - INTERVAL '2 minutes'
                       FROM product_chat_drafts WHERE id = %s;""", (draft_id,))
        st, pid, stale = cur.fetchone() or (None, None, True); cur.close(); conn.close()
        if st != "processing":
            break
        if stale:                             # stuck (e.g. the server restarted mid-way): don't hold the photo
            pid = None
            break
        time_module.sleep(2)
    def as_new():
        conn = get_conn(); cur = conn.cursor()
        d = _pc_draft(cur, uid, channel)
        cur.execute("UPDATE product_chat_drafts SET photos = %s, updated_at = NOW() WHERE id = %s;", (json.dumps(d["photos"] + [url]), d["id"]))
        conn.commit(); cur.close(); conn.close()
        _pc_schedule(user, channel)
    if not pid:
        return as_new()
    try:
        conn = get_conn(); cur = conn.cursor()
        p = _pc_product_info(cur, pid)
        cur.execute("SELECT search_terms FROM Products WHERE id = %s;", (pid,))
        terms = (cur.fetchone() or [""])[0] or ""
        cur.close(); conn.close()
        main_photo = None
        try:
            with open(os.path.join(IMAGES_DIR, os.path.basename(p["image"] or "")), "rb") as f:
                main_photo = f.read()
        except OSError:
            pass
        out = product_chat.extra_photo({k: p[k] for k in ("name", "category", "description", "barcode")},
                                       main_photo, data, os.environ.get("ANTHROPIC_API_KEY"))
    except Exception as e:
        print(f"[PRODUCT-CHAT] extra photo check failed: {e}")
        return as_new()            # can't tell: handled like any photo (a new product's)
    if not out.get("same_product"):
        return as_new()
    details = " ".join(str(out.get("details") or "").split())[:400]
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE product_chat_drafts SET photos = (photos::jsonb || %s::jsonb)::text WHERE id = %s;", (json.dumps([url]), draft_id))
    if details and details not in (p["description"] or ""):
        cur.execute("UPDATE Products SET notes = %s WHERE id = %s;",
                    (((p["description"] or "").rstrip() + "\n" + details).strip()[:1200], pid))
    new_terms = _search_terms((terms.split(", ") if terms else []) + list(out.get("search_terms") or []), p["name"])
    if new_terms != terms:
        cur.execute("UPDATE Products SET search_terms = %s WHERE id = %s;", (new_terms, pid))
    conn.commit(); cur.close(); conn.close()
    _pc_say(uid, f"📎 צירפתי את התמונה הנוספת ל{p['name']}"
                 + (f" והוספתי לתיאור: {details}" if details else ". לא היו בה פרטים חדשים לתיאור.")
                 + "\n\nלמוצר הבא: שלח תמונה של המוצר החדש.", product_id=pid, channel=channel)

def _pc_tell_existing(user, pid, price, channel, draft_id=None):
    """"Already in the shop" with its name and price. A new price he sends next is offered as an update."""
    conn = get_conn(); cur = conn.cursor()
    p = _pc_product_info(cur, pid)
    cur.close(); conn.close()
    msg = "ℹ️ המוצר הזה כבר באתר:\n" + _pc_card(p)
    if p["hidden"]:
        msg += "\n(הוא כרגע לא פעיל באתר)"
    if price and abs(price - p["price"]) >= 0.01:
        _pc_actions[user["user_id"]] = {"type": "update_price", "product_id": pid, "price": price, "old": p["price"], "at": time_module.time()}
        msg += f"\n\nלעדכן את המחיר ל-₪{price:.2f}? כתוב \"כן\""
    else:
        _pc_actions[user["user_id"]] = {"type": "existing", "product_id": pid, "old": p["price"], "at": time_module.time()}
        msg += "\n\nאם המחיר השתנה, כתוב את המחיר החדש. כדי לעדכן תמונה או פרטים, כתוב \"לעדכן\"."
    if draft_id:
        _pc_actions[user["user_id"]]["reopen_draft"] = draft_id
        msg += "\n\n🆕 זה מוצר אחר (למשל צבע או טעם אחר)? כתוב \"להוסיף\" ואעלה אותו כמוצר חדש."
    _pc_say(user["user_id"], msg, image_url=p["image"], product_id=pid, channel=channel)

PC_CHECK_RE = re.compile(r"^(יש|קיים|בדוק|תבדוק|בדיקה)|יש לנו|יש את זה|קיים באתר|כבר באתר|\?\s*$")

def _pc_lookup(user, draft_id, channel):
    """"יש לנו?": is the product in the photo already in the shop? By barcode, else by the name the AI
    reads on the packaging. Nothing is added; the draft stays open, so a price adds it."""
    uid = user["user_id"]
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT photos, barcode FROM product_chat_drafts WHERE id = %s;", (draft_id,))
        photos_json, barcode = cur.fetchone()
        pid = _pc_find_barcode(cur, barcode)
        cur.close(); conn.close()
        if pid:
            return _pc_already_there(user, draft_id, pid, None, channel)
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            return _pc_say(uid, "לא מצאתי ברקוד בתמונה. צלם את הברקוד מקרוב ואבדוק שוב.", channel=channel)
        names = []
        for u in json.loads(photos_json or "[]")[:2]:
            with open(os.path.join(IMAGES_DIR, os.path.basename(u)), "rb") as f:
                read = invoice_ai.identify_photo(f.read(), api_key)
            conn = get_conn(); cur = conn.cursor()
            pid = _pc_find_barcode(cur, "".join(ch for ch in str(read.get("barcode") or "") if ch.isdigit()))
            cur.close(); conn.close()
            if pid:
                return _pc_already_there(user, draft_id, pid, None, channel)
            rb = "".join(ch for ch in str(read.get("barcode") or "") if ch.isdigit())
            if not barcode and 8 <= len(rb) <= 14:
                barcode = rb
            if read.get("name"):
                names.append(" ".join(x for x in (read.get("brand"), read["name"], read.get("size")) if x))
        if not names:
            return _pc_say(uid, "לא הצלחתי לקרוא את המוצר בתמונה. אפשר לצלם שוב מקרוב, או לצלם את הברקוד.", channel=channel)
        conn = get_conn(); cur = conn.cursor()
        m, _how, cands = _match_line({"suggested_name": names[0], "description": " ".join(names[1:]) or None}, _load_catalog(cur), {}, {})
        cur.close(); conn.close()
        if m and barcode and not m.get("barcode"):
            return _pc_attach(user, draft_id, m["id"], barcode, json.loads(photos_json or "[]"), channel)
        if m and not (barcode and m.get("barcode")):
            # Found by name only (no barcode), so it may still be a different product: he can add it anyway
            return _pc_already_there(user, draft_id, m["id"], None, channel)
        if m:            # same name, another barcode: probably another colour or size
            cands = [m] + [c for c in cands if c["id"] != m["id"]]
        cands = cands[:3]
        _pc_actions[uid] = {"type": "maybe_add", "draft_id": draft_id, "cands": [c["id"] for c in cands], "at": time_module.time()}
        add = "\n\n🆕 אם זה מוצר חדש, כתוב את המחיר שלו (למשל 24.90) ואוסיף אותו לאתר. אם לא צריך, כתוב \"לא\"."
        if cands:
            lines = "\n".join(f"{i}. {c['name']} (₪{c['price']:.2f})" for i, c in enumerate(cands, 1))
            pick = "\n\nאם זה אחד מהם, כתוב את המספר שלו" + (" ואוסיף לו את הברקוד." if barcode else ".")
            return _pc_say(uid, f"🤔 לא מצאתי בדיוק את \"{names[0]}\". אולי זה אחד מאלה?\n{lines}" + pick + add, channel=channel)
        _pc_say(uid, f"🔍 \"{names[0]}\" לא נמצא באתר." + add, channel=channel)
    except Exception as e:
        print(f"[PRODUCT-CHAT] lookup failed: {e}")
        _pc_say(uid, "❌ לא הצלחתי לבדוק כרגע. אפשר לנסות שוב בעוד רגע.", channel=channel)

def _pc_handle_text(user, text, channel="web"):
    uid = user["user_id"]
    text = str(text or "").strip()[:500]
    if not text:
        return
    _pc_say(uid, text, sender="me", channel=channel)
    low = text.lower().strip(" .!")
    if _pc_question_resume(user, low, channel):
        return
    if _pc_update_text(user, text, low, channel):
        return
    if _pc_pick_text(user, text, low, channel):
        return
    if _pc_review_text(user, text, low, channel):
        return
    conn = get_conn(); cur = conn.cursor()
    try:
        d = _pc_draft(cur, uid, channel, create=False)
        collecting = bool(d and (d["photos"] or d["price"] is not None))
        if low in PC_CANCEL_WORDS:
            _pc_actions.pop(uid, None)
            if collecting:
                cur.execute("UPDATE product_chat_drafts SET status = 'cancelled', updated_at = NOW() WHERE id = %s;", (d["id"],))
                conn.commit()
                return _pc_say(uid, "בוטל 👍 אפשר להתחיל מוצר חדש.", channel=channel)
            pid = _pc_last_product(cur, uid)
            if not pid:
                return _pc_say(uid, "אין מה לבטל כרגע.", channel=channel)
            cur.execute("UPDATE Products SET hidden = TRUE, photo_wait = NULL, image_redo = NULL WHERE id = %s RETURNING name;", (pid,))
            r = cur.fetchone()
            cur.execute("UPDATE product_chat_drafts SET created_new = FALSE WHERE product_id = %s;", (pid,))
            conn.commit()
            _audit(user, "product_chat_cancel", "product", pid, {"name": r[0] if r else None})
            threading.Thread(target=push_to_admins, args=("↩️ מוצר מהצ'אט בוטל", f"{user.get('name') or ''}: {(r[0] if r else '')[:60]} הורד מהאתר",
                             "/app"), daemon=True).start()
            return _pc_say(uid, f"הורדתי את \"{r[0] if r else 'המוצר'}\" מהאתר 👍", channel=channel)
        act = _pc_actions.get(uid)
        if low in PC_YES_WORDS and act and act["type"] == "update_price" and time_module.time() - act["at"] < 1800:
            _pc_actions.pop(uid, None)
            cur.execute("UPDATE Products SET price = %s WHERE id = %s RETURNING name;", (act["price"], act["product_id"]))
            r = cur.fetchone(); conn.commit()
            _audit(user, "product_chat_price", "product", act["product_id"], {"price": act["price"], "old": act["old"]})
            threading.Thread(target=push_to_admins, args=("💲 מחיר עודכן מהצ'אט", f"{(r[0] if r else '')[:50]}: ₪{act['old']:.2f} ← ₪{act['price']:.2f}",
                             "/app"), daemon=True).start()
            return _pc_say(uid, f"עדכנתי את המחיר ל-₪{act['price']:.2f} ✅", channel=channel)
        fresh = bool(act and time_module.time() - act["at"] < 1800)
        if fresh and act.get("reopen_draft") and (low in PC_ADD_WORDS or low.startswith("להוסיף")):
            _pc_actions.pop(uid, None)
            cur.execute("UPDATE product_chat_drafts SET status = 'collecting', product_id = NULL, force_new = TRUE, updated_at = NOW() "
                        "WHERE id = %s AND user_id = %s AND status = 'done';", (act["reopen_draft"], uid))
            att = act.get("attached")
            if att:                                # it was matched to the wrong product: take the barcode/photo back
                if att.get("barcode"):
                    cur.execute("UPDATE Products SET barcode = NULL WHERE id = %s AND barcode = %s;", (att["pid"], att["barcode"]))
                if att.get("old_image"):
                    cur.execute("UPDATE Products SET image_url = %s WHERE id = %s;", (att["old_image"], att["pid"]))
            if act.get("price") is not None:       # a price he wrote after the "already in the shop" answer
                cur.execute("UPDATE product_chat_drafts SET price = COALESCE(price, %s) WHERE id = %s;", (act["price"], act["reopen_draft"]))
            # Photos or a price he sent after the "already in the shop" answer belong to the same product
            cur.execute("""UPDATE product_chat_drafts SET status = 'cancelled', updated_at = NOW()
                           WHERE user_id = %s AND status = 'collecting' AND id <> %s RETURNING photos, price, hint;""",
                        (uid, act["reopen_draft"]))
            later = cur.fetchall()
            if later:
                cur.execute("SELECT photos, price, hint FROM product_chat_drafts WHERE id = %s;", (act["reopen_draft"],))
                ph, pr, hn = cur.fetchone()
                photos = json.loads(ph or "[]")
                for lp, lpr, lh in later:
                    photos += json.loads(lp or "[]")
                    pr = lpr if lpr is not None else pr
                    hn = " ".join(x for x in (hn, lh) if x) or None
                cur.execute("UPDATE product_chat_drafts SET photos = %s, price = %s, hint = %s WHERE id = %s;",
                            (json.dumps(photos[-PC_MAX_PHOTOS:]), pr, hn, act["reopen_draft"]))
            conn.commit()
            return _pc_check(user, channel)
        if fresh and act["type"] == "maybe_add":
            if low.isdigit() and 1 <= int(low) <= len(act.get("cands") or []):
                _pc_actions.pop(uid, None)
                pick = act["cands"][int(low) - 1]
                cur.execute("SELECT photos, barcode FROM product_chat_drafts WHERE id = %s;", (act["draft_id"],))
                ph, bc = cur.fetchone()
                cur.execute("SELECT barcode FROM Products WHERE id = %s;", (pick,))
                has = (cur.fetchone() or [None])[0]
                conn.commit()
                if bc and not has:
                    threading.Thread(target=_pc_attach, args=(user, act["draft_id"], pick, bc, json.loads(ph or "[]"), channel), daemon=True).start()
                    return
                return _pc_already_there(user, act["draft_id"], pick, None, channel)
            if low in PC_YES_WORDS or low in PC_ADD_WORDS:
                _pc_actions.pop(uid, None)
                return _pc_check(user, channel)
            if low in PC_NO_WORDS:
                _pc_actions.pop(uid, None)
                cur.execute("UPDATE product_chat_drafts SET status = 'cancelled', updated_at = NOW() WHERE id = %s AND status = 'collecting';",
                            (act["draft_id"],))
                conn.commit()
                return _pc_say(uid, "בסדר, לא הוספתי 👍", channel=channel)
        if fresh and act["type"] == "update_price" and low in PC_NO_WORDS:
            _pc_actions.pop(uid, None)
            return _pc_say(uid, "בסדר, המחיר נשאר כמו שהוא 👍", channel=channel)
        if fresh and low in PC_NO_WORDS and not collecting:
            _pc_actions.pop(uid, None)
            return _pc_say(uid, "בסדר 👍", channel=channel)
        if act and act["type"] == "existing" and not collecting and time_module.time() - act["at"] < 1800:
            price = _pc_price(text)
            if price is not None and abs(price - act["old"]) >= 0.01:
                _pc_actions[uid] = dict(act, type="update_price", price=price, at=time_module.time())
                return _pc_say(uid, f"לעדכן את המחיר באתר מ-₪{act['old']:.2f} ל-₪{price:.2f}? כתוב \"כן\"", channel=channel)
            if price is not None:
                return _pc_say(uid, "זה כבר המחיר באתר 👍", channel=channel)
        if d and d["photos"] and d["price"] is None and PC_CHECK_RE.search(low):
            with _pc_lock:
                _pc_gen[uid] += 1                  # no "what's missing" reminder while checking
            _pc_say(uid, "🔎 בודק אם המוצר כבר באתר…", channel=channel)
            threading.Thread(target=_pc_lookup, args=(user, d["id"], channel), daemon=True).start()
            return
        if any(w in low for w in PC_NO_BARCODE):
            d = d or _pc_draft(cur, uid, channel)
            cur.execute("UPDATE product_chat_drafts SET no_barcode = TRUE, updated_at = NOW() WHERE id = %s;", (d["id"],))
            conn.commit()
            return _pc_schedule(user, channel)
        price = _pc_price(text)
        last = None if collecting else _pc_last_product(cur, uid, hours=3)
        if price is not None or collecting or not last:
            if price is None and not collecting:
                return _pc_say(uid, PC_HELP, channel=channel)
            d = d or _pc_draft(cur, uid, channel)
            if price is not None:
                cur.execute("UPDATE product_chat_drafts SET price = %s, updated_at = NOW() WHERE id = %s;", (price, d["id"]))
                rest = re.sub(r"\d+(?:[.,]\d+)?|₪|ש\"ח|ש״ח|שקלים|שקל|מחיר", " ", text).strip(" :,-")
            else:
                rest = text
            if len(rest) > 2:      # anything else he wrote (a name, "פרווה", "12 יחידות") helps the AI
                cur.execute("UPDATE product_chat_drafts SET hint = LEFT(TRIM(COALESCE(hint, '') || ' ' || %s), 500) WHERE id = %s;", (rest, d["id"]))
            conn.commit()
            return _pc_schedule(user, channel)
    finally:
        cur.close(); conn.close()
    # A message after a product was added: a correction for it
    threading.Thread(target=_pc_correct, args=(user, last, text, channel), daemon=True).start()

PC_PICK_MINUTES = 30

def _pc_recent_targets(cur, uid):
    """Products a message of his may be about: the ones he added in the last 30 minutes (newest first, up to 4)
    and the one that waits for his answer. Returns (product ids, open review or None)."""
    open_ = _pc_open_review(cur, uid)
    cur.execute("""SELECT d.product_id, MAX(d.id) FROM product_chat_drafts d
                   WHERE d.user_id = %s AND d.status = 'done' AND d.created_new AND d.product_id IS NOT NULL
                     AND d.updated_at > NOW() - make_interval(mins => %s)
                   GROUP BY d.product_id ORDER BY MAX(d.id) DESC LIMIT 4;""", (uid, PC_PICK_MINUTES))
    pids = [r[0] for r in cur.fetchall()]
    if open_ and open_[1] not in pids:
        pids.append(open_[1])
    return pids, open_

def _pc_pick_text(user, text, low, channel):
    """A correction when more than one product could be meant (he sent the next product, or an old one waits for
    his answer): the AI picks the product the message is about, and when it can't tell the bot asks "על איזה
    מוצר?". False = only one product could be meant: handled as before."""
    uid = user["user_id"]
    act = _pc_actions.get(uid)
    if act and act.get("type") == "pick_fix":
        _pc_actions.pop(uid, None)
        if low.isdigit() and 1 <= int(low) <= len(act["cands"]) and time_module.time() - act["at"] < 1800:
            threading.Thread(target=_pc_apply_fix, args=(user, act["cands"][int(low) - 1], act["text"], channel),
                             daemon=True).start()
            return True
    if act and act.get("type") in ("update_price", "maybe_add", "existing") and time_module.time() - act["at"] < 1800:
        return False
    if (low in PC_CANCEL_WORDS or low in PC_YES_WORDS or low in PC_NO_WORDS or low in PC_OK_WORDS or low in PC_ADD_WORDS
            or any(w == low or low.startswith(w) for w in PC_OTHER_WORDS) or any(w in low for w in PC_NO_BARCODE)):
        return False
    if _pc_price(text) is not None and not re.search(r"[א-ת]{3,}", re.sub(r"מחיר|שקלים|שקל", "", text)):
        return False                               # a bare price starts the next product
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return False
    conn = get_conn(); cur = conn.cursor()
    d = _pc_draft(cur, uid, channel, create=False)
    pids, open_ = ([], None) if d and (d["photos"] or d["price"] is not None) else _pc_recent_targets(cur, uid)
    cur.close(); conn.close()
    if len(pids) < 2:
        return False
    threading.Thread(target=_pc_pick_then_fix, args=(user, text, pids, open_, channel), daemon=True).start()
    return True

def _pc_pick_then_fix(user, text, pids, open_, channel):
    uid = user["user_id"]
    conn = get_conn(); cur = conn.cursor()
    infos = [_pc_product_info(cur, pid) for pid in pids]
    cur.close(); conn.close()
    pairs = [(pid, p) for pid, p in zip(pids, infos) if p]
    asked = {}
    if open_:
        asked[open_[1]] = " ".join(r.get("ask") or r.get("text") or "" for r in open_[2])
    n = 0
    try:
        n = product_chat.pick_product(text, [{"name": p["name"], "size": _pc_size_text(p), "description": p["description"],
                                              "asked": asked.get(pid)} for pid, p in pairs],
                                      os.environ.get("ANTHROPIC_API_KEY"))
    except Exception as e:
        print(f"[PRODUCT-CHAT] pick failed: {e}")
    if n:
        return _pc_apply_fix(user, pairs[n - 1][0], text, channel)
    _pc_actions[uid] = {"type": "pick_fix", "cands": [pid for pid, _ in pairs], "text": text, "at": time_module.time()}
    _pc_say(uid, "על איזה מוצר זה? כתוב את המספר:\n" + "\n".join(f"{i}. {p['name']}" for i, (_, p) in enumerate(pairs, 1)),
            channel=channel)

def _pc_apply_fix(user, pid, text, channel):
    """The correction goes to this product: as his answer when it's the one waiting for his answer."""
    conn = get_conn(); cur = conn.cursor()
    open_ = _pc_open_review(cur, user["user_id"])
    cur.close(); conn.close()
    if open_ and open_[1] == pid and _pc_review_text(user, text, text.lower().strip(" .!"), channel, force=True):
        return
    _pc_correct(user, pid, text, channel)

def _pc_product_info(cur, pid):
    cur.execute("""SELECT p.id, p.name, p.price, p.category_id, p.weight_grams, p.size_unit, p.units_per_package,
                          p.notes, p.barcode, p.image_url, p.hidden, p.pending_by, p.color_options
                   FROM Products p WHERE p.id = %s;""", (pid,))
    r = cur.fetchone()
    if not r:
        return None
    chain = _category_chain(cur, r[3]) if r[3] else []
    return {"id": r[0], "name": r[1], "price": float(r[2]), "category_id": r[3], "category": " > ".join(n for _, n in chain) or None,
            "weight": r[4], "unit": r[5] or "g", "units": r[6], "description": r[7] or "", "barcode": r[8],
            "image": r[9], "hidden": bool(r[10]), "pending": bool(r[11]), "colors": _colors(r[12])}

def _pc_size_text(p):
    parts = []
    if p.get("weight"):
        w = p["weight"]
        if p.get("unit") == "ml":
            parts.append(f"{w / 1000:g} ליטר" if w >= 1000 else f"{w} מ\"ל")
        else:
            parts.append(f"{w / 1000:g} ק\"ג" if w >= 1000 else f"{w} גרם")
    if p.get("units"):
        parts.append(f"{p['units']} יח' באריזה")
    return " · ".join(parts)

def _pc_card(p):
    lines = [f"📦 {p['name']}", f"💰 ₪{p['price']:.2f} באתר · ₪{invoice_ai.wolt_price_from_site(p['price']):.2f} בוולט",
             f"🗂 {p['category'] or 'בלי קטגוריה (צריך לבחור)'}"]
    if _pc_size_text(p):
        lines.append(f"⚖️ {_pc_size_text(p)}")
    if p.get("colors"):
        lines.append(f"🎨 צבעים לבחירה: {', '.join(p['colors'])}")
    lines.append(f"🔢 ברקוד: {p['barcode'] or 'לא נקרא'}")
    return "\n".join(lines)

_studio_warned = [0.0]

def _pc_clean_photo(data, with_redo=False):
    """(site url, wide url): the AI studio when it's set up (removes price stickers), else the local cut-out,
    else the photo as it is on a white square. with_redo: also returns the photo's state: False = clean;
    "redo" = the AI studio is down (e.g. out of credit), the photo is kept as it is (the local cut-out left hands
    in) and is cleaned again once it works; "raw" = the AI studio couldn't use this photo, a new one is needed."""
    import photo_studio, social
    out = None
    studio_failed = False
    if social.gemini_key():
        try:
            out = photo_studio.ai_process(data)
        except Exception as e:
            print(f"[PRODUCT-CHAT] AI studio failed, keeping the photo to clean later: {e}")
            studio_failed = out is None
            if any(w in str(e).lower() for w in ("credit", "prepayment", "billing", "quota", "(402)", "(429)")):
                _pc_warn_studio(str(e))
    if studio_failed and with_redo:
        url = _save_square_copy(data)
        return url, url[:-4] + "-wide.jpg", "redo"
    if out is None and photo_studio.available():
        try:
            out = photo_studio.process(data)
        except Exception as e:
            print(f"[PRODUCT-CHAT] local clean-up failed, using the photo as it is: {e}")
    if out is None:
        url = _save_square_copy(data)
        return (url, url[:-4] + "-wide.jpg") + ((False,) if with_redo else ())
    base = uuid.uuid4().hex
    with open(os.path.join(IMAGES_DIR, f"{base}.jpg"), "wb") as f:
        f.write(out["square"])
    with open(os.path.join(IMAGES_DIR, f"{base}-wide.jpg"), "wb") as f:
        f.write(out["wide"])
    if out.get("errors"):
        _pc_warn_photo(f"/images/{base}.jpg", out["errors"])
    state = "raw" if photo_studio.CHANGED in (out.get("errors") or []) else False
    return (f"/images/{base}.jpg", f"/images/{base}-wide.jpg") + ((state,) if with_redo else ())

def _pc_photo_ready(pid):
    """The product has a clean photo now. True when that was the last thing it waited for, and it went live."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""UPDATE Products SET hidden = FALSE, pending_by = NULL, photo_wait = NULL
                   WHERE id = %s AND photo_wait = 'only' AND pending_by IS NOT NULL RETURNING id;""", (pid,))
    live = bool(cur.fetchone())
    cur.execute("UPDATE Products SET photo_wait = NULL WHERE id = %s;", (pid,))
    conn.commit(); cur.close(); conn.close()
    return live

def _pc_warn_photo(url, errors):
    """The cleaned photo may differ from the real package (after two tries): the owner gets it to look at."""
    import photo_studio
    if photo_studio.CHANGED in errors:
        text = f"👀 לא הצלחתי לנקות תמונה של מוצר, ונשאר הצילום המקורי. כדאי לצלם שוב:\n{SITE_URL}{url}"
    else:
        lines = "\n".join(f"• {e}" for e in errors[:5])
        text = f"👀 בתמונה של מוצר אולי יש טעות בכיתוב. כדאי להציץ:\n{SITE_URL}{url}\nבצילום -> בתמונה:\n{lines}"
    try:
        _owner_alert(text, "👀 תמונה של מוצר לבדיקה")
    except Exception as e:
        print(f"[PRODUCT-CHAT] photo warning failed: {e}")

def _pc_warn_studio(err):
    """The AI studio (Google Gemini) is out of credit: photos aren't cleaned. The owner hears it on WhatsApp,
    at most every 3 hours. The photos are cleaned again by themselves once it works."""
    if time_module.time() - _studio_warned[0] < 3 * 3600 or not whatsapp_admin_number():
        return
    _studio_warned[0] = time_module.time()
    try:
        _owner_alert("⚠️ נגמר הקרדיט ב-Google AI Studio, ולכן התמונות של המוצרים לא מנוקות כרגע. "
                     "צריך להטעין ב-aistudio.google.com ← Billing. המוצרים עולים בינתיים עם התמונה המקורית, "
                     "ואחרי ההטענה התמונות ינוקו מחדש לבד.", "⚠️ נגמר הקרדיט בגוגל (תמונות)")
    except Exception as e:
        print(f"[PRODUCT-CHAT] studio warning failed: {e}")

def run_image_redo(limit=20):
    """Products that went up with the original photo while the AI studio was down: cleaned now, if it works.
    Only when the product still has that photo (not one someone changed since)."""
    import photo_studio, social
    if not social.gemini_key():
        return 0
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, image_url, image_redo FROM Products WHERE image_redo IS NOT NULL ORDER BY id LIMIT %s;", (limit,))
    rows = cur.fetchall(); cur.close(); conn.close()
    done = 0
    for pid, cur_url, src in rows:
        try:
            with open(os.path.join(IMAGES_DIR, os.path.basename(src)), "rb") as f:
                data = f.read()
        except OSError:
            data = None
        if data is None:
            conn = get_conn(); cur = conn.cursor()
            cur.execute("UPDATE Products SET image_redo = NULL WHERE id = %s;", (pid,)); conn.commit(); cur.close(); conn.close()
            continue
        try:
            out = photo_studio.ai_process(data)
        except Exception as e:
            print(f"[PHOTO-REDO] still failing, trying later: {e}")
            break                                    # still down: the next run tries again
        base = uuid.uuid4().hex
        with open(os.path.join(IMAGES_DIR, f"{base}.jpg"), "wb") as f:
            f.write(out["square"])
        with open(os.path.join(IMAGES_DIR, f"{base}-wide.jpg"), "wb") as f:
            f.write(out["wide"])
        conn = get_conn(); cur = conn.cursor()
        cur.execute("""UPDATE Products SET image_url = CASE WHEN image_url = %s THEN %s ELSE image_url END, image_redo = NULL
                       WHERE id = %s;""", (cur_url, f"/images/{base}.jpg", pid))
        conn.commit(); cur.close(); conn.close()
        done += 1
        if out.get("errors"):
            _pc_warn_photo(f"/images/{base}.jpg", out["errors"])
        if photo_studio.CHANGED not in (out.get("errors") or []) and _pc_photo_ready(pid):
            _audit(None, "product_chat_photo_ready", "product", pid, {"image": f"/images/{base}.jpg"})
            _pc_notify_owner(pid, "", f"/images/{base}-wide.jpg", auto=True)
    if done:
        print(f"[PHOTO-REDO] cleaned {done} photos again")
    return done

PC_EVENING_HOUR = 20

async def _pc_evening_loop():
    """Every 20 minutes: photos to clean again (the AI studio was down). Once a day at 20:00 Israel time: the
    owner gets the list of today's chat products that went up without a weight (it wasn't on the label)."""
    import asyncio
    from zoneinfo import ZoneInfo
    await asyncio.sleep(300)
    while True:
        try:
            await asyncio.get_event_loop().run_in_executor(None, run_image_redo)
            now = datetime.now(ZoneInfo("Asia/Jerusalem"))
            conn = get_conn(); cur = conn.cursor()
            sent = _setting_get(cur, "pc_size_list_day")
            cur.close(); conn.close()
            if now.hour >= PC_EVENING_HOUR and sent != now.date().isoformat():
                await asyncio.get_event_loop().run_in_executor(None, _pc_send_size_list, now.date().isoformat())
        except Exception as e:
            print(f"[PRODUCT-CHAT] evening loop error: {e}")
        await asyncio.sleep(1200)

def _pc_send_size_list(day):
    conn = get_conn(); cur = conn.cursor()
    _setting_set(cur, "pc_size_list_day", day); conn.commit()
    cur.execute("""SELECT id, name FROM Products WHERE size_missing AND weight_grams IS NULL AND units_per_package IS NULL
                     AND NOT hidden ORDER BY id;""")
    rows = cur.fetchall(); cur.close(); conn.close()
    if not rows:
        return
    lines = [f"⚖️ {len(rows)} מוצרים מהצ'אט עלו בלי משקל (הוא לא הופיע על התווית):"]
    lines += [f"• {wolt_sku(pid)} {name[:60]}" for pid, name in rows[:40]]
    if len(rows) > 40:
        lines.append(f"ועוד {len(rows) - 40}…")
    lines.append("אפשר להשלים באפליקציית המוצרים. מוצר שמשלימים לו משקל יוצא מהרשימה.")
    _owner_alert("\n".join(lines), "⚖️ מוצרים בלי משקל")

def _pc_suggest_image(pid, url, source=None):
    """Downloads the manufacturer's photo found for the barcode and keeps it as a suggestion on the product.
    The admin sees it in the staff app and picks it or not; the photo they took stays until then."""
    import urllib.parse
    try:
        data = _fetch_image(url)
        local = _save_image_bytes(data)
    except Exception as e:
        print(f"[PRODUCT-CHAT] manufacturer photo not saved ({url}): {e}")
        return
    host = urllib.parse.urlparse(str(source or url)).hostname or ""
    src = (host[4:] if host.startswith("www.") else host) or str(source or "")[:120]
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE Products SET suggested_image = %s, suggested_image_source = %s WHERE id = %s;", (local, src[:200], pid))
    conn.commit(); cur.close(); conn.close()
    _pc_send_suggested_image(pid, local, src[:200])

class SuggestedImageBody(BaseModel):
    use: bool      # True: the product gets the suggested photo; False: keep ours and drop the suggestion

def _apply_suggested_image(product_id, use, actor):
    """Puts the suggested manufacturer photo on the product (use=True) or drops the suggestion.
    Returns the product's photo after it, or None when there was no suggestion (already decided)."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT suggested_image, suggested_image_source, image_url FROM Products WHERE id = %s;", (product_id,))
    r = cur.fetchone()
    if not r or not r[0]:
        cur.close(); conn.close()
        return None
    if use:
        cur.execute("""UPDATE Products SET image_url = %s, image_credit = %s, suggested_image = NULL, suggested_image_source = NULL
                       WHERE id = %s;""", (r[0], f"תמונה: {r[1]}" if r[1] else None, product_id))
    else:
        cur.execute("UPDATE Products SET suggested_image = NULL, suggested_image_source = NULL WHERE id = %s;", (product_id,))
    conn.commit(); cur.close(); conn.close()
    _audit(actor, "product_suggested_image", "product", product_id, {"used": use, "was": r[2], "source": r[1]})
    return r[0] if use else (r[2] or "")

@app.post("/api/admin/products/{product_id}/suggested-image")
def admin_suggested_image(product_id: int, body: SuggestedImageBody, sess: dict = Depends(require_admin)):
    img = _apply_suggested_image(product_id, body.use, sess)
    if img is None:
        raise HTTPException(status_code=404, detail="אין תמונה מוצעת למוצר הזה")
    return {"ok": True, "image": img}

def _pc_send_suggested_image(pid, local, src):
    """WhatsApp to the owner: the manufacturer photo with two buttons, so she decides right there."""
    to = whatsapp_admin_number()
    if not to or not _wa_configured():
        return False
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT name FROM Products WHERE id = %s;", (pid,)); r = cur.fetchone(); cur.close(); conn.close()
    if not r:
        return False
    text = (f"🖼 מצאתי תמונה של היצרן{(' (' + src + ')') if src else ''} עבור:\n{r[0]}\n\n"
            "להחליף אליה את התמונה שצילמו? אם לא תבחרי, נשארת התמונה שלנו (וההצעה מחכה גם באפליקציית המוצרים).")
    body = {"messaging_product": "whatsapp", "to": to, "type": "interactive", "interactive": {
        "type": "button",
        "header": {"type": "image", "image": {"link": SITE_URL + local}},
        "body": {"text": text[:1000]},
        "action": {"buttons": [{"type": "reply", "reply": {"id": f"sugimg:use:{pid}", "title": "✅ להחליף"}},
                               {"type": "reply", "reply": {"id": f"sugimg:skip:{pid}", "title": "להשאיר את שלנו"}}]}}}
    try:
        _wa_request("POST", f"{WA_GRAPH}/{os.environ['WHATSAPP_PHONE_NUMBER_ID']}/messages", body)
        _log_notify("whatsapp", to[-4:].rjust(len(to), "•"), "תמונת יצרן מוצעת: " + r[0][:40], True)
        return True
    except Exception as e:
        detail = e.read().decode("utf-8", "replace")[:200] if hasattr(e, "read") else str(e)[:200]
        print(f"[WHATSAPP] suggested photo not sent: {detail}")
        _log_notify("whatsapp", to[-4:].rjust(len(to), "•"), "תמונת יצרן מוצעת: " + r[0][:40], False, detail)
        return False

# --- Search words: other names customers search by, for every product ---
SEARCH_TERMS_AUTO_KEY = "search_terms_auto"     # set once the owner filled the catalogue: new products get theirs too
_terms_job = {"running": False, "done": 0, "total": 0, "error": None}
_terms_lock = threading.Lock()

def run_search_terms_fill(max_products=None):
    """Writes search words for products that have none yet, ~30 per AI call. Stops on the first AI error."""
    with _terms_lock:
        if _terms_job["running"]:
            return
        _terms_job.update(running=True, done=0, error=None)
    try:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ה-AI לא מוגדר בשרת (ANTHROPIC_API_KEY)")
        import product_chat
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM Products WHERE search_terms IS NULL AND category_id IS NOT NULL;")
        _terms_job["total"] = min(cur.fetchone()[0], max_products or 10**9)
        skipped = [0]
        while _terms_job["done"] < _terms_job["total"]:
            cur.execute("""SELECT p.id, p.name, c.name, p.notes FROM Products p LEFT JOIN Categories c ON c.id = p.category_id
                           WHERE p.search_terms IS NULL AND p.category_id IS NOT NULL AND p.id <> ALL(%s)
                           ORDER BY p.hidden, p.id LIMIT 30;""", (skipped,))
            rows = cur.fetchall()
            if not rows:
                break
            got = product_chat.search_terms_batch(
                [{"id": r[0], "name": r[1], "category": r[2], "description": (r[3] or "")[:300]} for r in rows], api_key)
            for r in rows:
                if r[0] in got:
                    cur.execute("UPDATE Products SET search_terms = %s WHERE id = %s AND search_terms IS NULL;",
                                (_search_terms(got[r[0]], r[1]), r[0]))
                else:
                    skipped.append(r[0])     # the AI left it out: try again next time
            conn.commit()
            _terms_job["done"] += len(rows)
        cur.close(); conn.close()
    except Exception as e:
        _terms_job["error"] = str(e)
        print(f"[SEARCH-TERMS] {e}")
    finally:
        _terms_job["running"] = False

@app.post("/api/admin/search-terms/fill")
def admin_search_terms_fill(sess: dict = Depends(require_admin)):
    """Fills search words for every product that has none (in the background), and from now on for new ones."""
    conn = get_conn(); cur = conn.cursor()
    _setting_set(cur, SEARCH_TERMS_AUTO_KEY, "1"); conn.commit(); cur.close(); conn.close()
    threading.Thread(target=run_search_terms_fill, daemon=True).start()
    _audit(sess, "search_terms_fill", "products", None, None)
    return {"ok": True}

@app.get("/api/admin/search-terms/status")
def admin_search_terms_status(sess: dict = Depends(require_admin)):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""SELECT COUNT(*) FILTER (WHERE search_terms IS NOT NULL AND search_terms <> ''),
                          COUNT(*) FILTER (WHERE search_terms IS NULL) FROM Products WHERE category_id IS NOT NULL;""")
    have, missing = cur.fetchone(); cur.close(); conn.close()
    return {**_terms_job, "with_terms": have, "missing": missing}

async def _search_terms_loop():
    """Products added any other way (the add form, invoices, Wolt) get their search words a few times a day,
    once the owner turned it on with the first fill."""
    import asyncio
    await asyncio.sleep(400)
    while True:
        try:
            conn = get_conn(); cur = conn.cursor()
            on = _setting_get(cur, SEARCH_TERMS_AUTO_KEY) == "1"; cur.close(); conn.close()
            if on and os.environ.get("ANTHROPIC_API_KEY"):
                await asyncio.get_event_loop().run_in_executor(None, run_search_terms_fill, 300)
        except Exception as e:
            print(f"[SEARCH-TERMS] loop error: {e}")
        await asyncio.sleep(6 * 3600)

def _pc_distinct_name(name, photos, api_key):
    """Two different products never share one name: when the name is taken, the AI adds what differs (by the
    photos of both). If it's the very same product or the check fails, the name stays as it was."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, name, image_url FROM Products WHERE lower(name) = lower(%s) ORDER BY hidden, id DESC LIMIT 1;", (name,))
    r = cur.fetchone(); cur.close(); conn.close()
    if not r:
        return name
    other_photo = None
    try:
        if r[2] and r[2].startswith("/images/"):
            with open(os.path.join(IMAGES_DIR, os.path.basename(r[2])), "rb") as f:
                other_photo = f.read()
    except OSError:
        pass
    try:
        out = product_chat.distinct_name(photos, name, r[1], other_photo, api_key)
    except Exception as e:
        print(f"[PRODUCT-CHAT] distinct name check failed: {e}")
        return name
    new = " ".join(str(out.get("name") or "").split())[:300]
    if out.get("same_product") or not new or new.lower() == name.lower():
        return name
    print(f"[PRODUCT-CHAT] name taken by product {r[0]}, renamed: {name} -> {new}")
    return new

def _pc_find_barcode(cur, bc):
    if not bc:
        return None
    cur.execute("SELECT id FROM Products WHERE barcode = ANY(%s) ORDER BY hidden, id LIMIT 1;", (list(_barcode_variants(bc)),))
    r = cur.fetchone()
    return r[0] if r else None

def _pc_already_there(user, draft_id, pid, price, channel):
    """The barcode is already in the shop: nothing is added twice. A different price is offered as an update."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE product_chat_drafts SET status = 'done', product_id = %s, created_new = FALSE, updated_at = NOW() WHERE id = %s;", (pid, draft_id))
    conn.commit(); cur.close(); conn.close()
    _pc_tell_existing(user, pid, price, channel, draft_id=draft_id)

PC_LOOKUP_CACHE_DAYS = 90

def _pc_barcode_siblings(barcode):
    """Names of products already in the shop with this barcode (a series sharing one barcode)."""
    if not barcode:
        return []
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT name FROM Products WHERE barcode = ANY(%s) ORDER BY id DESC LIMIT 12;", (list(_barcode_variants(barcode)),))
    names = [r[0] for r in cur.fetchall()]
    cur.close(); conn.close()
    return names

def _pc_web_lookup_cached(barcode, api_key):
    """The web lookup, searched once per barcode (also "not found", so it isn't searched again for 90 days)."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT result FROM barcode_lookups WHERE barcode = %s AND at > NOW() - make_interval(days => %s);",
                (barcode, PC_LOOKUP_CACHE_DAYS))
    r = cur.fetchone(); cur.close(); conn.close()
    if r:
        return json.loads(r[0]) if r[0] else None
    try:
        web = product_chat.web_lookup(barcode, api_key)
    except Exception as e:
        print(f"[PRODUCT-CHAT] web lookup failed: {e}")
        return None                       # an error isn't cached: it's tried again next time
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""INSERT INTO barcode_lookups (barcode, result) VALUES (%s, %s)
                   ON CONFLICT (barcode) DO UPDATE SET result = EXCLUDED.result, at = NOW();""",
                (barcode, json.dumps(web, ensure_ascii=False) if web else None))
    conn.commit(); cur.close(); conn.close()
    return web

def _pc_process(draft_id, user, channel):
    uid = user["user_id"]
    product_chat.track_start()
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT photos, barcode, price, hint, force_new FROM product_chat_drafts WHERE id = %s;", (draft_id,))
        photos_json, barcode, price, hint, force_new = cur.fetchone()
        price = float(price)
        photos = []
        for u in json.loads(photos_json or "[]"):
            with open(os.path.join(IMAGES_DIR, os.path.basename(u)), "rb") as f:
                photos.append(f.read())
        existing = None if force_new or not _pc_match(user) else _pc_find_barcode(cur, barcode)
        cur.close(); conn.close()
        if existing:
            return _pc_already_there(user, draft_id, existing, price, channel)
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ה-AI לא מוגדר בשרת (ANTHROPIC_API_KEY)")
        conn = get_conn(); cur = conn.cursor()
        cur.execute("""SELECT p.name, c.name FROM Products p JOIN Categories c ON c.id = p.category_id
                       WHERE NOT p.hidden ORDER BY p.id DESC LIMIT 40;""")
        examples = [f"{n} — {c}" for n, c in cur.fetchall()]
        cur.close(); conn.close()
        categories = _flat_categories()
        siblings = _pc_barcode_siblings(barcode)
        web = None
        if barcode and PC_WEB_LOOKUP and not siblings:
            # The name stores use for this barcode, so customers who search for it find it. A barcode that's
            # already in the shop is a series (colours / mixes): the photo names it, no search needed.
            web = _pc_web_lookup_cached(barcode, api_key)
        ai = product_chat.analyze(photos, price, hint, categories, examples, api_key, web=web, siblings=siblings)
        barcode = barcode or ai.get("barcode")
        conn = get_conn(); cur = conn.cursor()
        existing = None if force_new or not _pc_match(user) else _pc_find_barcode(cur, barcode)
        cur.close(); conn.close()
        if existing:
            return _pc_already_there(user, draft_id, existing, price, channel)
        url, wide, redo = _pc_clean_photo(photos[ai["product_photo_index"]], with_redo=True)
        name = " ".join(str(ai.get("name") or "").split())[:300] or "מוצר חדש"
        name = _pc_distinct_name(name, photos, api_key)
        unit = ai.get("size_unit")
        weight = int(round(ai["size_amount"])) if unit in ("g", "ml") and ai.get("size_amount") else None
        cat_ids = [c for c in (ai.get("category_id"), ai.get("second_category_id")) if c]
        is_admin = user.get("role") == "admin"
        who = (user.get("name") or "צ'אט")[:100]
        conn = get_conn(); cur = conn.cursor()
        _m, _how, cands = _match_line({"suggested_name": name}, _load_catalog(cur), {}, {})
        if _pc_match(user) and _m and barcode and not _m.get("barcode") and not force_new:
            # The same product is already in the shop without a barcode: add the barcode to it, not a copy
            cur.close(); conn.close()
            _pc_attach(user, draft_id, _m["id"], barcode, json.loads(photos_json or "[]"), channel)
            if abs(price - _m["price"]) >= 0.01:
                _pc_actions[uid].update(type="update_price", price=price, at=time_module.time())
                _pc_say(uid, f"באתר הוא ב-₪{_m['price']:.2f}. לעדכן את המחיר ל-₪{price:.2f}? כתוב \"כן\"", product_id=_m["id"], channel=channel)
            return
        maybe = cands[0] if _pc_match(user) and cands and cands[0]["score"] >= 0.7 else None
        review_reasons = _pc_review_reasons(ai, name, price, barcode, cat_ids, maybe, is_admin)
        needs_review = bool(review_reasons)
        photo_wait = ("also" if needs_review else "only") if redo else None
        waits = needs_review or bool(photo_wait)
        colors = _colors(ai.get("colors") or [])
        cur.execute("""INSERT INTO Products (name, category_id, price, stock_quantity, weight_grams, units_per_package, image_url, notes,
                                             barcode, size_unit, hidden, pending_by, color_options, search_terms,
                                             size_missing, image_redo, photo_wait, created_by)
                       VALUES (%s,%s,%s,100,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id;""",
                    (name, cat_ids[0] if cat_ids else None, price, weight, ai.get("units_per_package"), url,
                     _with_color_note((ai.get("description") or "").strip()[:900], colors), barcode,
                     unit if unit in ("g", "ml") else _unit_from_name(name), waits, who if waits else None,
                     _colors_json(colors), _search_terms(ai.get("search_terms") or [], name),
                     bool(ai.get("only_size_missing")) and not weight and not ai.get("units_per_package"),
                     json.loads(photos_json or "[]")[ai["product_photo_index"]] if redo == "redo" else None, photo_wait,
                     user.get("user_id")))
        pid = cur.fetchone()[0]
        for c in cat_ids:
            cur.execute("INSERT INTO product_categories (product_id, category_id) VALUES (%s, %s) ON CONFLICT DO NOTHING;", (pid, c))
        asks = [r["ask"] for r in review_reasons if r.get("ask")]
        he_answers = bool(asks) and all(r.get("ask") for r in review_reasons)   # he can fill it all in himself
        cur.execute("""UPDATE product_chat_drafts SET status = 'done', product_id = %s, created_new = TRUE, review = %s, updated_at = NOW()
                       WHERE id = %s;""", (pid, json.dumps(review_reasons, ensure_ascii=False) if asks else None, draft_id))
        conn.commit()
        if web and web.get("image") and not web.get("variants"):
            # a manufacturer / importer photo: only offered to the admin, never put on the product by itself
            threading.Thread(target=_pc_suggest_image, args=(pid, web["image"], web.get("image_source") or web.get("source")),
                             daemon=True).start()
        p = _pc_product_info(cur, pid)
        cur.close(); conn.close()
        texts = [r["text"] for r in review_reasons]
        self_owner = channel == "whatsapp" and _pc_is_owner_phone(user)
        _audit(user, "product_chat_create", "product", pid, {"name": name, "price": price, "confidence": ai.get("confidence"),
                                                              "auto_approved": not is_admin and not waits, "photo_wait": redo or None,
                                                              "review_reasons": texts, "cost_usd": product_chat.track_total(),
                                                              "web_lookup": bool(web), "shared_barcode": bool(siblings)})
        retake = "📷 התמונה לא מספיק טובה. כתוב \"לעדכן\" ואת שם המוצר, ושלח צילום חדש: כל המוצר מלפנים, ישר ובלי לחתוך."
        if not needs_review and photo_wait:
            msg = ("⏸️ שמרתי, אבל המוצר עוד לא באתר.\n" + _pc_card(p) + "\n\n"
                   + (retake + " אחרי זה הוא יעלה לבד." if redo == "raw" else
                      "📷 התמונה עוד לא נוקתה. ברגע שהיא תהיה מוכנה, המוצר יעלה לאתר לבד.") + " \"בטל\" מוחק אותו.")
        elif not needs_review:
            msg = "✅ נוסף לאתר!\n" + _pc_card(p)
            if ai.get("note"):
                msg += f"\n\n📝 {ai['note']}"
            msg += "\n\nמשהו לא נכון? כתוב לי מה לתקן (למשל \"המשקל 500 גרם\"). \"בטל\" מוריד אותו מהאתר."
            if self_owner:
                # one message for her instead of two: the Wolt details go in the bot's answer
                msg += "\n\n" + "\n".join(["לוולט:"] + _pc_wolt_lines(p)[2:])
        elif asks:
            msg = ("⏸️ שמרתי, אבל המוצר עוד לא באתר. צריך ממך עוד פרט" + ("ים" if len(asks) > 1 else "") + ":\n" + _pc_card(p)
                   + "\n\n" + "\n\n".join(asks) + ("\n\n" + retake if redo == "raw" else "")
                   + "\n\nכשתשלים, הוא יעלה לאתר לבד. \"בטל\" מוחק אותו.")
        else:
            msg = "✅ נשמר! הוא יופיע באתר אחרי שהמנהלת תאשר.\n" + _pc_card(p)
        _pc_say(uid, msg, image_url=wide if self_owner and not waits else url, product_id=pid, channel=channel)
        if he_answers:
            # The owner hears why it's waiting (WhatsApp + email), and again once he completes it
            threading.Thread(target=_pc_notify_owner, args=(pid, who, wide, ai.get("note"), maybe),
                             kwargs={"reasons": texts, "waiting_for": who, "whatsapp": not self_owner}, daemon=True).start()
        else:
            threading.Thread(target=_pc_notify_owner, args=(pid, who, wide, ai.get("note"), maybe),
                             kwargs={"reasons": texts, "auto": not is_admin and not waits, "whatsapp": not self_owner,
                                     "photo_wait": redo if photo_wait == "only" else None},
                             daemon=True).start()
    except Exception as e:
        print(f"[PRODUCT-CHAT] draft {draft_id} failed: {e}")
        conn = get_conn(); cur = conn.cursor()
        cur.execute("UPDATE product_chat_drafts SET status = 'failed', error = %s, updated_at = NOW() WHERE id = %s;", (str(e)[:300], draft_id))
        conn.commit(); cur.close(); conn.close()
        reason = str(e) if isinstance(e, RuntimeError) else "תקלה זמנית"
        _pc_say(uid, f"❌ לא הצלחתי להוסיף את המוצר ({reason}). אפשר לשלוח את התמונות והמחיר שוב.", channel=channel)
        if reason == product_chat.NO_CREDIT:
            _pc_warn_no_credit(user)

_pc_credit_warned = [0.0]

def _pc_warn_no_credit(user):
    """The AI account ran out of credit: every product fails until it's topped up. The owner hears it on
    WhatsApp (at most once an hour), unless she's the one writing to the bot."""
    if time_module.time() - _pc_credit_warned[0] < 3600 or _pc_is_owner_phone(user) or not whatsapp_admin_number():
        return
    _pc_credit_warned[0] = time_module.time()
    try:
        _owner_alert("⚠️ נגמר הקרדיט בחשבון ה-AI (Anthropic), ולכן הבוט לא מצליח להוסיף מוצרים. "
                     "צריך להטעין ב-console.anthropic.com ← Billing. אחרי זה לשלוח את המוצרים שנכשלו שוב.", "⚠️ נגמר הקרדיט ב-AI")
    except Exception as e:
        print(f"[PRODUCT-CHAT] credit warning failed: {e}")

PC_AUTO_APPROVE = os.environ.get("PRODUCT_CHAT_AUTO_APPROVE", "1").strip().lower() not in ("0", "false", "no", "off")

def _pc_review_reasons(ai, name, price, barcode, cat_ids, maybe, is_admin):
    """What has to be checked before a product from the chat goes live: [{"code", "text", "ask"}].
    Empty = it goes live right away. An admin's products go live when they have a category; an employee's
    only when the automatic check finds nothing (and auto-approve is on). "ask" is the question the bot sends
    him; once he answers all of them the product goes live by itself. Codes without "ask" wait for the owner."""
    reasons = []
    if not cat_ids:
        reasons.append({"code": "category", "text": "לא מצאתי קטגוריה מתאימה",
                        "ask": "🗂 לא מצאתי לו קטגוריה. לאיזו קטגוריה הוא שייך? (למשל \"קטגוריה: סוכריות\")"})
    if is_admin:
        return reasons
    if not PC_AUTO_APPROVE:
        return reasons + [{"code": "off", "text": "אישור אוטומטי כבוי", "ask": None}]
    if (ai.get("confidence") != "high" or ai.get("needs_review")) and not ai.get("only_size_missing"):
        # Only the weight missing doesn't hold it: it goes live and is on the owner's evening list
        what = ai.get("note") or "חלק מהפרטים לא היו ברורים לי בתמונה"
        reasons.append({"code": "ai", "text": f"ה-AI לא היה בטוח: {what}",
                        "ask": f"🔎 {what}\nכתוב לי את הפרטים הנכונים (למשל \"השם: ...\", \"משקל 200 גרם\"), או \"נכון\" אם הכול בסדר."})
    if not name or name == "מוצר חדש":
        reasons.append({"code": "name", "text": "לא זוהה שם למוצר", "ask": "📝 לא הצלחתי לקרוא את שם המוצר. איך קוראים לו? (למשל \"השם: ...\")"})
    if not (1 <= price <= 1500):
        reasons.append({"code": "price", "text": f"מחיר חריג (₪{price:.2f})",
                        "ask": f"💰 המחיר ₪{price:.2f} נראה לי חריג. הוא נכון? כתוב \"נכון\" או את המחיר הנכון."})
    # Same name with another barcode is fine (another colour or flavour); without a barcode we can't tell.
    if maybe and not barcode:
        reasons.append({"code": "dup", "text": f"אולי כפילות של \"{maybe['name']}\" (אין ברקוד להשוואה)",
                        "ask": f"👀 יש כבר באתר מוצר דומה: \"{maybe['name']}\". זה מוצר אחר? כתוב \"מוצר אחר\". אם זה אותו מוצר, כתוב \"בטל\"."})
    return reasons

PC_OTHER_WORDS = ("מוצר אחר", "זה אחר", "זה מוצר אחר", "לא אותו", "שונה", "אחר")
PC_OK_WORDS = {"נכון", "בסדר", "הכל בסדר", "הכול בסדר", "תקין", "הכל נכון", "הכול נכון", "כן", "כן נכון", "אישור", "מאשר", "👍"}

def _pc_open_review(cur, uid):
    """The product of his that waits for his answers: (draft id, product id, reasons), or None."""
    cur.execute("""SELECT d.id, d.product_id, d.review FROM product_chat_drafts d JOIN Products p ON p.id = d.product_id
                   WHERE d.user_id = %s AND d.status = 'done' AND d.created_new AND d.review IS NOT NULL
                     AND p.pending_by IS NOT NULL AND d.updated_at > NOW() - INTERVAL '2 days'
                   ORDER BY d.id DESC LIMIT 1;""", (uid,))
    r = cur.fetchone()
    return (r[0], r[1], json.loads(r[2])) if r else None

def _pc_review_text(user, text, low, channel, force=False):
    """His answer about a product that waits for details. False = not about it.
    force: the message was already found to be about it (see _pc_pick_text)."""
    uid = user["user_id"]
    conn = get_conn(); cur = conn.cursor()
    open_ = _pc_open_review(cur, uid)
    d = _pc_draft(cur, uid, channel, create=False)
    cur.close(); conn.close()
    if not open_ or (d and (d["photos"] or d["price"] is not None) and not force) or low in PC_CANCEL_WORDS:
        return False
    draft_id, pid, reasons = open_
    codes = {r["code"] for r in reasons}
    if _pc_price(text) is not None and "price" not in codes and not re.search(r"[א-ת]{3,}", re.sub(r"מחיר|שקלים|שקל", "", text)):
        return False                               # a bare price starts the next product
    resolved = set()
    if any(w == low or low.startswith(w) for w in PC_OTHER_WORDS):
        resolved.add("dup")
    if low in PC_OK_WORDS:
        resolved |= {"price", "ai"}
    if resolved:
        _pc_review_update(user, draft_id, pid, reasons, resolved, channel)
        return True
    def correct_then_check():
        conn = get_conn(); cur = conn.cursor()
        before = _pc_product_info(cur, pid)
        cur.close(); conn.close()
        changed = _pc_correct(user, pid, text, channel)
        if not changed:
            return
        conn = get_conn(); cur = conn.cursor()
        after = _pc_product_info(cur, pid)
        cur.close(); conn.close()
        done = {"ai"}
        if after["category_id"]:
            done.add("category")
        if after["name"] != before["name"] and after["name"] not in ("", "מוצר חדש"):
            done.add("name")
        if after["price"] != before["price"] and 1 <= after["price"] <= 1500:
            done.add("price")
        _pc_review_update(user, draft_id, pid, reasons, done, channel)
    threading.Thread(target=correct_then_check, daemon=True).start()
    return True

def _pc_review_update(user, draft_id, pid, reasons, resolved, channel):
    """Drops what he answered; when nothing he can answer is left, the product goes live."""
    uid = user["user_id"]
    left = [r for r in reasons if r["code"] not in resolved]
    photo_left = None
    conn = get_conn(); cur = conn.cursor()
    live = not left
    if live:
        # With a photo that isn't clean yet it keeps waiting, now only for the photo
        cur.execute("""UPDATE Products SET hidden = (photo_wait IS NOT NULL), pending_by = CASE WHEN photo_wait IS NULL THEN NULL ELSE pending_by END,
                              photo_wait = CASE WHEN photo_wait IS NULL THEN NULL ELSE 'only' END
                       WHERE id = %s AND pending_by IS NOT NULL RETURNING photo_wait, image_redo;""", (pid,))
        r = cur.fetchone()
        live = bool(r) and not r[0]
        photo_left = bool(r and r[0]) and ("redo" if r[1] else "raw")
        cur.execute("UPDATE product_chat_drafts SET review = NULL, updated_at = NOW() WHERE id = %s;", (draft_id,))
    else:
        cur.execute("UPDATE product_chat_drafts SET review = %s, updated_at = NOW() WHERE id = %s;", (json.dumps(left, ensure_ascii=False), draft_id))
    conn.commit()
    p = _pc_product_info(cur, pid)
    cur.close(); conn.close()
    if live:
        _audit(user, "product_chat_completed", "product", pid, {"name": p["name"]})
        _pc_say(uid, "✅ תודה! עכשיו הכול ברור והמוצר עלה לאתר:\n" + _pc_card(p), image_url=p["image"], product_id=pid, channel=channel)
        wide = (p["image"] or "")[:-4] + "-wide.jpg" if p["image"] else None
        threading.Thread(target=_pc_notify_owner, args=(pid, user.get("name") or "", wide),
                         kwargs={"reasons": [], "auto": True}, daemon=True).start()
        return
    asks = [r["ask"] for r in left if r.get("ask")]
    if photo_left:
        _pc_say(uid, "תודה 👍 הפרטים מלאים. " + ("המוצר יעלה לאתר לבד ברגע שהתמונה תהיה נקייה." if photo_left == "redo" else
                "חסרה רק תמונה טובה: כתוב \"לעדכן\" ואת שם המוצר, ושלח צילום של כל המוצר מלפנים."), product_id=pid, channel=channel)
    elif asks:
        _pc_say(uid, ("תודה 👍 עוד דבר אחד לפני שהמוצר עולה:\n" if len(asks) == 1 else "תודה 👍 עוד כמה דברים לפני שהמוצר עולה:\n")
                + "\n\n".join(asks), product_id=pid, channel=channel)
    else:
        _pc_say(uid, "תודה 👍 המוצר יעלה לאתר אחרי שהמנהלת תאשר.", product_id=pid, channel=channel)

def _pc_wolt_lines(p):
    sku = wolt_sku(p["id"])
    lines = [f"מוצר חדש נוסף מהצ'אט. כל מה שצריך לוולט:",
             f"שם: {p['name']}",
             f"תיאור: {p['description'] or '-'}",
             f"מחיר בוולט: ₪{invoice_ai.wolt_price_from_site(p['price']):.2f} (באתר ₪{p['price']:.2f})",
             f"מק\"ט (SKU): {sku}",
             f"ברקוד: {p['barcode'] or '-'}",
             f"קטגוריה: {p['category'] or '-'}"]
    if _pc_size_text(p):
        lines.append(f"גודל: {_pc_size_text(p)}")
    return lines

def _pc_notify_owner(pid, who, wide_url, note=None, maybe=None, reasons=None, auto=False, waiting_for=None, whatsapp=True, photo_wait=None):
    """Push, and WhatsApp with the Wolt-sized photo when it's set up (email only when WhatsApp isn't).
    waiting_for: the bot asked that person to complete details; it goes live by itself once they answer.
    photo_wait: only a clean photo is missing: "redo" (cleaned by itself later) or "raw" (needs a new photo)."""
    conn = get_conn(); cur = conn.cursor()
    p = _pc_product_info(cur, pid)
    cur.execute("SELECT email FROM users WHERE role = 'admin' AND active AND email IS NOT NULL;")
    emails = [r[0] for r in cur.fetchall()]
    cur.close(); conn.close()
    if not p:
        return
    title = ("⏳ מוצר מהצ'אט מחכה לפרטים" if waiting_for else "🆕 מוצר חדש מהצ'אט" + ("" if not p["pending"] else " מחכה לתמונה" if photo_wait else " מחכה לאישור"))
    try:
        push_to_admins(title, f"{who}: {p['name'][:60]} · ₪{p['price']:.2f}", "/app#pending" if p["pending"] else "/wolt-helper")
    except Exception as e:
        print(f"[PRODUCT-CHAT] push failed: {e}")
    lines = _pc_wolt_lines(p)
    if waiting_for and p["pending"]:
        lines[0] = "מוצר חדש מהצ'אט מחכה להשלמת פרטים:"
        lines.insert(1, f"⏳ המוצר עוד לא באתר: ביקשתי מ{waiting_for} להשלים פרטים. כשישלים, הוא יעלה לבד ותקבלי הודעה. "
                        "אפשר גם לאשר או לתקן בעצמך באפליקציית המוצרים.")
        for i, r in enumerate(reasons or []):
            lines.insert(2 + i, f"• מה לא ברור: {r}")
    elif p["pending"] and photo_wait:
        lines[0] = "מוצר חדש מהצ'אט מחכה לתמונה נקייה:"
        lines.insert(1, "⏳ המוצר עוד לא באתר. " + ("הוא יעלה לבד ברגע שהתמונה תנוקה, ותקבלי הודעה." if photo_wait == "redo" else
                        "צריך צילום חדש, וביקשתי אותו ממי שהעלה.") + " אפשר גם לאשר אותו כבר עכשיו באפליקציית המוצרים.")
    elif p["pending"]:
        lines.insert(1, "⏳ המוצר מחכה לאישור שלך באפליקציית המוצרים לפני שהוא מופיע באתר.")
        for i, r in enumerate(reasons or []):
            lines.insert(2 + i, f"• למה לבדוק: {r}")
    elif auto:
        lines.insert(1, "✔️ הבדיקה האוטומטית עברה והמוצר כבר באתר.")
    if note:
        lines.append(f"הערה: {note}")
    if maybe:
        lines.append(f"⚠️ אולי כפילות של: {maybe['name']}")
    lines.append("התמונה בגודל של וולט (16:9) מצורפת.")
    attachments = []
    try:
        with open(os.path.join(IMAGES_DIR, os.path.basename(wide_url or "")), "rb") as f:
            attachments.append((f"wolt-{wolt_sku(pid)}.jpg", f.read()))
    except OSError:
        pass
    # WhatsApp (or the bot's own reply to her) already carries the details and the Wolt photo: no email then
    for to in ([] if _owner_on_whatsapp() else emails):
        _send_order_email(to, ("מחכה לפרטים: " if waiting_for else "מוצר חדש: ") + p['name'][:60], lines, f"{SITE_URL}/wolt-helper", button="לעוזר הוולט",
                          attachments=attachments or None)
    if whatsapp and whatsapp_admin_number():
        send_whatsapp(whatsapp_admin_number(), "\n".join(lines[:-1]), wide_url)

def _pc_correct(user, pid, text, channel, notify=False):
    uid = user["user_id"]
    try:
        conn = get_conn(); cur = conn.cursor()
        p = _pc_product_info(cur, pid)
        cur.close(); conn.close()
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not p or not api_key:
            _pc_say(uid, PC_HELP, channel=channel)
            return False
        out = product_chat.correction({k: p[k] for k in ("name", "price", "category", "weight", "unit", "units", "description", "barcode", "colors")},
                                      text, _flat_categories(), api_key)
        if not out.get("is_correction"):
            _pc_say(uid, out.get("reply") or PC_HELP, channel=channel)
            return False
        sets, vals = [], []
        if out.get("name"):
            sets.append("name = %s"); vals.append(" ".join(out["name"].split())[:300])
        if out.get("price") and 0 < out["price"] < 10000:
            sets.append("price = %s"); vals.append(round(float(out["price"]), 2))
        if out.get("size_unit") == "none":
            sets.append("weight_grams = NULL")
        elif out.get("size_amount"):
            sets.append("weight_grams = %s"); vals.append(int(round(out["size_amount"])))
            if out.get("size_unit") in ("g", "ml"):
                sets.append("size_unit = %s"); vals.append(out["size_unit"])
        if out.get("units_per_package"):
            sets.append("units_per_package = %s"); vals.append(int(out["units_per_package"]))
        new_colors = _colors(out["colors"]) if isinstance(out.get("colors"), list) else None
        if out.get("description") or new_colors:
            sets.append("notes = %s"); vals.append(_with_color_note((out.get("description") or p["description"]).strip()[:900], new_colors))
        if new_colors is not None:
            sets.append("color_options = %s"); vals.append(_colors_json(new_colors))
        if out.get("category_id"):
            sets.append("category_id = %s"); vals.append(out["category_id"])
        bc = "".join(ch for ch in str(out.get("barcode") or "") if ch.isdigit())
        if 8 <= len(bc) <= 14 and bc != (p.get("barcode") or ""):
            # he typed the right barcode (the photo was read wrong, or belonged to the previous product)
            sets.append("barcode = %s"); vals.append(bc)
        conn = get_conn(); cur = conn.cursor()
        if sets:
            cur.execute(f"UPDATE Products SET {', '.join(sets)} WHERE id = %s;", vals + [pid])
        if out.get("category_id"):
            cur.execute("DELETE FROM product_categories WHERE product_id = %s;", (pid,))
            cur.execute("INSERT INTO product_categories (product_id, category_id) VALUES (%s, %s) ON CONFLICT DO NOTHING;", (pid, out["category_id"]))
        conn.commit()
        p = _pc_product_info(cur, pid)
        cur.close(); conn.close()
        _audit(user, "product_chat_fix", "product", pid, {"text": text[:200]})
        _pc_say(uid, (out.get("reply") or "תיקנתי ✅") + "\n" + _pc_card(p)
                + ("\n\nהכול תקין? כתוב \"סיום\". אפשר גם לשלוח עוד שינוי." if notify else ""), product_id=pid, channel=channel)
        changed = bool(sets) or bool(out.get("category_id"))
        if notify and sets:
            threading.Thread(target=_pc_notify_update, args=(pid, user.get("name") or "", f"\"{text[:80]}\""), daemon=True).start()
        return changed
    except Exception as e:
        print(f"[PRODUCT-CHAT] correction failed: {e}")
        _pc_say(uid, "❌ לא הצלחתי לתקן כרגע. אפשר לכתוב שוב בעוד רגע.", channel=channel)
        return False

# --- Updating a product that is already in the shop: "לעדכן <name or barcode>", then a new photo or what to change ---
PC_UPDATE_RE = re.compile(r"^(?:ל?עדכן|תעדכן|עדכון)(?=\s|:|$)(?:\s+(?:את\s+)?ה?מוצר(?=\s|:|$))?\s*[:\-]?\s*(.*)$", re.S)
PC_DONE_WORDS = {"סיום", "סיימתי", "זהו", "זה הכל", "זה הכול", "תודה", "סגור", "סיימנו"}
PC_UPDATE_MINUTES = 10
_PC_SNAP_COLS = ("name", "price", "image_url", "barcode", "weight_grams", "size_unit", "units_per_package", "notes", "category_id",
                 "color_options")

def _pc_update_act(uid):
    act = _pc_actions.get(uid)
    if act and act["type"] in ("update", "update_pick", "update_ask") and time_module.time() - act["at"] < PC_UPDATE_MINUTES * 60:
        return act
    # An open question from the owner keeps its product "being updated" until he answers ("סיום" / "דלג")
    if not PC_QUESTIONS:
        return None
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""SELECT id, product_id FROM product_chat_questions WHERE user_id = %s AND status = 'asked'
                     AND asked_at > NOW() - make_interval(mins => %s) ORDER BY asked_at DESC LIMIT 1;""", (uid, PC_UPDATE_MINUTES))
    q = cur.fetchone()
    cur.close(); conn.close()
    if not q:
        return None
    return _pc_update_state(uid, q[1], question_id=q[0])

def _pc_update_state(uid, pid, question_id=None):
    """Starts "updating" a product: keeps what it looked like, so "בטל" can put it back."""
    conn = get_conn(); cur = conn.cursor()
    cur.execute(f"SELECT {', '.join(_PC_SNAP_COLS)} FROM Products WHERE id = %s;", (pid,))
    r = cur.fetchone()
    cur.execute("SELECT category_id FROM product_categories WHERE product_id = %s;", (pid,))
    cats = [x[0] for x in cur.fetchall()]
    cur.close(); conn.close()
    if not r:
        return None
    snap = dict(zip(_PC_SNAP_COLS, r))
    snap["price"] = float(snap["price"]) if snap["price"] is not None else None
    act = {"type": "update", "product_id": pid, "snapshot": snap, "cats": cats, "photos": [], "at": time_module.time(),
           "question_id": question_id}
    _pc_actions[uid] = act
    return act

PC_SKIP_WORDS = {"דלג", "תדלג", "לא יודע", "לא יודעת", "אין לי", "אחר כך", "אח\"כ", "לא עכשיו"}

def _pc_question_touch(act):
    if act.get("question_id"):
        conn = get_conn(); cur = conn.cursor()
        cur.execute("UPDATE product_chat_questions SET asked_at = NOW() WHERE id = %s AND status = 'asked';", (act["question_id"],))
        conn.commit(); cur.close(); conn.close()

PC_RESUME_WORDS = {"שאלה", "שאלות", "המשך", "להמשיך", "מה השאלה", "מה השאלה?"}

def _pc_question_resume(user, low, channel):
    """"שאלה": sends again the question he left open (or the next one), so his next photo or text answers it."""
    if not PC_QUESTIONS or low not in PC_RESUME_WORDS:
        return False
    uid = user["user_id"]
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE product_chat_questions SET asked_at = NOW() - INTERVAL '1 day' WHERE user_id = %s AND status = 'asked';", (uid,))
    cur.execute("SELECT 1 FROM product_chat_questions WHERE user_id = %s AND status IN ('asked', 'waiting') LIMIT 1;", (uid,))
    any_left = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    if not any_left:
        return False
    _pc_ask_next(uid, force=True)
    return True

def _pc_questions_tick():
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT DISTINCT user_id FROM product_chat_questions WHERE status IN ('waiting', 'asked') AND created_at > NOW() - INTERVAL '7 days';")
    users = [r[0] for r in cur.fetchall()]
    cur.close(); conn.close()
    for u in users:
        try:
            _pc_ask_next(u)
        except Exception as e:
            print(f"[PRODUCT-CHAT] question for user {u} failed: {e}")

async def _pc_questions_loop():
    import asyncio
    while True:
        await asyncio.sleep(120)
        try:
            await asyncio.to_thread(_pc_questions_tick)
        except Exception as e:
            print(f"[PRODUCT-CHAT] questions loop: {e}")

@app.on_event("startup")
async def _start_pc_questions():
    import asyncio
    if not PC_QUESTIONS:
        # Off: questions still waiting are cancelled, so nothing is sent later by surprise
        try:
            conn = get_conn(); cur = conn.cursor()
            cur.execute("UPDATE product_chat_questions SET status = 'skipped', done_at = NOW() WHERE status IN ('waiting', 'asked');")
            if cur.rowcount:
                print(f"[PRODUCT-CHAT] questions off: cancelled {cur.rowcount}")
            conn.commit(); cur.close(); conn.close()
        except Exception as e:
            print(f"[PRODUCT-CHAT] cancelling questions: {e}")
        return
    asyncio.create_task(_pc_questions_loop())

def _pc_resume_interrupted():
    """A restart (a new version going live) stops a product that was being made. Ones from the last 10 minutes
    are made again; older ones are marked failed so they don't hold anything up (he was asked to send them again)."""
    try:
        conn = get_conn(); cur = conn.cursor()
        cur.execute("""UPDATE product_chat_drafts SET status = 'failed', error = 'interrupted by a restart', updated_at = NOW()
                       WHERE status = 'processing' AND updated_at <= NOW() - INTERVAL '10 minutes';""")
        cur.execute("""SELECT d.id, d.channel, u.id, u.role, u.name, u.phone FROM product_chat_drafts d JOIN users u ON u.id = d.user_id
                       WHERE d.status = 'processing' ORDER BY d.id;""")
        rows = cur.fetchall(); conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print(f"[PRODUCT-CHAT] resume after restart failed: {e}")
        return
    try:
        # Photos that came in just before the restart: the short wait before answering died with it, so the bot
        # never replied. Answer now (start the product, or say what's still missing).
        conn = get_conn(); cur = conn.cursor()
        cur.execute("""SELECT d.channel, u.id, u.role, u.name, u.phone FROM product_chat_drafts d JOIN users u ON u.id = d.user_id
                       WHERE d.status = 'collecting' AND d.photos <> '[]' AND d.updated_at > NOW() - INTERVAL '10 minutes'
                       AND NOT EXISTS (SELECT 1 FROM product_chat c WHERE c.user_id = d.user_id AND c.sender = 'bot'
                                       AND c.created_at >= d.updated_at)
                       ORDER BY d.id;""")
        waiting = cur.fetchall(); cur.close(); conn.close()
    except Exception as e:
        print(f"[PRODUCT-CHAT] resume after restart failed: {e}")
        waiting = []
    for channel, uid, role, name, phone in waiting:
        u = {"user_id": uid, "role": role, "name": name, "phone": phone}
        threading.Thread(target=lambda u=u, c=channel or "web": (time_module.sleep(5), _pc_check(u, c)), daemon=True).start()
    for did, channel, uid, role, name, phone in rows:
        print(f"[PRODUCT-CHAT] draft {did} was interrupted by a restart, making it again")
        threading.Thread(target=_pc_process, args=(did, {"user_id": uid, "role": role, "name": name, "phone": phone}, channel or "web"),
                         daemon=True).start()

def _pc_busy(cur, uid):
    """He's in the middle of something (sent a message in the last few minutes, or is adding a product):
    a new question would get mixed up with it."""
    cur.execute("SELECT 1 FROM product_chat WHERE user_id = %s AND sender = 'me' AND created_at > NOW() - INTERVAL '4 minutes' LIMIT 1;", (uid,))
    if cur.fetchone():
        return True
    cur.execute("""SELECT 1 FROM product_chat_drafts WHERE user_id = %s AND updated_at > NOW() - INTERVAL '30 minutes'
                     AND (status = 'processing' OR (status = 'collecting' AND (photos <> '[]' OR price IS NOT NULL))) LIMIT 1;""", (uid,))
    return bool(cur.fetchone())

def _pc_question_done(uid, question_id, status="done"):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE product_chat_questions SET status = %s, done_at = NOW() WHERE id = %s AND status = 'asked';", (status, question_id))
    conn.commit(); cur.close(); conn.close()

def _pc_ask_next(uid, force=False):
    """Sends the open question, or the next one. The product it is about becomes "being updated" for the next
    10 minutes (longer while he keeps answering), so a photo, a barcode photo, a price or a new name he sends
    goes to that product. Only when PRODUCT_CHAT_QUESTIONS is on. Nothing is sent while he's busy adding something else; a question he left
    unanswered is sent again only once he's back (wrote in the last hour) and at most every 30 minutes.
    The loop below retries every 2 minutes."""
    if not PC_QUESTIONS:
        return
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM product_chat_questions WHERE user_id = %s AND status = 'asked' AND asked_at > NOW() - make_interval(mins => %s);",
                (uid, PC_UPDATE_MINUTES))
    if cur.fetchone() or (not force and _pc_busy(cur, uid)):
        cur.close(); conn.close(); return
    cur.execute("SELECT id, sent_at FROM product_chat_questions WHERE user_id = %s AND status = 'asked' ORDER BY id LIMIT 1;", (uid,))
    stale = cur.fetchone()
    if stale and not force:
        cur.execute("""SELECT (%s < NOW() - INTERVAL '30 minutes')
                          AND EXISTS (SELECT 1 FROM product_chat WHERE user_id = %s AND sender = 'me' AND created_at > NOW() - INTERVAL '1 hour');""",
                    (stale[1], uid))
        if not cur.fetchone()[0]:
            cur.close(); conn.close(); return
    if stale:
        cur.execute("UPDATE product_chat_questions SET asked_at = NOW(), sent_at = NOW() WHERE id = %s RETURNING id, product_id, question;", (stale[0],))
    else:
        cur.execute("""UPDATE product_chat_questions SET status = 'asked', asked_at = NOW(), sent_at = NOW()
                       WHERE id = (SELECT id FROM product_chat_questions WHERE user_id = %s AND status = 'waiting' ORDER BY id LIMIT 1)
                       RETURNING id, product_id, question;""", (uid,))
    q = cur.fetchone()
    cur.execute("SELECT COUNT(*) FROM product_chat_questions WHERE user_id = %s AND status = 'waiting';", (uid,))
    left = cur.fetchone()[0]
    cur.execute("SELECT channel FROM product_chat WHERE user_id = %s AND sender = 'me' ORDER BY id DESC LIMIT 1;", (uid,))
    ch = cur.fetchone()
    conn.commit()
    p = _pc_product_info(cur, q[1]) if q else None
    cur.close(); conn.close()
    if not q:
        return
    if not p:
        _pc_question_done(uid, q[0], "skipped")
        return _pc_ask_next(uid)
    _pc_update_state(uid, p["id"], question_id=q[0])
    more = f"\n(אחריה יש עוד {left} שאלות)" if left else ""
    _pc_say(uid, "❓ שאלה על מוצר שכבר באתר:\n" + _pc_card(p) + f"\n\n{q[2]}\n\n"
            "אפשר לשלוח תמונה של המוצר, תמונה של הברקוד, מחיר, או לכתוב מה לתקן. "
            "כשהכול נכון כתוב \"סיום\". אם אין לך תשובה כתוב \"דלג\"."
            "\n(אם עברו יותר מ-10 דקות, כתוב \"שאלה\" כדי לחזור אליה.)" + more,
            image_url=p["image"], product_id=p["id"], channel=ch[0] if ch else "web")

def _pc_find_products(cur, query):
    """(product id, candidates) for what he wrote: a barcode, else the name."""
    q = " ".join(str(query or "").split())
    digits = "".join(ch for ch in q if ch.isdigit())
    if digits and len(digits) >= 6 and len(digits) >= len(q.replace(" ", "")) - 1:
        pid = _pc_find_barcode(cur, digits)
        return pid, []
    cur.execute("SELECT id FROM Products WHERE LOWER(TRIM(name)) = LOWER(%s) ORDER BY hidden, id LIMIT 2;", (q,))
    rows = cur.fetchall()
    if len(rows) == 1:
        return rows[0][0], []
    m, _how, cands = _match_line({"suggested_name": q}, _load_catalog(cur), {}, {})
    if m and not rows:
        return m["id"], []
    return None, [c for c in cands if c.get("score", 0) >= 0.45][:4] or cands[:4]

def _pc_begin_update(user, pid, channel):
    """Product chosen: keeps what it looked like (so "בטל" can put it back), then uses any photo, price or
    text he sent before he said which product."""
    uid = user["user_id"]
    conn = get_conn(); cur = conn.cursor()
    cur.execute(f"SELECT {', '.join(_PC_SNAP_COLS)} FROM Products WHERE id = %s;", (pid,))
    r = cur.fetchone()
    cur.execute("SELECT category_id FROM product_categories WHERE product_id = %s;", (pid,))
    cats = [x[0] for x in cur.fetchall()]
    d = _pc_draft(cur, uid, channel, create=False)
    if d and (d["photos"] or d["price"] is not None or d["hint"]):
        cur.execute("UPDATE product_chat_drafts SET status = 'cancelled', updated_at = NOW() WHERE id = %s;", (d["id"],))
    else:
        # The photos he just sent may have been answered with "already in the shop" (the barcode matched this product)
        cur.execute("""SELECT photos FROM product_chat_drafts WHERE user_id = %s AND status = 'done' AND product_id = %s
                         AND NOT COALESCE(created_new, FALSE) AND updated_at > NOW() - make_interval(mins => %s)
                       ORDER BY id DESC LIMIT 1;""", (uid, pid, PC_UPDATE_MINUTES))
        r2 = cur.fetchone()
        photos = json.loads(r2[0] or "[]") if r2 else []
        d = {"photos": photos, "price": None, "hint": ""} if photos else None
    conn.commit()
    p = _pc_product_info(cur, pid)
    cur.close(); conn.close()
    with _pc_lock:
        _pc_gen[uid] += 1                          # no "what's missing" reminder for the old draft
    _pc_update_state(uid, pid)
    _audit(user, "product_chat_update_start", "product", pid, {"name": p["name"]})
    if d:
        if d["photos"]:
            _pc_actions[uid]["photos"] = list(d["photos"])
            threading.Thread(target=_pc_apply_update_photos, args=(user, pid, channel), daemon=True).start()
        if d["price"] is not None and abs(d["price"] - p["price"]) >= 0.01:
            _pc_set_price(user, pid, d["price"], p["price"], channel)
        if d["hint"]:
            threading.Thread(target=_pc_correct, args=(user, pid, d["hint"], channel, True), daemon=True).start()
        return
    _pc_say(uid, "✏️ זה עדכון של מוצר שכבר באתר. מצאתי אותו:\n" + _pc_card(p) +
            "\n\nמה לעדכן? אפשר לשלוח כמו במוצר חדש: תמונה של המוצר 📷, תמונה של הברקוד 🔢 ומחיר. אבדוק הכול ואתקן גם את השם אם צריך."
            "\nאפשר גם לכתוב מה לשנות (למשל \"השם: ...\", \"משקל 500 גרם\")."
            "\nכשתסיים כתוב \"סיום\". \"בטל\" מחזיר את המוצר למה שהיה.", image_url=p["image"], product_id=pid, channel=channel)

def _pc_set_price(user, pid, price, old, channel):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("UPDATE Products SET price = %s WHERE id = %s RETURNING name;", (price, pid))
    r = cur.fetchone(); conn.commit(); cur.close(); conn.close()
    _audit(user, "product_chat_price", "product", pid, {"price": price, "old": old})
    msg = f"💰 עדכנתי את המחיר ל-₪{price:.2f} (היה ₪{old:.2f}) ✅"
    act = _pc_actions.get(user["user_id"])
    if act and act.get("type") == "update" and act.get("product_id") == pid:
        conn = get_conn(); cur = conn.cursor()
        p = _pc_product_info(cur, pid)
        cur.close(); conn.close()
        msg += "\n" + _pc_card(p) + "\n\nהכול תקין? כתוב \"סיום\". אפשר גם לשלוח עוד שינוי."
    _pc_say(user["user_id"], msg, product_id=pid, channel=channel)
    threading.Thread(target=_pc_notify_update, args=(pid, user.get("name") or "", f"מחיר ₪{old:.2f} ← ₪{price:.2f}"), daemon=True).start()

def _pc_update_photo(user, url, codes, channel):
    """A photo while updating a product: kept for a moment (the barcode photo may follow), then used.
    False = not updating, handle it as usual."""
    uid = user["user_id"]
    act = _pc_update_act(uid)
    if not act or act["type"] != "update":
        return False
    conn = get_conn(); cur = conn.cursor()
    other = next((p for p in (_pc_find_barcode(cur, c) for c in codes) if p), None)
    cur.execute("SELECT barcode FROM Products WHERE id = %s;", (act["product_id"],))
    own = (cur.fetchone() or [None])[0]
    cur.close(); conn.close()
    own_variants = set(_barcode_variants(own)) if own else set()
    # A barcode of another product means he moved on, unless this product has no barcode yet (colours may share one)
    if codes and ((own and not any(c in own_variants for c in codes)) or (not own and other and other != act["product_id"]
                                                                          and not act.get("question_id"))):
        _pc_actions.pop(uid, None)                 # a photo of another product: he moved on
        _pc_say(uid, "סיימתי לעדכן את המוצר הקודם 👍", channel=channel)
        return False
    act["photos"].append(url)
    act["at"] = time_module.time()
    _pc_question_touch(act)
    with _pc_lock:
        _pc_gen[uid] += 1
        gen = _pc_gen[uid]
    def later():
        time_module.sleep(PC_WAIT_SECONDS)
        if _pc_gen[uid] == gen:
            _pc_apply_update_photos(user, act["product_id"], channel)
    threading.Thread(target=later, daemon=True).start()
    return True

def _pc_apply_update_photos(user, pid, channel):
    """The new photos: a barcode photo next to another photo only fills in a missing barcode; the product
    photo is cleaned up like a new product's and replaces the old one."""
    uid = user["user_id"]
    act = _pc_actions.get(uid)
    urls = list(act.get("photos") or []) if act and act.get("product_id") == pid else []
    if act:
        act["photos"] = []
    if not urls:
        return
    try:
        shots = []
        for u in urls[-PC_MAX_PHOTOS:]:
            with open(os.path.join(IMAGES_DIR, os.path.basename(u)), "rb") as f:
                data = f.read()
            shots.append((data, _decode_barcodes(data)))
        plain = [x for x in shots if not x[1]]
        photo = (plain or shots)[0][0]
        code = next((c[0] for _d, c in shots if c), None)
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT barcode, image_url FROM Products WHERE id = %s;", (pid,))
        has_bc, has_image = cur.fetchone() or (None, None)
        notes = []
        if code and not has_bc:       # another colour may share it: that's fine
            cur.execute("UPDATE Products SET barcode = %s WHERE id = %s;", (code, pid))
            notes.append(f"🔢 הוספתי ברקוד: {code}")
        conn.commit(); cur.close(); conn.close()
        if plain or not has_image:
            _pc_say(uid, "⏳ מסדר את התמונה ובודק את הפרטים…", channel=channel)
            url, wide, state = _pc_clean_photo(photo, with_redo=True)
            if state == "raw" and has_image:       # the photo it has stays
                return _pc_say(uid, "\n".join(notes + ["📷 הצילום הזה לא מספיק טוב, אז לא החלפתי את התמונה. "
                                                       "שלח צילום של כל המוצר מלפנים, ישר ובלי לחתוך."]), product_id=pid, channel=channel)
            conn = get_conn(); cur = conn.cursor()
            cur.execute("UPDATE Products SET image_url = %s, image_credit = NULL, image_redo = %s WHERE id = %s;",
                        (url, urls[-PC_MAX_PHOTOS:][next(i for i, x in enumerate(shots) if x[0] is photo)] if state == "redo" else None, pid))
            conn.commit(); cur.close(); conn.close()
            if not state and _pc_photo_ready(pid):
                notes.append("✅ עם התמונה החדשה המוצר עלה לאתר")
            _audit(user, "product_chat_photo", "product", pid, {"image": url})
            notes += _pc_update_check(user, pid, [d for d, _c in shots])
            conn = get_conn(); cur = conn.cursor()
            p = _pc_product_info(cur, pid)
            cur.close(); conn.close()
            _pc_say(uid, "\n".join(["📷 החלפתי את התמונה ✅"] + notes + ["כך המוצר נראה עכשיו:", _pc_card(p), "",
                                     "הכול תקין? כתוב \"סיום\". אפשר גם לשלוח עוד שינוי."]),
                    image_url=url, product_id=pid, channel=channel)
            threading.Thread(target=_pc_notify_update, args=(pid, user.get("name") or "", "תמונה חדשה", wide), daemon=True).start()
        elif notes:
            _audit(user, "product_chat_barcode", "product", pid, {"barcode": code})
            _pc_say(uid, "\n".join(notes + ["הכול תקין? כתוב \"סיום\". אפשר גם לשלוח עוד שינוי."]), product_id=pid, channel=channel)
        else:
            _pc_say(uid, "זו תמונה של ברקוד, והברקוד כבר שמור במוצר. כדי להחליף את התמונה, שלח צילום של המוצר עצמו 📷", channel=channel)
    except Exception as e:
        print(f"[PRODUCT-CHAT] update photo failed: {e}")
        _pc_say(uid, "❌ לא הצלחתי להחליף את התמונה. אפשר לשלוח אותה שוב.", channel=channel)

def _pc_update_check(user, pid, photos):
    """After a new photo of an existing product: the AI reads the packaging like for a new product. A name that
    isn't clear or easy to search for is replaced by a better one; missing details (size, units, description,
    category, barcode) are filled in. Details already saved are not changed. Returns lines for the reply."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return []
    try:
        conn = get_conn(); cur = conn.cursor()
        p = _pc_product_info(cur, pid)
        cur.close(); conn.close()
        hint = (f"זה עדכון של מוצר שכבר באתר. השם הנוכחי: \"{p['name']}\". אם הוא ברור, מדויק ונוח לחיפוש, החזר אותו בדיוק כמו שהוא. "
                "אם לא (חסר סוג המוצר, המותג, הצבע/הטעם או הגודל, או שהוא זהה לשם של מוצר אחר), כתוב שם טוב יותר.")
        ai = product_chat.analyze(photos, p["price"], hint, _flat_categories(), [], api_key)
    except Exception as e:
        print(f"[PRODUCT-CHAT] update check failed: {e}")
        return []
    sets, vals, notes = [], [], []
    new = " ".join(str(ai.get("name") or "").split())[:300]
    if new and new != p["name"] and new != "מוצר חדש" and ai.get("confidence") == "high":
        sets.append("name = %s"); vals.append(new)
        notes.append(f"📝 שיניתי את השם ל: {new}\n(היה: {p['name']}. לא נכון? כתוב \"השם: ...\")")
    unit = ai.get("size_unit")
    if not p["weight"] and unit in ("g", "ml") and ai.get("size_amount"):
        sets += ["weight_grams = %s", "size_unit = %s"]; vals += [int(round(ai["size_amount"])), unit]
        notes.append("⚖️ הוספתי משקל/נפח")
    if not p["units"] and ai.get("units_per_package"):
        sets.append("units_per_package = %s"); vals.append(int(ai["units_per_package"]))
        notes.append(f"📦 הוספתי כמות באריזה: {ai['units_per_package']}")
    if not p["description"] and ai.get("description"):
        sets.append("notes = %s"); vals.append(ai["description"].strip()[:1000])
    if not p["category_id"] and ai.get("category_id"):
        sets.append("category_id = %s"); vals.append(ai["category_id"])
        notes.append("🗂 הוספתי קטגוריה")
    if not p["barcode"] and ai.get("barcode"):
        sets.append("barcode = %s"); vals.append(ai["barcode"])
        notes.append(f"🔢 הוספתי ברקוד: {ai['barcode']}")
    if sets:
        conn = get_conn(); cur = conn.cursor()
        cur.execute(f"UPDATE Products SET {', '.join(sets)} WHERE id = %s;", vals + [pid])
        if not p["category_id"] and ai.get("category_id"):
            cur.execute("INSERT INTO product_categories (product_id, category_id) VALUES (%s, %s) ON CONFLICT DO NOTHING;", (pid, ai["category_id"]))
        conn.commit(); cur.close(); conn.close()
        _audit(user, "product_chat_update_check", "product", pid, {"name": new if new != p["name"] else None, "fields": len(sets)})
    if ai.get("note") and (ai.get("needs_review") or ai.get("confidence") != "high"):
        notes.append(f"🔎 {ai['note']}")
    return notes

def _pc_restore(user, act, channel):
    snap = act["snapshot"]
    conn = get_conn(); cur = conn.cursor()
    cur.execute(f"UPDATE Products SET {', '.join(f'{c} = %s' for c in _PC_SNAP_COLS)} WHERE id = %s;",
                [snap[c] for c in _PC_SNAP_COLS] + [act["product_id"]])
    cur.execute("DELETE FROM product_categories WHERE product_id = %s;", (act["product_id"],))
    for c in act["cats"]:
        cur.execute("INSERT INTO product_categories (product_id, category_id) VALUES (%s, %s) ON CONFLICT DO NOTHING;", (act["product_id"], c))
    conn.commit()
    p = _pc_product_info(cur, act["product_id"])
    cur.close(); conn.close()
    _audit(user, "product_chat_update_undo", "product", act["product_id"], {"restored": {k: (str(v) if v is not None else None) for k, v in snap.items()}})
    _pc_say(user["user_id"], "↩️ החזרתי את המוצר למה שהיה:\n" + _pc_card(p), image_url=p["image"], product_id=p["id"], channel=channel)

def _pc_update_text(user, text, low, channel):
    """"לעדכן ...", choosing among a few products, and what he writes while updating. False = not about updating."""
    uid = user["user_id"]
    m = PC_UPDATE_RE.match(text.strip())
    act = _pc_update_act(uid)
    if not m and not act:
        return False
    if m:
        query = m.group(1).strip(" :-\"'״")
        if not query:
            # "לעדכן" alone: the product he was just told is already in the shop, or the barcode in his photos
            last = _pc_actions.get(uid)
            pid = (last["product_id"] if last and last.get("type") in ("existing", "update_price", "update")
                   and time_module.time() - last["at"] < PC_UPDATE_MINUTES * 60 else None)
            if not pid:
                conn = get_conn(); cur = conn.cursor()
                d = _pc_draft(cur, uid, channel, create=False)
                pid = _pc_find_barcode(cur, d["barcode"]) if d else None
                cur.close(); conn.close()
            if pid:
                _pc_begin_update(user, pid, channel)
                return True
            _pc_actions[uid] = {"type": "update_ask", "at": time_module.time()}
            _pc_say(uid, "איזה מוצר לעדכן? כתוב את השם שלו או את מספר הברקוד.", channel=channel)
            return True
        return _pc_pick_update(user, query, channel)
    if act["type"] == "update_ask":
        if low in PC_CANCEL_WORDS or low in PC_NO_WORDS or low in PC_DONE_WORDS:
            _pc_actions.pop(uid, None)
            _pc_say(uid, "בסדר 👍", channel=channel)
            return True
        return _pc_pick_update(user, text, channel)
    if act["type"] == "update_pick":
        if low in PC_CANCEL_WORDS or low in PC_NO_WORDS or low in PC_DONE_WORDS:
            _pc_actions.pop(uid, None)
            _pc_say(uid, "בסדר, לא עדכנתי כלום 👍", channel=channel)
            return True
        if low.isdigit() and 1 <= int(low) <= len(act["cands"]):
            _pc_begin_update(user, act["cands"][int(low) - 1], channel)
            return True
        return _pc_pick_update(user, text, channel)
    # act["type"] == "update"
    act["at"] = time_module.time()
    _pc_question_touch(act)
    if act.get("question_id") and low in PC_SKIP_WORDS:
        _pc_actions.pop(uid, None)
        _pc_question_done(uid, act["question_id"], "skipped")
        _pc_say(uid, "בסדר, דילגתי 👍", channel=channel)
        _pc_ask_next(uid, force=True)
        return True
    if low in PC_DONE_WORDS or low in PC_OK_WORDS:
        _pc_actions.pop(uid, None)
        if act.get("question_id"):
            _pc_question_done(uid, act["question_id"])
            threading.Timer(1.5, _pc_ask_next, args=(uid, True)).start()
        conn = get_conn(); cur = conn.cursor()
        p = _pc_product_info(cur, act["product_id"])
        cur.close(); conn.close()
        _pc_say(uid, "✅ העדכון נשמר באתר. כך המוצר נראה עכשיו:\n" + _pc_card(p) + "\n\nמשהו לא נכון? כתוב \"לעדכן\" ואת שם המוצר שוב.",
                image_url=p["image"], product_id=p["id"], channel=channel)
        return True
    if low in PC_CANCEL_WORDS:
        _pc_actions.pop(uid, None)
        _pc_restore(user, act, channel)
        if act.get("question_id"):
            _pc_question_done(uid, act["question_id"], "skipped")
            threading.Timer(1.5, _pc_ask_next, args=(uid, True)).start()
        return True
    price = _pc_price(text)
    if price is not None and not re.search(r"[א-ת]{2,}", re.sub(r"מחיר|ש\"ח|ש״ח|שקלים|שקל", "", text)):
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT price FROM Products WHERE id = %s;", (act["product_id"],))
        old = float(cur.fetchone()[0]); cur.close(); conn.close()
        if abs(price - old) < 0.01:
            _pc_say(uid, "זה כבר המחיר באתר 👍", channel=channel)
        else:
            _pc_set_price(user, act["product_id"], price, old, channel)
        return True
    threading.Thread(target=_pc_correct, args=(user, act["product_id"], text, channel, True), daemon=True).start()
    return True

def _pc_pick_update(user, query, channel):
    uid = user["user_id"]
    conn = get_conn(); cur = conn.cursor()
    pid, cands = _pc_find_products(cur, query)
    cur.close(); conn.close()
    if pid:
        _pc_begin_update(user, pid, channel)
        return True
    if cands:
        _pc_actions[uid] = {"type": "update_pick", "cands": [c["id"] for c in cands], "at": time_module.time()}
        lines = "\n".join(f"{i}. {c['name']} (₪{c['price']:.2f})" for i, c in enumerate(cands, 1))
        _pc_say(uid, f"איזה מהם לעדכן? כתוב את המספר:\n{lines}\n\nאם זה אף אחד מהם, כתוב שם אחר או את הברקוד.", channel=channel)
        return True
    _pc_actions[uid] = {"type": "update_ask", "at": time_module.time()}
    _pc_say(uid, f"🔍 לא מצאתי באתר מוצר בשם \"{query[:60]}\".\nשלח לי את שם המוצר כמו שכתוב על האריזה, או את מספר הברקוד, ואחפש שוב.", channel=channel)
    return True

def _pc_notify_update(pid, who, what, wide_url=None):
    """Tells the owner what changed; a new photo comes with its Wolt-size copy so Wolt can be updated too."""
    conn = get_conn(); cur = conn.cursor()
    p = _pc_product_info(cur, pid)
    cur.execute("SELECT email FROM users WHERE role = 'admin' AND active AND email IS NOT NULL;")
    emails = [r[0] for r in cur.fetchall()]
    cur.close(); conn.close()
    if not p:
        return
    try:
        push_to_admins("✏️ מוצר עודכן מהצ'אט", f"{who}: {p['name'][:50]} · {what}"[:120], "/wolt-helper")
    except Exception as e:
        print(f"[PRODUCT-CHAT] push failed: {e}")
    if not wide_url:
        return
    lines = _pc_wolt_lines(p)
    lines[0] = f"{who} החליף את התמונה של מוצר באתר. אם הוא בוולט, כדאי להחליף גם שם:"
    attachments = []
    try:
        with open(os.path.join(IMAGES_DIR, os.path.basename(wide_url)), "rb") as f:
            attachments.append((f"wolt-{wolt_sku(pid)}.jpg", f.read()))
    except OSError:
        pass
    for to in ([] if _owner_on_whatsapp() else emails):          # WhatsApp carries it: no email then
        _send_order_email(to, f"תמונה חדשה: {p['name'][:60]}", lines, f"{SITE_URL}/wolt-helper", button="לעוזר הוולט",
                          attachments=attachments or None)
    if whatsapp_admin_number():
        send_whatsapp(whatsapp_admin_number(), "\n".join(lines), wide_url)

def _pc_user(sess):
    return {"user_id": sess["user_id"], "role": sess["role"], "name": sess.get("name")}

@app.get("/api/product-chat")
def product_chat_messages(after: int = 0, sess: dict = Depends(require_staff)):
    conn = get_conn(); cur = conn.cursor()
    if after:
        cur.execute("""SELECT id, sender, text, image_url, product_id, created_at FROM product_chat
                       WHERE user_id = %s AND id > %s ORDER BY id LIMIT 200;""", (sess["user_id"], after))
        rows = cur.fetchall()
    else:
        cur.execute("""SELECT * FROM (SELECT id, sender, text, image_url, product_id, created_at FROM product_chat
                       WHERE user_id = %s ORDER BY id DESC LIMIT 60) t ORDER BY id;""", (sess["user_id"],))
        rows = cur.fetchall()
    cur.execute("SELECT COUNT(*) FROM product_chat_drafts WHERE user_id = %s AND status = 'processing' AND updated_at > NOW() - INTERVAL '5 minutes';",
                (sess["user_id"],))
    busy = cur.fetchone()[0] > 0
    cur.close(); conn.close()
    return {"messages": [{"id": r[0], "from": r[1], "text": r[2], "image": r[3], "product_id": r[4],
                          "at": r[5].isoformat() if r[5] else None} for r in rows],
            "busy": busy, "help": PC_HELP, "whatsapp": _wa_configured()}

@app.post("/api/product-chat/photo")
async def product_chat_photo(file: UploadFile = File(...), sess: dict = Depends(require_staff)):
    import asyncio
    _simple_rate_limit(_pc_hits, str(sess["user_id"]), 300, 3600, "הרבה הודעות בשעה האחרונה. אפשר להמשיך בעוד קצת.")
    data = await file.read(MAX_IMAGE_BYTES * 2 + 1)
    if len(data) > MAX_IMAGE_BYTES * 2:
        raise HTTPException(status_code=400, detail="התמונה גדולה מדי (עד 16MB)")
    if not _image_kind(data):
        raise HTTPException(status_code=400, detail="הקובץ לא נראה כמו תמונה")
    await asyncio.to_thread(_pc_handle_photo, _pc_user(sess), data, "web")
    return {"ok": True}

class ProductChatAsk(BaseModel):
    product_id: int
    question: str

@app.post("/api/product-chat/ask")
def product_chat_ask(body: ProductChatAsk, sess: dict = Depends(require_admin)):
    """The owner asks whoever added a waiting product (in the chat or on WhatsApp) to check something.
    His answer goes through the usual "fill in the details" flow: once he answers, the product goes live."""
    q = " ".join(str(body.question or "").split())[:500]
    if not q:
        raise HTTPException(status_code=400, detail="צריך לכתוב שאלה")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""SELECT d.id, d.user_id, d.channel, p.pending_by FROM product_chat_drafts d JOIN Products p ON p.id = d.product_id
                   WHERE d.product_id = %s AND d.created_new ORDER BY d.id DESC LIMIT 1;""", (body.product_id,))
    r = cur.fetchone()
    if not r:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="המוצר הזה לא נוסף מהצ'אט")
    draft_id, user_id, channel, pending = r
    if not pending:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="המוצר כבר באתר")
    cur.execute("UPDATE product_chat_drafts SET review = %s, updated_at = NOW() WHERE id = %s;",
                (json.dumps([{"code": "ai", "text": f"המנהלת ביקשה לבדוק: {q}", "ask": f"❓ {q}"}], ensure_ascii=False), draft_id))
    conn.commit()
    p = _pc_product_info(cur, body.product_id)
    cur.close(); conn.close()
    _audit(sess, "product_chat_ask", "product", body.product_id, {"question": q})
    _pc_say(user_id, "❓ שאלה על מוצר שהעלית:\n" + _pc_card(p) + f"\n\n{q}\n\nכתוב לי את התשובה (למשל את השם או הקטגוריה הנכונים), "
            "או \"נכון\" אם הכול בסדר. אחרי שתענה, המוצר יעלה לאתר.", image_url=p["image"], product_id=p["id"], channel=channel)
    return {"ok": True}

class ProductChatQuestion(BaseModel):
    product_id: int
    question: str

class ProductChatQuestions(BaseModel):
    items: List[ProductChatQuestion]

@app.post("/api/product-chat/questions")
def product_chat_questions(body: ProductChatQuestions, sess: dict = Depends(require_admin)):
    """The owner's questions about products already in the shop (a missing barcode, a name that isn't clear).
    Each goes to whoever added the product in the chat, one at a time: the next is sent after "סיום" or "דלג"."""
    if not PC_QUESTIONS:
        raise HTTPException(status_code=400, detail="שאלות לעובדים כבויות (PRODUCT_CHAT_QUESTIONS)")
    if not body.items or len(body.items) > 100:
        raise HTTPException(status_code=400, detail="צריך בין שאלה אחת ל-100")
    conn = get_conn(); cur = conn.cursor()
    queued, missing, users = 0, [], set()
    for it in body.items:
        q = " ".join(str(it.question or "").split())[:500]
        cur.execute("SELECT user_id FROM product_chat_drafts WHERE product_id = %s AND created_new ORDER BY id DESC LIMIT 1;", (it.product_id,))
        r = cur.fetchone()
        if not r or not q:
            missing.append(it.product_id); continue
        cur.execute("SELECT 1 FROM product_chat_questions WHERE product_id = %s AND status IN ('waiting', 'asked');", (it.product_id,))
        if cur.fetchone():
            cur.execute("UPDATE product_chat_questions SET question = question || ' ' || %s WHERE product_id = %s AND status IN ('waiting', 'asked');",
                        (q, it.product_id))
        else:
            cur.execute("INSERT INTO product_chat_questions (user_id, product_id, question) VALUES (%s, %s, %s);", (r[0], it.product_id, q))
        queued += 1; users.add(r[0])
    conn.commit(); cur.close(); conn.close()
    _audit(sess, "product_chat_questions", "product", None, {"count": queued, "not_from_chat": missing})
    for u in users:
        _pc_ask_next(u)
    return {"ok": True, "queued": queued, "not_from_chat": missing}

class ProductChatText(BaseModel):
    text: str

@app.post("/api/product-chat/text")
async def product_chat_text(body: ProductChatText, sess: dict = Depends(require_staff)):
    import asyncio
    _simple_rate_limit(_pc_hits, str(sess["user_id"]), 300, 3600, "הרבה הודעות בשעה האחרונה. אפשר להמשיך בעוד קצת.")
    await asyncio.to_thread(_pc_handle_text, _pc_user(sess), body.text, "web")
    return {"ok": True}

# --- WhatsApp (Meta's WhatsApp Cloud API) for the product chat ---
# Off until these are set in Railway: WHATSAPP_TOKEN (a system-user token with whatsapp_business_messaging),
# WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_VERIFY_TOKEN (any secret word, also typed in Meta's webhook settings) and
# WHATSAPP_APP_SECRET (the Meta app's secret, to check each message really comes from Meta).
# Only staff whose phone number in their account matches the sender can add products; anyone else gets no answer.
# WHATSAPP_NOTIFY_TO (optional): the admin's number for the Wolt photo. Meta only lets a business write first
# within 24 hours of that person's last message to it; after that the email and the push still arrive.
WA_GRAPH = "https://graph.facebook.com/v23.0"
_wa_seen = {}
_wa_bad_sig_logged = [0.0]
_wa_hits = defaultdict(list)

def _wa_configured():
    return bool(os.environ.get("WHATSAPP_TOKEN") and os.environ.get("WHATSAPP_PHONE_NUMBER_ID"))

def _wa_number(n):
    """International digits: 054-1234567 -> 972541234567."""
    d = "".join(ch for ch in str(n or "") if ch.isdigit())
    if d.startswith("00"):
        d = d[2:]
    if d.startswith("0"):
        d = "972" + d[1:]
    return d if len(d) >= 9 else ""

def _wa_request(method, url, body=None, raw=False, token=None):
    import urllib.request
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + (token or os.environ.get("WHATSAPP_TOKEN", "")),
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    return data if raw else json.loads(data or b"{}")

def whatsapp_admin_number():
    """The admin's WhatsApp number for alerts (WHATSAPP_NOTIFY_TO), in international digits, or ""."""
    return _wa_number(os.environ.get("WHATSAPP_NOTIFY_TO", ""))

def _wa_upload(name, data, phone_id=None, token=None):
    """Uploads a file to WhatsApp and returns its media id. phone_id, token: of another number (the customer-messages bot)."""
    import urllib.request, mimetypes
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in (("messaging_product", "whatsapp"), ("type", mime)):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\nContent-Type: {mime}\r\n\r\n'.encode()
                 + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(f"{WA_GRAPH}/{phone_id or os.environ['WHATSAPP_PHONE_NUMBER_ID']}/media", method="POST", data=b"".join(parts),
                                 headers={"Authorization": "Bearer " + (token or os.environ.get("WHATSAPP_TOKEN", "")),
                                          "Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())["id"]

def send_whatsapp(to, text=None, image_url=None, document=None, video=None):
    """Sends one WhatsApp message from the shop's number. Returns True when Meta accepted it.
    to: a phone number in any format (054-..., +972...); text: the message (the caption with a photo or file);
    image_url: a photo on the site (/images/...) or a full https link; document: (file name, bytes), e.g. a ZIP;
    video: (file name, bytes), an MP4 up to 16MB (see social.whatsapp_video).
    Meta lets a business write first only within 24 hours of that person's last message to the number;
    outside that window this returns False (logged in the notification log), so keep email / push as well."""
    to = _wa_number(to)
    if not to:
        return False
    if not _wa_configured():
        missing = [k for k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID") if not os.environ.get(k)]
        _log_notify("whatsapp", "•" * max(0, len(to) - 4) + to[-4:], (text or "")[:60], False,
                    "הוואטסאפ לא מוגדר בשרת: חסר ב-Railway " + " ו-".join(missing))
        return False
    url = f"{WA_GRAPH}/{os.environ['WHATSAPP_PHONE_NUMBER_ID']}/messages"
    if document or video:
        name, data = document or video
        try:
            media_id = _wa_upload(name, data)
        except Exception as e:
            detail = e.read().decode("utf-8", "replace")[:200] if hasattr(e, "read") else str(e)[:200]
            _log_notify("whatsapp", to[-4:].rjust(len(to), "•"), name, False, detail)
            return False
        kind = "document" if document else "video"
        body = {"messaging_product": "whatsapp", "to": to, "type": kind,
                kind: {"id": media_id, **({"filename": name} if document else {}), **({"caption": text[:1000]} if text else {})}}
    elif image_url:
        body = {"messaging_product": "whatsapp", "to": to, "type": "image",
                "image": {"link": SITE_URL + image_url if image_url.startswith("/") else image_url, **({"caption": text[:1000]} if text else {})}}
    else:
        body = {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": (text or "")[:4000]}}
    try:
        _wa_request("POST", url, body)
        _log_notify("whatsapp", to[-4:].rjust(len(to), "•"), (text or "")[:60], True)
        return True
    except Exception as e:
        detail = e.read().decode("utf-8", "replace")[:200] if hasattr(e, "read") else str(e)[:200]
        print(f"[WHATSAPP] send failed: {detail}")
        _log_notify("whatsapp", to[-4:].rjust(len(to), "•"), (text or "")[:60], False, detail)
        return False

def _wa_send_to_user(user_id, text=None, image_url=None):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT phone FROM users WHERE id = %s;", (user_id,))
    r = cur.fetchone(); cur.close(); conn.close()
    if r and r[0]:
        send_whatsapp(r[0], text, image_url)

def _wa_user_for(number):
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT id, role, name, phone FROM users WHERE active AND role IN ('employee', 'admin') AND phone IS NOT NULL;")
    rows = cur.fetchall(); cur.close(); conn.close()
    for uid, role, name, phone in rows:
        if _wa_number(phone) == number:
            return {"user_id": uid, "role": role, "name": name, "phone": phone}
    return None

def _wa_handle(msg):
    number = _wa_number(msg.get("from"))
    if number and number == whatsapp_admin_number() and ((msg.get("text") or {}).get("body") or "").strip(" .!?\"'") in _CHANNEL_WORDS:
        if not _channel_flush():
            send_whatsapp(number, "אין כרגע פוסט שמחכה לערוץ 🙂 אפשר לשלוח כל פוסט מהפאנל ← רשתות חברתיות ← 📢 לערוץ הווטסאפ.")
        return
    user = _wa_user_for(number)
    if not user:
        print(f"[WHATSAPP] message from a number that isn't a staff account (…{number[-4:]}), ignored")
        _log_notify("whatsapp", "•" * max(0, len(number) - 4) + number[-4:], "הודעה נכנסת לצ'אט המוצרים", False,
                    "המספר לא רשום באף חשבון צוות. בפאנל ← צוות, מוסיפים אותו בשדה הטלפון של העובד.")
        return
    _log_notify("whatsapp", f"מ-…{number[-4:]}", f"הודעה נכנסת ({msg.get('type')}) מ{user.get('name') or 'צוות'}", True)
    kind = msg.get("type")
    if kind == "image":
        media = msg.get("image") or {}
        try:
            info = _wa_request("GET", f"{WA_GRAPH}/{media['id']}")
            data = _wa_request("GET", info["url"], raw=True)
        except Exception as e:
            print(f"[WHATSAPP] media download failed: {e}")
            return _pc_say(user["user_id"], "לא הצלחתי לקבל את התמונה. אפשר לשלוח אותה שוב?", channel="whatsapp")
        _pc_handle_photo(user, data, "whatsapp")
        if media.get("caption"):
            _pc_handle_text(user, media["caption"], "whatsapp")
    elif kind == "text":
        _pc_handle_text(user, (msg.get("text") or {}).get("body"), "whatsapp")
    elif kind == "interactive" and ((msg.get("interactive") or {}).get("button_reply") or {}).get("id", "").startswith("sugimg:"):
        # the owner's answer to a manufacturer photo: only her (the admin, or the alerts number)
        _, action, pid = msg["interactive"]["button_reply"]["id"].split(":", 2)
        if user.get("role") != "admin" and number != whatsapp_admin_number():
            return
        img = _apply_suggested_image(int(pid), action == "use", {"user_id": user["user_id"], "name": user.get("name")})
        conn = get_conn(); cur = conn.cursor()
        cur.execute("SELECT name FROM Products WHERE id = %s;", (int(pid),)); r = cur.fetchone(); cur.close(); conn.close()
        name = r[0] if r else "המוצר"
        send_whatsapp(number, "כבר החלטת על התמונה של המוצר הזה 🙂" if img is None else
                      (f"✅ התמונה של {name} הוחלפה לתמונת היצרן." if action == "use" else f"👍 נשארה התמונה שלנו ל{name}."))
    else:
        _pc_say(user["user_id"], "אני מבין רק תמונות והודעות כתובות 🙂\n\n" + PC_HELP, channel="whatsapp")

WA_WINDOW_HOURS = 23.5          # Meta: a business may write first only within 24h of the person's last message

def _wa_note_inbound(numbers):
    """When each number last wrote to the shop's WhatsApp (kept in settings, so a restart doesn't lose it)."""
    try:
        conn = get_conn(); cur = conn.cursor()
        for n in numbers:
            if n:
                _setting_set(cur, f"wa_last_in:{n}", str(int(time_module.time())))
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print(f"[WHATSAPP] saving the last message time failed: {e}")

def _on_whatsapp(n):
    """True when this number gets WhatsApp messages from the products bot right now: they wrote to it in the last
    24 hours. Outside that window Meta accepts a message but never delivers it."""
    if not n:
        return False
    try:
        conn = get_conn(); cur = conn.cursor()
        t = _setting_get(cur, f"wa_last_in:{n}"); cur.close(); conn.close()
        return bool(t) and time_module.time() - float(t) < WA_WINDOW_HOURS * 3600
    except Exception:
        return False

def _owner_on_whatsapp():
    """The same for the owner. When it's False, the email (and push) is sent instead."""
    return _on_whatsapp(whatsapp_admin_number())

def _owner_alert(text, subject):
    """A warning for the owner: WhatsApp, and email + push too when WhatsApp can't reach her now."""
    if whatsapp_admin_number():
        send_whatsapp(whatsapp_admin_number(), text)
    if not _owner_on_whatsapp():
        _alert_admins(text, subject)

def _tell_owners(missed, reached, text, subject):
    """A customer wants to talk to the shop. missed: owners the customer-messages bot couldn't reach. They get it from the
    products bot when it can reach them, and if someone is still missing, it goes by push and email to the admins."""
    admin = whatsapp_admin_number()
    if admin and admin not in missed + reached:
        missed = missed + [admin]
    if [n for n in missed if not (_on_whatsapp(n) and send_whatsapp(n, text))]:
        _alert_admins(text, subject)

def _alert_admins(text, subject):
    try:
        push_to_admins(subject, text[:120], "/app")
    except Exception as e:
        print(f"[ALERT] push failed: {e}")
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT email FROM users WHERE role = 'admin' AND active AND email IS NOT NULL;")
    emails = [r[0] for r in cur.fetchall()]; cur.close(); conn.close()
    for to in emails:
        _send_order_email(to, subject, text.split("\n"), f"{SITE_URL}/app", button="לאפליקציית המוצרים")

def _shop_facts():
    """Address, phone and opening hours as the site shows them, for the customer-messages bot's automatic answer."""
    today = get_store_status()
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT day_name, is_closed, opening_time, closing_time FROM weekly_hours ORDER BY day_of_week;")
    groups = []                                          # neighbouring days with the same hours go on one line
    for name, closed, start, end in cur.fetchall():
        name, h = name.removeprefix("יום ").strip(), "סגור" if closed else f"{start}-{end}"
        if groups and groups[-1][2] == h:
            groups[-1][1] = name
        else:
            groups.append([name, name, h])
    cur.close(); conn.close()
    c = _get_contact()
    return {"address": c["address"], "phone": c["phone"], "email": c["email"], "wolt": WOLT_URL,
            "map": "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(c["address"] or ""), "today": today["opening_hours"],
            "hours": "\n".join((a if a == b else f"{a} עד {b}") + f": {h}" for a, b, h in groups)}

# Dad's bot for messages to customers: another number, on the same webhook address
import broadcast
broadcast.setup(get_conn=get_conn, request=_wa_request, upload=_wa_upload, number=_wa_number, log=_log_notify, alert=_owner_alert, tell=_tell_owners,
                site=SITE_URL, shop=_shop_facts)

async def _broadcast_loop():
    import asyncio
    await asyncio.sleep(90)
    while True:
        await asyncio.to_thread(broadcast.tick)
        await asyncio.sleep(600)

@app.get("/join")
def join_updates():
    """The link (and QR code) for customers who want the shop's WhatsApp updates."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(broadcast.join_url() or "/", status_code=302, headers={"Cache-Control": "no-store"})

def _wa_log_failed_statuses(statuses):
    """Meta reports a message it accepted but couldn't deliver (e.g. outside the 24h window): logged, so the
    notification log shows it."""
    for st in statuses:
        if st.get("status") != "failed":
            continue
        err = (st.get("errors") or [{}])[0]
        n = _wa_number(st.get("recipient_id") or "")
        _log_notify("whatsapp", "•" * max(0, len(n) - 4) + n[-4:], "הודעה לא נמסרה", False,
                    f"{err.get('code', '')} {err.get('title') or err.get('message') or ''}"[:200]
                    + (" (עברו 24 שעות מההודעה האחרונה שלה לבוט)" if str(err.get("code")) == "131047" else ""))

@app.get("/api/whatsapp/webhook")
def whatsapp_verify(request: Request):
    """Meta checks the webhook address once, when it is saved in the app's settings."""
    q = request.query_params
    token = os.environ.get("WHATSAPP_VERIFY_TOKEN", "")
    if q.get("hub.mode") == "subscribe" and token and hmac.compare_digest(q.get("hub.verify_token", ""), token):
        return Response(q.get("hub.challenge", ""), media_type="text/plain")
    raise HTTPException(status_code=403, detail="Forbidden")

@app.post("/api/whatsapp/webhook")
async def whatsapp_webhook(request: Request):
    """Messages sent to the shop's WhatsApp number. Answered 200 right away; the work runs in the background."""
    ip = request.client.host if request.client else "?"
    _simple_rate_limit(_wa_hits, ip, 600, 60, "Too many requests")
    raw = await request.body()
    if len(raw) > 1_000_000:
        raise HTTPException(status_code=413, detail="Payload too large")
    secret = os.environ.get("WHATSAPP_APP_SECRET", "")
    sig = request.headers.get("X-Hub-Signature-256", "")
    def signed(key):
        return bool(key) and hmac.compare_digest(sig, "sha256=" + hmac.new(key.encode(), raw, hashlib.sha256).hexdigest())
    from_shop_app = signed(secret)
    if not from_shop_app and not signed(broadcast.app_secret()):
        now = time_module.time()
        if now - _wa_bad_sig_logged[0] > 600:            # at most once in 10 minutes
            _wa_bad_sig_logged[0] = now
            _log_notify("whatsapp", "Meta", "הודעה נכנסת לצ'אט המוצרים", False,
                        "חסר WHATSAPP_APP_SECRET ב-Railway" if not secret else
                        "החתימה של מטא לא תואמת. כנראה ש-WHATSAPP_APP_SECRET לא תואם ל-App secret של האפליקציה במטא (App settings ← Basic).")
        raise HTTPException(status_code=401, detail="Bad signature")
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    now = time_module.time()
    for k in [k for k, t in _wa_seen.items() if now - t > 3600]:
        _wa_seen.pop(k, None)
    msgs = []
    for entry in body.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            if broadcast.is_mine(value):                 # the customer-messages bot has its own number
                new = [m for m in value.get("messages") or [] if m.get("id") and m["id"] not in _wa_seen]
                _wa_seen.update({m["id"]: now for m in new})
                threading.Thread(target=broadcast.handle_value, args=(value, new), daemon=True).start()
                continue
            if not from_shop_app:                        # signed by the other bot's app: only its own number counts
                continue
            _wa_log_failed_statuses((change.get("value") or {}).get("statuses") or [])
            for m in (change.get("value") or {}).get("messages") or []:
                if m.get("id") and m["id"] not in _wa_seen:      # Meta may deliver the same message twice
                    _wa_seen[m["id"]] = now
                    msgs.append(m)
    if msgs:
        _wa_note_inbound({_wa_number(m.get("from")) for m in msgs})
        photos = [_wa_number(m.get("from")) for m in msgs if m.get("type") == "image"]
        with _pc_lock:
            for n in photos:
                _pc_wa_inflight[n] += 1
        def run():
            for m in msgs:                                       # in order: a photo before its caption's price
                try:
                    _wa_handle(m)
                except Exception as e:
                    print(f"[WHATSAPP] handling a message failed: {e}")
                    _log_notify("whatsapp", "צ'אט המוצרים", "טיפול בהודעה נכנסת", False, str(e)[:200])
                finally:
                    if m.get("type") == "image":
                        n = _wa_number(m.get("from"))
                        with _pc_lock:
                            _pc_wa_inflight[n] = max(0, _pc_wa_inflight[n] - 1)
                            user = _pc_wa_skipped.pop(n, None) if _pc_wa_inflight[n] == 0 else None
                        if user:
                            _pc_schedule(user, "whatsapp")    # the check a text skipped while it was downloading
            if whatsapp_admin_number() in {_wa_number(m.get("from")) for m in msgs}:
                try:
                    _channel_flush()                              # she wrote, so posts waiting for the channel can go out
                except Exception as e:
                    print(f"[CHANNEL] sending the waiting posts failed: {e}")
        threading.Thread(target=run, daemon=True).start()
    return {"ok": True}

@app.get("/uploads")
@app.get("/uploads.html")
def serve_my_uploads():
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads.html"), headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/add")
@app.get("/add.html")
def serve_product_chat():
    return FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "add.html"), headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


STATIC_DIR_ROOT = os.path.dirname(os.path.abspath(__file__))

# --- Static files (HTML, logo, robots.txt) ---
STATIC_DIR = os.path.dirname(os.path.abspath(__file__))

# Stop browsers (especially on phones) from caching old HTML,
# so visitors see a new deploy right away without clearing the cache.
_NO_CACHE_HTML = {"Cache-Control": "no-cache, no-store, must-revalidate"}

@app.get("/")
def serve_index():
    return HTMLResponse(_render_index_html(), headers=_NO_CACHE_HTML)

@app.get("/admin.html")
def serve_admin():
    return FileResponse(os.path.join(STATIC_DIR, "admin.html"), headers=_NO_CACHE_HTML)

@app.get("/staff.html")
def serve_staff():
    return FileResponse(os.path.join(STATIC_DIR, "staff.html"), headers=_NO_CACHE_HTML)

@app.get("/orders")
@app.get("/orders.html")
def serve_staff_orders():
    return FileResponse(os.path.join(STATIC_DIR, "orders.html"), headers=_NO_CACHE_HTML)

@app.get("/app")
@app.get("/app.html")
def serve_staff_app():
    return FileResponse(os.path.join(STATIC_DIR, "app.html"), headers=_NO_CACHE_HTML)

@app.get("/staff-alerts.js")
def serve_staff_alerts():
    return FileResponse(os.path.join(STATIC_DIR, "staff-alerts.js"), media_type="application/javascript", headers={"Cache-Control": "no-cache"})

@app.get("/wolt-helper")
@app.get("/wolt-helper.html")
def serve_wolt_helper():
    return FileResponse(os.path.join(STATIC_DIR, "wolt-helper.html"), headers=_NO_CACHE_HTML)

@app.get("/photos")
@app.get("/photos.html")
def serve_photos():
    return FileResponse(os.path.join(STATIC_DIR, "photos.html"), headers=_NO_CACHE_HTML)

@app.get("/ui-inputs.js")
def serve_ui_inputs():
    return FileResponse(os.path.join(STATIC_DIR, "ui-inputs.js"), media_type="application/javascript", headers={"Cache-Control": "no-cache"})

@app.get("/keep-place.js")
def serve_keep_place():
    return FileResponse(os.path.join(STATIC_DIR, "keep-place.js"), media_type="application/javascript", headers={"Cache-Control": "no-cache"})

@app.get("/reel-looks.jpg")
def serve_reel_looks():
    """The three looks of the product Reels, side by side (the picker in the admin panel)."""
    return FileResponse(os.path.join(STATIC_DIR, "reel-looks.jpg"), headers={"Cache-Control": "public, max-age=86400"})

@app.get("/logo-web.jpg")
def serve_logo_web():
    # Optimized logo (~65KB instead of 2MB) for the site itself
    return FileResponse(os.path.join(STATIC_DIR, "logo-web.jpg"), headers={"Cache-Control": "public, max-age=604800"})

@app.get("/logo.jpg")
def serve_logo():
    # Old links and social previews point here; serve the optimized logo
    return FileResponse(os.path.join(STATIC_DIR, "logo-web.jpg"), headers={"Cache-Control": "public, max-age=604800"})

# --- Links page (/links): one address for the bio of every social network ---
# Shown as saved in the admin panel; an empty value hides the button.
LINKS_DEFAULTS = {
    "facebook": "",     # empty until saved: filled from the connected Meta page (see _links_find_facebook)
    "instagram": "https://www.instagram.com/bake.and.party/",
    "tiktok": "https://www.tiktok.com/@bakeparty6",
    "whatsapp_channel": "https://whatsapp.com/channel/0029Vb9XfHd9RZAggsO6hb3D",
}
_LINK_HOSTS = {"facebook": ("facebook.com", "fb.com"), "instagram": ("instagram.com",), "tiktok": ("tiktok.com",),
               "whatsapp_channel": ("whatsapp.com",)}
_LINK_NAMES = {"facebook": "פייסבוק", "instagram": "אינסטגרם", "tiktok": "טיקטוק", "whatsapp_channel": "ערוץ הוואטסאפ"}
_links_fb_tried = 0.0

def _links_find_facebook():
    """Saves the address of the connected Facebook page, once, unless the owner has already set one."""
    try:
        url = f"https://www.facebook.com/{social.find_accounts()['page_id']}"
        conn = get_conn(); cur = conn.cursor()
        cur.execute("INSERT INTO settings (key, value) VALUES ('link_facebook', %s) ON CONFLICT (key) DO NOTHING;", (url,))
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print(f"[LINKS] facebook page lookup failed: {e}")

def _get_links():
    global _links_fb_tried
    conn = get_conn(); cur = conn.cursor()
    cur.execute("SELECT key, value FROM settings WHERE key = ANY(%s);", ([f"link_{k}" for k in LINKS_DEFAULTS],))
    data = dict(cur.fetchall()); cur.close(); conn.close()
    if "link_facebook" not in data and social.meta_token() and time_module.time() - _links_fb_tried > 600:
        _links_fb_tried = time_module.time()
        threading.Thread(target=_links_find_facebook, daemon=True).start()    # never keeps a visitor waiting for Meta
    return {k: data.get(f"link_{k}", d) for k, d in LINKS_DEFAULTS.items()}

class LinksBody(BaseModel):
    facebook: str = ""
    instagram: str = ""
    tiktok: str = ""
    whatsapp_channel: str = ""

@app.get("/api/admin/links")
def admin_get_links(sess: dict = Depends(require_admin)):
    links = _get_links()
    if not links["facebook"] and social.meta_token():
        _links_find_facebook()      # here we do wait, so the form shows the address it found
        links = _get_links()
    return links

@app.put("/api/admin/links")
def admin_save_links(body: LinksBody, sess: dict = Depends(require_admin)):
    vals = {}
    for k, hosts in _LINK_HOSTS.items():
        v = getattr(body, k).strip()
        if v:
            if "://" not in v:
                v = "https://" + v
            try:
                u = urllib.parse.urlsplit(v); host = (u.hostname or "").lower()
            except ValueError:
                u = None; host = ""
            if not u or u.scheme not in ("http", "https") or not any(host == h or host.endswith("." + h) for h in hosts):
                raise HTTPException(status_code=400, detail=f"הקישור של {_LINK_NAMES[k]} לא נראה תקין. צריך להעתיק את הכתובת המלאה.")
        vals[k] = v
    conn = get_conn(); cur = conn.cursor()
    for k, v in vals.items():
        # A Facebook address that was never found isn't "hidden on purpose": keep looking for it
        if v or k != "facebook" or _setting_get(cur, "link_facebook") is not None:
            _setting_set(cur, f"link_{k}", v)
    conn.commit(); cur.close(); conn.close()
    return vals

_LINK_ICONS = {
    "site": "M12 2 3 6v2h18V6zM4 10v11h7v-6h5v6h4V10zm3 3h2v3H7z",
    "whatsapp": "M16.005 3C9.377 3 4 8.373 4 15c0 2.34.68 4.523 1.86 6.36L4 29l7.84-1.83A11.93 11.93 0 0 0 16.005 27C22.633 27 28 21.627 28 15S22.633 3 16.005 3zm0 21.7c-1.94 0-3.75-.53-5.31-1.45l-.38-.22-4.65 1.09 1.11-4.53-.25-.4A9.63 9.63 0 0 1 6.3 15c0-5.36 4.36-9.7 9.7-9.7 5.36 0 9.7 4.34 9.7 9.7 0 5.36-4.34 9.7-9.7 9.7zm5.32-7.27c-.29-.15-1.72-.85-1.99-.95-.27-.1-.46-.15-.66.15-.2.29-.76.95-.93 1.15-.17.2-.34.22-.63.07-.29-.15-1.22-.45-2.32-1.43-.86-.76-1.44-1.71-1.6-2-.17-.29-.02-.45.13-.6.13-.13.29-.34.44-.51.15-.17.2-.29.29-.49.1-.2.05-.37-.02-.51-.07-.15-.66-1.59-.9-2.18-.24-.57-.48-.5-.66-.51-.17-.01-.37-.01-.56-.01-.2 0-.51.07-.78.37-.27.29-1.02 1-1.02 2.43 0 1.43 1.05 2.81 1.19 3 .15.2 2.06 3.14 5 4.4.7.3 1.24.48 1.67.62.7.22 1.34.19 1.84.12.56-.08 1.72-.7 1.97-1.38.24-.68.24-1.26.17-1.38-.07-.13-.26-.2-.55-.35z",
    "wolt": "M6 8V7a6 6 0 0 1 12 0v1h3l-1 13a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1L3 8zm2 0h8V7a4 4 0 0 0-8 0z",
    "guide": "M5 2h10l5 5v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1zm3 8v2h8v-2zm0 4v2h8v-2z",
    "channel": "M3 10v4h3l9 5V5L6 10zm15-1.5v7a4 4 0 0 0 0-7z",
    "instagram": "M7.5 2h9A5.5 5.5 0 0 1 22 7.500v9a5.500 5.500 0 0 1-5.500 5.500h-9A5.500 5.500 0 0 1 2 16.500v-9A5.500 5.500 0 0 1 7.500 2zm0 2A3.500 3.500 0 0 0 4 7.500v9A3.500 3.500 0 0 0 7.500 20h9a3.500 3.500 0 0 0 3.500-3.500v-9A3.500 3.500 0 0 0 16.500 4zM12 7a5 5 0 1 1 0 10 5 5 0 0 1 0-10zm0 2a3 3 0 1 0 0 6 3 3 0 0 0 0-6zm5.200-3.400a1.200 1.200 0 1 1 0 2.400 1.200 1.200 0 0 1 0-2.400z",
    "facebook": "M13.500 22v-8.500h2.900l.5-3.500h-3.400V7.800c0-1 .4-1.800 1.900-1.800H17V2.900A20 20 0 0 0 14.500 2.700c-2.600 0-4.400 1.600-4.400 4.500V10H7.200v3.500h2.900V22z",
    "tiktok": "M16.500 2h-3.400v13.400a2.700 2.700 0 1 1-2.700-2.700c.3 0 .5 0 .8.1V9.300a6.200 6.200 0 1 0 5.300 6.100V8.600A7.600 7.600 0 0 0 21 10V6.600A4.500 4.500 0 0 1 16.500 2z",
    "mail": "M3 5h18a1 1 0 0 1 1 1v.700l-10 6-10-6V6a1 1 0 0 1 1-1zm-1 4v9a1 1 0 0 0 1 1h18a1 1 0 0 0 1-1V9l-10 6z",
}

def _links_items():
    c, l = _get_contact(), _get_links()
    ig = re.search(r"instagram\.com/([\w.]+)", l["instagram"]); tt = re.search(r"tiktok\.com/(@[\w.]+)", l["tiktok"])
    wa = re.sub(r"\D", "", c["whatsapp"] or "")
    items = [   # icon, color, title, subtitle, address
        ("site", "", "לאתר ולכל המוצרים", "הזמנה מראש ואיסוף מהחנות", "/"),
        ("wolt", "#0087BD", "הזמנה בוולט", "משלוח עד הבית", WOLT_URL),
        ("guide", "#B8862F", "המדריך לדף סוכר מושלם", "איך מניחים, לפי סוג הציפוי", "/guide/sugar-sheet"),
        ("whatsapp", "#1FAF55", "וואטסאפ", "שאלות? כתבו לנו", f"https://wa.me/{wa}" if wa else ""),
        ("channel", "#128C7E", "ערוץ הוואטסאפ", "מוצרים חדשים ורעיונות לאפייה", l["whatsapp_channel"]),
        ("instagram", "#C13584", "אינסטגרם", "@" + ig.group(1) if ig else "", l["instagram"]),
        ("facebook", "#1877F2", "פייסבוק", "Bake & Party", l["facebook"]),
        ("tiktok", "#111111", "טיקטוק", tt.group(1) if tt else "", l["tiktok"]),
        ("mail", "#8A5A6A", "מייל", c["email"], f"mailto:{c['email']}" if c["email"] else ""),
    ]
    return [i for i in items if i[4]]

@app.get("/guide/sugar-sheet")
def serve_sugar_sheet_guide():
    with open(os.path.join(STATIC_DIR, "guide-sugar-sheet.html"), encoding="utf-8") as f:
        return HTMLResponse(f.read().replace("{{SITE_URL}}", _e(SITE_URL)), headers=_NO_CACHE_HTML)

@app.get("/guide-sugar-sheet.jpg")
def serve_sugar_sheet_image():
    return FileResponse(os.path.join(STATIC_DIR, "guide-sugar-sheet.jpg"), headers={"Cache-Control": "public, max-age=86400"})

@app.get("/links")
@app.get("/links.html")
def serve_links():
    rows = []
    for icon, color, title, sub, url in _links_items():
        box = "0 0 32 32" if icon == "whatsapp" else "0 0 24 24"
        attrs = ' class="main"' if icon == "site" else ' target="_blank" rel="noopener"' if url.startswith("http") else ""
        rows.append(f'    <li><a href="{_e(url)}"{attrs}><span class="ic" style="--c:{color or "#fff"}"><svg viewBox="{box}" aria-hidden="true">'
                    f'<path fill-rule="evenodd" d="{_LINK_ICONS[icon]}"/></svg></span><span class="tx"><b>{_e(title)}</b>'
                    + (f'<span><bdi>{_e(sub)}</bdi></span>' if sub else "") + "</span></a></li>")
    c = _get_contact()
    with open(os.path.join(STATIC_DIR, "links.html"), encoding="utf-8") as f:
        page = f.read()
    for key, val in (("SITE_URL", SITE_URL), ("ADDRESS", c["address"]), ("PHONE", c["phone"]),
                     ("TEL", "tel:" + re.sub(r"[^0-9+]", "", c["phone"] or "")),
                     ("MAP", "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(c["address"] or ""))):
        page = page.replace("{{" + key + "}}", _e(val))
    return HTMLResponse(page.replace("{{LINKS}}", "\n".join(rows)), headers=_NO_CACHE_HTML)

@app.get("/privacy")
@app.get("/privacy.html")
def serve_privacy():
    """Privacy policy (also the link required by Google's sign-in consent screen)."""
    c = _get_contact()
    page = open(os.path.join(STATIC_DIR, "privacy.html"), encoding="utf-8").read()
    for key, val in (("SITE_URL", SITE_URL), ("ADDRESS", c["address"]), ("PHONE", c["phone"]), ("EMAIL", c["email"])):
        page = page.replace("{{" + key + "}}", _html_escape(val or ""))
    return HTMLResponse(page, headers=_NO_CACHE_HTML)

@app.get("/returns")
@app.get("/returns.html")
def serve_returns():
    """Return / exchange policy page."""
    c = _get_contact()
    page = open(os.path.join(STATIC_DIR, "returns.html"), encoding="utf-8").read()
    for key, val in (("SITE_URL", SITE_URL), ("ADDRESS", c["address"]), ("PHONE", c["phone"]), ("EMAIL", c["email"]),
                     ("DAYS", str(RETURN_DAYS)), ("MIN_PRICE", str(RETURN_MIN_PRICE))):
        page = page.replace("{{" + key + "}}", _html_escape(val or ""))
    return HTMLResponse(page, headers=_NO_CACHE_HTML)

@app.get("/robots.txt")
def serve_robots():
    path = os.path.join(STATIC_DIR, "robots.txt")
    if os.path.exists(path):
        return FileResponse(path)
    raise HTTPException(status_code=404)