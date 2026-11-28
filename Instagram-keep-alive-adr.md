# ADR: Instagram Playwright Cookie Keepalive

Status: Implemented

## Context

- `archiver` downloads Instagram via `gallery-dl` using a static Netscape cookie file (`INSTAGRAM_COOKIES_FILE`) and `browser` TLS/UA fingerprint (`INSTAGRAM_BROWSER`, default `firefox`).
- `archiver.cookies` only re-exports plaintext `cookies.sqlite` from Firefox (`FIREFOX_PROFILE`, gated by `COOKIE_REFRESH_DAYS=3`); it never drives a live browser session and is skipped whenever `download_enabled = false` for `instagram`.
- `recorder` already runs a Playwright Chromium keepalive (`recorder.cookie_refresh.simulate_human_browsing`, `recorder.platforms.tiktok_browser`) tracked in `suite.db` `meta` (`tiktok_last_cookie_refresh`).

## Architecture

- **Pre-build seed command:** Interactive one-shot CLI helper (Playwright `headless=False`) for the owner to log into Instagram once on desktop, wait for `sessionid` + `ds_user_id`, and write `INSTAGRAM_COOKIES_FILE` atomically via `_playwright_to_netscape` + `_write_atomic` (avoids Firefox/KWallet dependency).
- Move shared Playwright primitives (`_launch_chromium` or parameterized browser launcher, `_netscape_to_playwright`, `_playwright_to_netscape`, `_write_atomic`, parameterized `simulate_human_browsing(cookies_file, url, ...)`) into `core` so `recorder` and `archiver` share one implementation.
- Add `playwright>=1.50` to `archiver/pyproject.toml` and reinstall `media-archiver` editable (`uv tool install --force --editable ./archiver --with-editable ./core`); reuse cached browsers in `~/.cache/ms-playwright`.
- Track cadence in `suite.db` `meta` (`instagram_last_cookie_refresh`) inside `archiver loop` (12–48h schedule mirroring `recorder.state._scan_priority_list_once`).

## Constraints

- **Browser/TLS parity:** `gallery-dl` `browser` must match the cookie-refresh browser; Chromium keepalive requires `INSTAGRAM_BROWSER=chrome`, or keeping `INSTAGRAM_BROWSER=firefox` requires Playwright Firefox (`pw.firefox.launch`).
- **Safe cookie write-back:** Unlike `recorder`'s unconditional write, guard `instagram.txt` updates so cookies are written only when not redirected to `/accounts/login/` or `/challenge/` and `sessionid`, `csrftoken`, and `ds_user_id` remain present.
- **Seed dependency:** Keepalive maintains an active session only; an expired or challenged `sessionid` still requires a fresh browser export. `archiver.cookies` supports Firefox `cookies.sqlite` only (Chromium derivatives like Cốc Cốc encrypt `v11` cookies via OS keyring/KWallet).
- **Pause behavior:** Run keepalive outside `_ensure_platform_healthy` if IG cookies should stay warm while `download_enabled = false`.

## Decisions

- Browser pairing: keep `chrome` as a configurable option, use `firefox` (`INSTAGRAM_BROWSER=firefox`, Playwright Firefox) by default since Chrome setup flagged the account (owner, 2026-11-14).
- Pause behavior: run keepalive only when `instagram` is active (`download_enabled = true`); skip when `download_enabled = false` (owner, 2026-11-14).

## Phases & Implementation

- **T1 (`core/core/browser_cookies.py`, `recorder`):** Extracted `netscape_to_playwright`, `playwright_to_netscape`, `write_atomic`, `launch_browser` (`firefox`/`chromium`/`chrome` + gallery-dl spec normalization + once-per-process binary self-heal), and `simulate_human_browsing` (lazy `playwright` import) into `core`; updated `recorder/cookie_refresh.py`, `recorder/platforms/tiktok_browser.py`, `recorder/platforms/tiktok.py`, and `recorder/_selftest_cookie_refresh.py`.
- **T2 (`core/core/_selftest_browser_cookies.py`):** Added `/accounts/login/` + `/challenge/` URL guard and `{sessionid, csrftoken, ds_user_id}` cookie check before `write_atomic`; verified import isolation without Playwright and rollback on failed replace.
- **T3 (`archiver/archiver/cli.py`, `core/core/browser_cookies.py`):** Added `seed_cookies_interactive` and `archiver cookies seed [--platform {instagram,tiktok}] [--timeout SEC]` (`headless=False` login waiting for `sessionid` + `ds_user_id`); added `scenario_cmd_cookies_seed` in `archiver/_selftest_cli.py`.
- **T4 (`archiver/pyproject.toml`, packaging):** Added `playwright>=1.50`; reinstalled `media-archiver` editable with `--with-editable ./core` (`core.__path__` verified from `/tmp`); installed Playwright Firefox (`firefox-1572`) into `~/.cache/ms-playwright`.
- **T5 (`archiver/archiver/cookies.py`, `archiver/archiver/cli.py`):** Added `should_refresh_cookies` (12–48h cadence) and `maybe_refresh_instagram_cookies` (`suite.db` `meta.instagram_last_cookie_refresh`, skipping when `DownloadPolicy` `download_enabled = false`), wired into `cmd_loop`; added `scenario_ig_keepalive` in `archiver/_selftest_cli.py`; restarted `recorder` and `archiver` (`ops health` nominal).
- **Verification:** `tests/test_seams.py` (303), `core._selftest_browser_cookies` (67), `archiver._selftest_cli` (141), `recorder._selftest_cookie_refresh` (24), `recorder.platforms._selftest_tiktok_browser` (52).
