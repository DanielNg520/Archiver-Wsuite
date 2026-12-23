"""
archiver.orchestrator
─────────────────────
Template Method that drives an archive cycle. Delegates the variable
steps to Platform strategies.

Skeleton (same for every platform):
  1. Circuit-breaker check (per-platform tripped flag from prior run)
  2. Health check
  3. If unhealthy → attempt_recovery()
  4. For each user:
       a. Reconcile disk → DB (uses identity-resolver + stability check;
          picks up manually-added subfolder content automatically)
       b. Download new media (date-min/dateafter from db.max_sent_upload_date)
       c. (removed) Uploads are handled by the dispatcher — the archiver
          only inserts pending rows during download
       d. Advance last_run_utc and date_floor checkpoints

The CHECKPOINT change vs v1:
  v1 stored only `last_run_utc` and used that as the date filter.
  v2 stores `date_floor = MAX(upload_date WHERE status='sent')` and
  uses THAT as the date filter. This keeps incremental work correct
  under `delete_after_upload=true` and after long gaps between runs.
  last_run_utc is kept as the fallback when there's no completed upload
  yet (first run).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.daily_cycle import (
    IG_DAILY_CYCLE_META_KEY,
    cycle_summary,
    local_day_key,
    mark_user_done,
    plan_daily_users,
    quiet_wait_seconds,
)
from core.daily_report import record_platform_error, record_user_scan
from core.scan_order import due_for_reinjection, auto_priority

from .config import Config
from .lock_reader import tiktok_lock_held
from .platforms import Platform, AuthError, AccountGoneError, HealthStatus
from .reconcile import (
    MEDIA_EXTENSIONS, reconcile_platform_root, reconcile_recordings,
    reconcile_user,
)

from core import (
    ItemStore, DeletePolicy, DedupPolicy, DownloadPolicy, PriorityPolicy,
    DeletionGuard,
    dedup_user, cleanup_sidecars, parse_route, prune_empty_dirs,
    prune_route_dirs,
    recover_oversize_failed,
    validate_overrides as _validate_policies,
)

log = logging.getLogger(__name__)

# Built-in download platforms. A top-level output_dir folder with one of these
# names belongs to that extractor (its identity patterns + extractor archive),
# so it is NEVER auto-adopted as a local platform — even when that platform is
# currently disabled (no config block this run). Auto-adoption is only for
# genuinely foreign folder names.
_BUILTIN_PLATFORM_NAMES = frozenset({"x", "tiktok", "instagram"})
_RESERVED_OUTPUT_DIR_NAMES = _BUILTIN_PLATFORM_NAMES | {"unsorted"}
# How often a waiting TikTok lane rechecks the recorder's lock.
_RECORDER_POLL_S = 30.0


def build_platforms(config: Config) -> list[Platform]:
    """Instantiate every download Platform whose config block is present, plus
    every user-managed local folder — both explicitly registered ones and any
    auto-discovered under output_dir."""
    platforms: list[Platform] = []
    if config.x:
        from .platforms import XPlatform
        platforms.append(XPlatform(config))
    if config.tiktok:
        from .platforms import TikTokPlatform
        platforms.append(TikTokPlatform(config))
    if config.instagram:
        from .platforms import InstagramPlatform
        platforms.append(InstagramPlatform(config))
    # User-managed folders treated as no-download platforms.
    local_names = _local_platform_names(config)
    if local_names:
        from .platforms import LocalPlatform
        for name in local_names:
            platforms.append(LocalPlatform(config, name))
    return platforms


def _local_platform_names(config: Config) -> list[str]:
    """Ordered-unique local-platform names: explicit (`archiver local add`)
    first, then auto-discovered top-level output_dir folders.

    Auto-discovery is the zero-config form of the same idea LocalPlatform
    already applies to its users ("make a folder, it's a user") — here, "make
    a folder, it's a no-download platform." A top-level folder is adopted iff
    it is a real directory that is NOT hidden, NOT a built-in platform name,
    and NOT a chat_id route dir (those belong to the orphaned ingest pass).
    Adopted folders reconcile + upload to the default chat unless a
    TELEGRAM_CHAT_ID_<NAME> override is set, exactly like any platform."""
    explicit: list[str] = []
    seen: set[str] = set()
    for n in config.local_platforms:
        if n not in seen:
            seen.add(n)
            explicit.append(n)

    discovered: list[str] = []
    out = Path(config.output_dir)
    if out.is_dir():
        for d in sorted(out.iterdir()):
            try:
                if not d.is_dir():
                    continue
            except OSError:
                continue
            nm = d.name
            if nm.startswith(".") or nm in seen:
                continue
            # parse_route (not is_chat_id) so a topic-suffixed route folder
            # `<chat_id>.t<topic>` is recognized too — is_chat_id validates a
            # BARE chat_id and would miss the `.t…` suffix, letting the folder
            # be auto-adopted as a local platform and uploaded to the DEFAULT
            # chat instead of the intended forum topic.
            if nm in _RESERVED_OUTPUT_DIR_NAMES or parse_route(nm) is not None:
                continue
            seen.add(nm)
            discovered.append(nm)

    if discovered:
        log.info("auto-discovered %d local platform(s) under output_dir "
                 "(no download, reconcile+upload): %s",
                 len(discovered), ", ".join(discovered))
    return explicit + discovered


def _record_daily_user(
    db: ItemStore,
    platform_name: str,
    username: str,
    res: dict,
) -> None:
    if not hasattr(db, "_immediate"):
        return
    try:
        record_user_scan(
            db,
            platform_name,
            username,
            status=str(res.get("status", "error")),
            reason=str(res.get("reason", "")),
        )
    except Exception as e:
        log.warning("[%s/%s] daily report user record failed: %s",
                    platform_name, username, e)


def _record_daily_platform_error(
    db: ItemStore,
    platform_name: str,
    reason: str,
) -> None:
    if not hasattr(db, "_immediate"):
        return
    try:
        record_platform_error(db, platform_name, reason)
    except Exception as e:
        log.warning("[%s] daily report platform error failed: %s",
                    platform_name, e)


# ── Orchestrator ──────────────────────────────────────────────────────────────

class Archiver:
    """
    Drives a full archive cycle across all configured platforms.
    Stateful in-memory only — persistent state lives in the DB.
    """

    def __init__(self, config: Config, db: ItemStore):
        self.config = config
        self.db     = db
        # Policies share the single PolicyStore on config. Adding another
        # policy in the future is one class + one line here.
        self.delete_policy   = DeletePolicy(config.policy_store)
        self.dedup_policy    = DedupPolicy(config.policy_store)
        self.download_policy = DownloadPolicy(config.policy_store)
        # Scan-order priority: which users lead every cycle + get re-injected.
        self.priority_policy = PriorityPolicy(config.policy_store)
        # The safebrake. Threaded into every disk-deletion path (reconcile
        # re-introduction cleanup, disk-full purge) so a protected scope is
        # never touched, regardless of which path would have deleted it.
        self.deletion_guard  = DeletionGuard(config.policy_store)
        # Per-platform tripped flag for THIS run. Resets each new Archiver.
        self._tripped: set[str] = set()
        # One-shot guard so a missing (unmounted) separate ROUTES_DIR is warned
        # about once per run, not on every route-touching phase. See
        # _routes_dir_ready().
        self._routes_warned: bool = False
        # Accounts retired (banned/deleted) DURING this run, reported at the end.
        self._banned_this_run: list[dict] = []
        # Serializes DROP-FOLDER ingestion (record folder, orphaned chat_id
        # dirs, local/non-fetching platforms) so the loop's fast in-process
        # ingest sweeper and a concurrent heavy run() never media_prep the same
        # file at once. Standalone runs get this private, uncontended lock; the
        # loop injects ONE shared lock into both the heavy run and the sweeper
        # (see cli.cmd_loop). Downloads run OUTSIDE it, so a sweep still fires
        # mid-download.
        self.ingest_lock: threading.Lock = threading.Lock()

    async def run(self,
                  platform_filter: str | None = None,
                  user_filter:     str | None = None,
                  on_user=None,
                  on_platform_done=None,
                  on_quiet=None,
                  shared_tail: bool = True) -> dict[str, dict]:
        """Run a full cycle. Returns per-(platform, user) results.

        on_user(platform_name, username) — optional progress hook called as each
        user's archive begins, so a supervisor (the loop's phase heartbeat) can
        report exactly which platform/user is being scanned right now.
        on_platform_done(platform_name) — optional hook called once a platform
        finishes ALL its users, so the supervisor can drop it from the set of
        concurrently-scanning platforms (a finished platform must stop reading
        as 'still scanning' while slower ones in the same run keep going).

        on_quiet(platform_name, until_epoch) — optional hook called when a
        platform enters a quiet-window pause, with the epoch time the pause
        ends, so the heartbeat can show a quiet lane instead of a stuck scan.

        shared_tail=False (loop lanes) skips the whole-archive steps — unsorted
        sort, non-fetching reconcile, orphaned ingest, hash backfill, pending
        deletions — which the loop's ingest sweeper runs instead (ingest_sweep
        every tick, housekeeping() hourly); the per-lane steps (post-run
        reconcile when reconcile_after_run, banned report) still run."""
        if not self._verify_output_dir():
            return {
                "preflight": {
                    "status": "error",
                    "reason": f"OUTPUT_DIR not writable: {self.config.output_dir}",
                }
            }

        self._warn_unmanaged_root_files()
        # Filesystem normalization FIRST: move output_dir/unsorted/ files into
        # their <platform>/<username>/ home so the fetch/reconcile/ingest phases
        # below see them in place (policy-gated, default off).
        if shared_tail:
            self._maybe_sort_unsorted()
        platforms = build_platforms(self.config)
        all_platforms = platforms
        # Full platform-name set (before any --platform filter) so the orphaned
        # ingest pass knows which top-level dirs are platforms vs chat_id folders.
        known_platform_names = {p.name for p in platforms}
        if platform_filter:
            platforms = [p for p in platforms if p.name == platform_filter]
            if not platforms:
                log.error("No matching platform: %s", platform_filter)
                return {}

        # Validate per-(platform, user) env overrides BEFORE we start
        # work — typos in DELETE_AFTER_UPLOAD_* or TELEGRAM_CHAT_ID_*
        # otherwise silently fall through and the user wonders why.
        self._log_overrides(platforms, all_platforms)

        run_time = datetime.now(timezone.utc)
        results: dict[str, dict] = {}

        # Downloading writes pending rows straight into the shared items
        # table; the dispatcher drains them asynchronously. There is no
        # enqueue handoff and no reconcile bridge — one table, one truth.
        await self._run_platforms(platforms, user_filter, run_time, results,
                                  on_user, on_platform_done, on_quiet=on_quiet)
        # Drop-folder ingestion runs under ingest_lock so a concurrent fast
        # sweeper (loop) can't prep the same file at the same time. Downloads
        # above are already done, so holding it here blocks nothing but a
        # sweep tick (brief, and only at the tail of an infrequent heavy run).
        with self.ingest_lock:
            if self.config.reconcile_after_run:
                # Post-run sweep reconciles+uploads EVERY enabled platform
                # (download-disabled ones included), so they're covered here.
                await self._reconcile_after_run(platforms, user_filter)
            elif shared_tail:
                # No global sweep — but non-fetching platforms (DOWNLOAD_ENABLED=
                # false, or any LocalPlatform) must STILL be reconciled+uploaded
                # (that's their whole point), so do just those. This path also
                # sweeps files dropped directly in the platform folder, not only
                # those under a user subfolder.
                for platform in platforms:
                    if not self._fetches(platform):
                        await self._reconcile_one_platform(platform, user_filter)
            if shared_tail:
                self._maybe_ingest_orphaned(known_platform_names)
        if shared_tail:
            self._maybe_backfill_hashes()
            self._process_pending_deletions()
        # NOTE: failed-queue maintenance (delete missing-file tombstones +
        # auto_retry_failed re-queue) lives in the DISPATCHER's housekeeping
        # (dispatcher.drain), not here — the dispatcher owns the upload queue,
        # so that GC runs on its ~15-min cadence regardless of this loop.
        self._report_banned()
        return results

    async def ingest_sweep(self) -> int:
        """Fast, download-independent DROP-FOLDER ingestion — the record folder
        (recordings), any local/non-fetching platform folders, and (policy-
        gated) orphaned chat_id drop dirs. Enqueues stable files exactly as the
        heavy run() would, but WITHOUT the multi-hour download pass in front of
        it, so a hand-dropped file is queued within one sweep interval instead
        of waiting for the next full cycle.

        Run on a short cadence by the loop's sweeper thread (cli.cmd_loop) on
        its OWN db connection. Holds self.ingest_lock for the whole sweep so it
        never overlaps a concurrent heavy run()'s drop-folder reconcile (the
        lock the loop shares between the two). Returns files enqueued. Never
        raises for an expected problem — the caller keeps ticking.

        NOTE: deliberately does NOT touch fetching platforms' per-user folders;
        those are enqueued at download time and reconciled by the heavy run, so
        sweeping them here every few minutes would be wasted dedup work."""
        if not self._verify_output_dir():
            return 0
        platforms = build_platforms(self.config)
        known_platform_names = {p.name for p in platforms}
        inserted = 0
        with self.ingest_lock:
            recording_reports = await asyncio.to_thread(
                reconcile_recordings, self.db, None, self.deletion_guard,
            )
            for report in recording_reports:
                if report.scanned or report.inserted:
                    log.info("ingest-sweep recordings: %s", report)
                inserted += report.inserted

            for platform in platforms:
                if not self._fetches(platform):
                    ins, _, _ = await self._reconcile_one_platform(platform, None)
                    inserted += ins

            await asyncio.to_thread(
                self._maybe_ingest_orphaned, known_platform_names)

            # Self-healing for oversize-quarantined rows (FilePartsInvalid):
            # split → requeue parts → retire the poison row. Backstop only —
            # ingest + the dispatcher preflight prevent NEW oversize rows —
            # and bounded to one split per sweep so a multi-GB ffmpeg pass
            # can't wedge the sweeper. See core.ingest.recover_oversize_failed.
            try:
                n = await asyncio.to_thread(recover_oversize_failed, self.db)
                if n:
                    log.info("ingest-sweep: recovered %d oversize failed "
                             "row(s)", n)
            except Exception:                    # pragma: no cover — defensive
                log.exception("ingest-sweep: oversize recovery pass failed")

            # Auto-cleaner: drop folders left empty by upload-and-delete over
            # the interval since the last sweep, so the tree doesn't slowly
            # fill with stranded empties between recorder restarts. '#'-prefixed
            # hashtag buckets are spared even when empty (core.prune_empty_dirs).
            try:
                n = await asyncio.to_thread(
                    prune_empty_dirs, self.config.output_dir)
                # Two-root split: route folders under a separate ROUTES_DIR are
                # outside the output_dir walk above. Prune INSIDE each route
                # folder only — an empty `<label>~<chat_id>` folder is a waiting
                # drop-bucket, kept (core.prune_route_dirs). Single-tree layout
                # (routes_dir == output_dir) is already fully covered above.
                if self.config.routes_dir != self.config.output_dir \
                        and self._routes_dir_ready():
                    n += await asyncio.to_thread(
                        prune_route_dirs, self.config.routes_dir)
                if n:
                    log.info("ingest-sweep: pruned %d empty folder(s)", n)
            except Exception:                    # pragma: no cover — defensive
                log.exception("ingest-sweep: empty-folder prune failed")
        return inserted

    def housekeeping(self) -> None:
        """Run whole-archive housekeeping for lanes mode.

        Lanes-mode home of the whole-archive steps run() skips with
        shared_tail=False, called hourly by the loop's ingest-sweeper thread."""
        if not self._verify_output_dir():
            return
        with self.ingest_lock:
            self._maybe_sort_unsorted()
            self._maybe_backfill_hashes()
            self._process_pending_deletions()

    async def run_stories(self, user_filter: str | None = None,
                          on_user=None) -> dict[str, dict]:
        """Fast, stories-only Instagram pass. Stories expire in 24h, so they get
        their OWN tight cadence (the loop's stories-sweeper) instead of riding
        the slow posts/reels crawl where a many-friend run could let them expire.

        IG-only, and a no-op when Instagram isn't configured, its download is
        disabled, or the lane is off (INSTAGRAM_STORIES_INTERVAL<=0). Runs on the
        caller's ItemStore (the sweeper's own connection in the loop). Uses the
        shorter stories inter-user gap but the SAME cautious per-request pacing,
        and the gallery-dl lock still serializes it against the heavy IG pass so
        an account never sees two concurrent request streams. Deliberately does
        NOT advance the posts/reels checkpoints — the two lanes stay independent."""
        ig = self.config.instagram
        if not ig or ig.stories_interval <= 0:
            return {}
        if not self.download_policy.enabled_for("instagram"):
            return {}

        from .platforms import InstagramPlatform
        platform = InstagramPlatform(self.config)
        if not await self._ensure_platform_healthy(platform):
            log.warning("[instagram] stories pass skipped — health check failed")
            return {"instagram": {"status": "skipped", "reason": "unhealthy"}}

        users = platform.users
        deleting = self._deleting_users("instagram")
        if deleting:
            users = tuple(u for u in users if u not in deleting)
        if user_filter:
            users = tuple(u for u in users if u == user_filter)

        results: dict[str, dict] = {}
        for i, username in enumerate(users):
            if i > 0:
                await asyncio.sleep(platform.stories_inter_user_delay())
            if self._left_roster("instagram", username):
                log.info("[instagram/%s] stories skipped — left the roster mid-walk "
                         "(banned, removed or deleting)", username)
                continue
            key = f"instagram/{username} (stories)"
            if on_user is not None:
                try:
                    on_user("instagram", username)
                except Exception:
                    pass   # a status hook must never break the run
            try:
                n = await asyncio.to_thread(
                    platform.download_stories, username, self.db)
                if n:
                    log.info("@%s stories: %d new [instagram]", username, n,
                             extra={"ev": "download"})
                results[key] = {"status": "ok", "downloaded": n}
            except AuthError as e:
                # Auth/checkpoint is systemic — the whole session is blocked, so
                # stop the pass rather than hammer every user. The heavy run owns
                # circuit-tripping and recovery; the lane just backs off.
                log.warning("[instagram] stories auth failure (@%s): %s — "
                            "backing off the lane this pass", username, e)
                results[key] = {"status": "auth-failed", "reason": str(e)}
                break
            except AccountGoneError as e:
                # Let the heavy run be the single authority that retires an
                # account (ban roster + quarantine); the lane only skips it.
                log.info("[instagram] @%s looks gone in the stories pass — the "
                         "heavy run will retire it", username)
                results[key] = {"status": "gone", "reason": str(e)}
            except Exception as e:
                log.error("[instagram] stories error (@%s): %s", username, e,
                          exc_info=True)
                results[key] = {"status": "error", "reason": str(e)}
        return results

    def _maybe_backfill_hashes(self) -> None:
        """Self-healing pass for the dedup guarantee: fill content_hash on any
        row that lacks one (a recorder hash-read failure, or a legacy row), so
        no file stays invisible to sent_twin / re-introduction guards until
        someone remembers to run `archiver backfill` by hand. Resumable and a
        no-op (one indexed SELECT) when every row is already hashed; never
        fatal — a failed backfill just retries next run."""
        from core import backfill_content_hashes

        try:
            rep = backfill_content_hashes(self.db)
        except Exception as e:
            log.warning("auto-backfill: failed (%s) — will retry next run", e)
            return
        if rep.scanned:
            log.info("auto-backfill — %s", rep, extra={"ev": "backfill"})

    def _ban_account(self, platform: str, username: str, reason: str,
                     db: ItemStore | None = None) -> None:
        """Persist a banned/deleted account: drop it from the active user list
        and record it under config.toml's banned roster, then stage it for the
        end-of-run report. Idempotent — re-detecting an already-banned account
        just refreshes the report line.

        `db` is the caller's store (a platform-local connection under concurrent
        runs); defaults to self.db for the sequential/bootstrap callers."""
        db = db if db is not None else self.db
        detected_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        newly = self.config.policy_store.ban_user(
            platform, username, reason=reason, detected_at=detected_at,
        )
        # Quarantine the on-disk folder so folder-scan discovery stops
        # re-adopting the user (move to .deleted/, reversible via `unban`).
        # LOCKED_SKIPPED = a live recorder holds the user; the roster entry
        # stands and the folder is swept on a later run's re-detection.
        from core import quarantine_user, LOCKED_SKIPPED
        moved = quarantine_user(self.config.output_dir, platform, username,
                                db=db)
        self._banned_this_run.append({
            "platform": platform, "username": username,
            "reason": reason, "newly": newly,
            "quarantined": str(moved) if isinstance(moved, Path) else
                           ("deferred (live recording)" if moved is LOCKED_SKIPPED
                            else "no folder"),
        })
        if newly:
            log.warning("@%s [%s] appears banned/deleted — removed from active "
                        "users: %s", username, platform, reason,
                        extra={"ev": "banned"})
        else:
            log.warning("@%s [%s] banned/deleted (already listed): %s",
                        username, platform, reason, extra={"ev": "banned"})

    def _report_banned(self) -> None:
        """End-of-run summary of accounts retired this run. Logged at WARNING so
        it stands out in the run output and the loop log."""
        if not self._banned_this_run:
            return
        n = len(self._banned_this_run)
        log.warning("%d account%s retired this run — their queued uploads still "
                    "deliver; manage with `archiver banned`", n,
                    "" if n == 1 else "s", extra={"ev": "banned"})
        for b in self._banned_this_run:
            log.warning("  @%s [%s] — folder: %s", b["username"], b["platform"],
                        b.get("quarantined", "?"), extra={"ev": "banned"})

    def _fetches(self, platform: Platform) -> bool:
        """Does this platform download new media this run? False for a
        LocalPlatform (fetches=False) or a built-in platform turned off via
        DOWNLOAD_ENABLED=false. Non-fetching platforms skip the auth/health +
        download steps and are handled by the reconcile-and-upload-only path."""
        return platform.fetches and self.download_policy.enabled_for(platform.name)

    def _maybe_sort_unsorted(self) -> None:
        """When the sort_unsorted policy is on, sweep output_dir/unsorted/ and
        move username_timestamp-named files into <platform>/<username>/ — the
        automated form of `archiver sort`. Default off; toggle via
        `archiver auto-sort`. Pure filesystem move, no DB writes."""
        from core import SortPolicy, sort_unsorted

        policy = SortPolicy(self.config.policy_store)
        if not policy.enabled():
            return
        rep = sort_unsorted(self.config.output_dir,
                            platform=policy.target_platform())
        if rep.moved or rep.skipped_no_username or rep.skipped_collision \
                or rep.errors:
            log.info("auto-sort — %s", rep, extra={"ev": "sort"})

    def _process_pending_deletions(self) -> None:
        """Manual-delete sweeper (core.manual_delete): trash fully-uploaded
        roster users to the trash, GC their rows after the retention
        window. Never fatal — a failed sweep just retries next run."""
        from core import process_pending_deletions

        try:
            rep = process_pending_deletions(
                self.db, self.config.policy_store, self.config.output_dir)
        except Exception as e:
            log.warning("manual-delete sweep failed (%s) — will retry next "
                        "run", e)
            return
        if rep:
            log.info("manual-delete — %s", rep, extra={"ev": "delete"})

    def _deleting_users(self, platform_name: str) -> frozenset[str]:
        """Users mid-deletion for one platform. Their folder still exists
        until the sweeper trashes it, so folder-scan discovery would silently
        re-adopt them — every user-list consumer filters through this."""
        return frozenset(self.config.policy_store.list_deleting(platform_name))

    def _left_roster(self, platform_name: str, username: str) -> bool:
        """True when `username` should no longer be scanned: banned, marked
        deleting, or (built-in platforms, whose roster is config.toml) no
        longer in `users`. Reloads, so other processes' edits count."""
        store = self.config.policy_store
        try:
            store.reload()
        except RuntimeError as e:   # malformed hand edit: keep last good copy
            log.debug("[%s] config.toml reload failed (%s)", platform_name, e)
        return (username in store.list_banned(platform_name)
                or username in store.list_deleting(platform_name)
                or (platform_name in _BUILTIN_PLATFORM_NAMES
                    and username not in store.list_users(platform_name)))

    def _routes_dir_ready(self) -> bool:
        """Whether a *separate* ROUTES_DIR is actually present this cycle.

        In the two-root split, ROUTES_DIR can point at another volume — e.g. a
        removable drive. When that drive is unmounted its top-level folder is
        simply absent, and walking it would silently ingest and prune nothing,
        making an unmounted drive look identical to 'no route folders'. Rather
        than fail quietly, log ONE clear warning per run and let callers skip
        route work. A single-tree layout (routes_dir unset or == output_dir) is
        always ready — its scans target output_dir, which always exists."""
        rd = self.config.routes_dir
        if not rd or rd == self.config.output_dir:
            return True
        if Path(rd).is_dir():
            return True
        if not self._routes_warned:
            log.warning(
                "routes drive not mounted — ROUTES_DIR %s is absent; skipping "
                "chat_id route ingest + empty-folder prune this cycle "
                "(remount it, e.g. `udisksctl mount -b <device>`)", rd)
            self._routes_warned = True
        return False

    def _maybe_ingest_orphaned(self, known_platform_names: set[str]) -> None:
        """When the auto_ingest_orphaned policy is on, scan output_dir's
        chat_id-named folders and enqueue loose files — the automated form of
        `archiver ingest`. On by default; toggle via `archiver auto-ingest`."""
        from core import AutoIngestPolicy, ingest_chat_id_dirs
        from .reconcile import reconcile_pseudo_platform

        if not AutoIngestPolicy(self.config.policy_store).enabled():
            return

        # A separate ROUTES_DIR that is currently unmounted must not be walked:
        # it would enqueue nothing AND, worse, could let reconcile see route
        # files as 'gone'. Skip with a clear warning until the drive returns.
        if not self._routes_dir_ready():
            return

        def _pseudo(name: str, scan_dir) -> None:
            rep = reconcile_pseudo_platform(
                name, scan_dir, self.db, guard=self.deletion_guard)
            if rep.inserted or rep.deleted_dupes or rep.prep_failed:
                log.info("  pseudo-platform %s", rep, extra={"ev": "ingest"})

        reports = ingest_chat_id_dirs(
            self.db, self.config.routes_dir,   # chat_id folders may live on
                                               # a different volume (ROUTES_DIR)
            known_platforms=known_platform_names,
            # Built-in platform folders stay reserved even when that platform is
            # disabled this run, so a disabled-platform folder is never adopted
            # as a pseudo-platform (mirrors _local_platform_names' guard).
            reserved_names=_RESERVED_OUTPUT_DIR_NAMES,
            guard=self.deletion_guard,
            pseudo_ingest=_pseudo,
        )
        total = sum(r.inserted for r in reports)
        if total:
            log.info("auto-ingest — enqueued %d loose file(s) from chat_id "
                     "folders", total, extra={"ev": "ingest"})
        for r in reports:
            if not r.skipped_dir and not r.pseudo_dir and (r.inserted or r.deduped):
                log.info("  %s", r)

    async def _run_platforms(
        self,
        platforms: list[Platform],
        user_filter: str | None,
        run_time: datetime,
        results: dict[str, dict],
        on_user=None,
        on_platform_done=None,
        on_quiet=None,
    ) -> None:
        """Fan the fetching platforms out CONCURRENTLY — each on its own DB
        connection and its own pace — so a slow platform (Instagram's long
        inter-request sleeps) no longer blocks the others behind it. Non-
        fetching platforms are skipped here and picked up by run()'s sequential
        reconcile/upload tail, exactly as before.

        Concurrency is bounded by ARCHIVER_MAX_CONCURRENT_PLATFORMS: 0/unset =
        all fetching platforms at once; 1 = fully sequential (the pre-concurrency
        behavior, a one-line rollback switch).

        Shared in-memory state (results / self._tripped / self._banned_this_run)
        is mutated ONLY on the event-loop thread — between awaits, never inside a
        to_thread — so it needs no lock. Keep it that way: the heavy DB work is
        the part that runs off-thread, and it uses each platform's OWN store."""
        fetching = [p for p in platforms if self._fetches(p)]
        for p in platforms:
            # Not fetching → skip fetch AND the auth/cookies health-check
            # entirely. The folder is still reconciled + uploaded (in run()),
            # just never downloaded — hand-managed backups / local folders.
            if p not in fetching:
                log.info("[%s] download disabled — reconcile/upload only", p.name)
        if not fetching:
            return

        limit = self.config.max_concurrent_platforms or len(fetching)
        sem = asyncio.Semaphore(max(1, limit))

        outcomes = await asyncio.gather(*(
            self._run_one_platform(p, user_filter, run_time, results, on_user,
                                   sem, on_platform_done, on_quiet=on_quiet)
            for p in fetching
        ), return_exceptions=True)
        # A platform loop should catch its own errors below; this is the
        # backstop so one platform's unexpected crash never sinks the others.
        for p, outcome in zip(fetching, outcomes):
            if isinstance(outcome, BaseException):
                log.error("[%s] platform loop crashed: %s", p.name, outcome,
                          exc_info=outcome)
                _record_daily_platform_error(
                    getattr(self, "db", None), p.name, str(outcome))

    def _priority_users(self, platform: str, roster, db) -> set[str]:
        """The priority set for this platform's `roster` — computed PER PLATFORM,
        so the caps below apply independently to each. Two SEPARATE sources with
        SEPARATE caps so they never compete for slots: manual PriorityPolicy
        marks (up to priority_manual_cap) plus, if enabled, smart auto-detected
        regular posters (up to auto_priority_cap). The auto ranking is recomputed
        only every `auto_priority_refresh_days` (cached in the DB), so auto
        membership is stable between refreshes and a user who goes quiet drops off
        at the next one; manual marks never expire."""
        cfg = self.config
        roster_set = set(roster)

        manual = sorted(u for u in roster_set
                        if self.priority_policy.is_priority(platform, u))
        m_cap = max(0, getattr(cfg, "priority_manual_cap", 10))
        if m_cap:
            manual = manual[:m_cap]           # deterministic truncation
        manual_set = set(manual)

        a_cap = max(0, getattr(cfg, "auto_priority_cap", 10))
        if not getattr(cfg, "auto_priority", False) or a_cap <= 0:
            return manual_set

        ranked = self._auto_regulars_cached(platform, db)   # ordered, most-active
        auto: list[str] = []
        for u in ranked:
            if u in roster_set and u not in manual_set:
                auto.append(u)
                if len(auto) >= a_cap:
                    break
        return manual_set | set(auto)

    def _auto_regulars_cached(self, platform: str, db) -> tuple[str, ...]:
        """Ranked regular posters for `platform`, recomputed at most once every
        `auto_priority_refresh_days` and cached in the metadata table as JSON
        {computed_at, users}. Returns the cached ranking between refreshes."""
        cfg = self.config
        key = f"auto_priority:{platform}"
        now = datetime.now(timezone.utc)
        refresh_s = max(1.0, cfg.auto_priority_refresh_days) * 86400.0

        raw = db.meta_get(key)
        if raw:
            try:
                cached = json.loads(raw)
                computed = datetime.fromisoformat(
                    cached["computed_at"].replace("Z", "+00:00"))
                if (now - computed).total_seconds() < refresh_s:
                    return tuple(cached.get("users", []))
            except (ValueError, KeyError, TypeError):
                pass   # malformed cache → recompute

        window = max(1.0, cfg.auto_priority_window_days)
        since = (now - timedelta(days=window)).strftime("%Y%m%d")
        counts = db.active_days_since(platform, since)
        # Store at most `auto_priority_cap` regulars — never need more (that's
        # the ceiling on how many auto users can be promoted).
        ranked = auto_priority(counts,
                               min_active_days=cfg.auto_priority_min_days,
                               limit=max(1, getattr(cfg, "auto_priority_cap", 10)))
        db.meta_set(key, json.dumps({
            "computed_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "users": list(ranked),
        }))
        log.info("[%s] auto-priority refreshed: %d regular poster(s) — %s",
                 platform, len(ranked), ", ".join(ranked) or "(none)")
        return ranked

    async def _run_one_platform(
        self,
        platform: Platform,
        user_filter: str | None,
        run_time: datetime,
        results: dict[str, dict],
        on_user,
        sem: "asyncio.Semaphore",
        on_platform_done=None,
        on_quiet=None,
    ) -> None:
        """One platform's health-check + per-user loop, on a PRIVATE DB
        connection so concurrent platforms never share a sqlite connection.
        WAL + busy_timeout + the store's BEGIN IMMEDIATE retry make the separate
        connections safe against each other (same pattern the loop's ingest
        sweeper already uses). Runs under `sem` to cap concurrency."""
        async with sem:
            db = ItemStore.open(self.config.db_path)
            try:
                if not await self._ensure_platform_healthy(platform):
                    self._tripped.add(platform.name)
                    log.error("Skipping platform %s — health check failed",
                              platform.name)
                    _record_daily_platform_error(
                        db, platform.name, "health check failed",
                    )
                    return

                users = platform.users
                deleting = self._deleting_users(platform.name)
                if deleting:
                    users = tuple(u for u in users if u not in deleting)
                if user_filter:
                    users = tuple(u for u in users if u == user_filter)
                    if not users:
                        log.warning("User %s not configured for %s",
                                    user_filter, platform.name)
                        return

                ig_daily_today: str | None = None
                prio_set: set[str] = set()
                ig_cfg = getattr(self.config, "instagram", None)
                if (
                    platform.name == "instagram"
                    and not user_filter
                    and ig_cfg is not None
                    and getattr(ig_cfg, "daily_max", 0) > 0
                ):
                    ig_daily_today = local_day_key()
                    raw_cycle = db.meta_get(IG_DAILY_CYCLE_META_KEY)
                    due_today, updated_cycle = plan_daily_users(
                        users,
                        raw_cycle,
                        today=ig_daily_today,
                        min_daily=getattr(ig_cfg, "daily_min", 2),
                        max_daily=getattr(ig_cfg, "daily_max", 3),
                    )
                    if updated_cycle != raw_cycle:
                        db.meta_set(IG_DAILY_CYCLE_META_KEY, updated_cycle)
                    if not due_today:
                        log.info(
                            "[instagram] daily quota complete (%s) — skipping download pass",
                            cycle_summary(updated_cycle, len(users)),
                        )
                        return
                    log.info(
                        "[instagram] daily selection (%s): %s",
                        cycle_summary(updated_cycle, len(users)),
                        ", ".join(f"@{u}" for u in due_today),
                    )
                    ordered = due_today
                else:
                    # Staleness-first walk order: whoever was scanned longest ago
                    # (or never) goes first, so a cycle — or a restart mid-cycle —
                    # naturally favors the users a previous cycle didn't reach,
                    # instead of always re-scanning the alphabetical head and
                    # starving the tail. Bounded jitter also breaks the fixed-sweep
                    # bot tell. A single-user filtered run has nothing to order.
                    if not user_filter and len(users) > 1:
                        ordered = db.scan_order(
                            platform.name, users,
                            jitter_seconds=self.config.scan_jitter_s)
                    else:
                        ordered = tuple(users)

                    # PRIORITY users: lead the walk AND get re-injected partway
                    # through a long roster pass so regular posters stay fresh.
                    # Manual PriorityPolicy marks (always kept) plus, opt-in, smart
                    # auto-detected regular posters filling the remaining slots up to
                    # priority_cap. A filtered run ignores priority (it's one user).
                    # `rest` keeps the staleness order for everyone else.
                    if not user_filter:
                        prio_set = self._priority_users(platform.name, ordered, db)
                        if prio_set:
                            log.debug("[%s] priority users: %s", platform.name,
                                      ", ".join(sorted(prio_set)))
                rest = [u for u in ordered if u not in prio_set]

                # Single scan of one user: the inter-user gap (skipped only
                # before the very first scan of the whole walk), circuit check,
                # status hook, and the archive call — shared by the priority
                # passes and the main walk so re-injected scans are paced and
                # reported identically. The gap is also skipped when the
                # previous scan made no real fetch (retired as banned, ended
                # not-found, or skipped by a tripped circuit). A configured
                # quiet-window pause also happens here, before each user;
                # in a supervised loop lane, a TikTok walk waits for an active
                # recorder lock to clear before downloading.
                walked = [0]
                skip_gap = [False]

                async def _scan(username: str) -> None:
                    if self._left_roster(platform.name, username):
                        log.info("[%s/%s] skipped — left the roster mid-walk "
                                 "(banned, removed or deleting)",
                                 platform.name, username)
                        return
                    slept = False
                    wait = quiet_wait_seconds(
                        getattr(platform, "quiet_hours", None),
                        salt=platform.name,
                    )
                    if wait > 0:
                        log.info(
                            "[%s] quiet window — pausing %.0f min before @%s",
                            platform.name, wait / 60, username,
                        )
                        if on_quiet is not None:
                            try:
                                on_quiet(platform.name, time.time() + wait)
                            except Exception:
                                pass   # a status hook must never break the run
                        await asyncio.sleep(wait)
                        slept = True
                    elif walked[0] > 0:
                        if skip_gap[0]:
                            log.debug(
                                "[%s] inter-user pacing skipped before @%s — "
                                "previous scan made no fetch",
                                platform.name, username,
                            )
                        else:
                            gap = platform.inter_user_delay()
                            log.debug("[%s] inter-user pacing: sleeping %.0fs "
                                      "before @%s", platform.name, gap, username)
                            await asyncio.sleep(gap)
                            slept = True
                    waited = False
                    while (platform.name == "tiktok" and on_quiet is not None
                           and tiktok_lock_held()):
                        if not waited:
                            log.info("[%s] recorder is live — waiting before "
                                     "@%s", platform.name, username)
                            waited = True
                        pause = max(
                            _RECORDER_POLL_S,
                            quiet_wait_seconds(
                                getattr(platform, "quiet_hours", None),
                                salt=platform.name,
                            ),
                        )
                        # The extra poll keeps the shown pause from lapsing
                        # between rounds.
                        try:
                            on_quiet(platform.name,
                                     time.time() + pause + _RECORDER_POLL_S)
                        except Exception:
                            pass   # a status hook must never break the run
                        await asyncio.sleep(pause)
                        slept = True
                    if waited:
                        log.info("[%s] recorder idle — resuming with @%s",
                                 platform.name, username)
                    walked[0] += 1
                    skip_gap[0] = False
                    if slept and self._left_roster(platform.name, username):
                        log.info("[%s/%s] skipped — left the roster mid-walk "
                                 "(banned, removed or deleting)",
                                 platform.name, username)
                        skip_gap[0] = True
                        return
                    if platform.name in self._tripped:
                        log.warning("[%s/%s] skipped — circuit tripped this run",
                                    platform.name, username)
                        results[f"{platform.name}/{username}"] = {
                            "status": "skipped", "reason": "circuit-tripped",
                        }
                        _record_daily_user(
                            db, platform.name, username,
                            results[f"{platform.name}/{username}"],
                        )
                        skip_gap[0] = True
                        return
                    key = f"{platform.name}/{username}"
                    if on_user is not None:
                        try:
                            on_user(platform.name, username)
                        except Exception:
                            pass   # a status hook must never break the run
                    try:
                        results[key] = await self._archive_user(
                            platform, username, run_time, db,
                        )
                        if (
                            ig_daily_today is not None
                            and results[key].get("status") in ("ok", "banned", "partial")
                        ):
                            raw_now = db.meta_get(IG_DAILY_CYCLE_META_KEY)
                            next_cycle = mark_user_done(
                                raw_now, username, today=ig_daily_today,
                            )
                            if next_cycle != raw_now:
                                db.meta_set(IG_DAILY_CYCLE_META_KEY, next_cycle)
                        _record_daily_user(
                            db, platform.name, username, results[key],
                        )
                    except Exception as e:
                        log.error("[%s] uncaught error: %s",
                                  key, e, exc_info=True)
                        results[key] = {"status": "error", "reason": str(e)}
                        _record_daily_user(
                            db, platform.name, username, results[key],
                        )
                    status = results[key].get("status")
                    skip_gap[0] = status == "banned" or (
                        status in ("ok", "partial")
                        and getattr(platform, "last_not_found", False)
                    )

                def _priority_pass() -> list[str]:
                    # Fresh random order every pass — no fixed priority sweep.
                    p = list(prio_set)
                    random.shuffle(p)
                    return p

                # Lead with a priority pass, then walk the rest, re-injecting a
                # priority pass whenever the min-of 'fit interval' fires.
                for pu in _priority_pass():
                    await _scan(pu)
                last_prio = time.monotonic()
                since_prio = 0
                for username in rest:
                    await _scan(username)
                    since_prio += 1
                    if prio_set and due_for_reinjection(
                            since_prio, time.monotonic() - last_prio,
                            every_n_users=self.config.priority_reinject_users,
                            every_seconds=self.config.priority_reinject_seconds):
                        log.debug("[%s] re-injecting %d priority user(s) "
                                  "(after %d users / %.0fs)", platform.name,
                                  len(prio_set), since_prio,
                                  time.monotonic() - last_prio)
                        for pu in _priority_pass():
                            await _scan(pu)
                        last_prio = time.monotonic()
                        since_prio = 0
            finally:
                db.close()
                # This platform is done (all users, or an early health-check
                # bailout) — tell the supervisor to drop it from the live
                # concurrent-scan set. A status hook must never break the run.
                if on_platform_done is not None:
                    try:
                        on_platform_done(platform.name)
                    except Exception:
                        pass

    def _log_overrides(self, platforms: list[Platform],
                       all_platforms: list[Platform]) -> None:
        """Validate policies against all_platforms; log resolution for platforms."""
        known_users = {p.name: p.users for p in all_platforms}

        # Typo validation first — these go to WARN unconditionally.
        for w in _validate_policies(self.config.policy_store, known_users):
            log.warning(w)

        # Resolution summary — only INFO when something non-default.
        any_delete = False
        any_dedup  = False
        for p in platforms:
            for u in p.users:
                if self.delete_policy.should_delete(p.name, u):
                    any_delete = True
                    log.info("delete-after-upload: [%s] @%s → %s",
                             p.name, u, self.delete_policy.explain(p.name, u))
                if self.dedup_policy.should_dedup(p.name, u):
                    any_dedup = True
                    log.info("dedup-after-download: [%s] @%s → %s",
                             p.name, u, self.dedup_policy.explain(p.name, u))
        if not any_delete:
            log.info("delete-after-upload: OFF for all users this run")
        if not any_dedup:
            log.info("dedup-after-download: OFF for all users this run")

    async def _reconcile_after_run(
        self,
        platforms: list[Platform],
        user_filter: str | None,
    ) -> None:
        """Optional final disk sweep: dedup user folders, then queue any
        stable media files missing from the shared DB."""
        log.info("reconciling files against the queue", extra={"ev": "reconcile"})
        total_inserted = 0
        total_deleted = 0
        total_bytes_freed = 0

        for platform in platforms:
            ins, dele, freed = await self._reconcile_one_platform(
                platform, user_filter)
            total_inserted += ins
            total_deleted += dele
            total_bytes_freed += freed

        if not user_filter:
            recording_reports = await asyncio.to_thread(
                reconcile_recordings, self.db, None, self.deletion_guard,
            )
            for report in recording_reports:
                if report.scanned or report.inserted:
                    log.info("post-run reconcile recordings: %s", report)
                total_inserted += report.inserted

        log.info(
            "post-run reconcile: queued %d file(s), dedup deleted %d file(s) "
            "(%.1f MB)",
            total_inserted,
            total_deleted,
            total_bytes_freed / (1024 * 1024),
        )

    async def _reconcile_one_platform(
        self,
        platform: Platform,
        user_filter: str | None,
    ) -> tuple[int, int, int]:
        """Walk one platform's folder and queue everything missing from the DB:
        loose root files, then each user (configured ∪ disk-discovered) with a
        content-dedup pass. Returns (inserted, deleted, bytes_freed). This is
        the 'always upload everything' half — used both by the post-run sweep
        and, for download-disabled platforms, unconditionally each run."""
        inserted = deleted = bytes_freed = 0

        if not user_filter:
            root_report = await asyncio.to_thread(
                reconcile_platform_root,
                platform, self.db, self.config.output_dir,
                self.deletion_guard,
            )
            if root_report.scanned or root_report.inserted:
                log.info("reconcile: %s", root_report)
            inserted += root_report.inserted

        for username in self._reconcile_users_for_platform(platform, user_filter):
            user_dir = Path(self.config.output_dir) / platform.name / username
            dedup_report = await asyncio.to_thread(
                dedup_user, platform.name, username, user_dir, self.db,
                dry_run=False,
            )
            if dedup_report.confirmed_groups:
                log.info("dedup: %s", dedup_report)
            deleted += dedup_report.deleted
            bytes_freed += dedup_report.bytes_freed

            report = await asyncio.to_thread(
                reconcile_user, platform, username, self.db,
                self.config.output_dir, True, self.deletion_guard,
            )
            if report.inserted or report.seeded_archive:
                log.info("reconcile: %s", report)
            inserted += report.inserted

        return inserted, deleted, bytes_freed

    def _reconcile_users_for_platform(
        self,
        platform: Platform,
        user_filter: str | None,
    ) -> tuple[str, ...]:
        if user_filter:
            return (user_filter.lstrip("@"),)

        platform_dir = Path(self.config.output_dir) / platform.name
        # Dot-dirs are never users: `.deleted/` is the ban quarantine bucket
        # (core.quarantine) and would otherwise be reconciled as a phantom.
        disk_users = {
            p.name
            for p in platform_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        } if platform_dir.exists() else set()

        # Mid-deletion users still have a folder until the sweeper trashes it;
        # re-adopting them here would undo `archiver delete` every cycle.
        users = (set(platform.users) | disk_users) \
            - self._deleting_users(platform.name)
        return tuple(sorted(users))

    # ── Per-user cycle ───────────────────────────────────────────────────────

    async def _download_with_recovery(
        self, platform: Platform, username: str, db: ItemStore,
    ) -> dict:
        """Run platform.download with the original auth-failure and
        disk-full recovery behavior. Returns {'count': int} on success or
        {'_error': <result dict>} when the caller should early-return.
        Extracted verbatim from the old inline 4b block so the lockfile
        branch above can bypass it cleanly. A gone account on any attempt
        is retired.

        `db` is the caller's store: the shared self.db for a sequential run, or
        a platform-local connection when platforms run concurrently. Every DB
        access below goes through it — never self.db — so two platform loops
        never touch one connection at once."""
        try:
            try:
                count = await asyncio.to_thread(platform.download, username, db)
                return {"count": count}
            except AuthError as e:
                handled = await self._handle_auth_failure(platform, str(e), db)
                if handled:
                    try:
                        count = await asyncio.to_thread(
                            platform.download, username, db,
                        )
                        return {"count": count}
                    except AuthError as e2:
                        log.error("  Auth still failing after recovery: %s", e2)
                        await self._handle_auth_failure(platform, str(e2), db,
                                                        attempt_recovery=False)
                        self._tripped.add(platform.name)
                        return {"_error": {"status": "auth-failed", "reason": str(e2)}}
                return {"_error": {"status": "auth-failed", "reason": str(e)}}
            except OSError as e:
                if getattr(e, "errno", None) == 28:  # ENOSPC
                    log.warning("  Disk full — purging already-sent files")
                    self._purge_sent_files(platform.name, username, db)
                    try:
                        count = await asyncio.to_thread(
                            platform.download, username, db,
                        )
                        return {"count": count}
                    except AccountGoneError:
                        raise
                    except Exception as e2:
                        log.error("  Retry after disk-full failed: %s", e2)
                        return {"_error": {"status": "error",
                                           "reason": "disk-full-unresolved"}}
                raise
        except AccountGoneError as e:
            # The account is gone (banned/suspended/deleted) — not our auth.
            # Retire it: move to the banned list, drop from active users, and
            # record it for the end-of-run report. Already-queued rows for this
            # user are untouched; the dispatcher still delivers them.
            self._ban_account(platform.name, username, str(e), db)
            return {"_error": {"status": "banned", "reason": str(e)}}

    async def _archive_user(
        self,
        platform: Platform,
        username: str,
        run_time: datetime,
        db: ItemStore,
    ) -> dict:
        log.debug("━━━ [%s] @%s ━━━", platform.name, username)

        # 4a. Reconcile disk → DB (Reconcile v2: stability + identity)
        report = await asyncio.to_thread(
            reconcile_user, platform, username, db,
            self.config.output_dir, True, self.deletion_guard,
        )
        if report.inserted:
            log.info("@%s reconciled %d file(s) [%s]", username,
                     report.inserted, platform.name, extra={"ev": "ingest"})

        # 4b. Download
        download_ran = False
        incomplete_reason = ""
        if platform.name == "tiktok" and tiktok_lock_held():
            log.debug("[tiktok] @%s lockfile present (recorder active) — "
                      "skipping download; pending uploads still processed",
                      username)
            new_count = 0
            incomplete_reason = "recorder live, download skipped"
        else:
            dl = await self._download_with_recovery(platform, username, db)
            if dl.get("_error"):
                return dl["_error"]
            download_ran = True
            incomplete_reason = getattr(platform, "last_incomplete", "") or ""
            new_count = dl["count"]
            if new_count:
                log.info("@%s downloaded %d new [%s]", username, new_count,
                         platform.name, extra={"ev": "download"})

        # 4c. (removed) No enqueue handoff: the download above already
        # inserted pending rows into the shared items table, which the
        # dispatcher drains on its own schedule.

        # 4d. Advance checkpoints when a download ran; close full-history
        # and walk state only when the walk completed.
        if download_ran:
            db.set_last_run(platform.name, username, run_time)
            new_floor = db.max_sent_upload_date(platform.name, username)
            db.set_date_floor(platform.name, username, new_floor)
            if not incomplete_reason:
                # Walk completed — close full-history gate and open walk.
                db.mark_full_history_done(platform.name, username)
                from .platforms import close_walk
                close_walk(db, platform.name, username)
            else:
                log.warning(
                    "@%s [%s] download incomplete (%s) — next scan resumes "
                    "from the same cutoff",
                    username, platform.name, incomplete_reason,
                )
            db.reset_circuit(platform.name)
            log.debug("✓ checkpoint → last_run=%s floor=%s",
                      run_time.strftime("%Y-%m-%d %H:%M UTC"), new_floor or "-")

        s = db.stats(platform.name, username)
        log.debug("stats: total=%d sent=%d pending=%d failed=%d (%.1f MB)",
                  s["total"], s["sent"], s["pending"], s["failed"], s["total_mb"])

        # 4e. Optional dedup pass — policy opt-in. dedup_user only removes
        # files already status='sent' (confirmed delivered), so in-flight
        # or pending files are never deleted out from under the dispatcher.
        if self.dedup_policy.should_dedup(platform.name, username):
            user_dir = Path(self.config.output_dir) / platform.name / username
            dedup_report = await asyncio.to_thread(
                dedup_user,
                platform.name, username, user_dir, db,
                dry_run=False,
            )
            if dedup_report.confirmed_groups:
                log.info("  Dedup: %s", dedup_report)

        result = {
            "status":     "partial" if incomplete_reason else "ok",
            "downloaded": new_count,
            "pending":    s["pending"],
            "sent":       s["sent"],
            "failed":     s["failed"],
        }
        if incomplete_reason:
            result["reason"] = incomplete_reason
        return result

    async def _ensure_platform_healthy(self, platform: Platform) -> bool:
        # Proactive, age-based cookie refresh from the browser BEFORE the file
        # health-check. The health-check only proves cookie names are present,
        # not that the session is live, so a server-side-invalidated session
        # (IG, 2026-07-22) would otherwise pass and silently harvest zero.
        await asyncio.to_thread(platform.maybe_refresh_stale_cookies)

        status: HealthStatus = platform.health_check()
        if status.healthy:
            return True

        log.warning("[%s] unhealthy: %s", platform.name, status.reason)
        log.info("[%s] attempting recovery…", platform.name)

        if not await asyncio.to_thread(platform.attempt_recovery):
            log.error("[%s] recovery failed — manual intervention required",
                      platform.name)
            return False

        status = platform.health_check()
        if not status.healthy:
            log.error("[%s] still unhealthy after recovery: %s",
                      platform.name, status.reason)
            return False

        log.info("[%s] recovered ✓", platform.name)
        return True

    async def _handle_auth_failure(self, platform: Platform, error_msg: str,
                                   db: ItemStore | None = None,
                                   attempt_recovery: bool = True) -> bool:
        db = db if db is not None else self.db
        fails = db.bump_circuit_fail(platform.name, error_msg)
        log.warning("[%s] auth failure #%d", platform.name, fails)

        if fails >= self.config.auth_failure_threshold:
            until = datetime.now(timezone.utc) + timedelta(hours=6)
            db.trip_circuit(platform.name, until)
            self._tripped.add(platform.name)
            log.error(
                "[%s] CIRCUIT TRIPPED after %d consecutive auth failures. "
                "Skipping for this run.", platform.name, fails,
            )
            return False

        if not attempt_recovery:
            return False

        return await asyncio.to_thread(platform.attempt_recovery)

    # ── Pre-flight + disk pressure ────────────────────────────────────────────

    def _warn_unmanaged_root_files(self) -> None:
        """A media file sitting DIRECTLY in output_dir — not inside a platform,
        local-platform, or chat_id folder — has no routing and is ingested by
        nobody (folders become platforms; bare files can't). Surface it so it
        isn't silently lost. The fix is to move it into a subfolder. One
        aggregated line per run, not per file."""
        out = Path(self.config.output_dir)
        if not out.is_dir():
            return
        try:
            loose = sorted(
                p.name for p in out.iterdir()
                if p.is_file() and p.suffix.lower() in MEDIA_EXTENSIONS
            )
        except OSError:
            return
        if loose:
            shown = ", ".join(loose[:10]) + (" …" if len(loose) > 10 else "")
            log.warning(
                "%d media file(s) sit loose in output_dir root and are "
                "unmanaged (not under a platform or chat_id folder): %s — move "
                "each into a <platform>/<user>/ or <chat_id>/ subfolder to "
                "archive it", len(loose), shown,
            )

    def _verify_output_dir(self) -> bool:
        out = Path(self.config.output_dir)
        try:
            out.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.error("OUTPUT_DIR cannot be created: %s (%s)", out, e)
            if "Volumes" in str(out):
                log.error("  → Is the external drive mounted? "
                          "Check: ls /Volumes/")
            return False

        try:
            # lanes probe concurrently, so the name must be unique
            with tempfile.TemporaryFile(dir=out) as f:
                f.write(b"ok")
        except OSError as e:
            log.error("OUTPUT_DIR exists but is not writable: %s (%s)",
                      out, e)
            return False

        return True

    def _purge_sent_files(self, platform: str, username: str,
                          db: ItemStore | None = None) -> int:
        """Force-delete files with status='sent' (disk-full path).
        Bypasses DeletePolicy intentionally — the rows are already sent — but
        STILL honors the safebrake: a protected scope keeps its files even when
        the disk is full (the guard skips and logs)."""
        db = db if db is not None else self.db
        freed = 0
        for fp in db.sent_file_paths(platform, username):
            path = Path(fp)
            try:
                size = path.stat().st_size if path.exists() else 0
            except OSError:
                size = 0
            if self.deletion_guard.delete(platform, username, fp,
                                          reason="disk-full-purge"):
                freed += size
        log.info("  Purged %.1f MB of already-sent files", freed / 1_048_576)
        return freed


# ── Bootstrap entry point ─────────────────────────────────────────────────────

async def bootstrap(config: Config, db: ItemStore,
                    platform_filter: str | None = None,
                    user_filter:     str | None = None) -> dict:
    """
    One-shot operation: absorb an existing on-disk archive into the
    system without performing any network requests.

    Steps per (platform, user):
      1. reconcile_user(...) — walks disk, registers everything in DB,
         seeds the extractor's archive file with known identifiers.
      2. set_date_floor() — so the next `archiver run` is incremental.

    Does NOT touch Telegram. Does NOT trigger any extractor. Safe to run
    repeatedly — reconcile + seed are both idempotent.
    """
    platforms = build_platforms(config)
    if platform_filter:
        platforms = [p for p in platforms if p.name == platform_filter]

    guard = DeletionGuard(config.policy_store)
    summary: dict = {}
    for platform in platforms:
        users = platform.users
        if user_filter:
            users = tuple(u for u in users if u == user_filter)

        for username in users:
            report = await asyncio.to_thread(
                reconcile_user, platform, username, db, config.output_dir, True,
                guard,
            )
            # Bootstrap also writes the date_floor checkpoint. The reconcile
            # function already computed report.max_upload_date.
            if report.max_upload_date:
                db.set_date_floor(platform.name, username, report.max_upload_date)
            summary[f"{platform.name}/{username}"] = report
            log.info("bootstrap: %s", report)

    return summary
