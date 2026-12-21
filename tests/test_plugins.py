"""Enumerační, integrační a regresní testy pluginů WebAssembly."""
import hashlib
import json
import os
import tempfile
import time
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

os.environ.setdefault("MAILER_DATA", tempfile.mkdtemp())

import plugins  # noqa: E402
import wasmtime  # noqa: E402


MANIFEST = {"id": "test", "name": "Test", "version": "1.0", "format": "normanmail-wasm", "api": 4}


def module(operation):
    raw = json.dumps(operation).encode()
    data = "".join(f"\\{byte:02x}" for byte in raw)
    return wasmtime.wat2wasm(f"""
        (module
          (memory (export "memory") 2)
          (data (i32.const 0) "{data}")
          (global $done (mut i32) (i32.const 0))
          (func (export "nm_alloc") (param i32) (result i32) i32.const 1024)
          (func (export "nm_step") (param i32 i32) (result i64)
            global.get $done
            if (result i64) i64.const 0
            else i32.const 1 global.set $done i64.const {len(raw)}
            end))
    """)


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
            "_closing": False, "_active": {}, "_app": None, "_started": False, "_safe_mode": False,
        }.items():
            patch = mock.patch.object(plugins, key, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.client = self.app.app.test_client()
        self.runtime = mock.Mock()
        plugins.startup(safe_mode=False)
        plugins.ready(self.runtime)
        self.addCleanup(plugins.shutdown)

    def plugin(self, plugin_id="test", operation=None, **properties):
        folder = plugins.PLUGINS_DIR / plugin_id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / plugins.MANIFEST
        path.write_text(json.dumps(dict(MANIFEST, id=plugin_id, **properties)), "utf-8")
        (folder / "plugin.wasm").write_bytes(module(operation or {"op": "status", "text": "active"}))
        return self.info(plugin_id)["approval"]

    def wait_for(self, condition):
        until = time.monotonic() + 3
        while not condition():
            if time.monotonic() >= until:
                self.fail("WASM event timed out")
            time.sleep(0.01)

    def info(self, plugin_id="test"):
        return next(p for p in plugins.info("en")["plugins"] if p["id"] == plugin_id)

    def update(self, approval, enabled=True, plugin_id="test"):
        return self.client.put(f"/api/plugins/{plugin_id}", headers={"X-Mailer": "1"},
                               json={"enabled": enabled, "approval": approval})

    def test_action_dialog_is_delivered_once_to_its_request(self):
        items = [{"type": "text", "text": {"en": "Instructions"}},
                 {"type": "code", "text": "ABCDE-FGHJK"},
                 {"type": "separator"},
                 {"type": "text_field", "label": "Address", "value": "https://example.test"}]
        operation = {"op": "dialog", "title": {"en": "Result"}, "items": items}
        digest = self.plugin(operation=operation, events=["action"], buttons={"run": "Run"},
                             action_inputs={"run": {"address": {"type": "text", "label": "Address"},
                                                    "secret": "Secret"}})
        self.assertEqual(self.update(digest).status_code, 200)
        self.assertEqual(self.info()["buttons"][0]["inputs"], [
            {"id": "address", "label": "Address", "type": "text"}, {"id": "secret", "label": "Secret"},
        ])
        response = self.client.post("/api/plugins/test/action", headers={"X-Mailer": "1"},
                                    json={"id": "run", "approval": digest,
                                          "values": {"address": "example.test", "secret": "value"}})
        self.assertEqual(response.status_code, 200)
        action_id = response.json["action_id"]
        endpoint = "/api/plugins/status?details=1"
        self.wait_for(lambda: action_id in plugins._active["test"].action_results)
        self.assertNotIn(action_id, self.client.get(endpoint).json["test"]["action_results"])
        self.assertNotIn("ABCDE-FGHJK", self.client.get(endpoint + "&action_id=other").get_data(as_text=True))
        response = self.client.get(endpoint + "&action_id=" + action_id)
        self.assertTrue(response.cache_control.no_store)
        result = response.json["test"]["action_results"][action_id]
        self.assertEqual(result["dialog"], {"title": "Result",
                                            "items": [{"type": "text", "text": "Instructions"}, *items[1:]]})
        self.assertNotIn("dialog", self.client.get(endpoint + "&action_id=" + action_id)
                         .json["test"]["action_results"][action_id])

    def test_dialog_requires_a_user_action_and_valid_items(self):
        digest = self.plugin(events=["action"], buttons={"run": "Run"})
        self.assertEqual(self.update(digest).status_code, 200)
        plugin = plugins._active["test"]
        request = {"op": "dialog", "title": "Result", "items": [{"type": "separator"}]}
        self.assertFalse(plugins.Invocation(plugin, None)(request)["ok"])
        interactive = plugins.Invocation(plugin, None, interactive=True)
        for item in ({"type": "html", "text": "<script>"},
                     {"type": "separator", "text": "extra"},
                     {"type": "text_field", "label": "Missing value"}):
            with self.subTest(item=item):
                self.assertFalse(interactive(dict(request, items=[item]))["ok"])
        self.assertTrue(interactive(request)["ok"])
        self.assertFalse(interactive(request)["ok"])

    def test_typed_inputs_pass_validated_values_to_the_action(self):
        digest = self.plugin(events=["action"], buttons={"import": "Import", "filter": "Filter"},
                             action_inputs={
                                 "import": {"file": {"type": "file", "label": "File"},
                                            "notes": {"type": "textarea", "label": "Notes"},
                                            "enabled": {"type": "switch", "label": "Enabled"},
                                            "count": {"type": "number", "label": "Count"}},
                                 "filter": {"choice": {"type": "select", "label": "Choice",
                                                       "options": {"all": {"en": "All"}, "none": "None"}},
                                            "radio": {"type": "radio", "label": "Format",
                                                      "options": {"json": "JSON"}},
                                            "check": {"type": "checkbox", "label": "Check"}}},
                             action_groups={"inputs": {"type": "tab", "label": "Inputs", "actions": ["import"]},
                                            "view": {"type": "menu", "label": "View", "actions": ["filter"]}})
        self.assertEqual(self.update(digest).status_code, 200)
        details = self.info()
        self.assertEqual(details["action_groups"], [
            {"id": "inputs", "type": "tab", "label": "Inputs", "actions": ["import"]},
            {"id": "view", "type": "menu", "label": "View", "actions": ["filter"]},
        ])
        self.assertEqual(details["buttons"][1]["inputs"][0]["options"],
                         [{"value": "all", "label": "All"}, {"value": "none", "label": "None"}])
        values = {"file": {"name": "sample.txt", "base64": "YWJj"}, "notes": "one\ntwo",
                  "enabled": False, "count": 1.5}
        with mock.patch.object(plugins, "_enqueue", return_value=True) as enqueue:
            plugins.action("test", digest, "import", values)
            self.assertEqual(enqueue.call_args.kwargs["values"], values)
            plugins.action("test", digest, "filter", {"choice": "all", "radio": "json", "check": True})
            self.assertEqual(enqueue.call_count, 2)
            for invalid in (dict(values, count=True), dict(values, count=float("inf")), dict(values, enabled="false"),
                            dict(values, notes="bad\0"), dict(values, file={"name": "bad.txt", "base64": "!!!!"}),
                            dict(values, file={"name": "/bad.txt", "base64": ""}),
                            dict(values, file={"name": "big.txt", "base64": "AAAA" * 21846})):
                with self.subTest(field=next(key for key in invalid if invalid[key] != values[key])):
                    with self.assertRaises(plugins.PluginError):
                        plugins.action("test", digest, "import", invalid)
            with self.assertRaises(plugins.PluginError):
                plugins.action("test", digest, "filter", {"choice": "unknown", "radio": "json", "check": True})
            self.assertEqual(enqueue.call_count, 2)

    def test_dialog_file_and_confirmation_require_valid_targets(self):
        digest = self.plugin(events=["action"], buttons={"open": "Open", "form": "Form"},
                             dialog_actions=["apply", "cancel"],
                             action_inputs={"form": {"value": "Value"}})
        self.assertEqual(self.update(digest).status_code, 200)
        plugin = plugins._active["test"]
        invocation = plugins.Invocation(plugin, None, interactive=True)
        file = {"type": "file", "file": {"name": "result.txt", "base64": "YWJj"}}
        request = {"op": "dialog", "title": "Confirm", "items": [file], "confirm": {
            "action": "apply", "label": {"en": "Apply"}, "cancel_action": "cancel",
        }}
        for invalid in (dict(request, items=[file, file]), dict(request, confirm={"action": "form"}),
                        dict(request, confirm={"action": "unknown"})):
            self.assertFalse(invocation(invalid)["ok"])
        self.assertTrue(invocation(request)["ok"])
        self.assertEqual(plugins._dialog_details(invocation.dialog, "en")["confirm"],
                         {"action": "apply", "label": "Apply", "cancel_action": "cancel"})

    def test_dialog_choice_dispatches_exactly_one_private_action(self):
        digest = self.plugin(events=["action"], buttons={"open": "Open"}, dialog_actions=["apply", "discard"],
                             operation={"op": "dialog", "title": "Confirm", "items": [{"type": "separator"}],
                                        "confirm": {"action": "apply", "cancel_action": "discard"}})
        self.assertEqual(self.update(digest).status_code, 200)
        with self.assertRaises(plugins.PluginError):
            plugins.action("test", digest, "apply")
        for choice, name in (("confirm", "apply"), ("cancel", "discard")):
            action_id = plugins.action("test", digest, "open")
            self.wait_for(lambda: action_id in plugins._active["test"].action_results)
            with self.assertRaises(plugins.PluginError):
                plugins.dialog_response("test", digest, action_id, choice)
            self.assertIn("dialog", plugins.status_details("en", action_id)["test"]["action_results"][action_id])
            with mock.patch.object(plugins, "_enqueue", return_value=True) as enqueue:
                response = self.client.post("/api/plugins/test/dialog-response", headers={"X-Mailer": "1"},
                                            json={"approval": digest, "action_id": action_id, "choice": choice})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(enqueue.call_args.kwargs["id"], name)
                with self.assertRaises(plugins.PluginError):
                    plugins.dialog_response("test", digest, action_id, choice)
                self.assertEqual(enqueue.call_count, 1)

    def test_enable_and_revoke_while_app_is_running(self):
        digest = self.plugin(permissions=[], events=["ready", "shutdown"])
        self.assertEqual(self.info()["permissions"], [])
        self.assertEqual(self.info()["state"], "disabled")
        response = self.update(digest)
        self.assertEqual(response.status_code, 200)
        self.wait_for(lambda: plugins.statuses().get("test") == "active")
        with mock.patch.object(plugins, "_discover", side_effect=AssertionError("unexpected disk scan")):
            self.assertEqual(self.client.get("/api/plugins/status").get_json(), {"test": "active"})
        self.assertTrue(plugins.wants("shutdown"))
        self.assertEqual(self.update(None, enabled=False).status_code, 200)
        self.assertFalse(plugins.wants("shutdown"))
        self.assertFalse(self.info()["enabled"])

    def test_manifest_change_requires_approval_of_the_new_permissions(self):
        old = self.plugin(permissions=[], events=["ready"], operation={"op": "status", "text": "old"})
        self.assertEqual(self.update(old).status_code, 200)
        self.wait_for(lambda: plugins.statuses().get("test") == "old")
        new = self.plugin(permissions=["ui.notifications"], events=["ready"], operation={"op": "notify", "text": "new"})
        self.assertEqual(self.info()["state"], "changed")
        self.assertEqual(self.info()["status"], "old")
        self.assertEqual(self.info()["previous_permissions"], [])
        self.assertEqual(self.update(old).status_code, 400)
        self.runtime.syncer.notice.assert_not_called()
        plugins.startup(safe_mode=False)
        plugins.ready(self.runtime)
        self.runtime.syncer.notice.assert_not_called()
        self.assertEqual(self.update(new).status_code, 200)
        self.wait_for(lambda: self.runtime.syncer.notice.called)
        self.runtime.syncer.notice.assert_called_once_with("new", level="info")

    def test_safe_mode_keeps_approval_without_running_wasm(self):
        digest = self.plugin(permissions=["ui.notifications"], events=["ready"], operation={"op": "notify", "text": "active"})
        plugins.startup(safe_mode=True)
        plugins.ready(self.runtime)
        self.assertEqual(self.update(digest).status_code, 200)
        self.assertEqual(self.info()["state"], "safe_mode")
        self.runtime.syncer.notice.assert_not_called()
        plugins.startup(safe_mode=False)
        plugins.ready(self.runtime)
        self.assertEqual(self.info()["state"], "loaded")
        self.wait_for(lambda: self.runtime.syncer.notice.called)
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

    def test_manifest_with_python_file_only_runs_wasm(self):
        digest = self.plugin(permissions=[], events=["ready"])
        (plugins.PLUGINS_DIR / "test" / "plugin.py").write_text("raise RuntimeError('inert')\n")
        self.assertEqual(self.update(digest).status_code, 200)
        self.wait_for(lambda: plugins.statuses().get("test") == "active")
        self.assertEqual(self.client.get("/static/plugin.html").status_code, 404)

    def test_unknown_operations_and_undeclared_permissions_fail_closed(self):
        for permissions, events in [([], ["messages_stored"]), (["unknown.permission"], []),
                                    ([], ["unknown_event"]), ([], ["before_send"])]:
            digest = self.plugin(permissions=permissions, events=events)
            self.assertIsNone(digest)
            self.assertEqual(self.update(digest).status_code, 400)
        digest = self.plugin(events=["ready"], permissions=[])
        (plugins.PLUGINS_DIR / "test" / "plugin.wasm").write_bytes(module({"op": "notify", "text": "new"}))
        self.assertEqual(self.update(digest).status_code, 400)
        self.assertFalse(self.info()["running"])

    def test_duplicate_keys_are_invalid_and_settings_are_implicit(self):
        self.plugin()
        path = plugins.PLUGINS_DIR / "test" / plugins.MANIFEST
        path.write_text(json.dumps(MANIFEST)[:-1] + ', "permissions": [], "permissions": []}')
        self.assertIn("duplicate key", self.info()["error"])
        digest = self.plugin(settings={"flag": {"label": "Flag", "default": "flag"}})
        self.assertEqual(self.update(digest).status_code, 200)

    def test_grouped_permissions_keep_sections_and_directions_separate(self):
        digest = self.plugin(permissions=["rules.export", "messages.modify"])
        self.assertEqual(self.update(digest).status_code, 200)
        plugin = plugins._active["test"]
        sections = plugins.HostCapabilities._sections
        rules = ("user_folders", "folder_rules", "category_rules", "spam_rules", "bayes")
        self.assertEqual(sections(plugin, "export", rules), rules)
        self.assertEqual(sections(plugin, "import", ["todos", "marks"]), ("todos", "marks"))
        for direction, requested in [("import", rules), ("export", ["bayes", "marks"]), ("import", ["accounts"])]:
            with self.assertRaises(plugins.PluginError):
                sections(plugin, direction, requested)

    def test_metadata_receives_selected_fields_only(self):
        digest = self.plugin(permissions=["messages.access"], events=["messages_stored"])
        with mock.patch.object(plugins.wasm_runtime, "run") as run:
            self.assertEqual(self.update(digest).status_code, 200)
            plugins.emit("messages_stored", account_id="one", folder="INBOX",
                         messages=[{"subject": "hello", "from": [{"addr": "me@example.test"}], "body": "secret"}])
            self.wait_for(lambda: run.called)
            self.assertEqual(run.call_args.args[1]["data"], {
                "subject": "hello", "sender": "me@example.test", "account_id": "one", "folder": "INBOX"})

    def test_native_setting_and_outgoing_header(self):
        digest = self.plugin(permissions=["messages.access", "messages.modify"],
                             settings={"marker": {"label": "Marker", "default": "[old]"}},
                             events=["before_send"], operation={"op": "set_header", "name": "X-Test", "value": "yes"})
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

    def test_plugins_cannot_block_delivery(self):
        operation = {"op": "reject", "text": "stop"}
        digest = self.plugin(permissions=["messages.modify"], events=["before_send"], operation=operation)
        self.assertEqual(self.update(digest).status_code, 200)
        plugins.apply_filter("before_send", EmailMessage())
        digest = self.plugin(permissions=["mail.outgoing.block"], events=["before_send"], operation=operation)
        self.assertIsNone(digest)

    def test_outgoing_conditions_see_the_actual_recipient_groups(self):
        digest = self.plugin(permissions=["messages.access"], events=["before_send"])

        observed = []

        def filter_event(module, frame, operation, decode):
            if "hidden@example.test" in frame["data"]["bcc"]:
                observed.append(frame["data"]["bcc"])

        patch = mock.patch.object(plugins.wasm_runtime, "run", filter_event)
        patch.start()
        self.addCleanup(patch.stop)
        self.assertEqual(self.update(digest).status_code, 200)
        body = {"account_id": "mail", "to": "person@example.test", "body": "Hello"}
        account = {"id": "mail", "email": "me@example.test"}
        with mock.patch.object(self.app, "account_or_404", return_value=account), \
                mock.patch.object(self.app, "_deliver", return_value=None) as deliver:
            response = self.client.post("/api/send", headers={"X-Mailer": "1"},
                                        json={**body, "bcc": "Hidden <hidden@example.test>"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(observed, [["hidden@example.test"]])
            deliver.reset_mock()
            response = self.client.post("/api/send", headers={"X-Mailer": "1"},
                                        json={**body, "bcc": "nothidden@example.test"})
            self.assertEqual(response.status_code, 200)
            deliver.assert_called_once()
