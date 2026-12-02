#!/usr/bin/env bash
# Spuštění aplikace na macOS a Linuxu.
# Skript sám najde interpret, při prvním spuštění založí virtuální prostředí
# a doinstaluje závislosti. Případné přepínače se předávají aplikaci,
# například: ./run.sh --no-connect
set -euo pipefail

cd "$(dirname "$0")"

VENV=".venv"
# Značka poslední instalace – při změně requirements.txt se závislosti doinstalují
STAMP="$VENV/.requirements-installed"

# Přednost má interpret z proměnné PYTHON; na macOS bývá k dispozici pouze python3,
# na některých distribucích jen python
najdi_python() {
  for kandidat in ${PYTHON:-} python3 python; do
    if command -v "$kandidat" >/dev/null 2>&1; then
      # Aplikace vyžaduje Python 3.11 nebo novější (podmínka ib_async 3)
      if "$kandidat" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        echo "$kandidat"
        return 0
      fi
    fi
  done
  return 1
}

# Prostředí se založí znovu i tehdy, když je nekompletní (bez pipu) – to se stane,
# vznikne-li dřív, než je v systému balíček python3.X-venv
if [ ! -x "$VENV/bin/pip" ]; then
  PYTHON="$(najdi_python)" || {
    echo "Nenalezen Python 3.11 nebo novější. Nainstalujte jej z https://www.python.org/downloads/" >&2
    exit 1
  }
  echo "Zakládám virtuální prostředí ($("$PYTHON" --version)) ..."
  "$PYTHON" -m venv --clear "$VENV" || {
    echo "Virtuální prostředí nejde založit. Na Linuxu (Debian / Ubuntu) spusťte ./install-linux.sh" >&2
    exit 1
  }
fi

# Závislosti při prvním běhu, po změně requirements.txt nebo po nedokončené instalaci
if [ ! -f "$STAMP" ] || [ requirements.txt -nt "$STAMP" ]; then
  "$VENV/bin/pip" install --quiet --upgrade pip
  echo "Instaluji závislosti ..."
  "$VENV/bin/pip" install --quiet -r requirements.txt
  touch "$STAMP"
fi

# --install-only: jen připravit prostředí, aplikaci nespouštět
[ "${1:-}" = "--install-only" ] && exit 0

exec "$VENV/bin/python" main.py "$@"
