#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "Не найден Python 3.11+. Установите Python и повторите запуск." >&2
  exit 1
fi
"$PYTHON_BIN" - <<'PY'
import sys
if sys.version_info < (3, 11):
    raise SystemExit("Нужен Python 3.11 или новее")
print("Python", sys.version.split()[0])
PY
"$PYTHON_BIN" -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
if [[ "${1:-}" == "--browser" ]]; then
  .venv/bin/python -m playwright install chromium
fi
if [[ ! -f .env ]]; then cp .env.example .env; fi
echo "Установка завершена. Отредактируйте config.yaml и .env при необходимости, затем запустите ./start.sh"
