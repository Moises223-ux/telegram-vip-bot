#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! "$PYTHON_BIN" -m venv --help >/dev/null 2>&1; then
  echo "Python 3 com módulo venv é necessário. Instale python3-venv e tente novamente."
  exit 1
fi

if [ ! -x .venv/bin/python ]; then
  echo "Criando ambiente virtual (.venv)..."
  "$PYTHON_BIN" -m venv .venv
fi

echo "Instalando dependências..."
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -r requirements.txt

exec .venv/bin/python setup.py
