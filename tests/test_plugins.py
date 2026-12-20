"""Enumerační, integrační a regresní testy deklarativních pluginů."""
import hashlib
import json
import os
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

os.environ.setdefault("MAILER_DATA", tempfile.mkdtemp())

import plugins  # noqa: E402


MANIFEST = {"id": "test", "name": "Test", "version": "1.0", "format": "normanmail-rules", "api": 2}


def rule(event, op="status", **action):
    return {"event": event, "actions": [{"op": op, **action}]}


class PluginTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app
        cls.app = app

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for key, value in {
            "PLUGINS_DIR": self.root / "plugins", "STATE_FILE": self.root / "plugins.json",
            "_active": {}, "_app": None, "_started": False, "_safe_mode": False,
        }.items():
            patch = mock.patch.object(plugins, key, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.client = self.app.app.test_client()
        self.runtime = mock.Mock()
        plugins.startup(safe_mode=False)
        plugins.ready(self.runtime)

    def plugin(self, plugin_id="test", **properties):
        folder = plugins.PLUGINS_DIR / plugin_id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / plugins.MANIFEST
        path.write_text(json.dumps(dict(MANIFEST, id=plugin_id, **properties)), "utf-8")
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def info(self, plugin_id="test"):
        return next(p for p in plugins.info("en")["plugins"] if p["id"] == plugin_id)

    def update(self, approval, enabled=True, plugin_id="test"):
        return self.client.put(f"/api/plugins/{plugin_id}", headers={"X-Mailer": "1"},
                               json={"enabled": enabled, "approval": approval})

    def test_enable_and_revoke_while_app_is_running(self):
        digest = self.plugin(permissions=["ui.status"], rules=[
            rule("ready", text="active"), rule("shutdown", text="stopped"),
        ])
        self.assertEqual(self.info()["permissions"], ["ui.status"])
        self.assertEqual(self.info()["state"], "disabled")
        response = self.update(digest)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["plugins"][0]["status"], "active")
        with mock.patch.object(plugins, "_discover", side_effect=AssertionError("unexpected disk scan")):
            self.assertEqual(self.client.get("/api/plugins/status").get_json(), {"test": "active"})
        self.assertTrue(plugins.wants("shutdown"))
        self.assertEqual(self.update(None, enabled=False).status_code, 200)
        self.assertFalse(plugins.wants("shutdown"))
        self.assertFalse(self.info()["enabled"])

    def test_manifest_change_requires_approval_of_the_new_permissions(self):
        old = self.plugin(permissions=["ui.status"], rules=[rule("ready", text="old")])
        self.assertEqual(self.update(old).status_code, 200)
        new = self.plugin(permissions=["ui.notifications"], rules=[rule("ready", "notify", text="new")])
        self.assertEqual(self.info()["state"], "changed")
        self.assertEqual(self.info()["status"], "old")
        self.assertEqual(self.info()["previous_permissions"], ["ui.status"])
        self.assertEqual(self.update(old).status_code, 400)
        self.runtime.syncer.notice.assert_not_called()
        plugins.startup(safe_mode=False)
        plugins.ready(self.runtime)
        self.runtime.syncer.notice.assert_not_called()
        self.assertEqual(self.update(new).status_code, 200)
        self.runtime.syncer.notice.assert_called_once_with("new", level="info")

    def test_safe_mode_keeps_approval_without_running_rules(self):
        digest = self.plugin(permissions=["ui.notifications"], rules=[rule("ready", "notify", text="active")])
        plugins.startup(safe_mode=True)
        plugins.ready(self.runtime)
        self.assertEqual(self.update(digest).status_code, 200)
        self.assertEqual(self.info()["state"], "safe_mode")
        self.runtime.syncer.notice.assert_not_called()
        plugins.startup(safe_mode=False)
        plugins.ready(self.runtime)
        self.assertEqual(self.info()["state"], "loaded")
        self.runtime.syncer.notice.assert_called_once()

    def test_python_and_old_staged_files_are_inert(self):
        folder = plugins.PLUGINS_DIR / "test"
        folder.mkdir(parents=True)
        (folder / "plugin.json").write_text(json.dumps({"id": "test", "name": "Test", "version": "1"}))
        script = folder / "plugin.py"
        script.write_text("raise RuntimeError('Python plugin must not run')\n")
        digest = hashlib.sha256(script.read_bytes()).hexdigest()
        plugins.STATE_FILE.write_text(json.dumps({"plugins": {"test": {"enabled": True, "hash": digest}}}))
        staging = self.root / "plugin-staging"
        staging.mkdir()
        (staging / "file.x").write_text("staged")
        (staging / "staged.json").write_text(json.dumps([{"target": "notes.txt", "file": "file.x", "plugin": "test"}]))
        plugins.startup(safe_mode=False)
        plugins.ready(self.runtime)
        self.assertEqual(self.info()["state"], "legacy")
        self.assertIsNone(self.info()["error"])
        self.assertFalse(self.info()["running"])
        self.assertFalse((self.root / "notes.txt").exists())
        self.assertEqual(self.update(digest).status_code, 400)

    def test_manifest_with_python_file_only_evaluates_rules(self):
        digest = self.plugin(permissions=["ui.status"], rules=[rule("ready", text="DSL")])
        (plugins.PLUGINS_DIR / "test" / "plugin.py").write_text("raise RuntimeError('inert')\n")
        self.assertEqual(self.update(digest).status_code, 200)
        self.assertEqual(self.info()["status"], "DSL")
        self.assertEqual(self.client.get("/static/plugin.html").status_code, 404)

    def test_unknown_operations_and_undeclared_permissions_fail_closed(self):
        cases = [
            ([], rule("ready", text="denied"), "requires ui.status"),
            (["ui.status"], rule("messages_stored", text="denied"), "requires mail.metadata"),
            ([], rule("ready", "read_file"), "unknown action"),
            (["unknown.permission"], rule("ready", text="denied"), "unknown or duplicate permission"),
            (["mail.outgoing.headers"], rule("before_send", "set_header", name="To", value="changed"),
             "only X- headers"),
            (["mail.outgoing.headers"], {
                **rule("before_send", "set_header", name="X-Test", value="allowed"),
                "when": [{"field": "bcc", "op": "contains", "value": "hidden@example.test"}],
            }, "bcc requires mail.outgoing.read"),
        ]
        for scopes, action, error in cases:
            with self.subTest(scopes=scopes, action=action):
                digest = self.plugin(permissions=scopes, rules=[action])
                self.assertIn(error, self.info()["error"])
                self.assertEqual(self.update(digest).status_code, 400)
                self.assertFalse(self.info()["running"])

    def test_rejects_duplicate_permissions_keys_and_legacy_settings_access(self):
        self.plugin()
        path = plugins.PLUGINS_DIR / "test" / plugins.MANIFEST
        path.write_text(json.dumps(MANIFEST)[:-1] + ', "permissions": [], "permissions": []}')
        self.assertIn("duplicate key", self.info()["error"])
        digest = self.plugin(settings={"flag": {"label": "Flag", "default": "flag"}})
        self.assertEqual(self.update(digest).status_code, 400)
        self.assertIn("require plugin.settings", self.info()["error"])

    def test_metadata_rule_receives_selected_fields_only(self):
        digest = self.plugin(permissions=["mail.metadata", "ui.status"], rules=[{
            **rule("messages_stored", text="match"),
            "when": [{"field": "sender", "op": "equals", "value": "me@example.test"}],
        }])
        self.assertEqual(self.update(digest).status_code, 200)
        plugins.emit("messages_stored", account_id="one", folder="INBOX",
                     messages=[{"subject": "hello", "from": [{"addr": "me@example.test"}]}])
        self.assertEqual(self.info()["status"], "match")
        self.plugin(permissions=["mail.metadata", "ui.status"], rules=[{
            **rule("messages_stored", text="denied"),
            "when": [{"field": "body", "op": "equals", "value": "secret"}],
        }])
        self.assertIn("invalid field", self.info()["error"])

    def test_native_setting_controls_outgoing_rule(self):
        digest = self.plugin(permissions=["plugin.settings", "mail.outgoing.read", "mail.outgoing.headers"],
                             settings={"marker": {"label": "Marker", "default": "[old]"}},
                             rules=[{
                                 **rule("before_send", "set_header", name="X-Test", value="yes"),
                                 "when": [{"field": "subject", "op": "contains", "value": {"setting": "marker"}}],
                             }])
        self.assertEqual(self.update(digest).status_code, 200)
        headers = {"X-Mailer": "1"}
        path = "/api/plugins/test/settings"
        self.assertEqual(self.client.put(path, headers=headers,
                                        json={"approval": digest, "values": {"other": "no"}}).status_code, 400)
        self.assertEqual(self.client.put(path, headers=headers,
                                        json={"approval": digest, "values": {"marker": "[new]"}}).status_code, 200)
        self.assertEqual(self.info()["settings"][0]["value"], "[new]")
        msg = EmailMessage()
        msg["Subject"], msg["To"] = "[new] Example", "person@example.test"
        plugins.apply_filter("before_send", msg)
        self.assertEqual(msg["X-NormanMail-test.Test"], "yes")
        self.assertEqual(msg["To"], "person@example.test")
        self.assertEqual(self.update(None, enabled=False).status_code, 200)
        self.assertEqual(self.client.put(path, headers=headers,
                                        json={"approval": digest, "values": {"marker": "[old]"}}).status_code, 404)

    def test_outgoing_block_requires_its_own_scope(self):
        invalid = self.plugin(permissions=["mail.outgoing.headers"], rules=[rule("before_send", "reject", text="stop")])
        self.assertEqual(self.update(invalid).status_code, 400)
        digest = self.plugin(permissions=["mail.outgoing.block"], rules=[rule("before_send", "reject", text="stop")])
        self.assertEqual(self.update(digest).status_code, 200)
        with self.assertRaisesRegex(plugins.Rejected, "stop"):
            plugins.apply_filter("before_send", EmailMessage())

    def test_outgoing_conditions_see_the_actual_recipient_groups(self):
        digest = self.plugin(permissions=["mail.outgoing.read", "mail.outgoing.block"], rules=[{
            **rule("before_send", "reject", text="Denied recipient"),
            "when": [{"field": "bcc", "op": "contains", "value": "hidden@example.test"}],
        }])
        self.assertEqual(self.update(digest).status_code, 200)
        body = {"account_id": "mail", "to": "person@example.test", "body": "Hello"}
        account = {"id": "mail", "email": "me@example.test"}
        with mock.patch.object(self.app, "account_or_404", return_value=account), \
                mock.patch.object(self.app, "_deliver", return_value=None) as deliver:
            response = self.client.post("/api/send", headers={"X-Mailer": "1"},
                                        json={**body, "bcc": "Hidden <hidden@example.test>"})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.get_json()["error"], "Denied recipient")
            deliver.assert_not_called()
            response = self.client.post("/api/send", headers={"X-Mailer": "1"},
                                        json={**body, "bcc": "nothidden@example.test"})
            self.assertEqual(response.status_code, 200)
            deliver.assert_called_once()
