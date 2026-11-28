#!/bin/sh
set -eu

BASE="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
ENV_FILE="$BASE/.env"

if [ ! -f "$ENV_FILE" ]; then
    echo "Error: $ENV_FILE not found" >&2
    exit 1
fi

set -a
. "$ENV_FILE"
set +a

if [ -z "${TELEGRAM_API_ID:-}" ] || [ -z "${TELEGRAM_API_HASH:-}" ]; then
    echo "Error: TELEGRAM_API_ID and TELEGRAM_API_HASH must be set in .env" >&2
    exit 1
fi

BOT_API_DATA="$BASE/data/bot-api"
mkdir -p "$BOT_API_DATA"
chmod 777 "$BOT_API_DATA"

docker rm -f savebot-telegram-bot-api >/dev/null 2>&1 || true

docker run -d \
    --name savebot-telegram-bot-api \
    --restart unless-stopped \
    -e TELEGRAM_API_ID="$TELEGRAM_API_ID" \
    -e TELEGRAM_API_HASH="$TELEGRAM_API_HASH" \
    -e TELEGRAM_LOCAL=1 \
    -p 127.0.0.1:8082:8081 \
    -v "$BOT_API_DATA:/var/lib/telegram-bot-api" \
    aiogram/telegram-bot-api:latest

echo "savebot-telegram-bot-api started on http://127.0.0.1:8082"
