# Architecture & Design Note

Dense map of the Media Archiver Suite for fast navigation + revision. Companion
to `README.md` (what) / `USER-GUIDE.md` (how). Lookup-oriented, not narrative.
Verify `file:line` against code before trusting — comments may lag.

## TL;DR topology

Four processes + ops, pivoting on **one SQLite file** (`$CONFIG/archiver-suite/suite.db`; `$CONFIG` = `<repo>/.config`, or `ARCHIVER_CONFIG_HOME` — `~/.archive/.config` on this machine).
No IPC sockets; they coordinate via the DB + on-disk artifacts.

```
archiver (download+reconcile) ─┐                   ┌─ recorder (TikTok live capture)
                               ├─► suite.db ◄──────┤
        writes pending rows ───┘  items/checkpoints/circuit/metadata (WAL)
                                          │ dispatcher claims pending
                                          ▼
                                   dispatcher ──► Telegram (Telethon/MTProto)
   ops: reads on-disk artifacts + systemd ONLY (imports core, never a worker)
   core: the shared lib every worker imports
```

**Rules:** producers (archiver, recorder) + dispatcher all import `core`, never each
other. ops imports no *worker* (core is fine). Installs are `uv tool` venvs with an
**editable** `core` (a frozen non-editable core crashes on schema bump).

## core/core/ — the shared spine

| module | purpose | key symbols |
|---|---|---|
| `schema.py` | DDL + connection factory; WAL+busy_timeout; `SCHEMA_VERSION=5`, keyed migrations via `user_version` | `connect`, `db_path`, `DEFAULT_DB_PATH`, `SchemaVersionError` |
| `models.py` | Item dataclass + status state machine | `Item`, `Status{PENDING,SENDING,SENT,FAILED}`, `TERMINAL` |
| `store.py` / `stores.py` | concrete `ItemStore` + role views (`ProducerStore`/`QueueStore`/`AdminStore`); `claim_batch` (homogeneous album claim; bucket is **source-aware** via `album_bucket` — orphaned rows group mixed `media` vs `document`, and a document group is held while a same-subfolder media sibling is still pending = media-before-documents), `add_pending`, `reset_stuck_sending`, dedup queries | `ItemStore`, `claim_batch`, `sent_twin`, `mark_*` |
| `ingest.py` | THE enqueue primitive: stabilize→hash→dedup-collapse→insert (every producer); `recover_oversize_failed` — self-healing backstop for FilePartsInvalid-quarantined rows (split → requeue parts → retire row; run by the archiver's ingest sweep, 1 split/pass) | `register_file`, `recover_oversize_failed`, `IngestResult`, `IngestOutcome` |
| `dedup.py`/`hashing.py`/`backfill.py` | content-hash dedup; backfill hashes for legacy rows | `dedup_user`, `backfill_content_hashes` |
| `identity.py` | resolve (identifier,date,title) from sidecar/filename/hash | `resolve` |
| `stability.py` | skip half-written files | `is_stable` |
| `orphaned.py` | chat_id-folder ingest + subfolder→album routing; keep-original-as-document for converted sources (an OVERSIZE original is stream-copy split into its own doc album — never registered raw, the 2026-07-12 FilePartsInvalid fix) | `ingest_chat_id_dirs`, `ORPHANED_SOURCE`, `subfolder_of` |
| `routing.py` | canonicalize `[<label>~]chat_id[.t<topic>]` token (dash-free→`-100…`, cosmetic label stripped) | `parse_route`, `Route`, `is_chat_id` |
| `grouping.py` | split-part album group keys | `split_group_key`, `is_split_group` |
| `files.py` | media-type sets (`PHOTO_EXTS`/`INLINE_VIDEO_EXTS`/`DOCUMENT_VIDEO_EXTS`/`VIDEO_EXTS`/`MEDIA_EXTENSIONS`, `ALBUM_MAX`) + album buckets: `media_bucket` (photo/video/single, all producers) and `orphaned_kind` (`media` = photos+inline video, `document` = non-inline containers `.mkv`/`.wmv`/`.avi`/…, `.gif`, other — chat_id folders), unified by source-aware `album_bucket`; sidecar-aware delete; `prune_empty_dirs` (empty-folder auto-cleaner, spares `#`-prefixed hashtag buckets). Leaf module — also THE home of `ORPHANED_SOURCE_NAME` (re-exported by `orphaned.py` as `ORPHANED_SOURCE`) | `media_bucket`, `orphaned_kind`, `album_bucket`, `cleanup_sidecars`, `prune_empty_dirs` |
| `media_prep.py` | make file Telegram-compatible pre-enqueue: remux/re-encode video, split >ceiling (or a caller-supplied `split_seconds` for recorder split mode); ceiling holds even when ffprobe fails or reports no size (an unprobeable oversize file is split or REFUSED, never passthrough-registered raw); `split_for_upload` (public split-only, lock-guarded); `streamable_temp` (send-time net), `is_nonstreamable_video` (doc decision). Gated to `PREP_VIDEO_EXTS` (photos never become video); convert output is staged hidden (`.<name>`, via `.tgtmp`) and revealed by rename only when final (single output or split parts) | `prepare`, `split_for_upload`, `streamable_temp`, `is_nonstreamable_video` |
| **`ffprobe.py`** | shared ffprobe: subprocess+json+timeout | `probe_json` |
| **`ffmpeg.py`** | shared ffmpeg runner (bool, never raises) | `run_ffmpeg` |
| **`heartbeat.py`** | cross-proc status files: atomic write + liveness/staleness read + **`pid_alive`** (the one liveness primitive) | `write_atomic`, `read_live`, `clear`, `pid_alive` |
| **`paths.py`** | single source for cross-proc artifact paths | `tiktok_lock`, `dispatcher_progress`, `archiver_loop`, `recorder_pid`, `recorder_state_dir`, `recording_roots` (recorder `output_dir` + `state_dir` fallback), `locks_dir`, `dispatcher_stop_flag` |
| **`env.py`** | env parsing; req=fail-loud, opt*=warn+default (self-healing tunables) | `req`, `opt`, `opt_int/float/bool`, `MissingEnvVar` |
| `instance_lock.py` | generic singleton flock; `_already_running_error` hook | `InstanceLock`, `InstanceAlreadyRunning` |
| `deletion.py` | safebrake guard on every delete path | `DeletionGuard` |
| `quarantine.py` | reversible on-disk quarantine for banned/suspended/gone users: moves `{output_dir}/{platform}/{username}/` → `.../.deleted/{username}/` (dot-prefix so every folder-scan consumer skips it — no per-consumer ban lookup needed); repoints queued rows under the moved path; `restore_user` is the exact inverse (used by `unban`) | `quarantine_user`, `restore_user`, `LOCKED_SKIPPED` |
| `manual_delete.py` | deferred-trash sweeper behind `archiver delete` — the MANUAL, terminal deletion path, distinct from `quarantine.py`'s reversible auto-ban move. Three-stage lifecycle driven by one PolicyStore roster entry: request (mark + drop from active list, no files touched) → trash (once every DB row is `sent`, folder sent to the OS trash via `send2trash`, `trashed_at` stamped; any pending/sending/failed row defers the sweep) → row GC (`RETENTION_DAYS` after `trashed_at`, DB rows purged) | `process_pending_deletions`, `DeletionSweepReport` |
| `policy_store.py`/`policies.py` | config.toml scoped resolution (user>platform>default) | `PolicyStore`, `DeletePolicy`,`BatchPolicy`,`DedupPolicy`,`AutoIngestPolicy`,`DownloadPolicy`,`SortPolicy`,`FailedRetryPolicy`,`ProtectionPolicy`,`PriorityPolicy` |
| `scan_order.py` | per-cycle user walk order: staleness-first (oldest `checkpoints.last_run_utc` first) + jitter; `due_for_reinjection` (min-of count/time trigger for priority re-scan); `auto_priority` (rank regular posters by distinct post-days). Pure; store supplies `last_runs_for_platform`/`active_days_since`, orchestrator `_priority_users`/`_auto_regulars_cached` apply caps + 2-week cache | `order_users`, `due_for_reinjection`, `auto_priority` |
| `sanitize.py` | banned-word strip (names+captions) | `Sanitizer`, `ReloadingSanitizer` |
| `sorter.py` | move loose files into platform/user homes | `sort_unsorted` |
| `termui.py` | shared terminal UI + `human_size`/`human_duration`/`age` (SI style) | `banner`, `field`, `setup_logging` |
| `migrate.py` | one-time 2-DB→1-DB migration | `migrate` |

State machine: `pending →claim→ sending →ok→ sent` / `→fail→ pending|failed` /
`→floodwait/watchdog→ pending`. No `queued` (writing the row IS the handoff).

## archiver/archiver/

| module | purpose |
|---|---|
| `orchestrator.py` | Template Method cycle: circuit→health→recover→per-user{reconcile→download→checkpoint}; post-run reconcile-all + orphaned-ingest + auto-sort + backfill. Loop lanes call `run(shared_tail=False)`, and the ingest sweeper runs `housekeeping()` hourly for that tail. Checkpoint = `date_floor=MAX(upload_date WHERE sent)`. **Fetching platforms run CONCURRENTLY** (`_run_platforms` gathers `_run_one_platform`, each on its OWN `ItemStore` connection; cap `ARCHIVER_MAX_CONCURRENT_PLATFORMS`, `1`=sequential). `run_stories()` = IG stories-only fast lane (own cadence, no checkpoint advance) |
| `platforms.py` | Strategy `Platform` (X/IG gallery-dl, TikTok yt-dlp); `LocalPlatform` = folder, no download. new-download = before/after dir diff. Per-platform `Pacing` (IG/TikTok own sleep-request/sleep-429/retries/user-gap, decoupled from global `SLEEP_*`); `browser` fingerprint matches cookie origin. **`_GDL_LOCK`** serializes the process-global `gallery_dl.config` critical section across concurrent in-process gallery-dl jobs (X + IG + IG-stories), held per-user → one request stream per account. IG `download`(posts/reels, date-min) vs `download_stories`(stories, no date-min). **Incremental = the extractor archive** (skips re-downloads); `date-min` is a no-op for the X/IG extractors. X adds gallery-dl `skip=abort:N` (`X_ABORT_AFTER`, dflt 20) → newest-first walk aborts N consecutive already-archived files past the frontier on `/media` (which runs with `replies: true`), gated on `date_floor` so first-run/`--full-history` still walks fully; IG intentionally omits it (`abort_after` knob present); `/with_replies` is a deep backfill run on first run, then every 30-45 days per user (meta `x_deepwalk:<user>`, `X_DEEP_WALK_DAYS`, 0 = every pass); author check is `post-filter`; `quiet_hours` (`<PLATFORM>_QUIET_HOURS=HH-HH` local, default `01-08`, empty disables, malformed warns+defaults) checked by `_scan` via `core.daily_cycle.quiet_wait_seconds` before each user (daily per-platform 0-30 min start offset; sleeps until end + 0-30 min and skips inter-user gap) |
| `reconcile.py` | walk disk→register stable files via `register_file`→seed extractor archives; `reconcile_recordings` scans every `core.paths.recording_roots` root (recorder `state_dir` read from the recorder's own `.env`), skipping a missing/unreadable root |
| `cookies.py` | Firefox cookies.sqlite→Netscape txt (copy-first); cookie-refresh self-heal |
| `lock_reader.py` | read tiktok soft-lock; **liveness-gated** (self-heals stale lock) |
| `loop_state.py` | loop phase heartbeat (via core.heartbeat + core.paths): single-mode `scans` (`write_running`/`scan_done`/`write_sleeping`); lanes-mode `lanes` map via `_lanes` (`lane_running`, `lane_quiet`, `lane_sleeping`, `lane_stopped`, `lane_exit`) |
| `roster_watch.py` | restarts the archiver service once users added to config.toml settle for one ingest-sweeper tick; a non-service loop only warns |
| `config.py` | env (core.env) + config.toml |
| CLI: `start/run/loop`, `stories`, `ingest`, `sort`, `backfill`, `bootstrap`, `reset{failed,uploads,user,all}`, `local`, `cookies`, `config`, auto-{ingest,sort,retry}, `download`, `banned` |

## recorder/recorder/

| module | purpose |
|---|---|
| `state.py` | state machine LISTENING→RECORDING→HANDOFF→STOPPED + producer/consumer uploader thread; **lock held only around active recording** |
| `capture.py` | yt-dlp wrapper (ffmpeg HLS, MPEG-TS, --no-part, infinite retries); **process-group kill** (no orphaned ffmpeg); reconnect on premature still-live exit; run dir falls back to `fallback_dir` (= `state_dir`) when `output_dir` is missing/unwritable, never creating the `output_dir` root |
| `platforms/base.py` | `LivePlatform` Protocol (structural) |
| `platforms/tiktok.py` | TikTokLive lib (sync↔async bridge per call); `_extract_pull_url` picks **highest-possible quality** (origin→uhd→hd→sd→ld via `live_core_sdk_data` levels, else name-rank; **FLV breaks ties**); age-restricted → `tiktok_browser` fallback |
| `platforms/tiktok_browser.py` | age-restricted (18+) fallback: headless Chromium (Playwright) drives the live page so TikTok's JS signs the pull URL; sniffs room-info JSON → same highest-quality selector (falls back to default-quality media-URL sniff); **self-healing browser install** (auto `playwright install chromium` on a stale/missing build, once per process) |
| `cookie_refresh.py` | `simulate_human_browsing(config)`: keeps the TikTok session cookie file alive between lives by driving a headless, non-persistent Chromium through a few scroll-and-pause cycles, then writing rotated cookies back to `tiktok_cookies_file`; reuses `tiktok_browser`'s launch/cookie-parse helpers. Triggered from `state.py`'s `_scan_priority_list_once` on a probability curve keyed off `core.ItemStore`'s `tiktok_last_cookie_refresh` metadata (forced past 48h, tapering off, never under 12h) — not a literal `RecorderState.HANDOFF` hook, since that transition itself does nothing but set `self.state` |
| `enqueue.py` | `register_file` at `priority=5` (before archiver's 10), min-batch exempt |
| `startup_sweep.py` | reconcile disk↔queue once at start, over `output_dir` and the `state_dir` fallback root (sent→del, pending/sending→leave, failed→re-arm, new→ingest, drop empty dirs via `core.prune_empty_dirs` — `#`-prefixed hashtag buckets spared) |
| `lock.py` | `TikTokLock` writes pid-stamped heartbeat (via core.heartbeat + core.paths) |
| `watch.py` | dashboard snapshot/render; `_pid` via `heartbeat.pid_alive` |
| CLI: `start[--daemon]`, `record`, `stop`, `status`, `watch`, `config` |

## dispatcher/dispatcher/

| module | purpose |
|---|---|
| `drain.py` | `drain_forever`: serial claim→send→mark; circuit breaker (`_CIRCUIT_TRIP_AT=8`/60s); `run_housekeeping` (failed-missing GC→prune→**transient auto-recover** (`reset_failed_transient`, default on)→opt-in blanket `auto_retry_failed`→stuck watchdog, every 15min); missing-file+dedup pre-filter; `recover_media_empty` (atomic-album per-item fallback); **cooperative `stop_flag_path`** (`core.paths.dispatcher_stop_flag`) checked between batches → clean exit for `ops update` |
| `send.py` | `TelethonSendStrategy`: FloodWait+backoff+stall-watchdog+reconnect; video/photo/doc paths; **proactive photo compat** (single+album); **fail-fast `SessionUnauthorized`** (startup `is_user_authorized`, mid-send `UnauthorizedError`/`AuthKeyError`). Single video sends attach explicit ffprobe attrs; native video **albums** rely on Telethon's own per-item geometry → **`hachoir` is a hard dep** (without it album videos ship as 1×1 images; `cli._assert_video_metadata_backend` fails fast). Chat_id-folder albums: MIXED photo+video in one group (`_send_mixed_album`, photo preflight kept) and grouped `.mkv`/`.gif` originals as a **document album** (`send_album(as_documents=True)` → `force_document`), shipped after the subfolder's media. **Optional burner**: `_client_for(peer)` picks primary vs burner per destination (`_sender`/`_active_client`; serial drain ⇒ single field safe); burner built lazily, unauthorized→log+primary fallback; `None` burner short-circuits to primary (inert). **Oversize guard**: `_upload_document` preflights `st_size > media_prep.max_upload_bytes()` (`OversizeFileError`, no bytes uploaded) and `FilePartsInvalidError`/`OversizeFileError` bail first-hit → quarantine (permanent; fix = upstream split) |
| `fast_upload.py` | FastTelethon parallel multi-conn upload (home DC, shared auth key); always falls back to serial |
| `tg_router.py` | (platform,user)→`Destination(chat_id,topic_id)` env chain; row chat_id overrides; `peer_chat_id` = inverse of `_resolve_peer` (match a peer against the burner chat set) | 
| `media_meta.py` | ffprobe geometry→`DocumentAttributeVideo` + poster thumbnail (via core.ff*) |
| `image_fix.py` | normalize photos Telegram rejects → baseline JPEG (via core.ff*) |
| `delete.py` | `maybe_delete`: re-read status='sent' gate → DeletionGuard |
| `progress.py` | upload heartbeat (via core.heartbeat + core.paths) |
| `instance_lock.py` | session-keyed singleton = thin `core.InstanceLock` subclass |
| `config.py` | env (core.env) + creds + tunables (lenient parse); `BurnerCreds` (optional 2nd account, `parse_route`-normalized chat set, primary-inherited api creds); `upsert_env_vars` (idempotent dotenv writer, the burner CLI's only persistence) |
| CLI: `start`, `status`, `stats`, `check-routes`, `banned-words`, `queue{list,retry,cancel}`, `config`, `burner{login,chats,status}` |

## ops/ops/
`health.py` (reads suite.db RO + core.paths artifacts + the service manager; liveness via core.heartbeat), `logrotate.py` (copytruncate), `update.py` (`ops update`: content-hash `source_fingerprint` over the four package dirs → `<suite>/update.fingerprint`; `graceful_stop_dispatcher` writes `core.paths.dispatcher_stop_flag` + waits on `process.pid_alive`; `run_reinstall` shells out to `uv tool install --force --editable <pkg> --with-editable core`, one step per changed worker package; imports no worker pkg), `cli.py` (`install/uninstall/health/watch/load/unload/restart/update/logrotate/bot`), `bot/` (`ops bot`, stdlib Telegram Bot API control bot: `telegram` client with token redaction, `state` JSON offset/reports/sent ledger, `commands` parser + CLI subprocesses, `catalog` (alias + `/a /r /d /o` passthrough table, refuse/safe/confirm classification, detach and timeout per verb), `actions` (inline Yes/No confirm with 60s in-memory `Pending`, "running" message edited to the result, detached self-affecting ops verbs), `loop` commands + `callback_query` + sets command menu + lock-diff start/end broadcast + 24h delete sweep; reaches other packages only via their CLIs). Service seam is `core.platform.service` (systemd --user on Linux, launchd on macOS); task/agent labels `com.duy.{dispatcher,recorder,archiver,bot,logrotate}` (bot: `JobSpec.keep_children` → `KillMode=process`). Config root seam is `core.platform.paths._config_home`: `ARCHIVER_CONFIG_HOME` env overrides everywhere; else **Linux → `<repo>/.config`** (self-contained inside the checkout, `_codebase_config_home` via `__file__`; `XDG_CONFIG_HOME` deliberately ignored), macOS → `$XDG_CONFIG_HOME` or `~/.config`.

## Seams (cross-process contracts; tests/test_seams.py runner, tests/seams/ package, 303 checks)
1. **DB handoff** — producer writes `pending`, dispatcher claims. One table.
2. **TikTok soft-lock** — recorder writes `paths.tiktok_lock()`; archiver/ops read **liveness-gated** (stale = self-heal). recorder owns write/remove.
3. **content_hash** — all producers via `register_file` → global dedup.
4. **orphaned chat_id folders** — folder name = dest; `parse_route` both sides.
5. **split group_key** — oversize parts album together.
6. **status files** — `paths.*` written by writer, read by ops; core.heartbeat liveness.
7. **editable core** — all venvs import the same core (schema-bump compat).
8. **video-metadata backend** — native album send leans on Telethon+`hachoir` for per-item geometry; missing → 1×1 image videos (startup fail-fast).

## Choke points (one definition each — change here, not at call sites)
`register_file` (enqueue) · `claim_batch` (claim) · `fast_upload` (big upload) ·
`media_prep` (compat) · `core.ffprobe`/`core.ffmpeg` (media subprocess) ·
`core.heartbeat` (status files + `pid_alive`) · `core.paths` (artifact paths) ·
`core.env` (env parse) · `core.InstanceLock` (flock) · `DeletionGuard` (delete).

## Self-healing map
stuck `sending`→pending (startup + 15min watchdog + auth-loss revert) · global
dedup (never re-upload) · delete gate re-reads sent + safebrake · album MediaEmpty
→ per-item recover · FloodWait sleep outside budget · stall watchdog→reconnect ·
circuit breaker (systemic) · **fail-fast SessionUnauthorized** (no spin-loop/no
interactive hang) · **single reconnect authority** (Telethon `auto_reconnect=False`
+ client/fast_upload; `_force_reconnect` on stall AND network error — kills the
dual-authority `'NoneType'.connect` race that hung the drain; it also clears
Telethon's stale keep-alive `_sender._ping`, which otherwise killed every
reconnected link ~60s later) · **TCP keepalive**
(`dispatcher.keepalive`, 20/5/3) resets a half-open MTProto socket in ~35s →
ConnectionError → `_force_reconnect`, instead of an infinite silent hang (dead
VPN/Tailscale exit, sleep/wake; macOS default keepidle is 2h) · **stale
tiktok-lock self-heals** (pid liveness) · lenient env
(typo'd tunable won't crash) · is_stable skip · process-group kill · reconnect on
premature exit · cookie-refresh + per-platform breaker · auto-ban gone accounts ·
failed-queue prune-before-retry (no storm) · **transient failed-row auto-recover**
(`is_transient_failure`-gated, default on; permanent poison stays quarantined) ·
logrotate.

## Invariants
- One row per file (`file_path` UNIQUE) and per post (`(platform,identifier)` UNIQUE).
- Never delete unless status='sent' AND policy AND not safebraked.
- Never upload bytes already sent (content_hash), suppression AFTER delivery.
- Albums homogeneous by media-bucket; photos never re-encoded to video (`PREP_VIDEO_EXTS` gate).
- Required env fails loud; optional env warns+defaults.

## Run / test (from a NEUTRAL cwd — repo root lets ./core shadow the install)
Linux shell; `:` is the PYTHONPATH separator.

No single package's own `uv tool` venv has every dependency
`tests/test_seams.py` needs (it touches archiver's `gallery_dl`, dispatcher's
`telethon`, recorder's `playwright`, etc., in one process), and the system
`python3` has none of the suite's dependencies (not even `tomli_w`). Fixed
2026-09-11: run `python tools/setup_test_venv.py` once to build
`.venv-test` (gitignored) with the union of all five packages' dependencies,
then use its interpreter for the PYTHONPATH command below instead of a bare
`python3`.

```bash
export PYTHONPATH="core:archiver:recorder:dispatcher:ops"
PY=.venv-test/bin/python3   # from tools/setup_test_venv.py; covers every package
"$PY" tests/test_seams.py
"$PY" core/core/_selftest_media_prep.py   # etc.
# ops selftests are module-mode:
PYTHONPATH="ops:core" "$PY" -m ops._selftest_logrotate
"$PY" -m ops._selftest_update
```
Full battery: core{_account_gone,_drain_eta,_fixes,_manual_delete,_media_prep,
_quarantine,_register_media,_safebrake,_scan_order,_termui}, archiver{_ban_quarantine,_routes_dir},
dispatcher{_client_for,_config,_fast_upload,_keepalive},
recorder{_ban_escalation,_capture,_cookie_refresh,_reconnect,_skip_safetynet,_ui,_watch,platforms/_tiktok_browser},
ops/{_logrotate,_update}(-m), tests/test_seams, tests/test_dispatcher_stall_backoff. (26 selftests + seam suite.)

## Gotchas
- **Editable installs import the working tree** → a worker restart loads whatever
  branch is checked out. (all four run under systemd --user once `ops load`ed.)
- No single `uv tool` venv has every package's dependencies; see the Run/test
  known-gap note above.
- ops soft-imports core (try/except + sys.path fallback to repo); deps=[].
- `recorder_pid` default only; a custom STATE_DIR makes ops blind to the pid.
- `hachoir` must be in the **dispatcher** venv (declared dep). If album videos
  arrive as 1×1 images, that's the first thing to check.
- **Platform concurrency is in-process, on purpose.** Separate OS processes per
  platform were rejected: the shared single-owner housekeeping (ingest/dedup/
  prune/backfill/deletions) would have to be de-duplicated across processes,
  multiplying the concurrent-writer surface behind past `suite.db` corruption.
  In-process `gather` + per-platform connection gets ~90% of the benefit safely.
  Any two in-process gallery-dl jobs MUST serialize on `platforms._GDL_LOCK`
  (global `gallery_dl.config`); add a new gallery-dl platform → it uses that lock.
- **Telegram stays single-sender.** The dispatcher is the sole sender by design;
  multiple concurrent sessions on one account is a flood-wait/ban risk on
  Telegram's side. Scale by *account* via the burner seam, never by process.
