# AGENTS.md

Single agent doc for this repo. Read first. Traps: `CLAUDE.md`. Architecture: `README.md`. Code map: `DESIGN.md`.

## Findings
- F53 [medium · 2 · 2026-12-22→2026-12-22] `drain.album_item_captions`: labels on every item make Telegram hide the album caption (verified on msgs 42313-42322; again on `ptr.k04_1797958429`).
  - Seam: albums split at 10 items, and reconnect segments restart `_part000`; number parts across the whole `group_key`.
  - Seam: a one-item batch uses `caption_for`; pending rows already carry ` · duet` / ` · solo`; the header inherits item 1's label.
  - Seam: a recording rewritten as a single `_part000` keeps that token in its caption; only `album_caption_for` strips it.
- F54 [medium · 1 · 2026-12-22→2026-12-22] Split recordings sent between 2026-12-21 10:02 and the 2026-12-22 09:00 splitter fix stutter: display times lost (verified on `_fakeoppa_1797950644`).
  - Originals are gone; rebuilding display times from H.264 frame order is untested.
- F55 [medium · 1 · 2026-12-22→2026-12-22] TikTok walk: archived posts skip `match_filter`, so 10 dead posts and nothing new reads as an IP block (verified by source).
  - Every walk stays incomplete until a new post; 30 dead posts stop it before older ones. Live occurrence unverified.
  - Fix: at either limit, probe one archived post (as `XPlatform._session_probe` does); success means not blocked. Do before the history re-run.
- F57 [medium · 1 · 2026-12-22→2026-12-22] `register_media`: split segments are priority-demoted inside a reconnect session album, so unsplit later segments sort first (verified by source).
  - Fix with F53: skip `SPLIT_PART_PRIORITY_DEMOTE` when the caller passes `group_key`; add an ordering test.
- F56 [low · 1 · 2026-12-22→2026-12-22] `reconcile_recordings` registers recorder split parts itself, without duet labels (verified by source).
  - Fix with F53: one labelling path shared with `register_media`.
- F39 [medium · 2 · 2026-12-04→2026-12-04] `recorder record` (bot `/record`): hung hours after `InstanceLock`, before `tiktok.lock`; cause unknown (verified). Next time: `kill -USR1 <pid>`, read `~/.local/log/record/<handle>.log`.

## Commands

- Tests: `python tools/setup_test_venv.py` once, then `PYTHONPATH="core:archiver:recorder:dispatcher:ops" PYTHONUTF8=1 .venv-test/bin/python3 tests/test_seams.py` (330 checks).
- Trap: selftests without their own isolation (e.g. `core._selftest_media_prep`) write the live `locks_dir`; run them with `ARCHIVER_CONFIG_HOME=<tmp>`.
- Ops selftests: `PYTHONPATH=core:ops PYTHONUTF8=1 .venv-test/bin/python3 -m ops._selftest_bot` (also `_selftest_bot_p2`, `_selftest_health`); not in `test_seams.py`.
- Selftests: `PYTHONPATH=core:recorder PYTHONUTF8=1 .venv-test/bin/python3 -m recorder._selftest_<name>`; same pattern per package.
- Deploy: all tools are editable `uv tool` installs; `ops restart <worker>` makes source edits live. `ops health` before and after.
- Reinstall (deps/entry points only): `uv tool install --force --editable ./<pkg> --with-editable ./core`; verify `core.__path__` from `/tmp`.
- Code changes go through TriAPI `rebuild/` dispatch.
- Line endings: LF only, enforced by `.gitattributes` (`* text=auto eol=lf`); renormalized 2026-10-10.
- Gated (2026-10-09): the 8 code dirs are in `~/.claude/dispatch-gate-paths.txt`; `.git/hooks/pre-commit` runs the ledger check. Hand fix: owner runs `dispatch-ledger-hand.sh`.
- Apply seams-verified edits with `--check "env PYTHONPATH=core:archiver:recorder:dispatcher:ops PYTHONUTF8=1 .venv-test/bin/python3 tests/test_seams.py" --cwd <repo>`; `--test` rolls back (no pytest counts).

## Live deployment (this machine, Fedora)

- Units `com.duy.{archiver,dispatcher,recorder,bot}.service` + `com.duy.logrotate.timer`: enabled, `Restart=always`, linger on. Must stay always-on (owner, 2026-10-09).
- Config root `~/.archive/.config` via `ARCHIVER_CONFIG_HOME` (unit drop-ins `10-env.conf` + shell). Without it, code falls back to `<repo>/.config`.
- Logs: `~/.local/log/<app>.{out,err}.log`. `$CONFIG/archiver-suite/logs` frozen since 2026-07-28.
- `OUTPUT_DIR=/home/dyne/.archive`; `ROUTES_DIR=/run/media/dyne/StoragEDGE/.routes`.
- Recorder `output_dir=/run/media/dyne/StoragEDGE/.records`; fallback root `state_dir` = `~/.recorder` (see below).
- StoragEDGE (120GB USB, NTFS; device letter varies, `sda2` on 2026-10-11, find via `lsblk`) can re-enumerate on a USB disconnect storm, leaving a dead mount; remount fixes it.
- SanDisk ULTRAFIT stopgap reverted 2026-10-09; an SD card reader is on order as StoragEDGE's permanent connection.
- Playwright Chromium + headless shell in `~/.cache/ms-playwright` (machine-local); age-restricted browser fallback confirmed resolving URLs.

## Recorder storage fallback (2026-10-09)

- `StreamCapture._choose_run_dir` (`recorder/recorder/capture.py`): primary `output_dir/<user>` only if root exists and a probe write succeeds.
- Otherwise warns and uses `fallback_dir/<user>`; `cli.py` passes `fallback_dir=config.state_dir`. Never creates the `output_dir` root.
- Reconnects re-run `start`, so a drive lost mid-session moves the next segment to the fallback; the in-flight segment is lost.
- Startup sweep runs on `output_dir` then `state_dir` (separate try/except, logs `fallback startup sweep`).
- Test: `_selftest_capture.test_start_falls_back_when_output_missing`. Built via TriAPI (DeepSeek), one test reply rejected and redispatched.
- One root list: `core.paths.recording_roots(output_dir, state_dir)`; used by startup sweep, watch, ban quarantine, unban restore, `archiver.reconcile_recordings`.
- Archiver learns the recorder `state_dir` from the recorder's `.env` `STATE_DIR` (`dotenv_values`, never `os.environ`), else `core.paths.recorder_state_dir()`.
- Residual: a `STATE_DIR` set only in the recorder unit environment (not `.env`) is invisible to the archiver; ops reads the pid default only.
- Tests: Seam 36 (`test_recording_roots_seam`), `_selftest_ban_escalation` fallback-root quarantine check.

## Durable behavior notes

- Priority order for design trade-offs: integrity > self-healing > seam robustness > efficiency.
- `PolicyStore` mutators lock `config.toml.lock`, re-read, then write; new mutators must use `_locked_mutation`. Hand edits take no lock.
- `archiver loop` calls `Config.refreshed()` per lane run and sweeper pass; roster edits apply from that platform's next run (`_selftest_roster_refresh`).
- A platform block that fails to build logs `config: <p> settings invalid` once per distinct error: at load that platform is off until restart.
- On refresh a failed block keeps its previous settings with the live roster, unless `download_enabled` changed since; then the platform is off.
- X session guard: at 5 adjacent not-found, `XPlatform._session_probe` looks up `/info` of the last resolved profile; alive needs a user `id`, then the streak resets.
- A run's first not-found also probes once, so early strikes are not deferred; the target persists across runs in meta `x_last_resolved`.
- `x_last_resolved` is written only when a pass registered new files (proof the profile resolved; a 429 pass is not).
- `download()` sets `Platform.last_incomplete`; an incomplete walk returns `partial`, keeps the full-history gate open and still advances `last_run`, which is scan order (owner, 2026-12-21).
- Meta `open_walk:<platform>:<user>` (`<cutoff>:<count>`) is written before each walk, cleared on completion and by `reset_user`; `_compute_date_min` never passes the held cutoff.
- `partial` counts as success for the loop exit code and the Instagram daily cycle; the daily report lists the user as failed.
- TikTok walks skip bad videos; `match_filter` stops the walk at 10 retryable errors, or 30 permanent ones with no post extracted between (IP block looks like dead posts).
- Trap: TikTok "status code N" errors (100001, 100004) hit live posts (looked up 2026-12-22); never treat them as permanent.
- A TikTok walk with 10 or more permanent errors and no post extracted is incomplete (suspected IP block); the next walk that extracts a post clears it.
- Seam: an IP block still passes as dead posts under 10 posts, or under 30 after a live one (`10204`; none in the week to 2026-12-22).
- Trap: yt-dlp calls `match_filter` on listing entries only for extractors with `_RETURN_TYPE = "video"`; fake extractors in tests need it.
- TikTok photo posts: yt-dlp's `match_filter` collects audio-only posts and skips them; gallery-dl then fetches each by its own URL (300s limit, stops after 3 failures).
- A photo post enters the yt-dlp archive only once its images are saved; a failed or empty one makes the walk incomplete, a removed one does not.
- Empty results and unknown TikTok error codes neither count toward nor reset that 3-failure stop; 30 of them without a save stop the photo pass.
- Trap: yt-dlp profile entries carry `timestamp`, not `upload_date`, so `daterange` alone opens every old unarchived post; the `match_filter` applies the cutoff first.
- Seam: a post that keeps failing with a retryable error holds that user's cutoff back; it costs repeat requests, no loss.
- A held TikTok recorder lock skips the download and advances no checkpoint.
- Seam: after 3 X resume walks the early stop returns, so a gap can remain; `run --full-history` resets the count.
- X walks that reached no post (expired cookies, network down) give their resume count back, never below 1 (`_give_back_walk`).
- Trap: the X auth flag also matches `401`/`403` inside tweet ids; never use it alone to lift the resume limit.
- Seam: Instagram hybrid silently skips an image whose download returns HTTP 400 or higher; the post stays unarchived for the next walk.
- Trap: gallery-dl `job.run()` swallows most errors and returns a nonzero status; always check it.
- Trap: gallery-dl `/info` on a suspended account returns no error and a bare `{category, subcategory}` dict; never treat any data as alive.
- Each walk and stories scan reloads `config.toml` and skips a user banned, deleting, or (built-in platforms) absent from `users` (`Archiver._left_roster`); no result is recorded.
- The main walk rechecks `_left_roster` after any quiet or pacing sleep; tests on built-in platform names must seed users into the `PolicyStore`.
- A malformed or non-UTF-8 `config.toml` on refresh logs a warning and keeps the last good roster; at startup it still fails `Config.load` (no last good copy).
- An added archiver user restarts `com.duy.archiver` after one quiet sweep, 3-6 minutes (`archiver/roster_watch.py`) (owner, 2026-12-04).
- That restart cuts downloads in progress on all lanes; manual loops only warn; `--ingest-interval 0` never restarts.
- Trap: X and Instagram gallery-dl downloads run in-process; "no child processes" does not mean the archiver is idle.
- Seam: recorder and dispatcher reads of `config.toml` stay stale until their own reload.
- Recorder `wait()` exit codes: -1 clean stop, -2 dead stream (zero bytes), -3 stall guard (`stall_timeout_s`, default 300); all three end the reconnect loop.
- Recorder discards segments under `RECORDER_MIN_SEGMENT_BYTES` (default 1MB) before remux; logs `discarded_stub`.
- Media writers publish atomically (convert stages hidden `.<name>` via `.tgtmp`, rename reveals; split parts hidden until published; send-time temp dotfile); sweep dotfile/extension filters plus Seams 6/7 keep debris out.
- `recorder record --user X` reloads the service on every exit path; `--no-reload` only when the caller reloads itself.
- `ops unload recorder` also SIGTERMs a manual `recorder record` (`health.foreground_pid`), touching `recorder_suppress_reload_flag` so it skips its reload.
- `recorder record` stops the service with `ops unload recorder --keep-enabled`, so a reboot mid-recording brings it back; plain `ops unload` still disables.
- A `/record` killed by a signal is reloaded by the bot (`loop._reload_recorder_if_killed`), unless the suppress flag is set or another manual run is alive.
- Seam: a killed terminal `recorder record`, or a `/record` killed after a bot restart, leaves the recorder down until reboot or `ops load recorder`.
- `recorder record` polls up to 600s to take `InstanceLock("recorder")` (`_acquire_recorder_lock`); the pid file is never waited on. A stopped manual run may still be remuxing.
- Recorder CLI processes dump all thread stacks to stderr on `SIGUSR1` (`faulthandler`). Trap: a process started before 2026-12-04 dies on SIGUSR1.
- Dispatcher whole-batch failures always set `retry_after` (`stall_backoff_s`, 300s); schema v5 `items.retry_after` gates `claim_next`/`claim_batch`.
- `delete_failed_missing` tallies vanished recorder files in `metadata` key `recorder_missing`; `ops health` warns for 7 days. Cancelled rows and already-sent copies are not counted.
- Seam: an unplugged StoragEDGE can trigger that warning although its files return on remount.
- Dispatcher wedged on one upload with Telegram route loss: `ops restart dispatcher` is the known unstick.
- `fast_upload` retries a part 3 times on `_RETRYABLE_ERRORS`, reconnect included; any other error restarts the whole file on the serial uploader.
- Stale `tiktok.lock` with service down: `ops restart recorder`; if still held and its pid is dead, remove it (`ops/RUNBOOK.md`).
- `ops.health` `@_memo` wrappers accept positional args only: `drain_eta_fields(60)`, not `window_minutes=60`.
- Archiver needs `curl-cffi>=0.16.0` (libcurl 8.21.0): 0.14.0's libcurl 8.15.0 UAF (CVE-2026-10536) SIGABRTed `archiver loop` ~100 times in `curl_easy_reset`.
- Check a crash's curl_cffi: `eu-unstrip -n --core=<core>`; 0.14.0 build-id `88b47b15…`, 0.16.3 `f92375e0…`. Floor applies only after a reinstall.

- Drain tests needing an immediate reclaim after a failed send must set `stall_backoff_s=0` (default 300s backoff); see Seams 11b, 15.
- Same-user recorder rows go up as one album per claim even with `BatchPolicy.SIZE_KEY` 1.
- Archiver groups under min batch (10) wait up to 168h (`BatchPolicy.DEFAULT_WAIT_H`); hours without sends with pending rows is normal.
- Seam: concurrent conversions of different sources sharing a stem have a check-then-rename race (per-source prep lock); accepted, rare.
- Failed splits back off per source (15 min, doubling, 24h cap) in `locks_dir/prep-<key>.backoff`; a size or mtime change resets it.
- In backoff, `prepare` returns `failed("split backoff: …")`, `split_for_upload` returns None, `recover_oversize_failed` skips the row without using its split slot.
- Split failures and backoff refusals set `PrepResult.retry_later`; orphaned ingest never memoizes those, so the backoff alone decides the retry.
- A missing AutoSplitter records no backoff; `.backoff` files 7 days past `until` are pruned on the next split failure.
- Failed-split cleanup removes only parts with the source's extension, never parts published before that attempt.
- `prepare` and `split_for_upload` recheck source size and mtime after `_prep_lock`; changed or gone means busy (or None), no backoff.
- Cut plan (`_plan_cuts`): `_keyframes` scan, `_size_groups`, `_merge_short_groups`, `_cut_times` give midpoint cuts at size switches or jumps over 30s, plus steps inside groups.
- The plan runs when `split_seconds > 0` or the file is over the ceiling, also on a converted file; without `split_seconds` the step is chunk-sized.
- Groups under `_MIN_GROUP_S` (30s) merge into the group before, never forward and never across a jump; a short opening group stays its own part.
- CLI splitter fallback ignores the cut plan and logs a warning; live splits import AutoSplitter in-process.
- A recording within the ceiling that needs no cut but changes decoder configuration gets one cut past its end, so AutoSplitter rewrites it as a single `_part000`.
- That check (`_has_extradata_switch`) runs only in recorder split mode; other videos with several configurations pass through as is.
- Seam: if that rewrite fails on both splitter routes, the in-ceiling recording stays unsent on disk and retries with backoff.
- A single-keyframe size run counts as a switch blip and merges into the group before; a genuine one-keyframe duet is indistinguishable.
- Recorder splits: `register_media(mark_duets=True)` appends `media_prep.duet_labels` to part captions; code still sends them per album item (F53).
- Trap: the segment muxer measures cut times from the file's first timestamp, not raw pts, hence midpoint cuts; gaps under two keyframe intervals tolerate little offset (unverified).
- Trap: a plan of `[]` clears `duration_split`, so a file barely over `split_seconds` with one size group passes whole.
- Parts that mix solo and duet carry one header configuration and switch in-band.
- Telegram draws a mixed part at one size, so solo after duet looks stretched, with one listed configuration or several (owner's phone, trials C and F, 2026-12-22).
- A mixed part declares its first frames' size, so a short group merged into the one before distorts only itself; hence no forward merge.
- Seam: a periodic cut landing inside a merged short group opens a part with it and distorts that part.
- Alternating short groups can merge into a long mixed part.
- Trap: ptr.k04 parts from `1797449127` lost their display times (F54 damage); never use them as playback samples.
- Trap: ffmpeg's concat demuxer does not reproduce several decoder configurations; append FLV bytes past the 13-byte header, both clips written with `-flvflags no_duration_filesize`.
- Seam: an old splitter without `cut_times` raises TypeError; `_split_in_process` treats it as a split failure and records backoff.

## Known tech debt

- [ ] Split candidates on size: `archiver/archiver/cli.py`, `dispatcher/dispatcher/send.py`; only if touched again.

## Decisions

- TikTok `longdesaint88890703` removed from the suite, files included (owner, 2026-12-22).
- Remove X `Longdesaint` too, files included, exact name only; approved, not yet done (owner, 2026-12-22).
- Albums get one caption, on the first item, listing duet parts, e.g. `@user · tiktok · live · duet: parts 5, 9` (owner, 2026-12-22).
- Repair and resend the stuttering split recordings: one part as trial, the rest only if it works (owner, 2026-12-22).
- F53, F54 and the X removal are done one by one, each in its own session (owner, 2026-12-22).
- Idea: do not separate solo and duet; cut at 15 min, waiting for a running duet to end (owner, 2026-12-22).
- Not adopted: it makes stretched parts more common unless parts are re-encoded onto one canvas.
- Ask owner: fewer parts with re-encoding, or keep the present cuts?
- Single silent videos stay Telegram GIFs; only album items get `nosound_video=True` (owner, 2026-12-11).
- `unsorted/` `HMd2fxGWMAAJ_S6.jpg` and `photo_6199662636559962635_y.jpg` stay as-is; their sort warnings are expected (owner, 2026-12-11).
- Duet cut plan: a trailing post-jump scrap stays its own part, even with fewer streams (owner, 2026-12-21).
- Duet cut plan: duet/solo groups shorter than ~30s merge into the group before them (owner, 2026-12-21).
- Duet/solo is decided per part by solid top/bottom bars outside the stream (cropdetect), not encoded width (owner, 2026-12-21).
- Only a live containing a duet part is marked, in the album caption; all-solo lives stay unmarked (owner, 2026-12-21).
- Measured: ptr.k04 duet parts are 720x1280 with picture 720x652 at y=314; solo 640x1280 has no bars.
- The duet marker is plain caption text, no hashtag (owner, 2026-12-21).
- A part with no verdict (all-black samples, probe failure, 300s `_LABEL_BUDGET_S` spent) is not listed as duet (owner, 2026-12-21).
- No `fast_upload` sender pool: setup is about 1.4s per file over 10 MiB, about 29 min/month, not worth it (owner, 2026-12-11).

- Recorder falls back to `~/.recorder/<user>/` when StoragEDGE is absent (owner, 2026-10-09).
- Delete `core.notify`/`notify_outbox` and the recorder `queue_event`; `ops bot` is the only start/end notifier (owner, 2026-10-11; moved from Ops Center 2026-10-14).
- Burner TikTok account treated as NOT banned (cookies pass login check); no `tiktok.txt` refresh from Firefox (owner, 2026-10-09).
- StoragEDGE ejected for a multi-day live run of the `~/.recorder` fallback, started 2026-10-09 (owner, 2026-10-09).
- Bot token for @Nothing_is_available_ARC_bot lives in suite `.env` as `RECORDER_BOT_API`; its only consumer is `ops bot` (reads it via `core.env.read_env_file`) (owner, 2026-10-12).
- Bot commands: `/record`, `/recstatus`, `/ar_add` (archiver), `/re_add` (recorder), `/remove`, `/list` (recorder); old `/add`, `/addrecord` dropped (owner, 2026-10-13).
- Fallback trial runs ~1 week; StoragEDGE stays unmounted until about 2026-10-16 (owner, 2026-10-09).
- Trial ended early: StoragEDGE replugged and auto-mounted 2026-10-11 15:28 (owner, 2026-10-11).
- Gate this repo's code dirs (dispatch-gate-paths + ledger pre-commit hook), like SemAI/TriAPI (owner, 2026-10-09).
- "Long outdated" means the whole repo: bring docs, deps and layout in line with the current global rules (owner, 2026-10-09).
- `requirements.txt` deleted; per-package `pyproject.toml` is the only dependency source (owner, 2026-10-09).
- `PROJECT_MAP.md` folded and deleted under the current rules (owner, 2026-10-09).
- Historical plan docs folded in and deleted; git history keeps them; `<repo>/.config` leftover trashed (owner, 2026-10-09).
- Linux (systemd) and macOS (launchd) are the only supported platforms (owner, 2026-10-09).
- Absorb `vlog_bridge` (ARC bot) into the suite; purge Ops Center completely after a tarball to `~/.archive` (owner, 2026-10-14).
- ARC bot scope: every suite CLI command via shorthand, graceful per-command status reply, record start/stop messages (owner, 2026-10-14).
- ARC bot deletes its own messages and the owner's commands 24h after sending (owner, 2026-10-14; Bot API caps deletes at 48h).
- ARC bot destructive commands need an inline Yes/No confirm, 60s expiry; read-only and additive run directly (owner, 2026-10-14).
- Fix dispatcher reconnect wedge (stale Telethon `_ping` kills each reconnect at 60s) and add an `ops health` stall warning (owner, 2026-10-14).
- ARC bot allowed ids live in suite `.env` as `ARC_BOT_ALLOWED_IDS` (comma list), next to `RECORDER_BOT_API` (owner, 2026-10-14).
- During DeepSeek peak (01:00-04:00, 06:00-10:00 UTC weekdays), dispatch falls back to OpenRouter instead of pausing (owner, 2026-10-15).
- ARC bot lives in `ops` as `ops bot`, unit `com.duy.bot`, stdlib HTTP only, ops keeps zero deps (owner, 2026-10-14).
- `tools/recover_suite_db.py` is a generic recover/verify/swap; no backup-merge step (owner, 2026-10-09).
- Three already-applied one-shot path/config migration scripts deleted (owner, 2026-10-09).
- Anything Windows-only can be removed: CRLF → LF renormalize, trash `miki_status.py` + its `.gitignore` lines (owner, 2026-10-10).
- Bound `TelethonSendStrategy.__aexit__` disconnects to 5s each so shutdown fits 45s (owner, 2026-10-10).
- Shutdown disconnect problems are log-only, no Telegram notify: the dispatcher is the sole sender and already disconnected (owner delegated, 2026-10-10).
- Disconnect-timeout investigation deferred to a new session (owner, 2026-10-10).
- Orchestrator selftests cover disk-full purge, auth circuit, reconcile users, stories auth backoff (owner, 2026-10-11).
- Fix every known open problem in-session; no deferred "still open" lists (owner, 2026-10-11).
- Ops Center references removed from Hivemind (memory + inventory) and TriAPI AGENTS.md, pushed (owner, 2026-10-14).
- Archiver stack is Fedora-only: Mac repo copies, config dirs and Gemini project state deleted; Fedora is the sole deployment (owner, 2026-10-14).
- Recorder split mode splits by duration (`split_minutes`, default 15, `0` = off; code `split_seconds`) into ordered album parts regardless of size (owner, 2026-11-21).
- Live recorder `split_minutes = 20` in `$CONFIG/recorder/config.toml`; code default stays 15 (owner, 2026-11-21).
- Duet segments (resolution change) go to separate files from the solo stream; marking rules in the duet/solo marker lines above (owner, 2026-12-21).
- Loop lanes, X fixes, quiet window and bot-detection protocol: decisions live in [Per-platform-loop-lanes-adr.md](Per-platform-loop-lanes-adr.md).
- X priority re-injection every 4h only: live `.env` `ARCHIVER_PRIORITY_REINJECT_S=14400`, `ARCHIVER_PRIORITY_REINJECT_USERS=0`; code defaults unchanged (owner, 2026-11-28).

- Instagram keepalive, hybrid daily cycle and daily ARC report: decisions live in [Instagram-keep-alive-adr.md](Instagram-keep-alive-adr.md), [Instagram-hybrid-playwright-adr.md](Instagram-hybrid-playwright-adr.md), [Daily-archiver-update-adr.md](Daily-archiver-update-adr.md).

## Index

- `core/core/` shared library: store/schema (`suite.db`), ingest, dedup, quarantine, media_prep, `platform/` OS seam.
- `archiver/` media-archiver: scheduled platform scans (X, TikTok, Instagram) via gallery-dl/yt-dlp, reconcile, orphaned routes, `roster_watch.py` auto-restart.
- `dispatcher/` sole Telethon media sender (`ops bot` sends only control messages via Bot API): claim/drain/send, fast upload, delete-after-upload.
- `recorder/` TikTok live recorder: `state.py` loop, `capture.py` yt-dlp, `platforms/` URL resolve + browser fallback, `startup_sweep.py`.
- `ops/` CLI: install/load/unload/restart/health/watch/update/logrotate/bot; `bot/` ARC Telegram bot (`catalog` command table, `actions` confirm/run, `loop`, `telegram`, `state`); `RUNBOOK.md`.
- `tests/` `tests/test_seams.py` is the seams runner over `tests/seams/` (topic modules + `_harness.py`), plus the dispatcher stall-backoff test. `tools/` one-off migration/maintenance scripts.
- Docs: `README.md`, `DESIGN.md`, `USER-GUIDE.md`, `AUTOMATION.md`, `ops/RUNBOOK.md`, per-package `README.md`, `CLAUDE.md`, `Instagram-keep-alive-adr.md`, `Instagram-hybrid-playwright-adr.md`, `Daily-archiver-update-adr.md`, `Per-platform-loop-lanes-adr.md`, `Recording-loss-plan.md` (temporary).

## Carryover

### Next: queue, one session each, in order (start here)
- Code changes go through TriAPI dispatch; autosplitter is the sibling repo `../autosplitter`, imported in-process.
- First: recorder (started 2026-12-22 08:49) and archiver (09:07) run code predating the split fixes (58de0c8, aacff1f, autosplitter 44dc485).
  - Restart each once idle. Next free step after that: F55, in its own session.
  - Recorder idle: no "◉ recording" in `ops health`, no child process, no media file changed in run dirs for 3 minutes.
  - Check that twice, 30s apart; the restart command must be conditional on the result.
  - Archiver: the X lane rarely rests; an all-lanes-resting gate did not fire in about 100 minutes. A restart cuts downloads in progress.
- S1, F55: TikTok walk probe; it can miss posts now and blocks the history re-run.
- S2, F53 (with F56, F57): `drain.album_item_captions` in `dispatcher/dispatcher/drain.py` and the consumers of `core.media_prep.duet_labels`.
  - Same dispatch: two `media_prep.py` comments still say short groups merge into "a neighbour"; it is the group before.
- S3, F54 (after S2, so resent albums get right captions): repair trial on one part of msgs 42313-42322 (`_fakeoppa_1797950644`, parts 000-009).
  - Trap: parts cut by the old splitter can end in a phantom ~15s audio duration; `run_split` then falls back to the direct route and keeps several configurations.
- S4 (before the history re-run), remove X `Longdesaint`; first check none of its rows is `sending`:
  - `archiver delete --platform x --user Longdesaint`.
  - From a neutral cwd (repo root imports the wrong `core`): `ItemStore.reset_user`.
  - Trash `~/.archive/x/Longdesaint` and `gallery_dl/x/Longdesaint_archive.sqlite3`; clear meta `x_deepwalk:Longdesaint`.
  - Last: `PolicyStore.unmark_deleting`.

### [Recording-loss-plan.md](Recording-loss-plan.md) - Active, separate plan
- Left: owner Wi-Fi, history re-run (fix F55 first), cleanup. Delete the file when all are done (owner, 2026-12-21).

### Duet/solo markers
- Real sample parts: msgs 42266 (solo), 42267/42271 (duet) of ptr.k04; re-download to re-test `duet_labels`.

- **Watch:** fast-album `media rejected by destination (album` should drop near zero (was 19/21 for albums with silent videos); residual rejections still retry natively.

### [Per-platform-loop-lanes-adr.md](Per-platform-loop-lanes-adr.md) - Accepted; Live
- **Seam:** splitter edits are imported lazily from the sibling checkout; a process that already split keeps old code until restarted.
- **Watch:** First live user add should log `Users added (...); restarting archiver service`, then start cleanly; verified only by selftest and temporary systemd unit.
- **Seam:** Single mode passes no `quiet_cb`, so `ops health` renders a quiet pause as `scanning <p>/@<user>` with no quiet hint.
- **Seam:** IG stories lane (`run_stories`) has no quiet check; harmless while sweeper is off, revisit if re-enabled.
- **Seam:** In `single` mode with `ARCHIVER_MAX_CONCURRENT_PLATFORMS>0`, quiet sleep holds the platform semaphore (default 0 and `lanes` unaffected).
- **Seam:** `maybe_refresh_instagram_cookies` runs each Instagram lane tick (hourly), rolling `should_refresh_cookies` more often in the 12-48h window (skipped in hybrid mode, live default).

Last audit: 2026-12-22 wrap-up (audited through `aacff1f`; 1 new finding).

- Telethon-internal auto-reconnect re-sends the pending ping, so only the manual `_force_reconnect` path needed the `_ping` reset (source read, Telethon 1.45).
- 2026-11-28 07:01 failure, reconnect, successful retry is the healthy order.
- Watch: `_drain_with_stop_grace` and live `retry_after` backoff not yet seen live; shutdown disconnect logs: grep `disconnect timed out after` in `dispatcher.out.log`.

### ARC bot (P1 live 2026-10-14, P2 live 2026-10-15 in 5aaa19a)
- P1 (ab9f425): `ops bot` = `com.duy.bot`, `KillMode=process`; state in `$CONFIG/archiver-suite/bot/` (offset, reports, sent ledger).
- Notices: one send per loop pass; failed chats retried next passes, max `BROADCAST_TRIES`=5; `_send_with_retry` is record-waiter only (F19).
- Ops Center purged (tar `~/.archive/opscenter-2026-10-14.tar.gz`); vlog-bridge disabled. Errors only in `~/.local/log/bot.err.log`; silence = polling fine.
- Trap: OpenRouter fallback (DeepSeek peak) mangled fences/docstrings and invented APIs; agy wrote all bot modules clean. Prefer agy for new files.
- P2 commands: aliases `/health /qstatus /stats /rstatus /queue /restart /update`; `/a /r /d /o <args>` pass through to archiver, recorder, dispatcher, ops.
- P2 classification lives in `catalog.py` tables: refused daemon/interactive verbs, `_SAFE_PREFIXES` and `_SHOW_ONLY_VERBS` run directly, everything else gets Yes/No.
- Confirmations are in memory (`actions.Pending`, 60s); a bot restart drops open prompts, and stale buttons answer "expired".
- Non-detached runs post `running: <cmd>`, then a thread edits it to ✓/✗ with exit code and output tail; timeouts 120s, 600s, 3600s per verb.
- Self-affecting ops verbs (install, uninstall, update, load/unload all or bot, restart bot) reply first, then detach; output in `~/.local/log/bot-detached.log`.
- `ops update --no-watch` exists for the bot; `/update` always appends it.
- `/record` output goes to `~/.local/log/record/<handle>.log`, replaced each run, outside logrotate's `*.log` glob; unwritable dir falls back to a temp file.
- Recording notices replace each other: start and end send first, then delete the chat's previous report, so only the latest status stays.

### Standing traps
- Test-writing: DeepSeek failed fake-heavy selftests three rounds; agy wrote all four first try (2026-10-15). Prefer agy for new tests.
- `apply_dispatch` check timeout is 120s; the full suite (~124s) exceeds it. Check with seams + the file's selftests (~75s), full run after.
- X auth signals include bare `"401"`/`"403"` substrings; with the `twitter` logger attached, a logged tweet ID containing them would falsely trip auth (unverified risk).
- `apply_dispatch --response` takes the stored `logs/responses/<sha>.txt` path, not the task `.out`; `--new` needs one ```python fence.
- apply_dispatch has no paired apply: when a fix changes behaviour a test pins, apply code with compile+seams check, then the test with its selftest.
- agy may write the target file itself and prefix prose; diff the tree after every agy call, before apply.
- `ops restart` takes exactly one worker per call.
- `.venv-test` installs all packages editable, so subprocess cwd in seams can't fail a test; `locks.py` `parents[2]` unprovable by mutant.
- Exempt from the end grep: `ban_check.py`/`capture.py` browser UA strings, gallery-dl fingerprint `firefox:windows` (`config.py`, USER-GUIDE).
- `recover_suite_db` verified by read-only `--force` dry run on live DB; `migrate_split_roots --src` is required.
