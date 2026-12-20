"""Integrace s macOS (Cocoa / WKWebView) – protějšek částí main.py, instance.py a taskbar.py pro Windows.

Na Windows načítá WebView2 rozhraní z virtuální domény https://mailer-app.example/ namapované na složku
static. WKWebView takové mapování nemá a vlastní obsluhu neumí registrovat pro http(s), proto má rozhraní
na macOS adresu normanmail://mailer-app.example/ a soubory podává obsluha vlastního schématu
(WKURLSchemeHandler) přímo z disku. Ani tady se neotevírá žádný síťový port.

Modul se načítá i na Windows (testy, app.py): knihovny PyObjC se proto importují až uvnitř funkcí.
"""

import ctypes
import mimetypes
import os
import subprocess
import sys
import time
from pathlib import Path

SCHEME = "normanmail"  # vlastní schéma rozhraní (normanmail://mailer-app.example/index.html)
BUNDLE_ID = "io.github.richard03.normanmail"  # identita balíčku NormanMail.app (Info.plist)

_retained = []  # objekty Objective-C, které musí žít po celou dobu běhu (obsluha schématu)


# --------------------------------------------------------------------------
# Kořenové certifikáty pro TLS
# --------------------------------------------------------------------------

ROOTS_KEYCHAIN = "/System/Library/Keychains/SystemRootCertificates.keychain"
CA_FILE_NAME = "ca-certificates.pem"


def ensure_ca_certificates(data_dir):
    """OpenSSL přibalené do NormanMail.app hledá kořenové certifikáty na cestě z počítače, kde se aplikace
    sestavovala (/opt/homebrew/etc/openssl@3, /Library/Frameworks/Python.framework/…/etc/openssl), která
    jinde neexistuje – bez nich by selhalo každé spojení (IMAP, SMTP, aktualizace: CERTIFICATE_VERIFY_FAILED).
    Na Windows Python bere certifikáty ze systémového úložiště sám, na macOS ne. Proto se při spuštění kořenové
    certifikáty macOS (aktualizují se se systémem) vyexportují do souboru v datové složce a nastaví se
    SSL_CERT_FILE – ten používá ssl.create_default_context i urllib. Spuštěná ze zdrojových kódů aplikace
    zůstává u certifikátů svého Pythonu, pokud nějaké má. Vrací použitý soubor, nebo None."""
    if sys.platform != "darwin" or os.environ.get("SSL_CERT_FILE"):
        return None
    import ssl
    if not getattr(sys, "frozen", False) and ssl.get_default_verify_paths().cafile:
        return None
    target = Path(data_dir) / CA_FILE_NAME
    try:
        pem = subprocess.run(["/usr/bin/security", "find-certificate", "-a", "-p", ROOTS_KEYCHAIN],
                             capture_output=True, check=True, timeout=30, stdin=subprocess.DEVNULL).stdout
        if b"-----BEGIN CERTIFICATE-----" not in pem:
            raise ValueError("no certificates")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(pem)
        os.replace(tmp, target)
    except (OSError, ValueError, subprocess.SubprocessError):
        if not target.is_file():  # jinak použít export z minulého spuštění
            return None
    os.environ["SSL_CERT_FILE"] = str(target)
    return target


# --------------------------------------------------------------------------
# Soubory a programy
# --------------------------------------------------------------------------

def open_path(path):
    """Otevře soubor v programu, který má macOS pro daný typ nastavený, nebo složku ve Finderu."""
    subprocess.run(["open", str(path)], check=False, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def quarantine(path, agent="Norman Mail"):
    """Značka com.apple.quarantine (jako u souborů stažených prohlížečem) – protějšek Mark of the Web:
    Gatekeeper pak u přílohy z cizího mailu varuje, než ji spustí. Kde rozšířené atributy nejdou (FAT na
    flashce), nevadí."""
    value = f"0081;{int(time.time()):08x};{agent};".encode()
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.setxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t,
                                  ctypes.c_uint32, ctypes.c_int]
        libc.setxattr(os.fsencode(str(path)), b"com.apple.quarantine", value, len(value), 0, 0)
    except (OSError, AttributeError):
        pass


def system_language():
    """Jazyk rozhraní macOS (např. „cs“), nebo None."""
    try:
        from Foundation import NSLocale
        langs = NSLocale.preferredLanguages()
        return str(langs[0]).split("-")[0].lower() if langs else None
    except Exception:
        return None


def bundle_path():
    """Složka NormanMail.app, ze které běží sestavená aplikace (…/NormanMail.app/Contents/MacOS/NormanMail),
    jinak None."""
    if not getattr(sys, "frozen", False):
        return None
    exe = Path(sys.executable).resolve()
    app = exe.parents[2] if len(exe.parents) > 2 else None
    if app and app.suffix == ".app" and exe.parent.name == "MacOS" and exe.parent.parent.name == "Contents":
        return app
    return None


# --------------------------------------------------------------------------
# Jediná instance
# --------------------------------------------------------------------------

def activate_pid(pid) -> bool:
    """Přenese běžící instanci (proces pid) do popředí."""
    try:
        from AppKit import (NSApplicationActivateAllWindows, NSApplicationActivateIgnoringOtherApps,
                            NSRunningApplication)
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
        if app is None:
            return False
        return bool(app.activateWithOptions_(NSApplicationActivateAllWindows | NSApplicationActivateIgnoringOtherApps))
    except Exception:
        return False


# --------------------------------------------------------------------------
# WKWebView: rozhraní ze složky static, zámek navigace
# --------------------------------------------------------------------------

def _content_type(path: Path) -> str:
    if path.suffix in (".js", ".mjs"):
        return "text/javascript; charset=utf-8"
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return ctype + "; charset=utf-8" if ctype.startswith("text/") or path.suffix in (".yaml", ".json") else ctype


def page_bytes(path: Path) -> bytes:
    """Obsah souboru rozhraní. index.html dostane v CSP script-src navíc 'unsafe-eval': WKWebView (na rozdíl
    od WebView2) uplatňuje CSP stránky i na skripty, které vkládá pywebview, a jeho most (window.pywebview.api)
    vytváří funkce přes new Function a návratové hodnoty předává přes eval. Vlastní skripty aplikace eval
    nepoužívají, vložené skripty dál zakazuje 'self' a obsah zpráv je v rámci bez skriptů s vlastní CSP."""
    data = path.read_bytes()
    if path.name == "index.html":
        data = data.replace(b"script-src 'self';", b"script-src 'self' 'unsafe-eval';", 1)
    return data


def resolve_static(root, host, url_host, url_path):
    """Soubor ze složky root pro požadavek normanmail://<url_host><url_path>, nebo None (jiná doména,
    cesta mimo složku, neexistující soubor)."""
    if url_host != host:
        return None
    root = Path(root).resolve()
    try:
        target = (root / str(url_path or "").lstrip("/")).resolve()
    except (OSError, ValueError):
        return None
    if root not in target.parents or not target.is_file():
        return None
    return target


def install(static_dir, host, navigation_allowed, frame_navigation_allowed, safe_open):
    """Připraví backend pywebview pro Cocoa: obsluhu schématu normanmail:, zámek navigace a bezpečné
    otevírání odkazů. Volat před webview.create_window()."""
    import objc
    from Foundation import NSData, NSHTTPURLResponse, NSObject
    from webview.platforms import cocoa
    import WebKit

    cocoa.webbrowser = safe_open  # target="_blank": jen http, https, mailto

    class NormanMailSchemeHandler(NSObject, protocols=[objc.protocolNamed("WKURLSchemeHandler")]):
        def webView_startURLSchemeTask_(self, _webview, task):
            url = task.request().URL()
            path = resolve_static(static_dir, host, url.host(), url.path())
            if path is None:
                status, body, headers = 404, b"", {"Content-Type": "text/plain"}
            else:
                status, body = 200, page_bytes(path)
                headers = {"Content-Type": _content_type(path), "Cache-Control": "no-cache"}
            response = NSHTTPURLResponse.alloc().initWithURL_statusCode_HTTPVersion_headerFields_(
                url, status, "HTTP/1.1", headers)
            task.didReceiveResponse_(response)
            task.didReceiveData_(NSData.dataWithBytes_length_(body, len(body)))
            task.didFinish()

        def webView_stopURLSchemeTask_(self, _webview, _task):
            pass  # soubory se podávají najednou, není co přerušit

    handler = NormanMailSchemeHandler.alloc().init()
    _retained.append(handler)

    class _Configuration:
        """WKWebViewConfiguration.alloc().init() v BrowserView.__init__: konfigurace s obsluhou schématu
        (musí ji mít dřív, než z ní vznikne WKWebView; třídu WebKitHost nahradit nejde – pywebview v ní volá
        super(BrowserView.WebKitHost, self))."""

        @staticmethod
        def alloc():
            return _Configuration

        @staticmethod
        def init():
            config = WebKit.WKWebViewConfiguration.alloc().init()
            config.setURLSchemeHandler_forURLScheme_(handler, SCHEME)
            return config

    class _WebKit:
        WKWebViewConfiguration = _Configuration

        def __getattr__(self, name):
            return getattr(WebKit, name)

    base_delegate = cocoa.BrowserView.BrowserDelegate
    decide = base_delegate.webView_decidePolicyForNavigationAction_decisionHandler_
    decide = getattr(decide, "callable", decide)

    class NormanMailBrowserDelegate(base_delegate):
        def webView_decidePolicyForNavigationAction_decisionHandler_(self, webview, action, decision):
            """Hlavní okno smí zobrazovat jen aplikaci, rámce jen vložené HTML a stránku pluginu (jako NavigationStarting /
            FrameNavigationStarting ve WebView2). Nové okno (target="_blank") řeší createWebView: odkaz se
            otevře v prohlížeči."""
            try:
                url = str(action.request().URL().absoluteString() or "")
                frame = action.targetFrame()
                allowed = (frame is None or (navigation_allowed(url) if frame.isMainFrame()
                                             else frame_navigation_allowed(url)))
            except Exception:
                allowed = False  # při chybě raději nepustit
            if not allowed:
                decision(WebKit.WKNavigationActionPolicyCancel)
                return
            decide(self, webview, action, decision)

    cocoa.WebKit = _WebKit()
    cocoa.BrowserView.BrowserDelegate = NormanMailBrowserDelegate


def set_app_name(name):
    """Název v nabídce aplikace a v Docku i při spuštění ze zdrojových kódů (jinak „Python“)."""
    try:
        from Foundation import NSBundle
        info = NSBundle.mainBundle().localizedInfoDictionary() or NSBundle.mainBundle().infoDictionary()
        info["CFBundleName"] = name
    except Exception:
        pass


# --------------------------------------------------------------------------
# Poloha a velikost okna
# --------------------------------------------------------------------------
# V window.json (layout.py) jsou na macOS souřadnice Cocoa: bod (x, y) je levý dolní roh okna v globálních
# souřadnicích obrazovek (y roste nahoru), rozměry v bodech.

def restore_frame(ns_window, st) -> bool:
    """Před zobrazením okna: poloha a velikost z minula. Okno, které by po odpojení monitoru leželo mimo
    obrazovky, zůstane na výchozím místě. Vrací, zda má okno být maximalizované (zoom)."""
    from AppKit import NSIntersectsRect, NSMakeRect, NSScreen
    minimum = ns_window.minSize()
    w, h = max(float(st["width"]), minimum.width), max(float(st["height"]), minimum.height)
    x, y = float(st["x"]), float(st["y"])
    title = NSMakeRect(x + 40, y + h - 30, max(w - 80, 1), 30)  # titulek okna musí jít chytit myší
    if any(NSIntersectsRect(s.visibleFrame(), title) for s in NSScreen.screens()):
        ns_window.setFrame_display_(NSMakeRect(x, y, w, h), False)
    return bool(st.get("maximized"))


def zoom_later(ns_window):
    """Maximalizovat (zoom) až zobrazené okno."""
    from PyObjCTools import AppHelper

    def run():
        if not ns_window.isZoomed():
            ns_window.zoom_(None)
    AppHelper.callAfter(run)


def frame_state(ns_window) -> dict:
    """Při zavírání okna: běžná poloha a velikost (u maximalizovaného okna jen příznak, běžné rozměry
    zůstanou z dřívějška)."""
    from AppKit import NSWindowStyleMaskFullScreen
    if ns_window.isZoomed() or ns_window.styleMask() & NSWindowStyleMaskFullScreen:
        return {"maximized": True}
    f = ns_window.frame()
    return {"x": int(f.origin.x), "y": int(f.origin.y), "width": int(f.size.width), "height": int(f.size.height),
            "maximized": False}


def close_window(ns_window):
    """Zavře okno jako tlačítko zavření (performClose:) – na rozdíl od window.destroy() projde událostí
    closing, takže se uloží poloha okna (Windows: Form.Close() ji vyvolá vždy)."""
    from PyObjCTools import AppHelper
    AppHelper.callAfter(ns_window.performClose_, None)
