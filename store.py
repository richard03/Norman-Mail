"""Úložiště nastavení účtů. Hesla jdou do systémové klíčenky (Správce pověření Windows, Klíčenka macOS)."""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path

try:
    import keyring
    from keyring.backends import fail as _fail, null as _null

    KEYRING_OK = not isinstance(keyring.get_keyring(), (_fail.Keyring, _null.Keyring))
except Exception:  # keyring není nainstalovaný nebo nemá backend
    keyring = None
    KEYRING_OK = False

SERVICE = "Mailer"  # neměnit (původní název aplikace): pod tímto jménem jsou uložená hesla


PORTABLE_MARKER = "portable.txt"  # leží-li vedle NormanMail.exe (NormanMail.app), data jsou přímo ve složce s ním
PORTABLE_LEGACY = "data"          # do verze 1.0.2 byla data portable verze v podsložce data


def portable_dir():
    """Složka portable verze (sestavená aplikace se souborem portable.txt vedle exe / vedle NormanMail.app),
    jinak None."""
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
        if sys.platform == "darwin":  # …/NormanMail.app/Contents/MacOS/NormanMail → složka s NormanMail.app
            import macos
            app = macos.bundle_path()
            base = app.parent if app else base
        if (base / PORTABLE_MARKER).exists():
            return base
    return None


def _migrate_portable(base: Path) -> Path:
    """Přesune data portable verze z dřívější podsložky data přímo do složky s exe. Vrací složku dat.

    Po automatické aktualizaci se nová verze spouští, zatímco stará se ještě ukončuje a může mít databázi
    otevřenou – proto se přesun chvíli zkouší znovu. Když se nepovede celý, vrátí se, co se už přesunulo,
    a aplikace tentokrát použije původní složku (přesun zkusí při dalším spuštění)."""
    old = base / PORTABLE_LEGACY
    if not old.is_dir() or (base / "accounts.json").exists() or (base / "mailer.db").exists():
        return base
    items = [p for p in old.iterdir() if not (base / p.name).exists()]
    moved = []
    deadline = time.monotonic() + 30
    for item in items:
        while True:
            try:
                item.rename(base / item.name)
                moved.append(item)
                break
            except OSError:
                if time.monotonic() > deadline:
                    for m in reversed(moved):
                        try:
                            (base / m.name).rename(m)
                        except OSError:
                            pass
                    return old
                time.sleep(0.5)
    try:
        old.rmdir()  # jen když je prázdná
    except OSError:
        pass
    return base


def _data_dir() -> Path:
    if os.environ.get("MAILER_DATA"):
        return Path(os.environ["MAILER_DATA"])
    if portable_dir():
        return _migrate_portable(portable_dir())
    if sys.platform == "darwin":  # verze pro macOS je nová, starý název Mailer nepotřebuje
        target = Path.home() / "Library" / "Application Support" / "NormanMail"
    else:
        appdata = Path(os.environ.get("APPDATA") or Path.home())
        old = appdata / "Mailer"  # do verze 1.1.0 (původní název aplikace): stávající instalace ji používají dál
        target = old if old.exists() else appdata / "NormanMail"
    legacy = Path(__file__).resolve().parent / "data"  # dřívější umístění vedle zdrojáků
    if not target.exists() and legacy.is_dir():
        shutil.copytree(legacy, target)
    return target


DATA_DIR = _data_dir()
FILE = DATA_DIR / "accounts.json"

FIELDS = ["name", "display_name", "email", "username", "imap_host", "imap_port", "imap_security",
          "smtp_host", "smtp_port", "smtp_security", "auth"]
REQUIRED = ["email", "imap_host", "imap_port", "smtp_host", "smtp_port"]
# Kam a pod jakým jménem se posílá heslo: při změně kteréhokoli z nich se uložené heslo nesmí použít.
LOGIN_FIELDS = ("username", "imap_host", "imap_port", "imap_security", "smtp_host", "smtp_port", "smtp_security")


def account_ref(acc) -> str:
    """Odkaz na schránku stejný na všech počítačích (místní id se liší): přihlašovací jméno a IMAP server."""
    user = str(acc.get("username") or acc.get("email") or "").strip().lower()
    return f"{user}|{str(acc.get('imap_host') or '').strip().lower()}"


def login_target(acc) -> tuple:
    return tuple(str(acc.get(k) or "").strip().lower() for k in LOGIN_FIELDS)


class ValidationError(Exception):
    pass


def normalize(data: dict) -> dict:
    acc = {k: str(data.get(k) or "").strip() for k in FIELDS}
    missing = [k for k in REQUIRED if not acc[k]]
    if missing:
        from i18n import t as tr  # store se načítá dřív než i18n (i18n z něj bere DATA_DIR)
        raise ValidationError(tr("err.requiredFields", fields=", ".join(missing)))
    if "@" not in acc["email"]:
        from i18n import t as tr
        raise ValidationError(tr("err.invalidEmail"))
    for k in ("imap_port", "smtp_port"):
        try:
            port = int(acc[k])
            if not 0 < port < 65536:
                raise ValueError
        except ValueError:
            from i18n import t as tr
            raise ValidationError(tr("err.invalidPort", port=acc[k]))
        acc[k] = port
    for k in ("imap_security", "smtp_security"):
        if acc[k] not in ("ssl", "starttls"):
            acc[k] = "ssl"
    if acc["auth"] not in ("password", "oauth2"):
        acc["auth"] = "password"
    acc["username"] = acc["username"] or acc["email"]
    acc["name"] = acc["name"] or acc["email"]
    return acc


class AccountStore:
    def __init__(self):
        self._lock = threading.RLock()
        self._accounts = json.loads(FILE.read_text("utf-8")) if FILE.exists() else []
        self._session_passwords = {}
        # on_change(removed_refs, present_refs): změna účtů uživatelem (synchronizace mezi počítači, usersync)
        self.on_change = None
        if any("password" in account for account in self._accounts):
            self._migrate_passwords()

    def _changed(self, before, after):
        if self.on_change is not None:
            self.on_change([r for r in before if r not in after], after)

    def _save(self, accounts):
        FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=FILE.parent, prefix=".accounts-", suffix=".tmp",
                                             encoding="utf-8", delete=False) as handle:
                tmp = Path(handle.name)
                json.dump(accounts, handle, indent=2, ensure_ascii=False)
            os.replace(tmp, FILE)
        except BaseException:
            if tmp is not None:
                with suppress(OSError):
                    tmp.unlink(missing_ok=True)
            raise
        self._accounts = accounts

    # --- hesla ---
    @staticmethod
    def _credential(acc):
        if not acc.get("password_in_keyring"):
            return None
        # Starší verze používaly společnou službu, nové položky mají vlastní název i ve Windows.
        revision = acc.get("credential_id")
        return (f"{SERVICE}/account/{revision}" if revision else SERVICE, acc["id"])

    def _get_password(self, acc):
        credential = self._credential(acc)
        if credential and keyring:
            try:
                return keyring.get_password(*credential) or ""
            except Exception:
                return ""
        return self._session_passwords.get(acc["id"], "")

    @staticmethod
    def _delete_credential(credential):
        if credential and keyring:
            try:
                keyring.delete_password(*credential)
            except Exception:
                pass  # položka už není připojená k žádnému účtu

    def _write_credential(self, record, password):
        # Nová položka zachová staré heslo, dokud není nová konfigurace uložená.
        record.update(password_in_keyring=True, credential_id=uuid.uuid4().hex)
        credential = self._credential(record)
        try:
            keyring.set_password(*credential, password)
        except Exception as e:
            self._delete_credential(credential)
            record.pop("credential_id")
            record["password_in_keyring"] = False
            from i18n import t as tr
            raise ValidationError(tr("err.keyringWrite")) from e
        return credential

    def _migrate_passwords(self):
        accounts = []
        credentials = []
        for account in self._accounts:
            record = account.copy()
            password = record.pop("password", "")
            if password and not record.get("password_in_keyring"):
                if KEYRING_OK:
                    try:
                        credentials.append(self._write_credential(record, password))
                    except ValidationError:
                        self._session_passwords[record["id"]] = password
                else:
                    self._session_passwords[record["id"]] = password
            accounts.append(record)
        try:
            self._save(accounts)
        except OSError:
            for credential in credentials:
                self._delete_credential(credential)
            raise

    # --- veřejné API ---
    def list_public(self):
        with self._lock:
            return [{k: a.get(k) for k in ["id"] + FIELDS} for a in self._accounts]

    def get(self, acc_id):
        with self._lock:
            acc = next((a for a in self._accounts if a["id"] == acc_id), None)
            if acc is None:
                return None
            full = dict(acc)
            full["password"] = self._get_password(full)
            return full

    def find_by_ref(self, ref):
        """Id účtu se stejnou schránkou (account_ref), nebo None."""
        with self._lock:
            return next((a["id"] for a in self._accounts if account_ref(a) == ref), None)

    def find_by_email(self, address):
        with self._lock:
            acc = next((a for a in self._accounts if a["email"].lower() == address.lower()), None)
        return self.get(acc["id"]) if acc else None

    def all(self):
        accounts = (self.get(a["id"]) for a in self.list_public())
        return [a for a in accounts if a is not None]  # účet mohl být mezitím smazán

    def save(self, acc_id, acc: dict, password: str, *, verified=None):
        """Vytvoří (acc_id=None) nebo aktualizuje účet. Vrací id."""
        with self._lock:
            old = next((a for a in self._accounts if a["id"] == acc_id), None)
            if acc_id is not None and old is None:
                from i18n import t as tr
                raise ValidationError(tr("err.accountMissing"))
            if verified is not None:
                if (old is None or login_target(old) != login_target(verified)
                        or old.get("auth") != verified.get("auth") or old.get("email") != verified.get("email")
                        or self._get_password(old) != verified["password"]):
                    from i18n import t as tr
                    raise ValidationError(tr("err.accountChanged"))
                acc = old  # změna hesla ponechá případné souběžné úpravy názvu účtu
            new_id = acc_id or uuid.uuid4().hex[:12]
            record = {"id": new_id, **{k: acc[k] for k in FIELDS}, "password_in_keyring": False}
            new_credential = self._write_credential(record, password) if KEYRING_OK and password else None
            accounts = [record if a is old else a for a in self._accounts] if old else [*self._accounts, record]
            try:
                self._save(accounts)
            except OSError as e:
                self._delete_credential(new_credential)
                from i18n import t as tr
                raise ValidationError(tr("err.accountWrite")) from e
            if new_credential or not password:
                self._session_passwords.pop(new_id, None)
            else:
                self._session_passwords[new_id] = password
            if old:
                self._delete_credential(self._credential(old))
            before = [account_ref(old)] if old else []
        if verified is None:
            self._changed(before, [account_ref(acc)])
        return new_id

    def apply_synced(self, acc_id, acc: dict):
        """Účet z jiného počítače (synchronizace): vytvoří ho bez hesla (acc_id=None), nebo upraví nastavení.
        Když se změnilo, kam nebo pod jakým jménem se heslo posílá, uložené heslo (token) se zahodí – uživatel
        ho zadá znovu. Nehlásí on_change (změna nepochází od uživatele tohoto počítače). Vrací id."""
        with self._lock:
            if acc_id is None:
                record = {"id": uuid.uuid4().hex[:12], "password_in_keyring": False}
                accounts = [*self._accounts, record]
                drop = False
            else:
                old = next(a for a in self._accounts if a["id"] == acc_id)
                record = old.copy()
                accounts = [record if a is old else a for a in self._accounts]
                drop = login_target(old) != login_target(acc) or old.get("auth") != acc.get("auth")
                if drop:
                    record.pop("credential_id", None)
                    record["password_in_keyring"] = False
            record.update({k: acc[k] for k in FIELDS})
            self._save(accounts)
            if drop:
                self._session_passwords.pop(acc_id, None)
                self._delete_credential(self._credential(old))
            return record["id"]

    def delete(self, acc_id, synced=False):
        """Smaže účet i jeho heslo. synced=True: smazání přišlo z jiného počítače (nehlásí on_change)."""
        with self._lock:
            acc = next((a for a in self._accounts if a["id"] == acc_id), None)
            if acc is None:
                return
            self._save([a for a in self._accounts if a is not acc])
            self._session_passwords.pop(acc_id, None)
            self._delete_credential(self._credential(acc))
        if not synced:
            self._changed([account_ref(acc)], [])
