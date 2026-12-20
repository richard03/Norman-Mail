"""Norman Mail – desktopová aplikace v nativním okně (Edge WebView2 na Windows, WKWebView na macOS).

Neběží žádný síťový server: stránka se načítá ze složky static přes virtuální doménu WebView2
(https://mailer-app.example/; na macOS vlastní schéma normanmail://mailer-app.example/, viz macos.py) a rozhraní volá Python přes most pywebview (Api.request). Jiný program
ani jiný uživatel počítače se tak k aplikaci nepřipojí. Jen při přihlášení přes Google krátce běží
server pro návrat z prohlížeče (app.OAuthListener)."""

import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlparse


def unblock_bundled_dlls():
    """Zip stažený z internetu (nebo přenesený z jiného počítače) nese značku Mark of the Web, kterou po
    rozbalení zdědí i přibalené knihovny. .NET Framework pak odmítne načíst Python.Runtime.dll (pythonnet)
    a aplikace spadne s „Failed to resolve Python.Runtime.Loader.Initialize“. Značku (alternativní datový
    proud Zone.Identifier) proto u knihoven odstraníme dřív, než se .NET načte. Kde do složky zapisovat
    nejde, pomůže NormanMail.exe.config (loadFromRemoteSources)."""
    if not getattr(sys, "frozen", False) or sys.platform != "win32":
        return
    for dll in Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)).rglob("*.dll"):
        try:
            os.remove(f"{dll}:Zone.Identifier")
        except OSError:
            pass


unblock_bundled_dlls()

import i18n  # noqa: E402
import instance  # noqa: E402
import layout  # noqa: E402
import macos  # noqa: E402
import plugins  # noqa: E402
from store import DATA_DIR  # noqa: E402

APP_NAME = "Norman Mail"
MACOS = sys.platform == "darwin"

# certifikáty pro TLS ještě před prvním spojením (pluginy v setup, aktualizace, pošta) – viz macos.py
macos.ensure_ca_certificates(DATA_DIR)


def ensure_single_instance():
    """Pro jedna data smí běžet jen jedna instance. Musí proběhnout před importem app, který otevírá
    databázi. Druhé spuštění jen ukáže okno běžící instance a skončí."""
    # restart po aktualizaci nebo kvůli pluginům: předchozí instance ještě chvíli končí, počkáme na ni
    restarted = {"--after-update", "--restart"} & set(sys.argv[1:])
    locked = instance.wait_and_acquire(DATA_DIR, timeout=60) if restarted else instance.acquire(DATA_DIR)
    if not locked:
        instance.activate_existing(APP_NAME, DATA_DIR)
        sys.exit(0)


if __name__ == "__main__":
    ensure_single_instance()
    # pluginy (docs/plugins.md): setup a výměna připravených souborů ještě před otevřením databáze (import app)
    plugins.startup()

import webview  # noqa: E402  (až po odblokování knihoven)

import app as server_app  # noqa: E402
import langupdate  # noqa: E402
import mail  # noqa: E402
import taskbar  # noqa: E402
import updater  # noqa: E402

SAFE_SCHEMES = {"http", "https", "mailto"}
APP_HOST = "mailer-app.example"  # virtuální doména (.example nikdy neexistuje na internetu)
APP_PREFIX = f"{macos.SCHEME if MACOS else 'https'}://{APP_HOST}/"  # macOS: vlastní schéma (macos.py)
APP_URL = APP_PREFIX + "index.html"


def open_external(url) -> bool:
    """Otevře odkaz v systémovém prohlížeči – jen bezpečná schémata (ne file:, ms-settings: apod.)."""
    url = str(url)
    if urlparse(url).scheme.lower() not in SAFE_SCHEMES:
        return False
    return webbrowser.open(url)


class _SafeBrowser:
    @staticmethod
    def open(url, *_args, **_kwargs):  # Cocoa volá webbrowser.open(url, 2, True)
        return open_external(url)


def harden_link_handling():
    """pywebview otevírá nová okna přes webbrowser.open(); podstrčíme verzi s kontrolou schématu."""
    try:
        from webview.platforms import edgechromium
        edgechromium.webbrowser = _SafeBrowser
    except Exception:
        pass


def disable_tracking_prevention():
    """WebView2 má ve výchozím stavu zapnutou ochranu před sledováním (úroveň „Vyvážená“), která blokuje
    obrázky ze serverů rozesílacích služeb – v newsletterech se pak po „Zobrazit obrázky“ ukáže jen část
    obrázků. Soukromí chrání aplikace sama: vzdálený obsah je zablokovaný (CSP rámce zprávy), dokud ho
    uživatel výslovně nepovolí."""
    try:
        from webview.platforms import edgechromium
        from Microsoft.Web.WebView2.Core import CoreWebView2TrackingPreventionLevel

        original = edgechromium.EdgeChrome.on_webview_ready

        def on_webview_ready(self, sender, args):
            original(self, sender, args)
            try:
                if args.IsSuccess:
                    sender.CoreWebView2.Profile.PreferredTrackingPreventionLevel = \
                        CoreWebView2TrackingPreventionLevel.None_ if hasattr(CoreWebView2TrackingPreventionLevel, "None_") \
                        else getattr(CoreWebView2TrackingPreventionLevel, "None")
            except Exception as e:
                print("Ochranu před sledováním nelze vypnout:", e)

        edgechromium.EdgeChrome.on_webview_ready = on_webview_ready
    except Exception as e:
        print("Ochranu před sledováním nelze vypnout:", e)


def map_static_folder(folder):
    """Virtuální doména APP_HOST → složka static. WebView2 soubory čte přímo z disku (žádný port).
    Musí se nastavit dřív, než pywebview načte první stránku."""
    from webview.platforms import edgechromium
    from Microsoft.Web.WebView2.Core import CoreWebView2HostResourceAccessKind

    original = edgechromium.EdgeChrome.on_webview_ready

    def on_webview_ready(self, sender, args):
        if args.IsSuccess:
            sender.CoreWebView2.SetVirtualHostNameToFolderMapping(
                APP_HOST, folder, CoreWebView2HostResourceAccessKind.Deny)
        original(self, sender, args)

    edgechromium.EdgeChrome.on_webview_ready = on_webview_ready


def navigation_allowed(uri: str) -> bool:
    """Hlavní okno smí zobrazovat jen aplikaci. Cizí stránka by dostala most window.pywebview.api
    (pywebview ho vkládá do každé stránky) a s ním přístup k poště – třeba po přetažení odkazu do okna."""
    return uri.startswith(APP_PREFIX) or uri == "about:blank"


def frame_navigation_allowed(uri: str) -> bool:
    """Rámec zprávy smí obsahovat jen vložené HTML (srcdoc), nikdy cizí stránku (odkaz s target="_self")."""
    return uri in ("about:srcdoc", "about:blank")


def _guard(check):
    def handler(_sender, args):
        try:
            if not check(str(args.Uri)):
                args.Cancel = True
        except Exception:
            args.Cancel = True  # při chybě raději nepustit
    return handler


def lock_navigation():
    """Zruší každou navigaci okna nebo rámce mimo aplikaci (WebView2 NavigationStarting / FrameNavigationStarting)."""
    from webview.platforms import edgechromium

    original = edgechromium.EdgeChrome.on_webview_ready

    def on_webview_ready(self, sender, args):
        if args.IsSuccess:
            core = sender.CoreWebView2
            core.NavigationStarting += _guard(navigation_allowed)
            core.FrameNavigationStarting += _guard(frame_navigation_allowed)
        original(self, sender, args)

    edgechromium.EdgeChrome.on_webview_ready = on_webview_ready


def mark_from_internet(path):
    """Značka Mark of the Web (jako u stažených souborů): Windows pak u přílohy z cizího mailu varují –
    SmartScreen zkontroluje spustitelné soubory, Office otevře dokument v chráněném zobrazení.
    Na disku bez NTFS (FAT na flashce) značku uložit nejde – nevadí. Na macOS značka com.apple.quarantine."""
    if MACOS:
        return macos.quarantine(path)
    try:
        with open(f"{path}:Zone.Identifier", "wb") as f:
            f.write(b"[ZoneTransfer]\r\nZoneId=3\r\n")
    except OSError:
        pass


OPEN_DIR = Path(tempfile.gettempdir()) / "NormanMail" / "open"  # přílohy otevřené v jiném programu
OPEN_KEEP = 24 * 3600  # starší se smažou při dalším spuštění (program je mezitím může mít otevřené)


def cleanup_opened(max_age=OPEN_KEEP):
    """Smaže dočasné kopie příloh otevřených dřív než před max_age sekundami."""
    try:
        dirs = list(OPEN_DIR.iterdir())
    except OSError:
        return
    now = time.time()
    for d in dirs:
        try:
            if now - d.stat().st_mtime > max_age:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            continue


def open_file(path):
    """Otevře soubor v programu, který má systém pro daný typ nastavený (PDF třeba v prohlížeči)."""
    server_app.open_in_system(path)  # jen kopie přílohy s ověřenou příponou (Api.open_attachment)


def free_path(path: Path) -> Path:
    """Cesta, která ještě neexistuje: „soubor.pdf“, jinak „soubor (2).pdf“, „soubor (3).pdf“…"""
    n = 1
    candidate = path
    while candidate.exists():
        n += 1
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
    return candidate


class Api:
    """Funkce volatelné z JavaScriptu přes window.pywebview.api.*"""

    def __init__(self):
        self._window = None  # podtržítko: pywebview neexportuje do JS

    def request(self, method, path, body=None):
        """Volání endpointu /api/* uvnitř procesu (Flask test_client – bez sítě). Vrací {status, data}."""
        if not isinstance(path, str) or not path.startswith("/api/") or method not in ("GET", "POST", "PUT", "DELETE"):
            return {"status": 400, "data": {"error": i18n.t("err.invalidRequest")}}
        with server_app.app.test_client() as client:
            r = client.open(path, method=method, json=body, headers={"X-Mailer": "1"})
        data = r.get_json(silent=True)
        return {"status": r.status_code, "data": data}

    @staticmethod
    def _attachment(acc_id, folder, uid, index):
        """(název, data) přílohy ze serveru; účet musí existovat."""
        acc = server_app.store.get(acc_id)
        if acc is None:
            raise mail.MailError(i18n.t("err.accountMissing"))
        with server_app.pool.get(acc) as M:
            (filename, _ctype, data), = mail.get_attachments(M, folder, int(uid), [int(index)])
        return filename, data

    def open_attachment(self, acc_id, folder, uid, index):
        """Otevře přílohu v programu podle typu souboru: kopie do dočasné složky se značkou Mark of the Web
        (Office ji otevře v chráněném zobrazení). Spustitelné soubory a dokumenty s makry neotevírá."""
        try:
            filename, data = self._attachment(acc_id, folder, uid, index)
            name = mail.clean_filename(filename)
            if mail.is_risky_filename(name):
                return {"error": i18n.t("message.riskyNoOpen")}
            target = OPEN_DIR / secrets.token_hex(8)  # vlastní složka: stejné názvy příloh se nepřepíšou
            target.mkdir(parents=True)
            path = target / name
            path.write_bytes(data)
            mark_from_internet(path)
            open_file(str(path))
            return {"ok": True, "path": str(path)}
        except Exception as e:
            return {"error": mail.friendly_error(e)}

    def save_attachment(self, acc_id, folder, uid, index):
        try:
            filename, data = self._attachment(acc_id, folder, uid, index)
            path = self._window.create_file_dialog(webview.FileDialog.SAVE, save_filename=filename)
            if not path:
                return {"ok": False}
            path = path if isinstance(path, str) else path[0]
            Path(path).write_bytes(data)
            mark_from_internet(path)
            return {"ok": True, "path": path}
        except Exception as e:
            return {"error": mail.friendly_error(e)}

    def save_message(self, acc_id, folder, uid, fmt):
        """Uloží zprávu jako .eml (původní zpráva) nebo .txt (prostý text) přes dialog Uložit jako."""
        try:
            with server_app.app.app_context():
                filename, data = server_app.export_message(acc_id, folder, int(uid), fmt)
            path = self._window.create_file_dialog(webview.FileDialog.SAVE, save_filename=filename)
            if not path:
                return {"ok": False}
            path = path if isinstance(path, str) else path[0]
            Path(path).write_bytes(data)
            mark_from_internet(path)
            return {"ok": True, "path": path}
        except Exception as e:
            return {"error": mail.friendly_error(e)}

    def save_attachments(self, acc_id, folder, uid):
        """Uloží všechny přílohy zprávy do vybrané složky (stejné názvy dostanou číslo)."""
        try:
            with server_app.app.app_context():
                files = mail.all_attachments(server_app.message_raw(acc_id, folder, int(uid)))
            if not files:
                return {"error": i18n.t("menu.noAttachments")}
            res = self._window.create_file_dialog(webview.FileDialog.FOLDER)
            if not res:
                return {"ok": False}
            target_dir = Path(res if isinstance(res, str) else res[0])
            for name, _ctype, data in files:
                path = free_path(target_dir / name)
                path.write_bytes(data)
                mark_from_internet(path)
            return {"ok": True, "path": str(target_dir), "count": len(files)}
        except Exception as e:
            return {"error": mail.friendly_error(e)}

    def open_external(self, url):
        return open_external(url)


def resource(name):
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return str(base / name)


def pin_identity(window):
    """Po zobrazení okna: identita pro hlavní panel (připnutá ikona pak spouští Norman Mail, ne Python).
    Na macOS ji určuje balíček NormanMail.app."""
    if sys.platform != "win32":
        return
    try:
        hwnd = 0
        try:
            hwnd = int(window.native.Handle.ToInt64())
        except Exception:
            hwnd = taskbar.find_window(APP_NAME)
        if not taskbar.apply_to_window(hwnd):
            print("Identitu okna pro hlavní panel nelze nastavit.")
    except Exception as e:
        print("Identitu okna pro hlavní panel nelze nastavit:", e)


# poloha a velikost okna z posledního zavření jsou v window.json (layout.py) spolu se šířkami sloupců


def restore_window(window):
    """Před zobrazením okna: poloha, velikost a maximalizace z minula (ve fyzických pixelech WinForms).
    Okno, které by po odpojení monitoru nebo změně rozlišení leželo mimo obrazovku, zůstane na výchozím místě."""
    st = layout.load()
    if MACOS:
        window.real_url = APP_URL  # vlastní schéma: pywebview by pro ně jinak spustil HTTP server (viz main())
    if "width" not in st:  # první spuštění (nebo jen šířky sloupců z vývojového serveru)
        return
    if MACOS:
        try:
            if macos.restore_frame(window.native, st):
                window.events.shown += lambda: macos.zoom_later(window.native)
        except Exception as e:
            print("Polohu okna nelze obnovit:", e)
        return
    try:
        from System.Drawing import Point, Rectangle, Size
        from System.Windows.Forms import FormStartPosition, FormWindowState, Screen
        form = window.native
        rect = Rectangle(int(st["x"]), int(st["y"]), max(int(st["width"]), form.MinimumSize.Width),
                         max(int(st["height"]), form.MinimumSize.Height))
        visible = any(s.WorkingArea.IntersectsWith(Rectangle(rect.X + 40, rect.Y, max(rect.Width - 80, 1), 40))
                      for s in Screen.AllScreens)  # titulek okna musí jít chytit myší
        if visible:
            form.StartPosition = FormStartPosition.Manual
            form.Location = Point(rect.X, rect.Y)
            form.Size = Size(rect.Width, rect.Height)
        if st.get("maximized"):
            form.WindowState = FormWindowState.Maximized
    except Exception as e:
        print("Polohu okna nelze obnovit:", e)


def save_window(window):
    """Při zavírání okna: uloží běžnou (nemaximalizovanou) polohu a velikost a zda bylo maximalizované."""
    if MACOS:
        try:
            layout.update(**macos.frame_state(window.native))
        except Exception as e:
            print("Polohu okna nelze uložit:", e)
        return
    try:
        from System.Windows.Forms import FormWindowState
        form = window.native
        normal = form.WindowState == FormWindowState.Normal
        b = form.Bounds if normal else form.RestoreBounds
        # jen poloha a velikost – šířky sloupců v souboru zůstanou
        layout.update(x=b.X, y=b.Y, width=b.Width, height=b.Height,
                      maximized=form.WindowState == FormWindowState.Maximized)
    except Exception as e:
        print("Polohu okna nelze uložit:", e)


WEBVIEW2_CLIENT = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
WEBVIEW2_DOWNLOAD = "https://developer.microsoft.com/microsoft-edge/webview2/"


def webview2_installed() -> bool:
    """Je nainstalovaný Edge WebView2 Runtime? (systémově, nebo jen pro uživatele)"""
    import winreg
    for root, key in ((winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\WOW6432Node\\" + WEBVIEW2_CLIENT),
                      (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\" + WEBVIEW2_CLIENT),
                      (winreg.HKEY_CURRENT_USER, "Software\\" + WEBVIEW2_CLIENT)):
        try:
            with winreg.OpenKey(root, key) as k:
                version = winreg.QueryValueEx(k, "pv")[0]
            if version and version != "0.0.0.0":
                return True
        except OSError:
            continue
    return False


def require_webview2() -> bool:
    """Bez WebView2 se okno nezobrazí – nabídne stažení (Windows 11 ho má vždy, Windows 10 skoro vždy).
    macOS má WKWebView vždy."""
    if sys.platform != "win32" or webview2_installed():
        return True
    import ctypes
    answer = ctypes.windll.user32.MessageBoxW(
        None, i18n.t("app.webview2Missing"), APP_NAME, 0x04 | 0x30)  # Ano/Ne, ikona upozornění
    if answer == 6:  # Ano
        webbrowser.open(WEBVIEW2_DOWNLOAD)
    return False


def relaunch_self():
    """Spustí aplikaci znovu (restart z Nastavení → Pluginy nebo na žádost pluginu) – po zavření okna."""
    import subprocess
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")  # nová instance si rozbalí vlastní soubory
    env.pop("NORMANMAIL_SAFE_MODE", None)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    if getattr(sys, "frozen", False):
        bundle = macos.bundle_path() if MACOS else None
        cmd = ["open", "-n", str(bundle), "--args", "--restart"] if bundle else [sys.executable, "--restart"]
    else:
        cmd = [sys.executable, str(Path(__file__).resolve()), "--restart"]
    try:
        subprocess.Popen(cmd, env=env, creationflags=flags, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        print("Aplikaci nejde znovu spustit:", e)


def main():
    if not require_webview2():
        return
    instance.cleanup_in_background()
    threading.Thread(target=cleanup_opened, name="cleanup-opened", daemon=True).start()
    taskbar.set_process_app_id()
    server_app.EMBEDDED = True
    updater.start(lambda: server_app.database.settings()["auto_update"])
    langupdate.start(lambda: server_app.database.settings()["auto_update"])
    if MACOS:
        macos.set_app_name(APP_NAME)
        macos.install(resource("static"), APP_HOST, navigation_allowed, frame_navigation_allowed, _SafeBrowser)
    else:
        harden_link_handling()
        lock_navigation()
        disable_tracking_prevention()
        map_static_folder(resource("static"))
    webview.settings["ALLOW_DOWNLOADS"] = True
    api = Api()
    # macOS: adresu s vlastním schématem pywebview považuje za místní soubor a spustil by pro ni HTTP server;
    # okno se proto vytvoří bez adresy a restore_window (before_show) ji nastaví těsně před načtením
    window = webview.create_window(APP_NAME, None if MACOS else APP_URL, js_api=api, width=1600, height=950,
                                   min_size=(960, 600), text_select=True)
    api._window = window
    server_app.QUIT = (lambda: macos.close_window(window.native)) if MACOS else window.destroy
    plugins.ready(server_app, server_app.QUIT)  # před synchronizací: pluginy už uvidí její první cyklus
    server_app.start_background()
    window.events.before_show += restore_window  # obě události běží synchronně ve vlákně okna
    window.events.closing += save_window
    icon = resource("assets/mailer-256.png" if MACOS else "assets/mailer.ico")
    window.events.shown += lambda: pin_identity(window)
    window.events.shown += updater.cleanup  # nová verze naběhla: stará (.old) už není potřeba
    webview.start(icon=icon if os.path.exists(icon) else None, private_mode=False,
                  storage_path=str(DATA_DIR / "webview"))
    server_app.flush_pending_sends()  # okno zavřené během odpočtu odloženého odeslání: zprávu přesto odeslat
    plugins.shutdown()         # např. odeslání dat pluginem pro synchronizaci (databáze je ještě otevřená)
    updater.install_on_exit()  # stažená aktualizace se použije při příštím spuštění
    updater.relaunch()         # „Restartovat a aktualizovat“: spustit novou verzi
    if plugins.restart_requested() and not updater.restart_pending():
        relaunch_self()        # restart kvůli pluginům (nová verze by se spustila i tak)


if __name__ == "__main__":
    main()
