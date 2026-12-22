"""
ops.health
──────────
Standalone health check for the archiver-suite services. Imports NOTHING
from dispatcher / recorder / archiver — it only reads their on-disk
artifacts and OS process state. This keeps
ops installable and runnable even if one of the services is broken or
uninstalled.

Liveness source of truth is launchd when a job is managed there. For manual
foreground workers, fall back to the process table. Self-written pid files are
not used for liveness because they go stale on hard kills.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    from core import db_path as _core_db_path
except ModuleNotFoundError:
    _this_dir = Path(__file__).resolve()
    _repo_root = _this_dir.parents[2]
    _core_pkg = _repo_root / "core"
    if _core_pkg.is_dir():
        sys.path.insert(0, str(_core_pkg))
    from core import db_path as _core_db_path

# core is now importable (installed, or path-injected above). The shared
# heartbeat reader gives ops the SAME liveness/staleness semantics the workers
# write with, so the rules can't drift between writer and monitor. Still no
# *worker* package imported — core is the shared library.
from core import heartbeat as _heartbeat
from core import paths as _paths
from core.platform import service as _service
from core.platform import process as _process
from core.store import RECORDER_MISSING_KEY, RECORDER_MISSING_WINDOW

# Single source of truth: one DB for the whole suite. ops still imports no
# *service* package (dispatcher/recorder/archiver) — it only borrows the
# canonical DB path from the shared `core` library so the location isn't
# duplicated here and can't drift from what the services actually write.
# Cross-process artifact locations come from core.paths (the single source the
# WORKERS write to), so the monitor can't drift from the writers. ops still
# imports no *worker* package — core is the shared library.
SUITE_DB      = _core_db_path()
RECORDER_PID  = _paths.recorder_pid()
TIKTOK_LOCK   = _paths.tiktok_lock()
# Upload-progress heartbeat written by the dispatcher's send strategy
# (dispatcher/progress.py), read with the same staleness rules via core.heartbeat.
PROGRESS_FILE = _paths.dispatcher_progress()
PROGRESS_STALE_S = 30.0
# Phase heartbeat written by `archiver loop` (archiver/loop_state.py): tells us
# whether the archiver is mid-scan or resting between cycles. No staleness window
# (a rest phase legitimately lasts hours); the writer-pid liveness check is what
# guards against a stale file.
ARCHIVER_LOOP_FILE = _paths.archiver_loop()
# Stories fast-lane heartbeat written by the loop's stories-sweeper
# (archiver/loop_state.py). Its OWN file so a stories pass and a heavy scan can
# both be 'running' at once. Same read-the-artifact pattern: ops imports no
# worker package, just the shared path + heartbeat reader from core.
ARCHIVER_STORIES_FILE = _paths.archiver_stories()

LABELS = {
    "dispatcher": "com.duy.dispatcher",
    "recorder":   "com.duy.recorder",
    "archiver":   "com.duy.archiver",
    "bot":        "com.duy.bot",
}


# ── data-refresh memoization (ops watch) ────────────────────────────────────
# `ops watch` renders many frames per second for animation, but the DB counts /
# task-scheduler states it draws only need refreshing every couple of seconds.
# One-shot `ops health` keeps TTL 0 (every probe fresh). The process-table
# probe has its own memo inside core.platform.process, so it is not wrapped.

_DATA_TTL = 0.0


def set_data_ttl(seconds: float) -> None:
    """Called by `ops watch` so data probes are reused across animation frames."""
    global _DATA_TTL
    _DATA_TTL = max(0.0, seconds)


def _memo(min_ttl: float = 0.0):
    """TTL-memoize a zero/positional-arg probe. Effective TTL is the larger of
    `min_ttl` and the watch-set _DATA_TTL, so slow-moving facts (service
    definitions, archive volume) can refresh even less often than the data."""
    def deco(fn):
        cache: dict[tuple, tuple[float, object]] = {}

        @functools.wraps(fn)
        def wrap(*a):
            ttl = max(min_ttl, _DATA_TTL)
            if ttl <= 0:
                return fn(*a)
            now = time.time()
            hit = cache.get(a)
            if hit is not None and now - hit[0] < ttl:
                return hit[1]
            val = fn(*a)
            cache[a] = (now, val)
            return val
        return wrap
    return deco


# ── service / process liveness ─────────────────────────────────────────────
# The OS-specifics (systemd vs launchd; ps vs process snapshots) live in
# core.platform; ops just asks for a managed pid, then falls back to finding the
# worker in the process table.

@_memo(min_ttl=15.0)          # service definitions change rarely; spare the spawns
def job_state(name: str) -> str | None:
    """'running' | 'enabled' | 'disabled' | None (not installed) for the
    worker's service-manager job. Drives the ownership tag and the
    self-healing warnings (a disabled task, a manual run with no
    crash-restart protection)."""
    return _service.job_state(LABELS[name])


def _recorder_pidfile_pid() -> int | None:
    """The recorder's pidfile (core.paths.recorder_pid) is the single shared
    slot both `recorder start` (daemon) and `recorder record --user X`
    (manual one-shot) write their own pid into, whichever currently owns it —
    read it directly instead of scanning the process table by argv.

    This matters because `recorder record` calls `ops unload recorder` on
    ITSELF as a self-cleanup step, before it has written its own pid to this
    file (see recorder.cli.cmd_record) — at that exact moment an argv scan
    for "recorder ... record" can match the CALLING process (it's alive in
    the table with that argv too), not just a genuine leftover orphan, and
    SIGTERM it before it ever installs its own signal handler. The pidfile
    has no such race: it still names the PREVIOUS owner until the new
    process explicitly claims it. (Caught live 2026-09-19: a real `/record`
    command killed itself this way — see AGENTS.md.)"""
    try:
        pid = int(_paths.recorder_pid().read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if _process.pid_alive(pid) else None


def _argv_pid(name: str) -> int | None:
    """Find a worker in the process table by its argv, independent of the
    service manager. Not used for the recorder — see _recorder_pidfile_pid.
    For "bot", matches argv ["ops", "bot"]."""
    if name == "recorder":
        return _recorder_pidfile_pid()
    if name == "archiver":
        return _process.find_worker_pid(name, "loop")
    if name == "bot":
        return _process.find_worker_pid("ops", "bot")
    return _process.find_worker_pid(name, "start")


def worker_pid(name: str) -> tuple[int | None, str]:
    """Return a worker PID and whether the service manager or a shell owns it.
    When the service manager reports no PID, ownership is decided by the job
    state: a live argv-matched process while the job reports 'running' counts
    as the service's."""
    managed = _service.running_pid(LABELS[name])
    if managed is not None:
        return managed, "service"
    pid = _argv_pid(name)
    if pid is not None and job_state(name) == "running":
        return pid, "service"
    return pid, "foreground"


def foreground_pid(name: str) -> int | None:
    """Like worker_pid, but for callers that need a PID they can safely kill
    right now — e.g. `ops unload`, right after it has just disabled the
    service itself. Skips `job_state`'s 15s memo entirely (a value cached
    moments before an unload can still read "running" immediately after, see
    the 2026-09-19 orphaned-recorder-process fix in AGENTS.md) and instead
    re-checks `_service.running_pid` live: if the service manager genuinely
    isn't running this worker right now, any argv-matched pid found is by
    definition not the service's own."""
    if _service.running_pid(LABELS[name]) is not None:
        return None
    return _argv_pid(name)


def proc_stats(pid: int) -> str | None:
    """'up 1:10:15, cpu 10.6%, mem 110MB', or None if the process vanished.
    OS-specific probe lives in core.platform.process."""
    return _process.proc_stats(pid)


# ── DB queries (read-only) ─────────────────────────────────────────────────

def _iso_utc_ago(hours: float) -> str:
    """Cutoff timestamp in the exact ISO-8601-Z format the workers store
    (string comparison only works when both sides share one format)."""
    from datetime import timedelta
    dt = datetime.now(timezone.utc) - timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@_memo()
def dispatcher_details() -> dict | None:
    """What the drain is DOING, not just that it exists: recent throughput,
    the in-flight claim (who/how big/how long — a multi-GB album legitimately
    holds 'sending' for an hour), and the newest failure."""
    conn = _connect_ro(SUITE_DB)
    if conn is None:
        return None
    try:
        sent_1h = conn.execute(
            "SELECT COUNT(*) AS n FROM items WHERE status='sent' AND sent_at > ?",
            (_iso_utc_ago(1),)).fetchone()["n"]
        sent_24h = conn.execute(
            "SELECT COUNT(*) AS n FROM items WHERE status='sent' AND sent_at > ?",
            (_iso_utc_ago(24),)).fetchone()["n"]
        inflight = conn.execute(
            "SELECT username, platform, source, claimed_at, file_path "
            "FROM items WHERE status='sending' ORDER BY claimed_at",
        ).fetchall()
        in_bytes = 0
        for r in inflight:
            try:
                in_bytes += Path(r["file_path"]).stat().st_size
            except OSError:
                pass
        last_fail = conn.execute(
            "SELECT last_error FROM items WHERE status='failed' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        return {
            "sent_1h":  sent_1h,
            "sent_24h": sent_24h,
            "inflight": [dict(r) for r in inflight],
            "inflight_bytes": in_bytes,
            "last_fail": last_fail["last_error"] if last_fail else None,
        }
    except sqlite3.Error:
        return None
    finally:
        conn.close()


@_memo()
def recorder_details() -> dict | None:
    """Recorder activity via its rows in the shared table (ops deliberately
    has no IPC with the recorder)."""
    conn = _connect_ro(SUITE_DB)
    if conn is None:
        return None
    try:
        last = conn.execute(
            "SELECT MAX(discovered_at) AS m FROM items WHERE source='recorder'"
        ).fetchone()["m"]
        n24 = conn.execute(
            "SELECT COUNT(*) AS n FROM items WHERE source='recorder' "
            "AND discovered_at > ?", (_iso_utc_ago(24),)).fetchone()["n"]
        return {"last_enqueue": last, "enqueued_24h": n24}
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def tiktok_lock_info() -> dict | None:
    """Parse the TikTok recording lockfile as a plain artifact: it names who is
    being recorded right now and since when. The in-progress recording isn't in
    the items table until it finishes, so this lockfile is the ONLY live source
    of the current user. None when the file is absent or unreadable; an older
    recorder's lock may lack the 'username' key (handled by the caller)."""
    import json
    try:
        data = json.loads(TIKTOK_LOCK.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@_memo()
def archiver_details() -> dict | None:
    """Archiver activity: discoveries landing in the table + busiest
    pending platforms (where the backlog actually sits)."""
    conn = _connect_ro(SUITE_DB)
    if conn is None:
        return None
    try:
        n24 = conn.execute(
            "SELECT COUNT(*) AS n FROM items WHERE source='archiver' "
            "AND discovered_at > ?", (_iso_utc_ago(24),)).fetchone()["n"]
        top = conn.execute(
            "SELECT platform, COUNT(*) AS n FROM items "
            "WHERE status='pending' GROUP BY platform ORDER BY n DESC LIMIT 3",
        ).fetchall()
        return {
            "discovered_24h": n24,
            "top_pending": [(r["platform"], r["n"]) for r in top],
        }
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def upload_progress_fields() -> dict | None:
    """Structured live-upload state from the dispatcher's heartbeat file, or None
    when idle/stale/writer-dead. Returns name (+ batch tag), the 0..1 fraction
    complete, and a human transfer detail (bytes · rate · ETA) — the renderer
    turns the fraction into a progress bar."""
    p = _heartbeat.read_live(
        PROGRESS_FILE, stale_after_s=PROGRESS_STALE_S,
        validate=lambda d: "sent" in d and "total" in d,
    )
    if p is None:
        return None
    sent, total = p["sent"], p["total"]
    frac = (sent / total) if total else 0.0
    # unit='files' → Telethon's native-album callback counts completed files,
    # not bytes; render '3/9 files' (+ file-paced ETA) instead of '3B/9B'.
    files = p.get("unit") == "files"
    elapsed = p.get("updated_at", 0) - p.get("started_at", 0)
    if files:
        bits = []
        if elapsed >= 1.0 and sent > 0 and total > sent:
            rate = sent / elapsed  # files/s
            if rate > 0:
                eta = int((total - sent) / rate)
                bits.append(f"ETA {eta // 60}m{eta % 60:02d}s" if eta >= 60
                            else f"ETA {eta}s")
    else:
        bits = [f"{_human_bytes(sent)}/{_human_bytes(total)}"]
        if elapsed >= 1.0 and sent > 0:
            rate = sent / elapsed
            bits.append(f"{_human_bytes(rate)}/s")
            if rate > 0 and total >= sent:
                eta = int((total - sent) / rate)
                bits.append(f"ETA {eta // 60}m{eta % 60:02d}s" if eta >= 60
                            else f"ETA {eta}s")
    return {"name": Path(p["file"]).name + _batch_tag(p),
            "frac": frac, "detail": " · ".join(bits)}


def _batch_tag(p: dict) -> str:
    """Album context tag. unit='files' counts COMPLETED files, so the in-flight
    item is sent+1 → '[file 4/9]' rather than a positionless '[album of 9]'."""
    total = p.get("batch_total")
    if not total or total <= 1:
        return ""
    if p.get("unit") == "files":
        pos = min(p["sent"] + 1, total) if p.get("sent", 0) < total else total
        return f" [file {pos}/{total}]"
    if p.get("batch_pos"):
        return f" [file {p['batch_pos']}/{total}]"
    return f" [album of {total}]"


def _human_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024
    return f"{n}B"

def _connect_ro(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    try:
        # mode=ro (NOT immutable=1 — the DB has live writers, and immutable
        # would skip the WAL and read torn state): WAL lets this reader run
        # concurrently with the workers' writes.
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


@_memo()
def dispatcher_queue_counts() -> dict[str, int] | None:
    conn = _connect_ro(SUITE_DB)
    if conn is None:
        return None
    try:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM items GROUP BY status"
        ).fetchall()
        return {r["status"]: r["n"] for r in rows}
    except sqlite3.Error:
        return None
    finally:
        conn.close()


@_memo()
def drain_eta_fields(window_minutes: int = 60) -> dict | None:
    """Upload-drain ETA from observed throughput: bytes sent in the trailing
    window vs bytes still pending+sending. Same math as ItemStore.drain_eta
    but read-only against the DB artifact (ops imports no worker package).
    None when the DB is unreadable; eta_seconds None when nothing was sent in
    the window (no rate → "n/a", never a guess)."""
    conn = _connect_ro(SUITE_DB)
    if conn is None:
        return None
    try:
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(minutes=window_minutes)
                  ).strftime("%Y-%m-%dT%H:%M:%SZ")
        sent = conn.execute(
            """SELECT COUNT(*) AS n, COALESCE(SUM(file_size_bytes),0) AS b,
                      MIN(sent_at) AS first
               FROM items WHERE status='sent' AND sent_at >= ?""",
            (cutoff,),
        ).fetchone()
        rem = conn.execute(
            """SELECT COUNT(*) AS n, COALESCE(SUM(file_size_bytes),0) AS b
               FROM items WHERE status IN ('pending','sending')""",
        ).fetchone()
        rate_bps = eta = None
        if sent["n"] and sent["first"]:
            try:
                first = datetime.strptime(
                    sent["first"], "%Y-%m-%dT%H:%M:%SZ"
                ).replace(tzinfo=timezone.utc)
                span = max(
                    60.0,
                    (datetime.now(timezone.utc) - first).total_seconds())
            except ValueError:
                span = window_minutes * 60.0
            if rem["n"]:
                if sent["b"] and rem["b"]:
                    rate_bps = sent["b"] / span
                    eta = rem["b"] / rate_bps
                else:
                    eta = rem["n"] / (sent["n"] / span)
            else:
                eta = 0.0
        return {"remaining_files": rem["n"], "remaining_bytes": rem["b"],
                "rate_bps": rate_bps, "eta_seconds": eta,
                "window_minutes": window_minutes}
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _humanize_eta(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    s = int(seconds)
    if s < 60:
        return f"~{s}s"
    if s < 3600:
        return f"~{s // 60}m"
    if s < 86400:
        return f"~{s // 3600}h {s % 3600 // 60}m"
    return f"~{s // 86400}d {s % 86400 // 3600}h"


@_memo()
def queue_health() -> dict | None:
    """Early-warning signals the counts alone don't show: how long the oldest
    pending row has waited, whether anything is wedged in 'sending', how many
    unsent rows are invisible to the dedup guarantee (NULL content_hash),
    the age of the oldest pending recorder row, and any missing recorder
    files. Read-only, one query per signal."""
    conn = _connect_ro(SUITE_DB)
    if conn is None:
        return None
    try:
        oldest_pending = conn.execute(
            "SELECT MIN(discovered_at) AS m FROM items WHERE status='pending'"
        ).fetchone()["m"]
        oldest_recorder_pending = conn.execute(
            "SELECT MIN(discovered_at) AS m FROM items WHERE status='pending' AND source='recorder'"
        ).fetchone()["m"]
        oldest_sending = conn.execute(
            "SELECT MIN(claimed_at) AS m FROM items WHERE status='sending'"
        ).fetchone()["m"]
        # Sent rows are excluded because their file is usually deleted after
        # upload (unhashable), and the archiver's auto-backfill already heals
        # any sent row whose file remains.
        null_hash = conn.execute(
            "SELECT COUNT(*) AS n FROM items"
            " WHERE content_hash IS NULL AND status != 'sent'"
        ).fetchone()["n"]
        # The single best stall signal: a healthy drain keeps this fresh
        # while queue counts look identical whether draining or wedged
        # (2026-06-12: a silent TCP stall froze uploads all night — counts
        # alone showed nothing).
        last_sent = conn.execute(
            "SELECT MAX(sent_at) AS m FROM items WHERE status='sent'"
        ).fetchone()["m"]
        row = conn.execute(
            "SELECT value FROM metadata WHERE key = ?",
            (RECORDER_MISSING_KEY,),
        ).fetchone()
        recorder_missing = row["value"] if row is not None else None
        return {
            "oldest_pending": oldest_pending,
            "oldest_recorder_pending": oldest_recorder_pending,
            "oldest_sending": oldest_sending,
            "null_hash": null_hash,
            "last_sent": last_sent,
            "recorder_missing": recorder_missing,
        }
    except sqlite3.Error:
        return None
    finally:
        conn.close()


# Stall threshold for recorder queue in seconds (30 minutes)
RECORDER_STALL_THRESHOLD_SEC = 30 * 60


def recorder_stall_warning(qh: dict | None, now: datetime | None = None) -> str | None:
    """Return a warning if the oldest recorder pending exceeds the stall threshold."""
    if qh is None:
        return None
    oldest = qh.get("oldest_recorder_pending")
    if not oldest:
        return None
    if now is None:
        now = datetime.now(timezone.utc)
    try:
        ts = oldest.replace("Z", "+00:00")
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_secs = (now - dt).total_seconds()
    except (ValueError, TypeError):
        return None
    if age_secs < RECORDER_STALL_THRESHOLD_SEC:
        return None
    last_sent = qh.get("last_sent")
    last_send_str = _humanize_age(last_sent) if last_sent else "never"
    if age_secs < 3600:
        waited = f"{int(age_secs // 60)}m"
    else:
        waited = f"{int(age_secs // 3600)}h"
    return f"oldest recording waiting {waited}, last send {last_send_str}"


def recorder_missing_warning(qh: dict | None, now: datetime | None = None) -> str | None:
    """Return a warning if recordings went missing within the reporting window."""
    if qh is None:
        return None
    raw = qh.get("recorder_missing")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    count = data.get("count")
    last_file = data.get("last_file")
    last_at = data.get("last_at")
    if (
        isinstance(count, bool)
        or not isinstance(count, int)
        or not isinstance(last_file, str)
        or not isinstance(last_at, str)
    ):
        return None
    if now is None:
        now = datetime.now(timezone.utc)
    try:
        ts = last_at.replace("Z", "+00:00")
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = now - dt
    except (ValueError, TypeError):
        return None
    if age > RECORDER_MISSING_WINDOW:
        return None
    return f"{count} recording(s) missing before upload, last {last_file} {_humanize_age(last_at)}"


@_memo(min_ttl=60.0)
def archive_volume_path(kind: str = "any") -> str | None:
    """A path ON the archive volume, so disk-free is measured where the files
    actually live (often an external drive) instead of on /. Derived from the
    file_path of recent items — ops deliberately reads no worker config.

    `kind` selects which storage root to sample, mirroring the two-root split
    (OUTPUT_DIR vs ROUTES_DIR):
      • "output"  — platform/library media (no chat_id → lives under OUTPUT_DIR)
      • "routes"  — chat_id route-folder items (→ live under ROUTES_DIR)
      • "any"     — the newest item of either class (legacy single-tree probe)
    In a single-tree layout (ROUTES_DIR unset ⇒ = OUTPUT_DIR) both kinds resolve
    to the same volume; callers dedupe with _same_volume.

    Walk back through recent rows rather than trusting the single newest one:
    recordings stage under records/<user>/ and that dir is cleaned up after
    the converted upload, so the newest row often points at a vanished path.
    Skip those and land on the first parent that still exists.

    Rows can legitimately be ABSENT for a whole kind: chat_id (route) rows are
    ship-and-delete (core.ItemStore.delete), so a drained routes queue leaves
    ZERO sampleable rows and the two-root gauge would silently collapse to one.
    Fall back to the root path named in the suite .env (sibling of the DB) —
    still no worker *package* imported, just the same on-disk artifact the
    workers read their config from."""
    conn = _connect_ro(SUITE_DB)
    if conn is not None:
        where = {
            "output": "WHERE chat_id IS NULL",
            "routes": "WHERE chat_id IS NOT NULL",
        }.get(kind, "")
        try:
            for row in conn.execute(
                f"SELECT file_path FROM items {where} ORDER BY id DESC LIMIT 50"
            ):
                if not row["file_path"]:
                    continue
                parent = Path(row["file_path"]).parent
                if parent.exists():
                    return str(parent)
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    return _env_root(kind)


def _env_root(kind: str) -> str | None:
    """The storage root the suite .env declares for `kind`, if it exists on
    disk. `routes` falls back to OUTPUT_DIR when ROUTES_DIR is unset (the
    single-tree layout, where they coincide — callers' _same_volume dedupe
    then collapses the pair to one gauge, as before)."""
    env_file = Path(SUITE_DB).parent / ".env"
    try:
        text = env_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    vals: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        vals[k.strip()] = v.strip().strip('"').strip("'")
    keys = {"output": ["OUTPUT_DIR"],
            "routes": ["ROUTES_DIR", "OUTPUT_DIR"],
            "any":    ["OUTPUT_DIR"]}.get(kind, ["OUTPUT_DIR"])
    for key in keys:
        p = vals.get(key)
        if p and Path(p).exists():
            return p
    return None


def _same_volume(a: str | None, b: str | None) -> bool:
    """True iff paths `a` and `b` sit on the same physical volume. Uses st_dev
    (drive/mount identity) so a two-root split that hasn't been physically moved
    yet — both roots still on C: — correctly collapses to one disk gauge."""
    if not a or not b:
        return False
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return a == b


def archiver_loop_phase() -> dict | None:
    """The loop's current phase ('running' a scan / 'sleeping' between loops),
    or None when the file is absent, malformed, or its writer pid is gone
    (a foreground `archiver run`, or an old loop that predates this file, has
    no heartbeat — the caller falls back to plain liveness). Mirrors the
    progress-file pattern: ops reads the artifact directly, importing nothing
    from the archiver."""
    return _heartbeat.read_live(
        ARCHIVER_LOOP_FILE,
        validate=lambda d: d.get("phase") in ("running", "sleeping"),
    )


def archiver_stories_phase() -> dict | None:
    """The stories fast-lane's current phase ('running' a pass / 'sleeping'
    until its next tick), or None when the lane is off, its file is absent, or
    the writer pid is gone. Same artifact-only read as archiver_loop_phase —
    ops imports nothing from the archiver."""
    return _heartbeat.read_live(
        ARCHIVER_STORIES_FILE,
        validate=lambda d: d.get("phase") in ("running", "sleeping"),
    )


@_memo(min_ttl=5.0)
def archiver_last_run() -> str | None:
    conn = _connect_ro(SUITE_DB)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT MAX(last_run_utc) AS m FROM checkpoints"
        ).fetchone()
        return row["m"] if row and row["m"] else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


# ── helpers ────────────────────────────────────────────────────────────────

def _humanize_age(iso_ts: str) -> str:
    """'12m ago' / '3h ago' from an ISO timestamp. Tolerates Z suffix and
    offset-naive strings."""
    try:
        ts = iso_ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        secs = (datetime.now(timezone.utc) - dt).total_seconds()
    except (ValueError, TypeError):
        return "unknown"
    if secs < 90:
        return f"{int(secs)}s ago"
    if secs < 5400:
        return f"{int(secs // 60)}m ago"
    return f"{int(secs // 3600)}h ago"


def _humanize_age_epoch(epoch: float) -> str:
    """'12m ago' / '3h ago' from a past epoch timestamp — the epoch-input twin
    of _humanize_age (which parses ISO strings from the DB)."""
    secs = time.time() - epoch
    if secs < 90:
        return f"{int(secs)}s ago"
    if secs < 5400:
        return f"{int(secs // 60)}m ago"
    return f"{int(secs // 3600)}h ago"


def _humanize_until(epoch: float) -> str:
    """'in 47m' / 'in 1h' from a future epoch timestamp; 'due now' once past.
    The countdown twin of _humanize_age, for the loop's next-run time."""
    secs = epoch - time.time()
    if secs <= 0:
        return "due now"
    if secs < 5400:
        return f"in {max(1, int(secs // 60))}m"
    return f"in {int(secs // 3600)}h"


def _disk_fields(path: str = "/") -> tuple[str, float] | None:
    """(free-space label, fraction-used 0..1) for the volume at `path`, or None
    if it can't be stat'd. The fraction drives the disk gauge."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    frac_used = (usage.total - usage.free) / usage.total if usage.total else 0.0
    return f"{usage.free / 1_000_000_000:.0f}GB free", frac_used


# ── presentation: color + bars ───────────────────────────────────────────────
# A small ANSI toolkit. Color is enabled ONLY on a real terminal (and honours
# NO_COLOR / TERM=dumb), so `ops health` piped to a log stays clean plain text
# while `ops watch` and an interactive `ops health` get the full palette. The
# box-drawing glyphs and bars are plain Unicode, so they survive even uncoloured.
#
# The gate is core.termui.color_enabled() — ONE definition suite-wide. It
# deliberately does NOT require TERM: the old `TERM not in ("", "dumb")` check
# silently monochromed the entire dashboard.
from core.termui import color_enabled as _color_enabled

_USE_COLOR = _color_enabled()
_ANSI_RE = re.compile(r"\033\[[0-9;]*m")

# 256-colour palette (widely supported; degrades to plain when color is off).
_TITLE, _RULE, _LABEL, _DIM = 81, 238, 245, 240
_TEXT, _WHITE = 252, 255
_GREEN, _AMBER, _RED, _CYAN, _BLUE = 78, 214, 203, 80, 75

_FILL, _TRACK = "█", "░"            # bar: filled cell / empty track
_PART = " ▏▎▍▌▋▊▉█"                 # 8 sub-cell steps for fractional precision


def _c(text: str, color: int, *, bold: bool = False) -> str:
    """Wrap `text` in a 256-colour SGR (and optional bold), or return it bare
    when colour is disabled."""
    if not _USE_COLOR:
        return text
    pre = ("\033[1m" if bold else "") + f"\033[38;5;{color}m"
    return f"{pre}{text}\033[0m"


def _vlen(s: str) -> int:
    """Visible width: string length minus the ANSI escapes (every glyph used
    here is single-width, so len-after-strip is the column count)."""
    return len(_ANSI_RE.sub("", s))


def _pad(s: str, width: int) -> str:
    return s + " " * max(0, width - _vlen(s))


def _bar(frac: float, width: int, color: int) -> str:
    """A horizontal gauge `width` cells wide, filled to `frac` (0..1) with
    sub-cell resolution: the boundary cell uses one of eight partial blocks, so
    62% of a 20-cell bar lands precisely instead of snapping to a whole cell."""
    frac = max(0.0, min(1.0, frac))
    exact = frac * width
    full = int(exact)
    filled = _FILL * full
    if full < width:
        step = int(round((exact - full) * 8))
        if step:
            filled += _PART[step]
    track = _TRACK * (width - _vlen(filled))
    return _c(filled, color) + _c(track, _DIM)


def _stacked_bar(segments: "list[tuple[int, int]]", width: int) -> str:
    """One bar split into proportional coloured runs — (count, colour) pairs —
    so the queue's pending/sending/sent/failed mix is legible at a glance.
    Largest-remainder apportionment fills exactly `width` cells; zero-count
    segments get none."""
    total = sum(c for c, _ in segments)
    if total <= 0:
        return _c(_TRACK * width, _DIM)
    raw = [(c / total) * width for c, _ in segments]
    alloc = [int(x) for x in raw]
    leftover = width - sum(alloc)
    # hand out remaining cells to the largest fractional parts (count>0 only)
    order = sorted((i for i, (c, _) in enumerate(segments) if c > 0),
                   key=lambda i: raw[i] - alloc[i], reverse=True)
    for i in (order * (leftover // len(order) + 1))[:leftover] if order else []:
        alloc[i] += 1
    return "".join(_c(_FILL * n, color)
                   for n, (_, color) in zip(alloc, segments) if n)


# ── report ──────────────────────────────────────────────────────────────────

# Total dashboard width, capped so it stays a tidy card on a wide terminal.
_WIDTH = 64
_BAR_W = 22
# Where a section's value column begins (after the rail + indent + label).
_RAILPAD = "     "          # rail glyph(1) + 4 spaces under it for body rows


def _gauge_color(frac_used: float) -> int:
    """Green plenty / amber tight / red critical — used for the disk gauge."""
    return _GREEN if frac_used < 0.8 else _AMBER if frac_used < 0.93 else _RED


# ── animation (ops watch) ──
# render() takes an optional frame counter. None (one-shot `ops health`) draws
# every glyph static; a counter animates a spinner on live activity and a slow
# pulse on attention states. Pure presentation — no data depends on it.

_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _spin(anim: "int | None") -> str:
    """One spinner frame, or '' when rendering statically."""
    return _SPINNER[anim % len(_SPINNER)] if anim is not None else ""


def _beat(anim: "int | None") -> bool:
    """A slow ~1 Hz on/off beat for pulsing dots. True on the 'on' phase (and
    always True when static, so one-shot output shows the bright form)."""
    return True if anim is None else (anim // 2) % 2 == 0


def _service_row(name: str, pid: "int | None", owner: str) -> "str | None":
    """Self-healing visibility: one row that says whether THIS worker survives
    a crash/reboot without a human. Silence means healthy (service-managed);
    every degraded arrangement names its own fix command."""
    state = job_state(name)
    if state is None:
        return _row("service", _c("not installed as a service — run `ops install`",
                                  _DIM))
    if state == "disabled":
        return _row("service", _c("▲ task DISABLED — no boot/crash restart  ·  "
                                  f"fix: `ops load {name}`", _AMBER))
    if pid and owner == "foreground":
        return _row("service", _c("▲ manual run — restart-on-failure inactive  ·  "
                                  f"prefer: `ops load {name}`", _AMBER))
    if not pid and state == "enabled":
        return _row("service", _c(f"task idle — start: `ops load {name}`", _AMBER))
    return None


def _section(name: str, pid: int | None, owner: str,
             rows: "list[str]") -> list[str]:
    """A worker block: a coloured status rail + header (●/name/state/vitals)
    followed by its already-formatted body rows, each carried on the rail."""
    color = _GREEN if pid else _RED
    rail = _c("▌", color)
    dot = _c("●", color)
    state = _c("running", _GREEN) if pid else _c("NOT running", _RED)
    header = f" {rail} {_c(_pad(name.upper(), 10), color, bold=True)} {dot} {state}"
    if pid:
        stats = proc_stats(pid)
        # proc_stats joins with ', '; unify on ' · ' so the whole vitals line
        # reads with one consistent separator.
        vit = f"{owner} · pid {pid}" + (
            " · " + stats.replace(", ", " · ") if stats else "")
        header += "  " + _c(vit, _DIM)
    body_rail = _c("│", color)
    out = [header]
    for r in rows:
        out.append(f" {body_rail} {r}")
    return out


def _row(label: str, value: str) -> str:
    """A `label   value` body row, label dimmed and column-aligned."""
    return f"   {_c(_pad(label, 9), _LABEL)} {value}"


def _cont(value: str) -> str:
    """A continuation row aligned under the value column (no label) — used to
    hang a progress bar beneath the line it belongs to."""
    return f"   {' ' * 9} {value}"


def _archiver_lane_rows(phase: dict, anim: "int | None") -> list[str]:
    """The lanes-mode phase rows — a header plus one continuation row per
    platform lane with its own state and `run #`."""
    lanes = phase["lanes"]
    running = sum(
        1 for lane in lanes.values() if lane.get("phase") == "running"
    )
    rows: list[str] = []
    if running:
        sc = _spin(anim)
        mark = _c(sc + " ", _CYAN) if sc else _c("◉ ", _GREEN)
        rows.append(_row(
            "phase",
            mark + _c(f"{running}/{len(lanes)} lanes scanning", _GREEN),
        ))
    else:
        wake = phase.get("wake_at")
        nxt = (_c(f"  ·  next run {_humanize_until(wake)}", _DIM)
               if wake else "")
        rows.append(_row("phase", _c("○ all lanes resting", _TEXT) + nxt))
    now = time.time()
    for p in sorted(lanes):
        lane = lanes[p]
        color = _TEXT
        if lane.get("phase") == "running":
            quiet_until = lane.get("quiet_until")
            if quiet_until is not None and quiet_until > now:
                label = f"{p}  quiet"
                color = _AMBER
                head_tail = f"  ·  resumes {_humanize_until(quiet_until)}"
            else:
                user = lane.get("user")
                label = f"{p}/@{user}" if user else f"{p}  scanning"
                since = lane.get("since")
                head_tail = (f"  ·  {_humanize_age_epoch(since)}"
                             if since else "")
        elif lane.get("phase") == "stopped":
            label = f"{p}  stopped"
            color = _RED
            since = lane.get("since")
            head_tail = (f"  ·  since {_humanize_age_epoch(since)}"
                         if since else "")
        else:
            label = f"{p}  resting"
            wake_at = lane.get("wake_at")
            head_tail = (f"  ·  next run {_humanize_until(wake_at)}"
                         if wake_at else "")
        run_n = lane.get("run_n")
        tail = head_tail + (f"  ·  run #{run_n}" if run_n else "")
        rows.append(_cont(_c(f"• {label}", color) + _c(tail, _DIM)))
    return rows


def down_services(
    live: dict[str, tuple[int | None, str]], bot_job: str | None
) -> list[str]:
    """Return names whose pid is None, with bot gated on its job state."""
    down = []
    for name, (pid, _) in live.items():
        if not pid:
            if name == "bot" and bot_job not in ("running", "enabled"):
                continue
            down.append(name)
    return down


def render(anim: "int | None" = None) -> str:
    cols = shutil.get_terminal_size((80, 24)).columns
    width = min(cols, _WIDTH)

    out: list[str] = []

    # ── header: title · live status · clock (+ spinner in watch mode) ──
    live = {n: worker_pid(n) for n in LABELS}
    down = down_services(live, job_state("bot"))
    title = _c("ARCHIVER SUITE", _TITLE, bold=True) + "  " + _c("health", _LABEL)
    spin = _spin(anim)
    clock = ((_c(spin, _CYAN) + " ") if spin else "") \
        + _c(time.strftime("%H:%M:%S"), _WHITE)
    gap = max(2, width - _vlen(title) - _vlen(clock) - 1)
    out.append(" " + title + " " * gap + clock)
    qh = queue_health()

    if down:
        # Pulse the alarm dot so a down worker is impossible to miss in watch.
        dot = _c("●", _RED, bold=True) if _beat(anim) else _c("○", _RED)
        status = dot + _c(f" {len(down)} down: {', '.join(down)}", _RED)
    else:
        warn = recorder_stall_warning(qh)
        if warn:
            dot = _c("●", _AMBER, bold=True) if _beat(anim) else _c("○", _AMBER)
            status = dot + _c(f" {warn}", _AMBER)
        else:
            status = _c("●", _GREEN) + _c(" all systems nominal", _GREEN)
    out.append(" " + status)
    out.append(_c("─" * width, _RULE))
    out.append("")

    # ── dispatcher ──
    pid, owner = live["dispatcher"]
    rows: list[str] = []
    counts = dispatcher_queue_counts()
    if counts is not None:
        pend = counts.get("pending", 0); send = counts.get("sending", 0)
        sent = counts.get("sent", 0); fail = counts.get("failed", 0)
        rows.append(_row("queue",
            _c(f"{pend:,}", _AMBER) + _c(" pending  ", _DIM)
            + _c(f"{send:,}", _CYAN) + _c(" sending  ", _DIM)
            + _c(f"{sent:,}", _GREEN) + _c(" sent  ", _DIM)
            + _c(f"{fail:,}", _RED if fail else _DIM) + _c(" failed", _DIM)))
        rows.append(_cont(_stacked_bar(
            [(pend, _AMBER), (send, _CYAN), (sent, _GREEN), (fail, _RED)],
            _BAR_W)))
    dd = dispatcher_details()
    if dd is not None:
        last = qh.get("last_sent") if qh else None
        rows.append(_row("activity",
            _c(f"last send {_humanize_age(last) if last else 'never'}", _TEXT)
            + _c(f"  ·  {dd['sent_1h']:,} in 1h  ·  {dd['sent_24h']:,} in 24h",
                 _DIM)))
        de = drain_eta_fields()
        if de is not None and de["remaining_files"]:
            if de["eta_seconds"] is not None:
                eta_txt = _c(_humanize_eta(de["eta_seconds"]), _WHITE, bold=True)
                rate_txt = (_c(f"  @ {de['rate_bps'] / 1e6:.1f} MB/s", _DIM)
                            if de["rate_bps"] else "")
            else:
                eta_txt = _c("n/a (no sends in the last "
                             f"{de['window_minutes']}m)", _DIM)
                rate_txt = ""
            rows.append(_row("drain eta",
                eta_txt
                + _c(f"  ·  {de['remaining_files']:,} file(s), "
                     f"{de['remaining_bytes'] / 1e9:.2f} GB left", _DIM)
                + rate_txt))
        up = upload_progress_fields()
        if up:
            spin_up = _spin(anim)
            rows.append(_row("upload",
                (_c(spin_up + " ", _CYAN) if spin_up else "")
                + _c(up["name"], _WHITE)))
            rows.append(_cont(
                _bar(up["frac"], _BAR_W, _CYAN)
                + _c(f" {up['frac'] * 100:.0f}%", _WHITE, bold=True)
                + _c(f"  {up['detail']}", _DIM)))
        if dd["inflight"]:
            # Rows in 'sending' = the batch actually uploading PLUS any
            # claims stranded by a killed predecessor (watchdog rescues
            # those within ~15 min) — so describe, don't presume one album.
            head = dd["inflight"][0]
            n = len(dd["inflight"])
            what = f"{n} items" if n > 1 else Path(head["file_path"]).name
            rows.append(_row("in-flight",
                _c(f"{what}, {_human_bytes(dd['inflight_bytes'])}", _TEXT)
                + _c(f"  ·  oldest claim {_humanize_age(head['claimed_at'])}"
                     f"  ·  {head['platform']}/@{head['username']}", _DIM)))
        if dd["last_fail"]:
            rows.append(_row("last fail", _c(dd["last_fail"][:80], _RED)))
    svc = _service_row("dispatcher", pid, owner)
    if svc:
        rows.append(svc)
    out += _section("dispatcher", pid, owner, rows)
    out.append("")

    # ── recorder ──
    pid, owner = live["recorder"]
    rows = []
    # Held only when a LIVE recorder owns it (same liveness gate the archiver
    # uses): a crashed recorder's stale lock reads as not-held, so ops doesn't
    # report a phantom recording and matches what the archiver actually does.
    held = _heartbeat.read_live(TIKTOK_LOCK) is not None
    info = tiktok_lock_info() if held else None
    rd = recorder_details()
    if rd is not None:
        last = rd["last_enqueue"]
        rows.append(_row("activity",
            _c(f"last enqueue {_humanize_age(last) if last else 'never'}", _TEXT)
            + _c(f"  ·  {rd['enqueued_24h']:,} in 24h", _DIM)))
    if held:
        # A capture is in flight — name the user (and how long) from the lock.
        # The REC dot pulses in watch mode, the universal "capturing" idiom.
        user = (info or {}).get("username")
        who = _c(f"@{user}", _GREEN, bold=True) if user else _c("user unknown", _AMBER)
        dot = _c("◉ ", _RED, bold=True) if _beat(anim) else _c("◌ ", _RED)
        line = dot + _c("recording ", _GREEN) + who
        since = (info or {}).get("started_at")
        if since:
            line += _c(f"  ·  started {_humanize_age(since)}", _DIM)
        rows.append(_row("tiktok", line))
    else:
        rows.append(_row("tiktok", _c("○ idle — listening for live streams", _DIM)))
    svc = _service_row("recorder", pid, owner)
    if svc:
        rows.append(svc)
    out += _section("recorder", pid, owner, rows)
    out.append("")

    # ── archiver ──
    pid, owner = live["archiver"]
    rows = []
    # Phase: is the loop mid-scan right now, or resting between cycles? The
    # header's running/NOT-running only proves the process exists — this row
    # says which of the two things an alive loop is actually doing.
    phase = archiver_loop_phase() if pid else None
    if phase and phase.get("lanes"):
        # lanes mode (per-platform loop lanes ADR) — one row per lane
        rows.extend(_archiver_lane_rows(phase, anim))
    elif phase:
        run_n = phase.get("run_n")
        tag = f"  ·  run #{run_n}" if run_n else ""
        if phase["phase"] == "running":
            # An active scan gets the spinner in watch mode — motion says
            # "working" at a glance, stillness would say "wedged".
            sc = _spin(anim)
            mark = (_c(sc + " ", _CYAN) if sc else _c("◉ ", _GREEN))
            # A run scans several platforms at once — the heartbeat carries a
            # `scans` list. >1 → a header line + one bullet per concurrent scan
            # (so the display can't flip between platforms and hide the
            # concurrency); ==1 or a legacy single-field heartbeat → the old
            # one-line form.
            scans = phase.get("scans") or []
            if len(scans) > 1:
                rows.append(_row("phase",
                    mark + _c(f"scanning {len(scans)} platforms", _GREEN)
                    + _c(tag, _DIM)))
                for s in scans:
                    p, u = s.get("platform"), s.get("user")
                    label = f"{p}/@{u}" if p and u else (p or "…")
                    since = s.get("since")
                    age = f"  ·  {_humanize_age_epoch(since)}" if since else ""
                    rows.append(_cont(_c(f"• {label}", _TEXT) + _c(age, _DIM)))
            else:
                if scans:
                    plat, usr = scans[0].get("platform"), scans[0].get("user")
                else:   # legacy single-field heartbeat (older archiver)
                    plat, usr = phase.get("platform"), phase.get("user")
                if plat and usr:
                    head = mark + _c(f"scanning {plat}/@{usr}", _GREEN)
                    extra = tag
                elif plat:
                    head = mark + _c(f"scanning {plat}", _GREEN)
                    extra = tag
                else:
                    # No target yet — between users, or the pre/post-scan phases
                    # (reconcile / ingest / backfill). Show how long we've waited.
                    since = phase.get("since")
                    head = mark + _c("scanning", _GREEN)
                    extra = tag + (f"  ·  {_humanize_age_epoch(since)}"
                                   if since else "")
                rows.append(_row("phase", head + _c(extra, _DIM)))
        else:
            wake = phase.get("wake_at")
            nxt = f"  ·  next run {_humanize_until(wake)}" if wake else ""
            rows.append(_row("phase",
                _c("○ resting between loops", _TEXT) + _c(tag + nxt, _DIM)))
    lr = archiver_last_run()
    ad = archiver_details()
    if ad is not None:
        rows.append(_row("activity",
            _c(f"last checkpoint {_humanize_age(lr) if lr else 'never'}", _TEXT)
            + _c(f"  ·  {ad['discovered_24h']:,} found in 24h", _DIM)))
        if ad["top_pending"]:
            tp = _c("  ·  ", _DIM).join(
                _c(f"{p} ", _TEXT) + _c(f"{n:,}", _BLUE)
                for p, n in ad["top_pending"])
            rows.append(_row("backlog", tp))
    # Instagram stories fast-lane: its own daemon on a tight cadence, so it has
    # its own heartbeat. Silent when the lane is off (file absent).
    sp = archiver_stories_phase() if pid else None
    if sp:
        if sp["phase"] == "running":
            sc = _spin(anim)
            mark = (_c(sc + " ", _CYAN) if sc else _c("◉ ", _GREEN))
            u = sp.get("user")
            who = _c(f" @{u}", _WHITE) if u else ""
            rows.append(_row("stories", mark + _c("IG stories pass", _GREEN) + who))
        else:
            wake = sp.get("wake_at")
            nxt = f"  ·  next {_humanize_until(wake)}" if wake else ""
            ln = sp.get("last_new")
            last = f"  ·  {ln:,} new last pass" if ln else ""
            rows.append(_row("stories",
                _c("○ IG stories lane idle", _TEXT) + _c(nxt + last, _DIM)))
    svc = _service_row("archiver", pid, owner)
    if svc:
        rows.append(svc)
    out += _section("archiver", pid, owner, rows)
    out.append("")

    # ── system: cross-cutting warnings + disk ──
    out.append(f" {_c('▌', _BLUE)} {_c('SYSTEM', _BLUE, bold=True)}")
    srail = _c("│", _BLUE)
    if qh:
        warn: list[str] = []
        missing_warn = recorder_missing_warning(qh)
        if missing_warn:
            warn.append(missing_warn)
        if qh["oldest_pending"]:
            warn.append(f"oldest pending {_humanize_age(qh['oldest_pending'])}")
        if qh["oldest_sending"]:
            warn.append(
                f"oldest in-flight claim {_humanize_age(qh['oldest_sending'])}")
        if qh["null_hash"]:
            warn.append(f"{qh['null_hash']:,} rows missing content_hash "
                        f"(run `archiver backfill`)")
        if warn:
            out.append(f" {srail} " + _row("warnings",
                _c("▲ ", _AMBER) + _c("  ·  ".join(warn), _AMBER)))

    # Two-root split: sample the media root (OUTPUT_DIR) and the route-folder
    # root (ROUTES_DIR) separately. When they share a volume — single-tree
    # layout, or a split not yet physically moved — collapse to one gauge.
    out_vol = archive_volume_path("output")
    routes_vol = archive_volume_path("routes")
    if not out_vol and not routes_vol:
        rows = [(None, "root volume")]
    elif _same_volume(out_vol, routes_vol) or not (out_vol and routes_vol):
        # One volume: either the roots coincide, or only one class has files.
        rows = [(out_vol or routes_vol, "archive volume")]
    else:
        rows = [(out_vol, "media · OUTPUT_DIR"),
                (routes_vol, "routes · ROUTES_DIR")]
    for vol, where in rows:
        disk = _disk_fields(vol) if vol else _disk_fields()
        if disk is not None:
            free_lbl, used = disk
            out.append(f" {srail} " + _row("disk",
                _bar(used, _BAR_W, _gauge_color(used))
                + _c(f" {free_lbl}", _WHITE) + _c(f"  ·  {where}", _DIM)))

    return "\n".join(out)
