#!/bin/sh
# Update yt-dlp (and gallery-dl) without restarting the bot.
# yt-dlp runs as a subprocess, so the next download uses the new version.
set -eu

BASE="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
PYTHON="${PYTHON:-$BASE/.venv/bin/python}"

"$PYTHON" -m pip install --upgrade --no-cache-dir 'yt-dlp[default]' gallery-dl
"$PYTHON" -m yt_dlp --version
