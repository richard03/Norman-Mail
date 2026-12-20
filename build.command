#!/bin/bash
# Sestaví Norman Mail pro macOS (protějšek build.bat):
#   dist/NormanMail.app                      - celá aplikace včetně Pythonu (nastavení sestavení je v NormanMail-macOS.spec)
#   dist/NormanMail-macOS-<arch>.zip         - totéž zabalené pro vydání a automatické aktualizace (tools/release.py --macos)
# Portable režim: vedle NormanMail.app stačí položit soubor portable.txt (assets/portable.txt).
# Ladění: NORMANMAIL_PYTHON=/cesta/k/python3 vybere Python (3.10+), jinak se použije první nalezený.
set -euo pipefail
cd "$(dirname "$0")"

find_python() {
  for p in "${NORMANMAIL_PYTHON:-}" python3.13 python3.12 python3.11 python3.10 python3; do
    [ -n "$p" ] || continue
    command -v "$p" >/dev/null 2>&1 || continue
    if "$p" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      echo "$p"; return 0
    fi
  done
  return 1
}

if [ ! -x .venv/bin/python ]; then
  PY=$(find_python) || { echo "Chybí Python 3.10+ (např. brew install python@3.13)."; exit 1; }
  "$PY" -m venv .venv
fi
.venv/bin/python -m pip --version >/dev/null 2>&1 || .venv/bin/python -m ensurepip >/dev/null  # venv bez pipu (uv)
.venv/bin/python -m pip install -q --require-hashes -r requirements-macos.txt -r requirements-build-macos.txt

.venv/bin/pyinstaller --noconfirm --clean NormanMail-macOS.spec

ARCH=$(.venv/bin/python -c 'import platform; print(platform.machine())')
ZIP="dist/NormanMail-macOS-$ARCH.zip"
rm -f "$ZIP"
ditto -c -k --keepParent dist/NormanMail.app "$ZIP"

echo
echo "Hotovo: dist/NormanMail.app ($ARCH), $ZIP"
