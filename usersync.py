"""Synchronizace uživatelských dat mezi počítači.

Co se synchronizuje (sekce): účty (bez hesel), nastavení (kromě nastavení počítače), pravidla Notifikací,
Nedůležitých a Spamu, složky aplikace a jejich pravidla, ToDo, tag Vyřešený úkol, ruční zařazení zpráv,
odložené zprávy a naučený bayesovský filtr. Cache pošty (mailer.db) zůstává na každém počítači.

Jak se slučuje: každý záznam má stabilní klíč (stejný na všech počítačích – účty se neodkazují místním id, ale
schránkou, store.account_ref) a razítko poslední změny. Razítka dávají hybridní hodiny (HLC): čas počítače
v ms + počítadlo + id počítače. Změna udělaná po převzetí cizí změny má vždy vyšší razítko, i když hodiny počítače
jdou pozadu. Smazání se pamatuje jako „náhrobek“. Při importu vyhrává u každého záznamu vyšší razítko
(last-writer-wins), takže výsledek nezávisí na pořadí ani opakování importů a všechny počítače se shodnou.
Záznam, který tu zatím nejde použít (složka účtu, který tu ještě není), se přeskočí a vezme se při příštím importu.

Změny zapisují dočasné triggery SQLite na tabulkách userdata.db (sync_state), takže se zachytí každá změna
z kterékoli části aplikace. Během importu jsou vypnuté (převzatá změna se neposílá zpátky jako vlastní).
Účty jsou v accounts.json: hlásí je store.AccountStore.on_change.

Přenosový soubor je databáze SQLCipher (AES-256, HMAC-SHA512 každé stránky) zašifrovaná klíčem pluginu –
bez klíče ho nejde přečíst ani nepozorovaně změnit. Hesla a tokeny se nepřenášejí nikdy."""

import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path

import bayes
import db as db_module
import store as store_module

log = logging.getLogger("mailer.usersync")

FORMAT = 1
ZERO = "0000000000000.000000."          # razítko dat, která existovala před zapnutím sledování (prohrají)
STAMP_RE = re.compile(r"^\d{13}\.\d{6}\.[0-9a-f]{12}$")
FUTURE = 24 * 3600 * 1000              # ms: razítko víc v budoucnosti je chybné (pokazilo by hodiny)
CHANGED_DELAY = 3.0                    # s: událost user_data_changed až po chvíli klidu
SECTIONS = ("accounts", "settings", "user_folders", "folder_rules", "category_rules", "spam_rules", "todos",
            "resolved", "marks", "snoozes", "bayes")   # pořadí importu (složky před pravidly…)

# sekce v tabulkách userdata.db: (sekce, tabulka, podmínka, klíč, sledované sloupce u UPDATE); {r} = NEW / OLD
TRACKED = (
    ("settings", "settings", "{r}.key NOT IN ('" + "','".join(db_module.LOCAL_SETTINGS) + "')", "{r}.key", None),
    ("category_rules", "category_rules", "1",
     "json_array({r}.category, {r}.sender, {r}.recipient, {r}.subject)",
     ("category", "sender", "recipient", "subject", "subject_exact")),
    ("spam_rules", "spam_rules", "{r}.kind='rule'", "{r}.value",
     ("kind", "value", "sender", "recipient", "subject", "subject_exact")),
    ("user_folders", "user_folders", "1", "{r}.name", ("name", "account_id", "imap_name", "mark_read", "auto_sort")),
    ("folder_rules", "user_folder_rules", "{r}.kind='rule'", "{r}.value",
     ("kind", "value", "folder_id", "after_read", "sender", "recipient", "subject", "subject_exact")),
    ("todos", "todos", "1", "{r}.key", None),
    ("resolved", "resolved", "1", "{r}.key", None),
    ("marks", "message_marks", "1", "{r}.key", ("key", "category")),
    ("snoozes", "snoozes", "1", "json_array({r}.account_id, {r}.folder, {r}.uid)",
     ("account_id", "folder", "uid", "message_id", "until")),
    ("bayes", "bf_trained", "1", "{r}.key", ("key", "cls", "tokens")),
)

# weak=1: posudek, který aplikace odvodila sama (automatické učení filtru, bayes.train(auto=True)). Při sporu
# prohraje s každým záznamem od uživatele bez ohledu na čas, mezi sebou rozhoduje čas (viz _rank).
STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS ud.sync_state(
    section TEXT NOT NULL, key TEXT NOT NULL, stamp TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
    weak INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(section, key));
CREATE INDEX IF NOT EXISTS ud.ix_sync_state_stamp ON sync_state(stamp);
CREATE TEMP TABLE IF NOT EXISTS sync_mute(x);
CREATE TEMP TABLE IF NOT EXISTS sync_auto(x);
"""


def _rank(version):
    """Pořadí verzí záznamu pro last-writer-wins: posudek uživatele vždy před automatickým, pak podle razítka.
    Je to úplné uspořádání stejné na všech počítačích, takže se počítače vždy shodnou."""
    stamp, weak = version
    return (0 if weak else 1, stamp)


class SyncError(ValueError):
    """Přenosový soubor nejde použít (špatný klíč, poškozený, novější formát) – text pro autora pluginu."""


class _Skip(Exception):
    """Záznam tu zatím nejde použít (zkusí se znovu při příštím importu)."""


def _sql_str(s):
    return "'" + s.replace("'", "''") + "'"


def _jkey(*parts) -> str:
    return json.dumps(list(parts), ensure_ascii=False, separators=(",", ":"))


def _jparts(key, n):
    try:
        parts = json.loads(key)
    except ValueError:
        raise _Skip("invalid key")
    if not isinstance(parts, list) or len(parts) != n:
        raise _Skip("invalid key")
    return parts


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class Clock:
    """Hybridní logické hodiny: razítka „ms.počítadlo.id počítače“ rostou vždy, i po převzetí cizího razítka."""

    def __init__(self, device, last=None):
        self.device = device
        self._lock = threading.Lock()
        self._ms, self._n = 0, 0
        if last:
            self.observe(last)

    def now(self) -> str:
        with self._lock:
            wall = int(time.time() * 1000)
            if wall > self._ms:
                self._ms, self._n = wall, 0
            else:
                self._n += 1
                if self._n > 999999:  # víc změn za jednu ms, než se vejde: posunout čas
                    self._ms, self._n = self._ms + 1, 0
            return f"{self._ms:013d}.{self._n:06d}.{self.device}"

    def observe(self, stamp):
        ms, n = int(stamp[:13]), int(stamp[14:20])
        with self._lock:
            if (ms, n) > (self._ms, self._n):
                self._ms, self._n = ms, n


class UserSync:
    """Sledování změn uživatelských dat jedné databáze (db.Database), export a import."""

    def __init__(self, database):
        self.db = database
        self.on_changed = None        # zavolá se po chvíli klidu po místní změně (událost pro pluginy)
        self._store = None            # účty (attach_store)
        self._timer = None
        c = database._conn
        with database._lock:
            c.executescript(STATE_SCHEMA)
            if "weak" not in {r[1] for r in c.execute("PRAGMA ud.table_info(sync_state)")}:
                c.execute("ALTER TABLE ud.sync_state ADD COLUMN weak INTEGER NOT NULL DEFAULT 0")
            self.device = self._device()
            last = c.execute("SELECT MAX(stamp) FROM sync_state").fetchone()[0]
            self.clock = Clock(self.device, last if last and STAMP_RE.match(last) else None)
            c.create_function("nm_sync_stamp", 0, self._stamp)
            for sql in self._trigger_sql():
                c.execute(sql)
            self._backfill()

    # -------------------------------------------------------------- sledování změn

    def _device(self) -> str:
        """Id tohoto počítače (náhodné, v cache – zkopírovaná uživatelská data ho nepřenesou)."""
        row = self.db._conn.execute("SELECT value FROM main.meta WHERE key='sync_device'").fetchone()
        if row and re.match(r"^[0-9a-f]{12}$", str(row[0])):
            return row[0]
        device = secrets.token_hex(6)
        self.db._conn.execute("INSERT OR REPLACE INTO main.meta VALUES('sync_device', ?)", (device,))
        return device

    def _stamp(self):
        """Razítko místní změny (volají triggery). Naplánuje událost o změně."""
        self._schedule_changed()
        return self.clock.now()

    def _schedule_changed(self):
        if self.on_changed is None:
            return
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(CHANGED_DELAY, self._fire_changed)
        self._timer.daemon = True
        self._timer.start()

    def _fire_changed(self):
        try:
            if self.on_changed is not None:
                self.on_changed()
        except Exception:
            log.exception("Hlášení změny uživatelských dat selhalo")

    @staticmethod
    def _trigger_sql():
        mute = "NOT EXISTS (SELECT 1 FROM temp.sync_mute)"
        # UPSERT, ne INSERT OR REPLACE: konfliktní pravidlo vnějšího příkazu (např. INSERT OR IGNORE v aplikaci)
        # by přebilo OR REPLACE uvnitř triggeru
        put = "INSERT INTO sync_state(section, key, stamp, deleted, weak) "
        up = (" ON CONFLICT(section, key) DO UPDATE SET stamp=excluded.stamp, deleted=excluded.deleted, "
              "weak=excluded.weak")
        auto = "EXISTS (SELECT 1 FROM temp.sync_auto)"  # změnu dělá automatické učení (bayes.train(auto=True))
        for section, table, cond, key, cols in TRACKED:
            sec = _sql_str(section)
            new_c, old_c = cond.format(r="NEW"), cond.format(r="OLD")
            new_k, old_k = key.format(r="NEW"), key.format(r="OLD")
            yield (f"CREATE TEMP TRIGGER IF NOT EXISTS nm_sync_{table}_i AFTER INSERT ON ud.{table} "
                   f"WHEN ({new_c}) AND {mute} BEGIN {put}VALUES({sec}, {new_k}, nm_sync_stamp(), 0, {auto}){up}; END")
            yield (f"CREATE TEMP TRIGGER IF NOT EXISTS nm_sync_{table}_d AFTER DELETE ON ud.{table} "
                   f"WHEN ({old_c}) AND {mute} BEGIN {put}VALUES({sec}, {old_k}, nm_sync_stamp(), 1, {auto}){up}; END")
            of = f" OF {', '.join(cols)}" if cols else ""
            yield (f"CREATE TEMP TRIGGER IF NOT EXISTS nm_sync_{table}_u AFTER UPDATE{of} ON ud.{table} WHEN {mute} BEGIN "
                   f"{put}SELECT {sec}, {old_k}, nm_sync_stamp(), 1, {auto} WHERE ({old_c}) AND NOT (({new_c}) AND {old_k} IS {new_k}){up}; "
                   f"{put}SELECT {sec}, {new_k}, nm_sync_stamp(), 0, {auto} WHERE ({new_c}){up}; END")
        # přejmenování složky: pravidla a naučené zprávy odkazují na složku názvem – poslat je znovu (druh
        # záznamu – ruční / automatický – zůstává)
        put = "INSERT INTO sync_state(section, key, stamp, deleted) "
        up = " ON CONFLICT(section, key) DO UPDATE SET stamp=excluded.stamp, deleted=excluded.deleted"
        yield (f"CREATE TEMP TRIGGER IF NOT EXISTS nm_sync_folder_rename AFTER UPDATE OF name ON ud.user_folders "
               f"WHEN OLD.name IS NOT NEW.name AND {mute} BEGIN "
               f"{put}SELECT 'folder_rules', value, nm_sync_stamp(), 0 FROM user_folder_rules "
               f"WHERE folder_id=NEW.id AND kind='rule'{up}; "
               f"{put}SELECT 'bayes', key, nm_sync_stamp(), 0 FROM bf_trained WHERE cls='folder:' || NEW.id{up}; END")

    def _backfill(self):
        """Záznamy, které vznikly dřív, než je sledování zachytilo (předchozí verze, nová sekce): razítko ZERO,
        takže při sporu prohrají s každou skutečnou změnou, ale chybějící záznamy si počítače doplní."""
        zero = ZERO + self.device
        c = self.db._conn
        for section, table, cond, key, _ in TRACKED:
            flag = f"backfill:{section}"
            if c.execute("SELECT 1 FROM ud.user_meta WHERE key=?", (flag,)).fetchone():
                continue
            c.execute(f"INSERT OR IGNORE INTO sync_state(section, key, stamp, deleted) "
                      f"SELECT ?, {key.format(r='t')}, ?, 0 FROM ud.{table} t WHERE {cond.format(r='t')}",
                      (section, zero))
            c.execute("INSERT INTO ud.user_meta VALUES(?, '1')", (flag,))

    def attach_store(self, store):
        """Účty (accounts.json): hlášení změn ze store a jednorázové doplnění stávajících účtů."""
        store.on_change = self._accounts_changed
        self._store = store
        with self.db._lock:
            c = self.db._conn
            if not c.execute("SELECT 1 FROM ud.user_meta WHERE key='backfill:accounts'").fetchone():
                c.executemany("INSERT OR IGNORE INTO sync_state(section, key, stamp, deleted) VALUES('accounts', ?, ?, 0)",
                              [(store_module.account_ref(a), ZERO + self.device) for a in store.list_public()])
                c.execute("INSERT INTO ud.user_meta VALUES('backfill:accounts', '1')")

    def _accounts_changed(self, removed, present):
        """Změna účtů uživatelem (import účty mění přes apply_synced / delete(synced=True), ty se nehlásí)."""
        with self.db._lock:
            c = self.db._conn
            for ref, deleted in [(r, 1) for r in removed] + [(r, 0) for r in present]:
                c.execute("INSERT OR REPLACE INTO sync_state(section, key, stamp, deleted) "
                          "VALUES('accounts', ?, ?, ?)", (ref, self._stamp(), deleted))
            if not (removed and present):
                return
            # změnil se odkaz účtu (přihlašovací jméno / IMAP server): jiné počítače starý účet smažou a založí
            # nový, takže jim záznamy, které na účet odkazují, musí přijít znovu s novým odkazem – jinak by
            # složky aplikace dál mířily na smazaný účet
            ids = [a["id"] for a in self._store.list_public() if store_module.account_ref(a) in present]
            put = ("INSERT INTO sync_state(section, key, stamp, deleted) SELECT {sec}, {key}, nm_sync_stamp(), 0 "
                   "FROM {table} WHERE account_id=? ON CONFLICT(section, key) DO UPDATE SET stamp=excluded.stamp, "
                   "deleted=excluded.deleted")
            for acc_id in ids:
                c.execute(put.format(sec="'user_folders'", key="name", table="user_folders"), (acc_id,))
                c.execute(put.format(sec="'snoozes'", key="json_array(account_id, folder, uid)", table="snoozes"),
                          (acc_id,))

    # -------------------------------------------------------------- export

    def export(self, dest, key, accounts, since=None, app_version="", sections=None) -> str:
        """Zapíše do souboru dest (zašifrovaného klíčem key, 32 bajtů) záznamy změněné po kurzoru since
        (None = všechny, včetně náhrobků). Vrací kurzor pro příští přírůstkový export."""
        if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
            raise SyncError("key must be 32 bytes")
        if since is not None and (not isinstance(since, str) or not STAMP_RE.match(since)):
            raise SyncError("since must be a cursor returned by export")
        sections = tuple(SECTIONS if sections is None else sections)
        if not sections or any(s not in SECTIONS for s in sections):
            raise SyncError("sections must contain known user data groups")
        ref_of = {a["id"]: store_module.account_ref(a) for a in accounts}
        by_ref = {store_module.account_ref(a): a for a in accounts}
        out = []
        with self.db._lock:
            c = self.db._conn
            marks = ",".join("?" for _ in sections)
            rows = c.execute(f"SELECT section, key, stamp, deleted, weak FROM sync_state "
                             f"WHERE stamp > ? AND section IN ({marks}) ORDER BY stamp",
                             (since or "", *sections)).fetchall()
            folders = {str(r[0]): r[1] for r in c.execute("SELECT id, name FROM user_folders")}
            for section, local_key, stamp, deleted, weak in rows:
                try:
                    gkey = self._global_key(section, local_key, ref_of)
                    value = None if deleted else self._value(c, section, local_key, ref_of, by_ref, folders)
                except (_Skip, ValueError):
                    continue
                if not deleted and value is None:
                    continue  # záznam mezitím zmizel bez náhrobku (nemělo by nastat)
                out.append((section, gkey, stamp, int(deleted),
                            None if deleted else json.dumps(value, ensure_ascii=False), int(weak)))
        cursor = max((r[2] for r in rows), default=since or ZERO + self.device)
        _write_file(Path(dest), bytes(key), out, {"format": str(FORMAT), "app_version": app_version,
                                                  "device": self.device, "created": str(time.time()),
                                                  "cursor": cursor})
        return cursor

    @staticmethod
    def _global_key(section, key, ref_of):
        if section == "snoozes":
            acc, folder, uid = _jparts(key, 3)
            if acc not in ref_of:
                raise _Skip("unknown account")
            return _jkey(ref_of[acc], folder, uid)
        return key

    @staticmethod
    def _value(c, section, key, ref_of, by_ref, folders):
        """Hodnota záznamu pro jiné počítače (None = záznam tu není)."""
        one = lambda sql, *p: c.execute(sql, p).fetchone()  # noqa: E731
        if section == "accounts":
            acc = by_ref.get(key)
            return None if acc is None else {k: acc.get(k) for k in store_module.FIELDS}
        if section == "settings":
            r = one("SELECT value FROM settings WHERE key=?", key)
            return None if r is None else json.loads(r[0])
        if section == "category_rules":
            cat, sender, recipient, subject = _jparts(key, 4)
            r = one("SELECT subject_exact, created FROM category_rules WHERE category=? AND sender=? AND recipient=? "
                    "AND subject=?", cat, sender, recipient, subject)
            return None if r is None else {"subject_exact": bool(r[0]), "created": r[1]}
        if section == "spam_rules":
            r = one("SELECT sender, recipient, subject, subject_exact, created FROM spam_rules "
                    "WHERE kind='rule' AND value=?", key)
            return None if r is None else {"sender": r[0], "recipient": r[1], "subject": r[2],
                                           "subject_exact": bool(r[3]), "created": r[4]}
        if section == "user_folders":
            r = one("SELECT account_id, imap_name, mark_read, auto_sort, created FROM user_folders WHERE name=?", key)
            return None if r is None else {"account": ref_of.get(r[0]), "imap_name": r[1], "mark_read": bool(r[2]),
                                           "auto_sort": bool(r[3]), "created": r[4]}
        if section == "folder_rules":
            r = one("SELECT f.name, r.sender, r.recipient, r.subject, r.subject_exact, r.after_read, r.created "
                    "FROM user_folder_rules r JOIN user_folders f ON f.id=r.folder_id "
                    "WHERE r.kind='rule' AND r.value=?", key)
            return None if r is None else {"folder": r[0], "sender": r[1], "recipient": r[2], "subject": r[3],
                                           "subject_exact": bool(r[4]), "after_read": bool(r[5]), "created": r[6]}
        if section in ("todos", "resolved"):
            r = one(f"SELECT created FROM {section} WHERE key=?", key)
            return None if r is None else {"created": r[0]}
        if section == "marks":
            r = one("SELECT category, created FROM message_marks WHERE key=?", key)
            return None if r is None else {"category": r[0], "created": r[1]}
        if section == "snoozes":
            acc, folder, uid = _jparts(key, 3)
            r = one("SELECT message_id, until FROM snoozes WHERE account_id=? AND folder=? AND uid=?", acc, folder, uid)
            return None if r is None else {"message_id": r[0], "until": r[1]}
        if section == "bayes":
            r = one("SELECT cls, tokens, created FROM bf_trained WHERE key=?", key)
            if r is None:
                return None
            cls = r[0]
            if cls.startswith("folder:"):
                name = folders.get(cls[7:])
                if name is None:
                    raise _Skip("folder no longer exists")
                cls = "folder:" + name
            return {"cls": cls, "tokens": json.loads(r[1] or "[]"), "created": r[2]}
        raise _Skip("unknown section")

    # -------------------------------------------------------------- import

    def import_(self, src, key, accounts_api, sections=None) -> dict:
        """Sloučí záznamy ze souboru src (zašifrovaného klíčem key). accounts_api: objekt aplikace se store
        a funkcemi account_saved(id) / account_deleted(id). Vrací souhrn (viz docs/plugins.md)."""
        sections = tuple(SECTIONS if sections is None else sections)
        if not sections or any(s not in SECTIONS for s in sections):
            raise SyncError("sections must contain known user data groups")
        allowed = set(sections)
        header, records = _read_file(Path(src), key)
        limit = f"{int(time.time() * 1000) + FUTURE:013d}"
        summary = {"applied": 0, "unchanged": 0, "skipped": [], "device": header.get("device"),
                   "app_version": header.get("app_version")}
        by_section = {s: [] for s in SECTIONS}
        for section, gkey, stamp, deleted, value, weak in records:
            if section not in by_section or section not in allowed:
                continue  # sekce z novější verze aplikace
            if not (isinstance(gkey, str) and isinstance(stamp, str) and STAMP_RE.match(stamp) and stamp[:13] <= limit):
                summary["skipped"].append({"section": section, "key": gkey, "reason": "invalid stamp"})
                continue
            if deleted and section == "user_folders" and not {"folder_rules", "bayes"} <= allowed:
                summary["skipped"].append({"section": section, "key": gkey,
                                           "reason": "deleting a folder also requires folder_rules and bayes"})
                continue
            if deleted and section == "accounts" and "snoozes" not in allowed:
                summary["skipped"].append({"section": section, "key": gkey,
                                           "reason": "deleting an account also requires snoozes"})
                continue
            if section == "settings" and (gkey not in db_module.DEFAULT_SETTINGS or gkey in db_module.LOCAL_SETTINGS):
                summary["skipped"].append({"section": section, "key": gkey, "reason": "unknown or local setting"})
                continue
            if not deleted:
                try:
                    value = json.loads(value)
                except (TypeError, ValueError, RecursionError):
                    summary["skipped"].append({"section": section, "key": gkey, "reason": "invalid value"})
                    continue
            by_section[section].append((gkey, (stamp, weak is not None and weak != 0), bool(deleted), value))

        effects = {"settings": {}, "new_category_rules": [], "accounts": [], "deleted_accounts": []}
        self._import_accounts(by_section.pop("accounts"), accounts_api, summary, effects)
        ref_to_id = {store_module.account_ref(a): a["id"] for a in accounts_api.store.list_public()}

        def tx(c):
            c.execute("INSERT INTO temp.sync_mute VALUES(1)")
            try:
                for section in SECTIONS[1:]:
                    for gkey, version, deleted, value in by_section[section]:
                        self._import_one(c, section, gkey, version, deleted, value, ref_to_id, summary, effects)
                for rid in effects["new_category_rules"]:  # jako nové pravidlo v aplikaci: zařadit i doručenou poštu
                    c.execute("INSERT OR IGNORE " + db_module._PLACE_SQL.format(where="r.id=?"), (time.time(), rid))
            finally:
                c.execute("DELETE FROM temp.sync_mute")
        self.db._tx(tx)
        for a in effects["accounts"]:
            accounts_api.account_saved(a)
        for a in effects["deleted_accounts"]:
            accounts_api.account_deleted(a)
        summary["settings"] = effects["settings"]
        return summary

    def _newer(self, c, section, key, version) -> bool:
        """Je příchozí záznam (version = (razítko, automatický?)) novější než místní stav?"""
        row = c.execute("SELECT stamp, weak FROM sync_state WHERE section=? AND key=?", (section, key)).fetchone()
        return row is None or _rank(version) > _rank((row[0], bool(row[1])))

    def _set_state(self, c, section, key, version, deleted):
        stamp, weak = version
        c.execute("INSERT OR REPLACE INTO sync_state(section, key, stamp, deleted, weak) VALUES(?, ?, ?, ?, ?)",
                  (section, key, stamp, int(deleted), int(weak)))
        self.clock.observe(stamp)

    def _import_accounts(self, records, api, summary, effects):
        for ref, version, deleted, value in records:
            with self.db._lock:
                newer = self._newer(self.db._conn, "accounts", ref, version)
            if not newer:
                summary["unchanged"] += 1
                continue
            local = api.store.find_by_ref(ref)
            try:
                if deleted:
                    if local:
                        api.store.delete(local, synced=True)
                        effects["deleted_accounts"].append(local)
                else:
                    acc = _account(value)
                    if store_module.account_ref(acc) != ref:
                        raise _Skip("key does not match the account")
                    effects["accounts"].append(api.store.apply_synced(local, acc))
            except _Skip as e:
                summary["skipped"].append({"section": "accounts", "key": ref, "reason": str(e)})
                continue
            with self.db._lock:
                self._set_state(self.db._conn, "accounts", ref, version, deleted)
            summary["applied"] += 1

    def _import_one(self, c, section, gkey, version, deleted, value, ref_to_id, summary, effects):
        try:
            key = self._local_key(section, gkey, ref_to_id)
            if not self._newer(c, section, key, version):
                summary["unchanged"] += 1
                return
            c.execute("SAVEPOINT nm_sync_record")  # chyba jednoho záznamu nevrátí ostatní
            try:
                if deleted:
                    self._delete(c, section, key)
                else:
                    if not isinstance(value, dict) and section != "settings":
                        raise _Skip("invalid value")
                    self._put(c, section, key, value, ref_to_id, effects)
                c.execute("RELEASE nm_sync_record")
            except BaseException:
                c.execute("ROLLBACK TO nm_sync_record")
                c.execute("RELEASE nm_sync_record")
                raise
        except _Skip as e:
            summary["skipped"].append({"section": section, "key": gkey, "reason": str(e)})
            return
        except (db_module.sqlite3.IntegrityError, ValueError, KeyError, TypeError) as e:
            summary["skipped"].append({"section": section, "key": gkey, "reason": f"{type(e).__name__}: {e}"})
            return
        self._set_state(c, section, key, version, deleted)
        summary["applied"] += 1

    @staticmethod
    def _local_key(section, gkey, ref_to_id):
        if section == "snoozes":
            ref, folder, uid = _jparts(gkey, 3)
            if ref not in ref_to_id:
                raise _Skip("unknown account")
            if not (isinstance(folder, str) and folder and isinstance(uid, int) and not isinstance(uid, bool)):
                raise _Skip("invalid key")
            return _jkey(ref_to_id[ref], folder, uid)
        return gkey

    def _delete(self, c, section, key):
        if section == "settings":
            c.execute("DELETE FROM settings WHERE key=?", (key,))
        elif section == "category_rules":
            c.execute("DELETE FROM category_rules WHERE category=? AND sender=? AND recipient=? AND subject=?",
                      _jparts(key, 4))
        elif section == "spam_rules":
            c.execute("DELETE FROM spam_rules WHERE kind='rule' AND value=?", (key,))
        elif section == "user_folders":
            row = c.execute("SELECT id FROM user_folders WHERE name=?", (key,)).fetchone()
            if row:
                fid = row[0]
                c.execute("DELETE FROM user_folder_rules WHERE folder_id=?", (fid,))
                c.execute("DELETE FROM user_folders WHERE id=?", (fid,))
                # třída filtru smazané složky (naučené zprávy jiné složky přijdou jako vlastní záznamy)
                for (k,) in c.execute("SELECT key FROM bf_trained WHERE cls=?", (f"folder:{fid}",)).fetchall():
                    bayes.remove_trained(c, k)
                c.execute("DELETE FROM bf_tokens WHERE cls=?", (f"folder:{fid}",))
                c.execute("DELETE FROM bf_auto WHERE target=?", (f"folder:{fid}",))
        elif section == "folder_rules":
            c.execute("DELETE FROM user_folder_rules WHERE kind='rule' AND value=?", (key,))
        elif section in ("todos", "resolved"):
            c.execute(f"DELETE FROM {section} WHERE key=?", (key,))
        elif section == "marks":
            c.execute("DELETE FROM message_marks WHERE key=?", (key,))
        elif section == "snoozes":
            c.execute("DELETE FROM snoozes WHERE account_id=? AND folder=? AND uid=?", _jparts(key, 3))
        elif section == "bayes":
            bayes.remove_trained(c, key)

    def _put(self, c, section, key, v, ref_to_id, effects):
        created = v.get("created") if isinstance(v, dict) and _num(v.get("created")) else time.time()
        if section == "settings":
            if key in db_module.LOCAL_SETTINGS or key not in db_module.DEFAULT_SETTINGS:
                raise _Skip("unknown setting")
            if not db_module.Database.valid_setting(key, v):
                raise _Skip("invalid value")
            if key == "language" and v:
                import i18n
                if v not in {lang["code"] for lang in i18n.languages()}:
                    raise _Skip("language not installed")
            c.execute("INSERT OR REPLACE INTO settings VALUES(?, ?)", (key, json.dumps(v)))
            effects["settings"][key] = v
        elif section == "category_rules":
            cat, sender, recipient, subject = _jparts(key, 4)
            if cat not in db_module.CATEGORIES or not all(isinstance(x, str) and len(x) <= 500 and x == x.lower()
                                                          for x in (sender, recipient, subject)) \
                    or not (sender or recipient or subject):
                raise _Skip("invalid rule")
            exact = int(bool(v.get("subject_exact")) and bool(subject))
            row = c.execute("SELECT id FROM category_rules WHERE category=? AND sender=? AND recipient=? AND subject=?",
                            (cat, sender, recipient, subject)).fetchone()
            if row:
                c.execute("UPDATE category_rules SET subject_exact=? WHERE id=?", (exact, row[0]))
            else:
                cur = c.execute("INSERT INTO category_rules(category, sender, recipient, subject, created, subject_exact) "
                                "VALUES(?, ?, ?, ?, ?, ?)", (cat, sender, recipient, subject, created, exact))
                effects["new_category_rules"].append(cur.lastrowid)
        elif section == "spam_rules":
            conds = db_module.norm_conds(v)
            if db_module.rule_key(conds) != key:
                raise _Skip("key does not match the rule")
            c.execute("INSERT OR IGNORE INTO spam_rules(kind, value, created, sender, recipient, subject, subject_exact) "
                      "VALUES('rule', ?, ?, ?, ?, ?, ?)", (key, created, *(conds[k] for k in db_module.COND_FIELDS)))
        elif section == "user_folders":
            ref, imap_name = v.get("account"), v.get("imap_name")
            if not (key.strip() and len(key) <= 60 and isinstance(imap_name, str) and imap_name and len(imap_name) <= 500):
                raise _Skip("invalid folder")
            if ref is not None and ref not in ref_to_id:
                raise _Skip("unknown account")
            values = (None if ref is None else ref_to_id[ref], imap_name, int(bool(v.get("mark_read"))),
                      int(bool(v.get("auto_sort"))))
            row = c.execute("SELECT id FROM user_folders WHERE name=?", (key,)).fetchone()
            if row:
                c.execute("UPDATE user_folders SET account_id=?, imap_name=?, mark_read=?, auto_sort=? WHERE id=?",
                          (*values, row[0]))
            else:
                c.execute("INSERT INTO user_folders(name, account_id, imap_name, mark_read, auto_sort, created, "
                          "after_read) VALUES(?, ?, ?, ?, ?, ?, 0)", (key, *values, created))
        elif section == "folder_rules":
            row = c.execute("SELECT id FROM user_folders WHERE name=?", (v.get("folder"),)).fetchone()
            if row is None:
                raise _Skip("unknown folder")
            conds = db_module.norm_conds(v)
            if db_module.rule_key(conds) != key:
                raise _Skip("key does not match the rule")
            c.execute("""INSERT INTO user_folder_rules(folder_id, kind, value, created, after_read,
                                                       sender, recipient, subject, subject_exact)
                         VALUES(?, 'rule', ?, ?, ?, ?, ?, ?, ?)
                         ON CONFLICT(kind, value) DO UPDATE SET folder_id=excluded.folder_id,
                                                                after_read=excluded.after_read""",
                      (row[0], key, created, int(bool(v.get("after_read"))), *(conds[k] for k in db_module.COND_FIELDS)))
        elif section in ("todos", "resolved"):
            if not key or len(key) > 2000:
                raise _Skip("invalid key")
            c.execute(f"INSERT OR REPLACE INTO {section}(key, created) VALUES(?, ?)", (key, created))
        elif section == "marks":
            if not key or len(key) > 2000 or v.get("category") not in db_module.MARKS:
                raise _Skip("invalid mark")
            c.execute("INSERT OR REPLACE INTO message_marks(key, category, created) VALUES(?, ?, ?)",
                      (key, v["category"], created))
        elif section == "snoozes":
            acc, folder, uid = _jparts(key, 3)
            mid = v.get("message_id")
            if not _num(v.get("until")) or len(folder) > 1000:
                raise _Skip("invalid snooze")
            c.execute("INSERT OR REPLACE INTO snoozes VALUES(?, ?, ?, ?, ?)",
                      (acc, folder, uid, mid if isinstance(mid, str) else None, v["until"]))
        elif section == "bayes":
            cls, tokens = v.get("cls"), v.get("tokens")
            if len(key) > 2000 or not (isinstance(tokens, list) and len(tokens) <= 5000
                    and all(isinstance(t, str) and len(t) <= 200 for t in tokens)) or not isinstance(cls, str):
                raise _Skip("invalid record")
            if cls.startswith("folder:"):
                row = c.execute("SELECT id FROM user_folders WHERE name=?", (cls[7:],)).fetchone()
                if row is None:
                    raise _Skip("unknown folder")
                cls = f"folder:{row[0]}"
            elif cls not in (bayes.SPAM, bayes.INBOX, *db_module.CATEGORIES):
                raise _Skip("unknown class")
            bayes.store_trained(c, key, cls, tokens, created)
        else:
            raise _Skip("unknown section")


def _account(v) -> dict:
    """Ověřené nastavení účtu z jiného počítače (stejně jako formulář účtu; účet Google má vždy servery Gmailu)."""
    if not isinstance(v, dict):
        raise _Skip("invalid account")
    data = {k: v.get(k) for k in store_module.FIELDS}
    if data.get("auth") == "oauth2":
        import google_oauth
        data.update(google_oauth.GMAIL_SERVERS)
    try:
        return store_module.normalize(data)
    except store_module.ValidationError as e:
        raise _Skip(str(e))


# ---------------------------------------------------------------------------------------------- soubor

def _key_clause(key):
    if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
        raise SyncError("key must be 32 bytes")
    return db_module._key_sql(bytes(key))


def _write_file(dest: Path, key: bytes, records, header):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    for p in (tmp, tmp.with_name(tmp.name + "-journal")):
        p.unlink(missing_ok=True)
    conn = db_module.sqlite3.connect(str(tmp), isolation_level=None)
    try:
        conn.execute(f"PRAGMA key = {_key_clause(key)}")
        conn.execute("BEGIN")
        conn.execute("CREATE TABLE header(name TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE records(section TEXT, key TEXT, stamp TEXT, deleted INTEGER, value TEXT, weak INTEGER, "
                     "PRIMARY KEY(section, key))")
        conn.executemany("INSERT INTO header VALUES(?, ?)", header.items())
        conn.executemany("INSERT OR REPLACE INTO records VALUES(?, ?, ?, ?, ?, ?)", records)
        conn.execute("COMMIT")
    finally:
        conn.close()
    os.replace(tmp, dest)


def _read_file(src: Path, key):
    clause = _key_clause(key)
    if not src.is_file():
        raise SyncError(f"{src} does not exist")
    # vlastní spojení bez funkcí aplikace; schéma souboru se nepovažuje za důvěryhodné
    conn = db_module.sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)
    try:
        conn.execute(f"PRAGMA key = {clause}")
        conn.execute("PRAGMA trusted_schema = OFF")
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"header", "records"} <= tables:
                raise SyncError("not a Norman Mail user data file")
            header = {str(n): str(v) for n, v in conn.execute("SELECT name, value FROM header")}
            fmt = int(header.get("format", "0"))
            if fmt < 1:
                raise SyncError("not a Norman Mail user data file")
            if fmt > FORMAT:
                raise SyncError(f"the file has format {fmt}, this application supports {FORMAT} – update it")
            cols = {r[1] for r in conn.execute("PRAGMA table_info(records)")}
            weak = "weak" if "weak" in cols else "0"
            records = conn.execute(f"SELECT section, key, stamp, deleted, value, {weak} FROM records").fetchall()
        except db_module.sqlite3.DatabaseError as e:
            raise SyncError(f"cannot read the file (wrong key or damaged file): {e}")
    except ValueError as e:
        raise e if isinstance(e, SyncError) else SyncError(str(e))
    finally:
        conn.close()
    return header, records


def derive_key(passphrase, salt) -> bytes:
    """32bajtový klíč z hesla (scrypt, n=2^15, r=8, p=1 – asi 32 MB paměti a desetiny sekundy)."""
    import hashlib
    if isinstance(passphrase, str):
        passphrase = passphrase.encode("utf-8")
    if isinstance(salt, str):
        salt = salt.encode("utf-8")
    if not isinstance(passphrase, bytes) or not passphrase:
        raise SyncError("passphrase must not be empty")
    if not isinstance(salt, bytes) or len(salt) < 8:
        raise SyncError("salt must be at least 8 bytes")
    return hashlib.scrypt(passphrase, salt=salt, n=2 ** 15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)
