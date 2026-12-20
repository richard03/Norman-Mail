"""Pluginy: rozšíření, která nejsou součástí Norman Mail a uživatel je přidá do složky plugins v datové složce.

Plugin je složka plugins/<id>/ se souborem plugin.json (manifest) a plugin.py (kód). Načte ho jen verze, která
běží jako desktopová aplikace (main.py), a jen když ho uživatel výslovně povolí v Nastavení → Pluginy. Při
povolení se uloží otisk (SHA-256) souborů pluginu; plugin, který se od té doby změnil, se nenačte, dokud ho
uživatel nepovolí znovu (nikdo mu tak nepodstrčí jiný kód).

Průběh (viz main.py):
  1. startup()  – před otevřením databáze: načtení povolených pluginů, setup(ctx), použití odložených souborů
                  (ctx.import_database, ctx.stage_file) – databáze ani účty ještě nejsou načtené;
  2. ready(app) – jádro je načtené, synchronizace ještě neběží: událost „ready“;
  3. za běhu    – události (emit), filtry (apply_filter), akce a nastavení z rozhraní;
  4. shutdown() – po zavření okna: událost „shutdown“ (databáze je ještě otevřená).

Kód pluginu běží ve stejném procesu jako aplikace a má stejná práva (k poště, heslům i souborům). Chyby
pluginu se zachytí a ukážou v Nastavení, aplikace kvůli nim nespadne. Popis pro autory pluginů:
docs/plugins.md. Nouzový režim bez pluginů: parametr --safe-mode nebo proměnná NORMANMAIL_SAFE_MODE=1."""

import hashlib
import importlib.machinery
import importlib.util
import json
import logging
import os
import queue
import re
import secrets
import shutil
import sys
import threading
import time
import types
from pathlib import Path

import store
from store import DATA_DIR
from version import VERSION

API_VERSION = 1  # verze rozhraní pro pluginy; plugin s vyšší verzí v manifestu se nenačte
PLUGINS_DIR = DATA_DIR / "plugins"            # nainstalované pluginy (každý ve vlastní podsložce)
STATE_FILE = DATA_DIR / "plugins.json"        # povolení, otisky a nastavení pluginů (patří k počítači)
PLUGIN_DATA = DATA_DIR / "plugin-data"        # vlastní data pluginů (ctx.data_dir)
STAGING = DATA_DIR / "plugin-staging"         # soubory, které se vymění při příštím spuštění
STAGED_LIST = STAGING / "staged.json"
STARTING = DATA_DIR / "plugin-starting"       # id pluginu, jehož setup / ready právě běží (pád = vypnout ho)
MANIFEST = "plugin.json"
ENTRY = "plugin.py"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
SETUP_TIMEOUT = 60      # s: setup(ctx) a událost ready
SHUTDOWN_TIMEOUT = 60   # s: událost shutdown (okno je už zavřené)
SECRET_SERVICE = "NormanMail-plugin-{id}"
LOG_NAME = "plugin.log"   # ctx.log a chyby pluginu (v data_dir pluginu)
LOG_MAX = 1024 * 1024     # větší log se při spuštění odsune jako plugin.log.1

EVENTS = ("ready", "shutdown", "settings_changed", "accounts_changed", "api_call", "messages_stored",
          "sync_cycle", "config_changed")
SYNC_EVENTS = ("ready", "shutdown")  # ostatní události dostává plugin ve vlastním vlákně (nebrzdí aplikaci)
FILTERS = ("before_send",)
FIELD_TYPES = ("text", "password", "number", "checkbox", "select")
DB_NAME = "mailer.db"
# soubory a složky v datové složce, které ctx.stage_file vyměnit nesmí (databáze jen přes import_database)
PROTECTED = {"plugins", "plugins.json", "plugin-data", "plugin-staging", "plugin-starting", "webview",
             "mailer.key", DB_NAME, DB_NAME + "-wal", DB_NAME + "-shm", DB_NAME + "-journal"}

log = logging.getLogger("mailer.plugins")


class PluginError(Exception):
    """Chyba pluginu nebo chybné volání rozhraní pluginem (text je pro autora pluginu)."""


class Rejected(Exception):
    """Filtr pluginu odmítl akci (např. odeslání zprávy); text se ukáže uživateli."""


# ---------------------------------------------------------------------------------------------- stav

_lock = threading.RLock()
_plugins = {}          # id -> Plugin (všechny nalezené, i vypnuté)
_app = None            # modul app po ready()
_safe_mode = False
_started = False
_restart = False       # plugin nebo uživatel chce restart (main.py po zavření okna spustí aplikaci znovu)
_quit = None           # zavře okno (nastaví main.py)


def safe_mode_requested(argv=None) -> bool:
    argv = sys.argv[1:] if argv is None else argv
    return "--safe-mode" in argv or os.environ.get("NORMANMAIL_SAFE_MODE") == "1"


def _write_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), "utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default):
    try:
        data = json.loads(path.read_text("utf-8"))
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def load_state() -> dict:
    """{id: {"enabled": bool, "hash": str, "settings": {...}, "note": str}}"""
    with _lock:
        return _read_json(STATE_FILE, {}).get("plugins", {}) if STATE_FILE.exists() else {}


def _update_state(plugin_id, **changes):
    with _lock:
        data = _read_json(STATE_FILE, {})
        plugins = data.setdefault("plugins", {})
        entry = plugins.setdefault(plugin_id, {})
        for k, v in changes.items():
            if v is None:
                entry.pop(k, None)
            else:
                entry[k] = v
        _write_json(STATE_FILE, data)
        return entry


def localize(value, lang=None) -> str:
    """Text z manifestu: řetězec, nebo {"en": …, "cs": …} – zvolený jazyk, angličtina, první dostupný."""
    if isinstance(value, dict):
        if not value:
            return ""
        if lang is None:
            import i18n
            lang = i18n.current()
        lang = lang or "en"
        return str(value.get(lang) or value.get(lang.split("-")[0]) or value.get("en") or next(iter(value.values())))
    return "" if value is None else str(value)


def _plugin_files(folder: Path) -> list:
    """Soubory pluginu pro otisk: všechny kromě __pycache__ (plugin se z něj nikdy nenačítá, viz _SourceLoader)
    a skrytých souborů a složek (.git, .DS_Store – Python z nich importovat nejde). Symbolické odkazy nejsou
    povolené: soubory, na které ukazují, by se mohly měnit mimo otisk."""
    if folder.is_symlink():
        raise PluginError("the plugin folder must not be a symbolic link")
    files = []
    for root, dirs, names in os.walk(folder):
        for name in dirs + names:
            if os.path.islink(os.path.join(root, name)):
                raise PluginError(f"symbolic links are not allowed ({Path(root, name).relative_to(folder).as_posix()})")
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
        files += [Path(root, n) for n in names if not n.startswith(".")]
    return sorted(files)


def fingerprint(folder: Path) -> str:
    """Otisk všech souborů pluginu (viz _plugin_files), vč. případných .pyc mimo __pycache__."""
    h = hashlib.sha256()
    for path in _plugin_files(folder):
        h.update(path.relative_to(folder).as_posix().encode("utf-8") + b"\0")
        h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


def _version_tuple(v) -> tuple:
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return ()


def _check_text(value, what):
    if not isinstance(value, (str, dict)) or (isinstance(value, dict) and not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value.items())):
        raise PluginError(f"{what}: expected a string or {{language: text}}")


def _check_field(f):
    if not isinstance(f, dict) or not isinstance(f.get("key"), str) or not re.match(r"^[A-Za-z0-9_.-]{1,60}$", f["key"]):
        raise PluginError("settings: every field needs a 'key' (letters, digits, _ . -)")
    if f.get("type", "text") not in FIELD_TYPES:
        raise PluginError(f"settings.{f['key']}: unknown type (allowed: {', '.join(FIELD_TYPES)})")
    _check_text(f.get("label", f["key"]), f"settings.{f['key']}.label")
    if "help" in f:
        _check_text(f["help"], f"settings.{f['key']}.help")
    if f.get("type") == "select":
        opts = f.get("options")
        if not isinstance(opts, list) or not opts or not all(isinstance(o, dict) and isinstance(o.get("value"), str)
                                                              for o in opts):
            raise PluginError(f"settings.{f['key']}: 'select' needs options [{{value, label}}]")
        for o in opts:
            _check_text(o.get("label", o["value"]), f"settings.{f['key']}.options.label")


def read_manifest(folder: Path) -> dict:
    """Načte a ověří plugin.json. Chyba → PluginError (s textem pro autora pluginu)."""
    try:
        m = json.loads((folder / MANIFEST).read_text("utf-8-sig"))
    except FileNotFoundError:
        raise PluginError(f"{MANIFEST} is missing")
    except (OSError, ValueError) as e:
        raise PluginError(f"{MANIFEST}: {e}")
    if not isinstance(m, dict):
        raise PluginError(f"{MANIFEST}: expected a JSON object")
    if m.get("id") != folder.name or not ID_RE.match(folder.name):
        raise PluginError(f"'id' must equal the folder name and match {ID_RE.pattern}")
    for key in ("name", "version"):
        if not m.get(key):
            raise PluginError(f"'{key}' is required")
    _check_text(m["name"], "name")
    for key in ("description", "author"):
        if key in m:
            _check_text(m[key], key)
    if not isinstance(m.get("api", 1), int):
        raise PluginError("'api' must be an integer")
    for f in m.get("settings", []) if isinstance(m.get("settings", []), list) else [None]:
        _check_field(f)
    keys = [f["key"] for f in m.get("settings", [])]
    if len(keys) != len(set(keys)):
        raise PluginError("settings: duplicate key")
    actions = m.get("actions", [])
    if not isinstance(actions, list) or not all(isinstance(a, dict) and isinstance(a.get("id"), str) for a in actions):
        raise PluginError("actions: expected [{id, label}]")
    for a in actions:
        _check_text(a.get("label", a["id"]), f"actions.{a['id']}.label")
    if not (folder / ENTRY).is_file():
        raise PluginError(f"{ENTRY} is missing")
    _plugin_files(folder)  # symbolické odkazy
    return m


# ---------------------------------------------------------------------------------------------- plugin

class Plugin:
    """Jeden nalezený plugin. state: disabled | changed | invalid | incompatible | loaded | error | safe_mode."""

    def __init__(self, folder: Path):
        self.id = folder.name
        self.folder = folder
        self.manifest = {}
        self.state = "disabled"
        self.error = None            # poslední chyba (text pro Nastavení)
        self.status = None           # (text, level) z ctx.set_status
        self.module = None
        self.ctx = None
        self.handlers = {}           # událost -> [fn]
        self.filters = {}            # filtr -> [fn]
        self.actions = {}            # id akce -> fn
        self.timers = []
        self.start_entry = {}        # záznam z plugins.json při spuštění (změna od té doby = potřeba restartu)
        self._queue = None
        self._worker = None

    # -------------------------------------------------------------- volání kódu pluginu

    def fail(self, where, e):
        self.error = f"{where}: {type(e).__name__}: {e}"
        log.error("Plugin %s – %s", self.id, self.error, exc_info=e)
        if self.ctx is not None:
            self.ctx.log.error("%s", self.error, exc_info=e)

    def call(self, where, fn, *args):
        """Zavolá kód pluginu; výjimku zaznamená (do logu a Nastavení) a vrátí None."""
        try:
            return fn(*args)
        except Rejected:
            raise
        except Exception as e:
            self.fail(where, e)
            return None

    def call_with_timeout(self, where, fn, *args, timeout=None) -> bool:
        """Zavolá kód pluginu v samostatném vlákně a počká nejvýš timeout sekund (výchozí SETUP_TIMEOUT).
        False = chyba nebo čas vypršel."""
        timeout = SETUP_TIMEOUT if timeout is None else timeout
        done = {}

        def run():
            try:
                fn(*args)
                done["ok"] = True
            except Exception as e:
                self.fail(where, e)

        t = threading.Thread(target=run, name=f"plugin-{self.id}-{where}", daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            self.error = f"{where}: did not finish within {timeout} s"
            log.error("Plugin %s: %s", self.id, self.error)
            return False
        return bool(done)

    def post(self, fn, *args):
        """Asynchronní volání (události, akce): vlastní vlákno pluginu, pořadí zůstává zachované."""
        with _lock:
            if self._queue is None:
                self._queue = queue.Queue()
                self._worker = threading.Thread(target=self._work, name=f"plugin-{self.id}", daemon=True)
                self._worker.start()
        self._queue.put((fn, args))

    def _work(self):
        while True:
            fn, args = self._queue.get()
            if fn is None:
                return
            self.call(getattr(fn, "__name__", "handler"), fn, *args)

    def stop(self):
        for t in self.timers:
            t.cancel()
        if self._queue is not None:
            self._queue.put((None, ()))

    # -------------------------------------------------------------- nastavení

    def fields(self) -> list:
        return [dict(f, type=f.get("type", "text")) for f in self.manifest.get("settings", [])]

    def values(self) -> dict:
        """Hodnoty nastavení (bez hesel) doplněné výchozími."""
        stored = load_state().get(self.id, {}).get("settings", {})
        out = {}
        for f in self.fields():
            if f["type"] == "password":
                continue
            default = f.get("default", {"checkbox": False, "number": 0}.get(f["type"], ""))
            out[f["key"]] = stored.get(f["key"], default)
        return out


def _coerce(field, value):
    """Hodnota z formuláře podle typu pole; neplatná → PluginError."""
    t = field["type"]
    if t == "checkbox":
        return bool(value)
    if t == "number":
        try:
            n = float(value)
        except (TypeError, ValueError):
            raise PluginError(field["key"])
        n = int(n) if n == int(n) else n
        if ("min" in field and n < field["min"]) or ("max" in field and n > field["max"]):
            raise PluginError(field["key"])
        return n
    value = "" if value is None else str(value)
    if t == "select" and value not in {o["value"] for o in field["options"]}:
        raise PluginError(field["key"])
    if len(value) > 4000:
        raise PluginError(field["key"])
    return value


class _Event(types.SimpleNamespace):
    """Údaje události: atributy (event.account_id) i event.get("account_id"). Nové údaje mohou přibýt."""

    def get(self, key, default=None):
        return getattr(self, key, default)


class _Timer:
    def __init__(self, plugin, seconds, fn, delay):
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(plugin, seconds, fn, delay),
                                        name=f"plugin-{plugin.id}-timer", daemon=True)
        self._thread.start()

    def _run(self, plugin, seconds, fn, delay):
        wait = seconds if delay is None else delay
        while not self._stop.wait(wait):
            plugin.call("timer", fn)
            wait = seconds

    def cancel(self):
        self._stop.set()


class Context:
    """Rozhraní pro plugin (argument setup(ctx)). Popis: docs/plugins.md. Atributy začínající podtržítkem
    a ctx.app nejsou stabilní rozhraní."""

    api_version = API_VERSION
    PluginError = PluginError
    Rejected = Rejected

    def __init__(self, plugin: Plugin):
        self._plugin = plugin
        self.id = plugin.id
        self.manifest = dict(plugin.manifest)
        self.version = str(plugin.manifest.get("version"))
        self.plugin_dir = plugin.folder
        self.data_dir = PLUGIN_DATA / plugin.id
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.app_data_dir = DATA_DIR
        self.app_version = VERSION
        self.platform = "macos" if sys.platform == "darwin" else "windows" if sys.platform == "win32" else sys.platform
        self.portable = bool(store.portable_dir())
        self.log = _plugin_logger(plugin.id, self.data_dir)

    # -------------------------------------------------------------- registrace

    def on(self, event, fn=None):
        """Obsluha události; jde použít i jako dekorátor @ctx.on("shutdown")."""
        if event not in EVENTS:
            raise PluginError(f"unknown event {event!r} (known: {', '.join(EVENTS)})")
        if fn is None:
            return lambda f: self.on(event, f)
        self._plugin.handlers.setdefault(event, []).append(fn)
        return fn

    def filter(self, name, fn=None):
        """Filtr: fn(hodnota, event) vrací novou hodnotu (None = beze změny), nebo vyhodí ctx.Rejected."""
        if name not in FILTERS:
            raise PluginError(f"unknown filter {name!r} (known: {', '.join(FILTERS)})")
        if fn is None:
            return lambda f: self.filter(name, f)
        self._plugin.filters.setdefault(name, []).append(fn)
        return fn

    def action(self, action_id, fn=None):
        """Obsluha tlačítka z manifestu (actions). fn() běží na pozadí; vrácený text se ukáže uživateli."""
        if action_id not in {a["id"] for a in self._plugin.manifest.get("actions", [])}:
            raise PluginError(f"action {action_id!r} is not declared in {MANIFEST}")
        if fn is None:
            return lambda f: self.action(action_id, f)
        self._plugin.actions[action_id] = fn
        return fn

    # -------------------------------------------------------------- nastavení a tajemství

    @property
    def settings(self) -> dict:
        """Hodnoty nastavení z manifestu (bez polí typu password – ta vrací ctx.setting / get_secret)."""
        return self._plugin.values()

    def setting(self, key, default=None):
        field = next((f for f in self._plugin.fields() if f["key"] == key), None)
        if field and field["type"] == "password":
            return self.get_secret("setting:" + key) or default
        return self._plugin.values().get(key, default)

    def set_setting(self, key, value):
        field = next((f for f in self._plugin.fields() if f["key"] == key), None)
        if field is None:
            raise PluginError(f"setting {key!r} is not declared in {MANIFEST}")
        if field["type"] == "password":
            return self.set_secret("setting:" + key, value)
        value = _coerce(field, value)
        with _lock:
            settings = dict(load_state().get(self.id, {}).get("settings", {}), **{key: value})
            _update_state(self.id, settings=settings)

    def get_secret(self, name):
        """Tajný údaj pluginu (heslo, token) ze systémové klíčenky; bez klíčenky ze souboru v data_dir."""
        return get_secret(self.id, name)

    def set_secret(self, name, value):
        set_secret(self.id, name, value)

    def delete_secret(self, name):
        delete_secret(self.id, name)

    # -------------------------------------------------------------- hlášení

    def set_status(self, text, level="info"):
        """Stav pluginu v Nastavení → Pluginy (např. „Synchronizováno 10:42“). level: info | ok | error."""
        self._plugin.status = (str(text), level if level in ("info", "ok", "error") else "info") if text else None

    def notify(self, text, error=False):
        """Krátké hlášení dole v okně aplikace."""
        if _app is not None:
            _app.syncer.notice(str(text), level="error" if error else "info")
        else:
            self.log.info("%s", text)

    # -------------------------------------------------------------- vlákna

    def every(self, seconds, fn, delay=None):
        """Volá fn() každých seconds sekund (první volání po delay, jinak po seconds). Vrací objekt s cancel()."""
        if seconds < 1:
            raise PluginError("every(): interval must be at least 1 s")
        timer = _Timer(self._plugin, seconds, fn, delay)
        self._plugin.timers.append(timer)
        return timer

    def run_in_background(self, fn, *args):
        """Spustí fn(*args) ve vlákně pluginu (stejné jako události; běží postupně)."""
        self._plugin.post(fn, *args)

    # -------------------------------------------------------------- aplikace a data

    @property
    def ready(self) -> bool:
        return _app is not None

    @property
    def app(self):
        """Modul app (jádro aplikace) po události ready, jinak None. Vnitřní rozhraní, mezi verzemi se mění."""
        return _app

    @property
    def database(self):
        """Otevřená databáze (db.Database) po události ready, jinak None. Vnitřní rozhraní."""
        return _app.database if _app is not None else None

    def export_database(self, dest, key=None) -> bool:
        """Konzistentní kopie databáze do souboru dest, zašifrovaná klíčem key (32 bajtů), nebo nešifrovaná
        (key=None). Jde volat kdykoli (i v setup, kdy aplikace databázi ještě neotevřela).
        Vrací False, když databáze zatím neexistuje."""
        return export_database(dest, key)

    def import_database(self, src, key=None):
        """Připraví výměnu databáze za soubor src (zašifrovaný klíčem key, nebo nešifrovaný). Ověří ho,
        přešifruje klíčem tohoto počítače a uloží stranou; vymění se při příštím spuštění (v setup hned
        po setup všech pluginů). Dosavadní databáze zůstane jako mailer.db.bak."""
        stage_database(src, key, self.id)

    def stage_file(self, relpath, src):
        """Připraví výměnu souboru datové složky (např. accounts.json) – src je cesta nebo bajty. Použije se
        při příštím spuštění (v setup hned). Dosavadní soubor zůstane jako <název>.bak."""
        stage_file(relpath, src, self.id)

    def restart(self):
        """Zavře okno a spustí aplikaci znovu (použijí se připravené soubory). Jen po ready."""
        request_restart()


def _plugin_logger(plugin_id, data_dir: Path):
    """Logger pluginu: zapisuje do data_dir/plugin.log (sestavená aplikace nemá konzoli)."""
    logger = logging.getLogger(f"mailer.plugin.{plugin_id}")
    if not logger.handlers:
        path = data_dir / LOG_NAME
        try:
            if path.exists() and path.stat().st_size > LOG_MAX:
                os.replace(path, path.with_name(LOG_NAME + ".1"))
            handler = logging.FileHandler(path, encoding="utf-8", delay=True)
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logger.addHandler(handler)
        except OSError:
            pass
        logger.setLevel(logging.INFO)
    return logger


# ---------------------------------------------------------------------------------------------- tajné údaje

def _secrets_file(plugin_id) -> Path:
    return PLUGIN_DATA / plugin_id / "secrets.json"


def get_secret(plugin_id, name):
    if store.KEYRING_OK:
        try:
            return store.keyring.get_password(SECRET_SERVICE.format(id=plugin_id), name)
        except Exception as e:
            raise PluginError(f"keyring: {e}")
    return _read_json(_secrets_file(plugin_id), {}).get(name)


def set_secret(plugin_id, name, value):
    if value is None:
        return delete_secret(plugin_id, name)
    if store.KEYRING_OK:
        store.keyring.set_password(SECRET_SERVICE.format(id=plugin_id), name, str(value))
        return
    with _lock:
        data = _read_json(_secrets_file(plugin_id), {})
        data[name] = str(value)
        _write_json(_secrets_file(plugin_id), data)


def delete_secret(plugin_id, name):
    if store.KEYRING_OK:
        try:
            store.keyring.delete_password(SECRET_SERVICE.format(id=plugin_id), name)
        except Exception:
            pass
        return
    with _lock:
        data = _read_json(_secrets_file(plugin_id), {})
        if data.pop(name, None) is not None:
            _write_json(_secrets_file(plugin_id), data)


# ---------------------------------------------------------------------------------------------- databáze

def _key_clause(key) -> str:
    if key is None:
        return "''"  # nešifrovaný soubor
    if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
        raise PluginError("database key must be 32 bytes (or None for an unencrypted file)")
    import db
    return db._key_sql(bytes(key))


def _export(conn, dest: Path, key):
    clause = _key_clause(key)
    conn.execute(f"ATTACH DATABASE ? AS plugin_export KEY {clause}", (str(dest),))
    try:
        conn.execute("SELECT sqlcipher_export('plugin_export')")
    finally:
        conn.execute("DETACH DATABASE plugin_export")


def export_database(dest, key=None) -> bool:
    import db
    dest = Path(dest)
    _key_clause(key)  # ověřit dřív, než se něco otevře
    tmp = dest.with_name(dest.name + ".part")
    tmp.unlink(missing_ok=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if _app is not None:
        database = _app.database
        with database._lock:
            _export(database._conn, tmp, key)
    else:
        if not db.DB_FILE.exists():
            return False
        conn = db.sqlite3.connect(str(db.DB_FILE), isolation_level=None, timeout=10)
        try:
            if not db._is_plain(db.DB_FILE):
                import dbkey
                conn.execute(f"PRAGMA key = {db._key_sql(dbkey.get_key())}")
            _export(conn, tmp, key)
        finally:
            conn.close()
    os.replace(tmp, dest)
    return True


def stage_database(src, key, plugin_id):
    """Ověří databázi src a přešifruje ji klíčem tohoto počítače do složky pro výměnu."""
    import db
    import dbkey
    src = Path(src)
    if not src.is_file():
        raise PluginError(f"{src} does not exist")
    clause = _key_clause(key)
    STAGING.mkdir(parents=True, exist_ok=True)
    staged = STAGING / f"{DB_NAME}.{secrets.token_hex(6)}"
    conn = db.sqlite3.connect(str(src), isolation_level=None, timeout=10)
    try:
        if key is not None:
            conn.execute(f"PRAGMA key = {clause}")
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            check = conn.execute("PRAGMA quick_check").fetchone()[0]
        except db.sqlite3.DatabaseError as e:
            raise PluginError(f"cannot read the database (wrong key?): {e}")
        if not {"meta", "messages"} <= tables:
            raise PluginError("not a Norman Mail database")
        if check != "ok":
            raise PluginError(f"the database is damaged: {check}")
        conn.execute(f"ATTACH DATABASE ? AS plugin_import KEY {db._key_sql(dbkey.get_key())}", (str(staged),))
        try:
            conn.execute("SELECT sqlcipher_export('plugin_import')")
        finally:
            conn.execute("DETACH DATABASE plugin_import")
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    finally:
        conn.close()
    _add_staged(DB_NAME, staged, plugin_id)


# ---------------------------------------------------------------------------------------------- výměna souborů

def _check_relpath(relpath) -> str:
    rel = Path(str(relpath).replace("\\", "/"))
    if rel.is_absolute() or not rel.parts or any(p in ("", ".", "..") for p in rel.parts) or ":" in str(relpath):
        raise PluginError(f"invalid path {relpath!r} (must be relative to the data folder)")
    if rel.parts[0] in PROTECTED or rel.name.endswith(".lock"):
        raise PluginError(f"{relpath!r} cannot be replaced by a plugin"
                          + (" (use import_database)" if rel.parts[0].startswith(DB_NAME) else ""))
    return rel.as_posix()


def _add_staged(rel, staged: Path, plugin_id):
    with _lock:
        entries = [e for e in _read_json(STAGED_LIST, []) if isinstance(e, dict) and e.get("target") != rel]
        for e in _read_json(STAGED_LIST, []):  # starší příprava stejného souboru je zbytečná
            if isinstance(e, dict) and e.get("target") == rel:
                (STAGING / str(e.get("file"))).unlink(missing_ok=True)
        entries.append({"target": rel, "file": staged.name, "plugin": plugin_id, "time": time.time()})
        _write_json(STAGED_LIST, entries)
    log.info("Plugin %s připravil výměnu %s", plugin_id, rel)


def stage_file(relpath, src, plugin_id):
    rel = _check_relpath(relpath)
    STAGING.mkdir(parents=True, exist_ok=True)
    staged = STAGING / f"file.{secrets.token_hex(6)}"
    if isinstance(src, (bytes, bytearray)):
        staged.write_bytes(bytes(src))
    else:
        shutil.copyfile(src, staged)
    _add_staged(rel, staged, plugin_id)


def staged_changes() -> list:
    return [e for e in _read_json(STAGED_LIST, []) if isinstance(e, dict)]


def _backup(path: Path):
    """Dosavadní soubor → <název>.bak (předchozí záloha se přepíše). U databáze i soubory -wal / -shm."""
    names = [path] + ([path.with_name(path.name + s) for s in ("-wal", "-shm", "-journal")]
                      if path.name == DB_NAME else [])
    bak = path.with_name(path.name + ".bak")
    for old in [bak] + [bak.with_name(bak.name + s) for s in ("-wal", "-shm", "-journal")]:
        old.unlink(missing_ok=True)
    for p in names:
        if p.exists():
            os.replace(p, bak.with_name(bak.name + p.name[len(path.name):]))


def apply_staged():
    """Vymění připravené soubory. Volá se při spuštění dřív, než aplikace otevře databázi a účty."""
    entries = staged_changes()
    if not entries:
        return []
    applied = []
    for e in entries:
        src = STAGING / str(e.get("file"))
        try:
            rel = DB_NAME if e.get("target") == DB_NAME else _check_relpath(e.get("target"))
            if not src.is_file():
                continue
            target = DATA_DIR / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            _backup(target)
            os.replace(src, target)
            applied.append(rel)
            log.info("Vyměněno %s (plugin %s)", rel, e.get("plugin"))
        except Exception as ex:
            log.error("Výměnu %s nejde provést: %s", e.get("target"), ex)
            src.unlink(missing_ok=True)
    STAGED_LIST.unlink(missing_ok=True)
    return applied


# ---------------------------------------------------------------------------------------------- načtení

def discover() -> dict:
    """Projde složku plugins a vrátí {id: Plugin} (bez načtení kódu; vypnuté = stav disabled)."""
    found = {}
    try:
        folders = sorted(p for p in PLUGINS_DIR.iterdir() if p.is_dir() and not p.name.startswith((".", "_")))
    except OSError:
        folders = []
    for folder in folders:
        p = Plugin(folder)
        try:
            p.manifest = read_manifest(folder)
        except PluginError as e:
            p.state, p.error = "invalid", str(e)
        found[p.id] = p
    return found


class _SourceLoader(importlib.machinery.SourceFileLoader):
    """Kód pluginu vždy ze zdrojového souboru, který je v otisku: nečte ani nezapisuje __pycache__
    (podvržený .pyc se stejnou hlavičkou by Python jinak načetl místo schváleného zdroje)."""

    def get_code(self, fullname):
        return compile(self.get_data(self.path), self.path, "exec", dont_inherit=True)

    def set_data(self, *args, **kwargs):
        pass


class _PluginFinder:
    """Importy uvnitř pluginu (from . import helper): jen soubory .py a zkompilovaná rozšíření ze složky
    pluginu – nikdy samostatné .pyc ani __pycache__. Co tam není, skončí ModuleNotFoundError (jinak by modul
    hledal běžný import a ten .pyc bez zdroje načíst umí)."""

    def __init__(self, prefix, folder: Path):
        self.prefix, self.folder = prefix, folder

    def find_spec(self, fullname, path=None, target=None):
        if fullname != self.prefix and not fullname.startswith(self.prefix + "."):
            return None
        parts = fullname.split(".")[1:]
        base = self.folder.joinpath(*parts) if parts else self.folder
        if not parts:
            init, search = self.folder / ENTRY, [str(self.folder)]
        elif (base / "__init__.py").is_file():
            init, search = base / "__init__.py", [str(base)]
        elif base.with_name(base.name + ".py").is_file():
            init, search = base.with_name(base.name + ".py"), None
        else:
            for suffix in importlib.machinery.EXTENSION_SUFFIXES:  # .pyd / .so (jsou v otisku)
                ext = base.with_name(base.name + suffix)
                if ext.is_file():
                    return importlib.util.spec_from_file_location(
                        fullname, ext, loader=importlib.machinery.ExtensionFileLoader(fullname, str(ext)))
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return importlib.util.spec_from_file_location(fullname, init, loader=_SourceLoader(fullname, str(init)),
                                                      submodule_search_locations=search)


def _load_module(p: Plugin):
    """plugin.py jako balíček (relativní importy dalších souborů pluginu fungují), jen ze zdrojových souborů."""
    name = f"normanmail_plugin_{p.id.replace('-', '_')}"
    for mod in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
        del sys.modules[mod]  # opakované načtení (testy): nic ze starší verze pluginu
    sys.meta_path[:] = [f for f in sys.meta_path if not (isinstance(f, _PluginFinder) and f.prefix == name)]
    finder = _PluginFinder(name, p.folder)
    sys.meta_path.insert(0, finder)
    spec = finder.find_spec(name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        sys.meta_path.remove(finder)
        raise
    return module


def _mark_starting(plugin_id):
    try:
        if plugin_id:
            STARTING.write_text(plugin_id, "utf-8")
        else:
            STARTING.unlink(missing_ok=True)
    except OSError:
        pass


def _check_crash():
    """Aplikace minule skončila uprostřed setup / ready pluginu (pád, zaseknutí): plugin vypnout."""
    try:
        crashed = STARTING.read_text("utf-8").strip()
    except OSError:
        return
    _mark_starting(None)
    if ID_RE.match(crashed):
        log.error("Plugin %s minule nedokončil spuštění – vypínám ho", crashed)
        _update_state(crashed, enabled=False, note="crashed")


def startup(safe_mode=None):
    """Před otevřením databáze: najde pluginy, načte povolené, zavolá setup(ctx) a vymění připravené soubory."""
    global _safe_mode, _started, _plugins
    _safe_mode = safe_mode_requested() if safe_mode is None else safe_mode
    _started = True
    _check_crash()
    found = discover()
    state = load_state()
    dev = os.environ.get("NORMANMAIL_PLUGIN_DEV") == "1"  # vývoj pluginu: změněný kód se nemusí znovu povolovat
    with _lock:
        _plugins = found
    for p in found.values():
        st = state.get(p.id, {})
        p.start_entry = st
        if p.state == "invalid" or not st.get("enabled"):
            continue
        if _safe_mode:
            p.state = "safe_mode"
            continue
        if int(p.manifest.get("api", 1)) > API_VERSION or \
                _version_tuple(p.manifest.get("min_app_version", "0")) > _version_tuple(VERSION):
            p.state = "incompatible"
            continue
        if not dev and fingerprint(p.folder) != st.get("hash"):
            p.state = "changed"
            continue
        _start_plugin(p)
    if not _safe_mode:
        apply_staged()


def _start_plugin(p: Plugin):
    _mark_starting(p.id)
    try:
        p.module = _load_module(p)
        p.ctx = Context(p)
        setup = getattr(p.module, "setup", None)
        if not callable(setup):
            raise PluginError(f"{ENTRY} has no setup(ctx) function")
        if p.call_with_timeout("setup", setup, p.ctx):
            p.state, p.error = "loaded", None
        else:
            p.state = "error"
            p.stop()
    except Exception as e:
        p.state = "error"
        p.fail("load", e)
    finally:
        _mark_starting(None)


def loaded() -> list:
    with _lock:
        return [p for p in _plugins.values() if p.state == "loaded"]


def ready(app_module, quit_fn=None):
    """Jádro aplikace je načtené (databáze otevřená), synchronizace ještě neběží."""
    global _app, _quit
    _app, _quit = app_module, quit_fn
    for p in loaded():
        for fn in p.handlers.get("ready", []):
            _mark_starting(p.id)
            p.call_with_timeout("ready", fn, _Event(name="ready"))
            _mark_starting(None)


def wants(event) -> bool:
    """Má některý načtený plugin obsluhu události? (aby se údaje pro ni nepřipravovaly zbytečně)"""
    return any(p.handlers.get(event) for p in loaded())


def emit(event, **data):
    """Událost pro pluginy. Obsluhy běží ve vláknech pluginů – volající na ně nečeká."""
    for p in loaded():
        for fn in p.handlers.get(event, []):
            p.post(fn, _Event(name=event, **data))


def emit_to(plugin, event, **data):
    for fn in plugin.handlers.get(event, []):
        plugin.post(fn, _Event(name=event, **data))


def apply_filter(name, value, **data):
    """Filtr: hodnotu postupně upraví pluginy. Rejected se předá volajícímu, jiné chyby se jen zaznamenají."""
    for p in loaded():
        for fn in p.filters.get(name, []):
            result = p.call(name, fn, value, _Event(name=name, **data))
            if result is not None:
                value = result
    return value


def shutdown():
    """Po zavření okna: událost shutdown (s časovým limitem), zastavení časovačů a vláken pluginů."""
    for p in loaded():
        for t in p.timers:
            t.cancel()
        for fn in p.handlers.get("shutdown", []):
            p.call_with_timeout("shutdown", fn, _Event(name="shutdown", restart=_restart), timeout=SHUTDOWN_TIMEOUT)
        p.stop()


def request_restart():
    global _restart
    _restart = True
    if _quit is not None:
        threading.Timer(0.3, _quit).start()


def restart_requested() -> bool:
    return _restart


# ---------------------------------------------------------------------------------------------- Nastavení → Pluginy

def _localized_fields(p: Plugin, lang):
    out = []
    for f in p.fields():
        item = {"key": f["key"], "type": f["type"], "label": localize(f.get("label", f["key"]), lang),
                "help": localize(f.get("help"), lang)}
        for k in ("min", "max", "step", "placeholder"):
            if k in f:
                item[k] = localize(f[k], lang) if k == "placeholder" else f[k]
        if f["type"] == "select":
            item["options"] = [{"value": o["value"], "label": localize(o.get("label", o["value"]), lang)}
                               for o in f["options"]]
        out.append(item)
    return out


def _status(pid, run, fresh, st) -> str:
    """Stav pluginu pro Nastavení (viz docs/plugins.md, „Stavy pluginu“)."""
    enabled = bool(st.get("enabled"))
    if fresh is None:
        return "removed"
    if fresh.state == "invalid":
        return "invalid"
    if run is None or run.state in ("disabled", "invalid"):
        return "pending" if enabled else "disabled"  # přidaný / povolený až po spuštění
    start = run.start_entry
    if (enabled, st.get("hash")) != (bool(start.get("enabled")), start.get("hash")):
        if enabled:
            return "safe_mode" if _safe_mode else "pending"
        return "pending_disable" if run.state == "loaded" else "disabled"
    return run.state


def info(lang=None) -> dict:
    """Stav pro rozhraní: nalezené pluginy (i nově přidané od spuštění) a jejich nastavení."""
    state = load_state()
    with _lock:
        running = dict(_plugins)
    current = discover()
    items = []
    for pid in sorted(set(running) | set(current)):
        run, fresh = running.get(pid), current.get(pid)
        p = fresh or run
        st = state.get(pid, {})
        status = _status(pid, run, fresh, st)
        m = p.manifest
        fields = _localized_fields(p, lang) if m else []
        has_secret = {}
        for f in fields:
            if f["type"] == "password":
                try:
                    has_secret[f["key"]] = bool(get_secret(pid, "setting:" + f["key"]))
                except PluginError:
                    has_secret[f["key"]] = False
        live = run if run is not None and run.state == "loaded" else None
        error = fresh.error if fresh is not None and fresh.state == "invalid" else (run.error if run else None)
        items.append({
            "id": pid, "name": localize(m.get("name", pid), lang) or pid, "version": str(m.get("version", "")),
            "author": localize(m.get("author"), lang), "description": localize(m.get("description"), lang),
            "homepage": str(m.get("homepage", "")), "enabled": bool(st.get("enabled")), "state": status,
            "note": st.get("note"), "error": error,
            "status": ({"text": live.status[0], "level": live.status[1]} if live and live.status else None),
            "fields": fields, "values": p.values() if m else {}, "secrets": has_secret,
            "actions": [{"id": a["id"], "label": localize(a.get("label", a["id"]), lang)}
                        for a in live.manifest.get("actions", []) if a["id"] in live.actions] if live else [],
        })
    staged = [e.get("target") for e in staged_changes()]
    return {"plugins": items, "safe_mode": _safe_mode, "folder": str(PLUGINS_DIR), "api_version": API_VERSION,
            "staged": staged,
            "restart_needed": bool(staged and not _safe_mode)
            or any(i["state"] in ("pending", "pending_disable") for i in items)}


def set_enabled(plugin_id, enabled: bool):
    """Povolení / zákaz pluginu (projeví se po restartu). Při povolení se uloží otisk jeho souborů."""
    folder = PLUGINS_DIR / plugin_id
    if not ID_RE.match(plugin_id or "") or not folder.is_dir():
        raise PluginError("not found")
    if enabled:
        read_manifest(folder)
        _update_state(plugin_id, enabled=True, hash=fingerprint(folder), note=None)
    else:
        _update_state(plugin_id, enabled=False, note=None)


def save_settings(plugin_id, values: dict):
    """Uloží nastavení z formuláře v Nastavení. Prázdné heslo = beze změny."""
    folder = PLUGINS_DIR / plugin_id
    if not ID_RE.match(plugin_id or "") or not folder.is_dir():
        raise PluginError("not found")
    with _lock:
        p = _plugins.get(plugin_id)
    if p is None or not p.manifest:
        p = Plugin(folder)
        p.manifest = read_manifest(folder)
    fields = {f["key"]: f for f in p.fields()}
    clean, secret = {}, {}
    for k, v in (values or {}).items():
        f = fields.get(k)
        if f is None:
            continue
        if f["type"] == "password":
            if v:
                secret[k] = str(v)
        else:
            clean[k] = _coerce(f, v)
    for k, v in secret.items():
        set_secret(plugin_id, "setting:" + k, v)
    with _lock:
        settings = dict(load_state().get(plugin_id, {}).get("settings", {}), **clean)
        _update_state(plugin_id, settings=settings)
    if p.state == "loaded":
        emit_to(p, "config_changed", values=p.values(), changed=sorted(set(clean) | set(secret)))
    return p.values()


def run_action(plugin_id, action_id):
    """Tlačítko pluginu: obsluha běží na pozadí, vrácený text (nebo chyba) se ukáže jako hlášení."""
    with _lock:
        p = _plugins.get(plugin_id)
    if p is None or p.state != "loaded" or action_id not in p.actions:
        raise PluginError("not available")
    fn = p.actions[action_id]

    def run():
        try:
            result = fn()
        except Exception as e:
            p.fail(f"action {action_id}", e)
            if p.ctx:
                p.ctx.notify(f"{localize(p.manifest.get('name'))}: {e}", error=True)
            return
        if result and p.ctx:
            p.ctx.notify(str(result))

    p.post(run)
