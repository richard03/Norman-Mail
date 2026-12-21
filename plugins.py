"""Norman Mail WebAssembly plugin host."""
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

import wasm_runtime
from store import DATA_DIR, KEYRING_OK, keyring
from version import VERSION

API_VERSION = 4
PLUGINS_DIR = DATA_DIR / "plugins"
STATE_FILE = DATA_DIR / "plugins.json"
MANIFEST = "plugin.json"
MAX_MANIFEST = 64 * 1024
MAX_TEXT = 256
MAX_MULTILINE = 4096
MAX_UI_FILE = 64 * 1024
CHOICE_FIELDS = {"select", "radio"}
CHECK_FIELDS = {"checkbox", "switch"}
ACTION_FIELDS = CHOICE_FIELDS | CHECK_FIELDS | {"text", "password", "number", "textarea", "file"}
ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
HEADER_RE = re.compile(r"X-[A-Za-z0-9-]{1,60}", re.IGNORECASE | re.ASCII)
SECTION_GROUP = {
    "accounts": "accounts", "settings": "settings",
    "user_folders": "rules", "folder_rules": "rules", "category_rules": "rules",
    "spam_rules": "rules", "bayes": "rules",
    "todos": "messages", "resolved": "messages", "marks": "messages", "snoozes": "messages",
}
MAX_PLUGIN_TRANSFER = 64 * 1024 * 1024
MAX_PLUGIN_STATE = 1024 * 1024


# Událost -> (oprávnění k odběru, povolená pole a případná další oprávnění k jejich čtení).
EVENTS = {
    "ready": (None, {}),
    "timer": ("timer", {}),
    "action": (None, {"id": None, "values": None}),
    "plugin_settings_changed": (None, {}),
    "network_origin_changed": ("server.sync", {"origin": None, "allowed": None}),
    "shutdown": (None, {}),
    "accounts_changed": (None, {"action": None, "account_id": None}),
    "settings_changed": (None, {"key": None}),
    "api_call": (None, {"method": None, "path": None, "status": None}),
    "sync_cycle": (None, {"full": None}),
    "user_data_changed": (None, {}),
    "messages_stored": ("messages.access", {
        "account_id": None, "folder": None, "subject": None, "sender": None,
    }),
    "before_send": (None, {
        "subject": "messages.access", "to": "messages.access", "cc": "messages.access",
        "bcc": "messages.access", "account_email": "messages.access",
    }),
}
ACTIONS = {
    "status": None, "notify": "ui.notifications",
    "set_header": "messages.modify",
}
PERMISSIONS = {
    "ui.notifications", "server.sync", "plugin.secrets", "timer", "messages.access",
} | {f"{group}.{action}" for group in SECTION_GROUP.values() for action in ("export", "modify")}

_lock = threading.RLock()
_import_lock = threading.Lock()
_scrypt_lock = threading.Lock()
_active = {}
_started = False
_closing = False
_shutdown_worker = None
_safe_mode = False
_app = None
log = logging.getLogger("mailer.plugins")


class PluginError(Exception):
    """Neplatný manifest nebo nepovolená operace."""


class HostCapabilities:
    """Operations bound to one approved activation."""

    def __init__(self, plugin):
        self.plugin_id = plugin.id
        self._activation = plugin

    def _plugin(self, permission=None):
        with _lock:
            _require(not _closing or threading.current_thread() is _shutdown_worker,
                     "application is shutting down")
            plugin = _active.get(self.plugin_id)
            _require(plugin is self._activation, "plugin is not active or approval changed")
            if permission is not None:
                _require(permission in plugin.scopes, f"operation requires {permission}")
            return plugin

    @staticmethod
    def _sections(plugin, direction, sections):
        _require(isinstance(sections, (list, tuple, set, frozenset)) and bool(sections)
                 and all(isinstance(s, str) and s in SECTION_GROUP for s in sections), "invalid user data groups")
        selected = tuple(dict.fromkeys(sections))
        action = {"import": "modify", "export": "export"}[direction]
        for section in selected:
            _require(f"{SECTION_GROUP[section]}.{action}" in plugin.scopes,
                     f"operation requires {SECTION_GROUP[section]}.{action}")
        return selected

    def export_user_data(self, key, sections, since=None):
        """Returns an encrypted package and cursor for approved groups, optionally incrementally."""
        plugin = self._plugin()
        selected = self._sections(plugin, "export", sections)
        app = _app
        _require(app is not None, "application is not ready")
        folder = DATA_DIR / "plugin-data" / self.plugin_id
        _require(not folder.is_symlink() and not folder.parent.is_symlink(), "unsafe plugin folder")
        folder.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="export-", suffix=".nmsync", dir=folder)
        os.close(fd)
        path = Path(name)
        try:
            cursor = app.database.usersync.export(path, key, app.store.list_public(), since=since,
                                                  app_version=VERSION, sections=selected)
            with path.open("rb") as stream:
                data = stream.read(MAX_PLUGIN_TRANSFER + 1)
            _require(len(data) <= MAX_PLUGIN_TRANSFER, "user data package is too large")
            return {"package": data, "cursor": cursor}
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
        _require(not folder.is_symlink() and not folder.parent.is_symlink(), "unsafe plugin folder")
        folder.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="import-", suffix=".nmsync", dir=folder)
        path = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(package)
            with _import_lock:
                self._plugin()
                return app.import_user_data(path, key, sections=selected)
        finally:
            path.unlink(missing_ok=True)

    def request_network_origin(self, url):
        """Queues an origin for user approval. Returns True if already approved."""
        origin = _normalize_origin(url)
        with _lock:
            plugin = self._plugin("server.sync")
            if origin in _approved_origins(plugin, _state()):
                return True
            _require(origin in plugin.pending_origins or len(plugin.pending_origins) < 16,
                     "too many pending server approvals")
            plugin.pending_origins.add(origin)
            return False

    def _check_origin(self, origin):
        with _lock:
            plugin = self._plugin("server.sync")
            _require(origin in _approved_origins(plugin, _state()), "server origin is not approved")

    def request(self, method, url, *, headers=None, body=None, timeout=30, max_response_bytes=MAX_PLUGIN_TRANSFER):
        """Makes a bounded HTTPS request to an exact manifest-approved origin; redirects are refused."""
        self._plugin("server.sync")
        _require(isinstance(method, str) and method.upper() in ("GET", "POST"), "only GET and POST are supported")
        try:
            parts = urllib.parse.urlsplit(url) if isinstance(url, str) else None
        except ValueError:
            raise PluginError("invalid request URL")
        _require(parts is not None, "invalid request URL")
        origin = _normalize_origin(url)
        self._check_origin(origin)
        _require(not parts.fragment, "URL fragments are not sent")
        headers = {} if headers is None else headers
        _require(isinstance(headers, dict) and len(headers) <= 32, "invalid request headers")
        safe_headers = {}
        for name, value in headers.items():
            _require(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9-]{1,64}", name)
                     and isinstance(value, str) and len(value) <= 4096
                     and not any(ord(c) < 32 or ord(c) == 127 for c in value), "invalid request header")
            _require(name.lower() not in {"host", "connection", "content-length", "transfer-encoding",
                                          "proxy-authorization", "proxy-connection", "upgrade", "trailer"},
                     "managed request header")
            safe_headers[name] = value
        _require(body is None or isinstance(body, bytes), "request body must be bytes")
        _require(body is None or len(body) <= MAX_PLUGIN_TRANSFER, "request body is too large")
        _require(type(timeout) in (int, float) and 1 <= timeout <= 60, "invalid request timeout")
        _require(type(max_response_bytes) is int and 0 <= max_response_bytes <= MAX_PLUGIN_TRANSFER,
                 "invalid response size limit")
        request_url = origin + (parts.path or "/") + ("?" + parts.query if parts.query else "")
        request = urllib.request.Request(request_url, data=body, headers=safe_headers, method=method.upper())

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, response_headers, newurl):
                return None

        opener = urllib.request.build_opener(NoRedirect())
        self._check_origin(origin)
        try:
            response = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            if 300 <= error.code < 400:
                error.close()
                raise PluginError("redirects are not allowed")
            response = error
        with response:
            result = bytearray()
            deadline = time.monotonic() + timeout
            while len(result) <= max_response_bytes:
                self._plugin("server.sync")
                _require(time.monotonic() < deadline, "response timeout")
                chunk = response.read1(min(65536, max_response_bytes + 1 - len(result)))
                if not chunk:
                    break
                result.extend(chunk)
            _require(len(result) <= max_response_bytes, "server response is too large")
            return {"status": response.status, "headers": dict(response.headers.items()), "body": bytes(result)}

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

    def load_state(self):
        """Reads this plugin's bounded JSON state."""
        self._plugin()
        folder = DATA_DIR / "plugin-data" / self.plugin_id
        path = folder / "host-state.json"
        if not path.exists() and not path.is_symlink():
            return {}
        _require(path.is_file() and not path.is_symlink() and not folder.is_symlink()
                 and not folder.parent.is_symlink(), "plugin state path is unsafe")
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_PLUGIN_STATE + 1)
            _require(len(raw) <= MAX_PLUGIN_STATE, "plugin state is too large")
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid_constant)
        except (OSError, ValueError, RecursionError):
            raise PluginError("plugin state is invalid") from None
        _require(isinstance(value, dict), "plugin state must be a JSON object")
        return value

    def save_state(self, value):
        """Atomically stores bounded JSON state in this plugin's private host-managed directory."""
        plugin = self._plugin()
        _require(isinstance(value, dict), "plugin state must be a JSON object")
        try:
            raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError, RecursionError, UnicodeError):
            raise PluginError("plugin state is not valid JSON")
        _require(len(raw) <= MAX_PLUGIN_STATE, "plugin state is too large")
        folder = DATA_DIR / "plugin-data" / self.plugin_id
        _require(not folder.is_symlink() and not folder.parent.is_symlink(), "unsafe plugin folder")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "host-state.json"
        _require(not path.is_symlink(), "plugin state path is unsafe")
        fd, tempname = tempfile.mkstemp(prefix="host-state-", suffix=".tmp", dir=folder)
        temp = Path(tempname)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
            with _lock:
                self._plugin()
                os.replace(temp, path)
                plugin.update_action_visibility(value)
        finally:
            temp.unlink(missing_ok=True)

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


def _normalize_origin(value, *, manifest=False):
    _require(isinstance(value, str) and len(value) <= 2048 and not any(ord(c) <= 32 for c in value)
             and "\\" not in value, "invalid server URL")
    try:
        parts = urllib.parse.urlsplit(value.strip())
        hostname = parts.hostname
    except ValueError:
        raise PluginError("invalid server URL")
    _require(parts.scheme.lower() == "https" and hostname and parts.username is None and parts.password is None
             and not parts.fragment, "server must use HTTPS")
    if manifest:
        _require(not parts.path and not parts.query, "network origins must not contain a path or query")
    try:
        host = hostname.encode("idna").decode("ascii").lower()
        _require(re.fullmatch(r"[a-z0-9.:-]+", host), "invalid server name")
        host = f"[{host}]" if ":" in host else host
        port = parts.port
        _require(port is None or 1 <= port <= 65535, "invalid server port")
        origin = "https://" + host + (f":{port}" if port and port != 443 else "")
    except (UnicodeError, ValueError):
        raise PluginError("invalid server origin")
    return origin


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


def _action_field(field):
    if not isinstance(field, dict) or ("type" not in field and "label" not in field):
        _local_text(field, "action field label")
        return
    kind = field.get("type")
    _require(isinstance(kind, str) and kind in ACTION_FIELDS, "invalid action field type")
    keys = {"type", "label", "options"} if kind in CHOICE_FIELDS else {"type", "label"}
    _require(field.keys() == keys, "invalid action field")
    _local_text(field["label"], "action field label")
    if kind in CHOICE_FIELDS:
        options = field["options"]
        _require(isinstance(options, dict) and 1 <= len(options) <= 16, "invalid action field choices")
        for value, label in options.items():
            _text(value, "choice value")
            _local_text(label, "choice label")


def _field_details(key, field, lang):
    if not isinstance(field, dict) or "type" not in field:
        return {"id": key, "label": _localize(field, lang)}
    details = {"id": key, "type": field["type"], "label": _localize(field["label"], lang)}
    if "options" in field:
        details["options"] = [{"value": value, "label": _localize(label, lang)}
                              for value, label in field["options"].items()]
    return details


def ui_file(value):
    """Validate a bounded file envelope shared by the action ABI and the save bridge."""
    _require(isinstance(value, dict) and value.keys() == {"name", "base64"}, "invalid file")
    name, encoded = value["name"], value["base64"]
    _text(name, "file name")
    _require(name not in (".", "..") and "/" not in name and "\\" not in name, "invalid file name")
    _require(isinstance(encoded, str) and len(encoded) <= (MAX_UI_FILE + 2) // 3 * 4, "file too large")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise PluginError("invalid file encoding") from None
    _require(len(data) <= MAX_UI_FILE, "file too large")
    return name, data


def _check_action_value(field, value):
    kind = field.get("type") if isinstance(field, dict) else None
    if kind in CHOICE_FIELDS:
        _require(isinstance(value, str) and value in field["options"], "invalid action choice")
    elif kind in CHECK_FIELDS:
        _require(type(value) is bool, "invalid action checkbox")
    elif kind == "number":
        _require(type(value) in (int, float) and abs(value) <= 2**53 - 1, "invalid action number")
    elif kind == "textarea":
        _require(isinstance(value, str) and len(value) <= MAX_MULTILINE and bool(value.strip())
                 and not any((ord(c) < 32 and c not in "\t\n\r") or 127 <= ord(c) <= 159
                             or 0xD800 <= ord(c) <= 0xDFFF for c in value), "invalid action text")
    elif kind == "file":
        ui_file(value)
    else:
        _text(value, "action input")


def _action_groups(groups, buttons):
    _require(isinstance(groups, dict) and len(groups) <= 16, "invalid action groups")
    assigned = set()
    for key, group in groups.items():
        _require(ID_RE.fullmatch(key) and isinstance(group, dict) and group.keys() == {"type", "label", "actions"}
                 and group["type"] in ("tab", "menu"), "invalid action group")
        _local_text(group["label"], "action group label")
        actions = group["actions"]
        _require(isinstance(actions, list) and 1 <= len(actions) <= len(buttons), "invalid grouped actions")
        for action in actions:
            _require(isinstance(action, str) and action in buttons and action not in assigned,
                     "invalid grouped action")
            assigned.add(action)


def _dialog(request, plugin):
    _require({"op", "title", "items"} <= request.keys() <= {"op", "title", "items", "confirm"}, "invalid dialog")
    _local_text(request["title"], "dialog title")
    items = request["items"]
    _require(isinstance(items, list) and 1 <= len(items) <= 12, "invalid dialog items")
    has_file = False
    for item in items:
        _require(isinstance(item, dict), "invalid dialog item")
        kind = item.get("type")
        if kind == "separator":
            _require(item.keys() == {"type"}, "invalid dialog separator")
        elif kind == "text_field":
            _require(item.keys() == {"type", "label", "value"}, "invalid dialog text field")
            _local_text(item["label"], "dialog field label")
            _text(item["value"], "dialog field value", empty=True)
        elif kind == "file":
            _require(not has_file and item.keys() == {"type", "file"}, "invalid dialog file")
            ui_file(item["file"])
            has_file = True
        else:
            _require(kind in ("text", "code") and item.keys() == {"type", "text"}, "invalid dialog text")
            _local_text(item["text"], "dialog text")
    dialog = {"title": request["title"], "items": items}
    if "confirm" in request:
        confirm = request["confirm"]
        _require(isinstance(confirm, dict) and {"action"} <= confirm.keys()
                 <= {"action", "label", "cancel_action", "cancel_label"}, "invalid dialog confirmation")
        for key in ("action", "cancel_action"):
            if key in confirm:
                action = confirm[key]
                _require(isinstance(action, str) and action in plugin.dialog_actions, "invalid dialog action")
        for key in ("label", "cancel_label"):
            if key in confirm:
                _local_text(confirm[key], "dialog button label")
        dialog["confirm"] = confirm
    return dialog


def _dialog_details(dialog, lang):
    details = {"title": _localize(dialog["title"], lang),
               "items": [{key: _localize(value, lang) if key in ("label", "text") else value
                          for key, value in item.items()} for item in dialog["items"]]}
    if "confirm" in dialog:
        details["confirm"] = {key: _localize(value, lang) if key.endswith("label") else value
                              for key, value in dialog["confirm"].items()}
    return details


def _version_tuple(value):
    parts = tuple(int(part) for part in value.split("."))
    return parts + (0,) * (4 - len(parts))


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
        self.pending_origins = set()
        self.action_results = {}
        self.module = None
        self.events = frozenset()
        self.buttons = {}
        self.action_inputs = {}
        self.action_groups = {}
        self.dialog_actions = frozenset()
        self.action_visibility = None
        self.action_state_set = False
        self.condition = threading.Condition()
        self.queue = deque()
        self.stopped = False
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
        if m.get("format") != "normanmail-wasm":
            self.state = "legacy" if m.get("format") in (None, "normanmail-rules") else "incompatible"
            return
        _require("rules" not in m, "rules are unsupported")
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
            normalized = _normalize_origin(origin, manifest=True)
            _require(origin.lower().rstrip("/") == normalized, "network origin must be canonical")
            normalized_origins.add(normalized)
        _require(not normalized_origins or "server.sync" in scopes, "network_origins require server.sync")
        options = m.get("settings", {})
        _require(isinstance(options, dict) and len(options) <= 16, "invalid plugin settings")
        for key, field in options.items():
            _require(ID_RE.fullmatch(key) and isinstance(field, dict) and set(field) == {"label", "default"},
                     "invalid plugin setting")
            _local_text(field["label"], "setting label")
            _text(field["default"], "setting default", empty=True)
        events = m.get("events", [])
        _require(isinstance(events, list) and all(isinstance(e, str) and e in EVENTS for e in events)
                 and len(set(events)) == len(events), "invalid events")
        for event in events:
            scope = EVENTS[event][0]
            _require(not scope or scope in scopes, f"{event} requires {scope}")
        if "before_send" in events:
            _require(scopes & {"messages.access", "messages.modify"}, "missing outgoing permission")
        self.interval = m.get("interval_seconds")
        if "timer" in events:
            _require(type(self.interval) is int and 30 <= self.interval <= 86400, "invalid timer")
        buttons = m.get("buttons", {})
        _require(isinstance(buttons, dict) and len(buttons) <= 16 and (not buttons or "action" in events),
                 "invalid buttons")
        for name, label in buttons.items():
            _require(ID_RE.fullmatch(name), "invalid button id")
            _local_text(label, "button")
        dialog_actions = m.get("dialog_actions", [])
        _require(isinstance(dialog_actions, list) and len(dialog_actions) <= 16
                 and all(isinstance(name, str) and ID_RE.fullmatch(name) and name not in buttons
                         for name in dialog_actions)
                 and len(set(dialog_actions)) == len(dialog_actions)
                 and (not dialog_actions or "action" in events), "invalid dialog actions")
        self.dialog_actions = frozenset(dialog_actions)
        inputs = m.get("action_inputs", {})
        _require(isinstance(inputs, dict) and inputs.keys() <= buttons.keys(), "invalid action inputs")
        for fields in inputs.values():
            _require(isinstance(fields, dict) and 1 <= len(fields) <= 4, "invalid action fields")
            for key, field in fields.items():
                _require(ID_RE.fullmatch(key), "invalid action field id")
                _action_field(field)
            _require(sum(isinstance(field, dict) and field.get("type") == "file" for field in fields.values()) <= 1,
                     "only one file per action")
        self.action_groups = m.get("action_groups", {})
        _action_groups(self.action_groups, buttons)
        visibility = m.get("action_visibility")
        if "action_visibility" in m:
            _require(isinstance(visibility, dict) and {"state_key", "when_empty", "when_set"} <= visibility.keys()
                     and visibility.keys() <= {"state_key", "when_empty", "when_set", "when_set_message"},
                     "invalid action_visibility")
            key = visibility["state_key"]
            _require(isinstance(key, str) and ID_RE.fullmatch(key), "invalid action visibility state key")
            for name in ("when_empty", "when_set"):
                actions = visibility[name]
                _require(isinstance(actions, list) and len(actions) <= len(buttons)
                         and all(isinstance(action, str) and action in buttons for action in actions)
                         and len(set(actions)) == len(actions), "invalid visible actions")
            if "when_set_message" in visibility:
                _local_text(visibility["when_set_message"], "action message")
        self.action_visibility = visibility
        self.action_inputs = inputs
        self.buttons = buttons
        self.events = frozenset(events)
        self.scopes, self.options, self.network_origins = scopes, options, frozenset(normalized_origins)
        path = folder / "plugin.wasm"
        _require(path.is_file() and not path.is_symlink(), "invalid plugin.wasm")
        with path.open("rb") as stream:
            binary = stream.read(wasm_runtime.MAX_MODULE + 1)
        _require(len(binary) <= wasm_runtime.MAX_MODULE and binary.startswith(b"\0asm"), "invalid plugin.wasm")
        self.binary = binary
        self.digest = hashlib.sha256(hashlib.sha256(raw).digest() + hashlib.sha256(binary).digest()).hexdigest()

    def update_action_visibility(self, state):
        if self.action_visibility:
            value = state.get(self.action_visibility["state_key"])
            self.action_state_set = isinstance(value, str) and bool(value)

    def visible_actions(self):
        if not self.action_visibility:
            return self.buttons
        return self.action_visibility["when_set" if self.action_state_set else "when_empty"]

    def action_details(self, lang):
        visible = self.visible_actions()
        return {
            "buttons": [{"id": name, "label": _localize(self.buttons[name], lang),
                         "inputs": [_field_details(key, field, lang)
                                    for key, field in self.action_inputs.get(name, {}).items()]}
                        for name in visible],
            "action_groups": [{"id": key, "type": group["type"], "label": _localize(group["label"], lang),
                               "actions": [action for action in group["actions"] if action in visible]}
                              for key, group in self.action_groups.items()
                              if any(action in visible for action in group["actions"])],
            "action_message": _localize(self.action_visibility.get("when_set_message"), lang)
                              if self.action_state_set else "",
        }

    def compile(self):
        try:
            self.module = wasm_runtime.compile_module(self.binary)
            self.binary = None
        except ValueError as exc:
            raise PluginError(str(exc)) from None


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


class Invocation:
    """One event, one temporary binary buffer. No Python objects cross the ABI."""

    def __init__(self, plugin, message, *, interactive=False):
        self.plugin = plugin
        self.host = HostCapabilities(plugin)
        self.message = message
        self.headers = {}
        self.action_error = None
        self.interactive = interactive
        self.dialog = None
        self.blob = None
        self.io_left = 128 << 20
        self.deadline = time.monotonic() + 60
        self.calls = {}

    def __call__(self, request):
        op = request["op"]
        self.host._plugin()
        _require(time.monotonic() < self.deadline, "event timed out")
        self.calls[op] = self.calls.get(op, 0) + 1
        limit = {"notify": 1, "scrypt": 1, "set_header": 8, "export": 4, "import": 4, "save_state": 4,
                 "set_secret": 8, "delete_secret": 8, "get_secret": 16}.get(op, 128)
        _require(self.calls[op] <= limit, "operation budget exceeded")
        try:
            result = self.perform(op, request)
            return {"ok": True, "result": result}
        except PluginError:
            return {"ok": False, "error": "denied_or_invalid"}
        except Exception:
            # Exceptions may include credentials, URL parameters or server responses.
            return {"ok": False, "error": "operation_failed"}

    def perform(self, op, req):
        if op in ACTIONS:
            self.host._plugin(ACTIONS[op])
            if op == "set_header":
                name = req["name"]
                _require(self.message is not None and HEADER_RE.fullmatch(name), "invalid header")
                _text(req["value"], "header")
                self.headers[f"X-NormanMail-{self.plugin.id}.{name[2:]}"] = req["value"]
                return
            _text(req["text"], "text")
            if op == "status":
                if req.get("error") is True:
                    self.action_error = req["text"]
                else:
                    self.plugin.status = req["text"]
            else:
                _app.syncer.notice(req["text"], level="info")
            return

        _require(self.message is None, "blocking operation in before_send")
        if op == "dialog":
            _require(self.interactive and self.dialog is None, "dialog requires a user action")
            self.dialog = _dialog(req, self.plugin)
            return
        if op == "load_state":
            return self.host.load_state()
        if op == "save_state":
            return self.host.save_state(req["value"])
        if op == "get_secret":
            return self.host.get_secret(req["name"])
        if op == "set_secret":
            return self.host.set_secret(req["name"], req["value"])
        if op == "delete_secret":
            return self.host.delete_secret(req["name"])
        if op == "scrypt":
            self.host._plugin("server.sync")
            password, salt = req["password"], req["salt"]
            _text(password, "password")
            _text(salt, "salt")
            _require(len(salt.encode()) >= 8, "invalid salt")
            with _scrypt_lock:
                self.host._plugin("server.sync")
                return hashlib.scrypt(password.encode(), salt=salt.encode(), n=32768, r=8, p=1,
                                      maxmem=64 << 20, dklen=96).hex()
        if op == "random":
            return secrets.token_hex(32)
        if op == "request_origin":
            return self.host.request_network_origin(req["url"])
        if op == "https":
            self.host._plugin("server.sync")
            return self.https(req)
        if op in ("export", "import"):
            self.host._sections(self.plugin, op, req["sections"])
            key = bytes.fromhex(self.host.get_secret(req["key"]))
            _require(len(key) == 32, "invalid key")
            if op == "export":
                result = self.host.export_user_data(key, req["sections"], req.get("since"))
                self.blob = result["package"]
                return {"cursor": result["cursor"], **self.metadata()}
            summary = self.host.import_user_data(self.blob, key, req["sections"])
            return {"applied": summary["applied"], "unchanged": summary["unchanged"],
                    "skipped": len(summary["skipped"])}
        raise PluginError("unknown operation")

    def metadata(self):
        return {"size": len(self.blob), "sha256": hashlib.sha256(self.blob).hexdigest()}

    def https(self, req):
        body = None
        if "offset" in req:
            start, size = req["offset"], req["size"]
            _require(self.blob is not None and type(start) is int and type(size) is int
                     and 0 <= start <= start + size <= len(self.blob), "invalid slice")
            body = self.blob[start:start + size]
        elif "body" in req:
            body = req["body"].encode()
        self.io_left -= len(body or b"")
        _require(self.io_left >= 0, "transfer budget exceeded")
        binary = req.get("download") is True
        limit = min(MAX_PLUGIN_TRANSFER if binary else 512 * 1024, self.io_left)
        response = self.host.request(req["method"], req["url"], headers=req.get("headers"), body=body,
                                     timeout=min(15, max(1, self.deadline - time.monotonic())),
                                     max_response_bytes=limit)
        self.host._check_origin(_normalize_origin(req["url"]))
        data = response["body"]
        self.io_left -= len(data)
        status = response["status"]
        if binary and 200 <= status < 300:
            self.blob = data
            return {"status": status, **self.metadata()}
        return {"status": status, "body": data[:512 * 1024].decode("utf-8", "replace")}


def _decode(raw):
    return json.loads(raw, object_pairs_hook=_object, parse_constant=_invalid_constant)


def _invoke(plugin, event, data, message=None):
    if event not in plugin.events:
        return
    if event == "action" and time.monotonic() > data.get("_expires", float("inf")):
        plugin.error = "Plugin action expired. Submit it again."
        return
    scope, fields = EVENTS[event]
    if scope and scope not in plugin.scopes:
        return
    visible = {k: data[k] for k, perm in fields.items() if k in data and (not perm or perm in plugin.scopes)}
    invocation = Invocation(plugin, message, interactive=event == "action" and "_action_id" in data)
    try:
        invocation.host._plugin()
        wasm_runtime.run(plugin.module, {"event": event, "data": visible, "settings": dict(plugin.settings)},
                         invocation, _decode)
        invocation.host._plugin()
        plugin.error = None
        for header, value in invocation.headers.items():
            if header in message:
                message.replace_header(header, value)
            else:
                message[header] = value
        result = {"error": invocation.action_error, "failed": False}
        if invocation.dialog is not None and not invocation.action_error:
            result["dialog"] = invocation.dialog
        return result
    except Exception:
        if plugin.stopped and event != "shutdown":
            return
        log.warning("WASM event failed: %s (%s)", plugin.id, event)
        plugin.error = "WebAssembly event failed: " + event


def _worker(plugin):
    interval = plugin.interval if "timer" in plugin.events else None
    tick = time.monotonic() + interval if interval else None
    while True:
        with plugin.condition:
            delay = max(0, tick - time.monotonic()) if tick else None
            plugin.condition.wait_for(lambda: plugin.stopped or plugin.queue, timeout=delay)
            if plugin.stopped:
                return
            if tick and time.monotonic() >= tick:
                tick = time.monotonic() + interval
                event, data = "timer", {}
            else:
                event, data = plugin.queue.popleft()
        action_id = data.get("_action_id") if event == "action" else None
        try:
            result = _invoke(plugin, event, data)
            if action_id:
                with _lock:
                    plugin.action_results[action_id] = result or {"error": None, "failed": bool(plugin.error)}
                    if len(plugin.action_results) > 128:
                        del plugin.action_results[next(iter(plugin.action_results))]
        finally:
            if event == "action":
                data.clear()


def _enqueue(plugin, event, **data):
    if event not in plugin.events or _closing:
        return
    with plugin.condition:
        if len(plugin.queue) >= 128:
            plugin.error = "WebAssembly event queue full"
            return
        plugin.queue.append((event, data))
        plugin.condition.notify()
        return True


def _stop(plugin):
    with plugin.condition:
        plugin.stopped = True
        plugin.queue.clear()
        plugin.condition.notify()


def startup(safe_mode=None):
    global _safe_mode, _started, _app, _closing
    with _lock:
        for plugin in _active.values():
            _stop(plugin)
        _active.clear()
        _app = None
        _safe_mode = (("--safe-mode" in sys.argv[1:] or os.environ.get("NORMANMAIL_SAFE_MODE") == "1")
                      if safe_mode is None else safe_mode)
        _closing = False
        _started = True


def ready(app_module):
    global _app
    with _lock:
        if not _started or _safe_mode:
            return
        _app = app_module
        state = _state()
        for plugin in _discover().values():
            entry = _entry(state, plugin.id)
            if plugin.digest and entry.get("enabled") is True and entry.get("hash") == plugin.digest:
                try:
                    _activate(plugin, state)
                except PluginError:
                    log.warning("Cannot activate WASM plugin %s", plugin.id)


def _activate(plugin, state):
    if plugin.module is None:
        plugin.compile()
    plugin.settings = _settings(plugin, state)
    if plugin.id in _active:
        _stop(_active[plugin.id])
    _active[plugin.id] = plugin
    if plugin.action_visibility:
        try:
            plugin.update_action_visibility(HostCapabilities(plugin).load_state())
        except PluginError:
            pass  # The plugin can report the state error when handling its next event.
    _enqueue(plugin, "ready")
    plugin.worker = threading.Thread(target=_worker, args=(plugin,), daemon=True, name="wasm-" + plugin.id)
    plugin.worker.start()


def _finish(plugins):
    for plugin in plugins:
        plugin.worker.join(timeout=1)
        if not plugin.worker.is_alive():
            _invoke(plugin, "shutdown", {})


def shutdown():
    global _closing, _started, _app, _shutdown_worker
    with _lock:
        if _closing:
            return
        _closing = True
        live = list(_active.values())
        for plugin in live:
            _stop(plugin)
        _shutdown_worker = threading.Thread(target=_finish, args=(live,), daemon=True)
        _shutdown_worker.start()
    _shutdown_worker.join(timeout=5)
    with _lock:
        _shutdown_worker = None
        _active.clear()
        _started = False
        _app = None


def wants(event):
    with _lock:
        return any(event in plugin.events for plugin in _active.values())


def emit(event, **data):
    with _lock:
        for plugin in _active.values():
            if event not in plugin.events:
                continue
            if event == "messages_stored":
                for record in data["messages"]:
                    senders = record.get("from") or []
                    _enqueue(plugin, event, account_id=data["account_id"], folder=data["folder"],
                             subject=record.get("subject"), sender=senders[0]["addr"] if senders else "")
            elif event == "settings_changed":
                for key in data["keys"]:
                    _enqueue(plugin, event, key=key)
            else:
                _enqueue(plugin, event, **data)


def apply_filter(name, message, **data):
    with _lock:
        live = sorted(_active.values(), key=lambda plugin: plugin.id)
    if name == "before_send":
        data["subject"] = str(message.get("Subject", ""))
        for plugin in live:
            _invoke(plugin, name, data, message)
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
            saved_origins = entry.get("network_origins", {})
            saved_origins = saved_origins.get(p.digest, []) if isinstance(saved_origins, dict) and p else []
            saved_origins = saved_origins if isinstance(saved_origins, list) else []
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
                **(live.action_details(lang) if live and p and live.digest == p.digest
                   else {"buttons": [], "action_groups": [], "action_message": ""}),
                "error": (p.error if p else None) or (live.error if live else None), "status": live.status if live else None,
                "permissions": sorted(p.scopes) if p else [], "approval": p.digest if p else None,
                "pending_network_origins": sorted(live.pending_origins) if p and live and p.digest == live.digest else [],
                "manifest_network_origins": sorted(p.network_origins) if p else [],
                "network_origins": sorted(set(p.network_origins if p else ())
                                           | {x for x in saved_origins if isinstance(x, str)}),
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


def status_details(lang=None, action_id=None):
    with _lock:
        details = {}
        for pid, plugin in _active.items():
            results = {}
            for key, result in plugin.action_results.items():
                if key != action_id and ("dialog" in result or "reply" in result):
                    continue
                public = {"error": result["error"], "failed": result["failed"]}
                if key == action_id and "dialog" in result:
                    dialog = result.pop("dialog")
                    public["dialog"] = _dialog_details(dialog, lang)
                    if "confirm" in dialog:
                        result["reply"] = (dialog["confirm"], time.monotonic() + 600)
                results[key] = public
            details[pid] = {"status": plugin.status, "error": plugin.error, "approval": plugin.digest,
                            "pending_network_origins": sorted(plugin.pending_origins), "action_results": results,
                            **plugin.action_details(lang)}
        return details


def _start_action(plugin, name, values):
    _require(not _closing and "action" in plugin.events, "action unavailable")
    action_id = secrets.token_hex(16)
    _require(_enqueue(plugin, "action", id=name, values=dict(values),
                      _expires=time.monotonic() + 60, _action_id=action_id), "action unavailable")
    return action_id


def action(plugin_id, approval, name, values=None):
    with _lock:
        plugin = _active.get(plugin_id)
        _require(plugin and plugin.digest == approval and isinstance(name, str) and name in plugin.visible_actions(),
                 "action unavailable")
        fields = plugin.action_inputs.get(name, {})
        values = {} if values is None else values
        _require(isinstance(values, dict) and values.keys() == fields.keys(), "invalid action input")
        for key, field in fields.items():
            _check_action_value(field, values[key])
        return _start_action(plugin, name, values)


def dialog_response(plugin_id, approval, action_id, choice):
    with _lock:
        plugin = _active.get(plugin_id)
        _require(plugin and plugin.digest == approval and isinstance(action_id, str)
                 and choice in ("confirm", "cancel"), "dialog unavailable")
        result = plugin.action_results.get(action_id, {})
        reply = result.get("reply")
        _require(reply is not None and time.monotonic() < reply[1], "dialog unavailable")
        name = reply[0].get("action" if choice == "confirm" else "cancel_action")
        next_id = _start_action(plugin, name, {}) if name else None
        del result["reply"]
        return next_id


def _approved_origins(plugin, state):
    saved = _entry(state, plugin.id).get("network_origins", {})
    saved = saved.get(plugin.digest, []) if isinstance(saved, dict) else []
    saved = saved if isinstance(saved, list) else []
    return set(plugin.network_origins) | {x for x in saved if isinstance(x, str)}


def set_network_origin(plugin_id, approval, url, allowed=True):
    """Adds or removes a user-approved HTTPS origin for an active plugin."""
    _require(type(allowed) is bool, "invalid origin approval")
    origin = _normalize_origin(url)
    with _lock:
        plugin = _active.get(plugin_id)
        _require(plugin is not None and plugin.digest == approval, "plugin is not active or approval changed")
        _require("server.sync" in plugin.scopes, "operation requires server.sync")
        _require(allowed or origin not in plugin.network_origins, "origin is declared in the manifest")
        state = _state()
        origins = _approved_origins(plugin, state)
        if allowed:
            _require(origin in plugin.pending_origins, "the plugin did not request this server")
            origins.add(origin)
        else:
            origins.discard(origin)
        _save(state, plugin_id, network_origins={plugin.digest: sorted(origins - set(plugin.network_origins))})
        plugin.pending_origins.discard(origin)
        _enqueue(plugin, "network_origin_changed", origin=origin, allowed=allowed)


def set_enabled(plugin_id, enabled, approval=None):
    _require(ID_RE.fullmatch(plugin_id), "not found")
    with _lock:
        _require(not _closing, "application is shutting down")
        folder = PLUGINS_DIR / plugin_id
        _require(folder.is_dir() or plugin_id in _active, "not found")
        state = _state()
        if not enabled:
            _save(state, plugin_id, enabled=False)
            live = _active.pop(plugin_id, None)
            if live:
                _stop(live)
            return
        p = Plugin(folder)
        _require(p.digest is not None, p.error or "plugin format is not supported")
        _require(approval == p.digest, "plugin has changed; review its permissions again")
        live = _active.get(plugin_id)
        if live and live.digest == p.digest:
            return
        p.compile()
        _save(state, plugin_id, enabled=True, hash=p.digest, note=None)
        if _started and _app is not None and not _safe_mode:
            _activate(p, state)


def update_settings(plugin_id, approval, values):
    with _lock:
        plugin = _active.get(plugin_id)
        _require(plugin is not None, "not available")
        _require(plugin.digest == approval, "plugin has changed; reopen its settings")
        _require(isinstance(values, dict) and values.keys() <= plugin.options.keys(), "unknown plugin setting")
        state = _state()
        settings = _settings(plugin, state)
        for key, val in values.items():
            _text(val, "setting value", empty=True)
            settings[key] = val
        _save(state, plugin_id, rule_settings=settings)
        plugin.settings = settings
        _enqueue(plugin, "plugin_settings_changed")
