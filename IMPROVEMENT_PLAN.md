# SaveBot improvement plan

Prepared on 30 November 2026. Production inspection began at 21:47 Asia/Tashkent.

SaveBot should return useful results quickly, explain failures accurately, and stay responsive while other users download or process media. The first release should fix the reported failures and establish measurements. The next releases should improve scheduling, caching, music results, and interaction design.

Keep the current Python, aiogram, SQLite, systemd, and Local Bot API deployment for this work. The inspected server has 2 CPUs and approximately 3.7 GiB RAM; an idle inspection showed about 2.9 GiB available and 72 GiB free disk. This snapshot does not measure capacity under load, but it provides no reason to buy a larger server before measuring the actual bottlenecks.

This proposal records the original investigation, before implementation. Completed changes, production verification, the working server-side YouTube session, and remaining measurement work are recorded in [IMPLEMENTATION_REPORT.md](IMPLEMENTATION_REPORT.md).

## Evidence and diagnosis

| Finding | Evidence | Interpretation |
| --- | --- | --- |
| YouTube currently blocks a public video from the reported playlist | A metadata-only production probe for video `3i6a26dpfDA` returned `YouTubeAuthenticationRequired` and “Sign in to confirm you’re not a bot.” No media was downloaded. | Confirmed upstream authentication challenge. A cookie file being present is insufficient evidence of a working session. Expired cookies, a revoked session, and an IP-specific challenge have not been distinguished. |
| The playlist error hides the useful failure | At 09:16:59 Tashkent on 30 November, the service logged YouTube HTTP 403 for mix `RD3i6a26dpfDA`, followed by gallery-dl producing no files. This matches screenshot 4. | Confirmed failure sequence. The final gallery error is misleading. The ordinary link handler also never calls the existing playlist detector. Routing must improve, and the upstream 403 still needs its own remedy. |
| Two recognition attempts show no match | Screenshots 2 and 3; `engines/shazam.py` tries the beginning and, only above 22 seconds, a second window. | The user-visible misses are confirmed; their exact cause is unverified. The source media and per-attempt diagnostics are unavailable. Do not label every miss as bad user audio. |
| Recognition and downloading are separate failure stages | Screenshot 1 shows a song menu, then YouTube sign-in failure after a selection. | Recognition succeeded in that example. Improving fingerprints alone will not fix the failed download. |
| Music ranking admits poor candidates | Screenshot 1 includes a 21:27 compilation alongside recordings around two minutes. `engines/music.py:44` checks words and positive duration, with no compilation or duration-outlier penalty. Production menus contain one candidate above ten minutes. | A relevance defect with a concrete example. Different versions should remain available, but compilations should not outrank individual recordings by default. |
| Expected failures are largely invisible in logs | Since the current service start, the inspected journal contained 14 records; recognition no-match and caught song-choice errors have no structured outcome records. | Current logs cannot establish request success rate, recognition accuracy, or latency percentiles. Cache rows are not a substitute for request counts. |
| An earlier Telegram authorization outage was substantial | Retained service logs contain 8,599 `TelegramUnauthorizedError` lines between 09:35:26 and 21:33:38 Tashkent on 28 November. There are zero such lines in the current invocation. A fresh, read-only Local Bot API `getMe` succeeded for `@save_videoagent`. | Historical incident, not evidence that the current bot token is broken. Polling health needs monitoring so a live process cannot silently remain unusable. |
| Production and checkout agree | SHA-256 comparison, after normalizing line endings, matched all 37 inspected source, test, script, and deployment files. All inspected application file mtimes precede the running process start. | The checked source is a suitable baseline for this plan. Production has no Git metadata or release manifest, so future releases need explicit version identity. |
| Existing tests pass but miss these failures | All 65 unit tests passed in 0.704 seconds using a temporary source snapshot and production dependencies. No production `.env` or data was copied into the snapshot. | Preserve this regression baseline. Mocked tests do not establish live extractor or recognition reliability. |
| Heavy work needs separate limits | One semaphore of four covers downloads, searches, recognition, conversion, and delivery. The service memory peak is about 2.47 GiB; its current cgroup reports zero OOM events. | The peak deserves load testing. Its cause is unverified; it is not proof of a memory leak. Four jobs can also launch multiple searches or ffmpeg processes. |

Runtime baseline: Python 3.12.3, aiogram 3.34.0, yt-dlp 2026.11.23, yt-dlp-ejs 0.8.0, gallery-dl 1.32.21, shazamio 0.9.0, shazamio_core 2.0.0, Deno 2.9.8, ffmpeg 6.1.1, and aria2 1.37.0. Local Bot API is enabled with a configured 2000 MB upload cap, 1800-second upload timeout, and global concurrency four. `curl_cffi` is absent; this alone does not explain the YouTube challenge.

The retained journal was read from 27 November 00:00 UTC through inspection time. Available records began on 27 November at 03:30:21 UTC; the last recorded service message at the initial inspection was 30 November at 04:16:59 UTC. Counts above are log-line counts, not unique failed user requests. The inspection covered the supplied host, its bot service, Local Bot API health, and local application databases; it was not an AWS account-wide audit.

## Delivery order

| Phase | Priority | Outcome | Rough effort |
| --- | --- | --- | --- |
| 1 | P0 | Accurate errors, production measurements, dependable source handling | 2–3 engineering days |
| 2 | P0 | Better recognition and relevant, recoverable song choices | 2–3 days |
| 3 | P1 | Responsive scheduling, cancellation, deduplication, and bounded processing | 2–3 days |
| 4 | P1 | Clear, convenient Uzbek interactions | 1–2 days |
| 5 | P1 | Repeatable releases, operational checks, and final acceptance | 1 day |

Allow roughly 8–12 engineering days for the initial scope, with exact estimates revised after the baseline. Restoring a usable YouTube session is an external dependency, not a guaranteed outcome of a code change. Each phase should be a reviewable release rather than one large rewrite.

## Phase 1 Reliability and diagnosis

### 1 Record every job outcome

Introduce a shared job ID and structured events for received, queued, started, recognized, searched, downloaded, processed, uploaded, cancelled, and failed. Record stage durations, queue wait, source host, engine, cache status, bytes, retry count, and a stable error code. Keep credentials, cookie contents, signed URLs, and raw user messages out of logs.

Use error codes such as `SOURCE_AUTH_REQUIRED`, `SOURCE_RATE_LIMITED`, `SOURCE_UNAVAILABLE`, `NO_PLAYABLE_FORMAT`, `PLAYLIST_UNAVAILABLE`, `NO_AUDIO_STREAM`, `RECOGNITION_NO_MATCH`, `RECOGNITION_PROVIDER_ERROR`, `PROCESSING_TIMEOUT`, and `TELEGRAM_UPLOAD_FAILED`. Preserve the underlying exception for diagnosis. User messages should describe the action that failed and offer a useful next step.

**Acceptance:** every accepted job has one terminal outcome and measured stage timings. The three screenshot failure classes can be distinguished without reading message text. `/stats` separates recognition, search, download, and upload outcomes.

### 2 Restore and monitor YouTube extraction

Verify a representative set of public videos from the production network with the exact deployed extractor configuration. Validate whether the existing authorized session still works; replace it through the operator’s authorized session workflow if necessary. Keep the current private cookie-copy behavior. Verify the supported yt-dlp/EJS/runtime combination before considering additional components.

The runtime is already installed. Do not prescribe “install Deno” or “add cookies” as if either were missing. Current yt-dlp documentation also describes cases requiring externally supplied PO Tokens; evaluate that path only against the actual failure and document any operational dependency. Cookie refresh or PO Token setup must be verified by successful metadata and media probes rather than assumed to solve every challenge. See the [YouTube extractor guidance](https://github.com/yt-dlp/yt-dlp/wiki/Extractors#youtube), [EJS setup](https://github.com/yt-dlp/yt-dlp/wiki/EJS), and [PO Token guide](https://github.com/yt-dlp/yt-dlp/wiki/PO-Token-Guide).

Separate extraction failures from processing and delivery failures. Retry transient network errors with a short bounded budget. Do not repeatedly retry authentication challenges or fall back to an unrelated gallery engine for a YouTube video. Add a short provider cooldown after repeated equivalent failures. Preserve working Telegram file-ID resends during provider outages.

The current `_run` already preserves `YouTubeAuthenticationRequired` across fallbacks. Extend that behavior to typed access, format, and playlist failures, and choose fallbacks by engine capability so a later unsupported-engine error cannot overwrite the relevant source failure.

For song choices, remember unavailable candidates briefly and offer another verified recording or an alternate source explicitly. A search result’s existence does not prove it is downloadable. Do not silently replace the user’s selected recording with a different version.

**Acceptance:** representative public videos support both video and audio download from staging using the production configuration. If a provider remains unavailable, cached files still work, repeated clicks do not launch retry storms, and the user receives a source-specific recovery action.

### 3 Route playlists and mixes deliberately

Use the existing playlist detector in ordinary link handling, before the single-video download path. A playlist-only link should show the capped item count and a download action; `/playlist` should use the same implementation. A `watch?v=...&list=...` link should keep its existing single-video behavior unless the user chooses the playlist.

Handle YouTube `RD...` mixes separately from ordinary playlists. If the mix cannot be enumerated, offer the validated seed track when it is known. Do not assume every mix ID can be converted to a video ID by removing `RD`. Preserve partial results and show which items failed. Keep HTTP 403 and authentication errors visible rather than replacing them with a gallery error.

**Code:** `bot/handlers/download.py:202`, `:252`, `:328`, and `engines/router.py:203`.

**Acceptance:** cover a plain playlist, the reported mix, a watch link with a list parameter, partial playlist failure, and a deleted/private list. None ends with a misleading gallery error.

## Phase 2 Music recognition and selection

### 4 Improve recognition with a bounded sampling strategy

Probe the audio stream first. Distinguish silent/no-audio media, extraction failure, provider failure, and a genuine no-match response. Use short, distinct windows near the beginning, middle, and later portion, stopping at the first credible result and limiting the total request budget. Start experiments with the installed SDK’s default 12-second signature window and at most three attempts. Very short clips need a separate path.

The bot currently extracts 15-second WAV snippets, while installed shazamio defaults to a 12-second signature window. That difference is a testable implementation detail, not a confirmed cause of the screenshots. Verify behavior against the pinned SDK before changing it. Current [ShazamIO documentation](https://github.com/shazamio/ShazamIO) describes signature windows and matching behavior, but newer API shapes must not be assumed to match installed 0.9.0.

Benchmark the original audio before adding normalization, filtering, or optional separation. Dialogue, remixes, and speed changes require their own labeled examples. Expensive separation or another provider should be an optional later experiment if simpler sampling fails to improve measured results.

Cache recognition by Telegram `file_unique_id` plus recognition-pipeline version, with a short negative-cache TTL. For downloaded videos, evaluate retaining a small analysis sample in a bounded local cache so pressing “find music” does not require downloading a large original again. Sample preparation must not delay the initial video delivery; retain a fallback when it is not ready.

**Code:** `engines/shazam.py:102`, `bot/handlers/recognize.py:72`, `:124`, `:196`, and `bot/handlers/download.py:617`.

**Acceptance:** a labeled fixture set covers clean music, dialogue over music, silence, short clips, and edited recordings. Report correct matches, wrong matches, and no-matches separately. A provider error never tells the user merely to send clearer audio. Recognition respects its deadline and cancellation.

### 5 Rank individual recordings and preserve the selected version

Rank candidates using artist/title relevance, explicit version labels, known duration where available, compilation indicators, and prior playback results. Penalize long compilations and unrelated mixes by default; do not impose a blanket short-song limit that rejects legitimate long tracks. Preserve the recognized sped/slowed/remix variant as the preferred result and label alternatives clearly.

Return up to five useful choices. Do not fill the list with weak matches just to reach five. Distinguish an official video from an audio-only upload. Keep immutable candidate IDs and menu versions so background result enrichment cannot change what an existing numbered button selects. Validate the chosen URL on demand rather than probing every candidate before showing the first menu.

**Code:** `engines/music.py:44`, `:79`, `:110`, and `bot/handlers/recognize.py:249`.

**Acceptance:** the reported 21:27 compilation does not outrank the matching individual recording by default. Version labels are understandable; callbacks always download the displayed candidate; unavailable choices offer recovery without silently selecting a different song.

## Phase 3 Performance and resource control

### 6 Introduce one bounded job manager

Move admission, queue state, ownership, cancellation, and lifecycle tracking into one manager used by downloads, playlists, song searches, recognition, and round-video conversion. Claim a job atomically before awaiting Telegram responses. Use unique job IDs in cancel buttons so an old button cannot cancel a newer job belonging to the same user.

Persist job state and short recovery metadata in SQLite initially: queued, running, succeeded, failed, cancelled, or interrupted. Use bounded queues, fair scheduling across users, maximum wait times, and explicit admission limits. On restart, mark interrupted work and allow a deliberate retry; do not blindly repeat an upload whose outcome is unknown. Keep one polling consumer for this bot token.

Separate download/network capacity from CPU conversion and recognition/search fan-out. A candidate starting configuration for this 2-CPU host is two media downloads, one ffmpeg conversion, and a bounded search pool; tune it from measured throughput. Never let each queued search fan out without a separate limit. Do not hold a CPU-processing slot while waiting for Telegram upload.

**Code:** `bot/handlers/download.py:46`, `:59`, `:252`, `bot/handlers/recognize.py:33`, and `bot/main.py:126`.

**Acceptance:** ten simultaneous users receive prompt acknowledgements and visible queue state; one large playlist cannot monopolize the queue. Cancellation works while queued, downloading, processing, or recognizing. A restart leaves no job permanently “running.”

### 7 Share work and make cache identity explicit

Extend the existing shared song-download locks to ordinary links, playlists where appropriate, recognition, and round-video conversion. Use a cache/job identity containing bot ID, canonical source, output mode, and pipeline version. Concurrent identical requests should share extraction and processing, then deliver independently to their own chats.

Fix canonicalization carefully for YouTube watch/shorts aliases and source-specific parameters; do not strip meaningful query parameters from arbitrary media URLs. Keep the existing stale-file-ID eviction path. Add a bounded temporary-media/sample cache only where measurements show repeat actions benefit. Failed uploads must not create successful cache entries.

SQLite calls currently run synchronously in several async handlers, and cache hits write counters. Measure event-loop stalls, move blocking database work off the loop, and batch noncritical counters. Add an index for reverse `file_id` lookup when introducing the new cache schema. Make preference writes atomic or migrate preferences to SQLite.

**Acceptance:** ten concurrent requests for one URL/mode cause one download; different qualities remain distinct; a stale ID causes one coordinated refresh. Changing bot identity never reuses another bot’s file IDs. Recognition/sample storage stays within its configured byte and age limits.

### 8 Bound subprocesses and avoid unnecessary encoding

Create one subprocess helper that enforces deadlines, drains output, and terminates the complete process group on cancellation, timeout, and failure. The current ffmpeg `_run` handles timeout but not cancellation, `_probe` does not kill a timed-out child, and killing yt-dlp alone does not guarantee that its aria2 child exits. These are code-level lifecycle gaps, not observed production process leaks. Await task shutdown before closing shared HTTP sessions.

Continue preferring compatible streams and lossless remuxing. Enforce ffmpeg concurrency/thread limits before allowing large conversions. Benchmark fragment counts and aria2 setup costs rather than increasing them globally. Use metadata already produced during extraction to avoid redundant probes. Deliver playlist items as they finish instead of waiting for the entire batch, while keeping ordering and partial results clear.

Add admission checks and per-job byte budgets to every disk-writing path, including recognition and song choices. Disk-floor checks alone cannot bound a large in-progress download. Cleanup must skip active work, remove abandoned `circle_`, `music_choice_`, and random-suffix temporary directories, and preserve Bot API storage. Validate arbitrary URLs and redirects against loopback, private, and link-local destinations because generic extraction accepts user-supplied URLs.

**Code:** `engines/postprocess.py:26`, `:82`, `engines/ytdlp.py:314`, `bot/handlers/download.py:424`, `bot/handlers/recognize.py:299`, and `core/limits.py:19`.

**Acceptance:** cancellation and timeout tests leave no ffmpeg, yt-dlp, or aria2 children. Mixed-workload tests remain below a provisional 3 GiB service-memory budget and produce no OOM events. The first playlist item is sent before the last item completes downloading. A full disk or oversized source fails predictably and cleans up.

## Phase 4 User convenience

Use one editable status message per job with clear states: queued, downloading, finding music, preparing, and sending. Show queue position while waiting; show progress and estimated time only when the estimate is meaningful. Keep cancel and recovery controls available for operations that can safely stop. Never require a user to press a button repeatedly because the first click appeared to do nothing.

| Situation | Proposed Uzbek interaction |
| --- | --- |
| Waiting | `Navbatdasiz — 2-o‘rin.` with `Bekor qilish` |
| Song menu | Short artist/title, labeled versions and durations; audio/video choice remains obvious |
| YouTube unavailable | `Bu manbadan hozir yuklab bo‘lmadi.` with `Boshqa manba` and a bounded `Qayta urinish` |
| No recognition match | `Musiqa topilmadi.` with `Boshqa qismini tekshirish` and `Nom bilan qidirish` |
| Media has no audio | `Bu videoda audio yo‘q.` with `Boshqa video yuborish` |
| Playlist-only URL | Show item limit and `Playlistni yuklash`; offer the seed track separately when available |
| Completed or expired job | Acknowledge the button and explain the current state instead of leaving an exception or spinner |

Keep Auto and Fast quality settings simple. Remember preferences consistently. Retry buttons need cooldowns and idempotent job creation. Errors should never instruct ordinary users to repair Docker mounts or run server commands; send those details to operational logs.

**Acceptance:** each screenshot scenario has a useful recovery action, old/repeated callbacks do not create duplicate jobs, and a user can download a playlist or retry music recognition without learning an extra command.

## Phase 5 Verification and release operations

Create a fixed integration set that includes the reported public video/mix, representative YouTube and Instagram links, audio, galleries, round-video actions, and playlist partial failures. Use a separate staging bot token and isolated databases. External source failures must remain visible in the report; do not exclude public links merely because the provider challenged the server.

Add regression coverage for normal-message playlist dispatch, ranked errors across fallbacks, recognition windows and deadlines, long-compilation ranking, per-job cancellation, duplicate clicks, stale menus/file IDs, process-tree cleanup, disk exhaustion, and interrupted uploads. Retain all 65 current tests.

| Measure | Initial acceptance target |
| --- | --- |
| Acknowledgement after receiving an update | p95 at most 1 second under ten concurrent simulated users |
| Cached Telegram file-ID resend | p95 at most 2 seconds with a healthy Bot API connection |
| First uncached song menu | p95 at most 10 seconds with healthy sources; show a timed failure/recovery if not met |
| Recognition | At most three samples and a 25-second total processing/provider budget after media acquisition; evaluate acquisition time separately |
| Public-media test set | At least 95% success; show failures by provider and stage, including authentication failures |
| Recognition quality | Target at least 90% correct on a labeled clean-music set; report edited/dialogue clips separately and require improvement against their measured baseline without increasing wrong matches |
| Resource behavior | Bounded queues and subprocess counts, no OOM, and no leftover child processes after cancellation |

These are proposed release targets, not current benchmark results or guarantees for arbitrary file sizes. Track end-to-end time, queue time, source transfer time, processing time, and Telegram upload separately; fresh 2 GB files cannot share the same latency target as cached files.

Expose provider health, queue depth, stage failures, cache hits, memory/CPU, disk, and last successful polling time. Detect terminal Telegram authorization failures and alert the operator with bounded backoff; process liveness alone is not a health check. Use the historical authorization incident as an operational regression case.

Build versioned releases with a source SHA, dependency versions, and a reproducible ffmpeg/Deno setup. Replace blind in-place extractor upgrades with staged compatibility checks and a rollbackable release. Include the required JS runtime in the Docker path, which currently installs ffmpeg and aria2 but no runtime. Upgrade SDKs behind adapters and fixtures so response-schema changes cannot silently break recognition.

Keep the SSH key outside the checkout during future maintenance and exclude `.pem`, `.key`, cookie files, environment backups, and rollback directories from Docker build contexts. The supplied key is currently an untracked file in the checkout, and `COPY . .` does not exclude it through the existing `.dockerignore`; no deployed-key disclosure was established. Preserve this as a concrete packaging fix.

Before release, take a consistent SQLite backup and record a working release/configuration reference. Validate migrations and rollback with test data. Release in small steps to the staging bot and then production, verify source health and job outcomes, and roll back on new crashes, orphaned processing, or a clear latency/success regression. Redis, additional hosts, alternative recognition services, and hardware upgrades become separate decisions only if the measured workload justifies them.

## First implementation batch

1. Add structured job outcomes and typed source errors, including logging for recognition misses and song-choice failures.
2. Fix ordinary-link playlist/mix dispatch and preserve the real YouTube failure through fallback handling.
3. Establish a working, monitored YouTube extraction configuration or surface provider unavailability with useful recovery.
4. Add bounded recognition sampling and tests, then improve the compilation/version ranking shown in screenshot 1.
5. Add the shared job manager, process cleanup, and workload measurements before increasing concurrency.

The first batch is complete when the reported examples have regression coverage, failures are accurately classified, and production behavior can be measured. Its code and deployment remain future work under this plan.
