"""Minimal Google Sheets access with a service account (the JSON key in GOOGLE_SERVICE_ACCOUNT_JSON).
Used to write new products straight into the Google Sheet that Wolt's Merchant Admin imports from.
The sheet has to be shared with the service account's email (as editor)."""
import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

SCOPE = "https://www.googleapis.com/auth/spreadsheets"
_token = {"value": None, "exp": 0}


def _key():
    raw = (os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
    if not raw:
        return None
    try:
        if not raw.startswith("{"):          # also accept the JSON base64-encoded
            raw = base64.b64decode(raw).decode("utf-8")
        k = json.loads(raw)
        return k if k.get("client_email") and k.get("private_key") else None
    except Exception:
        return None


def configured():
    return _key() is not None


def client_email():
    k = _key()
    return k["client_email"] if k else None


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _access_token():
    if _token["value"] and _token["exp"] > time.time() + 60:
        return _token["value"]
    k = _key()
    if not k:
        raise RuntimeError("Google service account is not configured")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    now = int(time.time())
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64(json.dumps({"iss": k["client_email"], "scope": SCOPE, "aud": k.get("token_uri") or "https://oauth2.googleapis.com/token",
                              "iat": now, "exp": now + 3600}).encode())
    pkey = serialization.load_pem_private_key(k["private_key"].encode(), password=None)
    sig = _b64(pkey.sign(f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256()))
    body = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                   "assertion": f"{head}.{claims}.{sig}"}).encode()
    req = urllib.request.Request(k.get("token_uri") or "https://oauth2.googleapis.com/token", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.loads(r.read())
    _token.update(value=d["access_token"], exp=time.time() + int(d.get("expires_in", 3600)))
    return _token["value"]


class SheetError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _call(method, url, body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + _access_token(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", {}).get("message", "")
        except Exception:
            msg = ""
        raise SheetError(e.code, msg or str(e))


def sheet_id_from_url(url):
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]{20,})", str(url or ""))
    if m:
        return m.group(1)
    s = str(url or "").strip()
    return s if re.fullmatch(r"[A-Za-z0-9_-]{20,}", s) else None


BASE = "https://sheets.googleapis.com/v4/spreadsheets/"


def info(sid):
    """Title and tab names."""
    d = _call("GET", BASE + sid + "?fields=properties.title,sheets.properties.title")
    return d.get("properties", {}).get("title"), [s["properties"]["title"] for s in d.get("sheets", [])]


def read(sid, tab):
    """All rows of a tab, as raw values (numbers and booleans stay typed)."""
    rng = urllib.parse.quote(f"'{tab}'")
    d = _call("GET", BASE + sid + f"/values/{rng}?valueRenderOption=UNFORMATTED_VALUE&dateTimeRenderOption=FORMATTED_STRING")
    return d.get("values", [])


def replace(sid, tab, rows):
    """Clear a tab and write these rows from A1, values as given (RAW)."""
    rng = urllib.parse.quote(f"'{tab}'")
    _call("POST", BASE + sid + f"/values/{rng}:clear", {})
    _call("PUT", BASE + sid + f"/values/{rng}!A1?valueInputOption=RAW", {"range": f"'{tab}'!A1", "majorDimension": "ROWS",
                                                                          "values": [[("" if v is None else v) for v in r] for r in rows]})
