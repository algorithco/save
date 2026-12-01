#!/bin/sh
# Start the Local Bot API server (needed for uploads up to 2000 MB) in Docker.
#
# Prefer `docker compose up -d` - it needs no host permission tweaks. This script is for
# running the bot itself outside Docker.
#
# Optional environment:
#   BOT_API_IMAGE     image to run (default aiogram/telegram-bot-api:latest; pin a tag/digest!)
#   BOT_API_DIR_MODE  chmod mode of data/bot-api (default 777, see the note below)
set -eu

BASE="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
ENV_FILE="$BASE/.env"

if [ ! -f "$ENV_FILE" ]; then
    echo "Error: $ENV_FILE not found" >&2
    exit 1
fi

# Read single values from .env WITHOUT sourcing it: executing the file as shell code would
# run (or mangle) any "$", backtick or ";" in an unrelated value.
get_env() {
    sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$ENV_FILE" \
        | tail -n 1 \
        | tr -d '\r' \
        | sed -e 's/[[:space:]]#.*$//' -e 's/[[:space:]]*$//' -e "s/^[\"']//" -e "s/[\"']\$//"
}

TELEGRAM_API_ID="$(get_env TELEGRAM_API_ID)"
TELEGRAM_API_HASH="$(get_env TELEGRAM_API_HASH)"

if [ -z "$TELEGRAM_API_ID" ] || [ -z "$TELEGRAM_API_HASH" ]; then
    echo "Error: TELEGRAM_API_ID and TELEGRAM_API_HASH must be set in .env" >&2
    exit 1
fi

BOT_API_DATA="$BASE/data/bot-api"
BOT_API_IMAGE="${BOT_API_IMAGE:-aiogram/telegram-bot-api:latest}"
BOT_API_DIR_MODE="${BOT_API_DIR_MODE:-777}"

mkdir -p "$BOT_API_DATA"
# The server runs as an unprivileged user inside the container and has to be able to write
# here, which is why the default is wide open. The directory holds folders named after your
# bot token plus every file the server downloaded, so on a SHARED host tighten it (for
# example BOT_API_DIR_MODE=770 together with a matching group) or use docker compose.
chmod "$BOT_API_DIR_MODE" "$BOT_API_DATA"
if [ "$BOT_API_DIR_MODE" = "777" ]; then
    echo "Note: $BOT_API_DATA is world-writable (BOT_API_DIR_MODE=777)." >&2
    echo "      Fine on a single-user server; on a shared host see the comment in this script." >&2
fi

docker rm -f savebot-telegram-bot-api >/dev/null 2>&1 || true

docker run -d \
    --name savebot-telegram-bot-api \
    --restart unless-stopped \
    -e TELEGRAM_API_ID="$TELEGRAM_API_ID" \
    -e TELEGRAM_API_HASH="$TELEGRAM_API_HASH" \
    -e TELEGRAM_LOCAL=1 \
    -p 127.0.0.1:8082:8081 \
    -v "$BOT_API_DATA:/var/lib/telegram-bot-api" \
    "$BOT_API_IMAGE"

echo "savebot-telegram-bot-api started on http://127.0.0.1:8082"
