#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
PROJECT_DIR=$(CDPATH='' cd -- "$SCRIPT_DIR/.." && pwd)
cd "$PROJECT_DIR"

python -m ruff check .
python -m ruff format --check .
python -m mypy src/relay
python -m compileall -q src tests migrations
python -m pytest -q

if command -v shellcheck >/dev/null 2>&1; then
  # SC1091/SC2016 are deliberate: helper paths are dynamic and container-side variables
  # intentionally expand inside `sh -c`.
  shellcheck --severity=warning scripts/*.sh
fi

printf '全部代码门禁通过。\n'

