"""Norman Mail – jádro aplikace (Flask). V desktopové verzi (main.py) neběží žádný server: rozhraní volá
endpointy přes most pywebview uvnitř procesu. Jako skutečný server na 127.0.0.1 běží jen při vývoji
(tools/dev_server.py) a krátce při přihlášení přes Google (návrat z prohlížeče na /oauth/callback)."""

import base64
import io
import logging
import os
import re
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from html import escape
from urllib.parse import urlparse

from flask import Flask, abort, jsonify, redirect, request, send_file
from werkzeug.serving import make_server

import bayes
import db
import google_oauth
import i18n
from i18n import t as tr
import langupdate
import layout
import macos
import mail
import plugins
import sync
import taskbar
import updater
from store import DATA_DIR, KEYRING_OK, AccountStore, ValidationError, login_target, normalize, portable_dir
from version import VERSION

HOST = "127.0.0.1"
PORT = int(os.environ.get("MAILER_PORT", "8765"))
EMBEDDED = False  # desktopová verze: žádný trvalý server (nastavuje main.py)
QUIT = None  # zavře okno desktopové aplikace (nastavuje main.py; restart po aktualizaci)
PAGE_SIZE = 50
UNIFIED_PAGE_SIZE = 30
LOCAL_HOSTS = {"127.0.0.1", "localhost"}

log = logging.getLogger("mailer.app")
app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 40 * 1024 * 1024  # přílohy v base64
store = AccountStore()
pool = mail.ImapPool()     # spojení pro akce uživatele
bg_pool = mail.ImapPool()  # samostatná spojení pro práci na pozadí (kontext, hromadný spam)
jobs = {}                  # id -> stav úlohy na pozadí
jobs_lock = threading.Lock()
context_seq = {}           # acc_id -> pořadové číslo posledního požadavku na kontext
database = db.Database()   # lokální cache metadat a těl zpráv
syncer = sync.SyncManager(store, database, mail.ImapPool())  # vlastní spojení pro synchronizaci


def refresh_my_addresses():
    """Adresy účtů do databáze – podle nich se pozná, zda je zpráva přímo pro mě (Důležité / Vzít na vědomí)."""
    for a in store.list_public():
        database.set_my_addresses(a["id"], {a["email"], a.get("username") or ""})


def migrate_language():
    """Do verze 1.0.2 znamenal nezvolený jazyk „podle Windows“, teď angličtinu. Kdo aplikaci už používá
    (má účet), dostane natrvalo jazyk, který viděl dosud, aby se mu po aktualizaci nepřepnul."""
    if not database.settings()["language"] and store.list_public():
        win = i18n.system_language()
        database.update_settings({"language": win if win in {l["code"] for l in i18n.languages()} else i18n.BASE})


refresh_my_addresses()
migrate_language()
i18n.set_language(database.settings()["language"])
database.usersync.attach_store(store)
database.usersync.on_changed = lambda: plugins.emit("user_data_changed")


class _SyncedAccounts:
    store = store

    @staticmethod
    def account_saved(acc_id):
        drop_connections(acc_id)
        syncer.clear_error(acc_id)

    @staticmethod
    def account_deleted(acc_id):
        drop_connections(acc_id)
        syncer.clear_error(acc_id)
        database.delete_account(acc_id)


def import_user_data(src, key, *, sections):
    summary = database.usersync.import_(src, key, _SyncedAccounts, sections=sections)
    if summary["applied"]:
        refresh_my_addresses()
        if "language" in summary["settings"]:
            i18n.set_language(database.settings()["language"])
        database.bump()
        syncer.trigger()
    return summary


def start_background():
    """Spustí synchronizaci na pozadí (volá desktopová aplikace i webový režim)."""
    syncer.start()


def drop_connections(acc_id):
    pool.drop(acc_id)
    bg_pool.drop(acc_id)
    syncer.pool.drop(acc_id)


# --------------------------------------------------------------------------
# Zabezpečení: jen lokální přístup, ochrana proti CSRF a DNS rebindingu
# --------------------------------------------------------------------------

@app.before_request
def guard():
    if (request.host or "").rsplit(":", 1)[0] not in LOCAL_HOSTS:
        abort(403)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        # Vlastní hlavička vynutí CORS preflight, který cizí stránka neprojde.
        if request.headers.get("X-Mailer") != "1":
            abort(403)
        origin = request.headers.get("Origin")
        if origin and urlparse(origin).hostname not in LOCAL_HOSTS:
            abort(403)


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; object-src 'none'; frame-src 'self'; "
        "img-src 'self' data: https: http:; style-src 'self' 'unsafe-inline' https:; font-src 'self' data: https:"
    )
    return resp


@app.after_request
def plugin_api_event(resp):
    """Událost přístupná přes app.activity obsahuje šablonu trasy bez konkrétních ID."""
    if request.method in ("POST", "PUT", "DELETE") and request.path.startswith("/api/") \
            and resp.status_code < 400 and not request.path.startswith("/api/plugins") and request.url_rule is not None:
        plugins.emit("api_call", method=request.method, path=request.url_rule.rule, status=resp.status_code)
    return resp


@app.errorhandler(mail.MailError)
@app.errorhandler(ValidationError)
@app.errorhandler(google_oauth.OAuthError)
def handle_user_error(e):
    return jsonify(error=str(e)), 400


@app.errorhandler(Exception)
def handle_error(e):
    if hasattr(e, "code") and hasattr(e, "description"):  # HTTP výjimky Flasku
        return jsonify(error=e.description), e.code
    app.logger.exception("Chyba")
    return jsonify(error=mail.friendly_error(e)), 502


def account_or_404(acc_id):
    acc = store.get(acc_id)
    if acc is None:
        abort(404, tr("err.accountMissing"))
    return acc


def folder_arg(data=None):
    folder = (data or request.args).get("folder")
    if not folder:
        abort(400, tr("err.folderParamMissing"))
    return folder


# --------------------------------------------------------------------------
# Stránky a účty
# --------------------------------------------------------------------------

@app.get("/")
def index():  # jen vývojový server – desktop načítá static/index.html přímo
    return redirect("/static/index.html")


@app.get("/api/accounts")
def accounts_list():
    return jsonify(store.list_public())


@app.get("/api/info")
def info():
    return jsonify(keyring=KEYRING_OK)


SHORTCUT_NAME = "Norman Mail"


@app.get("/api/app")
def app_info():
    """Verze a stav zástupců (Nastavení → Aplikace)."""
    shortcuts = {}
    if EMBEDDED and sys.platform == "win32":  # na macOS se aplikace připíná v Docku
        for where in taskbar.CSIDL:
            try:
                shortcuts[where] = os.path.exists(taskbar.shortcut_path(where, SHORTCUT_NAME))
            except OSError:
                pass
    return jsonify(version=VERSION, portable=bool(portable_dir()), shortcuts=shortcuts, data_dir=str(DATA_DIR))


@app.get("/api/update")
def update_status():
    """Stav automatické aktualizace (Nastavení → O aplikaci)."""
    st = updater.status()
    err = st.pop("error")
    st["error"] = tr(err[0], **err[1]) if err else None
    st["auto"] = database.settings()["auto_update"]
    return jsonify(st)


@app.post("/api/update/check")
def update_check():
    updater.check_async()
    return jsonify(ok=True)


@app.post("/api/update/install")
def update_install():
    """Nainstaluje staženou verzi a restartuje aplikaci (zavře okno, main.py spustí novou verzi)."""
    if not EMBEDDED or QUIT is None:
        return jsonify(error=tr("error.desktopOnly")), 400
    try:
        updater.install(restart=True)
    except updater.UpdateError as e:
        return jsonify(error=tr(e.key, **e.params)), 409
    threading.Timer(0.3, QUIT).start()  # odpověď ještě stihne dojít do okna
    return jsonify(ok=True)


@app.post("/api/app/shortcut")
def app_shortcut():
    """Zástupce v nabídce Start / na ploše (aplikace je jediný exe bez instalátoru)."""
    where = (request.get_json(force=True) or {}).get("where")
    if not EMBEDDED or where not in taskbar.CSIDL:
        return jsonify(error=tr("error.desktopOnly")), 400
    try:
        taskbar.create_shortcut(where, SHORTCUT_NAME)
    except OSError as e:
        return jsonify(error=str(e)), 500
    return jsonify(ok=True)


def _save_account(acc_id):
    data = request.get_json(force=True)
    existing = store.get(acc_id) if acc_id else None
    # Typ přihlášení se z formuláře měnit nedá – OAuth účty vznikají přes /oauth/callback.
    data["auth"] = (existing or {}).get("auth") or "password"
    if data["auth"] == "oauth2":
        # Účet přes Google: servery jsou vždy Gmail a adresa ta, pro kterou Google vydal token –
        # jinak by se token Googlu poslal na libovolný server.
        data.update(google_oauth.GMAIL_SERVERS, email=existing["email"], username=existing["username"])
    acc = normalize(data)
    password = "" if acc["auth"] == "oauth2" else (data.get("password") or "")
    if existing and not password:
        if acc["auth"] != "oauth2" and login_target(acc) != login_target(existing):
            # uložené heslo se smí poslat jen tam, kam patří – na nový server nebo pro jiné jméno ho nepoužijeme
            raise ValidationError(tr("err.passwordAgain"))
        password = existing["password"]
    if not password:
        raise ValidationError(tr("err.passwordMissing"))
    mail.test_account({**acc, "password": password, "id": acc_id or "test"})
    new_id = store.save(acc_id, acc, password)
    refresh_my_addresses()
    drop_connections(new_id)
    if existing and (existing["imap_host"], existing["username"]) != (acc["imap_host"], acc["username"]):
        database.delete_account(new_id)  # jiná schránka – stará cache neplatí
    syncer.trigger()
    plugins.emit("accounts_changed", action="updated" if existing else "created", account_id=new_id)
    return jsonify(id=new_id)


@app.post("/api/accounts")
def accounts_create():
    return _save_account(None)


@app.put("/api/accounts/<acc_id>")
def accounts_update(acc_id):
    account_or_404(acc_id)
    return _save_account(acc_id)


@app.put("/api/accounts/<acc_id>/password")
def account_password(acc_id):
    acc = account_or_404(acc_id)
    if acc.get("auth") == "oauth2":
        raise ValidationError(tr("err.oauthMissing"))
    data = request.get_json(force=True)
    password = data.get("password") if isinstance(data, dict) else None
    if not isinstance(password, str) or not password:
        raise ValidationError(tr("err.passwordMissing"))
    mail.test_account({**acc, "password": password})
    store.save(acc_id, acc, password, verified=acc)
    drop_connections(acc_id)
    syncer.clear_error(acc_id)
    syncer.trigger()
    return jsonify(ok=True)


@app.delete("/api/accounts/<acc_id>")
def accounts_delete(acc_id):
    drop_connections(acc_id)
    store.delete(acc_id)
    syncer.clear_error(acc_id)
    database.delete_account(acc_id)
    plugins.emit("accounts_changed", action="deleted", account_id=acc_id)
    return jsonify(ok=True)


# --------------------------------------------------------------------------
# Přihlášení přes Google
# --------------------------------------------------------------------------

class OAuthListener:
    """Dočasný server pro návrat z přihlášení Googlu (desktop nemá trvalý server). Přijímá jen
    GET /oauth/callback, běží na náhodném portu a vypne se, jakmile žádné přihlášení nečeká
    (nebo po vypršení PENDING_TTL)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._srv = None
        self._deadline = 0.0

    @staticmethod
    def _wsgi(environ, start_response):
        if environ.get("PATH_INFO") != "/oauth/callback" or environ.get("REQUEST_METHOD") != "GET":
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"Not found"]
        return app.wsgi_app(environ, start_response)

    def redirect_uri(self):
        with self._lock:
            if self._srv is None:
                self._srv = make_server(HOST, 0, self._wsgi, threaded=True)
                threading.Thread(target=self._srv.serve_forever, name="oauth-callback", daemon=True).start()
                threading.Thread(target=self._reaper, args=(self._srv,), daemon=True).start()
            self._deadline = time.time() + google_oauth.PENDING_TTL
            return f"http://{HOST}:{self._srv.server_port}/oauth/callback"

    def _reaper(self, srv):
        time.sleep(5)  # start() mezitím založí čekající přihlášení
        while True:
            with self._lock:
                if self._srv is not srv:
                    return
                if time.time() > self._deadline or not google_oauth.has_pending():
                    self._srv = None
                    break
            time.sleep(2)
        srv.shutdown()
        srv.server_close()

oauth_listener = OAuthListener()


def redirect_uri():
    if EMBEDDED:
        return oauth_listener.redirect_uri()
    return f"http://{HOST}:{PORT}/oauth/callback"


@app.get("/api/google/config")
def google_config():
    cfg = google_oauth.load_config()
    return jsonify(configured=bool(cfg), client_id=(cfg or {}).get("client_id", ""))


@app.post("/api/google/config")
def google_config_save():
    data = request.get_json(force=True)
    google_oauth.save_config(data.get("client_id"), data.get("client_secret"))
    return jsonify(ok=True)


@app.post("/api/oauth/start")
def oauth_start():
    data = request.get_json(force=True)
    acc_id = data.get("account_id") or None
    existing = account_or_404(acc_id) if acc_id else None
    reauth = data.get("reauth") is True
    if reauth and (not existing or existing.get("auth") != "oauth2"):
        raise ValidationError(tr("err.accountChanged"))
    meta = {k: str(data.get(k) or "").strip() for k in ("name", "display_name", "email")}
    if reauth:
        meta["email"] = existing["email"]
    url, state = google_oauth.start(redirect_uri(), {**meta, "target_id": acc_id, "reauth": reauth})
    return jsonify(url=url, state=state)


@app.get("/api/oauth/status")
def oauth_status():
    entry = google_oauth.get_pending(request.args.get("state"))
    if not entry:
        return jsonify(status="error", error=tr("err.oauthExpired"))
    return jsonify(status=entry["status"], error=entry["error"], account_id=entry["account_id"])


CALLBACK_PAGE = """<!doctype html><html lang="{lang}"><head><meta charset="utf-8"><title>{page_title}</title>
<style>body{{font-family:system-ui,sans-serif;display:grid;place-items:center;min-height:90vh;margin:0;
background:#f6f7f9;color:#1c2430}}div{{background:#fff;padding:28px 36px;border-radius:12px;max-width:480px;
box-shadow:0 4px 20px rgba(0,0,0,.08)}}h1{{font-size:20px;color:{color}}}</style></head>
<body><div><h1>{title}</h1><p>{text}</p></div></body></html>"""


def callback_page(ok, text):
    title, color = (tr("oauth.pageOk"), "#059669") if ok else (tr("oauth.pageFailed"), "#c62828")
    html = CALLBACK_PAGE.format(title=escape(title), color=color, text=escape(text), lang=escape(i18n.current()),
                                page_title=escape(tr("oauth.pageTitle")))
    return html, 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}


@app.get("/oauth/callback")
def oauth_callback():
    state = request.args.get("state")
    entry = google_oauth.claim(state)
    if not entry:
        return callback_page(False, tr("oauth.invalidRequest"))
    if request.args.get("error") or not request.args.get("code"):
        google_oauth.finish(state, error=tr("oauth.cancelled"))
        return callback_page(False, tr("oauth.cancelledClose"))
    try:
        tok = google_oauth.exchange(request.args["code"], entry)
        email_addr = tok["email"]
        if entry["target_id"]:
            existing = store.get(entry["target_id"])
            if not existing:
                raise google_oauth.OAuthError(tr("err.accountMissing"))
            if existing["email"].lower() != email_addr.lower():
                raise google_oauth.OAuthError(
                    tr("oauth.wrongAccount", email=email_addr, expected=existing["email"]))
        else:
            existing = store.find_by_email(email_addr)
        existing = existing or {}
        acc = normalize({
            **google_oauth.GMAIL_SERVERS,
            "email": email_addr, "username": email_addr, "auth": "oauth2",
            "name": entry["name"] or existing.get("name") or email_addr,
            "display_name": entry["display_name"] or existing.get("display_name") or "",
        })
        reauth = entry.get("reauth")
        if reauth and (existing.get("auth") != "oauth2" or login_target(existing) != login_target(acc)):
            raise google_oauth.OAuthError(tr("err.accountChanged"))
        test_id = "oauth-" + state[:8]
        google_oauth.seed(test_id, tok["access_token"], tok["expires_in"], tok["refresh_token"])
        mail.test_account({**acc, "id": test_id, "password": tok["refresh_token"]})
        new_id = store.save(existing.get("id"), acc, tok["refresh_token"], verified=existing if reauth else None)
        google_oauth.seed(new_id, tok["access_token"], tok["expires_in"], tok["refresh_token"])
        drop_connections(new_id)
        syncer.clear_error(new_id)
        refresh_my_addresses()
        syncer.trigger()
        google_oauth.finish(state, account_id=new_id)
        return callback_page(True, tr("oauth.connected", email=email_addr))
    except Exception as e:
        msg = mail.friendly_error(e)
        google_oauth.finish(state, error=msg)
        return callback_page(False, msg)


# --------------------------------------------------------------------------
# Složky a zprávy
# --------------------------------------------------------------------------

@app.get("/api/accounts/<acc_id>/folders")
def folders(acc_id):
    """Seznam složek z databáze (udržuje ho synchronizace) – bez čekání na server.
    Ze serveru jen u účtu, který ještě nebyl synchronizován."""
    acc = account_or_404(acc_id)
    cached = [f for f in database.folders(acc_id) if f.get("display")]
    if any(f["role"] == "inbox" for f in cached):
        unread = database.unread_counts().get(acc_id, 0)
        order = lambda f: (mail.ROLE_ORDER.index(f["role"]) if f["role"] in mail.ROLE_ORDER else len(mail.ROLE_ORDER),
                           mail.decode_utf7(f["name"]).lower())
        return jsonify([{"name": f["name"], "path": mail.decode_utf7(f["name"]), "display": f["display"],
                         "depth": f["depth"] or 0, "role": f["role"],
                         "unseen": unread if f["role"] == "inbox" else 0} for f in sorted(cached, key=order)])
    with pool.get(acc) as M:
        return jsonify(mail.list_folders(M))


def list_window(default_size):
    """offset/limit z dotazu (UI: další zprávy od počtu zobrazených; obnovení všech zobrazených najednou)."""
    offset = request.args.get("offset", type=int)
    limit = request.args.get("limit", type=int) or default_size
    return (max(0, offset) if offset is not None else None), max(1, min(limit, 2000))


def unread_arg():
    """Přepínač „jen nepřečtené“: None = všechny zprávy, jinak (keep,) – keep = (účet, složka, uid)
    právě otevřené zprávy, která v seznamu zůstane, i když už je přečtená (?unread=1&keep_acc=…)."""
    if request.args.get("unread") != "1":
        return None
    acc, folder, uid = request.args.get("keep_acc"), request.args.get("keep_folder"), request.args.get("keep_uid", type=int)
    return ((acc, folder, uid) if acc and folder and uid is not None else None,)


def query_arg():
    """Text filtru seznamu (?q=) – filtruje se v uložených zprávách (předmět, odesílatel, příjemci)."""
    return " ".join((request.args.get("q") or "").split()) or None


def unread_only(messages, unread):
    """Výsledky hledání na serveru: stejné omezení jako unread_arg v databázi."""
    if unread is None:
        return messages
    keep = unread[0]
    return [m for m in messages if not m["seen"] or (m["account_id"], m["folder"], m["uid"]) == keep]


@app.get("/api/accounts/<acc_id>/messages")
def messages(acc_id):
    acc = account_or_404(acc_id)
    page = max(0, request.args.get("page", 0, type=int))
    folder = folder_arg()
    try:
        syncer.ensure_synced(acc, folder)
    except mail.AUTH_ERRORS:
        pass  # ponechá dostupnou lokální poštu a nabídne opětovné přihlášení
    offset, limit = list_window(PAGE_SIZE)
    version = database.version  # verze dat, ze které seznam vzniká (UI podle ní pozná, že je zastaralý)
    return jsonify(**database.list_messages([acc_id], folder, page, limit, offset=offset, unread=unread_arg(),
                                            search=query_arg()), version=version, auth_errors=syncer.authentication_errors())


@app.get("/api/unified")
def unified():
    """Sloučená doručená pošta ze všech účtů – z lokální databáze."""
    page = max(0, request.args.get("page", 0, type=int))
    view = request.args.get("filter", "all")
    if view not in db.VIEW_FILTERS:
        abort(400, tr("err.unknownView"))
    accounts = store.all()
    if not accounts:
        return jsonify(messages=[], has_more=False, errors=[], auth_errors={})
    errors = []

    # účty, které ještě nikdy nebyly synchronizovány, stáhneme hned (paralelně)
    fresh = [a for a in accounts if not (database.folder(a["id"], "INBOX") or {}).get("last_sync")]
    with ThreadPoolExecutor(max_workers=8) as ex:
        for acc, fut in [(a, ex.submit(syncer.ensure_synced, a)) for a in fresh]:
            try:
                fut.result()
            except mail.AUTH_ERRORS:
                continue  # tyto chyby mají vlastní tlačítko pro konkrétní účet
            except Exception as e:
                errors.append(f"{acc['name']}: {mail.friendly_error(e)}")
    # účty, kde jen vypadlo spojení, jednou větou (připojí se samy); skutečné chyby po jednom
    offline = [a["name"] for a in accounts if a["id"] in syncer.offline and a not in fresh]
    if offline:
        errors.append(tr("err.accountsOffline", count=len(offline), accounts=_join_names(offline)))
    auth_errors = syncer.authentication_errors()
    for acc in accounts:
        if acc["id"] in syncer.errors and acc["id"] not in syncer.offline and acc["id"] not in auth_errors and acc not in fresh:
            errors.append(tr("err.showingCached", account=acc["name"], error=syncer.errors[acc["id"]]))
    offset, limit = list_window(UNIFIED_PAGE_SIZE)
    version = database.version
    res = database.list_messages([a["id"] for a in accounts], "INBOX", page, limit, view, offset=offset,
                                 unread=unread_arg(), search=query_arg())
    return jsonify(messages=res["messages"], has_more=res["has_more"], errors=errors, auth_errors=auth_errors,
                   version=version)


def _join_names(names):
    """„A“, „A a B“, „A, B a C“ (spojka podle jazyka)."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} {tr('common.and')} {names[-1]}"


def _mark_seen_in_background(acc, folder, uid):
    syncer.enqueue(acc, folder, uid, tr("op.markRead"),
                   lambda M: mail.set_flag(M, folder, uid, "\\Seen", True))


def _bayes_suggestion(row, placement, tokens):
    """Návrh bayesovského filtru pro zprávu v doručené poště: kam podobné zprávy dáváte (složka / kategorie).
    U ručně umístěných zpráv, zpráv podle pravidla a v ToDo se nenavrhuje nic."""
    if row["todo"] or (placement and placement["layer"] in ("manual", "rule")) or not tokens:
        return None
    try:
        guess = syncer.bayes.suggest(tokens)
    except Exception:
        log.exception("Bayes: návrh selhal")
        return None
    if not guess:
        return None
    cls, score = guess
    if cls in db.CATEGORIES:
        return None if row["view"] == cls else {"type": "inbox", "view": cls, "score": score}
    f = database.user_folder(int(cls.split(":", 1)[1]))
    if not f or not f["account_id"]:
        return None
    return {"type": "ufolder", "id": f["id"], "name": f["name"], "score": score}


@app.get("/api/accounts/<acc_id>/messages/<int:uid>")
def message(acc_id, uid):
    """Zpráva z cache; ze serveru se stahuje jen poprvé."""
    acc = account_or_404(acc_id)
    folder = folder_arg()
    row = database.message(acc_id, folder, uid)
    raw = database.get_body(acc_id, folder, uid)
    if raw is None:
        try:
            with pool.get(acc) as M:
                raw, flags, size = mail.fetch_raw_mark_seen(M, folder, uid)
        except mail.MessageGone as e:  # zastaralá cache – zprávu odebrat, ať zmizí i ze seznamu
            database.remove_message(acc_id, folder, uid)
            database.bump()
            return jsonify(error=str(e), gone=True), 404
        if size <= mail.MAX_MESSAGE:  # useknutý začátek obří zprávy se neukládá
            database.put_body(acc_id, folder, uid, raw)
    else:
        size = None
        flags = ["\\Seen"] + (["\\Flagged"] if row and row["flagged"] else [])
        if row and not row["seen"]:
            _mark_seen_in_background(acc, folder, uid)
    database.set_flag(acc_id, folder, uid, "seen", True)
    data = mail.parse_message(raw, uid, folder, flags, size)
    data["snoozed_until"] = row["snoozed_until"] if row else None
    data["todo"] = bool(row and row["todo"])
    data["view"] = row["view"] if row else None
    if row:
        data["notification"], data["unimportant"] = row["notification"], row["unimportant"]
    else:
        cat = database.categorizer()({**data, "account_id": acc_id,
                                      "base_subject": mail.base_subject(data["subject"]).lower()})
        data["notification"], data["unimportant"] = cat == "notifications", cat == "unimportant"
    # proč je zpráva tady (ruční umístění / pravidlo / bayesovský filtr / pole Komu) a návrh filtru
    data["placement"] = database.placement(row, acc_id, folder) if row else None
    tokens = None
    if row:
        tokens = syncer.bayes.stored_tokens(db.message_key(row)) or bayes.raw_tokens(raw)
    if data["placement"] and data["placement"]["layer"] == "bayes" and tokens:
        data["placement"]["tokens"] = syncer.bayes.explain(tokens, data["placement"]["cls"])
    data["suggestion"] = _bayes_suggestion(row, data["placement"], tokens) if row and folder == "INBOX" else None
    return jsonify(data)


@app.get("/api/accounts/<acc_id>/messages/<int:uid>/attachments/<int:index>")
def attachment(acc_id, uid, index):
    acc = account_or_404(acc_id)
    folder = folder_arg()
    raw = database.get_body(acc_id, folder, uid)
    if raw is not None:
        (filename, _ctype, data), = mail.attachments_from_raw(raw, [index])
    else:
        with pool.get(acc) as M:
            (filename, _ctype, data), = mail.get_attachments(M, folder, uid, [index])
    # Vždy jako stažení – HTML příloha se nesmí vykreslit v kontextu aplikace.
    return send_file(io.BytesIO(data), mimetype="application/octet-stream",
                     as_attachment=True, download_name=filename)


def message_raw(acc_id, folder, uid) -> bytes:
    """Celá zpráva: z cache, jinak ze serveru."""
    acc = account_or_404(acc_id)
    raw = database.get_body(acc_id, folder, uid)
    if raw is None:
        with pool.get(acc) as M:
            raw = mail.get_raw(M, folder, uid)
    return raw


def export_message(acc_id, folder, uid, fmt):
    """Zpráva k uložení: (název souboru, data). fmt = eml (původní zpráva) | txt (prostý text)."""
    if fmt not in ("eml", "txt"):
        abort(400, tr("err.invalidRequest"))
    raw = message_raw(acc_id, folder, uid)
    subject = mail.get_header(mail.email.message_from_bytes(raw, policy=mail.policy.default), "Subject")
    name = mail.clean_filename(subject, tr("message.fileName"))
    if fmt == "eml":
        return f"{name}.eml", raw
    return f"{name}.txt", ("\ufeff" + mail.message_as_text(raw)).encode("utf-8")  # BOM: Poznámkový blok pozná UTF-8


@app.get("/api/accounts/<acc_id>/messages/<int:uid>/export")
def message_export(acc_id, uid):
    """Uložení zprávy jako .eml / .txt (vývojový server; desktop ukládá přes dialog v main.py)."""
    filename, data = export_message(acc_id, folder_arg(), uid, request.args.get("format", "eml"))
    return send_file(io.BytesIO(data), mimetype="application/octet-stream", as_attachment=True, download_name=filename)


@app.post("/api/accounts/<acc_id>/messages/<int:uid>/flags")
def message_flags(acc_id, uid):
    acc = account_or_404(acc_id)
    data = request.get_json(force=True)
    flag, value = data.get("flag"), bool(data.get("value"))
    with pool.get(acc) as M:
        mail.set_flag(M, folder_arg(data), uid, flag, value)
    database.set_flag(acc_id, folder_arg(data), uid, "seen" if flag == "\\Seen" else "flagged", value)
    return jsonify(ok=True)


@app.post("/api/accounts/<acc_id>/messages/<int:uid>/delete")
def message_delete(acc_id, uid):
    """Smazání: z databáze (a tím z UI) hned, na serveru na pozadí."""
    acc = account_or_404(acc_id)
    folder = folder_arg(request.get_json(force=True))
    syncer.enqueue(acc, folder, uid, tr("op.delete"), lambda: syncer.trash_messages(acc, folder, [uid]),
                   remove=True, use_conn=False)
    database.remove_message(acc_id, folder, uid)
    database.bump()
    return jsonify(ok=True)


@app.post("/api/accounts/<acc_id>/messages/<int:uid>/archive")
def message_archive(acc_id, uid):
    acc = account_or_404(acc_id)
    _archive(acc, folder_arg(request.get_json(force=True)), uid)
    return jsonify(ok=True)


def _archive(acc, folder, uid):
    """Archivace: v databázi hned, na serveru na pozadí."""
    syncer.enqueue(acc, folder, uid, tr("op.archive"), lambda M: mail.archive_message(M, folder, uid), remove=True)
    database.remove_message(acc["id"], folder, uid)
    database.bump()


def _todo_message(acc_id, folder, uid):
    """Zpráva, která může být v ToDo (doručená pošta nebo složka aplikace), jinak chyba."""
    rec = database.message(acc_id, folder, uid)
    if rec is None or (folder != "INBOX" and folder not in database.user_folder_names(acc_id)):
        raise ValidationError(tr("err.todoInboxOnly"))
    return rec


@app.post("/api/accounts/<acc_id>/messages/<int:uid>/resolve")
def message_resolve(acc_id, uid):
    """Vyřešeno: zpráva opustí ToDo a dostane tag „Vyřešený úkol“ (místní, podle Message-ID). Zpráva z doručené
    pošty se archivuje, zpráva ze složky aplikace v ní zůstane. Vrací archived a u složky její název (label)."""
    acc = account_or_404(acc_id)
    folder = folder_arg(request.get_json(force=True))
    rec = _todo_message(acc_id, folder, uid)
    database.set_todo(rec, False)
    database.set_resolved(rec, True)
    if folder != "INBOX":
        database.bump()
        return jsonify(ok=True, archived=False, label=database.folder_label(acc_id, folder))
    _archive(acc, folder, uid)
    return jsonify(ok=True, archived=True, label=None)


@app.post("/api/accounts/<acc_id>/messages/<int:uid>/todo")
def message_todo(acc_id, uid):
    """ToDo: přesune zprávu doručené pošty do pohledu ToDo; zpráva ve složce aplikace v ní zůstane a navíc
    se ukáže v ToDo. Jen místní značka, na serveru se nic nemění. Z ToDo zprávu odebere Vyřešeno (/resolve)
    nebo přesun jinam."""
    account_or_404(acc_id)
    folder = folder_arg(request.get_json(force=True) or {})
    database.set_todo(_todo_message(acc_id, folder, uid), True)
    database.bump()
    return jsonify(ok=True)


@app.post("/api/accounts/<acc_id>/messages/<int:uid>/snooze")
def message_snooze(acc_id, uid):
    """Odložení: označí jako přečtenou a v čase `until` (unix ts) zase jako nepřečtenou.
    V databázi hned, příznak na serveru na pozadí."""
    acc = account_or_404(acc_id)
    data = request.get_json(force=True)
    folder = folder_arg(data)
    try:
        until = float(data.get("until"))
    except (TypeError, ValueError):
        abort(400, tr("err.snoozeMissing"))
    if until <= time.time():
        abort(400, tr("err.snoozePast"))
    row = database.message(acc_id, folder, uid)
    if row:
        message_id = row["message_id"]
    else:
        with pool.get(acc) as M:
            mail._select(M, folder, readonly=True)
            recs = mail.fetch_header_records(M, [uid])
        message_id = recs[0]["message_id"] if recs else ""
    database.add_snooze(acc_id, folder, uid, message_id, until)
    database.set_flag(acc_id, folder, uid, "seen", True)
    syncer.enqueue(acc, folder, uid, tr("op.snooze"), lambda M: mail.set_flag(M, folder, uid, "\\Seen", True))
    return jsonify(ok=True, until=until)


@app.post("/api/accounts/<acc_id>/messages/<int:uid>/unsnooze")
def message_unsnooze(acc_id, uid):
    account_or_404(acc_id)
    database.remove_snooze(acc_id, folder_arg(request.get_json(force=True)), uid)
    return jsonify(ok=True)


def _message_record(acc, acc_id, folder, uid):
    """Záznam zprávy z databáze, jinak hlavičky ze serveru."""
    rec = database.message(acc_id, folder, uid)
    if rec is None:
        with pool.get(acc) as M:
            mail._select(M, folder, readonly=True)
            recs = mail.fetch_header_records(M, [uid])
        if not recs:
            raise mail.MailError(tr("err.messageGoneShort"))
        rec = {**recs[0], "account_id": acc_id, "folder": folder}
    return rec


@app.post("/api/accounts/<acc_id>/messages/<int:uid>/important")
def message_important(acc_id, uid):
    """Tlačítko Důležité (ve Vzít na vědomí, Nedůležitých a Notifikacích): zpráva je ručně umístěná do
    Důležitých (pravidla ji už nepřesunou). scope=release navíc zruší pravidla, která ji řadí jinam."""
    acc = account_or_404(acc_id)
    data = request.get_json(force=True)
    folder = folder_arg(data)
    if (data.get("scope") or "message") not in ("message", "release"):
        abort(400, tr("err.unknownCategory"))
    rec = _message_record(acc, acc_id, folder, uid)
    if data.get("scope") == "release":
        database.delete_rules(database.matching_rules(rec))
    database.mark_message(rec, "important")
    syncer.bayes_learn_async(acc, folder, {uid: bayes.INBOX})
    database.bump()
    view = database.view_of(acc_id, folder, uid) if folder == "INBOX" and database.message(acc_id, folder, uid) else None
    return jsonify(ok=True, view=view)


@app.post("/api/accounts/<acc_id>/messages/<int:uid>/categorize")
def message_categorize(acc_id, uid):
    """Notifikace / Nedůležité. scope: message = jen tato zpráva (bez pravidla), sender / subject = pravidlo
    pro všechny zprávy od odesílatele / se stejným předmětem, custom = vlastní pravidlo z data.rule
    (odesílatel, příjemce, část předmětu); value=false zprávu z kategorie vyřadí (zruší i pravidla,
    která jí odpovídají)."""
    acc = account_or_404(acc_id)
    data = request.get_json(force=True)
    folder = folder_arg(data)
    category, scope = data.get("category"), data.get("scope") or "message"
    if category not in db.CATEGORIES or scope not in ("message", "sender", "subject", "custom"):
        abort(400, tr("err.unknownCategory"))
    rule = _category_rule_fields(data.get("rule") or {}) if scope == "custom" and data.get("value", True) else None
    rec = _message_record(acc, acc_id, folder, uid)
    sender = (rec["from"][0]["addr"] if rec["from"] else "").lower()
    subject = rec.get("base_subject") or ""
    if not data.get("value", True):
        database.uncategorize(rec, category)
    else:
        if scope == "custom":
            database.add_category_rule(category, **rule)
        elif scope != "message":
            value = sender if scope == "sender" else subject
            if not value:
                raise mail.MailError(tr("err.noSender") if scope == "sender" else tr("err.noSubject"))
            database.replace_simple_rules(scope, value, ("category", category))
            database.add_category_rule(category, **{scope: value})
        database.mark_message(rec, category)  # ruční umístění: zprávu už automatika nepřesune
        syncer.bayes_learn_async(acc, folder, {uid: category})
    database.bump()
    view = database.view_of(acc_id, folder, uid) if folder == "INBOX" and database.message(acc_id, folder, uid) else None
    return jsonify(ok=True, sender=sender, subject=subject, view=view)


# --------------------------------------------------------------------------
# Uživatelské složky (na serveru: stejnojmenná složka v každém účtu, u Gmailu štítek)
# --------------------------------------------------------------------------

RESERVED_FOLDER_NAMES = {"inbox"} | {n for names in mail.ROLE_NAMES.values() for n in names}


def _folder_or_404(folder_id):
    f = database.user_folder(folder_id)
    if f is None:
        abort(404, tr("err.folderMissing"))
    return f


def _folder_config(data, current_id=None):
    """Ověří konfiguraci složky: (název, účet, imap název složky, po přečtení, označit přečtené)."""
    name = " ".join(str(data.get("name") or "").split())
    if not name or len(name) > 60:
        raise ValidationError(tr("err.folderName"))
    if any(f["name"].lower() == name.lower() and f["id"] != current_id for f in database.user_folders()):
        raise ValidationError(tr("err.folderExists", name=name))
    acc_id = data.get("account_id")
    if not acc_id or store.get(acc_id) is None:
        raise ValidationError(tr("err.folderAccount"))
    if data.get("new_folder"):  # nová složka na serveru
        new = " ".join(str(data["new_folder"]).split())
        if len(new) > 60 or any(ch in new for ch in '/\\"*%'):
            raise ValidationError(tr("err.serverFolderName"))
        if new.lower() in RESERVED_FOLDER_NAMES:
            raise ValidationError(tr("err.folderReserved", name=new))
        imap_name = mail.encode_utf7(new)
    else:  # existující složka na serveru
        imap_name = str(data.get("server_folder") or "")
        known = {f["name"]: f for f in database.folders(acc_id)}
        if imap_name not in known:
            raise ValidationError(tr("err.serverFolderChoose"))
        if known[imap_name]["role"] in ("inbox", "trash", "junk", "drafts", "sent"):
            raise ValidationError(tr("err.systemFolder"))
    if any(f["account_id"] == acc_id and f["imap_name"] == imap_name and f["id"] != current_id
           for f in database.user_folders()):
        raise ValidationError(tr("err.folderTaken"))
    return (name, acc_id, imap_name, bool(data.get("after_read")), bool(data.get("mark_read")),
            bool(data.get("auto_sort")))


@app.get("/api/user-folders")
def user_folders():
    return jsonify(database.user_folders())


@app.post("/api/user-folders")
def user_folder_create():
    folder_id = database.create_user_folder(*_folder_config(request.get_json(force=True)))
    syncer.trigger()
    return jsonify(database.user_folder(folder_id))


@app.put("/api/user-folders/<int:folder_id>")
def user_folder_update(folder_id):
    _folder_or_404(folder_id)
    database.update_user_folder(folder_id, *_folder_config(request.get_json(force=True), folder_id))
    database.bump()
    syncer.trigger()  # nový cíl / režim uplatnit hned
    return jsonify(database.user_folder(folder_id))


@app.delete("/api/user-folders/<int:folder_id>")
def user_folder_delete(folder_id):
    """Smaže složku z aplikace (konfiguraci a pravidla). S ?server=1 i na serveru včetně všech zpráv
    (zprávy do koše) – to běží na pozadí."""
    f = _folder_or_404(folder_id)
    on_server = request.args.get("server") == "1"
    acc = store.get(f["account_id"]) if f["account_id"] else None
    if on_server and acc is None:
        raise ValidationError(tr("err.folderNoAccountDelete"))
    database.delete_user_folder(folder_id)
    syncer.bayes.forget_class(f"folder:{folder_id}")
    if on_server:
        database.clear_folder(acc["id"], f["imap_name"])  # z UI hned
        threading.Thread(target=syncer.delete_server_folder, args=(acc, f["imap_name"], f["name"]),
                         daemon=True).start()
    database.bump()
    return jsonify(ok=True, server=on_server)


@app.get("/api/user-folders/<int:folder_id>/rules")
def user_folder_rules(folder_id):
    _folder_or_404(folder_id)
    return jsonify(database.folder_rules(folder_id))


@app.post("/api/user-folders/<int:folder_id>/rules")
def user_folder_rule_add(folder_id):
    """Pravidlo složky z Nastavení: odesílatel (i doména), příjemce, předmět (část / přesně) – vyplněné musí
    platit všechny; after_read = přesouvat až po přečtení."""
    _folder_or_404(folder_id)
    data = request.get_json(force=True)
    conds = _category_rule_fields(data)
    _replace_simple(conds, ("folder", folder_id))
    database.add_folder_rule(folder_id, conds, bool(data.get("after_read")))
    database.bump()
    syncer.trigger()  # existující zprávy podle pravidla přesunout
    return jsonify(database.folder_rules(folder_id))


def _replace_simple(conds, keep):
    """Jednoduché pravidlo (jen odesílatel / jen předmět): stejná podmínka jinde by se s ním přetahovala."""
    simple = [k for k in ("sender", "subject") if conds[k]]
    if len(simple) == 1 and not conds["recipient"]:
        database.replace_simple_rules(simple[0], conds[simple[0]], keep)


def _rule_arg(data):
    """Typ a hodnota pravidla složky z požadavku (zkontrolované, hodnota malými písmeny)."""
    kind = data.get("kind") or "sender"
    value = " ".join(str(data.get("value") or data.get("sender") or "").split()).lower()
    if kind not in db.RULE_KINDS:
        raise ValidationError(tr("err.unknownRuleKind"))
    if kind in ("sender", "recipient") and not mail.ADDR_RE.match(value):
        raise ValidationError(tr("err.invalidEmail"))
    if kind == "subject" and not 2 <= len(value) <= 100:
        raise ValidationError(tr("err.subjectRuleLength"))
    return kind, value


def _update_rule(table, rule_id, conds, after_read=None):
    if not database.update_rule(table, rule_id, conds, after_read):
        raise ValidationError(tr("err.ruleExists"))
    database.bump()
    syncer.trigger()  # zprávy podle upraveného pravidla
    return jsonify(ok=True)


@app.put("/api/user-folder-rules/<int:rule_id>")
def user_folder_rule_update(rule_id):
    data = request.get_json(force=True)
    return _update_rule("user_folder_rules", rule_id, _category_rule_fields(data), bool(data.get("after_read")))


@app.delete("/api/user-folder-rules/<int:rule_id>")
def user_folder_rule_delete(rule_id):
    database.delete_folder_rule(rule_id)
    return jsonify(ok=True)


@app.get("/api/user-folders/<int:folder_id>/messages")
def user_folder_messages(folder_id):
    f = _folder_or_404(folder_id)
    if not f["account_id"] or store.get(f["account_id"]) is None:
        return jsonify(messages=[], has_more=False, version=database.version,
                       errors=[tr("err.folderNoAccountConfig")])
    page = max(0, request.args.get("page", 0, type=int))
    offset, limit = list_window(UNIFIED_PAGE_SIZE)
    version = database.version
    res = database.list_messages([f["account_id"]], f["imap_name"], page, limit, offset=offset, unread=unread_arg(),
                                 search=query_arg())
    return jsonify(messages=res["messages"], has_more=res["has_more"], errors=[], version=version)


@app.post("/api/accounts/<acc_id>/messages/<int:uid>/to-folder")
def message_to_folder(acc_id, uid):
    """Nastavit pravidlo: vytvoří pravidlo složky (odesílatel / příjemce / část předmětu, ihned / po přečtení)
    a zprávu do složky hned přesune (i na jiný účet). Bez kind/value = pravidlo podle odesílatele.
    UI a databáze hned, server na pozadí."""
    acc = account_or_404(acc_id)
    data = request.get_json(force=True)
    folder = folder_arg(data)
    target = _folder_or_404(int(data.get("target_id") or 0))
    if not target["account_id"]:
        raise ValidationError(tr("err.folderNoAccountNamed", name=target["name"]))
    row = database.message(acc_id, folder, uid)
    if not data.get("value"):  # původní chování: pravidlo podle odesílatele zprávy
        data = {**data, "kind": "sender", "value": row["from"][0]["addr"] if row and row["from"] else ""}
    kind, value = _rule_arg(data)
    if kind in ("sender", "subject"):
        database.replace_simple_rules(kind, value, ("folder", target["id"]))
    conds = db.kind_conds(kind, value)
    rule_id = database.add_folder_rule(target["id"], conds, bool(data.get("after_read")))
    in_target = target["account_id"] == acc_id and target["imap_name"] == folder
    if row and not in_target and db.rule_matches(conds, row):
        database.add_folder_rule_hits(rule_id, 1)
    if not in_target:
        syncer.enqueue(acc, folder, uid, tr("op.moveToFolder", folder=target["name"]),
                       lambda: syncer.move_messages(acc, folder, [uid], target, learn={uid: f"folder:{target['id']}"}),
                       remove=True, use_conn=False)
        database.remove_message(acc_id, folder, uid)
    database.bump()
    syncer.trigger()  # další zprávy podle pravidla
    return jsonify(ok=True, kind=kind, value=value, folder=target["name"], moved=not in_target)


# --------------------------------------------------------------------------
# Přesun více zpráv najednou (drag & drop, hromadné mazání) a složka Smazané
# --------------------------------------------------------------------------

MAX_BULK = 5000
INBOX_VIEWS = ("important", "fyi", "unimportant", "notifications", "all")
CATEGORY_SETTING = {"notifications": "notify", "unimportant": "unimp"}  # předpona klíčů nastavení


# Rozsah ručního přesunu podle cíle: jen tyto zprávy, pravidlo (odesílatel / předmět / vlastní),
# nebo zrušit pravidla, která zprávy řadí jinam (cíle bez vlastních pravidel: Důležité, Vzít na vědomí, doručená).
MOVE_SCOPES = {"category": ("message", "sender", "subject", "custom"), "inbox": ("message", "release"),
               "ufolder": ("message", "sender", "subject"), "spam": ("message", "sender"), "trash": ("message",)}


def _scope_kind(target):
    if target["type"] == "inbox":
        return "category" if target["view"] in db.CATEGORIES else "inbox"
    return target["type"]


def _common_subject(items):
    subjects = {(i["rec"] or {}).get("base_subject") or "" for i in items}
    return subjects.pop() if len(subjects) == 1 and "" not in subjects else ""


def _parse_move(data):
    """Zprávy a cíl přesunu. Cíl: {type: trash} | {type: spam} | {type: ufolder, id} | {type: inbox, view?, account_id?}."""
    t = data.get("target") or {}
    kind = t.get("type")
    if kind in ("trash", "spam"):
        target = {"type": kind}
    elif kind == "ufolder":
        f = _folder_or_404(int(t.get("id") or 0))
        if not f["account_id"] or store.get(f["account_id"]) is None:
            raise ValidationError(tr("err.folderNoAccountNamed", name=f["name"]))
        target = {"type": "ufolder", "folder": f}
    elif kind == "inbox":
        view = t.get("view") or "all"
        if view not in INBOX_VIEWS:
            abort(400, tr("err.unknownView"))
        if t.get("account_id"):
            account_or_404(t["account_id"])
        target = {"type": "inbox", "view": view, "account_id": t.get("account_id") or None}
    else:
        abort(400, tr("err.unknownTarget"))
    raw = data.get("items") or []
    if not raw or len(raw) > MAX_BULK:
        abort(400, tr("err.nothingToMove") if not raw else tr("err.tooMany", count=MAX_BULK))
    trash, junk = database.trash_folders(), database.spam_folders()
    items, seen_keys = [], set()
    for it in raw:
        acc_id, folder, uid = it.get("account_id"), it.get("folder"), it.get("uid")
        if not acc_id or not folder or not isinstance(uid, int) or (acc_id, folder, uid) in seen_keys:
            continue
        if store.get(acc_id) is None:
            continue
        seen_keys.add((acc_id, folder, uid))
        row = database.message(acc_id, folder, uid)
        if row:
            sender = row["from"][0]["addr"].lower() if row["from"] else ""
            info = {"sender": sender, "date": row["date"], "seen": row["seen"], "snoozed": bool(row["snoozed_until"]),
                    "rec": row}
        else:  # např. výsledek hledání na serveru – údaje od klienta
            info = {"sender": str(it.get("sender") or "").lower(), "date": it.get("date"),
                    "seen": bool(it.get("seen")), "snoozed": False, "rec": None}
        if target["type"] == "trash":
            dst = (acc_id, trash.get(acc_id))
        elif target["type"] == "spam":
            dst = (acc_id, junk.get(acc_id, "Spam"))  # chybějící složku Spam vytvoří server
        elif target["type"] == "ufolder":
            dst = (target["folder"]["account_id"], target["folder"]["imap_name"])
        else:
            dst = (target["account_id"] or acc_id, "INBOX")
        items.append({"account_id": acc_id, "folder": folder, "uid": uid, "dst": dst,
                      "stays": dst == (acc_id, folder), "from_spam": junk.get(acc_id) == folder, **info})
    if not items:
        abort(400, tr("err.nothingToMove"))
    return items, target


def _move_rules(items, target):
    """Pravidla, která přesouvané zprávy řadí jinam než do cíle (pro dialog: co se nahradí / dá zrušit)."""
    if target["type"] == "trash":
        return []
    here = {"inbox": target.get("view"), "spam": "spam", "ufolder": (target.get("folder") or {}).get("id")}
    seen, out = set(), []
    for i in items:
        for r in database.matching_rules(i["rec"]) if i["rec"] else []:
            if (r["type"], r["id"]) in seen or r["target"] == here[target["type"]]:
                continue
            seen.add((r["type"], r["id"]))
            out.append(r)
    return out


def _move_warnings(items, target):
    """Co by se se zprávami stalo hned po přesunu (smazání, spam, přesun pravidlem) – pro varování v UI."""
    warnings = []
    settings = database.settings()

    def old_count(prefix, skip=()):
        """(stáří, počet zpráv, které by úklid složky smazal hned) – stáří None = úklid je vypnutý."""
        age = db.delete_age(settings, prefix)
        return age, sum(1 for i in items if i not in skip and age and i["date"] and i["date"] < time.time() - age)
    if target["type"] == "trash":
        final = [i for i in items if i["dst"][1] is None or i["stays"]]
        if final:
            warnings.append(tr("warn.alreadyInTrash", count=len(final)))
        age, n = old_count("trash", final)
        if n:
            warnings.append(tr(f"warn.trashOld.{db.AGE_NAMES[age]}", count=n))
        return warnings
    if target["type"] == "spam":
        age, n = old_count("spam")
        if n:
            warnings.append(tr(f"warn.spamOld.{db.AGE_NAMES[age]}", count=n))
        return warnings
    if target["type"] != "inbox":
        return warnings
    view = target["view"]
    senders = {i["sender"] for i in items if i["sender"]}
    new_senders = senders - database.category_senders(view) if view in db.CATEGORIES else set()

    def category_after(i):
        """Kategorie zprávy po přesunu (přesun do pohledu Notifikace / Nedůležité / Důležité ji mění)."""
        if view in db.CATEGORIES:
            return view
        if view in ("important", "fyi"):
            return None
        return database.natural_view(i["rec"], i["dst"][0]) if i["rec"] else None
    # zprávy přesunuté do doručené pošty jsou ručně umístěné – pravidla složek je už nepřesunou
    moved_away = set()
    now = time.time()

    def doomed(cat, seen, date, snoozed):
        """Smazal by ji hned úklid? Vrací stáří, od kterého se maže (týden / měsíc), jinak None."""
        if cat not in db.CATEGORIES or snoozed or not date:
            return None
        age = db.delete_age(settings, CATEGORY_SETTING[cat], seen)
        return age if age and date < now - age else None
    dragged = {}
    for i in items:
        cat = category_after(i)
        age = doomed(cat, i["seen"], i["date"], i["snoozed"])
        if (i["account_id"], i["folder"], i["uid"]) not in moved_away and age:
            dragged[(cat, age)] = dragged.get((cat, age), 0) + 1
    for (cat, age), n in dragged.items():
        warnings.append(tr(f"warn.oldAs.{cat}.{db.AGE_NAMES[age]}", count=n))
    if new_senders:
        keys = {(i["account_id"], i["folder"], i["uid"]) for i in items}
        others = {(r["account_id"], r["uid"]) for r in database.inbox_from_senders(new_senders)
                  if (r["account_id"], "INBOX", r["uid"]) not in keys
                  and doomed(view, r["seen"], r["date"], r["snoozed"])}
        if others:
            warnings.append(tr("warn.sameSenders", count=len(others)))
    return warnings


@app.post("/api/messages/move/preview")
def messages_move_preview():
    """Co by se se zprávami stalo (varování) a podklady pro dialog rozsahu přesunu."""
    items, target = _parse_move(request.get_json(force=True))
    own = {a["email"].lower() for a in store.list_public()}
    senders = sorted({i["sender"] for i in items if i["sender"]} - own)
    return jsonify(warnings=_move_warnings(items, target), count=len(items), senders=senders,
                   subject=_common_subject(items), rules=_move_rules(items, target),
                   scopes=MOVE_SCOPES[_scope_kind(target)])


@app.post("/api/messages/move")
def messages_move():
    """Přesun / smazání více zpráv. Databáze (a tím UI) hned, server na pozadí."""
    data = request.get_json(force=True)
    items, target = _parse_move(data)
    scope = data.get("scope") or "message"
    if scope not in MOVE_SCOPES[_scope_kind(target)]:
        abort(400, tr("err.unknownTarget"))
    own = {a["email"].lower() for a in store.list_public()}
    senders = sorted({i["sender"] for i in items if i["sender"]} - own)  # z vlastní adresy pravidlo neděláme
    subject = _common_subject(items)
    if scope == "sender" and not senders:
        raise mail.MailError(tr("err.noSender"))
    if scope == "subject" and not subject:
        raise mail.MailError(tr("err.noSubject"))
    view = target.get("view")
    # 1) pravidla podle zvoleného rozsahu
    if target["type"] == "inbox" and view in db.CATEGORIES:
        keep = ("category", view)
        if scope == "custom":
            database.add_category_rule(view, **_category_rule_fields(data.get("rule") or {}))
        elif scope in ("sender", "subject"):
            for value in senders if scope == "sender" else [subject]:
                database.replace_simple_rules(scope, value, keep)
                database.add_category_rule(view, **{scope: value})
    elif target["type"] == "inbox" and scope == "release":
        for i in items:
            if i["rec"]:
                database.delete_rules(database.matching_rules(i["rec"]))
            elif i["sender"]:
                for cat in db.CATEGORIES:
                    database.remove_category_sender(cat, i["sender"])
                database.remove_spam_senders({i["sender"]})
    elif target["type"] == "ufolder" and scope in ("sender", "subject"):
        fid = target["folder"]["id"]
        for value in senders if scope == "sender" else [subject]:
            database.replace_simple_rules(scope, value, ("folder", fid))
            database.add_folder_rule(fid, db.kind_conds(scope, value))
    elif target["type"] == "spam" and scope == "sender":
        for s in senders:
            database.replace_simple_rules("sender", s, ("spam", None))
            database.add_spam_rule(s)
    # 2) zprávy v doručené poště jsou ručně umístěné – pravidla ani filtr je už nepřesunou
    learn = {}  # (účet, složka, uid) -> třída filtru, kterou se zpráva naučí
    for i in items:
        if i["rec"] and i["rec"]["todo"]:  # ručně přesunutá zpráva z ToDo (přetažením) už v ToDo není
            database.set_todo(i["rec"], False)
        cls = None
        if target["type"] == "inbox" and i["rec"]:
            mark = view if view in db.MARKS else database.natural_view(i["rec"], i["dst"][0])
            database.mark_message(i["rec"], mark)
            cls = mark if mark in db.CATEGORIES else bayes.INBOX
        elif target["type"] == "inbox":
            cls = view if view in db.CATEGORIES else bayes.INBOX
        elif target["type"] == "ufolder":
            cls = f"folder:{target['folder']['id']}"
        if cls:
            learn[(i["account_id"], i["folder"], i["uid"])] = cls
    stays = {}
    for i in items:
        if i["stays"] and (i["account_id"], i["folder"], i["uid"]) in learn:
            stays.setdefault((i["account_id"], i["folder"]), {})[i["uid"]] = learn[(i["account_id"], i["folder"], i["uid"])]
    for (acc_id, folder), classes in stays.items():
        syncer.bayes_learn_async(store.get(acc_id), folder, classes)
    groups = {}
    for i in items:
        if not i["stays"] or target["type"] == "trash":  # ze Smazaných se maže natrvalo
            groups.setdefault((i["account_id"], i["folder"]), []).append(i["uid"])
    for (acc_id, folder), uids in groups.items():
        acc = store.get(acc_id)
        if target["type"] == "trash":
            syncer.enqueue(acc, folder, uids, tr("op.deleteMany"),
                           lambda a=acc, f=folder, u=uids: syncer.trash_messages(a, f, u), remove=True, use_conn=False)
        elif target["type"] == "spam":
            syncer.enqueue(acc, folder, uids, tr("op.spam"),
                           lambda a=acc, f=folder, u=uids: syncer.spam_messages(a, f, u), remove=True, use_conn=False)
        else:
            if target["type"] == "ufolder":
                f = target["folder"]
                dest = {"account_id": f["account_id"], "imap_name": f["imap_name"], "mark_read": f["mark_read"],
                        "name": f["name"]}
            else:
                dest = {"account_id": target["account_id"] or acc_id, "imap_name": "INBOX", "mark_read": False,
                        "name": tr("folder.inbox")}
            classes = {u: learn.get((acc_id, folder, u)) for u in uids}
            syncer.enqueue(acc, folder, uids, tr("op.moveToFolder", folder=dest["name"]),
                           lambda a=acc, f=folder, u=uids, d=dest, c=classes: syncer.move_messages(a, f, u, d, learn=c),
                           remove=True, use_conn=False)
        database.delete_uids(acc_id, folder, uids)
    database.bump()
    syncer.trigger()
    return jsonify(ok=True, moved=sum(len(u) for u in groups.values()))


@app.post("/api/mark-all-read")
def mark_all_read():
    """Označit vše jako přečtené (kontextové menu levého panelu): pohled doručené pošty, složka aplikace
    nebo doručená pošta účtu. Databáze hned, server na pozadí."""
    t = request.get_json(force=True) or {}
    kind = t.get("type")
    if kind == "unified":
        if t.get("view") not in db.VIEW_FILTERS:
            abort(400, tr("err.unknownView"))
        groups = database.unseen_in("INBOX", t["view"])
        folder = "INBOX"
    elif kind == "account":
        account_or_404(t.get("account_id"))
        groups, folder = database.unseen_in("INBOX", acc_id=t["account_id"]), "INBOX"
    elif kind == "ufolder":
        f = _folder_or_404(int(t.get("id") or 0))
        if not f["account_id"] or store.get(f["account_id"]) is None:
            raise ValidationError(tr("err.folderNoAccount"))
        groups, folder = database.unseen_in(f["imap_name"], acc_id=f["account_id"]), f["imap_name"]
    elif kind == "spam":
        groups, folder = {}, None
    else:
        abort(400, tr("err.unknownTarget"))
    # [(účet, složka, uid)] – Spam má na každém účtu jinou složku
    work = [(acc_id, folder, uids) for acc_id, uids in groups.items()]
    if kind == "spam":
        work = [(acc_id, name, database.unseen_uids(acc_id, name)) for acc_id, name in database.spam_folders().items()]
    total = 0
    for acc_id, folder, uids in work:
        acc = store.get(acc_id)
        if acc is None or not uids:
            continue
        database.set_seen_bulk(acc_id, folder, uids)
        syncer.enqueue(acc, folder, uids, tr("op.markReadMany"),
                       lambda M, f=folder, u=uids: mail.mark_seen_uids(M, f, u))
        total += len(uids)
    if total:
        database.bump()
    return jsonify(ok=True, count=total)


@app.get("/api/trash")
def trash_list():
    """Složka Smazané: koše všech účtů dohromady (z databáze)."""
    return _role_list(database.trash_folders())


@app.get("/api/sent")
def sent_list():
    """Složka Odeslané: odeslaná pošta všech účtů dohromady (z databáze)."""
    return _role_list(database.sent_folders())


@app.get("/api/spam")
def spam_list():
    """Složka Spam: spam všech účtů dohromady (z databáze)."""
    return _role_list(database.spam_folders())


@app.get("/api/archive")
def archive_list():
    """Složka Archiv: archivované zprávy všech účtů dohromady (z databáze)."""
    return _role_list(database.archive_folders(), archived=True)


def _role_list(by_acc, archived=False):
    locations = {a["id"]: by_acc[a["id"]] for a in store.all() if a["id"] in by_acc}
    page = max(0, request.args.get("page", 0, type=int))
    offset, limit = list_window(UNIFIED_PAGE_SIZE)
    version = database.version
    res = database.list_messages([], locations, page, limit, offset=offset, unread=unread_arg(),
                                 search=query_arg(), archived=archived)
    return jsonify(messages=res["messages"], has_more=res["has_more"], total=res["total"], errors=[], version=version)


@app.post("/api/trash/empty")
def trash_empty():
    """Vyprázdnit: natrvalo smaže všechny zprávy v koších všech účtů."""
    trash = database.trash_folders()
    accounts = [a for a in store.all() if a["id"] in trash]
    deleted, errors = 0, []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for acc, fut in [(a, ex.submit(syncer.empty_trash, a, trash[a["id"]])) for a in accounts]:
            try:
                deleted += fut.result()
            except Exception as e:
                errors.append(f"{acc['name']}: {mail.friendly_error(e)}")
    syncer.trigger()
    if errors:
        raise mail.MailError(tr("err.emptyTrashFailed", errors="; ".join(errors)))
    return jsonify(ok=True, deleted=deleted)


@app.get("/api/settings")
def settings_get():
    return jsonify(database.settings())


@app.put("/api/settings")
def settings_put():
    changes = request.get_json(force=True) or {}
    if "language" in changes and changes["language"] not in {"", *(l["code"] for l in i18n.languages())}:
        changes.pop("language")
    result = database.update_settings(changes)
    database.bump()  # např. vypnutý filtr podobnosti vrátí zprávy na jejich místo
    i18n.set_language(result["language"])
    syncer.trigger()  # případný úklid podle nového nastavení hned
    plugins.emit("settings_changed", keys=changes.keys() & result.keys())
    return jsonify(result)


UI_COLUMNS = ("sidebar", "list", "context")


@app.get("/api/ui")
def ui_get():
    """Rozvržení okna pro rozhraní: šířky sloupců (z window.json, viz layout.py)."""
    cols = layout.load().get("columns")
    return jsonify({"columns": cols} if isinstance(cols, dict) else {})


@app.put("/api/ui")
def ui_put():
    """Uloží šířky sloupců {columns: {sidebar|list|context: px}}; neplatné hodnoty se vynechají.
    Rozvržení je ve window.json (k počítači), ne v databázi (k poště)."""
    cols = (request.get_json(force=True) or {}).get("columns")
    if isinstance(cols, dict):
        clean = {k: round(v) for k, v in cols.items()
                 if k in UI_COLUMNS and isinstance(v, (int, float)) and 100 <= v <= 2000}
        layout.update(columns=clean)
    return ui_get()


@app.get("/api/i18n")
def i18n_get():
    """Katalog textů pro rozhraní a seznam jazyků. ?reload=1 znovu projde složky s jazyky (Nastavení)."""
    if request.args.get("reload"):
        i18n.reload()
        i18n.set_language(database.settings()["language"])
    # jazyk zatím nezvolený a ve složce s jazyky leží překlad → rozhraní hned na začátku nabídne výběr
    choose = not database.settings()["language"] and i18n.has_user_files()
    generation = langupdate.generation  # před katalogem: aktualizace mezitím → rozhraní si katalog načte znovu
    return jsonify(catalog=i18n.catalog(), languages=i18n.languages(), problems=i18n.problems(),
                   choose=choose, folder=str(i18n.user_dir()), generation=generation)


def open_in_system(path):
    """Otevře soubor v programu nastaveném v systému, složku v Průzkumníku (Windows) / ve Finderu (macOS)."""
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606
    else:
        macos.open_path(path)


def _open_folder(folder):
    """Otevře složku v Průzkumníku / ve Finderu (vytvoří ji). Jen desktopová aplikace."""
    if not EMBEDDED:
        return jsonify(error=i18n.t("error.desktopOnly")), 400
    folder.mkdir(parents=True, exist_ok=True)
    open_in_system(folder)
    return jsonify(folder=str(folder))


@app.post("/api/app/data-folder")
def app_open_data_folder():
    return _open_folder(DATA_DIR)


@app.post("/api/i18n/folder")
def i18n_open_folder():
    return _open_folder(i18n.user_dir())


@app.get("/api/i18n/official")
def i18n_official():
    """Oficiální překlady běžící verze ke stažení (z podepsaného latest.json na GitHubu): [{code, name}].
    Bez internetu (nebo u verze, která na GitHubu není) prázdný seznam."""
    try:
        langs = langupdate.official()
    except updater.UpdateError:
        return jsonify([])
    return jsonify([{"code": c, "name": v["name"]} for c, v in sorted(langs.items(), key=lambda kv: kv[1]["name"])])


@app.post("/api/i18n/install")
def i18n_install():
    """Stáhne oficiální překlad do složky s jazyky (ověřený podpisem vydání)."""
    code = str((request.get_json(force=True) or {}).get("code") or "")
    try:
        langupdate.install(code)
    except updater.UpdateError as e:
        return jsonify(error=tr("err.language.failed", error=tr(e.key, **e.params))), 502
    i18n.set_language(database.settings()["language"])
    return jsonify(languages=i18n.languages())


@app.get("/api/bayes")
def bayes_status():
    return jsonify(syncer.bayes.status())


@app.post("/api/bayes/reset")
def bayes_reset():
    """Zapomenout naučené a naučit se znovu z existujících zpráv (spam z pravidel, přečtená doručená pošta)."""
    syncer.bayes.reset()
    syncer.start_bayes_bootstrap()
    return jsonify(syncer.bayes.status())


# --------------------------------------------------------------------------
# Pluginy (Nastavení → Pluginy; plugins.py, docs/plugins.md)
# --------------------------------------------------------------------------

def _plugin_call(fn, *args):
    try:
        return fn(*args)
    except plugins.PluginError as e:
        if str(e) in ("not found", "not available"):
            abort(404)
        raise ValidationError(tr("plugins.invalidValue", field=str(e)))


@app.get("/api/plugins")
def plugins_list():
    return jsonify(plugins.info(i18n.current()))


@app.get("/api/plugins/status")
def plugins_status():
    if request.args.get("details") == "1":
        response = jsonify(plugins.status_details(i18n.current(), request.args.get("action_id")))
        response.cache_control.no_store = True
        return response
    return jsonify(plugins.statuses())


@app.put("/api/plugins/<plugin_id>")
def plugin_update(plugin_id):
    data = request.get_json(force=True) or {}
    if not isinstance(data, dict) or type(data.get("enabled")) is not bool:
        abort(400)
    _plugin_call(plugins.set_enabled, plugin_id, data["enabled"], data.get("approval"))
    return plugins_list()


@app.put("/api/plugins/<plugin_id>/settings")
def plugin_settings(plugin_id):
    data = request.get_json(force=True)
    if not isinstance(data, dict):
        abort(400)
    _plugin_call(plugins.update_settings, plugin_id, data.get("approval"), data.get("values"))
    return plugins_list()


@app.post("/api/plugins/<plugin_id>/action")
def plugin_action(plugin_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    action_id = _plugin_call(plugins.action, plugin_id, data.get("approval"), data.get("id"), data.get("values"))
    return jsonify(ok=True, action_id=action_id)


@app.post("/api/plugins/<plugin_id>/dialog-response")
def plugin_dialog_response(plugin_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    action_id = _plugin_call(plugins.dialog_response, plugin_id, data.get("approval"),
                             data.get("action_id"), data.get("choice"))
    return jsonify(ok=True, action_id=action_id)


@app.put("/api/plugins/<plugin_id>/network-origin")
def plugin_network_origin(plugin_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    _plugin_call(plugins.set_network_origin, plugin_id, data.get("approval"), data.get("url"),
                 data.get("allowed", True))
    return plugins_list()


@app.post("/api/plugins/folder")
def plugins_open_folder():
    return _open_folder(plugins.PLUGINS_DIR)


def _category_or_404(category):
    if category not in db.CATEGORIES:
        abort(404, tr("err.unknownCategory"))
    return category


@app.post("/api/categories/<category>/mark-read")
def category_mark_read(category):
    """Po opuštění Notifikací / Nedůležitých (podle nastavení): vše označit jako přečtené."""
    return jsonify(ok=True, count=syncer.mark_category_read(_category_or_404(category)))


@app.get("/api/categories/<category>/rules")
def category_rules(category):
    return jsonify(database.category_rules(_category_or_404(category)))


DOMAIN_RE = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")


def _category_rule_fields(data) -> dict:
    """Ověřené podmínky pravidla Nedůležitých / Notifikací: {sender, recipient, subject, subject_exact}.
    Odesílatel může být adresa, nebo jen doména (github.com – platí pro všechny adresy z ní)."""
    sender, recipient = (str(data.get(k) or "").strip().lower() for k in ("sender", "recipient"))
    sender = sender.lstrip("@")  # „@github.com“ = doména
    subject = mail.base_subject(str(data.get("subject") or "")).lower()
    if sender and not (mail.ADDR_RE.match(sender) if "@" in sender else DOMAIN_RE.match(sender)):
        raise ValidationError(tr("err.invalidSender"))
    if recipient and not mail.ADDR_RE.match(recipient):
        raise ValidationError(tr("err.invalidRecipient"))
    if len(subject) > 200:
        raise ValidationError(tr("err.subjectTooLong"))
    if not (sender or recipient or subject):
        raise ValidationError(tr("err.fillOne"))
    return {"sender": sender, "recipient": recipient, "subject": subject,
            "subject_exact": bool(subject and data.get("subject_exact"))}


@app.post("/api/categories/<category>/rules")
def category_rule_add(category):
    """Ruční pravidlo Nedůležitých / Notifikací z Nastavení (vyplněné podmínky musí platit všechny).
    Zařadí i zprávy, které už v doručené poště jsou a pravidlu odpovídají."""
    _category_or_404(category)
    rule = _category_rule_fields(request.get_json(force=True))
    _replace_simple(rule, ("category", category))
    database.add_category_rule(category, **rule)
    database.bump()
    syncer.trigger()
    return jsonify(database.category_rules(category))


@app.post("/api/categories/<category>/rules/preview")
def category_rule_preview(category):
    """Před uložením úpravy pravidla: kolik starších zpráv v doručené poště nové znění zařadí (UI se zeptá)."""
    rule = _category_rule_fields(request.get_json(force=True))
    return jsonify(count=database.category_rule_preview(_category_or_404(category), **rule))


@app.put("/api/categories/<category>/rules/<int:rule_id>")
def category_rule_update(category, rule_id):
    """Úprava pravidla Nedůležitých / Notifikací: odesílatel, příjemce, část předmětu (vyplněné musí platit všechny).
    Zprávy zařazené podle původního znění zůstanou, kde jsou; apply_existing=true zařadí i starší zprávy,
    které odpovídají novému znění (jinak platí jen pro nové zprávy)."""
    _category_or_404(category)
    data = request.get_json(force=True)
    rule = _category_rule_fields(data)
    if not database.update_category_rule(category, rule_id, **rule, apply_existing=bool(data.get("apply_existing"))):
        raise ValidationError(tr("err.ruleExists"))
    database.bump()
    syncer.trigger()
    return jsonify(ok=True)


@app.delete("/api/categories/<category>/rules/<int:rule_id>")
def category_rule_delete(category, rule_id):
    database.delete_category_rule(_category_or_404(category), rule_id)
    database.bump()
    return jsonify(ok=True)


@app.get("/api/spam-rules")
def spam_rules():
    return jsonify(database.spam_rules())


def _spam_rule_fields(data) -> dict:
    """Podmínky pravidla Spamu (jako u kategorií); vlastní adresa jako odesílatel spamu být nesmí."""
    conds = _category_rule_fields(data)
    if conds["sender"] and conds["sender"] in {a["email"].lower() for a in store.list_public()}:
        raise ValidationError(tr("err.spamOwnAddress"))
    return conds


@app.post("/api/spam-rules")
def spam_rule_add():
    """Ruční pravidlo Spamu z Nastavení: odesílatel (i doména), příjemce, předmět (část / přesně) – vyplněné
    musí platit všechny. Do spamu půjdou i odpovídající zprávy, které už ve schránkách jsou (na pozadí,
    stejně jako volba „Vše od …“ u zprávy; zprávy v ToDo zůstanou)."""
    conds = _spam_rule_fields(request.get_json(force=True))
    _replace_simple(conds, ("spam", None))
    database.add_spam_rule(**conds)
    database.bump()
    job_id = uuid.uuid4().hex[:12]
    with jobs_lock:
        jobs[job_id] = {"status": "running", "moved": 0, "errors": [], "sender": conds["sender"]}
    threading.Thread(target=_spam_sender_job, args=(job_id, conds, time.time()), daemon=True).start()
    return jsonify(rules=database.spam_rules(), job_id=job_id)


@app.put("/api/spam-rules/<int:rule_id>")
def spam_rule_update(rule_id):
    return _update_rule("spam_rules", rule_id, _spam_rule_fields(request.get_json(force=True)))


@app.delete("/api/spam-rules/<int:rule_id>")
def spam_rule_delete(rule_id):
    database.delete_spam_rule(rule_id)
    return jsonify(ok=True)


@app.get("/api/sync/status")
def sync_status():
    """Levný dotaz pro UI: změnila se data? (verze), nepřečtené v doručené poště, chyby synchronizace."""
    return jsonify(version=database.version, unread=database.unread_counts(), views=database.view_unread(),
                   folders=database.folder_unread(), trash=database.trash_total(a["id"] for a in store.all()),
                   spam=database.role_count("junk", [a["id"] for a in store.all()], unread=True),
                   errors=syncer.errors, auth_errors=syncer.authentication_errors(), notices=syncer.notices,
                   update=_update_brief(),
                   i18n=langupdate.generation, db_reset=_take_db_reset())


def _take_db_reset():
    """Jednorázové hlášení, že se nečitelná databáze odložila a začalo se znovu (viz db.Database)."""
    backup, database.unreadable_backup = database.unreadable_backup, None
    return tr("warn.dbUnreadable", file=backup.name) if backup else None


def _update_brief():
    st = updater.status()
    return {"status": st["status"], "version": st["version"]}


@app.post("/api/sync")
def sync_now():
    syncer.trigger()
    return jsonify(ok=True)


@app.post("/api/accounts/<acc_id>/messages/<int:uid>/spam")
def message_spam(acc_id, uid):
    """Přesun do spamu: z UI hned, na serveru na pozadí; pak hromadný přesun starších zpráv odesílatele."""
    acc = account_or_404(acc_id)
    data = request.get_json(force=True)
    folder = folder_arg(data)
    with_rule = (data.get("scope") or "sender") == "sender"  # message = jen tato zpráva, bez pravidla
    row = database.message(acc_id, folder, uid)
    if row is None:  # zpráva není v databázi (např. výsledek hledání) – odesílatele zjistíme na serveru
        with pool.get(acc) as M:
            mail._select(M, folder, readonly=True)
            recs = mail.fetch_header_records(M, [uid])
        if not recs:
            raise mail.MailError(tr("err.messageNotFoundDeleted"))
        row = recs[0]
    sender = row["from"][0]["addr"].lower() if row["from"] else None
    ts = row["date"]
    own = {a["email"].lower() for a in store.list_public()}
    job_id = None
    if with_rule and sender and sender not in own:  # z vlastní adresy pravidlo ani hromadný přesun neděláme
        database.replace_simple_rules("sender", sender, ("spam", None))
        database.add_spam_rule(sender)
        database.add_rule_hits(sender)
        job_id = uuid.uuid4().hex[:12]
        with jobs_lock:
            jobs[job_id] = {"status": "running", "moved": 0, "errors": [], "sender": sender}

    def op(M):
        syncer.bayes_learn(M, acc, folder, {uid: bayes.SPAM})
        mail.spam_message(M, folder, uid)
        if job_id:
            threading.Thread(target=_spam_sender_job, args=(job_id, sender, ts), daemon=True).start()

    def failed(msg):
        if job_id:
            with jobs_lock:
                jobs[job_id].update(status="done", errors=[msg])

    syncer.enqueue(acc, folder, uid, tr("op.spam"), op, remove=True, on_error=failed)
    database.remove_message(acc_id, folder, uid)
    database.bump()
    return jsonify(ok=True, job_id=job_id, sender=sender)


def _spam_criteria(conds):
    """Hledání na serveru, které zúží kandidáty pravidla Spamu (nejvýběrovější vyplněná podmínka)."""
    if conds["sender"]:
        return [("FROM", conds["sender"])]  # IMAP hledá podřetězec – stačí i pro doménu
    if conds["recipient"]:
        return [("TO", conds["recipient"]), ("CC", conds["recipient"])]
    return [("SUBJECT", conds["subject"])]


def _spam_sender_job(job_id, rule, ts):
    """Na pozadí: do spamu starší zprávy ze všech účtů, které odpovídají pravidlu (rule = odesílatel, nebo
    podmínky pravidla Spamu)."""
    conds = db.norm_conds({"sender": rule} if isinstance(rule, str) else rule)
    sender = conds["sender"] if not (conds["recipient"] or conds["subject"]) and "@" in conds["sender"] else None
    moved, errors = 0, []
    todo = database.todo_keys()  # zprávy v ToDo se automaticky nepřesouvají
    for acc in store.all():
        try:
            with bg_pool.get(acc) as M:
                moved += mail.move_matching_to_spam(M, _spam_criteria(conds), lambda r: db.rule_matches(conds, r),
                                                    ts, todo)
        except Exception as e:
            errors.append(f"{acc['name']}: {mail.friendly_error(e)}")
        with jobs_lock:
            jobs[job_id].update(moved=moved, errors=errors)
    with jobs_lock:
        jobs[job_id]["status"] = "done"
    if moved and sender:
        database.add_rule_hits(sender, moved)
    elif moved:
        rid = database.add_spam_rule(**conds)  # už existuje – jen id
        database.add_spam_rule_hits(rid, moved)
    syncer.trigger()


@app.get("/api/jobs/<job_id>")
def job_status(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if job is None:
            abort(404, tr("err.jobMissing"))
        result = dict(job)
        if job["status"] == "done":
            del jobs[job_id]
    return jsonify(result)


@app.get("/api/accounts/<acc_id>/messages/<int:uid>/locate")
def message_locate(acc_id, uid):
    """Kde zprávu najít v levém sloupci: pohled a pořadí zprávy v jeho seznamu.
    Přednost má složka aplikace, pak Důležité / Vzít na vědomí / Notifikace (Všechny doručené),
    pak Spam a Smazané; zprávy z ostatních složek (Odeslané, Archiv…) se ukážou v dané složce účtu."""
    account_or_404(acc_id)
    folder = folder_arg()
    if database.message(acc_id, folder, uid) is None:
        return jsonify(view=None)
    accounts = [a["id"] for a in store.all()]
    pos = lambda where, view="all": database.list_position(accounts, where, view, acc_id, folder, uid)
    for f in database.user_folders():
        if f["account_id"] == acc_id and f["imap_name"] == folder:
            return jsonify(view={"type": "ufolder", "id": f["id"], "title": f["name"]},
                           position=database.list_position([acc_id], folder, "all", acc_id, folder, uid))
    if folder == "INBOX":
        view = database.view_of(acc_id, folder, uid)
        return jsonify(view={"type": "unified", "filter": view}, position=pos("INBOX", view))
    for kind, by_acc in (("spam", database.spam_folders()), ("trash", database.trash_folders()),
                         ("sent", database.sent_folders())):
        if by_acc.get(acc_id) == folder:
            locations = {a: by_acc[a] for a in accounts if a in by_acc}
            return jsonify(view={"type": kind}, position=pos(locations))
    by_acc = database.archive_folders()
    if by_acc.get(acc_id) == folder:
        locations = {a: by_acc[a] for a in accounts if a in by_acc}
        position = database.list_position(accounts, locations, "all", acc_id, folder, uid, archived=True)
        if position is not None:  # Gmail: zpráva ze „Všech zpráv“, která je i jinde, v Archivu není
            return jsonify(view={"type": "archive"}, position=position)
    title = (database.folder(acc_id, folder) or {}).get("display") or mail.decode_utf7(folder)
    return jsonify(view={"type": "folder", "accountId": acc_id, "folder": folder, "title": title},
                   position=database.list_position([acc_id], folder, "all", acc_id, folder, uid))


# --------------------------------------------------------------------------
# Hledání: nejdřív okamžitě v uložených zprávách, pak dohledání na serverech (text zpráv, nestažené zprávy)
# --------------------------------------------------------------------------

REMOTE_PER_FOLDER = 200     # nejvýš tolik nejnovějších výsledků z jedné složky
REMOTE_FETCH = 50           # z toho nejvýš tolik nestažených zpráv (hlavičky ze serveru)
search_seq = {"n": 0}       # novější hledání ukončí starší, aby se nehromadila


@app.get("/api/search")
def search_all():
    """Hledání ve veškeré poště – z lokální databáze (okamžité). Pokročilé hledání:
    ?from= &to= &subject= (část textu) a ?att=1 / 0 (má / nemá přílohu)."""
    q = query_arg()
    adv = {k: " ".join((request.args.get(a) or "").split()) or None
           for k, a in (("sender", "from"), ("recipient", "to"), ("subject", "subject"))}
    att = request.args.get("att")
    adv["attachments"] = {"1": True, "0": False}.get(att)
    if not q and not any(adv[k] for k in ("sender", "recipient", "subject")):
        return jsonify(messages=[], has_more=False, version=database.version)
    version = database.version
    found, more = database.search_all(q, [a["id"] for a in store.all()], **adv)
    return jsonify(messages=found, has_more=more, version=version)


def _search_locations():
    """Kde hledat na serveru: ({účet: [složky]}, pohled doručené pošty nebo None) podle ?scope=."""
    scope = request.args.get("scope") or "all"
    accounts = store.all()
    if scope == "all":  # veškerá pošta: synchronizované složky + koš
        locs = {}
        for a in accounts:
            folders = database.folders(a["id"])
            names = [f["name"] for f in sync.context_folders(folders, database.user_folder_names(a["id"]))]
            names += [f["name"] for f in folders if f["role"] == "trash" and f["name"] not in names]
            locs[a["id"]] = names
        return locs, None
    if scope == "unified":
        view = request.args.get("filter") or "all"
        if view not in db.VIEW_FILTERS:
            abort(400, tr("err.unknownView"))
        return {a["id"]: ["INBOX"] for a in accounts}, view
    if scope == "ufolder":
        f = _folder_or_404(request.args.get("id", type=int) or 0)
        return ({f["account_id"]: [f["imap_name"]]} if f["account_id"] and store.get(f["account_id"]) else {}), None
    if scope in ("spam", "trash", "sent", "archive"):
        by_acc = {"spam": database.spam_folders, "trash": database.trash_folders,
                  "sent": database.sent_folders, "archive": database.archive_folders}[scope]()
        return {a["id"]: [by_acc[a["id"]]] for a in accounts if a["id"] in by_acc}, None
    if scope == "folder":
        acc = account_or_404(request.args.get("account"))
        return {acc["id"]: [folder_arg()]}, None
    abort(400, tr("err.unknownScope"))


def _local_match(m, term):
    """Našel by zprávu už lokální filtr? (pak ji dohledání na serveru nevrací znovu)"""
    t = term.lower()
    people = m["from"] + m["to"] + m.get("cc", [])
    return t in (m["subject"] or "").lower() or any(t in f"{a.get('name') or ''} {a.get('addr') or ''}".lower()
                                                   for a in people)


@app.get("/api/search/remote")
def search_remote():
    """Dohledání na serverech: zprávy, které lokální filtr nenajde – shoda v textu zprávy nebo zprávy,
    které ještě nejsou stažené. Novější hledání starší ukončí (stale)."""
    q = query_arg()
    if not q or len(q) < 2:
        return jsonify(messages=[], errors=[])
    locations, view = _search_locations()
    with jobs_lock:
        search_seq["n"] += 1
        seq = search_seq["n"]
    is_stale = lambda: search_seq["n"] != seq
    if view not in (None, "all"):
        category_of, mine = database.categorizer(), database.my_addresses()

    def in_view(m):
        if view in (None, "all"):
            return True
        cat = category_of(m)
        if cat:
            return view == cat
        direct = any(a["addr"].lower() in mine.get(m["account_id"], ()) for a in m["to"])
        return view == ("important" if direct else "fyi")

    def work(acc_id, folders):
        acc, out = store.get(acc_id), []
        if acc is None:
            return out
        with bg_pool.get(acc) as M:
            for folder in folders:
                if is_stale():
                    break
                try:
                    mail._select(M, folder, readonly=True)
                    uids = sorted((int(u) for u in mail._search(M, q)), reverse=True)[:REMOTE_PER_FOLDER]
                except mail.MailError:
                    continue  # složka mezitím zmizela / server hledání v ní neumí
                known = database.messages_by_uids(acc_id, folder, uids)
                out += [m for m in known.values() if not _local_match(m, q)]
                unknown = [u for u in uids if u not in known][:REMOTE_FETCH]
                if unknown:
                    label = database.folder_label(acc_id, folder)
                    for r in mail.fetch_header_records(M, unknown):
                        if r.get("deleted"):
                            continue
                        m = {k: v for k, v in r.items() if k in mail.LIST_FIELDS or k in ("message_id", "base_subject")}
                        m.update(account_id=acc_id, folder=folder, folder_label=label, cc=r.get("cc", []),
                                 prio=0 if folder == "INBOX" else 1)
                        out.append(m)
        return out

    found, errors = [], []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = [(acc_id, ex.submit(work, acc_id, folders)) for acc_id, folders in locations.items() if folders]
        for acc_id, fut in futures:
            try:
                found += fut.result()
            except Exception as e:
                errors.append(f"{(store.get(acc_id) or {}).get('name', acc_id)}: {mail.friendly_error(e)}")
    if is_stale():
        return jsonify(stale=True, messages=[], errors=[])
    found = [m for m in database.dedupe(found) if in_view(m)]
    return jsonify(messages=unread_only(found, unread_arg()), errors=errors)


@app.get("/api/accounts/<acc_id>/messages/<int:uid>/context")
def message_context(acc_id, uid):
    """Související zprávy. Běží na samostatném spojení; zastaralé požadavky (uživatel mezitím
    otevřel jinou zprávu) se ukončí, aby se nehromadily."""
    acc = account_or_404(acc_id)
    folder = folder_arg()
    row = database.message(acc_id, folder, uid)
    if row and syncer.context_ready(acc_id):
        me = acc["email"].lower()
        counterpart = row["from"][0]["addr"] if row["from"] else ""
        if counterpart.lower() == me:  # moje odeslaná zpráva – protistranou je adresát
            counterpart = next((a["addr"] for a in row["to"] if a["addr"].lower() != me), "")
        related = database.related(acc_id, sync.context_folders(database.folders(acc_id), database.user_folder_names(acc_id)),
                                   me, counterpart,
                                   row["base_subject"], row["message_id"], database.refs_of(acc_id, folder, uid))
        return jsonify(messages=related, counterpart=counterpart, cached=True)

    with jobs_lock:
        seq = context_seq[acc_id] = context_seq.get(acc_id, 0) + 1
    is_stale = lambda: context_seq.get(acc_id) != seq
    with bg_pool.get(acc) as M:
        if is_stale():
            return jsonify(stale=True, messages=[])
        mail._select(M, folder, readonly=True)
        headers = mail._fetch_headers(M, [uid], "FROM TO CC SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES")
        if not headers:
            raise mail.MailError(tr("err.messageNotFound"))
        _, _, h = headers[0]
        me = acc["email"].lower()
        frm, to = mail.parse_addrs(str(h.get("From") or "")), mail.parse_addrs(str(h.get("To") or ""))
        counterpart = frm[0]["addr"] if frm else ""
        if counterpart.lower() == me:  # moje odeslaná zpráva – protistranou je adresát
            counterpart = next((a["addr"] for a in to if a["addr"].lower() != me), "")
        related = mail.find_related(M, me, counterpart, mail.get_header(h, "Subject"),
                                    mail.get_header(h, "Message-ID").strip(), is_stale, refs=mail.thread_refs(h))
    if related is None:
        return jsonify(stale=True, messages=[])
    for m in related:
        m["account_id"] = acc_id
    return jsonify(messages=related, counterpart=counterpart)


# --------------------------------------------------------------------------
# Odeslání
# --------------------------------------------------------------------------

@app.post("/api/send")
def send():
    data = request.get_json(force=True)
    acc = account_or_404(data.get("account_id"))
    to, cc, bcc = (str(data.get(k) or "").strip() for k in ("to", "cc", "bcc"))
    recipient_groups = {key: mail.parse_recipients(**{key: value})
                        for key, value in (("to", to), ("cc", cc), ("bcc", bcc))}
    recipients = list(dict.fromkeys(address for group in recipient_groups.values() for address in group))
    to, cc = (v.strip().strip(",;").replace(";", ",") for v in (to, cc))

    attachments = []
    for a in data.get("attachments") or []:
        try:
            content = base64.b64decode(a["data"], validate=True)
        except Exception:
            raise mail.MailError(tr("err.badAttachment", name=a.get("filename")))
        attachments.append((a.get("filename") or "priloha", a.get("content_type") or "application/octet-stream", content))

    fwd = data.get("forward")  # přílohy z přeposílané zprávy
    if fwd and fwd.get("indexes"):
        src = account_or_404(fwd.get("account_id"))
        with pool.get(src) as M:
            attachments += mail.get_attachments(M, fwd["folder"], int(fwd["uid"]), [int(i) for i in fwd["indexes"]])

    msg = mail.build_message(acc, to, cc, str(data.get("subject") or ""), str(data.get("body") or ""),
                             data.get("in_reply_to") or None, data.get("references") or None, attachments)
    msg = plugins.apply_filter("before_send", msg, account_email=acc.get("email"), **recipient_groups)
    job = lambda: _deliver(acc, msg, recipients, (to, cc, bcc))
    delay = min(max(float(data.get("delay") or 0), 0), 30)
    if not delay:
        return jsonify(ok=True, warning=job())
    return jsonify(ok=True, pending_id=_schedule_send(job, delay))


def _deliver(acc, msg, recipients, fields):
    """Odeslání připravené zprávy (SMTP + kopie v Odeslaných). Vrací varování, nebo None."""
    warning = mail.send_message(acc, msg, recipients, pool)
    try:
        database.add_sent_contacts([(a["name"], a["addr"]) for v in fields for a in mail.parse_addrs(v)])
    except Exception:
        pass  # zpráva odešla; adresáti se do kontaktů dostanou i synchronizací Odeslaných
    syncer.trigger()  # kopie v Odeslaných se hned objeví i ve složce Odeslané
    return warning


# --- odložené odeslání: zpráva je připravená a ověřená a čeká. Klient po odpočtu (a zavření lišty s tlačítkem
# Zrušit odeslání) pošle commit – teprve pak zpráva odejde. Časovač je jen pojistka pro případ, že se klient
# už neozve (obnovená stránka); při ukončení aplikace čekající zprávy odejdou hned (flush_pending_sends).

SEND_FALLBACK = 60          # s navíc k prodlevě, po kterých zpráva odejde i bez commitu

pending_sends = {}           # id -> {"state": waiting|sending|done, "job", "timer", "done": Event, "result"}
pending_lock = threading.Lock()


def _schedule_send(job, delay):
    sid = uuid.uuid4().hex
    entry = {"state": "waiting", "job": job, "done": threading.Event(), "result": None}
    entry["timer"] = threading.Timer(delay + SEND_FALLBACK, _run_pending, (sid,))
    entry["timer"].daemon = True
    with pending_lock:
        pending_sends[sid] = entry
    entry["timer"].start()
    return sid


def _run_pending(sid):
    with pending_lock:
        entry = pending_sends.get(sid)
        if not entry or entry["state"] != "waiting":
            return
        entry["state"] = "sending"
    try:
        entry["result"] = {"ok": True, "warning": entry["job"]()}
    except Exception as e:
        entry["result"] = {"ok": False, "error": str(e) if isinstance(e, mail.MailError) else mail.friendly_error(e)}
    entry["state"] = "done"
    entry["done"].set()


def flush_pending_sends():
    """Při ukončení aplikace: zprávy, které ještě čekají na odeslání, odeslat hned (jinak by se ztratily)."""
    with pending_lock:
        waiting = [sid for sid, e in pending_sends.items() if e["state"] == "waiting"]
    for sid in waiting:
        pending_sends[sid]["timer"].cancel()
        _run_pending(sid)
    for e in list(pending_sends.values()):  # i ty, které se právě odesílají
        e["done"].wait(120)


@app.post("/api/send/<sid>/cancel")
def send_cancel(sid):
    """Zrušení odloženého odeslání – jen dokud zpráva ještě neodchází."""
    with pending_lock:
        entry = pending_sends.get(sid)
        if not entry:
            abort(404, tr("err.sendCannotStop"))
        if entry["state"] != "waiting":
            raise ValidationError(tr("err.sendInProgress"))
        entry["timer"].cancel()
        del pending_sends[sid]
    return jsonify(ok=True)


@app.post("/api/send/<sid>/commit")
def send_commit(sid):
    """Odpočet skončil: odeslat čekající zprávu hned a vrátit výsledek."""
    with pending_lock:
        entry = pending_sends.get(sid)
    if not entry:
        abort(404, tr("err.sendMissing"))
    entry["timer"].cancel()
    _run_pending(sid)        # nic neudělá, pokud už zprávu odeslala pojistka – pak jen počkáme na výsledek
    entry["done"].wait(120)
    with pending_lock:
        pending_sends.pop(sid, None)
    result = entry["result"] or {"ok": False, "error": tr("err.sendTimeout")}
    if not result["ok"]:
        raise mail.MailError(result["error"])
    return jsonify(ok=True, warning=result["warning"])


@app.get("/api/contacts")
def contacts():
    """Adresy pro našeptávání v polích Komu / Kopie / Skrytá (filtruje se v prohlížeči)."""
    return jsonify(contacts=database.contacts())

