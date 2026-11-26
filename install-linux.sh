#!/usr/bin/env bash
# Instalace TWS-opce na Linuxu (Debian / Ubuntu): doinstaluje přes apt Python 3
# a podporu venv, pak nechá run.sh připravit .venv a závislosti. Použití je popsané v README.
set -euo pipefail

cd "$(dirname "$0")"

PYTHON_BIN="${PYTHON:-python3}"

SUDO=""
[ "$(id -u)" -ne 0 ] && SUDO="sudo"

apt_install() {
    command -v apt-get >/dev/null 2>&1 || {
        echo "CHYBA: chybí balíčky ($*) a apt-get není k dispozici – nainstaluj je ručně." >&2
        exit 1
    }
    echo "==> Instaluji systémové balíčky: $*"
    $SUDO apt-get update -qq
    $SUDO apt-get install -y "$@"
}

# Python 3 i s podporou venv (na Debianu / Ubuntu je venv i ensurepip v balíčku python3.X-venv)
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    apt_install python3 python3-venv
elif ! "$PYTHON_BIN" -c 'import venv, ensurepip' >/dev/null 2>&1; then
    apt_install "python$("$PYTHON_BIN" -c 'import sys; print("%d.%d" % sys.version_info[:2])')-venv"
fi
echo "==> Python: $("$PYTHON_BIN" --version) ($(command -v "$PYTHON_BIN")), podpora venv v pořádku"

# --force: prostředí vždy vytvořit od nuly
[ "${1:-}" = "--force" ] && rm -rf .venv

echo "==> Kontroluji virtuální prostředí a závislosti"
./run.sh --install-only
echo "==> Hotovo, prostředí je připravené. Aplikaci spustíš příkazem: ./run.sh"
