# SaveBot

A Telegram bot that downloads media from almost any platform, fast.

Send it a link → get the file back, with a live progress bar.

## Supported platforms

Anything **yt-dlp** supports (1,000+ sites): YouTube, TikTok, Instagram,
X/Twitter, Facebook, Reddit, Twitch, Vimeo, SoundCloud, VK, Bilibili, Tumblr,
Kick, Dailymotion, Pinterest, and more — plus direct `.mp4` / `.m3u8` / image
URLs.

## Quick start

```bash
# 1. create a virtualenv and install Python deps
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. local tools (ffmpeg, deno for YouTube, aria2c) - see PLAN.md Phase 0
#    binaries are expected in ./bin

# 3. configure
cp .env.example .env      # then paste your BOT_TOKEN from @BotFather

# 4. run
.venv/bin/python -m bot.main
```

## Configuration (`.env`)

| Key | Default | Meaning |
|---|---|---|
| `BOT_TOKEN` | — | from [@BotFather](https://t.me/botfather) |
| `ADMIN_IDS` | — | comma-separated admin user IDs |
| `MAX_UPLOAD_MB` | `50` | Telegram cloud Bot API upload cap |
| `GLOBAL_CONCURRENCY` | `4` | parallel downloads across all users |
| `DATA_DIR` | `./data` | temp download directory |

## Architecture

```
link → engines/router → yt-dlp | gallery-dl | cobalt
                      → engines/postprocess (ffmpeg, only if oversized)
                      → uploader (sendVideo / sendAudio / sendDocument)
```

Speed comes from: `-N 16` concurrent fragments, a 1 MB download buffer,
throttle detection, h264/mp4 format selection (no remux), a `file_id` cache
for repeat links, and `ffmpeg -c copy` instead of re-encoding.

See **PLAN.md** for the full design, phases, and the 50 MB → 2000 MB upgrade
path (Local Bot API server).

## Project layout

```
bot/            aiogram handlers + config
engines/        yt-dlp wrapper, ffmpeg post-processing
uploader.py     chooses the right Telegram send* method
bin/            local binaries (gitignored)
data/           temp downloads (gitignored)
```
