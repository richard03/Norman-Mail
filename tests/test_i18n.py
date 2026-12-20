"""Testy lokalizace: .venv\\Scripts\\python -m unittest discover tests"""

import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("MAILER_DATA", tempfile.mkdtemp())

import i18n  # noqa: E402

REPO_LANGUAGES = Path(__file__).resolve().parent.parent / "languages"  # překlady dodávané mimo exe


class ParseTest(unittest.TestCase):
    def test_plain_and_quoted(self):
        d = i18n.parse('a: Hello: world\nb: "Quoted # not comment"\nc: \'It\'\'s\'\nd: text # comment\n')
        self.assertEqual(d, {"a": "Hello: world", "b": "Quoted # not comment", "c": "It's", "d": "text"})

    def test_no_type_conversion(self):
        d = i18n.parse("a: no\nb: yes\nc: 1.0\nd: null\ne: ~\n")
        self.assertEqual(d, {"a": "no", "b": "yes", "c": "1.0", "d": "null", "e": "~"})

    def test_block_literal_and_folded(self):
        d = i18n.parse("a: |\n  line 1\n    indented\n\n  line 3\nb: >\n  joined\n  text\n\n  second\nc: x\n")
        self.assertEqual(d["a"], "line 1\n  indented\n\nline 3")
        self.assertEqual(d["b"], "joined text\nsecond")
        self.assertEqual(d["c"], "x")

    def test_nested_plural_and_bom(self):
        d = i18n.parse('\ufeffmeta:\n  language: cs\n  name: Čeština\nn:\n  one: "{count} zpráva"\n  other: "{count} zpráv"\n')
        self.assertEqual(d["meta"], {"language": "cs", "name": "Čeština"})
        self.assertEqual(d["n"], {"one": "{count} zpráva", "other": "{count} zpráv"})

    def test_escapes(self):
        self.assertEqual(i18n.parse(r'a: "x\ny \"q\""' + "\n")["a"], 'x\ny "q"')

    def test_errors_have_line_numbers(self):
        for text, line in [("a: x\n  b: y\n", 2), ("a: x\na: y\n", 2), ("a: \"open\n", 1),
                           ("ok: x\n\tb: y\n", 2), ("klíč: x\n", 1), ("just text\n", 1),
                           ("a: [x]\n", 1), ("m:\n  a: x\n   b: y\n", 3), ("a:\n", 1)]:
            with self.subTest(text=text):
                with self.assertRaises(i18n.ParseError) as cm:
                    i18n.parse(text)
                self.assertEqual(cm.exception.line, line)

    def test_validate(self):
        meta, texts = i18n.validate({"meta": {"language": "pt-BR", "name": "Português"}, "a": "b"})
        self.assertEqual((meta["language"], meta["locale"], texts), ("pt-BR", "pt-BR", {"a": "b"}))
        for bad in [{"a": "b"}, {"meta": {"language": "Czech"}}, {"meta": {"language": "cs", "x": "y"}},
                    {"meta": {"language": "cs"}, "n": {"one": "a"}}, {"meta": {"language": "cs"}, "n": {"foo": "a", "other": "b"}}]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                i18n.validate(bad)


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._dir = i18n.user_dir
        i18n.user_dir = lambda: self.dir

    def tearDown(self):
        i18n.user_dir = self._dir
        i18n.reload()
        i18n.set_language("en")

    def test_only_english_is_builtin(self):
        i18n.reload()
        self.assertTrue(i18n.catalog("en")["texts"])
        self.assertEqual([l["code"] for l in i18n.languages()], ["en"])

    def test_shipped_translations_are_valid_and_complete(self):
        """Překlady v languages/ (čeština) se načtou bez chyb a nic v nich nechybí."""
        i18n.user_dir = lambda: REPO_LANGUAGES
        i18n.reload()
        self.assertEqual(i18n.problems(), [])
        langs = {l["code"]: l for l in i18n.languages()}
        self.assertIn("cs", langs)
        for code, lang in langs.items():
            self.assertEqual(lang["missing"], 0, f"{code}: chybí překlady")

    def test_user_file_override_new_language_and_bad_file(self):
        (self.dir / "cs.yaml").write_text("meta:\n  language: cs\nsettings.app.title: Můj titulek\n", "utf-8")
        (self.dir / "xx.yaml").write_text("meta:\n  language: xx\n  name: Test\nsettings.app.title: <b>x</b>\n", "utf-8")
        (self.dir / "bad.yaml").write_text("meta:\n  language: de\nbroken\n", "utf-8")
        i18n.reload()
        self.assertEqual(i18n.catalog("cs")["texts"]["settings.app.title"], "Můj titulek")
        langs = {l["code"]: l for l in i18n.languages()}
        self.assertIn("xx", langs)
        self.assertGreater(langs["xx"]["missing"], 0)
        self.assertNotIn("de", langs)
        self.assertEqual(len(i18n.problems()), 1)
        self.assertIn(" 3: ", i18n.problems()[0]["error"])  # „řádek 3: …“ / „line 3: …“

    def test_t_params_plural_and_fallback(self):
        (self.dir / "cs.yaml").write_text(
            'meta:\n  language: cs\nt.n:\n  one: "{count} zpráva"\n  few: "{count} zprávy"\n  other: "{count} zpráv"\n'
            't.p: "Ahoj {name} {x.__class__}"\n', "utf-8")
        i18n.reload()
        i18n.set_language("cs")
        self.assertEqual([i18n.t("t.n", count=c) for c in (1, 3, 5)], ["1 zpráva", "3 zprávy", "5 zpráv"])
        self.assertEqual(i18n.t("t.p", name="Eva"), "Ahoj Eva {x.__class__}")
        self.assertEqual(i18n.t("does.not.exist"), "does.not.exist")

    def test_keys_used_in_code_exist(self):
        """Každý klíč z kódu (t('…'), tr("…"), data-i18n) je v angličtině i češtině."""
        import re
        root = Path(__file__).resolve().parent.parent
        js = (root / "static" / "app.js").read_text("utf-8")
        html = (root / "static" / "index.html").read_text("utf-8")
        py = "".join((root / f).read_text("utf-8") for f in
                     ("app.py", "mail.py", "sync.py", "store.py", "google_oauth.py", "db.py", "main.py", "taskbar.py"))
        keys = set(re.findall(r"\bt[n]?\(\s*'([A-Za-z0-9_.\-]+)'", js))
        keys |= set(re.findall(r'data-i18n(?:-[a-z-]+)?="([^"]+)"', html))
        keys |= set(re.findall(r"dataset\.i18n\w*\s*=\s*'([^']+)'", js))
        keys |= set(re.findall(r"""\b(?:tr|_tr|i18n\.t)\(\s*["']([A-Za-z0-9_.\-]+)["']""", py))
        i18n.user_dir = lambda: REPO_LANGUAGES
        i18n.reload()
        for lang in ("en", "cs"):
            texts = i18n._catalogs[lang]["texts"]
            self.assertEqual(sorted(k for k in keys if k not in texts), [], f"{lang}: chybějící klíče")

    def test_platform_variant(self):
        """Na macOS má „<klíč>.macos“ přednost; bez přeložené varianty zůstane přeložený text."""
        (self.dir / "cs.yaml").write_text('meta:\n  language: cs\nv.a: "Windows cs"\nv.a.macos: "macOS cs"\n'
                                          'v.b: "jen Windows cs"\n', "utf-8")
        i18n.reload()
        base = i18n._catalogs["en"]["texts"]
        base.update({"v.a": "Windows", "v.a.macos": "macOS", "v.b": "Windows b", "v.b.macos": "macOS b",
                     "v.c": "Windows c", "v.c.macos": "macOS c"})
        for platform, expected in ((None, ["Windows cs", "jen Windows cs", "Windows c"]),
                                   ("macos", ["macOS cs", "jen Windows cs", "macOS c"])):
            with mock.patch.object(i18n, "PLATFORM", platform):
                i18n.set_language("cs")
                self.assertEqual([i18n.t(k) for k in ("v.a", "v.b", "v.c")], expected)
                texts = i18n.catalog("cs")["texts"]
                self.assertEqual([texts[k] for k in ("v.a", "v.b", "v.c")], expected)

    def test_platform_variants_are_not_missing(self):
        """Překlad bez variant .macos (třeba z doby před verzí pro macOS) nehlásí chybějící texty."""
        en = (Path(i18n.builtin_dir()) / "en.yaml").read_text("utf-8")
        lines = [l for l in en.splitlines() if ".macos:" not in l]
        (self.dir / "de.yaml").write_text("\n".join(lines).replace("language: en", "language: de", 1), "utf-8")
        i18n.reload()
        self.assertEqual({l["code"]: l["missing"] for l in i18n.languages()}["de"], 0)

    def test_resolve(self):
        i18n.reload()
        self.assertEqual(i18n.resolve("cs"), "en")  # čeština není v aplikaci, jen jako soubor
        i18n.user_dir = lambda: REPO_LANGUAGES
        i18n.reload()
        self.assertEqual(i18n.resolve("cs"), "cs")
        self.assertEqual(i18n.resolve("zz"), "en")
        self.assertEqual(i18n.resolve(""), "en")  # nezvolený jazyk = angličtina, ne jazyk Windows

    def test_has_user_files(self):
        i18n.reload()
        self.assertFalse(i18n.has_user_files())
        (self.dir / "de.yaml").write_text("meta:\n  language: de\n  name: Deutsch\nnav.important: Wichtig\n", "utf-8")
        i18n.reload()
        self.assertTrue(i18n.has_user_files())


if __name__ == "__main__":
    unittest.main()
