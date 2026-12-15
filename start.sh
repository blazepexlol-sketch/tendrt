#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
if [[ ! -x .venv/bin/python ]]; then
  echo "Сначала выполните ./install.sh" >&2
  exit 1
fi
exec .venv/bin/python -m uvicorn app.web.main:app --host "${TENDER_HOST:-127.0.0.1}" --port "${TENDER_PORT:-3000}" --no-access-log
