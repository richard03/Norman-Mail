"""Klíč k šifrované databázi (SQLCipher).

Instalovaná verze: náhodný klíč ve Správci pověření Windows (stejně jako hesla k účtům) – soubor databáze
zkopírovaný jinam nebo vytažený ze zálohy je bez něj nečitelný.

Portable verze, vlastní datová složka (MAILER_DATA, testy) nebo nefunkční Správce pověření: klíč se složí
z poloviny zapsané tady v kódu a z náhodné poloviny v souboru mailer.key vedle databáze. Databáze pak funguje
na každém počítači; chrání jen před tím, kdo má samotný soubor databáze (kdo má celou složku, má i klíč).
"""

import hashlib
import os
import secrets

import store

KEY_FILE = "mailer.key"
KEYRING_ENTRY = "db-key"
# Veřejná polovina klíče (repozitář je veřejný – utajená je jen polovina v mailer.key). Neměnit: jinak
# přestanou jít otevřít databáze, které klíč skládají ze souboru.
CODE_HALF = bytes.fromhex("6e6f726d616e2d6d61696c2d64622d6b65792d76312d3c9a51e07b24d8f1a6c3")


def _write_new(path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _file_key(data_dir) -> bytes:
    path = data_dir / KEY_FILE
    if not path.exists():
        _write_new(path, secrets.token_bytes(32))
    half = path.read_bytes()
    return hashlib.sha256(CODE_HALF + half).digest()


def _use_keyring(data_dir) -> bool:
    """Správce pověření jen pro běžnou instalaci: položka je jedna, takže by nepasovala k více složkám dat."""
    return (store.KEYRING_OK and not store.portable_dir() and not os.environ.get("MAILER_DATA")
            and not (data_dir / KEY_FILE).exists())  # dřív uložený klíč v souboru (např. bez klíčenky) platí dál


def get_key(data_dir=None) -> bytes:
    """32 bajtů klíče. Když ještě žádný není, vytvoří ho. Chybu Správce pověření nepolyká: nový klíč místo
    nepřečteného by znamenal ztrátu databáze."""
    data_dir = data_dir or store.DATA_DIR
    if not _use_keyring(data_dir):
        return _file_key(data_dir)
    stored = store.keyring.get_password(store.SERVICE, KEYRING_ENTRY)
    if stored:
        return bytes.fromhex(stored)
    key = secrets.token_bytes(32)
    store.keyring.set_password(store.SERVICE, KEYRING_ENTRY, key.hex())
    return key
