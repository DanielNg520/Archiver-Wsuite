# ADR: Daily Archiver Update via ARC Bot

Status: Implemented

## Context

- `archiver` cycles take multi-hour/multi-day durations across large rosters (e.g., X ~150 users, TikTok ~69 users, IG 2–3 users/day), so end-of-run logs do not provide a daily summary.
- `ops bot` (`com.duy.bot`) already delivers control replies and recording notices to `ARC_BOT_ALLOWED_IDS` chats and deletes messages after 24h, while importing nothing from `archiver` (`ops` only shares `core`).
- Owner requested daily archiver updates via ARC bot showing updated counts per active downloading platform (e.g., `X: 19/20 users updated`), failed update counts, and listing the updated usernames when fewer than 10 users updated on that platform.

## Architecture

- **Shared daily scan ledger (`core/core/daily_report.py`, stdlib-only):** Stores per-platform daily outcomes in `suite.db` `metadata` (`archiver_daily:<platform>`, pruned to 14 local days) with atomic `BEGIN IMMEDIATE` updates (`updated` list, `failed` dict, `platform_error`). Reads active platform rosters and download policy from `config.toml` + `ENABLED_PLATFORMS`, merges same-day `checkpoints.last_run_utc` completions as baseline, and formats the summary (`<list_threshold = 10` lists updated `@user` handles; lists failures concisely).
- **Per-user instrumentation (`archiver/archiver/orchestrator.py`):** Records each user's `_scan` outcome (`ok`, `banned`, `auth-failed`, `error`, `skipped`) immediately into `archiver_daily:<platform>` on the completion local calendar day, plus platform health/crash errors.
- **ARC bot scheduler & `/daily` command (`ops/ops/bot/` & `ops/ops/cli.py`):** Persists `daily_report.json` (`last_date`) in `BotState`. At >= `daily_report_hour` local time (default `21`, overridable via `ARC_BOT_DAILY_REPORT_HOUR`), broadcasts that day's summary once per local day to `allowed` chats via `send_and_track` (with per-chat retry backoff). Exposes `/daily [YYYY-MM-DD]` for on-demand lookup.

## Decisions

- **Daily schedule & tracking:** Send today's archiver summary once per local day at >= 21:00 local time (`ARC_BOT_DAILY_REPORT_HOUR`, default `21`), tracked via `send_and_track` for 24h auto-deletion like other bot messages (owner, 2026-11-14).
- **Report contents:** Show `updated/total users updated` per active downloading platform, list updated `@users` when `0 < updated < 10`, and report failure count + affected users when failures occurred (owner, 2026-11-14).

## Phases

- **D1:** Add `core/core/daily_report.py` + `core/core/_selftest_daily_report.py`.
- **D2:** Instrument `archiver/archiver/orchestrator.py` + test in `archiver/archiver/_selftest_orchestrator.py`.
- **D3:** Add `BotState` daily date persistence (`ops/ops/bot/state.py`) + `/daily` command parsing (`ops/ops/bot/commands.py`, `catalog.py`).
- **D4:** Wire daily scheduler & `/daily` handler (`ops/ops/bot/loop.py`, `ops/ops/cli.py`) + tests (`_selftest_bot.py`, `_selftest_bot_p2.py`).
- **D5:** Full verification (`test_seams.py` + package selftests), mark ADR implemented, restart `archiver` & `bot`, `ops health`, audit diff.
