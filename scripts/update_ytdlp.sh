#!/bin/sh
# Prepare and test a candidate without changing the active release.
set -eu

BASE="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
PYTHON="${PYTHON:-$BASE/.venv/bin/python}"

exec "$PYTHON" "$BASE/scripts/prepare_update.py"
