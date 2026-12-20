# -*- mode: python ; coding: utf-8 -*-
# Sestavení balíčku dist/NormanMail.app pro macOS (spouští build.command:
# pyinstaller --noconfirm --clean NormanMail-macOS.spec). Protějšek NormanMail.spec pro Windows.
import json
import os
import platform
import sys

sys.path.insert(0, SPECPATH)
from google_client import BUILTIN_NAME, build_client_file, parse_client  # noqa: E402
from macos import BUNDLE_ID  # noqa: E402
from version import VERSION  # noqa: E402

APP_NAME = "Norman Mail"

# Moduly standardní knihovny, které aplikace ani její závislosti za běhu nepotřebují (menší balíček).
# Ne: decimal (Flask), asyncio, xml (pywebview), unicodedata (IDNA).
EXCLUDES = [
    "tkinter", "_tkinter", "unittest", "pydoc", "pydoc_data", "xmlrpc", "lib2to3", "setuptools", "pkg_resources",
    "bz2", "_bz2", "lzma", "_lzma", "multiprocessing", "_multiprocessing",
]

# Moduly standardní knihovny, které jsou pluginům k dispozici vždy (docs/plugins.md). PyInstaller jinak přibalí
# jen to, co importuje aplikace sama. Seznam se může jen rozšiřovat – pluginy na něj spoléhají.
PLUGIN_STDLIB = [
    "base64", "binascii", "calendar", "concurrent.futures", "configparser", "contextlib", "copy", "csv",
    "dataclasses", "datetime", "difflib", "email", "email.mime.application", "email.mime.base",
    "email.mime.multipart", "email.mime.text", "email.utils", "enum", "fnmatch", "functools", "glob", "gzip",
    "hashlib", "hmac", "html", "html.parser", "http.client", "http.cookiejar", "imaplib", "io", "ipaddress",
    "itertools", "json", "logging", "mimetypes", "operator", "pathlib", "platform", "plistlib", "queue", "random", "re",
    "secrets", "shutil", "smtplib", "socket", "ssl", "statistics", "string", "struct", "subprocess", "tempfile",
    "textwrap", "threading", "time", "traceback", "typing", "urllib.error", "urllib.parse", "urllib.request",
    "uuid", "xml.etree.ElementTree", "zipfile", "zlib",
]


def google_client_datas():
    """OAuth klient Norman Mail (přihlášení přes Google) z počítače vývojáře – do balíčku jako google_client.json.
    Bez něj se sestaví aplikace, ve které si uživatel musí zadat vlastního klienta (release.py takové vydání odmítne)."""
    src = build_client_file()
    try:
        cfg = parse_client(src.read_text("utf-8"))
    except OSError:
        cfg = None
    if not cfg:
        print(f"UPOZORNĚNÍ: {src} chybí nebo neobsahuje platného OAuth klienta – aplikace bude bez přihlášení přes Google.")
        return []
    out = os.path.join(workpath, BUILTIN_NAME)
    os.makedirs(workpath, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    return [(out, ".")]


a = Analysis(
    ["main.py"],
    datas=[("static", "static"), ("assets/mailer-256.png", "assets")] + google_client_datas(),
    hiddenimports=PLUGIN_STDLIB,
    excludes=EXCLUDES,
    noarchive=False,
    optimize=2,  # bez docstringů a assertů (kontroly za běhu proto nesmí stát na assert)
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="NormanMail",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,  # architektura Pythonu, kterým se sestavuje (arm64 / x86_64), viz updater.MAC_ARCH
    # Podpis: bez identity jen ad-hoc (Apple Silicon ho vyžaduje). S certifikátem Developer ID:
    # export NORMANMAIL_CODESIGN_IDENTITY="Developer ID Application: …" před sestavením.
    codesign_identity=os.environ.get("NORMANMAIL_CODESIGN_IDENTITY") or None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="NormanMail",
)

app = BUNDLE(
    coll,
    name="NormanMail.app",
    icon="assets/mailer.icns",
    bundle_identifier=BUNDLE_ID,
    version=VERSION,
    info_plist={
        "CFBundleName": APP_NAME,
        "CFBundleDisplayName": APP_NAME,
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        "NSHighResolutionCapable": True,
        "NSRequiresAquaSystemAppearance": False,  # tmavý režim podle systému
        "LSApplicationCategoryType": "public.app-category.productivity",
        "LSMinimumSystemVersion": "11.0",
        "LSArchitecturePriority": [platform.machine()],
    },
)
