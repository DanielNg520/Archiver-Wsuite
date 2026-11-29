# ADR: Instagram Hybrid Playwright Downloader & Daily Random Cycle

Status: Implemented

## Context

- `InstagramPlatform` downloads via `gallery-dl` direct HTTP/API calls, resets `csrftoken` per init, sweeps all ~77 users every shared 2–4h loop cycle (pre-lanes) with staleness+jitter+priority re-injection, and runs `stories-sweeper` on all users every 3h (`INSTAGRAM_STORIES_INTERVAL=10800`).
- Owner requested turning Instagram download ON, turning off those anti-bot/anti-detection patterns, and instead downloading **2–3 random users per local calendar day** via headless Playwright hybrid browsing until all users finish one cycle, then starting a new cycle.

## Architecture

- **Daily random cycle (`core/core/daily_cycle.py`):** Persists `instagram_daily_cycle` JSON in `suite.db` `meta` (`day` = local `YYYY-MM-DD`, `quota` in `[2, 3]`, `today_picked`, `today_done`, `remaining`, `cycle_done`, `cycle_n`). Handles mid-cycle user additions/removals, retries unfinished daily picks without exceeding quota, and reshuffles a new cycle once every active user completes once.
- **Hybrid Playwright downloader (`archiver/archiver/ig_playwright.py`):** Uses `core.browser_cookies.launch_browser` (Playwright Firefox default, guarded write-back to `INSTAGRAM_COOKIES_FILE`). Opens `instagram.com/<username>/`, scrolls naturally, intercepts browser XHR/GraphQL + SSR `<script type="application/json">` post/reel payloads (falling back in-session to `/p/<shortcode>/` when carousel/video media URLs are absent), checks `{archive_path}` SQLite, downloads media via `ctx.request.get` atomically as `{YYYYMMDD}_{shortcode|media_id}_{num}.{ext}`, seeds `gallery-dl` archive SQLite for dedup parity, and registers files via `_register_new_files`.
- **Legacy anti-bot patterns disabled for IG:** Default `INSTAGRAM_STORIES_INTERVAL=0` (disables 3h all-user story sweep), `INSTAGRAM_DOWNLOAD_MODE=hybrid` (keeps `gallery-dl` as explicit fallback), skip `scan_order` / priority re-injection on IG scheduled runs, and skip standalone `maybe_refresh_instagram_cookies` scroll pass in hybrid mode (browser session writes refreshed cookies back directly).

## Decisions

- **Download mode:** Hybrid Playwright (headless Firefox browses profile/posts and captures GraphQL + CDN media inside browser context) replaces `gallery-dl` profile scanning by default (`INSTAGRAM_DOWNLOAD_MODE=hybrid`; `gallery-dl` retained as rollback option) (owner, 2026-11-14).
- **Daily quota & cycle:** Pick 2 or 3 random unvisited users per local calendar day, persisted in `suite.db` `meta.instagram_daily_cycle`, until all active users complete once, then start a new cycle (`--user <name>` bypasses cap) (owner, 2026-11-14).
- **Stories fast lane:** Disabled by default (`INSTAGRAM_STORIES_INTERVAL=0`) so IG never sweeps the full roster every 3h (owner, 2026-11-14).

## Phases & Implementation

- **H1 (`core/core/daily_cycle.py`, `core/core/_selftest_daily_cycle.py`):** Implemented `local_day_key`, `load_cycle_state`, `dump_cycle_state`, `plan_daily_users`, `mark_user_done`, and `cycle_summary` persisted via `suite.db` `meta.instagram_daily_cycle`.
- **H2 (`archiver/archiver/ig_playwright.py`, `archiver/archiver/_selftest_ig_playwright.py`):** Implemented lazy-Playwright hybrid downloader (`download_user_hybrid`, JSON + SSR extraction, `/p/<shortcode>/` detail fallback, `ctx.request.get` atomic save, `gallery-dl` SQLite archive sync, login/challenge/429/not-found guards, guarded cookie write-back).
- **H3 (`archiver/archiver/config.py`, `platforms.py`, `cookies.py`):** Added `download_mode="hybrid"`, `daily_min=2`, `daily_max=3`; defaulted `INSTAGRAM_STORIES_INTERVAL=0.0`; dispatched `InstagramPlatform.download` to `_download_hybrid` (with shared `_record_notfound_outcome` session-death guard and 15–45s hybrid `inter_user_delay`); skipped standalone keepalive scroll pass in `hybrid` mode.
- **H4 (`archiver/archiver/orchestrator.py`, `_selftest_orchestrator.py`, `_selftest_cli.py`):** Wired `plan_daily_users` / `mark_user_done` into `_run_one_platform` for scheduled IG runs (skipping `scan_order` / priority re-injection, preserving `--user` bypass).
- **H5 (Live enablement & verification):** Enabled `instagram` download (`archiver download set --platform instagram --enabled true`), restarted `archiver`, verified `ops health`, and passed `tests/test_seams.py` (303), `core._selftest_daily_cycle` (78), `core._selftest_browser_cookies` (67), `archiver._selftest_ig_playwright` (37), `archiver._selftest_orchestrator` (50), and `archiver._selftest_cli` (143).
