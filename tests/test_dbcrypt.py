import os
import sqlite3 as plain_sqlite
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("MAILER_DATA", tempfile.mkdtemp())

import db  # noqa: E402
import dbkey  # noqa: E402

KEY = bytes(range(32))


class EncryptionTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "m.db"

    def test_file_on_disk_is_encrypted(self):
        d = db.Database(self.path, key=KEY)
        d._conn.execute("INSERT INTO todos VALUES('tajny-predmet', 1)")
        d._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        d._conn.close()
        data = self.path.read_bytes()
        self.assertFalse(data.startswith(db.PLAIN_HEADER))
        self.assertNotIn(b"tajny-predmet", data)
        with self.assertRaises(plain_sqlite.DatabaseError):  # běžné SQLite ji nepřečte
            plain_sqlite.connect(self.path).execute("SELECT * FROM sqlite_master").fetchall()
        self.assertEqual(db.Database(self.path, key=KEY)._conn.execute("SELECT key FROM todos").fetchone()[0],
                         "tajny-predmet")

    def test_plain_database_is_converted_with_data(self):
        conn = plain_sqlite.connect(self.path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE todos(key TEXT PRIMARY KEY, created REAL)")
        conn.execute("INSERT INTO todos VALUES('stara-zprava', 1)")
        conn.commit()
        conn.close()
        d = db.Database(self.path, key=KEY)
        self.assertEqual(d._conn.execute("SELECT key FROM todos").fetchone()[0], "stara-zprava")
        self.assertIsNone(d.unreadable_backup)
        self.assertFalse(self.path.read_bytes().startswith(db.PLAIN_HEADER))
        self.assertFalse(self.path.with_name("m.db.enc").exists())

    def test_wrong_key_sets_database_aside(self):
        db.Database(self.path, key=KEY)._conn.close()
        d = db.Database(self.path, key=bytes(32))
        self.assertTrue(d.unreadable_backup.exists())
        self.assertTrue(d.unreadable_backup.name.startswith("m.db.unreadable-"))
        self.assertIsNotNone(d._conn.execute("SELECT 1 FROM meta").fetchone())  # nová, prázdná databáze


class KeySourceTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_file_key_is_stable_and_combined_with_code_half(self):
        with mock.patch.dict(os.environ, {"MAILER_DATA": str(self.dir)}):
            k1, k2 = dbkey.get_key(self.dir), dbkey.get_key(self.dir)
        self.assertEqual(k1, k2)
        self.assertEqual(len(k1), 32)
        self.assertNotEqual(k1, (self.dir / dbkey.KEY_FILE).read_bytes())  # soubor sám klíčem není

    def test_installed_version_uses_keyring(self):
        vault = {}
        kr = mock.Mock(get_password=lambda s, n: vault.get((s, n)),
                       set_password=lambda s, n, v: vault.__setitem__((s, n), v))
        env = {k: v for k, v in os.environ.items() if k != "MAILER_DATA"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(dbkey.store, "KEYRING_OK", True), \
                mock.patch.object(dbkey.store, "keyring", kr), mock.patch.object(dbkey.store, "portable_dir",
                                                                                lambda: None):
            k1, k2 = dbkey.get_key(self.dir), dbkey.get_key(self.dir)
        self.assertEqual(k1, k2)
        self.assertEqual(list(vault), [(dbkey.store.SERVICE, dbkey.KEYRING_ENTRY)])
        self.assertFalse((self.dir / dbkey.KEY_FILE).exists())

    def test_portable_uses_file_even_with_keyring(self):
        kr = mock.Mock()
        with mock.patch.object(dbkey.store, "KEYRING_OK", True), mock.patch.object(dbkey.store, "keyring", kr), \
                mock.patch.object(dbkey.store, "portable_dir", lambda: self.dir):
            dbkey.get_key(self.dir)
        kr.get_password.assert_not_called()
        self.assertTrue((self.dir / dbkey.KEY_FILE).exists())


if __name__ == "__main__":
    unittest.main()
