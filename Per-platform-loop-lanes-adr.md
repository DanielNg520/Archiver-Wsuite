# ADR: Per-Platform Loop Lanes and Bot-Detection Protection

Status: Accepted (owner, 2026-11-28); L1-L5 live since archiver restart 2026-11-28 18:58 PST

## Context

- `archiver loop` (`cmd_loop`, `archiver/archiver/cli.py:1907`) calls `cmd_run` -> `Archiver.run` -> `_run_platforms` (`orchestrator.py:617`), which `asyncio.gather`s every fetching platform.
- Next run starts only after slowest platform plus `run()` tail finish, then sleeps `--min`/`--max` (default 7200-14400 s).
- X scans 150 users (about 4.6 min/user: 2-5 min `inter_user_delay` plus about 1 min work); passes took 47-109h (2026-11-05..13).
- X priority re-injection runs every 4h only via live `.env` (`ARCHIVER_PRIORITY_REINJECT_S=14400`, `ARCHIVER_PRIORITY_REINJECT_USERS=0`).
- Instagram picks 2-3 daily users (`plan_daily_users`) only at run start, downloading one batch per multi-day run instead of daily.
- TikTok scans 68 users once per run; recorder live capture is a separate service and unaffected.
- X has 25 dead accounts failing every pass (9 "User is suspended", 16 "Requested user could not be found"), never retired.
- `_ExtractorErrorDetector` attaches to logger `gallery_dl` (`platforms.py:558`, `platforms.py:1125`), while gallery-dl logs extractor errors on logger `<category>` (`twitter`, `instagram`).
- gallery-dl `job.run()` catches `GalleryDLException` (incl. `AuthenticationError`, `NotFoundError`) and only logs it, so `except` in `_run` never fires.
- X expired-cookie and gone-account detection are blind; Instagram's gallery-dl path has the same attachment (impact on hybrid mode unverified).
- `core/core/account_gone.py` signals include "account is suspended" and "has been suspended", not X's "user is suspended".
- Bot-detection protections exist but are scattered across code comments and two Instagram ADRs; no single protocol lists them.
- X already sends a Firefox user agent and TLS fingerprint: gallery-dl's Twitter extractor defaults to `browser = "firefox"` (gallery-dl `twitter.py:30`).
- X and TikTok scan around the clock at a constant rate; one account browsing 24/7 is itself a bot signal (judgment, unverified).

## Architecture

- **Loop mode switch:** `ARCHIVER_LOOP_MODE=lanes|single`, default `lanes`; `single` keeps current behaviour unchanged (rollback switch).
- **Lane runner (`cmd_loop`):** One daemon thread per fetching platform (respecting `--platform`), named `lane-<platform>`, reusing `stories-sweeper` thread pattern (`cli.py:2036`).
- **Per-lane state:** Each lane opens `ItemStore.open(config.db_path)`, loops `cmd_run` (`platform=p`) with own fail counter and sleep; fresh `Archiver` isolates `_tripped` and `_banned_this_run`.
- **Lane sleep:** X and TikTok use `--min`/`--max`; Instagram uses `INSTAGRAM_LANE_INTERVAL` (default 3600 s, plus or minus 10% jitter).
- **Instagram quota no-op:** `_run_one_platform` (`orchestrator.py:793`) already returns early on "daily quota complete".
- **Instagram cookies:** `cookies.maybe_refresh_instagram_cookies` (`cli.py:2100`) moves into the Instagram lane before each tick.
- **Shared tail split:** `Archiver.run(..., shared_tail=False)` in lane mode skips `_maybe_sort_unsorted`, non-fetching reconcile, `_maybe_ingest_orphaned`, `_maybe_backfill_hashes`, `_process_pending_deletions`.
- **Per-lane tail:** Lane mode still runs `_reconcile_after_run` and `_report_banned`, both scoped to the lane's platform/`Archiver`.
- **Existing sweep:** `ingest_sweep` (`orchestrator.py:299`) already handles non-fetching platforms and orphaned ingest every 180 s under `ingest_lock`.
- **Hourly housekeeping:** The ingest-sweeper thread (not `ingest_sweep` itself) gains an hourly step under `ingest_lock`: `_maybe_sort_unsorted`, `_maybe_backfill_hashes`, `_process_pending_deletions`.
- **Sweeper requirement:** Lane mode requires the ingest sweeper; with `--ingest-interval 0`, the loop logs a warning and runs `single` mode.
- **Failure budget:** `--max-fails` counts per lane; a lane at limit stops and logs `ERROR`; process exits 1 only when every lane stops (`Restart=always` restarts).
- **Roster reload:** Lane set is fixed at startup; per-run reload and added-user auto-restart: [AGENTS.md](AGENTS.md) Durable behavior notes.
- **Stop handling:** Lanes poll shared `stop_requested` in 1 s sleep chunks like the main loop; `cmd_loop` joins lane threads on exit.
- **Heartbeat (`archiver/archiver/loop_state.py`):** `lane_running`/`lane_quiet`/`lane_sleeping`/`lane_stopped`/`lane_exit` write `lanes` `{platform: {phase, run_n, user, since, wake_at?, quiet_until?}}` (`running|sleeping|stopped`); top-level `phase` is `running` if any runs, else `sleeping` (earliest `wake_at`).
- **Active state & health:** `_archiver_lane_rows` (`ops/ops/health.py`) renders header plus one row per lane (`<p>/@<user>`, `scanning`, `quiet`, `resting`, red `stopped`) with `run #N`; single-mode display unchanged.
- **Gallery-dl lock:** `_GDL_LOCK` still serializes gallery-dl critical sections across X and Instagram unchanged.
- **Lane set:** `ARCHIVER_LOOP_MODE=lanes|single` (default `lanes`, unknown warns); `lane-<platform>` per `fetches` platform (download-disabled included); `single` fallback when `--ingest-interval 0` or no `--platform` match.
- **X1 (logger attachment):** Attach `_ExtractorErrorDetector` to extractor category logger (`twitter`, `instagram`) in addition to `gallery_dl`.
- **X2 (gone retirement):** Add "user is suspended" to `ACCOUNT_GONE_SIGNALS`; retire X "could not be found" after 3 consecutive passes with not-found and 0 new files.
- **X2 (strikes & guard):** Persist `x_notfound:<user>` in `suite.db` `metadata` (`meta_get`/`meta_set`, reset when found); 5 consecutive not-founds in one run (`_SESSION_DEATH_THRESHOLD`) raise `AuthError`.
- **X3 (gap skip):** `_scan` (`orchestrator.py:839`) skips `inter_user_delay` when the previous user ended `banned` or not-found.
- **Q1 (quiet window):** New `Pacing` field `quiet_hours`, loaded by `Pacing.from_env` as `<PLATFORM>_QUIET_HOURS=HH-HH` in local time; empty disables.
- **Q1 defaults:** `01-08` local (server timezone America/Los_Angeles) for X, TikTok and Instagram: a normal human sleep stretch.
- **Q1 enforcement:** `_scan` (`orchestrator.py:839`) checks before each user; inside the window it sleeps until window end plus a random 0-30 min, in both loop modes.
- **Q1 edges:** Window start also gets a random 0-30 min offset each day, so pauses never begin on a fixed clock.
- **Q1 heartbeat:** `_scan` calls `on_quiet(platform, until)` (threaded like `on_platform_done` via `cmd_run` `quiet_cb`); lanes invoke `lane_quiet` setting `quiet_until`, while single mode passes no `quiet_cb`.
- **Q1 cost:** About 7h less scan time per day.

## Bot-detection protocol

- **Rule:** Loosening any layer below needs an owner decision line in this ADR first.
- **Request pacing:** Random gap between API calls: X 20-45 s, TikTok 15-30 s, Instagram 30-60 s (`config.py`, `Pacing`).
- **User gap:** Random pause between users: X 2-5 min, TikTok 2-4 min, Instagram 3-7 min (`inter_user_delay`).
- **429 back-off:** HTTP 429 waits 15 min instead of retrying; retries capped at 3 (`sleep_429`, `retries`).
- **Scan order:** Staleness-first with 6h jitter, so order differs each cycle (`scan_jitter_s`, `core.scan_order`).
- **Early stop:** Timeline walk aborts after 20 consecutive archived files (`abort_after`).
- **One request stream:** `_GDL_LOCK` (`platforms.py:61`) keeps X and Instagram from concurrent gallery-dl streams.
- **Fingerprint:** TikTok yt-dlp impersonates Chrome (`platforms.py:743`); Instagram matches Firefox UA and TLS (`platforms.py:1077`); X uses gallery-dl's Firefox default.
- **Human-like session:** Instagram hybrid mode uses Playwright Firefox; TikTok recorder runs keepalive browsing (`core/core/browser_cookies.py`).
- **Instagram volume:** 2-3 random users per local day; stories sweeper off (`core/core/daily_cycle.py`).
- **Cookie write guard:** Instagram cookies are never saved after a `/accounts/login/` or `/challenge/` redirect.
- **Circuit breaker:** Auth failure pauses that platform for the run (`_tripped`); `_sniff_extractor_logs` attaches `_ExtractorErrorDetector` to `gallery_dl` plus `twitter`/`instagram` loggers (`platforms.py`).
- **Dead-session guard:** In `Platform._record_notfound_outcome`, 5 consecutive not-found+empty users raise `AuthError` (`_SESSION_DEATH_THRESHOLD`) for X and Instagram; resolved profiles reset it and gate X strikes.
- **Quiet window:** Daily `01-08` local pause per platform with jittered edges (Q1).

## Decisions

- Per-platform loop lanes, no cross-platform barrier (owner, 2026-11-16).
- X priority re-injection every 4h only via live `.env`; code defaults unchanged (owner, 2026-11-28).
- X dead-account retirement and skip-gap-after-instant-error ship inside this ADR as one plan (owner, 2026-11-28).
- F32: one live simulate probe (@pec_pal, /media with `replies: true`, X pacing) allowed while the X lane runs (owner, 2026-11-30).
- F32 fix: `/media` pass sets `replies: true`; author check moves to `post-filter`; `/with_replies` runs on first run, then every 30-45 days per user via meta `x_deepwalk:<user>`, knob `X_DEEP_WALK_DAYS` (0 = every pass) (owner, 2026-11-30).
- F32 deploy waits for the 2026-12-01 X pass watch reading (owner, 2026-11-30).
- Delete lone foreign-author X JSON sidecars via `x_prune_foreign_gifs --sidecars --ignore-safebrake`, one run, safebrake config unchanged (owner, 2026-11-30).
- X account is age-verified; "User is age-restricted" (reason "Suspended") is not treated as gone (owner, 2026-11-28).
- Quiet window `01-08` local, chosen purely to counter bot detection by mimicking human sleep; network speed is not a factor (owner, 2026-11-28).
- Defaults approved: lanes on by default, Instagram hourly tick, X 3-strike not-found retirement (owner, 2026-11-28).

## Gaps closed

- **Gap 1 (shared tail):** Shared-tail split plus hourly housekeeping under `ingest_lock`.
- **Gap 2 (per-run state):** Already per lane via `cmd_run`'s fresh `Archiver`.
- **Gap 3 (`max_fails`):** Per-lane budget.
- **Gap 4 (Instagram cookies):** Moved into the Instagram lane.
- **Gap 5 (single-run assumptions):** Heartbeat `lanes` map plus `ops health` rows; `_selftest_cli.py` `scenario_cmd_loop` (`_selftest_cli.py:400`) gains lane cases.
- **Gap 6 (rollback):** `ARCHIVER_LOOP_MODE=single`, covered by a selftest.
- **Gap 7 (shared SQLite connection):** One `ItemStore` per lane thread.
- **Gap 8 (non-fetching platforms):** `run()` reconciles them only without a platform filter; `ingest_sweep` already covers them.
- **Gap 9 (X circuit blind):** X1 logger attachment.
- **Gap 10 (X fingerprint):** None needed; gallery-dl Firefox default.
- **Gap 11 (24/7 activity):** Q1 quiet window.
- **Gap 12 (undocumented protections):** `## Bot-detection protocol` section.

## Non-goals

- Changing X pacing (`user_gap`, `sleep_request`); it protects an X login that cannot auto-refresh.
- Bot command changes; `ops bot` reads no archiver loop heartbeat.
- macOS `launchd` branch behaviour beyond keeping it parallel.
- Recorder TikTok live checks stay 24/7; live capture must start anytime.
- Matching X cookie source browser to the Firefox fingerprint (source browser unknown, unverified).

## Phases

- **L1:** X1-X3 in `archiver/archiver/platforms.py`, `core/core/account_gone.py`, `archiver/archiver/orchestrator.py` plus selftests; independent of lanes, ships first.
- **L2:** Q1 quiet window in `archiver/archiver/config.py` (`Pacing`) and `orchestrator.py` (`_scan`) plus selftest; works in single mode too.
- **L3:** Lane runner, loop mode switch, shared-tail split, housekeeping in `archiver/archiver/cli.py` and `orchestrator.py` plus `_selftest_cli.py` lane and rollback cases.
- **L4:** Heartbeat `lanes` map with `quiet_until` plus `ops health` lane rows, including a per-lane `run #` tag.
- **L5:** Amend `Instagram-hybrid-playwright-adr.md` line 7 ("every 2–4h cycle"); `tests/test_seams.py` plus selftests; `ops restart archiver`; verify per-lane heartbeat, quiet window and X pass time.

## Rollback

- Set `ARCHIVER_LOOP_MODE=single` in the live `.env`, then run `ops restart archiver`.
- L1 is independent; reverting its commit restores the old detector.
- Set `<PLATFORM>_QUIET_HOURS=` empty to disable the quiet window for that platform.

