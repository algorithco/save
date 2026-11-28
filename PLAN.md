# SaveBot — Telegram Media Downloader: Build Plan

> Goal: a Telegram bot that downloads media from **almost all platforms** and delivers it **as fast as possible**.

---

## 1. Executive summary

| Layer | Choice | Why |
|---|---|---|
| Bot framework | **aiogram 3.34** (async) | Modern, fast, native asyncio, great middleware system |
| Video/audio engine | **yt-dlp** (subprocess) | 1,000+ supported sites — covers "almost all platforms" |
| Image/gallery engine | **gallery-dl** | Instagram photos/stories, Twitter images, Pinterest, Pixiv, Bluesky, Reddit, DeviantArt |
| Fast direct-link engine | **cobalt** (self-hosted, optional) | Very fast for YT/X/IG/TikTok; hosted instance is bot-protected, must self-host |
| Media processing | **ffmpeg** | Remux (`-c copy`), split, compress — no re-encode unless forced |
| Multi-connection fetch | **aria2c** | 16 parallel connections per file |
| Queue/cache | **Redis** (phase 4) | Job queue, `file_id` cache, rate limiting |
| Big files | **Local Bot API Server** (phase 4) | Raises upload limit 50 MB → 2000 MB |

---

### Implementation status

| Phase | Status | Notes |
|---|---|---|
| 0 — Setup | ✅ | venv, bundled `bin/`, `.env`, requirements |
| 1 — MVP | ✅ | link → yt-dlp → send, progress, cleanup |
| 2 — Speed | ✅ | `-N 16`, aria2c, buffers, throttle detection, live bar, semaphore, `file_id` cache |
| 3 — Coverage | ✅ | gallery-dl engine, engine router + fallbacks, quality/audio/circle modes, `/playlist` |
| 4 — Scale | ✅ | Local Bot API (2000 MB), SQLite cache, optional cobalt, cookies/impersonate hooks |
| 5 — Polish | ✅ | admin stats/broadcast/blocklist, rate limits, disk watchdog, auto-update script, Docker, graceful shutdown |

---

## 2. Platform coverage

### Tier 1 — yt-dlp (video/audio, ~1,000+ sites)
YouTube, TikTok, Instagram (reels/posts), X/Twitter, Facebook, Reddit, Twitch,
Vimeo, SoundCloud, Dailymotion, VK, Kick, Bilibili, Tumblr, Snapchat Spotlight,
LinkedIn, Pinterest, Threads, Odnoklassniki, Rutube, Rumble, Bluesky, Twitch clips,
Podcasts, direct HLS/DASH streams — plus a **generic extractor** for any raw
`.mp4` / `.m3u8` / `.mp3` URL.

### Tier 2 — gallery-dl (images/albums)
Instagram photos & stories, Twitter image posts, Pinterest, Pixiv, Tumblr,
Reddit images, Bluesky, DeviantArt, Facebook photo albums, VK photos,
TikTok photo-mode slideshows.

### Tier 3 — cobalt (self-hosted, optional)
Blazing-fast single-link extraction for YouTube / Twitter / Instagram / TikTok.
Serves as a **fast path** before falling back to yt-dlp.

### Engine routing
```
URL → normalize → match domain
   ├─ cobalt-enabled domains  → cobalt   (fast path)
   ├─ video/audio domains     → yt-dlp
   ├─ image/album domains     → gallery-dl
   └─ anything else           → yt-dlp generic → gallery-dl fallback
```

**Note:** Full YouTube support requires a JS runtime (**deno** recommended)
plus `yt-dlp-ejs`. Instagram/Twitter bot-checks often need
`--impersonate chrome` (install `curl_cffi`).

---

## 3. Speed strategy (the "very very fast" part)

### 3.1 Download side
1. **Concurrent fragments:** `-N 16` (default is 1 — single biggest win for DASH/HLS).
2. **aria2c multi-connection:** `--downloader aria2c --downloader-args "aria2c:-x 16 -s 16 -k 1M"`.
3. **Chunked HTTP:** `--http-chunk-size 10M` to defeat server-side throttling.
4. **Buffer:** `--buffer-size 1M --resize-buffer` (yt-dlp's default buffer is a tiny 1024 bytes).
5. **Throttle detection:** `--throttled-rate 200K` → re-extract throttled streams.
6. **Skip the merge when possible:** for short clips (Shorts/Reels/TikTok) pick a
   single progressive format instead of separate video+audio — saves a whole
   download+merge cycle.
7. **IPv4 fast path:** `-4` if the host's IPv6 route is slow.

### 3.2 Processing side
- **Never re-encode by default.** Container fixes use `ffmpeg -c copy` (instant).
- Re-encode only when the file exceeds the send limit, with
  `-c:v libx264 -crf 28 -preset veryfast -c:a aac` and a size target.
- Split oversized files with `ffmpeg -c copy -f segment` rather than compressing.

### 3.3 Delivery side (Telegram)
1. **`file_id` cache** — if the same URL was downloaded before, resend by
   `file_id`: *zero* download and *zero* upload time, no size limit.
2. **Local Bot API Server** — upload up to **2000 MB** (vs 50 MB on cloud API),
   and send files directly from a local path.
3. **Pipelined upload** — start streaming the file to Telegram while yt-dlp is
   still writing it (where the format allows), so upload overlaps download.
4. **Progress message** — live-edited status bar with % / speed / ETA.
5. **Server placement** — VPS close to Telegram's DCs with high upstream
   bandwidth (upload to Telegram is usually the bottleneck, not the download).
6. **Parallel jobs** — global semaphore (e.g. 4–8 concurrent downloads) to
   saturate bandwidth without starving other users.

### 3.4 Rate limits & resilience
- ≤1 message/sec per chat; throttle edits accordingly.
- Exponential backoff on HTTP 429.
- Per-user concurrency cap + global queue.
- Timeouts, retries (`-R 10 --fragment-retries 10`), and always-on cleanup.

---

## 4. Hard limits to design around

| Constraint | Cloud Bot API | Local Bot API Server |
|---|---|---|
| Upload file | **50 MB** | **2000 MB** |
| Download via `getFile` | 20 MB | unlimited |
| Resend by `file_id` | no limit | no limit |
| Send by HTTP URL | 20 MB (5 MB photos) | — |

**Implication:** MVP works on the cloud API with 50 MB (compress/split above it).
Phase 4 removes the ceiling entirely with the Local API server.

---

## 5. Project structure

```
savebot/
├── PLAN.md
├── requirements.txt
├── .env                    # BOT_TOKEN, ADMIN_IDS, limits
├── Dockerfile
├── docker-compose.yml      # bot + redis + telegram-bot-api + yt-dlp updater
├── bot/
│   ├── main.py             # entrypoint, dispatcher, shutdown
│   ├── config.py           # env settings (pydantic-settings)
│   ├── handlers/
│   │   ├── start.py        # /start, /help, /settings
│   │   ├── download.py     # link → queue → send
│   │   └── admin.py        # stats, broadcast, blocklist
│   ├── middlewares/
│   │   ├── throttle.py     # per-user rate limit
│   │   └── auth.py         # allowlist / blocklist
│   └── keyboards/          # inline keyboards (quality, format, audio)
├── core/
│   ├── queue.py            # asyncio worker pool + Redis (phase 4)
│   ├── cache.py            # URL hash → file_id cache
│   └── limits.py           # size caps, 429 backoff, disk quota
├── engines/
│   ├── router.py           # domain → engine selection
│   ├── ytdlp.py            # subprocess, JSON metadata, progress parsing
│   ├── gdl.py              # gallery-dl wrapper
│   ├── cobalt.py           # self-hosted cobalt client (optional)
│   └── postprocess.py      # ffmpeg remux / split / compress
├── uploader.py             # sendVideo/sendPhoto/sendDocument + file_id caching
└── data/                   # temp download dir (auto-cleaned)
```

---

## 6. Implementation phases

### Phase 0 — Setup (½ day)
- Create bot with **@BotFather** → get token.
- Install deps: `python3.11+`, `yt-dlp`, `ffmpeg`, `aria2`, `deno` (for YouTube), `curl_cffi`.
- Scaffold project, `.env`, requirements.

### Phase 1 — MVP (1–2 days)
- `/start` + `/help`.
- Any link → yt-dlp (`-J` for metadata) → download → send via `sendVideo`/`sendDocument`.
- Basic progress message, temp-file cleanup, error handling.
- **Milestone:** paste a YouTube link, get the video back.

### Phase 2 — Speed pass (1–2 days)
- Enable `-N 16`, aria2c, chunk size, buffer tuning, throttle detection.
- Live progress bar (parse yt-dlp progress output, edit message ≤1/sec).
- Worker pool with global semaphore + per-user queue.
- `file_id` cache for repeat links.

### Phase 3 — Coverage pass (1–2 days)
- gallery-dl engine for image/album domains.
- Engine router with domain matching + generic fallback.
- Quality/format selection keyboard (best / 1080p / 720p / audio-only MP3).
- Playlist support (with item cap).

### Phase 4 — Scale & big files (2–3 days)
- **Local Bot API Server** (docker `aiogram/telegram-bot-api`) → 2000 MB uploads.
- Redis queue + persistent job state.
- Cobalt self-hosted fast path.
- `--impersonate` + optional cookies for Instagram/Twitter private content.

### Phase 5 — Polish (ongoing)
- Admin stats, blocklist, per-user rate limits, disk watchdog.
- Auto-update yt-dlp nightly (it breaks often — **nightly channel recommended**).
- Metrics/logging, graceful shutdown, Docker deployment.

---

## 7. Key implementation notes

**yt-dlp invocation pattern** (subprocess, so it can be updated without restarting the bot):
```bash
yt-dlp -J --no-warnings --newline \
  -N 16 --downloader aria2c --downloader-args "aria2c:-x 16 -s 16 -k 1M" \
  --http-chunk-size 10M --buffer-size 1M --resize-buffer \
  --throttled-rate 200K --impersonate chrome \
  -f "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b" \
  -o "/tmp/savebot/%(id)s.%(ext)s" \
  "<URL>"
```
- Use `-J` once for metadata (title, duration, thumbnail, filesize), then run the
  download with `--newline` and parse progress lines for the status bar.
- Prefer **subprocess** over the Python API: isolation from crashes, and
  `yt-dlp -U` updates without a bot restart.

**ffmpeg remux (instant, no quality loss):**
```bash
ffmpeg -i input.webm -c copy -movflags +faststart output.mp4
```

**Oversize fallback:** target size = limit − 10% margin, then
`-c:v libx264 -crf 28 -preset veryfast` + two-pass audio, or segment-split.

---

## 8. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Sites break extractor constantly | Run yt-dlp **nightly** channel, auto-update daily |
| Instagram/Twitter bot checks | `--impersonate chrome` (curl_cffi), optional cookie jar |
| Telegram 50 MB cap | Compress/split in MVP; Local Bot API in Phase 4 |
| Disk fill from temp files | TTL cleanup + disk quota + watchdog |
| Bandwidth saturation | Global semaphore, per-user caps, queue |
| Slow upload to Telegram | VPS near Telegram DCs; pipeline upload; `file_id` cache |
| Legal / ToS exposure | Personal-use tool, no redistribution, no paid content bypass |

---

## 9. Suggested first milestone

> Phase 0 + Phase 1: working bot that takes **any** link and returns the video,
> with a progress bar. Everything else layers on top of that spine.
