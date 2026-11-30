# SaveBot implementation report

Updated 30 November 2026 after server-side YouTube session validation.

## Production status

Release `2026.11.30.3-977248d3bce7` is active on the production server. Its polling heartbeat is healthy. This release raises playlist requests to 50 items and was activated at approximately 23:15 Asia/Tashkent.

YouTube downloading now succeeds from the production server after the user signed in through the temporary server browser. The previous cookie file contained unexpired authentication cookies but was reported as logged out by YouTube. Earlier IPv4, IPv6, alternate-client and isolated proof-of-origin probes had not resolved that challenge.

The fresh YouTube session passed real audio and video downloads before adoption. Only YouTube-domain cookies were exported to an owner-readable file outside the checkout. The environment setting was updated with a private backup and the service restarted. Fresh polling heartbeats and live successful delivery were verified afterwards.

The user's computer is not used for production downloads. `YTDLP_YOUTUBE_PROXY` is unset. Both the diagnostic reverse tunnel and the temporary viewer's SSH forwarding are stopped. The temporary server browser container is stopped. The bot continues independently of the user's computer.

## Changes deployed

- Quiet interaction: a single reusable waiting message displays `⏳`; queue positions and internal stages are hidden. Song choices retain title, duration, version and numbered buttons. Repeated selections reuse the status message instead of adding duplicate error messages. Errors are brief, and the original menu retains the alternate-results button.
- Job control: atomic admission per user, bounded total pending work, separate download/search/recognition/conversion/upload limits, cancellation tied to the job owner, and process-tree termination on cancellation or timeout. Job outcomes and elapsed time are recorded for operators.
- Download reliability: distinguish source authentication, unavailable formats, oversize files and delivery failures. A YouTube authentication failure no longer falls through to the gallery downloader and produces a misleading gallery error. Short source cooldowns avoid repeating known failures immediately. Cookie copies and attempt directories are isolated.
- Music: recognition samples multiple distinct sections, including short clips; provider failures and missing audio are distinguished from a genuine no-match. Search ranking penalizes obvious compilations and extreme duration outliers while keeping alternate versions selectable. Recognition results and misses have separate cache lifetimes.
- Playlists: up to 50 items per request, configured as `PLAYLIST_LIMIT=50` on production and capped at 50 by configuration parsing. Playlist-only links show the explicit `📥 50 tagacha yuklash` option; `/playlist` also downloads up to 50. Ordinary watch links stay single-video requests. Completed items can be delivered before the rest of a batch finishes.
- Resource use: local Telegram Bot API files can be consumed directly after path validation. Conversions write to their own output directories. Cleanup protects active work. Duplicate work and cache lookups use bounded coordination.
- Operations: polling-aware health checks, fatal Telegram authorization handling, structured outcomes, admin diagnostics, pinned dependencies, a reproducible source manifest, isolated update preparation and rollback-ready releases. Credentials and runtime data are excluded from release archives.

## Validation and limits

All 94 tests passed again in the isolated Linux environment for release three. The original regression suite is retained, with the playlist routing expectation deliberately corrected. Coverage includes dispatcher integration, cancellation and subprocess-tree cleanup, bounded admission under simulated concurrent users, ranking, recognition windows, local file handling, health, restart recovery, and quiet-message reuse. The final manifest's file hashes were all verified before deployment. A candidate smoke check also verified the effective limit of 50, the numbered download option, and `--playlist-end 50` in the extractor command. A full 50-file batch was not sent as a deployment test.

The Windows suite passed with the POSIX process-tree test skipped there; that test passed on Linux. Source compilation and whitespace checks passed during implementation. Live release-one traffic confirmed successful Telegram polling, searches, cache use and typed YouTube authentication failures. The current release's polling health was checked after activation.

After refreshing the server session, the same 164-second public video passed the production download engine in audio mode (2,656,560 bytes, 11.4 seconds) and fast video mode (16,871,570 bytes, 7.3 seconds). `ffprobe` confirmed an audio stream and an audio/video pair respectively. A second public song, `SEM DEMORA`, downloaded as 1,681,735 bytes of audio in 9.9 seconds using the active environment without test overrides. Live bot traffic independently completed a music download and Telegram delivery in 9.992 seconds. These are individual observations, not latency guarantees.

These checks do not establish an improved production latency percentile, large-load capacity, or recognition accuracy on the exact videos in the screenshots. Those need representative traffic and the original media. The authenticated YouTube session can expire or be revoked and may need another manual refresh.

## Deployment and recovery

`/opt/savebot` points to `/home/ubuntu/savebot-releases/2026.11.30.3-977248d3bce7`. The previous tested release is `/home/ubuntu/savebot-releases/2026.11.30.2-44036972ace0`. The original installation is preserved at `/opt/savebot-rollback-20261130T173504Z`.

Releases share the existing environment file and runtime data through symlinks. SQLite and environment backups taken for this activation are in `/home/ubuntu/savebot-releases/backups/20261130T181535Z`. Deployment waits for active work to finish, checks the new heartbeat and restores the previous release and environment automatically if startup validation fails. The systemd drop-in prevents endless restarts on terminal Telegram authorization errors and terminates child processes with the service.

Source changes and implementation documentation are maintained on branch `codex/improve-savebot`.

## Remaining work

1. Measure job success by source and latency percentiles from the new outcome records, then tune concurrency using actual CPU, memory and queue measurements.
2. Re-test recognition using the original troublesome media and compare the returned song versions before claiming improved recognition accuracy.
3. If YouTube requests authentication again, refresh the dedicated server session and validate a real download before adoption. Keep cookie files outside source control and retain server-only egress.
