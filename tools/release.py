"""Vydání nové verze Norman Mail na GitHub Releases (odtud si ji aplikace sama stáhne, viz updater.py).

Jednorázově vytvořit pár klíčů pro podepisování aktualizací:
    .venv\\Scripts\\python tools\\release.py --genkey
  Soukromý klíč se uloží do %USERPROFILE%\\.normanmail\\release_key (mimo repozitář, zálohujte ho,
  bez něj už žádnou aktualizaci nepodepíšete). Vypsaný veřejný klíč patří do updater.PUBLIC_KEY.

OAuth klient pro přihlášení přes Google (přibalí se do exe, viz google_client.py):
  %USERPROFILE%\\.normanmail\\google_client.json (JSON stažený z Google Cloud Console). Bez něj vydání neproběhne.

Vydání (nejdřív zvyšte VERSION ve version.py, commitněte a pushněte):
    .venv\\Scripts\\python tools\\release.py --notes "Co je nového"      (nebo --notes-file soubor.txt)
  Zkontroluje čistý strom a novou verzi, sestaví dist\\NormanMail.exe, vytvoří a podepíše
  dist\\latest.json a přes GitHub CLI (gh) založí release vX.Y.Z se soubory NormanMail.exe,
  latest.json a latest.json.sig a s překlady z languages\\*.yaml (jejich SHA-256 je v podepsaném latest.json,
  aplikace podle něj překlady stahuje a aktualizuje – viz langupdate.py) a šablonou translation-template.yaml. Bez gh (nebo s --no-publish) jen připraví soubory k ručnímu nahrání.

Verze pro macOS (na Macu, až po vydání pro Windows; soukromý klíč zkopírujte do ~/.normanmail/release_key):
    .venv/bin/python tools/release.py --macos --notes "Co je nového"
  Sestaví dist/NormanMail.app (build.command) a dist/NormanMail-macOS-<arch>.zip, vytvoří a podepíše
  dist/latest-macos-<arch>.json a přes gh je přidá do už existujícího release vX.Y.Z. Pro Apple Silicon
  i Intel spusťte zvlášť na každé architektuře (nebo s Pythonem pro x86_64 pod Rosettou).

Vydání přes GitHub Actions (.github/workflows/release.yml) – doporučený postup:
    git tag -a v1.2.3 -F poznamky.txt        (poznámky k vydání = text anotovaného tagu)
    git push origin v1.2.3
  Workflow sestaví Windows, macOS arm64 a x86_64, spustí testy a po schválení (environment „release“)
  vše podepíše klíčem ze secretu RELEASE_KEY a založí koncept vydání (tools/release.py --ci dist).
  Zveřejnění: tools/release.py --publish, nebo tlačítko Publish release na GitHubu.

Ruční vydání pro Windows i macOS najednou (uživatelé ho uvidí, až bude kompletní):
    .venv\\Scripts\\python tools\\release.py --draft --notes-file poznamky.txt     (Windows: tag + koncept)
    .venv/bin/python tools/release.py --macos --notes-file poznamky.txt           (Mac: arm64, pak x86_64)
    .venv\\Scripts\\python tools\\release.py --publish                             (zkontroluje soubory a zveřejní)
  Koncept (draft) nevidí veřejnost ani aplikace (ta se ptá na releases/latest), takže nikomu nenabídne
  aktualizaci, dokud nejsou nahrané všechny platformy.
"""

import argparse
import datetime
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import ed25519  # noqa: E402
import google_client  # noqa: E402
import i18n  # noqa: E402
import updater  # noqa: E402
from version import VERSION  # noqa: E402

KEY_FILE = Path(os.environ.get("NORMANMAIL_RELEASE_KEY") or Path.home() / ".normanmail" / "release_key")
DIST = ROOT / "dist"
TEMPLATE = "translation-template.yaml"  # anglická šablona pro nový překlad (příloha release)


def die(msg):
    print("CHYBA:", msg)
    sys.exit(1)


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()


def genkey():
    if KEY_FILE.exists():
        die(f"{KEY_FILE} už existuje. Nový klíč by znamenal, že nainstalované verze odmítnou další aktualizace.")
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    secret = secrets.token_bytes(32)
    with open(KEY_FILE, "x", encoding="ascii") as f:
        f.write(secret.hex() + "\n")
    print("Soukromý klíč:", KEY_FILE, "(zálohujte ho a nikomu nedávejte)")
    print("Veřejný klíč do updater.PUBLIC_KEY:", ed25519.public_key(secret).hex())


def load_key() -> bytes:
    try:
        secret = bytes.fromhex(KEY_FILE.read_text("ascii").strip())
    except (OSError, ValueError) as e:
        die(f"Soukromý klíč {KEY_FILE} nejde načíst ({e}). Vytvořte ho přes --genkey.")
    if ed25519.public_key(secret) != updater.PUBLIC_KEY:
        die("Soukromý klíč nepatří k updater.PUBLIC_KEY – aplikace by aktualizaci odmítla.")
    return secret


def check_google_client():
    """Vydání musí mít vestavěného OAuth klienta, jinak by uživatelé museli zadávat Client ID a Secret."""
    src = google_client.build_client_file()
    try:
        ok = google_client.parse_client(src.read_text("utf-8"))
    except OSError:
        ok = None
    if not ok:
        die(f"{src} chybí nebo neobsahuje platného OAuth klienta (Client ID a Secret, viz README → Gmail).")


def check_repo(tag):
    if git("status", "--porcelain"):
        die("V repozitáři jsou necommitnuté změny.")
    git("fetch", "--quiet", "origin")
    if git("rev-parse", "HEAD") != git("rev-parse", "origin/main"):
        die("HEAD není totožný s origin/main – pushněte (nebo stáhněte) změny.")
    if git("tag", "-l", tag) or git("ls-remote", "--tags", "origin", f"refs/tags/{tag}"):
        die(f"Verze {tag} už existuje – zvyšte VERSION ve version.py.")


def check_repo_macos(tag):
    """macOS se přidává k vydání, které už založilo vydání pro Windows (stejný commit, stejná verze)."""
    if git("status", "--porcelain"):
        die("V repozitáři jsou necommitnuté změny.")
    git("fetch", "--quiet", "--tags", "origin")
    if not git("ls-remote", "--tags", "origin", f"refs/tags/{tag}"):
        die(f"Vydání {tag} zatím neexistuje – nejdřív ho založte na Windows (tools\\release.py).")
    if git("rev-parse", "HEAD") != git("rev-parse", f"{tag}^{{commit}}"):
        die(f"HEAD není commit vydání {tag} – přepněte se na něj (git checkout {tag}).")


def find_gh():
    return shutil.which("gh") or next((str(p) for p in (Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
                                                        / "GitHub CLI" / "gh.exe",) if p.is_file()), None)


def publish(tag, allow_missing):
    """Zveřejní koncept vydání, až obsahuje soubory pro všechny platformy."""
    gh = find_gh() or die("GitHub CLI (gh) není nainstalované.")
    out = subprocess.run([gh, "release", "view", tag, "--repo", updater.REPO, "--json", "isDraft,assets"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    info = json.loads(out)
    if not info["isDraft"]:
        die(f"Vydání {tag} už je zveřejněné.")
    have = {a["name"] for a in info["assets"]}
    need = [updater.ASSET, updater.MANIFEST, updater.MANIFEST + ".sig"]
    for arch in ("arm64", "x86_64"):
        need += [f"NormanMail-macOS-{arch}.zip", f"latest-macos-{arch}.json", f"latest-macos-{arch}.json.sig"]
    missing = [n for n in need if n not in have]
    if missing:
        print("V konceptu", tag, "chybí:\n  " + "\n  ".join(missing))
        if not allow_missing:
            die("Nahrajte chybějící soubory, nebo zveřejněte i tak s --allow-missing.")
    subprocess.run([gh, "release", "edit", tag, "--repo", updater.REPO, "--draft=false", "--latest"],
                   cwd=ROOT, check=True)
    print("Zveřejněno:", f"https://github.com/{updater.REPO}/releases/tag/{tag}")


def release_ci(dist: Path, tag: str, notes: str, secret: bytes):
    """GitHub Actions: soubory všech platforem z dist podepíše a založí z nich koncept vydání tag.
    Tag (vX.Y.Z) už existuje (workflow ho spustil) a musí odpovídat VERSION ve version.py."""
    ref = os.environ.get("GITHUB_REF_NAME", "")
    if ref != tag:
        die(f"Workflow běží pro {ref or '(žádný tag)'}, ale version.py má verzi {VERSION} ({tag}).")
    assets = {updater.ASSET: updater.MANIFEST}
    for arch in ("arm64", "x86_64"):
        assets[f"NormanMail-macOS-{arch}.zip"] = f"latest-macos-{arch}.json"
    missing = [a for a in assets if not (dist / a).is_file()]
    if missing:
        die("Chybí sestavené soubory: " + ", ".join(missing))
    files = []
    for asset, man in assets.items():
        body = manifest(dist / asset, notes)
        sig = ed25519.sign(secret, body)
        if not ed25519.verify(updater.PUBLIC_KEY, body, sig):
            die("Podpis nejde ověřit.")
        (dist / man).write_bytes(body)
        (dist / (man + ".sig")).write_text(sig.hex() + "\n", "ascii")
        files += [str(dist / n) for n in (asset, man, man + ".sig")]
        print(man, "→", json.loads(body)["sha256"])
    files += [str(p) for p in sorted((ROOT / "languages").glob("*.yaml")) if not p.name.startswith("_")]
    template = dist / TEMPLATE
    template.write_text((ROOT / "static" / "i18n" / "en.yaml").read_text("utf-8"), "utf-8")
    files.append(str(template))
    gh = find_gh() or die("GitHub CLI (gh) není k dispozici.")
    view = subprocess.run([gh, "release", "view", tag, "--repo", updater.REPO, "--json", "isDraft"],
                          cwd=ROOT, capture_output=True, text=True)
    if view.returncode == 0:
        if not json.loads(view.stdout)["isDraft"]:
            die(f"Vydání {tag} už je zveřejněné – nic se nenahrává.")
        subprocess.run([gh, "release", "upload", tag, *files, "--repo", updater.REPO, "--clobber"],
                       cwd=ROOT, check=True)
    else:
        subprocess.run([gh, "release", "create", tag, *files, "--repo", updater.REPO, "--draft", "--verify-tag",
                        "--title", f"Norman Mail {VERSION}", "--notes", notes or f"Norman Mail {VERSION}"],
                       cwd=ROOT, check=True)
    print("Koncept vydání (zatím neveřejný):", f"https://github.com/{updater.REPO}/releases/tag/{tag}")


def build_macos():
    subprocess.run(["./build.command"], cwd=ROOT, check=True)


def build():
    pyinstaller = ROOT / ".venv" / "Scripts" / "pyinstaller.exe"
    subprocess.run([str(pyinstaller), "--noconfirm", "--clean", "NormanMail.spec"], cwd=ROOT, check=True)


def manifest(exe: Path, notes: str) -> bytes:
    data = exe.read_bytes()
    info = {
        "version": VERSION,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "date": datetime.date.today().isoformat(),
        "notes": notes,
        "languages": languages(),  # překlady ke stažení a k aktualizaci v aplikaci (langupdate.py)
    }
    return (json.dumps(info, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def languages():
    """Oficiální překlady pro latest.json: {kód: {name, sha256, size}} (soubor se musí jmenovat <kód>.yaml)."""
    out = {}
    for p in sorted((ROOT / "languages").glob("*.yaml")):
        if p.name.startswith("_"):
            continue
        meta, _ = i18n.load_file(p)
        if p.stem != meta["language"]:
            die(f"{p.name}: soubor se musí jmenovat {meta['language']}.yaml (podle meta.language).")
        data = p.read_bytes()
        out[meta["language"]] = {"name": meta["name"], "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    return out


def main():
    sys.stdout.reconfigure(encoding="utf-8")  # poznámky k vydání (→, uvozovky) v konzoli Windows (cp1250)
    ap = argparse.ArgumentParser(description="Vydání Norman Mail na GitHub Releases")
    ap.add_argument("--genkey", action="store_true", help="jednorázově vytvořit klíč pro podepisování")
    ap.add_argument("--notes", default="", help="poznámky k vydání (ukážou se v aplikaci)")
    ap.add_argument("--notes-file", help="poznámky k vydání ze souboru (UTF-8)")
    ap.add_argument("--no-build", action="store_true", help="použít už sestavený dist\\NormanMail.exe")
    ap.add_argument("--no-publish", action="store_true", help="jen připravit soubory v dist\\")
    ap.add_argument("--allow-dirty", action="store_true", help="přeskočit kontrolu repozitáře (jen na zkoušku)")
    ap.add_argument("--macos", action="store_true", help="přidat k vydání verzi pro macOS (spouštět na Macu)")
    ap.add_argument("--draft", action="store_true",
                    help="založit vydání jako koncept (pushne tag, zveřejní se až přes --publish)")
    ap.add_argument("--publish", action="store_true", help="zveřejnit koncept vydání se všemi platformami")
    ap.add_argument("--allow-missing", action="store_true", help="s --publish: zveřejnit i bez některé platformy")
    ap.add_argument("--ci", metavar="DIST", help="GitHub Actions: podepsat sestavené soubory všech platforem "
                                                 "ve složce DIST a založit z nich koncept vydání")
    args = ap.parse_args()
    if args.genkey:
        return genkey()

    tag = f"v{VERSION}"
    if args.publish:
        return publish(tag, args.allow_missing)
    notes = Path(args.notes_file).read_text("utf-8").strip() if args.notes_file else args.notes.strip()
    secret = load_key()
    if args.ci:
        return release_ci(Path(args.ci), tag, notes, secret)
    if args.macos:
        return release_macos(args, tag, notes, secret)
    if not args.allow_dirty:
        check_repo(tag)
    if not args.no_build:
        check_google_client()
        build()
    exe = DIST / updater.ASSET
    if not exe.is_file():
        die(f"{exe} neexistuje.")

    body = manifest(exe, notes)
    sig = ed25519.sign(secret, body)
    if not ed25519.verify(updater.PUBLIC_KEY, body, sig):
        die("Podpis nejde ověřit.")
    (DIST / updater.MANIFEST).write_bytes(body)
    (DIST / (updater.MANIFEST + ".sig")).write_text(sig.hex() + "\n", "ascii")
    files = [str(DIST / n) for n in (updater.ASSET, updater.MANIFEST, updater.MANIFEST + ".sig")]
    # překlady (nejsou v exe) jako samostatné soubory ke stažení, k tomu anglická šablona pro nový překlad
    files += [str(p) for p in sorted((ROOT / "languages").glob("*.yaml")) if not p.name.startswith("_")]
    template = DIST / TEMPLATE
    template.write_text((ROOT / "static" / "i18n" / "en.yaml").read_text("utf-8"), "utf-8")
    files.append(str(template))
    print(body.decode("utf-8"))

    if args.no_publish or args.allow_dirty:
        print("Soubory k nahrání do release", tag, ":\n  " + "\n  ".join(files))
        return
    gh = find_gh()
    if not gh:
        print("GitHub CLI (gh) není nainstalované (winget install GitHub.cli). Založte release", tag,
              f"na https://github.com/{updater.REPO}/releases/new ručně a nahrajte:\n  " + "\n  ".join(files))
        return
    extra = ["--target", "main"]
    if args.draft:
        # koncept tag sám nevytvoří, Mac ho ale potřebuje (check_repo_macos, git checkout vX.Y.Z)
        git("tag", "-a", tag, "-m", f"Norman Mail {VERSION}")
        git("push", "origin", f"refs/tags/{tag}")
        extra = ["--draft", "--verify-tag"]
    subprocess.run([gh, "release", "create", tag, *files, "--repo", updater.REPO, *extra,
                    "--title", f"Norman Mail {VERSION}", "--notes", notes or f"Norman Mail {VERSION}"],
                   cwd=ROOT, check=True)
    if args.draft:
        print("Koncept vydání (zatím neveřejný):", f"https://github.com/{updater.REPO}/releases/tag/{tag}")
        print("Dál: na Macu git checkout", tag, "a tools/release.py --macos, pak tools\\release.py --publish")
    else:
        print("Vydáno:", f"https://github.com/{updater.REPO}/releases/tag/{tag}")


def release_macos(args, tag, notes, secret):
    if sys.platform != "darwin":
        die("--macos se spouští na Macu.")
    if not args.allow_dirty:
        check_repo_macos(tag)
    if not args.no_build:
        check_google_client()
        build_macos()
    archive = DIST / updater.MAC_ASSET
    if not archive.is_file():
        die(f"{archive} neexistuje.")
    body = manifest(archive, notes)
    sig = ed25519.sign(secret, body)
    if not ed25519.verify(updater.PUBLIC_KEY, body, sig):
        die("Podpis nejde ověřit.")
    (DIST / updater.MAC_MANIFEST).write_bytes(body)
    (DIST / (updater.MAC_MANIFEST + ".sig")).write_text(sig.hex() + "\n", "ascii")
    files = [str(DIST / n) for n in (updater.MAC_ASSET, updater.MAC_MANIFEST, updater.MAC_MANIFEST + ".sig")]
    print(body.decode("utf-8"))
    gh = shutil.which("gh")
    if args.no_publish or args.allow_dirty or not gh:
        print("Soubory k nahrání do release", tag, "(brew install gh pro automatické nahrání):\n  " + "\n  ".join(files))
        return
    subprocess.run([gh, "release", "upload", tag, *files, "--repo", updater.REPO, "--clobber"], cwd=ROOT, check=True)
    print("Přidáno do vydání:", f"https://github.com/{updater.REPO}/releases/tag/{tag}")


if __name__ == "__main__":
    main()
