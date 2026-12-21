"""Rozdělení dat (mailer.db = cache, userdata.db = uživatelská data) a synchronizace mezi počítači (usersync.py)."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("MAILER_DATA", tempfile.mkdtemp())

import bayes  # noqa: E402
import db  # noqa: E402
import store  # noqa: E402
import usersync  # noqa: E402

KEY = bytes(range(32))
SYNC_KEY = bytes(range(100, 132))
ACC = {"name": "Práce", "display_name": "Eva", "email": "eva@example.com", "username": "eva@example.com",
       "imap_host": "imap.example.com", "imap_port": 993, "imap_security": "ssl",
       "smtp_host": "smtp.example.com", "smtp_port": 465, "smtp_security": "ssl", "auth": "password"}


class FakeStore:
    """Účty jednoho „počítače“ (místo accounts.json); hesla zvlášť, jako v klíčence."""

    def __init__(self, accounts=()):
        self.accounts = [dict(a) for a in accounts]
        self.passwords = {a["id"]: "tajne-heslo" for a in self.accounts}
        self.on_change = None
        self.seq = 0

    def list_public(self):
        return [{k: a.get(k) for k in ["id"] + store.FIELDS} for a in self.accounts]

    def find_by_ref(self, ref):
        return next((a["id"] for a in self.accounts if store.account_ref(a) == ref), None)

    def apply_synced(self, acc_id, acc):
        if acc_id is None:
            self.seq += 1
            acc_id = f"new{self.seq}"
            self.accounts.append({"id": acc_id, **acc})
            return acc_id
        record = next(a for a in self.accounts if a["id"] == acc_id)
        if store.login_target(record) != store.login_target(acc):
            self.passwords.pop(acc_id, None)
        record.update(acc)
        return acc_id

    def delete(self, acc_id, synced=False):
        acc = next(a for a in self.accounts if a["id"] == acc_id)
        self.accounts.remove(acc)
        if not synced and self.on_change:
            self.on_change([store.account_ref(acc)], [])

    def save(self, acc_id, acc):
        before = [store.account_ref(a) for a in self.accounts if a["id"] == acc_id]
        if acc_id is None:
            self.seq += 1
            acc_id = f"loc{self.seq}"
            self.accounts.append({"id": acc_id})
        next(a for a in self.accounts if a["id"] == acc_id).update(acc)
        if self.on_change:
            self.on_change([r for r in before if r != store.account_ref(acc)], [store.account_ref(acc)])
        return acc_id


class Machine:
    """Jeden počítač: vlastní datová složka, databáze a účty."""

    def __init__(self, acc_id="a1", accounts=None):
        self.dir = Path(tempfile.mkdtemp())
        self.db = db.Database(self.dir / "mailer.db", key=KEY)
        self.store = FakeStore([{"id": acc_id, **ACC}] if accounts is None else accounts)
        self.db.usersync.attach_store(self.store)
        self.deleted = []
        machine = self

        class Api:
            store = machine.store

            @staticmethod
            def account_saved(acc_id):
                pass

            @staticmethod
            def account_deleted(acc_id):
                machine.deleted.append(acc_id)
                machine.db.delete_account(acc_id)

        self.api = Api

    def export(self, since=None, key=SYNC_KEY):
        path = self.dir / f"export-{time.monotonic_ns()}.nmsync"
        cursor = self.db.usersync.export(path, key, self.store.list_public(), since=since)
        return path, cursor

    def pull(self, other, since=None):
        path, cursor = other.export(since)
        return self.db.usersync.import_(path, SYNC_KEY, self.api)

    def setting(self, k):
        return self.db.settings()[k]

    def rows(self, sql, *p):
        return [tuple(r) for r in self.db._q(sql, p)]


def rec(uid, message_id=None):
    return {"uid": uid, "message_id": message_id or f"<{uid}@example.com>", "subject": "Ahoj", "base_subject": "ahoj",
            "from": [{"name": "Eva", "addr": "eva@example.com"}], "to": [{"name": "", "addr": "me@example.com"}],
            "cc": [], "date": time.time() - uid, "seen": False, "flagged": False, "has_attachments": False,
            "size": 100}


class SplitTest(unittest.TestCase):
    def test_new_database_has_user_tables_only_in_userdata(self):
        m = Machine()
        main = {r[0] for r in m.db._q("SELECT name FROM main.sqlite_master WHERE type='table'")}
        user = {r[0] for r in m.db._q("SELECT name FROM ud.sqlite_master WHERE type='table'")}
        self.assertFalse(main & set(db.USER_TABLES))
        self.assertTrue(set(db.USER_TABLES) | {"settings", "sync_state"} <= user)
        self.assertTrue((m.dir / "userdata.db").is_file())
        self.assertTrue(db._is_plain(m.dir / "userdata.db") is False)  # šifrovaná

    def test_old_layout_is_moved_with_same_ids(self):
        """Databáze předchozí verze: všechno v mailer.db, nastavení v meta jako setting:*."""
        d = Path(tempfile.mkdtemp())
        path = d / "mailer.db"
        conn = db._open(path, KEY)
        conn.executescript("""
            CREATE TABLE todos(key TEXT PRIMARY KEY, created REAL);
            CREATE TABLE spam_rules(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, value TEXT NOT NULL,
                created REAL, hits INTEGER DEFAULT 0, UNIQUE(kind, value));
            CREATE TABLE user_folders(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
                imap_name TEXT NOT NULL, after_read INTEGER DEFAULT 0, mark_read INTEGER DEFAULT 0, created REAL);
            CREATE TABLE user_folder_rules(id INTEGER PRIMARY KEY AUTOINCREMENT, folder_id INTEGER NOT NULL,
                kind TEXT NOT NULL, value TEXT NOT NULL, created REAL, hits INTEGER DEFAULT 0,
                after_read INTEGER DEFAULT 0, UNIQUE(kind, value));
            CREATE TABLE bf_tokens(token TEXT, cls TEXT, n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(token, cls));
            CREATE TABLE bf_trained(key TEXT PRIMARY KEY, cls TEXT NOT NULL, tokens TEXT, created REAL);
            INSERT INTO todos VALUES('<1@x>', 1);
            INSERT INTO spam_rules(id, kind, value, created) VALUES(7, 'sender', 'spam@x.cz', 1);
            INSERT INTO user_folders(id, name, imap_name) VALUES(5, 'Faktury', 'Faktury');
            INSERT INTO user_folder_rules(folder_id, kind, value) VALUES(5, 'subject', 'faktura');
            INSERT INTO bf_trained VALUES('<2@x>', 'folder:5', '["faktura"]', 1);
            INSERT INTO bf_tokens VALUES('faktura', 'folder:5', 1);
            INSERT INTO meta VALUES('setting:bayes_sensitivity', '"low"');
        """)
        conn.close()
        d1 = db.Database(path, key=KEY)
        self.assertEqual(d1.settings()["bayes_sensitivity"], "low")
        self.assertEqual(d1.todo_keys(), {"<1@x>"})
        self.assertEqual([(r["id"], r["sender"]) for r in d1.spam_rules()], [(7, "spam@x.cz")])
        self.assertEqual([f["id"] for f in d1.user_folders()], [5])
        self.assertEqual(d1._q("SELECT cls FROM ud.bf_trained")[0][0], "folder:5")
        main = {r[0] for r in d1._q("SELECT name FROM main.sqlite_master WHERE type='table'")}
        self.assertFalse(main & set(db.USER_TABLES))
        self.assertFalse(d1._q("SELECT 1 FROM main.meta WHERE key LIKE 'setting:%'"))
        d1._conn.close()
        # znovu otevřená: nic se nezdvojí, data zůstanou
        d2 = db.Database(path, key=KEY)
        self.assertEqual(d2.todo_keys(), {"<1@x>"})
        self.assertEqual(d2.settings()["bayes_sensitivity"], "low")

    def test_cache_can_be_deleted_without_losing_user_data(self):
        m = Machine()
        m.db.update_settings({"bayes_sensitivity": "high"})
        m.db.set_todo(rec(1), True)
        m.db._conn.close()
        for p in m.dir.glob("mailer.db*"):
            p.unlink()
        d = db.Database(m.dir / "mailer.db", key=KEY)
        self.assertEqual(d.settings()["bayes_sensitivity"], "high")
        self.assertEqual(d.todo_keys(), {"<1@example.com>"})

    def test_invalid_stored_setting_falls_back_to_default(self):
        m = Machine()
        m.db._q("INSERT INTO settings VALUES('bayes_sensitivity', '42')")
        m.db._q("INSERT INTO settings VALUES('language', 'not json')")
        self.assertEqual(m.setting("bayes_sensitivity"), db.DEFAULT_SETTINGS["bayes_sensitivity"])
        self.assertEqual(m.setting("language"), db.DEFAULT_SETTINGS["language"])


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.a = Machine("a1")
        self.b = Machine("b9")  # stejná schránka, jiné místní id

    def test_everything_reaches_the_other_machine(self):
        a = self.a
        a.db.update_settings({"bayes_sensitivity": "high", "auto_update": False})
        a.db.add_spam_rule(sender="spam.example")
        a.db.add_category_rule("notifications", sender="github.com")
        fid = a.db.create_user_folder("Faktury", "a1", "INBOX/Faktury", False, True, auto_sort=True)
        a.db.add_folder_rule(fid, {"subject": "Faktura"}, after_read=True)
        a.db.set_todo(rec(1), True)
        a.db.set_resolved(rec(2), True)
        a.db.mark_message(rec(3), "important")
        a.db.add_snooze("a1", "INBOX", 4, "<4@example.com>", 2_000_000_000)
        bf = bayes.BayesFilter(a.db)
        bf.train("<5@example.com>", {"faktura", "platba"}, f"folder:{fid}")
        bf.train("<6@example.com>", {"casino"}, bayes.SPAM)

        summary = self.b.pull(a)
        b = self.b
        self.assertEqual(summary["skipped"], [])
        self.assertEqual(b.setting("bayes_sensitivity"), "high")
        self.assertTrue(b.setting("auto_update"))  # nastavení počítače se nepřenáší
        self.assertEqual([r["sender"] for r in b.db.spam_rules()], ["spam.example"])
        self.assertEqual([r["sender"] for r in b.db.category_rules("notifications")], ["github.com"])
        (folder,) = b.db.user_folders()
        self.assertEqual((folder["name"], folder["account_id"], folder["imap_name"], folder["mark_read"],
                          folder["auto_sort"]), ("Faktury", "b9", "INBOX/Faktury", 1, 1))
        self.assertEqual([(r["subject"], r["after_read"]) for r in b.db.folder_rules(folder["id"])], [("faktura", 1)])
        self.assertEqual(b.db.todo_keys(), {"<1@example.com>"})
        self.assertEqual(b.rows("SELECT key FROM resolved"), [("<2@example.com>",)])
        self.assertEqual(b.rows("SELECT key, category FROM message_marks"), [("<3@example.com>", "important")])
        self.assertEqual(b.rows("SELECT account_id, folder, uid, until FROM snoozes"), [("b9", "INBOX", 4, 2_000_000_000)])
        self.assertEqual(dict(b.rows("SELECT key, cls FROM bf_trained")),
                         {"<5@example.com>": f"folder:{folder['id']}", "<6@example.com>": "spam"})
        self.assertEqual(dict(b.rows("SELECT token, n FROM bf_tokens WHERE cls=?", f"folder:{folder['id']}")),
                         {"faktura": 1, "platba": 1})
        # opakovaný import nic nezmění; po výměně oběma směry jsou počítače ve shodě a dál se nic nemění
        # (účet existoval na obou už před synchronizací: shodu rozhodne id počítače, data jsou stejná)
        self.assertEqual(self.b.pull(a)["applied"], 0)
        a.pull(self.b)
        self.assertEqual(a.store.accounts[0]["email"], "eva@example.com")
        self.assertEqual(self.b.pull(a)["applied"], 0)
        self.assertEqual(a.pull(self.b)["applied"], 0)

    def test_newer_change_wins_in_any_order(self):
        self.a.db.update_settings({"bayes_sensitivity": "high"})
        time.sleep(0.002)
        self.b.db.update_settings({"bayes_sensitivity": "low"})
        file_a, _ = self.a.export()
        file_b, _ = self.b.export()
        self.a.db.usersync.import_(file_b, SYNC_KEY, self.a.api)
        self.b.db.usersync.import_(file_a, SYNC_KEY, self.b.api)
        self.assertEqual(self.a.setting("bayes_sensitivity"), "low")
        self.assertEqual(self.b.setting("bayes_sensitivity"), "low")

    def test_deletion_propagates_and_old_copy_does_not_resurrect(self):
        self.a.db.set_todo(rec(1), True)
        old_copy, _ = self.a.export()
        self.b.db.usersync.import_(old_copy, SYNC_KEY, self.b.api)
        self.b.db.set_todo(rec(1), False)  # vyřízeno na druhém počítači
        self.a.pull(self.b)
        self.assertEqual(self.a.db.todo_keys(), set())
        # starší soubor z A (todo ještě existovalo) dorazí pozdě: smazání zůstane
        self.b.db.usersync.import_(old_copy, SYNC_KEY, self.b.api)
        self.assertEqual(self.b.db.todo_keys(), set())

    def test_skewed_clock_still_orders_causally(self):
        """B má hodiny o hodinu pozadu: změna udělaná až po převzetí změny z A přesto vyhraje."""
        self.a.db.update_settings({"bayes_sensitivity": "high"})
        self.b.pull(self.a)
        real = time.time
        with mock.patch.object(usersync.time, "time", lambda: real() - 3600):
            self.b.db.update_settings({"bayes_sensitivity": "low"})
        self.a.pull(self.b)
        self.assertEqual(self.a.setting("bayes_sensitivity"), "low")

    def test_import_is_not_reported_as_local_change(self):
        changed = []
        self.b.db.usersync.on_changed = lambda: changed.append(1)
        with mock.patch.object(usersync, "CHANGED_DELAY", 0.01):
            self.a.db.set_todo(rec(1), True)
            self.b.pull(self.a)
            time.sleep(0.1)
            self.assertEqual(changed, [])
            self.b.db.set_todo(rec(2), True)
            time.sleep(0.1)
            self.assertEqual(changed, [1])

    def test_incremental_export(self):
        self.a.db.set_todo(rec(1), True)
        _, cursor = self.a.export()
        self.a.db.set_todo(rec(2), True)
        path, cursor2 = self.a.export(since=cursor)
        _, records = usersync._read_file(path, SYNC_KEY)
        self.assertEqual([(r[0], r[1]) for r in records], [("todos", "<2@example.com>")])
        self.assertGreater(cursor2, cursor)
        path, cursor3 = self.a.export(since=cursor2)
        self.assertEqual(usersync._read_file(path, SYNC_KEY)[1], [])
        self.assertEqual(cursor3, cursor2)

    def test_folder_rename_moves_rules_and_training(self):
        fid = self.a.db.create_user_folder("Faktury", "a1", "Faktury", False, False)
        self.a.db.add_folder_rule(fid, {"sender": "shop.example"})
        bayes.BayesFilter(self.a.db).train("<9@x>", {"slovo"}, f"folder:{fid}")
        self.b.pull(self.a)
        time.sleep(0.002)
        self.a.db.update_user_folder(fid, "Účty", "a1", "Faktury", False, False)
        self.b.pull(self.a)
        (folder,) = self.b.db.user_folders()
        self.assertEqual(folder["name"], "Účty")
        self.assertEqual([r["sender"] for r in self.b.db.folder_rules(folder["id"])], ["shop.example"])
        self.assertEqual(self.b.rows("SELECT cls FROM bf_trained"), [(f"folder:{folder['id']}",)])

    def test_folder_delete_forgets_its_class(self):
        fid = self.a.db.create_user_folder("Faktury", "a1", "Faktury", False, False)
        bayes.BayesFilter(self.a.db).train("<9@x>", {"slovo"}, f"folder:{fid}")
        self.b.pull(self.a)
        self.a.db.delete_user_folder(fid)
        bayes.BayesFilter(self.a.db).forget_class(f"folder:{fid}")
        self.b.pull(self.a)
        self.assertEqual(self.b.db.user_folders(), [])
        self.assertEqual(self.b.rows("SELECT COUNT(*) FROM bf_trained"), [(0,)])
        self.assertEqual(self.b.rows("SELECT COUNT(*) FROM bf_tokens WHERE n>0"), [(0,)])

    def test_rule_hits_are_not_a_change(self):
        rid = self.a.db.add_spam_rule(sender="spam.example")
        _, cursor = self.a.export()
        self.a.db._q("UPDATE spam_rules SET hits=hits+1 WHERE id=?", (rid,))
        path, _ = self.a.export(since=cursor)
        self.assertEqual(usersync._read_file(path, SYNC_KEY)[1], [])

    def test_unchanged_settings_are_not_rewritten(self):
        self.a.db.update_settings({"bayes_sensitivity": "high"})
        _, cursor = self.a.export()
        self.a.db.update_settings(self.a.db.settings())  # uložení celého formuláře beze změny
        path, _ = self.a.export(since=cursor)
        self.assertEqual(usersync._read_file(path, SYNC_KEY)[1], [])


class AutomaticTrainingTest(unittest.TestCase):
    """Automatické učení filtru (první učení, potvrzení) nesmí přepsat ruční posudek, ani když proběhne později
    (nový počítač se naučí z existujících zpráv dřív, než dorazí první synchronizace)."""

    def setUp(self):
        self.a, self.b = Machine("a1"), Machine("b1")
        self.fid = self.a.db.create_user_folder("Faktury", "a1", "Faktury", False, False)
        bayes.BayesFilter(self.a.db).train("<1@x>", {"faktura"}, f"folder:{self.fid}")  # ručně na A
        time.sleep(0.002)
        bayes.BayesFilter(self.b.db).train("<1@x>", {"faktura"}, bayes.INBOX, auto=True)  # první učení na B

    def cls(self, m):
        folders = {f"folder:{f['id']}": f"folder:{f['name']}" for f in m.db.user_folders()}
        return [folders.get(c, c) for (c,) in m.rows("SELECT cls FROM bf_trained WHERE key='<1@x>'")]

    def test_manual_beats_newer_automatic_in_both_directions(self):
        self.b.pull(self.a)
        self.assertEqual(self.cls(self.b), ["folder:Faktury"])
        self.a.pull(self.b)
        self.assertEqual(self.cls(self.a), ["folder:Faktury"])
        # opačné pořadí výměny: A nejdřív dostane automatický posudek z B
        a2, b2 = Machine("a1"), Machine("b1")
        fid = a2.db.create_user_folder("Faktury", "a1", "Faktury", False, False)
        bayes.BayesFilter(a2.db).train("<1@x>", {"faktura"}, f"folder:{fid}")
        time.sleep(0.002)
        bayes.BayesFilter(b2.db).train("<1@x>", {"faktura"}, bayes.INBOX, auto=True)
        a2.pull(b2)
        b2.pull(a2)
        self.assertEqual(self.cls(a2), ["folder:Faktury"])
        self.assertEqual(self.cls(b2), ["folder:Faktury"])
        token_counts = dict(b2.rows("SELECT cls, n FROM bf_tokens WHERE token='faktura' AND n>0"))
        self.assertEqual(list(token_counts.values()), [1])  # automatický posudek se z počtů odečetl

    def test_manual_relearning_still_wins_by_time(self):
        self.b.pull(self.a)
        time.sleep(0.002)
        bayes.BayesFilter(self.b.db).train("<1@x>", {"faktura"}, bayes.SPAM)  # uživatel na B přeučí
        self.a.pull(self.b)
        self.assertEqual(self.cls(self.a), ["spam"])

    def test_automatic_training_does_not_overwrite_locally(self):
        bf = bayes.BayesFilter(self.a.db)
        self.assertFalse(bf.train("<1@x>", {"faktura"}, bayes.INBOX, auto=True))
        self.assertEqual(self.cls(self.a), ["folder:Faktury"])

    def test_automatic_records_propagate_and_newer_automatic_wins(self):
        bayes.BayesFilter(self.b.db).train("<2@x>", {"x"}, bayes.INBOX, auto=True)
        self.a.pull(self.b)
        self.assertEqual(self.a.rows("SELECT cls FROM bf_trained WHERE key='<2@x>'"), [("inbox",)])
        self.assertEqual(self.a.rows("SELECT weak FROM sync_state WHERE key='<2@x>'"), [(1,)])
        bayes.BayesFilter(self.b.db).train("<2@x>", {"x"}, bayes.SPAM)  # ruční posudek po automatickém
        self.a.pull(self.b)
        self.assertEqual(self.a.rows("SELECT cls, (SELECT weak FROM sync_state WHERE key='<2@x>') FROM bf_trained "
                                     "WHERE key='<2@x>'"), [("spam", 0)])

    def test_confirm_is_automatic(self):
        bf = bayes.BayesFilter(self.b.db)
        self.b.db.insert_messages("b1", "INBOX", [rec(7)])
        bf.see("<7@example.com>", "b1", {"slovo"})
        self.b.db._q("UPDATE bf_seen SET created=0")
        self.b.db._q("UPDATE messages SET seen=1")
        self.assertEqual(bf.confirm(), 1)
        self.assertEqual(self.b.rows("SELECT weak FROM sync_state WHERE section='bayes' AND key='<7@example.com>'"),
                         [(1,)])


class AccountSyncTest(unittest.TestCase):
    def test_new_account_without_password_and_never_in_file(self):
        a = Machine("a1")
        b = Machine("b1", accounts=[])
        path, _ = a.export()
        self.assertNotIn(b"tajne-heslo", path.read_bytes())
        _, records = usersync._read_file(path, SYNC_KEY)
        self.assertNotIn("tajne-heslo", json.dumps([list(r) for r in records]))
        self.assertNotIn('"password":', records[0][4])
        self.assertNotIn("password_in_keyring", records[0][4])
        b.db.usersync.import_(path, SYNC_KEY, b.api)
        (acc,) = b.store.accounts
        self.assertEqual(acc["email"], "eva@example.com")
        self.assertNotIn(acc["id"], b.store.passwords)

    def test_changed_server_drops_stored_password(self):
        a, b = Machine("a1"), Machine("b1")
        a.store.save("a1", {**ACC, "smtp_host": "smtp.attacker.example"})
        b.pull(a)
        self.assertEqual(b.store.accounts[0]["smtp_host"], "smtp.attacker.example")
        self.assertNotIn("b1", b.store.passwords)

    def test_harmless_change_keeps_password(self):
        a, b = Machine("a1"), Machine("b1")
        a.store.save("a1", {**ACC, "display_name": "Eva Nová"})
        b.pull(a)
        self.assertEqual(b.store.accounts[0]["display_name"], "Eva Nová")
        self.assertIn("b1", b.store.passwords)

    def test_deleted_account_and_its_data(self):
        a, b = Machine("a1"), Machine("b1")
        a.db.add_snooze("a1", "INBOX", 1, "<1@x>", 2_000_000_000)
        b.pull(a)
        a.store.delete("a1")
        a.db.delete_account("a1")
        path, _ = a.export()
        b.db.usersync.import_(path, SYNC_KEY, b.api, sections=["accounts"])
        self.assertEqual(b.store.accounts, [])
        self.assertEqual(b.deleted, ["b1"])
        self.assertEqual(b.rows("SELECT account_id FROM snoozes"), [("b1",)])

    def test_changed_login_moves_folders_and_snoozes_to_new_account(self):
        # jiné přihlašovací jméno = jiný odkaz účtu: druhý počítač starý účet smaže a založí nový; složky aplikace
        # a odložení, které na účet odkazují, musí přejít na nový (i při přírůstkovém exportu)
        a, b = Machine("a1"), Machine("b1")
        a.db.create_user_folder("Faktury", "a1", "Invoices", False, False)
        a.db.create_user_folder("Ostatní", None, "Other", False, False)
        a.db.add_snooze("a1", "INBOX", 7, "<7@x>", 2_000_000_000)
        _, cursor = a.export()
        b.pull(a)
        a.store.save("a1", {**ACC, "username": "eva"})
        path, _ = a.export(since=cursor)
        summary = b.db.usersync.import_(path, SYNC_KEY, b.api)
        self.assertEqual(summary["skipped"], [])
        self.assertEqual(b.deleted, ["b1"])
        (acc,) = b.store.accounts
        self.assertEqual(acc["username"], "eva")
        self.assertEqual(b.rows("SELECT name, account_id FROM user_folders ORDER BY name"),
                         [("Faktury", acc["id"]), ("Ostatní", None)])
        self.assertCountEqual(b.rows("SELECT account_id, uid FROM snoozes"), [("b1", 7), (acc["id"], 7)])

    def test_oauth_account_always_uses_gmail_servers(self):
        import google_oauth
        acc = usersync._account({**ACC, "auth": "oauth2", "imap_host": "imap.attacker.example"})
        self.assertEqual(acc["imap_host"], google_oauth.GMAIL_SERVERS["imap_host"])

    def test_real_store_drops_keyring_password_on_new_target(self):
        d = Path(tempfile.mkdtemp())
        with mock.patch.object(store, "FILE", d / "accounts.json"), mock.patch.object(store, "KEYRING_OK", False):
            s = store.AccountStore()
            refs = []
            s.on_change = lambda removed, present: refs.append((removed, present))
            acc_id = s.save(None, dict(ACC), "heslo")
            self.assertEqual(refs, [([], ["eva@example.com|imap.example.com"])])
            s.apply_synced(acc_id, {**ACC, "display_name": "Jiné"})
            self.assertEqual(s.get(acc_id)["password"], "heslo")
            s.apply_synced(acc_id, {**ACC, "imap_port": 143})
            self.assertEqual(s.get(acc_id)["password"], "")
            new = s.apply_synced(None, {**ACC, "username": "jiny"})
            self.assertEqual(s.get(new)["password"], "")
            self.assertEqual(len(refs), 1)  # změny ze synchronizace se nehlásí jako místní
            self.assertEqual(s.find_by_ref("jiny|imap.example.com"), new)


class UntrustedFileTest(unittest.TestCase):
    """Soubor z jiného počítače se ověřuje: špatný klíč, poškození, nesmyslné hodnoty, razítka z budoucnosti."""

    def setUp(self):
        self.a, self.b = Machine("a1"), Machine("b1")

    def forged(self, records, header=None):
        path = self.a.dir / f"forged-{time.monotonic_ns()}.nmsync"
        records = [r if len(r) == 6 else (*r, 0) for r in records]  # (sekce, klíč, razítko, smazáno, hodnota, auto)
        usersync._write_file(path, SYNC_KEY, records, header or {"format": "1", "device": "f" * 12})
        return path

    def stamp(self, offset_ms=0):
        return f"{int(time.time() * 1000) + offset_ms:013d}.000000.{'f' * 12}"

    def test_wrong_key_and_damaged_file(self):
        self.a.db.set_todo(rec(1), True)
        path, _ = self.a.export()
        with self.assertRaises(usersync.SyncError):
            self.b.db.usersync.import_(path, KEY, self.b.api)
        data = bytearray(path.read_bytes())
        data[2000] ^= 1  # změněný bajt neprojde HMAC stránky
        path.write_bytes(bytes(data))
        with self.assertRaises(usersync.SyncError):
            self.b.db.usersync.import_(path, SYNC_KEY, self.b.api)
        with self.assertRaises(usersync.SyncError):
            self.b.db.usersync.import_(self.b.dir / "none.nmsync", SYNC_KEY, self.b.api)
        with self.assertRaises(usersync.SyncError):
            self.b.db.usersync.import_(path, b"short", self.b.api)
        self.assertEqual(self.b.db.todo_keys(), set())

    def test_newer_format_is_refused(self):
        path = self.forged([], {"format": "99"})
        with self.assertRaises(usersync.SyncError):
            self.b.db.usersync.import_(path, SYNC_KEY, self.b.api)

    def test_invalid_records_are_skipped(self):
        s = self.stamp()
        records = [
            ("settings", "bayes_sensitivity", s, 0, json.dumps("extreme")),       # mimo volby
            ("settings", "auto_update", s, 0, json.dumps(False)),                 # nastavení počítače
            ("settings", "language", s, 0, json.dumps("xx")),                     # nenainstalovaný jazyk
            ("settings", "unknown", s, 0, json.dumps(1)),
            ("todos", "<4@x>", self.stamp(10 * 86400 * 1000), 0, json.dumps({})),  # razítko z budoucnosti
            ("spam_rules", "evil.example\x1f\x1f\x1f0", s, 0, json.dumps({"sender": "spam.example"})),  # klíč ≠ podmínky
            ("category_rules", json.dumps(["important", "x", "", ""]), s, 0, json.dumps({})),
            ("marks", "<1@x>", s, 0, json.dumps({"category": "admin"})),
            ("folder_rules", "a\x1f\x1f\x1f0", s, 0, json.dumps({"folder": "Neexistuje", "sender": "a"})),
            ("snoozes", json.dumps(["nikdo|nikde", "INBOX", 1]), s, 0, json.dumps({"until": 1})),
            ("bayes", "<1@x>", s, 0, json.dumps({"cls": "folder:1", "tokens": ["a"]})),
            ("bayes", "<2@x>", s, 0, json.dumps({"cls": "spam", "tokens": "nope"})),
            ("accounts", "eva@example.com|imap.example.com", s, 0, json.dumps({**ACC, "username": "jiny"})),
            ("todos", "<3@x>", "nonsense", 0, json.dumps({})),
            ("no_such_section", "x", s, 0, json.dumps({})),
        ]
        summary = self.b.db.usersync.import_(self.forged(records), SYNC_KEY, self.b.api)
        self.assertEqual(summary["applied"], 0)
        self.assertEqual(len(summary["skipped"]), 14)
        self.assertEqual(self.b.setting("bayes_sensitivity"), db.DEFAULT_SETTINGS["bayes_sensitivity"])
        self.assertEqual(self.b.db.spam_rules(), [])
        self.assertEqual(self.b.db.todo_keys(), set())
        self.assertEqual(self.b.store.accounts[0]["username"], "eva@example.com")
        self.assertEqual(self.b.rows("SELECT COUNT(*) FROM sync_state WHERE stamp=?", s), [(0,)])

    def test_sql_in_values_is_data(self):
        s = self.stamp()
        evil = "x'); DROP TABLE todos; --"
        summary = self.b.db.usersync.import_(self.forged([("todos", evil, s, 0, json.dumps({}))]), SYNC_KEY,
                                             self.b.api)
        self.assertEqual(summary["applied"], 1)
        self.assertEqual(self.b.db.todo_keys(), {evil})

    def test_skipped_record_is_retried_later(self):
        """Pravidlo složky, která tu zatím není, se vezme, až složka dorazí (záznam nedostal razítko)."""
        s1, s2 = self.stamp(), self.stamp(1)
        rule = ("folder_rules", db.rule_key(db.norm_conds({"sender": "shop.example"})), s1, 0, json.dumps({"folder": "Nákupy", "sender": "shop.example"}))
        self.b.db.usersync.import_(self.forged([rule]), SYNC_KEY, self.b.api)
        folder = ("user_folders", "Nákupy", s2, 0, json.dumps({"account": None, "imap_name": "Nákupy"}))
        summary = self.b.db.usersync.import_(self.forged([rule, folder]), SYNC_KEY, self.b.api)
        self.assertEqual(summary["applied"], 2)
        (f,) = self.b.db.user_folders()
        self.assertEqual([r["sender"] for r in self.b.db.folder_rules(f["id"])], ["shop.example"])


class ClockTest(unittest.TestCase):
    def test_monotonic_and_observes(self):
        c = usersync.Clock("a" * 12)
        stamps = [c.now() for _ in range(1000)]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(len(set(stamps)), 1000)
        future = f"{int(time.time() * 1000) + 60_000:013d}.000005.{'b' * 12}"
        c.observe(future)
        self.assertGreater(c.now(), future)
        self.assertTrue(all(usersync.STAMP_RE.match(x) for x in stamps))

    def test_derive_key(self):
        k = usersync.derive_key("heslo", b"12345678")
        self.assertEqual(len(k), 32)
        self.assertNotEqual(k, usersync.derive_key("heslo", b"12345679"))
        with self.assertRaises(usersync.SyncError):
            usersync.derive_key("heslo", b"short")


if __name__ == "__main__":
    unittest.main()
