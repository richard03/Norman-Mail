#!/bin/bash
# Spustí Norman Mail přímo ze zdrojových kódů (bez sestavení .app) – pro vyzkoušení změn. Protějšek start.bat.
# Běží vždy jen jedna instance pro jedna data: pokud už běží NormanMail.app, nabídne jeho zavření,
# jinak by se jen přepnulo do okna staré verze.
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
  echo "Vytvářím virtuální prostředí..."
  PY=$(find_python) || { echo "Instalace selhala. Je nainstalovaný Python 3.10+? (např. brew install python@3.13)"; exit 1; }
  "$PY" -m venv .venv
fi
.venv/bin/python -m pip --version >/dev/null 2>&1 || .venv/bin/python -m ensurepip >/dev/null  # venv bez pipu (uv)
# závislosti doinstalovat při prvním spuštění a vždy, když se změní requirements-macos.txt
if ! cmp -s requirements-macos.txt .venv/requirements.installed; then
  echo "Instaluji závislosti..."
  .venv/bin/python -m pip install -q --require-hashes -r requirements-macos.txt
  cp requirements-macos.txt .venv/requirements.installed
fi

if pgrep -f "NormanMail.app/Contents/MacOS/NormanMail" >/dev/null; then
  echo "Běží nainstalovaná aplikace NormanMail.app. Verze ze zdrojáků se spustí až po jejím zavření."
  read -r -p "Zavřít NormanMail.app a spustit verzi ze zdrojáků? [a/N] " answer
  case "$answer" in a|A|y|Y) ;; *) exit 0 ;; esac
  osascript -e 'tell application id "io.github.richard03.normanmail" to quit' >/dev/null 2>&1 || true
  # počkat, až skončí (nejdéle asi 15 s), pak případně ukončit natvrdo
  for _ in $(seq 1 15); do
    pgrep -f "NormanMail.app/Contents/MacOS/NormanMail" >/dev/null || break
    sleep 1
  done
  pkill -f "NormanMail.app/Contents/MacOS/NormanMail" >/dev/null 2>&1 || true
fi

.venv/bin/python wasmtime_native.py
exec .venv/bin/python main.py
