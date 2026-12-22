"""
archiver.platforms
──────────────────
Strategy pattern: a uniform interface (`Platform`) implemented per source.
The orchestrator only knows about Platform; it doesn't care whether it's
talking to X via gallery-dl, TikTok via yt-dlp+gallery-dl, or Instagram
via gallery-dl.

Common interface (every platform must implement):
  - name                                 : str
  - users                                : tuple[str]
  - health_check()                       : HealthStatus
  - attempt_recovery()                   : bool
  - download(username, db)               : int (new files registered)
  - seed_archive(username, entries)      : int (entries newly added)
  - archive_path(username)               : Path (where the archive lives)

The `download()` / `seed_archive()` / `archive_path()` triple is what
lets `archiver.reconcile` bootstrap an existing on-disk archive into
the extractor's own dedup store without each platform's caller having
to know whether the archive is sqlite or txt.

Detection of "new" downloads: snapshot the user dir BEFORE the run,
diff AFTER. Robust against extractor-set mtimes and the extractor's
own archive (which doesn't tell us what was new THIS run vs. ever).
"""

from __future__ import annotations

import abc
import contextlib
import logging
import os
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from .config import Config, XConfig, TikTokConfig, InstagramConfig
    from core import ItemStore

log = logging.getLogger(__name__)

# gallery_dl.config is PROCESS-GLOBAL state (config.clear/set mutate one shared
# dict) and every extractor caches it at init. With platforms running
# concurrently (orchestrator fans them out), two in-process gallery-dl jobs — X
# and Instagram, or the IG heavy pass and the IG stories fast lane — would stomp
# each other's config. This lock serializes the config-set + job.run() critical
# section across ALL in-process gallery-dl jobs. It is held per-USER only, so it
# is released during the long inter-user sleeps: a fast platform (X) still
# interleaves during Instagram's multi-minute gaps. As a bonus it guarantees a
# single request stream per account at a time — itself a good anti-ban property.
# (TikTok's yt-dlp path uses no global config, and its photo pass is a
# subprocess, so neither is affected by this lock.)
_GDL_LOCK = threading.Lock()

from core.files import MEDIA_EXTENSIONS  # one definition, shared suite-wide
# Gone-account signals live in core so the archiver extractors and the recorder
# ban check share one verdict. Aliased to the historical private names so the
# call sites below read unchanged.
from core.account_gone import (
    ACCOUNT_GONE_SIGNALS as _ACCOUNT_GONE_SIGNALS,
    match_account_gone as _match_account_gone,
)
from core.store import open_walk_key


# ── Status types ──────────────────────────────────────────────────────────────

@dataclass
class HealthStatus:
    healthy: bool
    reason:  str = ""

    @classmethod
    def ok(cls)         -> "HealthStatus": return cls(True)
    @classmethod
    def fail(cls, msg)  -> "HealthStatus": return cls(False, msg)


class AuthError(RuntimeError):
    """Raised by Platform.download when credentials are bad/expired."""


class AccountGoneError(RuntimeError):
    """Raised by Platform.download when the account itself is gone — banned,
    suspended, or deleted — as opposed to AuthError (our credentials expired).
    The orchestrator reacts by moving the user to the banned list and dropping
    it from the active user list, so we stop wasting fetches on it every run.

    Distinct from AuthError on purpose: an auth failure is recoverable (refresh
    cookies) and trips the circuit breaker; a gone account never comes back and
    should be retired, not retried."""


class _ExtractorErrorDetector(logging.Handler):
    """Sniffs an extractor's log stream for the two terminal conditions we act
    on: expired auth (→ AuthError) and a gone account (→ AccountGoneError).

    gallery-dl / yt-dlp report these through their own loggers rather than by
    raising, so a logging.Handler is the only reliable interception point.
    `auth_signals` differ per platform (IG has checkpoint/challenge wording);
    the gone signals are shared via _match_account_gone."""

    # gallery-dl's IG extractor reports a profile it can't resolve as
    # "Requested user could not be found" — which, unlike the account_gone
    # wording, is EXACTLY what a dead/challenged session produces for EVERY
    # profile. On its own it's ambiguous (one genuinely-deleted user says the
    # same), so it's tracked separately here and only escalated to a session-
    # death AuthError by the caller when it hits a whole run of users. See
    # InstagramPlatform._download_impl.
    _NOT_FOUND_MARKERS = ("could not be found",)

    def __init__(self, auth_signals: tuple[str, ...]):
        super().__init__()
        self.auth_signals = auth_signals
        self.auth_failed  = False
        self.account_gone = False
        self.gone_reason  = ""
        self.not_found    = False

    def note(self, msg: str) -> None:
        """Classify a single message. Public so exception handlers can feed in
        the str(exc) text on the same footing as logged lines."""
        if any(s in msg for s in self.auth_signals):
            self.auth_failed = True
        low = msg.lower()
        if any(m in low for m in self._NOT_FOUND_MARKERS):
            self.not_found = True
        reason = _match_account_gone(low)
        if reason and not self.account_gone:
            self.account_gone = True
            self.gone_reason  = msg.strip()[:200] or reason

    def emit(self, record):
        self.note(record.getMessage())


@contextlib.contextmanager
def _sniff_extractor_logs(detector: logging.Handler, category: str):
    """Attach `detector` to both `"gallery_dl"` and the extractor's category
    logger (`"twitter"`, `"instagram"`). `Job.run()` swallows
    `GalleryDLException` and logs it only on the category logger."""
    gdl_logger = logging.getLogger("gallery_dl")
    cat_logger = logging.getLogger(category)
    gdl_logger.addHandler(detector)
    cat_logger.addHandler(detector)
    try:
        yield
    finally:
        cat_logger.removeHandler(detector)
        gdl_logger.removeHandler(detector)


# ── Platform ABC ──────────────────────────────────────────────────────────────

class Platform(abc.ABC):
    """
    Strategy interface for all platforms.

    Subclasses MUST set `name` as a class attribute — used as a stable
    identifier in the DB and the on-disk folder structure.

    `fetches` is True for real extractors and False for user-managed folders
    (LocalPlatform). The orchestrator routes a non-fetching platform through
    the reconcile-and-upload-only path every run, which (unlike the per-user
    download path) also sweeps files dropped directly in the platform folder.
    """
    name: str
    fetches: bool = True
    _SESSION_DEATH_THRESHOLD: int = 5
    # Per-platform remediation text appended to the session-death AuthError.
    _SESSION_DEATH_HINT: str = ""

    def __init__(self, config: "Config"):
        self.config = config
        # Per-run state (platforms are rebuilt every run). `_session_alive`
        # flips True once any profile in this run resolved; `last_not_found`
        # tells the orchestrator the last user ended not-found with zero media.
        self._consec_notfound = 0
        self._session_alive = False
        self._last_resolved: str | None = None   # last profile that resolved this run
        self._early_probe_done = False   # one probe per run to prove the session
        self.last_not_found = False
        self.last_incomplete: str = ""

    def download_root(self, username: str) -> Path:
        """Returns {output_dir}/{platform}/{username}/, ensures it exists."""
        p = Path(self.config.output_dir) / self.name / username
        p.mkdir(parents=True, exist_ok=True)
        return p

    def inter_user_delay(self) -> float:
        """Seconds to pause BEFORE fetching the next user in a run. The base
        keeps the historical flat `SLEEP_MAX * 2` (X relies on this). Platforms
        with their own Pacing block (IG, TikTok) override it with a randomized
        gap so a multi-account cycle doesn't advance on a fixed metronome —
        even spacing is itself a bot tell."""
        return self.config.sleep_max * 2

    @property
    def quiet_hours(self) -> tuple[int, int] | None:
        """Local (start, end) hour window when this platform pauses, or None."""
        return None

    def _record_notfound_outcome(self, not_found: bool, new: int, username: str | None = None) -> None:
        """Track consecutive not-found+empty users to detect a dead session.

        Any resolved profile breaks the streak (even with zero new files) and
        marks `_session_alive`. X has ~150 users mostly yielding 0 new and up
        to ~25 dead ones; resetting only on media would let dead users
        accumulate across a whole run and trip X's circuit every run. A dead
        session reports EVERY profile not-found, so the guard still fires. At
        the threshold `_session_probe` re-checks a profile that resolved this
        run; if it still resolves the streak resets instead.
        """
        missing = not_found and new == 0
        self.last_not_found = missing
        if missing:
            if not self._session_alive and not self._early_probe_done:
                # A run that opens on dead accounts would defer their strikes
                # forever; one probe of a known-good profile proves the session.
                self._early_probe_done = True
                if self._session_probe():
                    self._session_alive = True
            self._consec_notfound += 1
            if self._consec_notfound >= self._SESSION_DEATH_THRESHOLD:
                if self._session_probe():
                    log.warning(
                        "%s: %d consecutive profiles not found, but @%s still "
                        "resolves — session alive, streak reset",
                        self.name, self._consec_notfound, self._last_resolved)
                    self._consec_notfound = 0
                    self._session_alive = True
                    return
                msg = (
                    f"{self.name} session appears dead: "
                    f"{self._consec_notfound} consecutive profiles reported "
                    f"'could not be found' with zero media."
                )
                if self._SESSION_DEATH_HINT:
                    msg = f"{msg} {self._SESSION_DEATH_HINT}"
                raise AuthError(msg)
        else:
            self._consec_notfound = 0
            self._session_alive = True
            if username:
                self._last_resolved = username

    def _session_probe(self) -> bool:
        """Whether the session still resolves a known-good profile. Platforms
        without a cheap probe return False (the streak guard then fires)."""
        return False

    @property
    @abc.abstractmethod
    def users(self) -> tuple[str, ...]: ...

    @abc.abstractmethod
    def health_check(self) -> HealthStatus: ...

    def maybe_refresh_stale_cookies(self) -> None:
        """Proactive, age-based cookie re-export from the browser. Runs every
        preflight, BEFORE health_check, so a server-side-invalidated session
        (which still passes the file health-check) is replaced before it
        silently fails. No-op for platforms without browser-backed cookies."""
        return

    @abc.abstractmethod
    def attempt_recovery(self) -> bool: ...

    @abc.abstractmethod
    def download(self, username: str, db: "ItemStore") -> int: ...

    @abc.abstractmethod
    def archive_path(self, username: str) -> Path:
        """Where this platform's per-user extractor archive lives."""
        ...

    @abc.abstractmethod
    def seed_archive(self, username: str, entries: Iterable[str]) -> int:
        """
        Insert `entries` into the per-user extractor archive (sqlite for
        gallery-dl, txt for yt-dlp). Idempotent: re-seeding existing
        entries is a no-op. Returns the count actually inserted.

        Used by reconcile/bootstrap to teach the extractor "you already
        have these locally; don't re-fetch."
        """
        ...


class LocalPlatform(Platform):
    """
    A user-managed folder treated like a platform — but with NO download.

    Files live under {output_dir}/{name}/{username}/ and are managed by hand
    (you drop them in). Each immediate subfolder is a "username". Every cycle,
    reconcile walks them and enqueues new files exactly as for a real platform,
    so they inherit the full pipeline: platform-style captions ("@user · name"),
    routing (TELEGRAM_CHAT_ID_<NAME>_<USER> / config), the min-batch gate, and
    the delete-after-upload policy. Only the fetch step is skipped.

    No auth (always healthy) and no extractor archive (manual files have no
    upstream id to seed).
    """
    fetches = False   # user-managed; never downloads

    def __init__(self, config: "Config", name: str):
        super().__init__(config)
        self.name = name   # per-instance, unlike the built-in platforms

    @property
    def users(self) -> tuple[str, ...]:
        """Auto-discovered: each non-hidden subfolder of {output_dir}/{name}/
        is a username. No registration step — make a folder, it's a user."""
        root = Path(self.config.output_dir) / self.name
        if not root.is_dir():
            return ()
        return tuple(sorted(
            d.name for d in root.iterdir()
            if d.is_dir() and not d.name.startswith(".")
        ))

    def health_check(self) -> HealthStatus:
        return HealthStatus.ok()           # nothing to authenticate

    def attempt_recovery(self) -> bool:
        return True

    def download(self, username: str, db: "ItemStore") -> int:
        return 0                            # user-managed; reconcile enqueues

    def archive_path(self, username: str) -> Path:
        # Unused (seed_archive is a no-op) but the interface requires a path.
        d = Path(self.config.state_dir) / "local" / self.name
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{username}.txt"

    def seed_archive(self, username: str, entries: Iterable[str]) -> int:
        return 0                            # no extractor → nothing to seed


# ── Shared helpers ────────────────────────────────────────────────────────────

def _snapshot_media_files(root: Path) -> set[Path]:
    return {
        f.resolve()
        for f in root.rglob("*")
        if f.is_file() and f.suffix.lower() in MEDIA_EXTENSIONS
    }


def _cookies_file_health(path_str: str,
                         required_cookies: set[str]) -> HealthStatus:
    """Shared cookies.txt validation used by TikTok and Instagram."""
    path = Path(path_str)
    if not path.exists():
        return HealthStatus.fail(f"cookies file missing: {path}")
    if path.stat().st_size < 200:
        return HealthStatus.fail(
            f"cookies file suspiciously small ({path.stat().st_size} bytes)"
        )

    text = path.read_text(encoding="utf-8", errors="replace")
    found: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) >= 6:
            found.add(fields[5])

    missing = required_cookies - found
    if missing:
        return HealthStatus.fail(f"missing auth cookies: {sorted(missing)}")
    return HealthStatus.ok()


def _maybe_refresh_stale_cookies(cfg_block, domain: str,
                                 required: set[str]) -> None:
    """Proactively re-export cookies from Firefox when the on-disk file is
    older than `cookie_refresh_days`.

    The file health-check only proves the cookie NAMES are present, not that
    the session is still valid — a sessionid invalidated server-side (e.g. by
    re-login elsewhere, as happened to IG on 2026-07-22) keeps passing the
    health-check, so `attempt_recovery` never fires and the archiver silently
    harvests zero. Re-pulling from the live browser session on an age cadence
    is the backstop: as long as the account is logged in in Firefox, every
    refresh picks up the current session. No-op without a FIREFOX_PROFILE or
    with cookie_refresh_days<=0."""
    days = float(getattr(cfg_block, "cookie_refresh_days", 0) or 0)
    profile = getattr(cfg_block, "firefox_profile", "")
    if days <= 0 or not profile:
        return
    path = Path(cfg_block.cookies_file)
    try:
        age_days = ((time.time() - path.stat().st_mtime) / 86400.0
                    if path.exists() else float("inf"))
    except OSError:
        return
    if age_days < days:
        return
    try:
        from .cookies import refresh_for_domain
        n = refresh_for_domain(
            domain=domain, profile_name=profile,
            output_path=cfg_block.cookies_file, required_cookies=required,
        )
        log.info("[cookies] %s stale (%.1fd ≥ %.1fd) — refreshed %d from Firefox",
                 domain, age_days, days, n)
    except Exception as e:
        log.warning("[cookies] proactive refresh of %s failed (using existing "
                    "file): %s", domain, e)


def _seed_gallery_dl_sqlite(archive_path: Path, entries: Iterable[str]) -> int:
    """
    Idempotently insert entries into a gallery-dl archive.sqlite3.
    Schema: `CREATE TABLE archive (entry PRIMARY KEY) WITHOUT ROWID`.
    """
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(archive_path, timeout=10.0)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS archive (entry PRIMARY KEY) "
            "WITHOUT ROWID"
        )
        added = 0
        for e in entries:
            cur = conn.execute(
                "INSERT OR IGNORE INTO archive VALUES (?)", (e,),
            )
            added += cur.rowcount
        conn.commit()
        return added
    finally:
        conn.close()


def _seed_ytdlp_txt(archive_path: Path, entries: Iterable[str]) -> int:
    """
    Idempotently insert entries into a yt-dlp download-archive.txt.
    Format: one line per entry, "<extractor> <id>" (already formatted by caller).
    """
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    existing: set[str] = set()
    if archive_path.exists():
        existing = set(
            line.strip()
            for line in archive_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip()
        )
    new = [e for e in entries if e not in existing]
    if not new:
        return 0
    # Append-only; safer than rewrite.
    with archive_path.open("a", encoding="utf-8") as f:
        for e in new:
            f.write(e + "\n")
    return len(new)


# ══════════════════════════════════════════════════════════════════════════════
#  X / Twitter — via gallery-dl Python API
# ══════════════════════════════════════════════════════════════════════════════

class XPlatform(Platform):
    """
    Downloads X/Twitter media via gallery-dl with direct cookie injection.

    Health check: verifies all 3 cookie env vars are non-empty and ct0
    is long enough (~160 hex chars).

    Recovery: no automatic recovery — X cookies are 1FA + device-bound.
    Returns False → circuit breaker will skip this platform for the run.
    """
    name = "x"
    _SESSION_DEATH_HINT = (
        "Refresh X_AUTH_TOKEN, X_CT0 and X_TWID in .env before resuming."
    )
    # Owner-approved 3-strike retirement (lanes ADR X2).
    _NOTFOUND_STRIKES = 3
    _LAST_RESOLVED_KEY = "x_last_resolved"
    _MAX_RESUME_WALKS = 3

    def __init__(self, config: "Config"):
        super().__init__(config)
        assert config.x is not None, "XPlatform requires Config.x to be set"
        self.x_cfg: XConfig = config.x

    @property
    def users(self) -> tuple[str, ...]:
        return self.x_cfg.users

    def inter_user_delay(self) -> float:
        """Randomized gap between users, like IG/TikTok — a fixed metronome is
        itself a bot tell. Replaces the old flat SLEEP_MAX*2."""
        p = self.x_cfg.pacing
        return random.uniform(p.user_gap_min, p.user_gap_max)

    @property
    def quiet_hours(self) -> tuple[int, int] | None:
        return self.x_cfg.pacing.quiet_hours

    def health_check(self) -> HealthStatus:
        if not self.x_cfg.auth_token:
            return HealthStatus.fail("X_AUTH_TOKEN is empty")
        if not self.x_cfg.ct0:
            return HealthStatus.fail("X_CT0 is empty")
        if not self.x_cfg.twid:
            return HealthStatus.fail("X_TWID is empty")
        if len(self.x_cfg.ct0) < 50:
            return HealthStatus.fail(
                f"X_CT0 looks too short ({len(self.x_cfg.ct0)} chars) — "
                "likely a copy mistake; re-paste from DevTools."
            )
        return HealthStatus.ok()

    def attempt_recovery(self) -> bool:
        log.error(
            "X auth cannot be auto-refreshed. To recover:\n"
            "  1. Open Firefox → x.com (logged in) → F12 → Storage → Cookies\n"
            "  2. Copy auth_token, ct0, twid values\n"
            "  3. Update X_AUTH_TOKEN, X_CT0, X_TWID in .env\n"
            "  4. Re-run."
        )
        return False

    def archive_path(self, username: str) -> Path:
        d = Path(self.config.state_dir) / "gallery_dl" / self.name
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{username}_archive.sqlite3"

    def seed_archive(self, username: str, entries: Iterable[str]) -> int:
        return _seed_gallery_dl_sqlite(self.archive_path(username), entries)

    def _session_probe(self) -> bool:
        """One profile lookup (`/info`, no download) of a user that resolved
        earlier this run. Under _GDL_LOCK with X cookies, like download()."""
        if not self._last_resolved:
            return False
        import gallery_dl.config
        import gallery_dl.job
        url = f"https://x.com/{self._last_resolved}/info"
        try:
            with _GDL_LOCK:
                gallery_dl.config.clear()
                gallery_dl.config.set(("extractor", "twitter"), "cookies", {
                    "auth_token": self.x_cfg.auth_token,
                    "ct0":        self.x_cfg.ct0,
                    "twid":       self.x_cfg.twid,
                })
                job = gallery_dl.job.DataJob(url, file=None)
                job.run()
        except Exception as e:
            log.warning("  session probe %s failed: %s", url, e)
            return False
        # A resolved profile carries user fields; a suspended/unresolved one
        # yields a bare {category, subcategory} dict with no error.
        alive = job.exception is None and any(
            isinstance(msg[-1], dict) and msg[-1].get("id")
            for msg in job.data)
        log.info("  session probe @%s: %s", self._last_resolved,
                 "alive" if alive else f"failed ({job.exception})")
        return alive

    def download(self, username: str, db: "ItemStore") -> int:
        import gallery_dl.config
        import gallery_dl.job
        import gallery_dl.exception

        self.last_incomplete = ""
        user_dir = self.download_root(username)
        before   = _snapshot_media_files(user_dir)
        pace     = self.x_cfg.pacing

        date_min_ts = _compute_date_min(db, self.name, username, slack_days=1)
        prior_open = _open_walk(db, self.name, username, date_min_ts)
        if date_min_ts:
            log.info("  Incremental: date-min=%s",
                     _ts_to_date_str(date_min_ts))
        else:
            log.info("  First run: fetching all media for @%s", username)

        extractor_cfg: dict = {
            "cookies": {
                "auth_token": self.x_cfg.auth_token,
                "ct0":        self.x_cfg.ct0,
                "twid":       self.x_cfg.twid,
            },
            "ytdl-format": (
                "bestvideo[ext=mp4]+bestaudio[ext=m4a]"
                "/bestvideo[ext=mp4]+bestaudio"
                "/bestvideo+bestaudio/best"
            ),
            "image-quality": "orig",
            "retweets":  False,
            "replies":   True,
            "quoted":    False,
            "videos":    True,
            "filename":       "{date:%Y%m%d}_{tweet_id}_{num}.{extension}",
            "directory":      [self.name, username],
            "base-directory": self.config.output_dir,
            "archive":        str(self.archive_path(username)),
            "mtime":          False,  # don't trust the post's Last-Modified
            "postprocessors": [{
                "name":     "metadata",
                "event":    "post",
                "filename": "{date:%Y%m%d}_{tweet_id}_{num}.json",
            }],
            # Conservative, jittered pacing (safety over speed) — X's own
            # Pacing block, decoupled from the global SLEEP_*. Randomized ranges
            # turn a burst into human-looking traffic; sleep-429 STOPS on a
            # rate-limit instead of retrying into a harder block.
            "sleep":         [pace.sleep_min, pace.sleep_max],
            "sleep-request": [pace.sleep_request_min, pace.sleep_request_max],
            "sleep-429":     pace.sleep_429,
            "retries":       pace.retries,
            # post-filter keeps only posts authored by @username (drops
            # conversation parents from other accounts, and their JSON
            # sidecars); image-filter drops reaction GIFs (X GIF picker
            # uploads, media type animated_gif).
            "post-filter":  f"author['name'].lower() == {username.lower()!r}",
            "image-filter": "type != 'animated_gif'",
        }
        if date_min_ts:
            extractor_cfg["date-min"] = date_min_ts
        # Early-stop the newest-first walk once it crosses into the archived
        # backlog: after `abort_after` consecutive already-archived files
        # gallery-dl raises StopExtraction (swallowed inside job.run()), so
        # the /media pass stops near the frontier, while the rare
        # /with_replies backfill may walk deep. `date-min` itself is a no-op
        # for the Twitter extractor — the archive is what actually makes this
        # incremental. Skip abort:N during an initial full-history walk
        # (date_min_ts is None, prior_open == 0) and up to _MAX_RESUME_WALKS
        # resume attempts on any walk kind; re-enable abort:N once
        # prior_open exceeds _MAX_RESUME_WALKS so a persistently failing user
        # cannot trigger unbounded full walks every cycle. Walk attempts that
        # fetched nothing give their count back, so they never eat the resume
        # budget.
        if pace.abort_after > 0 and (
            prior_open > self._MAX_RESUME_WALKS
            or (date_min_ts is not None and prior_open == 0)
        ):
            extractor_cfg["skip"] = f"abort:{pace.abort_after}"

        detector = _ExtractorErrorDetector(
            auth_signals=("AuthRequired", "AuthenticationError", "401", "403"))
        failure_reason = ""
        reached_post = False

        def _run(url: str) -> bool:
            nonlocal failure_reason, reached_post
            try:
                job = gallery_dl.job.DownloadJob(url)
                try:
                    status = job.run()
                finally:
                    if job.pathfmt is not None:
                        reached_post = True
                if status:
                    log.warning("  gallery-dl returned non-zero status %s for %s", status, url)
                    if not failure_reason:
                        failure_reason = f"gallery-dl exited with status {status}"[:160]
                    return False
                return True
            except gallery_dl.exception.AuthenticationError as e:
                detector.auth_failed = True
                log.error("  gallery-dl auth error: %s", e)
                return False
            except Exception as e:
                # gallery-dl raises NotFoundError for a gone profile; classify
                # it (and any auth/gone wording) the same way logged lines are.
                if type(e).__name__ == "NotFoundError":
                    detector.account_gone = True
                    detector.gone_reason = str(e).strip()[:200] or "profile not found"
                else:
                    detector.note(str(e))
                    if not failure_reason:
                        failure_reason = (str(e).strip() or type(e).__name__)[:160]
                log.error("  gallery-dl error for %s: %s", url, e)
                return False

        deepwalk_key = f"x_deepwalk:{username}"
        days = pace.deep_walk_days
        now = time.time()
        meta = db.meta_get(deepwalk_key)
        if days <= 0 or not date_min_ts or meta is None:
            due = True
        else:
            try:
                due = float(meta) <= now
            except ValueError:
                due = True

        next_deepwalk: str | None = None

        # Serialize the global gallery_dl.config critical section (see _GDL_LOCK).
        # Both X passes run under one lock hold; released before the next user.
        with _GDL_LOCK:
            gallery_dl.config.clear()
            for key, value in extractor_cfg.items():
                gallery_dl.config.set(("extractor", "twitter"), key, value)

            with _sniff_extractor_logs(detector, "twitter"):
                # Pass 1: the media timeline (incl. the user's own replies).
                log.info("  gallery-dl → @%s (media)", username)
                media_ok = _run(f"https://x.com/{username}/media")

                # Pass 2: rare deep backfill via /with_replies; the shared
                # archive dedups anything already fetched in pass 1.
                replies_ok = True
                if due:
                    log.info("  gallery-dl → @%s (replies)", username)
                    replies_ok = _run(f"https://x.com/{username}/with_replies")
                    if replies_ok and days > 0:
                        next_deepwalk = str(
                            int(now + random.uniform(days, days * 1.5) * 86400)
                        )
                else:
                    log.info("  replies deep walk not due for @%s", username)

        # Auth signals like "401"/"403" can match inside tweet ids, so an auth
        # flag alone must not lift the resume limit; expired cookies fail before
        # any post, so they stay covered by not reached_post.
        if not reached_post:
            _give_back_walk(db, self.name, username)

        # Auth failure takes precedence: it's recoverable, so never retire an
        # account when the real problem is our own expired cookies.
        if detector.auth_failed:
            raise AuthError(
                "X cookies appear expired or invalid (gallery-dl reported auth error)."
            )
        if detector.account_gone:
            raise AccountGoneError(detector.gone_reason or "account not found")

        if not media_ok or not replies_ok:
            self.last_incomplete = (failure_reason or "gallery-dl pass failed")[:160]
        if detector.not_found and not self.last_incomplete:
            self.last_incomplete = "profile not found"

        if next_deepwalk is not None:
            db.meta_set(deepwalk_key, next_deepwalk)

        new = _register_new_files(self.name, username, user_dir, before, db)
        if self._last_resolved is None:
            # A profile that resolved in an earlier run lets the probe work
            # even when this run opens on dead accounts.
            self._last_resolved = db.meta_get(self._LAST_RESOLVED_KEY) or None
        self._record_notfound_outcome(detector.not_found, new, username)
        if new > 0:
            db.meta_set(self._LAST_RESOLVED_KEY, username)
        self._record_notfound_strike(username, detector.not_found and new == 0, db)
        return new

    def _record_notfound_strike(self, username: str, missing: bool,
                                db: "ItemStore") -> None:
        """Persist per-user not-found strikes across runs, retiring at 3.

        Deferred while `_session_alive` is False: a dead session reports every
        user not-found and the streak guard only trips after N-1 users, so
        counting before the session is proven alive would wrongly retire live
        accounts over repeated dead-session runs.
        """
        key = f"x_notfound:{username}"
        raw = db.meta_get(key)
        try:
            prev = int(raw) if raw is not None else 0
        except ValueError:
            prev = 0

        if not missing:
            if prev != 0:
                db.meta_set(key, "0")
            return

        if not self._session_alive:
            log.info(
                "  @%s not found; strike deferred (no profile resolved yet this run)",
                username,
            )
            return

        n = prev + 1
        if n >= self._NOTFOUND_STRIKES:
            db.meta_set(key, "0")
            raise AccountGoneError(
                f"could not be found on {n} consecutive passes with zero new files"
            )
        db.meta_set(key, str(n))
        log.info("  @%s not found (strike %d/%d)", username, n, self._NOTFOUND_STRIKES)


# ══════════════════════════════════════════════════════════════════════════════
#  TikTok — yt-dlp for videos, gallery-dl subprocess for photo carousels
# ══════════════════════════════════════════════════════════════════════════════

_GDL_POST_TIMEOUT = 300
_GDL_MAX_CONSECUTIVE_FAILURES = 3
_GDL_MAX_UNCOUNTED_FAILURES = 30
_TIKTOK_POST_GONE_SIGNALS = (
    "requested post not available",
    "region locked",
    "login required to access this post",
)
_TIKTOK_ERROR_STATUS_SIGNAL = "received unknown error code"


def _in_photo_archive(archive_path: Path, post_id: str) -> bool:
    if not archive_path.exists():
        return False
    prefix = f"tiktok{post_id}_"
    conn = sqlite3.connect(archive_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM archive WHERE substr(entry, 1, ?) = ? LIMIT 1",
            (len(prefix), prefix),
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _gdl_failure_reason(post_id: str, returncode: int, stderr: str) -> str:
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    err_lines = [ln for ln in lines if "[error]" in ln]
    detail = err_lines[0] if err_lines else (lines[-1] if lines else "")
    if returncode != 0 and detail:
        return f"photo {post_id}: exit {returncode}: {detail}"
    if returncode != 0:
        return f"photo {post_id}: exit {returncode}"
    return f"photo {post_id}: {detail or 'unknown error'}"


class TikTokPlatform(Platform):
    """
    TikTok uses yt-dlp to walk the profile and download videos, while
    identifying photo carousels for targeted single-post gallery-dl runs.
    Both share cookies.txt; saved photo IDs are recorded in yt-dlp's
    archive so future walks skip them alongside videos.
    """
    name = "tiktok"

    AUTH_COOKIES = {"sessionid", "sid_tt"}

    def __init__(self, config: "Config"):
        super().__init__(config)
        assert config.tiktok is not None, "TikTokPlatform requires Config.tiktok"
        self.tt_cfg: TikTokConfig = config.tiktok

    @property
    def users(self) -> tuple[str, ...]:
        return self.tt_cfg.users

    def inter_user_delay(self) -> float:
        p = self.tt_cfg.pacing
        return random.uniform(p.user_gap_min, p.user_gap_max)

    @property
    def quiet_hours(self) -> tuple[int, int] | None:
        return self.tt_cfg.pacing.quiet_hours

    def health_check(self) -> HealthStatus:
        return _cookies_file_health(self.tt_cfg.cookies_file, self.AUTH_COOKIES)

    def maybe_refresh_stale_cookies(self) -> None:
        _maybe_refresh_stale_cookies(
            self.tt_cfg, "tiktok.com", self.AUTH_COOKIES)

    def attempt_recovery(self) -> bool:
        if not self.tt_cfg.firefox_profile:
            log.error(
                "TikTok cookies unhealthy and no FIREFOX_PROFILE set — "
                "can't auto-recover. Set FIREFOX_PROFILE in .env or "
                "manually refresh %s.", self.tt_cfg.cookies_file,
            )
            return False
        try:
            from .cookies import refresh_for_domain
            n = refresh_for_domain(
                domain           = "tiktok.com",
                profile_name     = self.tt_cfg.firefox_profile,
                output_path      = self.tt_cfg.cookies_file,
                required_cookies = self.AUTH_COOKIES,
            )
            log.info("  Cookie auto-refresh: %d cookies → %s",
                     n, self.tt_cfg.cookies_file)
            return True
        except Exception as e:
            log.error("  Cookie refresh failed: %s", e)
            return False

    def archive_path(self, username: str) -> Path:
        d = Path(self.config.state_dir) / "yt_dlp" / self.name
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{username}_archive.txt"

    def _photo_archive_path(self, username: str) -> Path:
        """Gallery-dl SQLite archive for photo carousels, used both for
        gallery-dl deduplication and to confirm saved images."""
        d = Path(self.config.state_dir) / "gallery_dl" / self.name
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{username}_photo_archive.sqlite3"

    def seed_archive(self, username: str, entries: Iterable[str]) -> int:
        """
        Seed yt-dlp's txt archive (`tiktok <id>`), which skips both
        videos and already-saved photo posts during profile walks.
        """
        return _seed_ytdlp_txt(self.archive_path(username), entries)

    def download(self, username: str, db: "ItemStore") -> int:
        import yt_dlp

        self.last_incomplete = ""
        user_dir = self.download_root(username)
        before   = _snapshot_media_files(user_dir)

        date_min_ts = _compute_date_min(db, self.name, username)
        _open_walk(db, self.name, username, date_min_ts)
        date_after = _ts_to_date_str(date_min_ts) if date_min_ts is not None else None
        if date_after:
            log.info("  Incremental: posts on/after %s", date_after)
        else:
            log.info("  First run: fetching all available posts for @%s", username)

        photo_ids: list[str] = []
        ydl_opts = self._build_ydl_opts(user_dir, date_after, username, photo_ids)
        yt_logger = ydl_opts["logger"]

        profile_url = f"https://www.tiktok.com/@{username}"
        log.info("  yt-dlp → @%s", username)

        def _record_exc(exc: Exception) -> None:
            msg = str(exc).strip()
            if msg and not any(msg in existing for existing in yt_logger.errors):
                yt_logger.errors.append(msg)

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ret = ydl.download([profile_url])
                if ret:
                    log.warning("  yt-dlp returned non-zero exit code: %s", ret)
        except yt_dlp.utils.DownloadCancelled as e:
            log.info("  yt-dlp walk stopped: %s", e)
        except yt_dlp.utils.DownloadError as e:
            _record_exc(e)
            log.error("  yt-dlp DownloadError: %s", e)
        except Exception as e:
            _record_exc(e)
            log.error("  yt-dlp unexpected error: %s", e, exc_info=True)

        auth_failed, account_gone, incomplete_reason = _classify_ytdlp_errors(
            yt_logger.errors
        )

        if not incomplete_reason and yt_logger.last_success_len is None:
            permanent_count = sum(
                1 for m in yt_logger.errors if _is_permanent_ytdlp_error(m)
            )
            if (permanent_count >= _TIKTOK_WALK_IP_BLOCK_PERMANENT_ERRORS
                    and not self._archived_post_resolves(username)):
                incomplete_reason = (
                    f"{permanent_count} permanent errors and no post extracted; "
                    "IP block suspected"
                )

        if auth_failed:
            raise AuthError("TikTok auth appears expired (yt-dlp reported login failure).")
        # Require BOTH extractors to agree the account is gone before retiring
        # it — a TikTok profile that yields nothing from yt-dlp is checked with
        # gallery-dl so photo-only accounts are not falsely marked gone.
        if account_gone:
            gone_from_photos = self._profile_gone_reason(username)
            if gone_from_photos:
                raise AccountGoneError(account_gone or gone_from_photos)

        photo_reason = self._download_photo_posts(username, user_dir, photo_ids)
        self.last_incomplete = incomplete_reason or photo_reason

        return _register_new_files(self.name, username, user_dir, before, db)

    def _archived_post_resolves(self, username: str) -> bool:
        """True means an archived post still resolves, so the IP is not blocked.

        Several candidates are tried because an archived post may itself be
        dead by now.
        """
        import yt_dlp
        from yt_dlp.networking.impersonate import ImpersonateTarget

        path = self.archive_path(username)
        ids: list[str] = []
        if path.exists():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0] == "tiktok" and parts[1].isdigit():
                    ids.append(parts[1])
        ids.sort(key=int, reverse=True)
        candidates = ids[:_TIKTOK_WALK_PROBE_CANDIDATES]
        if not candidates:
            return False

        pace = self.tt_cfg.pacing

        probe_opts = {
            "quiet":                       True,
            "logger":                      _TIKTOK_PROBE_LOGGER,
            "cookiefile":                  self.tt_cfg.cookies_file,
            "impersonate":                 ImpersonateTarget.from_str("chrome"),
            "extractor_retries":           pace.retries,
            "sleep_interval_requests":     pace.sleep_request_min,
            "ignore_no_formats_error":     True,
        }

        last_error = ""
        for post_id in candidates:
            url = f"https://www.tiktok.com/@{username}/video/{post_id}"
            try:
                with yt_dlp.YoutubeDL(probe_opts) as ydl:
                    info = ydl.extract_info(url, download=False, process=False)
            except Exception as e:
                last_error = str(e).strip()
                continue
            if isinstance(info, dict) and info.get("id"):
                log.info("  session probe @%s: ok (post %s resolves)", username, post_id)
                return True

        log.info("  session probe @%s: failed (%s)",
                 username, last_error[:200] or "no error text")
        return False

    def _build_ydl_opts(self, user_dir: Path, date_after: str | None,
                        username: str, photo_ids: list[str] | None = None) -> dict:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        from yt_dlp.utils import DownloadCancelled

        collected = photo_ids if photo_ids is not None else []
        walk_logger = _YtdlpLogger()

        def _match_filter(info_dict: dict, *, incomplete: bool = False) -> str | None:
            if incomplete:
                # Listing entries lack upload_date; reject old posts by timestamp before opening.
                if date_after:
                    ts = info_dict.get("timestamp")
                    if ts is not None and _ts_to_date_str(ts) < date_after:
                        return f"Post older than {date_after}"
                errors = walk_logger.errors
                non_permanent = sum(
                    1 for m in errors if not _is_permanent_ytdlp_error(m)
                )
                last_success_len = walk_logger.last_success_len or 0
                permanent_since_extract = sum(
                    1 for m in errors[last_success_len:]
                    if _is_permanent_ytdlp_error(m)
                )
                reason = ""
                if non_permanent >= _TIKTOK_WALK_MAX_NON_PERMANENT_ERRORS:
                    reason = f"{non_permanent} non-permanent errors"
                elif permanent_since_extract >= _TIKTOK_WALK_MAX_PERMANENT_ERRORS_WITHOUT_EXTRACT:
                    if self._archived_post_resolves(username):
                        walk_logger.last_success_len = len(walk_logger.errors)
                        return None
                    reason = (
                        f"{permanent_since_extract} permanent errors "
                        "without a post extracted in between"
                    )
                if reason:
                    walk_logger.error(f"Skipping the remaining entries: {reason}")
                    raise DownloadCancelled(reason)
                return None
            walk_logger.last_success_len = len(walk_logger.errors)
            formats = info_dict.get("formats") or []
            if not formats or all(f.get("vcodec") == "none" for f in formats):
                post_id = info_dict.get("id")
                if post_id:
                    pid = str(post_id)
                    if pid not in collected:
                        collected.append(pid)
                return "TikTok photo post (handled by gallery-dl)"
            return None

        pace = self.tt_cfg.pacing

        TIKTOK_FORMAT = (
            "bestvideo[format_id!*=download_addr][ext=mp4]+bestaudio[ext=m4a]"
            "/bestvideo[format_id!*=download_addr]+bestaudio"
            "/best[format_id!*=download_addr][ext=mp4]"
            "/best[format_id!*=download_addr]"
            "/best"
        )

        opts: dict = {
            "outtmpl":             str(user_dir / "%(upload_date)s_%(id)s.%(ext)s"),
            "format":              TIKTOK_FORMAT,
            "merge_output_format": "mp4",
            "cookiefile":          self.tt_cfg.cookies_file,
            "impersonate":         ImpersonateTarget.from_str("chrome"),
            "writeinfojson":       True,
            "overwrites":          False,
            # Photo posts may have no video formats; keep the walk alive so
            # match_filter can collect their IDs and skip them cleanly.
            "ignore_no_formats_error": True,
            # Skip individual bad videos without aborting the walk; the walk
            # stops itself from match_filter once too many failures accumulate.
            "ignoreerrors":                 "only_download",
            # Tell yt-dlp about its archive — same one we seed during reconcile.
            "download_archive":    str(self.archive_path(username)),
            # Pace from TikTok's OWN Pacing block, decoupled from the global
            # SLEEP_* (which only X still uses). yt-dlp has no sleep-429 knob, so
            # the request gap + a capped exponential back-off (base sleep_max, up
            # to sleep_429) stand in for it, and extractor_retries bounds how
            # many times the profile walk itself re-attempts before giving up.
            "sleep_interval":              pace.sleep_min,
            "max_sleep_interval":          pace.sleep_max,
            "sleep_interval_requests":     pace.sleep_request_min,
            "concurrent_fragment_downloads": 1,
            "retries":             pace.retries,
            "fragment_retries":    pace.retries,
            "extractor_retries":   pace.retries,
            "retry_sleep_functions": {
                "http":     lambda n: min(pace.sleep_max * (2 ** n), pace.sleep_429),
                "fragment": lambda n: min(pace.sleep_max * (2 ** n), pace.sleep_429),
            },
            "quiet":         True,
            "no_warnings":   False,
            "logger":        walk_logger,
            "geo_bypass":    True,
            "playlistreverse": False,
            "match_filter":  _match_filter,
        }
        if date_after:
            from yt_dlp.utils import DateRange
            opts["daterange"] = DateRange(start=date_after, end=None)
        return opts

    # Belt-and-suspenders filter so gallery-dl only writes photo images.
    _GDL_SKIP_EXTS = ("mp4", "m4a", "mov", "webm", "mkv", "m4v", "aac", "mp3")

    def _gdl_base_cmd(self) -> list[str]:
        pace = self.tt_cfg.pacing
        return [
            # Use the current venv's interpreter rather than a bare PATH shim.
            sys.executable, "-m", "gallery_dl",
            "--cookies",     self.tt_cfg.cookies_file,
            "--sleep-request", str(pace.sleep_request_min),
            "-o", f"extractor.tiktok.sleep-429={pace.sleep_429}",
            "-o", f"extractor.tiktok.browser={self.tt_cfg.browser}",
            "-o", "extractor.tiktok.videos=false",
            "-o", "extractor.tiktok.audio=false",
        ]

    def _profile_gone_reason(self, username: str) -> str:
        """Simulate a 1-post gallery-dl profile walk to confirm whether the
        account is gone; returns gone reason or ''."""
        cmd = [
            *self._gdl_base_cmd(),
            "--simulate",
            "-o", "extractor.tiktok.tiktok-range=1",
            f"https://www.tiktok.com/@{username}",
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=120,
            )
            reason = _match_account_gone((result.stderr or "").lower())
            if reason:
                return result.stderr.strip()[:200] or reason
        except subprocess.TimeoutExpired:
            log.warning("  gallery-dl profile check timed out for @%s", username)
        except Exception as e:
            log.warning("  gallery-dl profile check failed for @%s: %s", username, e)
        return ""

    def _download_photo_posts(self, username: str, user_dir: Path,
                              post_ids: list[str]) -> str:
        """Fetch collected TikTok photo carousels via gallery-dl; returns first
        retryable failure reason, or ''."""
        if not post_ids:
            return ""

        pace = self.tt_cfg.pacing
        skip = ",".join(repr(e) for e in self._GDL_SKIP_EXTS)
        photo_archive = self._photo_archive_path(username)
        ytdlp_archive = self.archive_path(username)
        base_cmd = [
            *self._gdl_base_cmd(),
            "--directory",        str(user_dir),
            "--filename",         "{date:%Y%m%d}_{id}_{num}.{extension}",
            "--filter",           f"extension not in ({skip})",
            "--download-archive", str(photo_archive),
            "--sleep",            str(pace.sleep_min),
        ]

        saved = 0
        consecutive_failures = 0
        uncounted_failures = 0
        first_error = ""

        for idx, post_id in enumerate(post_ids):
            if idx > 0:
                time.sleep(pace.sleep_request_min)

            cmd = [*base_cmd, f"https://www.tiktok.com/@{username}/video/{post_id}"]
            fail_reason = ""
            counts_toward_cap = True
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True,
                    encoding="utf-8", errors="replace",
                    timeout=_GDL_POST_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                fail_reason = f"photo {post_id}: gallery-dl timed out after {_GDL_POST_TIMEOUT}s"
            except Exception as e:
                fail_reason = f"photo {post_id}: {e}"
            else:
                stderr = result.stderr or ""
                stderr_lower = stderr.lower()
                if any(sig in stderr_lower for sig in _TIKTOK_POST_GONE_SIGNALS):
                    log.info("  photo %s permanently unavailable; skipping", post_id)
                    consecutive_failures = 0
                    continue
                if result.returncode == 0 and "[error]" not in stderr:
                    if _in_photo_archive(photo_archive, post_id):
                        consecutive_failures = 0
                        uncounted_failures = 0
                        _seed_ytdlp_txt(ytdlp_archive, [f"tiktok {post_id}"])
                        saved += 1
                        continue
                    counts_toward_cap = False
                    fail_reason = f"photo {post_id}: nothing saved"
                else:
                    counts_toward_cap = _TIKTOK_ERROR_STATUS_SIGNAL not in stderr_lower
                    fail_reason = _gdl_failure_reason(post_id, result.returncode, stderr)

            fail_reason = fail_reason[:160]
            log.warning("  %s", fail_reason)
            if not first_error:
                first_error = fail_reason
            if counts_toward_cap:
                consecutive_failures += 1
            else:
                uncounted_failures += 1
            if consecutive_failures >= _GDL_MAX_CONSECUTIVE_FAILURES:
                log.warning(
                    "  gallery-dl stopped after %d consecutive failures",
                    consecutive_failures,
                )
                break
            if uncounted_failures >= _GDL_MAX_UNCOUNTED_FAILURES:
                log.warning(
                    "  gallery-dl stopped after %d uncounted failures",
                    uncounted_failures,
                )
                break

        log.info("  gallery-dl photos: %d/%d saved for @%s",
                 saved, len(post_ids), username)
        return first_error


_PERMANENT_YTDLP_ERRORS = (
    "ip address is blocked from accessing this post",
    "do not have permission to view this post",
    "does not have any videos posted",
)
# An IP block looks identical to dead posts, so an unbroken run of permanent
# errors is suspect and the walk stops before opening another entry.
# When a limit is reached, the walk first opens an archived post
# (_archived_post_resolves): if one resolves these are dead posts and the
# walk goes on; otherwise a block is assumed.
_TIKTOK_WALK_MAX_NON_PERMANENT_ERRORS = 10
_TIKTOK_WALK_MAX_PERMANENT_ERRORS_WITHOUT_EXTRACT = 30
_TIKTOK_WALK_IP_BLOCK_PERMANENT_ERRORS = 10
_TIKTOK_WALK_PROBE_CANDIDATES = 3

_TIKTOK_PROBE_LOGGER = logging.getLogger(f"{__name__}.tiktok_probe")
_TIKTOK_PROBE_LOGGER.addHandler(logging.NullHandler())
_TIKTOK_PROBE_LOGGER.propagate = False


def _is_permanent_ytdlp_error(msg: str) -> bool:
    low = msg.strip().lower()
    return any(p in low for p in _PERMANENT_YTDLP_ERRORS)


_TIKTOK_VIDEO_ERROR_RE = re.compile(r"\[TikTok\] \d+:")
_DIGITS_RUN_RE = re.compile(r"\d{6,}")
_TIKTOK_AUTH_SIGNALS = (
    "login", "unauthorized", "403", "401",
    "private account", "verify", "captcha",
)


def _classify_ytdlp_errors(errors: list[str]) -> tuple[bool, str, str]:
    walk_level = [m for m in errors if not _TIKTOK_VIDEO_ERROR_RE.search(m)]

    incomplete_reason = ""
    for msg in errors:
        stripped = msg.strip()
        if not stripped:
            continue
        if not _is_permanent_ytdlp_error(stripped):
            incomplete_reason = stripped[:160]
            break

    cap_stopped = any("skipping the remaining entries" in m.lower() for m in errors)
    auth_candidates = errors if cap_stopped else walk_level
    auth_failed = any(
        any(sig in _DIGITS_RUN_RE.sub("", m).lower() for sig in _TIKTOK_AUTH_SIGNALS)
        for m in auth_candidates
    )

    account_gone_reason = ""
    if not auth_failed:
        for m in walk_level:
            reason = _match_account_gone(m.lower())
            if reason:
                account_gone_reason = m.strip()[:200] or reason
                break

    return auth_failed, account_gone_reason, incomplete_reason


class _YtdlpLogger:
    _EXPECTED_PHOTO_MESSAGES = (
        "no video formats found",
        "requested format is not available",
    )

    def __init__(self):
        self.errors: list[str] = []
        self.last_success_len: int | None = None

    @classmethod
    def _is_expected_photo_message(cls, msg: str) -> bool:
        lower = msg.lower()
        return any(fragment in lower for fragment in cls._EXPECTED_PHOTO_MESSAGES)

    def debug(self,   msg: str):
        if not msg.startswith("[debug]"):
            log.debug("yt-dlp: %s", msg)
    def warning(self, msg: str):
        if self._is_expected_photo_message(msg):
            log.debug("yt-dlp: TikTok photo post delegated to gallery-dl: %s", msg)
        else:
            log.warning("yt-dlp: %s", msg)
    def error(self, msg: str):
        if self._is_expected_photo_message(msg):
            log.debug("yt-dlp: TikTok photo post delegated to gallery-dl: %s", msg)
        else:
            self.errors.append(msg)
            log.error("yt-dlp: %s", msg)


# ══════════════════════════════════════════════════════════════════════════════
#  Instagram — gallery-dl Python API (posts + reels)
# ══════════════════════════════════════════════════════════════════════════════

class InstagramPlatform(Platform):
    """
    Downloads Instagram media via gallery-dl with cookies.txt auth.

    Why gallery-dl (and not yt-dlp): IG support is unified — posts and
    reels under one extractor with per-subcategory routing. yt-dlp's IG
    extractor is video-only and flakier for carousels.

    Why posts+reels by default (not stories/highlights):
      - Smaller surface area = lower ban risk.
      - Stories disappear; their checkpointing logic would be its own
        special case ("don't fail just because the story expired").
      - INSTAGRAM_INCLUDE lets you opt into more later if you accept it.
    """
    name = "instagram"

    AUTH_COOKIES = {"sessionid", "csrftoken", "ds_user_id"}

    # A dead/challenged IG session makes gallery-dl report EVERY profile as
    # "could not be found" while raising nothing — the archiver then silently
    # harvests zero for days (this bit us 2026-07-22). Guard: count users in a
    # run that come back not-found AND empty; once N in a row do, escalate to
    # an AuthError so the circuit breaker PAUSES Instagram (never retires
    # anyone — that stays the account_gone path's job). N is high enough that a
    # handful of genuinely-deleted users won't trip it. Override with
    # $IG_SESSION_DEATH_THRESHOLD.
    _SESSION_DEATH_THRESHOLD = int(
        os.environ.get("IG_SESSION_DEATH_THRESHOLD", "5"))
    _SESSION_DEATH_HINT = (
        "The sessionid is likely invalidated by a challenge/bot-flag "
        "(cookie expiry is not the signal). Refresh cookies/instagram.txt "
        "and clear any pending IG checkpoint before resuming."
    )

    def __init__(self, config: "Config"):
        super().__init__(config)
        assert config.instagram is not None, \
            "InstagramPlatform requires Config.instagram to be set"
        self.ig_cfg: InstagramConfig = config.instagram

    @property
    def users(self) -> tuple[str, ...]:
        return self.ig_cfg.users

    def health_check(self) -> HealthStatus:
        return _cookies_file_health(self.ig_cfg.cookies_file, self.AUTH_COOKIES)

    def maybe_refresh_stale_cookies(self) -> None:
        _maybe_refresh_stale_cookies(
            self.ig_cfg, "instagram.com", self.AUTH_COOKIES)

    def attempt_recovery(self) -> bool:
        if not self.ig_cfg.firefox_profile:
            log.error(
                "Instagram cookies unhealthy and no FIREFOX_PROFILE set — "
                "can't auto-recover. Set FIREFOX_PROFILE in .env or "
                "manually refresh %s.", self.ig_cfg.cookies_file,
            )
            return False
        try:
            from .cookies import refresh_for_domain
            n = refresh_for_domain(
                domain           = "instagram.com",
                profile_name     = self.ig_cfg.firefox_profile,
                output_path      = self.ig_cfg.cookies_file,
                required_cookies = self.AUTH_COOKIES,
            )
            log.info("  Cookie auto-refresh: %d cookies → %s",
                     n, self.ig_cfg.cookies_file)
            return True
        except Exception as e:
            log.error("  Cookie refresh failed: %s", e)
            return False

    def archive_path(self, username: str) -> Path:
        d = Path(self.config.state_dir) / "gallery_dl" / self.name
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{username}_archive.sqlite3"

    def seed_archive(self, username: str, entries: Iterable[str]) -> int:
        return _seed_gallery_dl_sqlite(self.archive_path(username), entries)

    def inter_user_delay(self) -> float:
        if getattr(self.ig_cfg, "download_mode", "gallery-dl") == "hybrid":
            return random.uniform(15.0, 45.0)
        p = self.ig_cfg.pacing
        return random.uniform(p.user_gap_min, p.user_gap_max)

    @property
    def quiet_hours(self) -> tuple[int, int] | None:
        return self.ig_cfg.pacing.quiet_hours

    def stories_inter_user_delay(self) -> float:
        """Shorter between-user gap for the stories fast lane — a story sweep
        touches many friends and must finish well inside the 24h window, so it
        uses its own (tighter) gap while KEEPING the cautious per-request pacing."""
        return random.uniform(self.ig_cfg.stories_user_gap_min,
                              self.ig_cfg.stories_user_gap_max)

    def download(self, username: str, db: "ItemStore") -> int:
        """Heavy pass: the configured posts/reels include, incremental via
        date-min. Time-insensitive, so it runs at the slow IG pacing."""
        self.last_incomplete = ""
        date_min_ts = _compute_date_min(db, self.name, username, slack_days=1)
        _open_walk(db, self.name, username, date_min_ts)
        if date_min_ts:
            log.info("  Incremental: date-min=%s", _ts_to_date_str(date_min_ts))
        else:
            log.info("  First run: fetching all %s for @%s",
                     self.ig_cfg.include, username)
        return self._download_impl(username, db, include=self.ig_cfg.include,
                                   date_min_ts=date_min_ts, label="posts/reels")

    def download_stories(self, username: str, db: "ItemStore") -> int:
        """Fast lane: stories only, NO date-min (stories are all <24h; the
        extractor archive dedups within their life). Deliberately does not
        advance the posts/reels incremental checkpoints — the orchestrator's
        stories pass skips those — so the two lanes never interfere."""
        log.info("  stories → @%s", username)
        return self._download_impl(username, db, include="stories",
                                   date_min_ts=None, label="stories")

    def _download_hybrid(self, username: str, db: "ItemStore", user_dir: Path,
                         before: set[Path], date_min_ts: int | None) -> int:
        from core import now_iso
        from .ig_playwright import (
            IgAccountGoneError,
            IgAuthError,
            IgRateLimitError,
            download_user_hybrid,
        )

        abort_after = (
            min(self.ig_cfg.pacing.abort_after, 6)
            if self.ig_cfg.pacing.abort_after > 0
            else 6
        )
        try:
            res = download_user_hybrid(
                username=username,
                user_dir=user_dir,
                archive_path=self.archive_path(username),
                cookies_file=self.ig_cfg.cookies_file,
                browser=self.ig_cfg.browser,
                include=self.ig_cfg.include,
                date_min_ts=date_min_ts,
                abort_after=abort_after,
                required_cookies=self.AUTH_COOKIES,
            )
        except IgAuthError as e:
            raise AuthError(str(e)) from e
        except IgAccountGoneError as e:
            raise AccountGoneError(str(e)) from e
        except IgRateLimitError as e:
            raise RuntimeError(str(e)) from e

        if res.cookies_refreshed:
            try:
                db.meta_set("instagram_last_cookie_refresh", now_iso())
            except Exception as e:
                log.warning("  Failed to record IG cookie refresh timestamp: %s", e)

        new = _register_new_files(self.name, username, user_dir, before, db)
        if res.not_found:
            self.last_incomplete = "profile not found"
        self._record_notfound_outcome(res.not_found, new)
        return new

    def _download_impl(self, username: str, db: "ItemStore", *,
                       include: str, date_min_ts: int | None,
                       label: str) -> int:
        user_dir = self.download_root(username)
        before   = _snapshot_media_files(user_dir)
        if (label == "posts/reels"
                and getattr(self.ig_cfg, "download_mode", "gallery-dl") == "hybrid"):
            return self._download_hybrid(username, db, user_dir, before, date_min_ts)

        import gallery_dl.config
        import gallery_dl.job
        import gallery_dl.exception

        pace     = self.ig_cfg.pacing

        # Per-subcategory filename — `{post_shortcode}_{num}` keeps carousel
        # images uniquely named AND parseable by identity.resolve. `media_id`
        # is a fallback for any item lacking a shortcode (some story media).
        ig_filename = "{date:%Y%m%d}_{post_shortcode|media_id}_{num}.{extension}"

        extractor_cfg: dict = {
            "cookies":        self.ig_cfg.cookies_file,
            # Present as the browser that minted the session cookie (Firefox by
            # default): sets a matching User-Agent AND TLS cipher order, so the
            # replayed sessionid doesn't read as a script driving a stolen
            # session — the primary bot signal after request rate.
            "browser":        self.ig_cfg.browser,
            "include":        include,
            "videos":         True,
            "previews":       False,
            "filename":       ig_filename,
            "directory":      [self.name, username],
            "base-directory": self.config.output_dir,
            "archive":        str(self.archive_path(username)),
            "mtime":          False,
            # IG bans aggressively — pace it from its OWN Pacing block (see
            # config._IG_PACING_DEFAULTS), decoupled from the global SLEEP_*.
            #   sleep-request : random gap between API calls (the key knob)
            #   sleep         : extra jittered gap before each file download
            #   sleep-429     : hard back-off when IG returns HTTP 429. Without
            #                   this, `retries` would hammer straight into the
            #                   rate-limit wall — the fast path to a disable.
            #   retries       : kept low ON PURPOSE; sleep-429 does the waiting.
            "sleep-request": [pace.sleep_request_min, pace.sleep_request_max],
            "sleep":         [pace.sleep_min, pace.sleep_max],
            "sleep-429":     pace.sleep_429,
            "retries":       pace.retries,
        }
        if date_min_ts:
            extractor_cfg["date-min"] = date_min_ts
            # NOTE: no `skip=abort` here (unlike XPlatform). Measured IG steady-
            # state passes finish in ~2 min even at 0 new — IG has no second
            # /with_replies walk and doesn't waste time paging past its frontier,
            # so the early-stop buys nothing here while changing walk-termination
            # on the most ban-sensitive platform. The `abort_after` knob still
            # exists on the IG Pacing block as a one-line opt-in if that ever
            # changes (set INSTAGRAM_ABORT_AFTER + add the skip line back).

        detector = _ExtractorErrorDetector(auth_signals=(
            "AuthRequired", "AuthenticationError",
            "login_required", "challenge_required",
            "checkpoint_required",
            "401", "403",
        ))
        url = f"https://www.instagram.com/{username}/"
        log.info("  gallery-dl → @%s [%s]", username, label)

        # Serialize the global-config critical section (see _GDL_LOCK). Held for
        # this one user's job only; released before the caller's inter-user gap.
        with _GDL_LOCK:
            gallery_dl.config.clear()
            for key, value in extractor_cfg.items():
                gallery_dl.config.set(("extractor", "instagram"), key, value)

            with _sniff_extractor_logs(detector, "instagram"):
                try:
                    job = gallery_dl.job.DownloadJob(url)
                    status = job.run()
                    if status and label == "posts/reels":
                        self.last_incomplete = f"gallery-dl exited with status {status}"[:160]
                except gallery_dl.exception.AuthenticationError as e:
                    detector.auth_failed = True
                    log.error("  gallery-dl auth error: %s", e)
                except Exception as e:
                    if type(e).__name__ == "NotFoundError":
                        detector.account_gone = True
                        detector.gone_reason = str(e).strip()[:200] or "profile not found"
                    else:
                        detector.note(str(e))
                        if label == "posts/reels":
                            self.last_incomplete = (str(e).strip() or type(e).__name__)[:160]
                    log.error("  gallery-dl error for @%s: %s", username, e)

        # Auth/challenge is recoverable → never retire on it.
        if detector.auth_failed:
            raise AuthError(
                "Instagram cookies appear expired or the account is challenged "
                "(checkpoint/2FA). Open Firefox → instagram.com, clear any "
                "pending verification, then re-run."
            )
        if detector.account_gone:
            raise AccountGoneError(detector.gone_reason or "account not found")

        new = _register_new_files(self.name, username, user_dir, before, db)

        # Session-death detection (heavy pass only — the stories lane has its
        # own short-lived content and isn't a reliable signal). A dead IG
        # session makes gallery-dl report "could not be found" for every
        # profile without raising; count a run of such empty users and, at the
        # threshold, raise AuthError so the circuit breaker pauses IG instead
        # of silently spinning for days. A user that returns media clears the
        # counter — one or two genuinely-deleted accounts won't escalate.
        if label == "posts/reels":
            self._record_notfound_outcome(detector.not_found, new)

        return new


# ── Checkpoint helpers (shared across platforms) ──────────────────────────────

def _parse_open_walk(raw: str | None) -> tuple[int | None, int] | None:
    if not raw:
        return None
    parts = raw.split(":")
    if len(parts) != 2:
        return None
    try:
        cutoff = int(parts[0]) if parts[0] != "" else None
        count = int(parts[1])
    except ValueError:
        return None
    if count < 0:
        return None
    return cutoff, count


def _open_walk(db: "ItemStore", platform: str, username: str,
               cutoff: int | None) -> int:
    """Record an open walk before starting and return its prior open count.

    Written before walking so a crash also leaves it open; holds the cutoff
    because newest posts are sent first and would otherwise move it past
    unfetched ones.
    """
    key = open_walk_key(platform, username)
    entry = _parse_open_walk(db.meta_get(key))
    prior = entry[1] if entry else 0
    raw_cutoff = "" if cutoff is None else str(cutoff)
    db.meta_set(key, f"{raw_cutoff}:{prior + 1}")
    return prior


def _give_back_walk(db: "ItemStore", platform: str, username: str) -> None:
    """Return this attempt's count without clearing the marker.

    The marker stays open at the same cutoff; only the count drops back to
    the prior value. It never drops below 1: count 0 would make the next
    incremental walk see prior_open == 0, re-enable early stop, and skip
    the gap that still needs fetching.
    """
    key = open_walk_key(platform, username)
    entry = _parse_open_walk(db.meta_get(key))
    if entry is None:
        return
    cutoff, count = entry
    raw_cutoff = "" if cutoff is None else str(cutoff)
    db.meta_set(key, f"{raw_cutoff}:{max(1, count - 1)}")


def close_walk(db: "ItemStore", platform: str, username: str) -> None:
    """Clear any open walk marker after a walk finishes cleanly."""
    key = open_walk_key(platform, username)
    raw = db.meta_get(key)
    if raw:
        db.meta_set(key, "")


def _compute_date_min(db: "ItemStore", platform: str, username: str,
                      slack_days: int = 1) -> int | None:
    """
    Compute a Unix timestamp `date-min` for the next extractor call.

    Strategy:
      1. Prefer `MAX(upload_date WHERE status='sent')` — the actual
         frontier of confirmed-archived content. This is what makes
         incremental work even with `delete_after_upload=true`.
      2. Fall back to `last_run_utc` if there's no completed upload yet.
      3. Apply slack_days as a safety subtraction (covers timezone slop
         and posts edited late in a day).
      4. Clamp to any active open walk's stored cutoff so an incomplete
         walk's older posts are not skipped.

    Returns None on first-ever run (no DB knowledge of this user) AND whenever
    the user is flagged as needing a full-history walk — a freshly added user,
    or one re-armed via `run --full-history`. In both cases a None cutoff makes
    the extractor traverse the entire timeline; its own archive (sqlite) still
    skips every post already downloaded, so only missing old content arrives.
    """
    if db.needs_full_history(platform, username):
        return None

    computed: int | None = None
    floor_str = db.max_sent_upload_date(platform, username)
    if floor_str:
        try:
            dt = _date_str_to_datetime(floor_str)
            cutoff = dt - timedelta(days=slack_days)
            computed = int(cutoff.timestamp())
        except ValueError:
            pass  # fall through to last_run

    if computed is None:
        last_run = db.get_last_run(platform, username)
        if last_run:
            cutoff = last_run - timedelta(days=slack_days)
            ts = (cutoff.replace(tzinfo=timezone.utc).timestamp()
                  if cutoff.tzinfo is None else cutoff.timestamp())
            computed = int(ts)

    open_entry = _parse_open_walk(db.meta_get(open_walk_key(platform, username)))
    if open_entry is not None and open_entry[0] is not None:
        open_cutoff = open_entry[0]
        return open_cutoff if computed is None else min(computed, open_cutoff)

    return computed


def _ts_to_date_str(ts: int) -> str:
    from datetime import datetime as _dt
    return _dt.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d")


def _date_str_to_datetime(s: str):
    from datetime import datetime as _dt
    return _dt.strptime(s, "%Y%m%d").replace(tzinfo=timezone.utc)


# ── Shared registration helper ────────────────────────────────────────────────

def _register_new_files(
    platform: str,
    username: str,
    user_dir: Path,
    before:   set[Path],
    db:       "ItemStore",
) -> int:
    """
    Diff before/after, register new files in DB. Delegates to the
    identity resolver so we use the SAME identifier logic as reconcile.
    Returns count of NEW files registered.
    """
    from core import identity
    from core.hashing import full_hash

    after = _snapshot_media_files(user_dir)
    new_files = sorted(after - before)

    added = 0
    for f in new_files:
        try:
            size = f.stat().st_size
        except OSError:
            log.warning("  Skipping vanished file: %s", f)
            continue
        if size < 100:
            log.warning("  Skipping tiny file (%d bytes): %s", size, f.name)
            try: f.unlink()
            except OSError: pass
            continue

        ident = identity.resolve(f)
        inserted = db.add_item(
            source          = "archiver",
            platform        = platform,
            username        = username,
            identifier      = ident.identifier,
            file_path       = str(f),
            upload_date     = ident.upload_date,
            file_size_bytes = size,
            title           = ident.title,
            priority        = 10,
            # Stamp the content hash so the dispatcher's global dedup guarantee
            # covers platform downloads too. The file was just written, so it's
            # warm in cache — the hash is cheap.
            content_hash    = full_hash(f),
        )
        if inserted:
            added += 1
            log.info("  + %s (%.1f MB)", f.name, size / 1_048_576)
    log.info("  Download done: @%s — %d new file(s)", username, added)
    return added
