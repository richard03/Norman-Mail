"""Deklarativní pluginy Norman Mailu. Jediným vstupem pluginu je manifest JSON."""
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from store import DATA_DIR, KEYRING_OK, keyring
from version import VERSION

API_VERSION = 2
PLUGINS_DIR = DATA_DIR / "plugins"
STATE_FILE = DATA_DIR / "plugins.json"
MANIFEST = "plugin.json"
MAX_MANIFEST = 64 * 1024
MAX_TEXT = 256
ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
HEADER_RE = re.compile(r"X-[A-Za-z0-9-]{1,60}", re.IGNORECASE | re.ASCII)
DATA_GROUPS = ("accounts", "settings", "user_folders", "folder_rules", "category_rules", "spam_rules",
               "todos", "resolved", "marks", "snoozes", "bayes")
MAX_PLUGIN_TRANSFER = 32 * 1024 * 1024
MAX_PLUGIN_RESPONSE = 32 * 1024 * 1024
MAX_PLUGIN_REQUEST = 32 * 1024 * 1024

# Událost -> (oprávnění k odběru, povolená pole a případná další oprávnění k jejich čtení).
EVENTS = {
    "ready": (None, {}),
    "shutdown": (None, {}),
    "accounts_changed": ("accounts.changes", {"action": None, "account_id": None}),
    "settings_changed": ("settings.changes", {"key": None}),
    "api_call": ("app.activity", {"method": None, "path": None, "status": None}),
    "sync_cycle": ("sync.activity", {"full": None}),
    "user_data_changed": ("user_data.changes", {}),
    "messages_stored": ("mail.metadata", {
        "account_id": None, "folder": None, "subject": None, "sender": None,
    }),
    "before_send": (None, {
        "subject": "mail.outgoing.read", "to": "mail.outgoing.read", "cc": "mail.outgoing.read",
        "bcc": "mail.outgoing.read", "account_email": "mail.outgoing.read",
    }),
}
ACTIONS = {
    "status": "ui.status", "notify": "ui.notifications",
    "set_header": "mail.outgoing.headers", "reject": "mail.outgoing.block",
}
PERMISSIONS = frozenset(
    {scope for scope, _ in EVENTS.values() if scope}
    | {scope for _, fields in EVENTS.values() for scope in fields.values() if scope}
    | set(ACTIONS.values()) | {"plugin.settings", "network.https", "plugin.secrets"}
    | {f"user_data.{direction}.{section}" for direction in ("export", "import") for section in DATA_GROUPS}
)

_lock = threading.RLock()
_active = {}
_started = False
_safe_mode = False
_app = None


class PluginError(Exception):
    """Neplatný manifest nebo nepovolená operace."""


class Rejected(Exception):
    """Schválené pravidlo zablokovalo odeslání."""


class HostCapabilities:
    """Omezené hostitelské operace pro případné nativní pluginové workflow aplikace."""

    def __init__(self, plugin_id, approval):
        self.plugin_id, self.approval = plugin_id, approval

    def _plugin(self, permission=None):
        with _lock:
            plugin = _active.get(self.plugin_id)
            _require(plugin is not None and plugin.digest == self.approval, "plugin is not active or approval changed")
            if permission is not None:
                _require(permission in plugin.scopes, f"operation requires {permission}")
            return plugin

    @staticmethod
    def _sections(plugin, direction, sections):
        _require(isinstance(sections, (list, tuple, set, frozenset)) and bool(sections)
                 and all(isinstance(s, str) and s in DATA_GROUPS for s in sections), "invalid user data groups")
        selected = tuple(dict.fromkeys(sections))
        for section in selected:
            _require(f"user_data.{direction}.{section}" in plugin.scopes,
                     f"operation requires user_data.{direction}.{section}")
        return selected

    def export_user_data(self, key, sections):
        """Returns one encrypted transfer package containing only the approved user data groups."""
        plugin = self._plugin()
        selected = self._sections(plugin, "export", sections)
        app = _app
        _require(app is not None, "application is not ready")
        folder = DATA_DIR / "plugin-data" / self.plugin_id
        folder.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="export-", suffix=".nmsync", dir=folder)
        os.close(fd)
        path = Path(name)
        try:
            app.database.usersync.export(path, key, app.store.list_public(), app_version=VERSION, sections=selected)
            data = path.read_bytes()
            _require(len(data) <= MAX_PLUGIN_TRANSFER, "user data package is too large")
            return data
        finally:
            path.unlink(missing_ok=True)

    def import_user_data(self, package, key, sections):
        """Merges approved groups from an encrypted package using the application's normal conflict rules."""
        plugin = self._plugin()
        selected = self._sections(plugin, "import", sections)
        _require(isinstance(package, bytes) and 0 < len(package) <= MAX_PLUGIN_TRANSFER, "invalid user data package")
        app = _app
        _require(app is not None, "application is not ready")
        folder = DATA_DIR / "plugin-data" / self.plugin_id
        folder.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="import-", suffix=".nmsync", dir=folder)
        path = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(package)
            return app.database.usersync.import_(path, key, app, sections=selected)
        finally:
            path.unlink(missing_ok=True)

    def request(self, method, url, *, headers=None, body=None, timeout=30):
        """Makes a bounded HTTPS request to an exact manifest-approved origin; redirects are refused."""
        plugin = self._plugin("network.https")
        _require(isinstance(method, str) and method.upper() in ("GET", "POST"), "only GET and POST are supported")
        parts = urllib.parse.urlsplit(url) if isinstance(url, str) else None
        _require(parts is not None and parts.scheme == "https" and parts.hostname and not parts.username
                 and not parts.password, "HTTPS URL required")
        try:
            origin = f"https://{parts.hostname.encode('idna').decode('ascii').lower()}"
            if parts.port and parts.port != 443:
                origin += f":{parts.port}"
        except (UnicodeError, ValueError):
            raise PluginError("invalid request URL")
        _require(origin in plugin.network_origins, "server origin is not approved")
        _require(not (parts.fragment), "URL fragments are not sent")
        headers = {} if headers is None else headers
        _require(isinstance(headers, dict) and len(headers) <= 32, "invalid request headers")
        safe_headers = {}
        for name, value in headers.items():
            _require(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9-]{1,64}", name)
                     and isinstance(value, str) and len(value) <= 4096
                     and not any(ord(c) < 32 or ord(c) == 127 for c in value), "invalid request header")
            _require(name.lower() not in {"host", "connection", "content-length", "transfer-encoding"},
                     "managed request header")
            safe_headers[name] = value
        _require(body is None or isinstance(body, bytes), "request body must be bytes")
        _require(body is None or len(body) <= MAX_PLUGIN_REQUEST, "request body is too large")
        _require(type(timeout) in (int, float) and 1 <= timeout <= 60, "invalid request timeout")
        request = urllib.request.Request(url, data=body, headers=safe_headers, method=method.upper())

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, response_headers, newurl):
                return None

        opener = urllib.request.build_opener(NoRedirect())
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            if 300 <= error.code < 400:
                error.close()
                raise PluginError("redirects are not allowed")
            response = error
        with response:
            result = response.read(MAX_PLUGIN_RESPONSE + 1)
            _require(len(result) <= MAX_PLUGIN_RESPONSE, "server response is too large")
            return {"status": response.status, "headers": dict(response.headers.items()), "body": result}

    def set_secret(self, name, value):
        self._plugin("plugin.secrets")
        _require(KEYRING_OK and keyring is not None, "system credential storage is unavailable")
        _require(isinstance(name, str) and re.fullmatch(r"[a-z0-9_-]{1,40}", name), "invalid secret name")
        _require(isinstance(value, str) and len(value) <= 8192, "invalid secret value")
        keyring.set_password("NormanMail.Plugin." + self.plugin_id, name, value)

    def get_secret(self, name):
        self._plugin("plugin.secrets")
        _require(KEYRING_OK and keyring is not None, "system credential storage is unavailable")
        _require(isinstance(name, str) and re.fullmatch(r"[a-z0-9_-]{1,40}", name), "invalid secret name")
        return keyring.get_password("NormanMail.Plugin." + self.plugin_id, name)

    def delete_secret(self, name):
        self._plugin("plugin.secrets")
        _require(KEYRING_OK and keyring is not None, "system credential storage is unavailable")
        _require(isinstance(name, str) and re.fullmatch(r"[a-z0-9_-]{1,40}", name), "invalid secret name")
        try:
            keyring.delete_password("NormanMail.Plugin." + self.plugin_id, name)
        except keyring.errors.PasswordDeleteError:
            pass


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PluginError(f"duplicate key: {key}")
        result[key] = value
    return result


def _invalid_constant(value):
    raise PluginError(f"invalid JSON value: {value}")


def _require(test, message):
    if not test:
        raise PluginError(message)


def _text(value, label, *, empty=False):
    _require(isinstance(value, str) and (empty or bool(value.strip())) and len(value) <= MAX_TEXT
             and not any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF for c in value),
             f"invalid {label}")


def _local_text(value, label):
    if isinstance(value, dict):
        _require(bool(value), f"invalid {label}")
        for text in value.values():
            _text(text, label)
    else:
        _text(value, label)


def _localize(value, lang):
    if isinstance(value, dict):
        return value.get(lang) or value.get("en") or next(iter(value.values()), "")
    return value or ""


def _version_tuple(value):
    parts = tuple(int(part) for part in value.split("."))
    return parts + (0,) * (4 - len(parts))


def _validate_rule(rule, scopes, options):
    _require(isinstance(rule, dict) and {"event", "actions"} <= rule.keys() <= {"event", "when", "actions"},
             "invalid rule")
    event = rule["event"]
    _require(isinstance(event, str) and event in EVENTS, "unknown event")
    event_scope, fields = EVENTS[event]
    _require(event_scope is None or event_scope in scopes, f"{event} requires {event_scope}")
    if event == "before_send":
        _require(bool(scopes & {"mail.outgoing.read", "mail.outgoing.headers", "mail.outgoing.block"}),
                 "before_send requires an outgoing mail permission")
    conditions = rule.get("when", [])
    _require(isinstance(conditions, list) and len(conditions) <= 8, "invalid conditions")
    for condition in conditions:
        _require(isinstance(condition, dict) and set(condition) == {"field", "op", "value"}, "invalid condition")
        field, op, value = (condition[k] for k in ("field", "op", "value"))
        _require(isinstance(field, str) and field in fields, f"invalid field for {event}")
        _require(fields[field] is None or fields[field] in scopes, f"{field} requires {fields[field]}")
        _require(op in ("equals", "contains"), "unknown condition operator")
        if isinstance(value, dict):
            _require(set(value) == {"setting"} and isinstance(value["setting"], str)
                     and value["setting"] in options, "unknown plugin setting")
        elif op == "contains" or isinstance(value, str):
            _text(value, "condition value", empty=(op == "equals"))
        else:
            _require(type(value) in (bool, int), "invalid condition value")
    actions = rule["actions"]
    _require(isinstance(actions, list) and 1 <= len(actions) <= 8, "invalid actions")
    for action in actions:
        _require(isinstance(action, dict), "invalid action")
        name = action.get("op")
        _require(isinstance(name, str) and name in ACTIONS, "unknown action")
        _require(ACTIONS[name] in scopes, f"{name} requires {ACTIONS[name]}")
        if name in ("set_header", "reject"):
            _require(event == "before_send", f"{name} requires before_send")
        if name == "set_header":
            _require(set(action) == {"op", "name", "value"}, "invalid header action")
            header = action["name"]
            _require(isinstance(header, str) and HEADER_RE.fullmatch(header), "only X- headers are supported")
            _text(action["value"], "header value")
        else:
            _require(set(action) == {"op", "text"}, "invalid text action")
            _text(action["text"], "action text")


class Plugin:
    def __init__(self, folder):
        self.id = folder.name
        self.manifest = {}
        self.digest = None
        self.state = "disabled"
        self.error = None
        self.status = None
        self.scopes = frozenset()
        self.options = {}
        self.settings = {}
        self.network_origins = frozenset()
        self.rules = {}
        try:
            self._read(folder)
        except (OSError, ValueError, RecursionError, PluginError) as e:
            self.state, self.error = "invalid", str(e)

    def _read(self, folder):
        path = folder / MANIFEST
        _require(not (folder.is_symlink() or path.is_symlink()) and path.is_file(), f"invalid {MANIFEST}")
        with path.open("rb") as stream:
            raw = stream.read(MAX_MANIFEST + 1)
        _require(len(raw) <= MAX_MANIFEST, f"{MANIFEST} is too large")
        m = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_object, parse_constant=_invalid_constant)
        _require(isinstance(m, dict) and m.get("id") == self.id, "id must equal the folder name")
        _local_text(m.get("name"), "name")
        for key in ("author", "description"):
            if key in m:
                _local_text(m[key], key)
        _text(m.get("version"), "version")
        self.manifest = m
        if m.get("format") != "normanmail-rules":
            self.state = "legacy" if "format" not in m else "incompatible"
            return
        _require(type(m.get("api")) is int and m["api"] > 0, "api must be a positive integer")
        minimum = m.get("min_app_version", "0")
        _require(isinstance(minimum, str) and re.fullmatch(r"[0-9]{1,6}(\.[0-9]{1,6}){0,3}", minimum),
                 "invalid min_app_version")
        version = re.match(r"[0-9]+(?:\.[0-9]+)*", VERSION)
        if m["api"] != API_VERSION or (version and _version_tuple(minimum) > _version_tuple(version[0])):
            self.state = "incompatible"
            return
        permissions = m.get("permissions", [])
        _require(isinstance(permissions, list) and len(permissions) <= len(PERMISSIONS)
                 and all(isinstance(s, str) and s in PERMISSIONS for s in permissions)
                 and len(set(permissions)) == len(permissions), "unknown or duplicate permission")
        scopes = frozenset(permissions)
        origins = m.get("network_origins", [])
        _require(isinstance(origins, list) and len(origins) <= 16
                 and all(isinstance(x, str) for x in origins) and len(set(origins)) == len(origins),
                 "invalid network_origins")
        normalized_origins = set()
        for origin in origins:
            parts = urllib.parse.urlsplit(origin)
            _require(parts.scheme == "https" and parts.hostname and not parts.username and not parts.password
                     and not parts.path and not parts.query and not parts.fragment,
                     "network origins must be HTTPS origins without a path")
            try:
                normalized = f"https://{parts.hostname.encode('idna').decode('ascii').lower()}"
                if parts.port and parts.port != 443:
                    normalized += f":{parts.port}"
            except (UnicodeError, ValueError):
                raise PluginError("invalid network origin")
            _require(origin.lower().rstrip("/") == normalized, "network origin must be canonical")
            normalized_origins.add(normalized)
        _require(not normalized_origins or "network.https" in scopes, "network_origins require network.https")
        options = m.get("settings", {})
        _require(isinstance(options, dict) and len(options) <= 16, "invalid plugin settings")
        _require(not options or "plugin.settings" in scopes, "settings require plugin.settings")
        for key, field in options.items():
            _require(ID_RE.fullmatch(key) and isinstance(field, dict) and set(field) == {"label", "default"},
                     "invalid plugin setting")
            _local_text(field["label"], "setting label")
            _text(field["default"], "setting default", empty=True)
        rules = m.get("rules", [])
        _require(isinstance(rules, list) and len(rules) <= 64, "invalid rules")
        for rule in rules:
            _validate_rule(rule, scopes, options)
        self.scopes, self.options, self.network_origins = scopes, options, frozenset(normalized_origins)
        for rule in rules:
            self.rules.setdefault(rule["event"], []).append(rule)
        # Schvalují se stejné bajty, ze kterých vznikla pravidla. Jiné soubory se nevyhodnocují.
        self.digest = hashlib.sha256(raw).hexdigest()


def _discover():
    try:
        folders = sorted(PLUGINS_DIR.iterdir())
    except OSError:
        return {}
    return {folder.name: Plugin(folder) for folder in folders
            if ID_RE.fullmatch(folder.name) and (folder.is_symlink() or folder.is_dir())}


def _state():
    try:
        data = json.loads(STATE_FILE.read_text("utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("plugins"), dict) else {"plugins": {}}
    except (OSError, ValueError, RecursionError):
        return {"plugins": {}}


def _entry(state, plugin_id):
    entry = state["plugins"].get(plugin_id)
    return entry if isinstance(entry, dict) else {}


def _save(state, plugin_id, **changes):
    state["plugins"][plugin_id] = dict(_entry(state, plugin_id), **changes)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, STATE_FILE)


def _settings(plugin, state):
    values = _entry(state, plugin.id).get("rule_settings")
    values = values if isinstance(values, dict) else {}
    return {key: values[key] if isinstance(values.get(key), str) else field["default"]
            for key, field in plugin.options.items()}


def _matches(conditions, data, settings):
    for condition in conditions:
        actual = data.get(condition["field"])
        value = condition["value"]
        if isinstance(value, dict):
            value = settings[value["setting"]]
        if condition["op"] == "contains":
            if not (value and isinstance(actual, (str, list, tuple)) and value in actual):
                return False
        elif type(actual) is not type(value) or actual != value:
            return False
    return True


def _run(plugin, event, data, message=None):
    if event not in plugin.rules:
        return
    scope, fields = EVENTS[event]
    if scope and scope not in plugin.scopes:
        return
    visible = {key: data[key] for key, permission in fields.items()
               if key in data and (permission is None or permission in plugin.scopes)}
    for rule in plugin.rules[event]:
        if not _matches(rule.get("when", []), visible, plugin.settings):
            continue
        for action in rule["actions"]:
            name = action["op"]
            if ACTIONS[name] not in plugin.scopes:
                continue
            if name == "status":
                plugin.status = action["text"]
            elif name == "notify" and _app is not None:
                _app.syncer.notice(action["text"], level="info")
            elif name == "set_header" and message is not None:
                # Doplní metadatovou hlavičku pluginu. Obálka i standardní MIME hlavičky jsou mimo dosah.
                header = f"X-NormanMail-{plugin.id}.{action['name'][2:]}"
                if header in message:
                    message.replace_header(header, action["value"])
                else:
                    message[header] = action["value"]
            elif name == "reject" and message is not None:
                raise Rejected(action["text"])


def startup(safe_mode=None):
    global _safe_mode, _started, _app
    with _lock:
        _active.clear()
        _app = None
        _safe_mode = (("--safe-mode" in sys.argv[1:] or os.environ.get("NORMANMAIL_SAFE_MODE") == "1")
                      if safe_mode is None else safe_mode)
        _started = True


def ready(app_module):
    global _app
    with _lock:
        if not _started:
            return
        _app = app_module
        if _safe_mode:
            return
        state = _state()
        for plugin in _discover().values():
            entry = _entry(state, plugin.id)
            if plugin.digest and entry.get("enabled") is True and entry.get("hash") == plugin.digest:
                _activate(plugin, state)


def _activate(plugin, state):
    plugin.settings = _settings(plugin, state)
    _run(plugin, "ready", {})
    _active[plugin.id] = plugin


def shutdown():
    global _started, _app
    with _lock:
        for plugin in _active.values():
            _run(plugin, "shutdown", {})
        _active.clear()
        _started = False
        _app = None


def wants(event):
    with _lock:
        return any(event in plugin.rules for plugin in _active.values())


def emit(event, **data):
    with _lock:
        for plugin in _active.values():
            if event == "messages_stored" and event in plugin.rules:
                for record in data["messages"]:
                    senders = record.get("from") or []
                    _run(plugin, event, {"account_id": data["account_id"], "folder": data["folder"],
                                         "subject": record.get("subject"),
                                         "sender": senders[0]["addr"] if senders else ""})
            elif event == "settings_changed" and event in plugin.rules:
                for key in data["keys"]:
                    _run(plugin, event, {"key": key})
            else:
                _run(plugin, event, data)


def apply_filter(name, message, **data):
    with _lock:
        if name == "before_send":
            data = {**data, "subject": str(message.get("Subject", ""))}
        for pid in sorted(_active):
            _run(_active[pid], name, data, message)
        return message


def info(lang=None):
    found = _discover()
    with _lock:
        state = _state()
        items = []
        for pid in sorted(found.keys() | _active.keys()):
            p = found.get(pid)
            live = _active.get(pid)
            entry = _entry(state, pid)
            enabled = entry.get("enabled") is True
            if not p:
                status = "removed"
                m = live.manifest
            else:
                m, status = p.manifest, p.state
                if p.digest and enabled:
                    if entry.get("hash") != p.digest:
                        status = "changed"
                    elif _safe_mode:
                        status = "safe_mode"
                    elif live:
                        status = "loaded"
                    else:
                        status = "disabled"
            homepage = m.get("homepage")
            items.append({
                "id": pid, "name": _localize(m.get("name"), lang) or pid, "version": m.get("version", ""),
                "author": _localize(m.get("author"), lang), "description": _localize(m.get("description"), lang),
                "homepage": homepage if isinstance(homepage, str) and homepage.startswith(("https://", "http://")) else "",
                "enabled": enabled and bool(p and p.digest), "running": live is not None, "state": status,
                "error": p.error if p else None, "status": live.status if live else None,
                "permissions": sorted(p.scopes) if p else [], "approval": p.digest if p else None,
                "previous_permissions": (
                    sorted(live.scopes) if live and (p is None or live.digest != p.digest) else None
                ),
                "settings": [{"id": key, "label": _localize(p.options[key]["label"], lang), "value": val}
                             for key, val in _settings(p, state).items()] if p and live and p.digest == live.digest else [],
            })
        return {"plugins": items, "folder": str(PLUGINS_DIR), "safe_mode": _safe_mode, "api_version": API_VERSION}


def statuses():
    with _lock:
        return {pid: plugin.status for pid, plugin in _active.items() if plugin.status}


def host_capabilities(plugin_id, approval):
    """Returns a permission-checking host capability for an active, approved manifest."""
    with _lock:
        plugin = _active.get(plugin_id)
        _require(plugin is not None and plugin.digest == approval, "plugin is not active or approval changed")
    return HostCapabilities(plugin_id, approval)


def set_enabled(plugin_id, enabled, approval=None):
    _require(ID_RE.fullmatch(plugin_id), "not found")
    with _lock:
        folder = PLUGINS_DIR / plugin_id
        _require(folder.is_dir() or plugin_id in _active, "not found")
        state = _state()
        if not enabled:
            _save(state, plugin_id, enabled=False)
            _active.pop(plugin_id, None)
            return
        p = Plugin(folder)
        _require(p.digest is not None, p.error or "plugin format is not supported")
        _require(approval == p.digest, "plugin has changed; review its permissions again")
        _save(state, plugin_id, enabled=True, hash=p.digest, note=None)
        if _started and _app is not None and not _safe_mode:
            live = _active.get(plugin_id)
            if live is None or live.digest != p.digest:
                _activate(p, state)


def update_settings(plugin_id, approval, values):
    with _lock:
        plugin = _active.get(plugin_id)
        _require(plugin is not None and "plugin.settings" in plugin.scopes, "not available")
        _require(plugin.digest == approval, "plugin has changed; reopen its settings")
        _require(isinstance(values, dict) and values.keys() <= plugin.options.keys(), "unknown plugin setting")
        state = _state()
        settings = _settings(plugin, state)
        for key, val in values.items():
            _text(val, "setting value", empty=True)
            settings[key] = val
        _save(state, plugin_id, rule_settings=settings)
        plugin.settings = settings
