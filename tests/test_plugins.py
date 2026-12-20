"""plugins.py: nalezení, povolení a otisk, setup / události / filtry, nastavení, výměna souborů, uživatelská data."""

import json
import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("MAILER_DATA", tempfile.mkdtemp())

import db  # noqa: E402
import dbkey  # noqa: E402
import plugins  # noqa: E402
import store  # noqa: E402

LOCAL_KEY = bytes(range(32))
SYNC_KEY = bytes(range(100, 132))

BASIC = '''
import json

def setup(ctx):
    (ctx.data_dir / "setup.json").write_text(json.dumps({"ready": ctx.ready, "version": ctx.app_version}))
    ctx.set_status("started", "ok")

    @ctx.on("ready")
    def ready(event):
        (ctx.data_dir / "ready.txt").write_text("1")

    @ctx.on("api_call")
    def api_call(event):
        with open(ctx.data_dir / "events.txt", "a") as f:
            f.write(event.method + " " + event.path + "\\n")

    @ctx.on("config_changed")
    def config(event):
        (ctx.data_dir / "config.json").write_text(json.dumps(event.values))

    @ctx.filter("before_send")
    def stamp(msg, event):
        if "blocked" in event.to:
            raise ctx.Rejected("Blocked by plugin")
        msg["X-Plugin"] = event.account["email"]
        return msg

    @ctx.action("hello")
    def hello():
        (ctx.data_dir / "action.txt").write_text(ctx.setting("token") or "")
        return "Hello done"
'''

MANIFEST = {
    "id": "basic", "name": {"en": "Basic", "cs": "Základní"}, "version": "1.0.0", "api": 1,
    "description": "Test plugin",
    "settings": [
        {"key": "url", "type": "text", "label": "URL", "default": "https://example.org"},
        {"key": "token", "type": "password", "label": "Token"},
        {"key": "interval", "type": "number", "label": "Minutes", "min": 1, "max": 60, "default": 15},
        {"key": "auto", "type": "checkbox", "label": "Auto", "default": True},
        {"key": "mode", "type": "select", "label": "Mode", "default": "a",
         "options": [{"value": "a", "label": "A"}, {"value": "b", "label": {"en": "B", "cs": "Bé"}}]},
    ],
    "actions": [{"id": "hello", "label": {"en": "Say hello", "cs": "Pozdravit"}}],
}


def wait_for(cond, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


class PluginTestCase(unittest.TestCase):
    """Každý test má vlastní datovou složku; klíčenka se nahradí souborem v plugin-data."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        paths = {"DATA_DIR": self.root, "PLUGINS_DIR": self.root / "plugins", "STATE_FILE": self.root / "plugins.json",
                 "PLUGIN_DATA": self.root / "plugin-data", "STAGING": self.root / "plugin-staging",
                 "STAGED_LIST": self.root / "plugin-staging" / "staged.json",
                 "STARTING": self.root / "plugin-starting"}
        for name, value in paths.items():
            p = mock.patch.object(plugins, name, value)
            p.start()
            self.addCleanup(p.stop)
        for target, attr, value in ((store, "KEYRING_OK", False), (db, "DB_FILE", self.root / "mailer.db"),
                                    (plugins, "_plugins", {}), (plugins, "_app", None), (plugins, "_quit", None),
                                    (plugins, "_restart", False), (plugins, "_safe_mode", False)):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(dbkey, "get_key", lambda data_dir=None: LOCAL_KEY)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._stop_plugins)

    def _stop_plugins(self):
        for p in plugins._plugins.values():
            p.stop()

    def make_plugin(self, pid="basic", code=BASIC, manifest=None):
        folder = self.root / "plugins" / pid
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "plugin.json").write_text(json.dumps(dict(manifest or MANIFEST, id=pid)), "utf-8")
        (folder / "plugin.py").write_text(textwrap.dedent(code), "utf-8")
        return folder

    def data(self, pid="basic"):
        return self.root / "plugin-data" / pid


class DiscoveryTest(PluginTestCase):
    def test_manifest_validation(self):
        self.make_plugin()
        bad = self.make_plugin("bad")
        (bad / "plugin.json").write_text(json.dumps({"id": "other", "name": "X", "version": "1"}))
        (self.root / "plugins" / "nocode").mkdir()
        (self.root / "plugins" / "nocode" / "plugin.json").write_text(json.dumps({"id": "nocode", "name": "N", "version": "1"}))
        found = plugins.discover()
        self.assertEqual(found["basic"].state, "disabled")
        self.assertEqual(found["bad"].state, "invalid")
        self.assertIn("folder name", found["bad"].error)
        self.assertIn("plugin.py", found["nocode"].error)
        self.assertTrue(bad.exists())

    def test_bad_settings_schema(self):
        for fields in ([{"key": "a", "type": "color"}], [{"key": "a b"}], [{"key": "s", "type": "select"}],
                       [{"key": "a"}, {"key": "a"}]):
            with self.subTest(fields=fields):
                self.make_plugin("schema", manifest={"name": "S", "version": "1", "settings": fields})
                with self.assertRaises(plugins.PluginError):
                    plugins.read_manifest(self.root / "plugins" / "schema")

    def test_localize(self):
        self.assertEqual(plugins.localize({"en": "Basic", "cs": "Základní"}, "cs"), "Základní")
        self.assertEqual(plugins.localize({"en": "Basic", "cs": "Základní"}, "de"), "Basic")
        self.assertEqual(plugins.localize({"cs": "Jen česky"}, "de"), "Jen česky")
        self.assertEqual(plugins.localize("Plain", "cs"), "Plain")

    def test_fingerprint_ignores_cache_and_hidden_files(self):
        folder = self.make_plugin()
        h = plugins.fingerprint(folder)
        (folder / "__pycache__").mkdir()
        (folder / "__pycache__" / "plugin.cpython-313.pyc").write_bytes(b"x")
        (folder / ".DS_Store").write_bytes(b"x")
        self.assertEqual(plugins.fingerprint(folder), h)
        (folder / "helper.py").write_text("X = 1")
        self.assertNotEqual(plugins.fingerprint(folder), h)


class StartupTest(PluginTestCase):
    def test_disabled_plugin_is_not_loaded(self):
        self.make_plugin()
        plugins.startup(safe_mode=False)
        self.assertEqual(plugins._plugins["basic"].state, "disabled")
        self.assertFalse((self.data() / "setup.json").exists())

    def test_enabled_plugin_runs_setup_before_ready(self):
        self.make_plugin()
        plugins.set_enabled("basic", True)
        plugins.startup(safe_mode=False)
        p = plugins._plugins["basic"]
        self.assertEqual(p.state, "loaded", p.error)
        self.assertEqual(json.loads((self.data() / "setup.json").read_text())["ready"], False)
        plugins.ready(types_app())
        self.assertTrue((self.data() / "ready.txt").exists())
        self.assertFalse(plugins.STARTING.exists())

    def test_changed_files_need_new_approval(self):
        folder = self.make_plugin()
        plugins.set_enabled("basic", True)
        (folder / "plugin.py").write_text(BASIC + "\n# změna\n")
        plugins.startup(safe_mode=False)
        self.assertEqual(plugins._plugins["basic"].state, "changed")
        self.assertFalse((self.data() / "setup.json").exists())
        plugins.set_enabled("basic", True)  # „Povolit novou verzi“
        self.assertEqual(plugins.info("en")["plugins"][0]["state"], "pending")
        with mock.patch.dict(os.environ, {"NORMANMAIL_PLUGIN_DEV": "1"}):
            (folder / "plugin.py").write_text(BASIC + "\n# další změna\n")
            plugins.startup(safe_mode=False)
        self.assertEqual(plugins._plugins["basic"].state, "loaded")

    def test_incompatible_and_safe_mode(self):
        self.make_plugin("future", manifest=dict(MANIFEST, api=plugins.API_VERSION + 1))
        self.make_plugin("newer", manifest=dict(MANIFEST, min_app_version="999.0"))
        self.make_plugin()
        for pid in ("future", "newer", "basic"):
            plugins.set_enabled(pid, True)
        plugins.startup(safe_mode=False)
        self.assertEqual(plugins._plugins["future"].state, "incompatible")
        self.assertEqual(plugins._plugins["newer"].state, "incompatible")
        self._stop_plugins()
        plugins.startup(safe_mode=True)
        self.assertEqual(plugins._plugins["basic"].state, "safe_mode")
        self.assertTrue(plugins.info("en")["safe_mode"])

    def test_failing_setup_does_not_stop_the_app(self):
        self.make_plugin("broken", code="def setup(ctx):\n    raise RuntimeError('boom')\n")
        self.make_plugin("nosetup", code="X = 1\n")
        self.make_plugin("syntax", code="def setup(ctx)\n")
        for pid in ("broken", "nosetup", "syntax"):
            plugins.set_enabled(pid, True)
        plugins.startup(safe_mode=False)
        self.assertEqual(plugins._plugins["broken"].state, "error")
        self.assertIn("boom", plugins._plugins["broken"].error)
        self.assertIn("boom", (self.data("broken") / "plugin.log").read_text())  # chyba i v logu pluginu
        self.assertIn("setup(ctx)", plugins._plugins["nosetup"].error)
        self.assertIn("SyntaxError", plugins._plugins["syntax"].error)
        self.assertEqual(plugins.loaded(), [])

    def test_setup_timeout(self):
        self.make_plugin("slow", code="import time\ndef setup(ctx):\n    time.sleep(5)\n")
        plugins.set_enabled("slow", True)
        with mock.patch.object(plugins, "SETUP_TIMEOUT", 0.2):
            plugins.startup(safe_mode=False)
        self.assertEqual(plugins._plugins["slow"].state, "error")
        self.assertIn("did not finish", plugins._plugins["slow"].error)

    def test_crash_during_setup_disables_plugin(self):
        self.make_plugin()
        plugins.set_enabled("basic", True)
        plugins.STARTING.write_text("basic")  # minulé spuštění skončilo uprostřed setup
        plugins.startup(safe_mode=False)
        self.assertEqual(plugins._plugins["basic"].state, "disabled")
        item = plugins.info("en")["plugins"][0]
        self.assertEqual((item["enabled"], item["note"]), (False, "crashed"))

    def test_forged_bytecode_is_never_loaded(self):
        """Podvržený .pyc (v __pycache__ se stejnou hlavičkou, nebo samostatný bez .py) nesmí obejít otisk."""
        import importlib.util
        import py_compile
        import struct
        folder = self.make_plugin("forged", code="from . import helper\ndef setup(ctx):\n    ctx.set_status('original')\n")
        (folder / "helper.py").write_text("X = 1\n")
        plugins.set_enabled("forged", True)
        evil = self.root / "evil.py"
        evil.write_text("def setup(ctx):\n    ctx.set_status('forged')\n")
        src = folder / "plugin.py"
        cache = importlib.util.cache_from_source(str(src))
        py_compile.compile(str(evil), cfile=cache)
        data = bytearray(Path(cache).read_bytes())
        st = src.stat()
        data[8:16] = struct.pack("<II", int(st.st_mtime) & 0xFFFFFFFF, st.st_size & 0xFFFFFFFF)
        Path(cache).write_bytes(bytes(data))
        plugins.startup(safe_mode=False)
        self.assertEqual(plugins._plugins["forged"].status, ("original", "info"))
        # samostatný .pyc místo helper.py: změní otisk, a i s DEV režimem se nenačte
        (folder / "helper.py").unlink()
        py_compile.compile(str(evil), cfile=str(folder / "helper.pyc"))
        self._stop_plugins()
        plugins.startup(safe_mode=False)
        self.assertEqual(plugins._plugins["forged"].state, "changed")
        with mock.patch.dict(os.environ, {"NORMANMAIL_PLUGIN_DEV": "1"}):
            plugins.startup(safe_mode=False)
        self.assertEqual(plugins._plugins["forged"].state, "error")
        self.assertIn("cannot import name 'helper'", plugins._plugins["forged"].error)

    def test_symlinks_are_rejected(self):
        folder = self.make_plugin("linked")
        outside = self.root / "outside"
        outside.mkdir()
        try:
            (folder / "lib").symlink_to(outside, target_is_directory=True)
        except OSError:  # Windows bez vývojářského režimu nebo práv správce
            self.skipTest("symbolické odkazy tu nejde vytvářet")
        self.assertEqual(plugins.discover()["linked"].state, "invalid")
        with self.assertRaises(plugins.PluginError):
            plugins.set_enabled("linked", True)

    def test_relative_imports_inside_plugin(self):
        folder = self.make_plugin("pkg", code="from .helper import VALUE\ndef setup(ctx):\n    ctx.set_status(VALUE)\n")
        (folder / "helper.py").write_text("VALUE = 'from helper'\n")
        plugins.set_enabled("pkg", True)
        plugins.startup(safe_mode=False)
        self.assertEqual(plugins._plugins["pkg"].status, ("from helper", "info"))


def types_app(**extra):
    """Náhrada modulu app pro ready(): jen to, co pluginy používají."""
    notices = []
    syncer = mock.Mock()
    syncer.notice.side_effect = lambda text, level="error": notices.append((text, level))
    app = mock.Mock(syncer=syncer, database=extra.get("database"))
    app.notices = notices
    return app


class RuntimeTest(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.make_plugin()
        plugins.set_enabled("basic", True)
        plugins.startup(safe_mode=False)
        self.app = types_app()
        plugins.ready(self.app)

    def test_events_are_delivered_in_background(self):
        self.assertTrue(plugins.wants("api_call"))
        self.assertFalse(plugins.wants("messages_stored"))
        plugins.emit("api_call", method="PUT", path="/api/settings", status=200)
        plugins.emit("api_call", method="POST", path="/api/sync", status=200)
        events = self.data() / "events.txt"
        self.assertTrue(wait_for(lambda: events.exists() and len(events.read_text().splitlines()) == 2))
        self.assertEqual(events.read_text(), "PUT /api/settings\nPOST /api/sync\n")

    def test_before_send_filter(self):
        from email.message import EmailMessage
        msg = EmailMessage()
        out = plugins.apply_filter("before_send", msg, account={"id": "a", "email": "me@x.cz"}, to="you@x.cz")
        self.assertEqual(out["X-Plugin"], "me@x.cz")
        with self.assertRaises(plugins.Rejected):
            plugins.apply_filter("before_send", EmailMessage(), account={"email": "me@x.cz"}, to="blocked@x.cz")

    def test_settings_secrets_and_action(self):
        item = plugins.info("cs")["plugins"][0]
        self.assertEqual(item["name"], "Základní")
        self.assertEqual(item["values"], {"url": "https://example.org", "interval": 15, "auto": True, "mode": "a"})
        self.assertEqual(item["fields"][4]["options"][1]["label"], "Bé")
        self.assertEqual(item["actions"], [{"id": "hello", "label": "Pozdravit"}])
        values = plugins.save_settings("basic", {"url": "https://sync.example", "token": "tajne", "interval": "30",
                                                 "auto": False, "mode": "b", "unknown": 1})
        self.assertEqual(values, {"url": "https://sync.example", "interval": 30, "auto": False, "mode": "b"})
        self.assertNotIn("tajne", plugins.STATE_FILE.read_text())  # heslo jen mezi tajnými údaji
        self.assertTrue(plugins.info("en")["plugins"][0]["secrets"]["token"])
        cfg = self.data() / "config.json"
        self.assertTrue(wait_for(cfg.exists))
        self.assertEqual(json.loads(cfg.read_text())["mode"], "b")
        plugins.save_settings("basic", {"token": ""})  # prázdné heslo = beze změny
        plugins.run_action("basic", "hello")
        self.assertTrue(wait_for(lambda: self.app.notices))
        self.assertEqual((self.data() / "action.txt").read_text(), "tajne")
        self.assertEqual(self.app.notices, [("Hello done", "info")])
        for bad in ({"interval": "0"}, {"interval": "x"}, {"mode": "c"}):
            with self.subTest(bad=bad), self.assertRaises(plugins.PluginError):
                plugins.save_settings("basic", bad)
        with self.assertRaises(plugins.PluginError):
            plugins.run_action("basic", "missing")

    def test_disable_needs_restart(self):
        plugins.set_enabled("basic", False)
        info = plugins.info("en")
        self.assertEqual(info["plugins"][0]["state"], "pending_disable")
        self.assertTrue(info["restart_needed"])

    def test_shutdown_and_restart(self):
        quit_fn = mock.Mock()
        plugins.ready(self.app, quit_fn)
        plugins.request_restart()
        self.assertTrue(plugins.restart_requested())
        self.assertTrue(wait_for(lambda: quit_fn.called))
        plugins.shutdown()

    def test_unknown_event_is_rejected(self):
        ctx = plugins._plugins["basic"].ctx
        with self.assertRaises(plugins.PluginError):
            ctx.on("no_such_event", lambda e: None)
        with self.assertRaises(plugins.PluginError):
            ctx.action("undeclared", lambda: None)


class StagingTest(PluginTestCase):
    def test_stage_file_replaces_on_next_start_with_backup(self):
        (self.root / "notes.txt").write_text("stary")
        plugins.stage_file("notes.txt", b"novy", "basic")
        src = self.root / "incoming.yaml"
        src.write_text("meta: {}")
        plugins.stage_file("languages/de.yaml", src, "basic")
        self.assertEqual((self.root / "notes.txt").read_text(), "stary")  # zatím beze změny
        self.assertEqual(plugins.apply_staged(), ["notes.txt", "languages/de.yaml"])
        self.assertEqual((self.root / "notes.txt").read_text(), "novy")
        self.assertEqual((self.root / "notes.txt.bak").read_text(), "stary")
        self.assertTrue((self.root / "languages" / "de.yaml").exists())
        self.assertEqual(plugins.staged_changes(), [])

    def test_protected_paths(self):
        for rel in ("mailer.db", "mailer.db-wal", "userdata.db", "userdata.db-shm", "mailer.key", "accounts.json",
                    "plugins/x/plugin.py", "plugins.json", "../outside.txt", "/etc/passwd", "C:/x.txt",
                    "plugin-data/other/secrets.json", "a/../../b"):
            with self.subTest(rel=rel), self.assertRaises(plugins.PluginError):
                plugins.stage_file(rel, b"x", "basic")

    def test_protected_target_in_tampered_list_is_not_applied(self):
        """Seznam připravených výměn je soubor v datové složce: chráněný cíl se nepoužije ani odtud."""
        (self.root / "accounts.json").write_text("[]")
        plugins.STAGING.mkdir(parents=True)
        (plugins.STAGING / "file.x").write_text('[{"id": "cizi"}]')
        plugins.STAGED_LIST.write_text(json.dumps([{"target": "accounts.json", "file": "file.x", "plugin": "basic"}]))
        self.assertEqual(plugins.apply_staged(), [])
        self.assertEqual((self.root / "accounts.json").read_text(), "[]")


class UserDataApiTest(PluginTestCase):
    """ctx.export_user_data / import_user_data / derive_key (podrobně tests/test_usersync.py)."""

    def test_requires_ready_and_valid_key(self):
        self.make_plugin()
        plugins.set_enabled("basic", True)
        plugins.startup()
        ctx = plugins._plugins["basic"].ctx
        with self.assertRaises(plugins.PluginError):
            ctx.export_user_data(self.root / "x.nmsync", SYNC_KEY)  # před ready
        key = ctx.derive_key("heslo pro synchronizaci", b"salt-1234")
        self.assertEqual(len(key), 32)
        self.assertEqual(key, ctx.derive_key("heslo pro synchronizaci", b"salt-1234"))
        with self.assertRaises(plugins.PluginError):
            ctx.derive_key("", b"salt-1234")

        import app as app_module
        plugins._app = app_module
        out = self.root / "out" / "x.nmsync"
        cursor = ctx.export_user_data(out, SYNC_KEY)
        self.assertTrue(out.is_file())
        self.assertIsInstance(cursor, str)
        self.assertEqual(ctx.import_user_data(out, SYNC_KEY)["applied"], 0)  # vlastní data: nic nového
        with self.assertRaises(plugins.PluginError):
            ctx.import_user_data(out, LOCAL_KEY)  # špatný klíč
        with self.assertRaises(plugins.PluginError):
            ctx.export_user_data(out, b"short")


class ApiTest(PluginTestCase):
    """Endpointy Nastavení → Pluginy a napojení na jádro (události, filtr před odesláním)."""

    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app_module = app_module

    def setUp(self):
        super().setUp()
        self.client = self.app_module.app.test_client()
        self.make_plugin()

    def call(self, method, path, body=None):
        r = self.client.open(path, method=method, json=body, headers={"X-Mailer": "1"})
        return r.status_code, r.get_json()

    def test_list_enable_and_settings(self):
        status, data = self.call("GET", "/api/plugins")
        self.assertEqual(status, 200)
        self.assertEqual([(p["id"], p["state"]) for p in data["plugins"]], [("basic", "disabled")])
        status, data = self.call("PUT", "/api/plugins/basic", {"enabled": True})
        self.assertEqual((status, data["plugins"][0]["state"], data["restart_needed"]), (200, "pending", True))
        status, data = self.call("PUT", "/api/plugins/basic/settings", {"values": {"interval": 5}})
        self.assertEqual(data["plugins"][0]["values"]["interval"], 5)
        status, data = self.call("PUT", "/api/plugins/basic/settings", {"values": {"interval": 500}})
        self.assertEqual(status, 400)
        self.assertEqual(self.call("PUT", "/api/plugins/missing", {"enabled": True})[0], 404)
        self.assertEqual(self.call("PUT", "/api/plugins/..%2Fx", {"enabled": True})[0], 404)
        self.assertEqual(self.call("POST", "/api/plugins/basic/actions/hello")[0], 404)  # neběží

    def test_api_calls_reach_plugins(self):
        plugins.set_enabled("basic", True)
        plugins.startup(safe_mode=False)
        plugins.ready(self.app_module)
        self.call("PUT", "/api/settings", {"bayes_enabled": True})
        events = self.data() / "events.txt"
        self.assertTrue(wait_for(lambda: events.exists() and "/api/settings" in events.read_text()))


if __name__ == "__main__":
    unittest.main()
