# SaveBot

A Telegram bot that downloads media from almost any platform, fast.

Send it a link → get the file back, with a live progress bar. Voice messages,
video notes, and videos can also be searched with Shazam to find the full
track and choose from up to five recordings or its music video.

## Features

- **Song search by name** in plain text, with up to five selectable recordings and a music video when available.

- **1,000+ sites** through **yt-dlp** (YouTube, TikTok, Instagram, X/Twitter,
  Facebook, Reddit, Twitch, Vimeo, SoundCloud, VK, Bilibili, Kick, and more).
- **Image posts and albums** through **gallery-dl** (Instagram, Pinterest,
  Pixiv, Tumblr, DeviantArt, Bluesky, Reddit, X/Twitter, VK, Facebook).
- **Optional cobalt fast path** for a self-hosted cobalt instance.
- **Playlist support** with a configurable item cap (`/playlist <url>`).
- **Shazam recognition** from voice messages, video notes, videos, or the
  “🎵 Musiqani yuklash” button under a downloaded video.
- **Video quality**: Auto or Fast (prefers up to 720p). Delivered videos have
  buttons to find their soundtrack or send a separate Telegram video note
  using the first 60 seconds.
- **Live progress**, cancellation button, `file_id` cache for instant repeat
  links, and automatic compression under the upload cap.
- **Local Bot API Server** support: uploads up to 2000 MB instead of 50 MB.
- **Admin tools**: `/stats`, `/broadcast`, `/block`, `/unblock`, `/blocklist`,
  `/cleanup`.
- **Maintenance loop**: stale temp dirs, partial files, and old cache rows are
  cleaned automatically; a disk-space floor is enforced.
- **Anti-spam throttle** and persistent blocklist middleware.

## Quick start

```bash
# 1. create a virtualenv and install Python deps
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. local tools (ffmpeg, deno for YouTube, aria2c) — see PLAN.md Phase 0
#    binaries are expected in ./bin

# 3. configure
cp .env.example .env      # then paste your BOT_TOKEN from @BotFather

# 4. run
.venv/bin/python -m bot.main
```

Run the tests with:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## Commands

| Command | Description |
|---|---|
| `/start` | Main menu |
| `/settings` | Choose video quality |
| `/playlist <url>` | Download the first `PLAYLIST_LIMIT` items |
| `/help` | Help |
| `/stats` | Admin: uptime, active jobs, cache, disk |
| `/broadcast <text>` | Admin: send to all known users (or reply to a message) |
| `/block <id> [reason]` | Admin: block a user |
| `/unblock <id>` | Admin: unblock a user |
| `/blocklist` | Admin: list blocked users |
| `/cleanup` | Admin: run maintenance now |
| `/ping` | Latency check |

## Raising the upload limit (50 MB → 2000 MB with Local Bot API)

Telegram's cloud Bot API (`api.telegram.org`) limits bot uploads to **50 MB**.
Running a local `telegram-bot-api` server raises the cap to **2000 MB**.

1. Get `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` from
   [my.telegram.org/apps](https://my.telegram.org/apps) and add them to `.env`.
2. Start the Local Bot API server (requires Docker access):
   ```bash
   docker compose up -d telegram-bot-api
   ```
3. Log out your bot token from the cloud API **once** (required by Telegram
   before switching to a local server):
   ```bash
   .venv/bin/python scripts/bot_api_logout.py
   ```
4. Enable the local endpoint in `.env` and restart the bot:
   ```env
   BOT_API_URL=http://127.0.0.1:8082
   BOT_API_LOCAL=true
   MAX_UPLOAD_MB=2000
   ```

To run both the bot and the Bot API server in Docker:

```bash
docker compose up -d --build
```

## Configuration (`.env`)

| Key | Default | Meaning |
|---|---|---|
| `BOT_TOKEN` | — | from [@BotFather](https://t.me/botfather) |
| `ADMIN_IDS` | — | comma-separated admin user IDs |
| `BOT_API_URL` | — | Local Bot API base URL (e.g. `http://127.0.0.1:8082`) |
| `BOT_API_LOCAL` | `true` (when `BOT_API_URL` set) | enable local Bot API mode in `aiogram` |
| `BOT_API_DATA_DIR` | `DATA_DIR/bot-api` | path shared with the Local Bot API container |
| `MAX_UPLOAD_MB` | `50` (`2000` if `BOT_API_URL` set) | upload cap in MB |
| `UPLOAD_TIMEOUT` | `120` (`1800` if `BOT_API_URL` set) | HTTP upload timeout in seconds |
| `GLOBAL_CONCURRENCY` | `4` | parallel downloads across all users |
| `USER_RATE_LIMIT` | `0.7` | seconds between expensive updates per user; `0` disables |
| `PLAYLIST_LIMIT` | `50` | items per playlist request (1–50) |
| `GALLERY_LIMIT` | `10` | max files per image/album post |
| `CLEANUP_TTL_HOURS` | `6` | delete temp job dirs older than this |
| `CACHE_TTL_DAYS` | `30` | delete cache rows older than this; `0` disables |
| `MIN_FREE_DISK_MB` | `500` | refuse new jobs below this free-space floor |
| `MAINTENANCE_INTERVAL` | `3600` | seconds between cleanup passes |
| `DATA_DIR` | `./data` | temp download directory |
| `COBALT_API_URL` | — | optional self-hosted cobalt base URL |
| `COBALT_API_KEY` | — | optional cobalt API key |
| `YTDLP_COOKIES` | — | optional Netscape cookies file for private content |
| `YTDLP_IMPERSONATE` | — | e.g. `chrome`; requires `pip install curl_cffi` |
| `USE_ARIA2C` | auto | use aria2c multi-connection downloads when available |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` |

## Jobs and reliability

All expensive actions share bounded admission and ownership-safe cancellation. Downloads,
uploads, searches, recognition, and CPU conversions have independent limits. The defaults
fit a 2-CPU server: two downloads, two uploads, two searches, and one ffmpeg conversion.
`GLOBAL_CONCURRENCY` remains an upper bound on the download pool.
The chat shows one short waiting indicator and the result. Queue positions, technical
stages, and extractor diagnostics stay in server logs. Repeated buttons reuse the same
status message rather than sending a new error each time.

Playlist-only links offer a download button; normal watch links with a playlist parameter
still download one video. YouTube mixes can offer their validated seed track. Playlist
items are sent as they finish, with a summary for partial failures.

Recognition accepts audio files as well as voice messages and videos, checks up to three
15-second windows within a configurable 120-second budget, and caches matches across chats. Each
Shazam lookup has up to 30 seconds. A provider
failure is distinguished from a genuine no-match. Song choices label recording versions,
avoid compilations by default, and offer an explicit alternate-source search.
If song-choice search fails, the identified artist and title stay visible with a direct
song-download button that can try YouTube and SoundCloud. A search failure never becomes
a recognition no-match.
When media is already available in the Local Bot API's shared storage, recognition and
round-video actions read it in place instead of copying the entire original. Derived
files are written into the job's temporary directory and cleaned up there.

`data/jobs.db` records terminal job outcomes and marks old pending work interrupted on
restart. Logs include job IDs, stages, queue waits, timings, and error codes. `/stats`
shows pool capacity, job outcomes, polling health, and provider cooldowns. Check the
credential-free polling heartbeat with:

```bash
.venv/bin/python scripts/healthcheck.py
```

Additional settings: `DOWNLOAD_CONCURRENCY=2`, `PROCESSING_CONCURRENCY=1`,
`SEARCH_CONCURRENCY=2`, `MAX_PENDING_JOBS=20`, `QUEUE_WAIT_SECONDS=180`,
`RECOGNITION_TIMEOUT=120`, and `MAX_DOWNLOAD_MB=2500`. Temporary merges may use up to
twice the source-size budget; disk-space checks continue during processing.

Additional hardening settings: `ALLOWED_USER_IDS` restricts access while always allowing
admins; `MAX_DURATION_MIN=240` rejects live and overlong downloads (`0` disables only the
duration cap); `MAX_RECOGNIZE_MB=50` bounds recognition inputs; and `BLOCK_PRIVATE_URLS=true`
rejects private-network targets. Thumbnail requests validate redirect targets and DNS at
connection time, cap image bytes, and convert previews to small JPEGs. Extractor-internal
redirects still require network-level egress controls for a complete private-network block.

The Local Bot API and its shared storage remain necessary for large Telegram files.
YouTube may challenge the server even with a JS runtime and cookie file installed;
the bot reports that condition and cools down repeated attempts instead of retrying
unrelated extractors. A working authorized session must be verified on the actual server.

## Releases and extractor updates

The tested dependencies are pinned in `requirements.lock.txt`. Build a source bundle
with a version and content hashes using:

```bash
.venv/bin/python scripts/package_release.py
```

The output under `data/releases` includes an explicit file allowlist and `RELEASE.json`.
It excludes tokens, cookies, SSH keys, virtual environments, and runtime data. Test the
bundle with an isolated data directory before deployment. Keep persistent data and `.env`
outside release directories, retain the previous release, and verify the polling heartbeat
after switching releases. On systemd, `RestartPreventExitStatus=78` prevents restart loops
when Telegram rejects bot authorization.

To prepare an extractor update without changing the running environment:

```bash
./scripts/update_ytdlp.sh
```

This creates a candidate dependency lock after running the unit tests in an isolated
environment. Validate live source access separately, then rebuild and deploy a new release.

## Project layout

```
bot/            aiogram handlers, middlewares, config, keyboards
core/           cache, users/blocklist, disk limits, maintenance
engines/        router, yt-dlp, gallery-dl, cobalt, ffmpeg, Shazam
scripts/        helpers (cloud API logOut, yt-dlp updater, Bot API launcher)
uploader.py     chooses the right Telegram send* method
docker-compose.yml  bot + Local Bot API server (2000 MB limit)
Dockerfile      container image for the bot
bin/            local binaries (gitignored)
data/           temp downloads, cache, prefs (gitignored)
```

## Notes / limits

- Instagram, X/Twitter, and similar sites often require cookies or
  `YTDLP_IMPERSONATE=chrome` plus `curl_cffi`.
- YouTube JS challenges may require `deno` in `./bin` or on `PATH`.
- `file_id` caching works best for single videos/audio; albums are cached
  per item.
- The bot is intended for personal use. Respect each platform's terms.
