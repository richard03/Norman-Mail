"""Přihlášení přes Google (OAuth 2.0 pro desktopové aplikace s PKCE a loopback přesměrováním)."""

import base64
import hashlib
import json
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from google_client import BUILTIN_NAME, build_client_file, parse_client
from i18n import t as tr
from store import DATA_DIR

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = "https://mail.google.com/ openid email"
CONFIG_FILE = DATA_DIR / "google_client.json"  # vlastní klient uživatele (má přednost před vestavěným)
PENDING_TTL = 600  # s – jak dlouho čekáme na dokončení přihlášení

GMAIL_SERVERS = {
    "imap_host": "imap.gmail.com", "imap_port": 993, "imap_security": "ssl",
    "smtp_host": "smtp.gmail.com", "smtp_port": 465, "smtp_security": "ssl",
}


class OAuthError(Exception):
    """Chyba přihlášení přes Google s hláškou pro uživatele."""

class ReauthenticationRequired(OAuthError):
    """Účet potřebuje nové přihlášení uživatele."""



def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


# --------------------------------------------------------------------------
# Konfigurace OAuth klienta (z Google Cloud Console)
# --------------------------------------------------------------------------

def _builtin_file() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / BUILTIN_NAME
    return build_client_file()  # spuštění ze zdrojáků: stejný klient, jaký se přibalí do exe


def load_config():
    for path in (CONFIG_FILE, _builtin_file()):
        try:
            cfg = parse_client(path.read_text("utf-8"))
        except OSError:
            continue
        if cfg:
            return cfg
    return None


def save_config(client_id: str, client_secret: str):
    client_id, client_secret = (client_id or "").strip(), (client_secret or "").strip()
    if not client_id.endswith(".apps.googleusercontent.com"):
        raise OAuthError(tr("err.oauthClientId"))
    if not client_secret:
        raise OAuthError(tr("err.oauthClientSecret"))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps({"client_id": client_id, "client_secret": client_secret}, indent=2), "utf-8")


def _require_config():
    cfg = load_config()
    if not cfg:
        raise OAuthError(tr("err.oauthNotConfigured"))
    return cfg


def _post(data: dict) -> dict:
    req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(data).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            if r.geturl() != TOKEN_URL:
                raise OAuthError(tr("err.oauthIdentity"))
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
        except ValueError:
            body = {}
        code = body.get("error", f"HTTP {e.code}")
        if code == "invalid_grant":
            raise ReauthenticationRequired(tr("err.oauthRevoked"))
        if code == "invalid_client":
            raise OAuthError(tr("err.oauthInvalidClient"))
        raise OAuthError(tr("err.oauthError", error=body.get("error_description") or code))
    except OSError as e:
        raise OAuthError(tr("err.oauthNetwork", error=e))


# --------------------------------------------------------------------------
# Průběh přihlášení
# --------------------------------------------------------------------------

_pending = {}
_lock = threading.Lock()


def start(redirect_uri: str, meta: dict):
    """Připraví přihlášení. Vrací (URL pro prohlížeč, state)."""
    cfg = _require_config()
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(64)
    nonce = secrets.token_urlsafe(24)
    with _lock:
        now = time.time()
        for k in [k for k, v in _pending.items() if now - v["created"] > PENDING_TTL]:
            del _pending[k]
        _pending[state] = {**meta, "verifier": verifier, "nonce": nonce, "config": cfg, "redirect_uri": redirect_uri,
                           "created": now, "status": "pending", "error": None, "account_id": None}
    params = {
        "client_id": cfg["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",
        "prompt": "consent",  # zajistí, že Google vrátí refresh token
        "state": state,
        "nonce": nonce,
        "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
        "code_challenge_method": "S256",
    }
    if meta.get("email"):
        params["login_hint"] = meta["email"]
    return AUTH_URL + "?" + urllib.parse.urlencode(params), state


def get_pending(state):
    with _lock:
        entry = _pending.get(state or "")
        if not entry or time.time() - entry["created"] > PENDING_TTL:
            return None
        return _status(entry)


def claim(state):
    """Vyhradí jednu platnou odpověď pro zpracování a odebere její přihlašovací údaje ze sledování stavu."""
    with _lock:
        entry = _pending.get(state or "")
        if not entry or entry["status"] != "pending" or time.time() - entry["created"] > PENDING_TTL:
            return None
        _pending[state] = {**_status(entry), "status": "processing", "created": entry["created"]}
        return entry


def _status(entry):
    return {key: entry[key] for key in ("status", "error", "account_id")}


def has_pending() -> bool:
    """Čeká nějaké přihlášení na návrat z prohlížeče?"""
    with _lock:
        now = time.time()
        return any(v["status"] in ("pending", "processing") and now - v["created"] <= PENDING_TTL
                   for v in _pending.values())


def finish(state, account_id=None, error=None):
    with _lock:
        if state in _pending and _pending[state]["status"] == "processing":
            _pending[state].update(status="error" if error else "done", error=error, account_id=account_id)


def exchange(code: str, entry: dict) -> dict:
    """Vymění autorizační kód za tokeny. Vrací dict s email, refresh_token, access_token, expires_in."""
    cfg = entry["config"]
    res = _post({
        "grant_type": "authorization_code",
        "code": code,
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
        "redirect_uri": entry["redirect_uri"],
        "code_verifier": entry["verifier"],
    })
    if not res.get("refresh_token"):
        raise OAuthError(tr("err.oauthNoRefresh"))
    if "https://mail.google.com/" not in res.get("scope", "").split():
        raise OAuthError(tr("err.oauthNoScope"))
    # OIDC Core 3.1.3.7 umožňuje ověřit původ tokenu pomocí TLS při přímé odpovědi token endpointu.
    try:
        _, payload, _ = res["id_token"].split(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if not isinstance(claims, dict):
            raise ValueError
    except (KeyError, TypeError, AttributeError, ValueError):
        raise OAuthError(tr("err.oauthIdentity")) from None
    client_id = cfg["client_id"]
    now = time.time()
    if (claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com")
            or claims.get("aud") not in (client_id, [client_id])
            or claims.get("azp", client_id) != client_id
            or type(claims.get("exp")) is not int or claims["exp"] <= now
            or type(claims.get("iat")) is not int or claims["iat"] > now + 60
            or claims.get("nonce") != entry["nonce"]
            or not isinstance(claims.get("sub"), str) or not claims["sub"]):
        raise OAuthError(tr("err.oauthIdentity"))
    email = claims.get("email")
    if not isinstance(email, str) or not email.strip() or claims.get("email_verified") is not True:
        raise OAuthError(tr("err.oauthNoEmail"))
    return {"email": email, "refresh_token": res["refresh_token"],
            "access_token": res["access_token"], "expires_in": int(res.get("expires_in", 3600))}


# --------------------------------------------------------------------------
# Přístupové tokeny
# --------------------------------------------------------------------------

_tokens = {}  # acc_id -> (access_token, expiry, refresh_token)


def seed(acc_id, access_token, expires_in, refresh_token):
    _tokens[acc_id] = (access_token, time.time() + expires_in, refresh_token)


def access_token(acc: dict) -> str:
    """Platný přístupový token pro účet (acc["password"] obsahuje refresh token)."""
    cached = _tokens.get(acc["id"])
    if cached and cached[2] == acc["password"] and cached[1] > time.time() + 60:
        return cached[0]
    if not acc.get("password"):
        raise ReauthenticationRequired(tr("err.oauthMissing"))
    cfg = _require_config()
    res = _post({"grant_type": "refresh_token", "refresh_token": acc["password"],
                 "client_id": cfg["client_id"], "client_secret": cfg["client_secret"]})
    seed(acc["id"], res["access_token"], int(res.get("expires_in", 3600)), acc["password"])
    return res["access_token"]


def xoauth2_string(acc: dict) -> str:
    return f"user={acc['username']}\x01auth=Bearer {access_token(acc)}\x01\x01"
