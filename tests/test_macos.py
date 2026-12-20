"""macOS: soubory rozhraní pro schéma normanmail:, značka karantény, jediná instance (flock), balíček .app."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import instance  # noqa: E402
import macos  # noqa: E402


class StaticTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        (self.root / "i18n").mkdir()
        (self.root / "index.html").write_text("<html>")
        (self.root / "i18n" / "en.yaml").write_text("x")
        (self.root.parent / "secret.txt").write_text("tajné")

    def test_resolve_only_inside_folder_and_host(self):
        host = "mailer-app.example"
        self.assertEqual(macos.resolve_static(self.root, host, host, "/index.html"), self.root / "index.html")
        self.assertEqual(macos.resolve_static(self.root, host, host, "/i18n/en.yaml"), self.root / "i18n" / "en.yaml")
        for url_host, path in ((host, "/../secret.txt"), (host, "/missing.js"), (host, "/i18n"), (host, "/"),
                               ("evil.example", "/index.html"), (None, "/index.html")):
            self.assertIsNone(macos.resolve_static(self.root, host, url_host, path), (url_host, path))

    def test_page_bytes_allows_eval_only_in_index(self):
        real = Path(__file__).resolve().parent.parent / "static" / "index.html"
        page = macos.page_bytes(real)
        self.assertIn(b"script-src 'self' 'unsafe-eval';", page)
        self.assertNotIn(b"'unsafe-inline'; script", page)
        self.assertEqual(page.count(b"unsafe-eval"), 1)
        self.assertEqual(macos.page_bytes(self.root / "i18n" / "en.yaml"), b"x")

    def test_content_type(self):
        self.assertEqual(macos._content_type(Path("app.js")), "text/javascript; charset=utf-8")
        self.assertEqual(macos._content_type(Path("index.html")), "text/html; charset=utf-8")
        self.assertEqual(macos._content_type(Path("a.png")), "image/png")


class BundleTest(unittest.TestCase):
    def test_bundle_path(self):
        self.assertIsNone(macos.bundle_path())  # ze zdrojových kódů
        base = Path(tempfile.mkdtemp()).resolve()
        exe = base / "Norman Mail.app" / "Contents" / "MacOS" / "NormanMail"
        exe.parent.mkdir(parents=True)
        exe.write_text("")
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "executable", str(exe)):
            self.assertEqual(macos.bundle_path(), base / "Norman Mail.app")
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", str(base / "NormanMail.exe")):
            self.assertIsNone(macos.bundle_path())


@unittest.skipUnless(sys.platform == "darwin", "jen macOS")
class MacOnlyTest(unittest.TestCase):
    def test_quarantine(self):
        p = Path(tempfile.mkdtemp()) / "faktura.pdf"
        p.write_bytes(b"x")
        macos.quarantine(p)
        out = subprocess.run(["xattr", "-p", "com.apple.quarantine", str(p)], capture_output=True, text=True)
        self.assertTrue(out.stdout.startswith("0081;"), out.stdout + out.stderr)
        self.assertIn("Norman Mail", out.stdout)

    def test_single_instance_lock(self):
        data = Path(tempfile.mkdtemp())
        with mock.patch.object(instance, "_mutex", None):
            self.assertTrue(instance.acquire(data))
            fd = instance._mutex
            try:
                self.assertEqual(instance._lock_file(data).read_text(), str(os.getpid()))
                # druhý proces nad stejnými daty zámek nedostane, nad jinými ano
                code = ("import sys, instance; sys.exit(0 if instance.acquire(sys.argv[1]) else 3)")
                run = lambda d: subprocess.run([sys.executable, "-c", code, str(d)],  # noqa: E731
                                               cwd=Path(__file__).resolve().parent.parent).returncode
                self.assertEqual(run(data), 3)
                self.assertEqual(run(Path(tempfile.mkdtemp())), 0)
            finally:
                os.close(fd)
            self.assertEqual(run(data), 0)  # po ukončení první instance

    def test_ca_certificates_from_system_for_frozen_app(self):
        """Sestavená aplikace bere kořenové certifikáty z macOS (přibalené OpenSSL by je hledalo na cestě
        z počítače, kde se sestavovala) a TLS s nimi ověří skutečný server."""
        data = Path(tempfile.mkdtemp())
        env = {k: v for k, v in os.environ.items() if k != "SSL_CERT_FILE"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "frozen", True, create=True):
            target = macos.ensure_ca_certificates(data)
            self.assertEqual(target, data / macos.CA_FILE_NAME)
            self.assertEqual(os.environ["SSL_CERT_FILE"], str(target))
            self.assertGreater(target.read_text().count("BEGIN CERTIFICATE"), 50)
            import ssl
            ctx = ssl.create_default_context()  # bere SSL_CERT_FILE
            self.assertGreater(len(ctx.get_ca_certs()), 50)
            # export selže: použije se soubor z minulého spuštění
            os.environ.pop("SSL_CERT_FILE")
            with mock.patch.object(macos.subprocess, "run", side_effect=OSError("no security")):
                self.assertEqual(macos.ensure_ca_certificates(data), target)
            os.environ.pop("SSL_CERT_FILE")
            with mock.patch.object(macos.subprocess, "run", side_effect=OSError("no security")):
                self.assertIsNone(macos.ensure_ca_certificates(Path(tempfile.mkdtemp())))
            # vlastní SSL_CERT_FILE uživatele má přednost
            os.environ["SSL_CERT_FILE"] = "/custom.pem"
            self.assertIsNone(macos.ensure_ca_certificates(data))

    def test_system_language(self):
        lang = macos.system_language()
        self.assertTrue(lang is None or (lang.isalpha() and lang.islower()))


if __name__ == "__main__":
    unittest.main()
