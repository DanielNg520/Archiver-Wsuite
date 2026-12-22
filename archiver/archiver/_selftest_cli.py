"""
Selftest for destructive-command safety paths in cli.py: cmd_purge_sent
(DeletionGuard safebrake + confirmation + dry-run), cmd_reset (all / failed /
user subcommands + non-TTY guard), _validate_chat_id_format, cmd_run,
cmd_stories, cmd_loop, cmd_config, and cmd_migrate.

Run: python archiver/archiver/_selftest_cli.py

Standalone (no pytest). Real ItemStore on a temp suite.db, real PolicyStore on
a temp config.toml; every scenario builds its own temp dir and closes its
store before returning.
"""
import builtins
from datetime import datetime, timedelta, timezone
import io
import logging
import os
import random
import signal
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

_repo = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_repo / "core"))
sys.path.insert(0, str(_repo / "archiver"))

from core import ItemStore, PolicyStore  # noqa: E402
import archiver.cli as cli              # noqa: E402
import archiver.cookies as cookies      # noqa: E402
import archiver.loop_state as loop_state  # noqa: E402
import core.browser_cookies as browser_cookies  # noqa: E402

OK = "✓"
_checks = 0


def check(cond: bool, label: str) -> None:
    global _checks
    if not cond:
        raise AssertionError(f"FAILED: {label}")
    _checks += 1
    print(f"{OK} {label}")


def _count(db: ItemStore, **where) -> int:
    sql = "SELECT COUNT(*) FROM items"
    params: list[object] = []
    if where:
        clauses = [f"{k} = ?" for k in where]
        sql += " WHERE " + " AND ".join(clauses)
        params = list(where.values())
    return db.conn.execute(sql, params).fetchone()[0]


def _media(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 256)
    return path


def _make_config(tmp: Path, store: PolicyStore) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        policy_store=store,
        output_dir=str(tmp / "archive"),
    )


def _safebrake(store: PolicyStore) -> None:
    store.set("protect_from_deletion", True, platform="x", username="carol")


# ── A. cmd_purge_sent ────────────────────────────────────────────────────────
def scenario_purge_sent() -> None:
    tmp = Path(tempfile.mkdtemp())
    db = ItemStore.open(str(tmp / "suite.db"))
    store = PolicyStore(tmp / "config.toml")
    try:
        _safebrake(store)

        alice_file = _media(tmp / "archive" / "x" / "alice" / "sent.bin")
        alice_pending = _media(tmp / "archive" / "x" / "alice" / "pending.bin")
        missing_file = tmp / "archive" / "x" / "alice" / "missing.bin"
        carol_file = _media(tmp / "archive" / "x" / "carol" / "sent.bin")

        db.add_item(source="archiver", platform="x", username="alice",
                    identifier="a-sent", file_path=str(alice_file))
        db.add_item(source="archiver", platform="x", username="alice",
                    identifier="a-pending", file_path=str(alice_pending))
        db.add_item(source="archiver", platform="x", username="alice",
                    identifier="a-missing", file_path=str(missing_file))
        db.add_item(source="archiver", platform="x", username="carol",
                    identifier="c-sent", file_path=str(carol_file))
        db.conn.execute(
            "UPDATE items SET status='sent' WHERE identifier IN ('a-sent','a-missing','c-sent')"
        )
        db.conn.commit()

        def present() -> dict[str, bool]:
            return {
                "alice-sent": alice_file.exists(),
                "alice-pending": alice_pending.exists(),
                "carol-sent": carol_file.exists(),
            }

        base = {
            "platform": None,
            "username": None,
            "source": None,
            "dry_run": False,
            "yes": False,
        }

        args = types.SimpleNamespace(**{**base, "username": "alice"})
        config = _make_config(tmp, store)
        rc = cli.cmd_purge_sent(args, config, db)
        check(rc == 2, "purge-sent: --user without --platform returns 2")
        check(all(present().values()), "purge-sent: validation abort deletes no files")

        args = types.SimpleNamespace(**{**base, "dry_run": True})
        rc = cli.cmd_purge_sent(args, config, db)
        check(rc == 0, "purge-sent: dry-run of everything returns 0")
        check(all(present().values()), "purge-sent: dry-run deletes no files")

        orig_input = builtins.input
        try:
            builtins.input = lambda prompt="": "n"
            args = types.SimpleNamespace(**{**base, "yes": False})
            rc = cli.cmd_purge_sent(args, config, db)
            check(rc == 1, "purge-sent: user answers 'n' returns 1")
            check(all(present().values()), "purge-sent: 'n' answer deletes no files")

            builtins.input = lambda prompt="": (_ for _ in ()).throw(EOFError())
            args = types.SimpleNamespace(**{**base, "yes": False})
            rc = cli.cmd_purge_sent(args, config, db)
            check(rc == 1, "purge-sent: EOF on prompt returns 1")
            check(all(present().values()), "purge-sent: EOF abort deletes no files")
        finally:
            builtins.input = orig_input

        args = types.SimpleNamespace(**{**base, "yes": True})
        rc = cli.cmd_purge_sent(args, config, db)
        check(rc == 0, "purge-sent: --yes run returns 0")
        remaining = present()
        check(not remaining["alice-sent"], "purge-sent: alice sent file deleted")
        check(remaining["alice-pending"], "purge-sent: alice pending file kept")
        check(remaining["carol-sent"], "purge-sent: safebraked carol file kept")
        check(_count(db) == 4, "purge-sent: database rows untouched")

        args = types.SimpleNamespace(**{**base, "yes": True})
        rc = cli.cmd_purge_sent(args, config, db)
        check(rc == 0, "purge-sent: re-run returns 0")
        check(carol_file.exists(), "purge-sent: re-run keeps safebraked file")
    finally:
        db.close()


# ── B. cmd_reset all ─────────────────────────────────────────────────────────
def scenario_reset_all() -> None:
    tmp = Path(tempfile.mkdtemp())
    db = ItemStore.open(str(tmp / "suite.db"))
    store = PolicyStore(tmp / "config.toml")
    orig_build = cli.build_platforms
    try:
        for user, n in (("alice", 2), ("bob", 1), ("zed", 1)):
            for i in range(n):
                db.add_item(source="archiver", platform="x", username=user,
                            identifier=f"{user}-{i}",
                            file_path=str(tmp / f"{user}-{i}.bin"))

        fake = types.SimpleNamespace(name="x", users=("alice", "bob"))
        cli.build_platforms = lambda config: [fake]

        base = {
            "reset_cmd": "all",
            "platform": None,
            "user": None,
            "yes": False,
        }
        config = _make_config(tmp, store)

        args = types.SimpleNamespace(**base)
        orig_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO("")
            rc = cli.cmd_reset(args, config, db)
        finally:
            sys.stdin = orig_stdin
        check(rc == 2, "reset all: non-TTY without --yes returns 2")
        check(_count(db) == 4, "reset all: non-TTY abort leaves all rows")

        args = types.SimpleNamespace(**{**base, "yes": True})
        rc = cli.cmd_reset(args, config, db)
        check(rc == 0, "reset all: --yes returns 0")
        check(_count(db, platform="x", username="alice") == 0, "reset all: alice rows deleted")
        check(_count(db, platform="x", username="bob") == 0, "reset all: bob rows deleted")
        check(_count(db, platform="x", username="zed") == 1, "reset all: unconfigured zed kept")

        cli.build_platforms = lambda config: []
        args = types.SimpleNamespace(**{**base, "yes": True})
        rc = cli.cmd_reset(args, config, db)
        check(rc == 0, "reset all: no configured platforms returns 0")
        check(_count(db, platform="x", username="zed") == 1, "reset all: empty platforms keep zed")
    finally:
        cli.build_platforms = orig_build
        db.close()


# ── C. cmd_reset failed / user ───────────────────────────────────────────────
def scenario_reset_failed_and_user() -> None:
    tmp = Path(tempfile.mkdtemp())
    db = ItemStore.open(str(tmp / "suite.db"))
    store = PolicyStore(tmp / "config.toml")
    try:
        db.add_item(source="archiver", platform="x", username="alice",
                    identifier="alice-failed", file_path=str(tmp / "a1.bin"))
        db.add_item(source="archiver", platform="x", username="alice",
                    identifier="alice-sent", file_path=str(tmp / "a2.bin"))
        db.add_item(source="archiver", platform="x", username="bob",
                    identifier="bob-failed", file_path=str(tmp / "b1.bin"))
        db.conn.execute(
            "UPDATE items SET status='failed' WHERE identifier IN ('alice-failed','bob-failed')"
        )
        db.conn.execute("UPDATE items SET status='sent' WHERE identifier='alice-sent'")
        db.conn.commit()

        config = _make_config(tmp, store)
        base = {"reset_cmd": None, "platform": None, "user": None}

        args = types.SimpleNamespace(**{**base, "reset_cmd": "failed",
                                        "platform": "x", "user": "@alice"})
        rc = cli.cmd_reset(args, config, db)
        check(rc == 0, "reset failed: @alice returns 0")
        alice_failed = db.conn.execute(
            "SELECT status FROM items WHERE identifier='alice-failed'"
        ).fetchone()[0]
        bob_failed = db.conn.execute(
            "SELECT status FROM items WHERE identifier='bob-failed'"
        ).fetchone()[0]
        alice_sent = db.conn.execute(
            "SELECT status FROM items WHERE identifier='alice-sent'"
        ).fetchone()[0]
        check(alice_failed == "pending", "reset failed: alice failed row requeued")
        check(bob_failed == "failed", "reset failed: bob row untouched")
        check(alice_sent == "sent", "reset failed: alice sent row untouched")

        args = types.SimpleNamespace(**{**base, "reset_cmd": "user",
                                        "platform": "x", "user": "alice"})
        rc = cli.cmd_reset(args, config, db)
        check(rc == 0, "reset user: alice returns 0")
        check(_count(db, platform="x", username="alice") == 0, "reset user: alice rows deleted")
        check(_count(db, platform="x", username="bob") == 1, "reset user: bob row kept")
    finally:
        db.close()


# ── D. _validate_chat_id_format ──────────────────────────────────────────────
def scenario_validate_chat_id() -> None:
    valid = ("-1001234567890", "12345", "@somechannel", "  -100  ")
    for chat in valid:
        check(cli._validate_chat_id_format(chat) is None,
              f"validate chat id: {chat!r} accepted")

    invalid = ("", "   ", "@", "abc", "-100x")
    for chat in invalid:
        err = cli._validate_chat_id_format(chat)
        check(isinstance(err, str) and len(err) > 0,
              f"validate chat id: {chat!r} rejected with message")


# ── E. cmd_run ──────────────────────────────────────────────────────────────
def scenario_cmd_run() -> None:
    tmp = Path(tempfile.mkdtemp())
    db = ItemStore.open(str(tmp / "suite.db"))
    store = PolicyStore(tmp / "config.toml")
    config = _make_config(tmp, store)
    orig = cli.Archiver

    calls: list = []
    run_kwargs: list = []
    results_preset: list[dict] = []

    class FakeArchiver:
        def __init__(self, config, db):
            calls.append(self)
            self.config = config
            self.db = db
            self.ingest_lock = None

        async def run(self, **kw):
            run_kwargs.append(kw)
            return results_preset.pop(0)

    try:
        cli.Archiver = FakeArchiver

        orig_build = cli.build_platforms

        # 1. full_history=True with no platform and no user
        build_calls = []
        cli.build_platforms = lambda config: build_calls.append(config)
        try:
            args = types.SimpleNamespace(platform=None, user=None, full_history=True)
            rc = cli.cmd_run(args, config, db)
            check(rc == 2, "cmd_run: full-history without platform/user returns 2")
            check(len(calls) == 0, "cmd_run: full-history validation abort constructs no Archiver")
            check(len(build_calls) == 0, "cmd_run: full-history validation abort constructs no platforms")
        finally:
            cli.build_platforms = orig_build

        # 2. full_history=True with platform, re-arms before archiving
        cli.build_platforms = lambda config: [types.SimpleNamespace(name="x", users=("alice", "bob"))]
        try:
            db.mark_full_history_done("x", "alice")
            db.mark_full_history_done("x", "bob")
            db.meta_set("open_walk:x:alice", "1700000000:5")
            results_preset.append({"x/alice": {"status": "ok"}})
            args = types.SimpleNamespace(platform="x", user=None, full_history=True)
            rc = cli.cmd_run(args, config, db)
            check(rc == 0, "cmd_run: full-history with platform returns 0")
            check(db.needs_full_history("x", "alice"), "cmd_run: alice full-history re-armed")
            check(db.needs_full_history("x", "bob"), "cmd_run: bob full-history re-armed")
            check(db.meta_get("open_walk:x:alice") == "", "cmd_run: alice open_walk cleared")
        finally:
            cli.build_platforms = orig_build

        # 3. filtered run with sentinel ingest_lock
        sentinel = object()
        results_preset.append({"a": {"status": "ok"}, "b": {"status": "banned"}})
        args = types.SimpleNamespace(platform="x", user="@alice", full_history=False)
        rc = cli.cmd_run(args, config, db, ingest_lock=sentinel)
        check(rc == 0, "cmd_run: filtered run returns 0")
        check(run_kwargs[-1]["user_filter"] == "alice", "cmd_run: user_filter passed to run")
        check(run_kwargs[-1]["platform_filter"] == "x", "cmd_run: platform_filter passed to run")
        check(calls[-1].ingest_lock is sentinel, "cmd_run: ingest_lock attached to Archiver")

        # 4. partial result → 0
        results_preset.append({"a": {"status": "partial"}})
        args = types.SimpleNamespace(platform=None, user=None, full_history=False)
        rc = cli.cmd_run(args, config, db)
        check(rc == 0, "cmd_run: partial result returns 0")

        # 5. error result → 1
        results_preset.append({"a": {"status": "error", "reason": "boom"}})
        rc = cli.cmd_run(args, config, db)
        check(rc == 1, "cmd_run: error result returns 1")
    finally:
        cli.Archiver = orig
        db.close()


# ── F. cmd_stories ──────────────────────────────────────────────────────────
def scenario_cmd_stories() -> None:
    tmp = Path(tempfile.mkdtemp())
    db = ItemStore.open(str(tmp / "suite.db"))
    store = PolicyStore(tmp / "config.toml")
    orig = cli.Archiver
    calls: list = []
    run_stories_kwargs: list = []
    results_preset: list[dict] = []

    class FakeArchiver:
        def __init__(self, config, db):
            calls.append(self)

        async def run_stories(self, **kw):
            run_stories_kwargs.append(kw)
            return results_preset.pop(0)

    try:
        cli.Archiver = FakeArchiver

        config = types.SimpleNamespace(policy_store=store,
                                       output_dir=str(tmp / "archive"),
                                       instagram=None)
        args = types.SimpleNamespace(user=None)
        rc = cli.cmd_stories(args, config, db)
        check(rc == 0, "cmd_stories: no instagram config returns 0")
        check(len(calls) == 0, "cmd_stories: no instagram constructs no Archiver")

        config = types.SimpleNamespace(policy_store=store,
                                       output_dir=str(tmp / "archive"),
                                       instagram=types.SimpleNamespace(stories_interval=0))
        results_preset.append({"a": {"status": "ok"}, "b": {"status": "gone"}, "c": {"status": "skipped"}})
        args = types.SimpleNamespace(user="@bob")
        rc = cli.cmd_stories(args, config, db)
        check(rc == 0, "cmd_stories: ok/gone/skipped returns 0")
        check(run_stories_kwargs[-1]["user_filter"] == "bob",
              "cmd_stories: user filter passed to run_stories")

        results_preset.append({"a": {"status": "error"}})
        args = types.SimpleNamespace(user=None)
        rc = cli.cmd_stories(args, config, db)
        check(rc == 1, "cmd_stories: error result returns 1")
    finally:
        cli.Archiver = orig
        db.close()


# ── G. cmd_loop ─────────────────────────────────────────────────────────────
def scenario_cmd_loop() -> None:
    tmp = Path(tempfile.mkdtemp())
    db = ItemStore.open(str(tmp / "suite.db"))
    store = PolicyStore(tmp / "config.toml")
    recorded_runs: list = []
    fake_sequence: list = []

    def fake_cmd_run(args, config, db, **kw):
        recorded_runs.append((args, kw))
        if not fake_sequence:
            raise KeyboardInterrupt()
        item = fake_sequence.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    orig_cmd_run = cli.cmd_run
    orig_sleep = time.sleep
    orig_write_running = loop_state.write_running
    orig_write_sleeping = loop_state.write_sleeping
    orig_scan_done = loop_state.scan_done
    orig_clear = loop_state.clear
    clear_calls: list = []

    def check_loop_cleanup(label: str) -> None:
        check(signal.getsignal(signal.SIGINT) is before_sigint,
              f"cmd_loop: SIGINT handler restored ({label})")
        check(len(logging.getLogger("archiver.loop").handlers) == before_handlers,
              f"cmd_loop: loop logger handlers restored ({label})")

    before_sigint = signal.getsignal(signal.SIGINT)
    before_handlers = len(logging.getLogger("archiver.loop").handlers)

    try:
        cli.cmd_run = fake_cmd_run
        time.sleep = lambda *a, **k: None
        loop_state.write_running = lambda *a, **k: None
        loop_state.write_sleeping = lambda *a, **k: None
        loop_state.scan_done = lambda *a, **k: None
        loop_state.clear = lambda *a, **k: clear_calls.append(a)

        config = types.SimpleNamespace(log_file=str(tmp / "logs" / "archiver.log"),
                                       db_path=str(tmp / "suite.db"),
                                       instagram=None,
                                       policy_store=store,
                                       output_dir=str(tmp / "archive"))
        config.refreshed = lambda c=config: c
        base = dict(min_sleep=1, max_sleep=1, max_fails=1, platform=None,
                    user=None, ingest_interval=0)

        # 1. validation failures, no cmd_run called
        for bad in (dict(min_sleep=0), dict(min_sleep=10, max_sleep=5), dict(max_fails=0)):
            args = types.SimpleNamespace(**{**base, **bad})
            recorded_runs.clear()
            fake_sequence[:] = [0]
            rc = cli.cmd_loop(args, config, db)
            check(rc == 2, f"cmd_loop: invalid args {bad} return 2")
            check(len(recorded_runs) == 0, f"cmd_loop: invalid args {bad} never call cmd_run")
            check_loop_cleanup(f"invalid {bad}")

        # 2. bail after consecutive failures
        recorded_runs.clear()
        fake_sequence[:] = [1, 1]
        args = types.SimpleNamespace(**{**base, "max_fails": 2})
        rc = cli.cmd_loop(args, config, db)
        check(rc == 1, "cmd_loop: consecutive failures bail with rc=1")
        check(len(recorded_runs) == 2, "cmd_loop: exactly 2 calls before bail")
        check((tmp / "logs" / "loop.log").exists(), "cmd_loop: loop.log created")
        check_loop_cleanup("consecutive failures")

        # 3. success resets consecutive count
        recorded_runs.clear()
        fake_sequence[:] = [1, 0, 1, 1]
        args = types.SimpleNamespace(**{**base, "max_fails": 2})
        rc = cli.cmd_loop(args, config, db)
        check(rc == 1, "cmd_loop: success resets consecutive failures, bails after 4")
        check(len(recorded_runs) == 4, "cmd_loop: exactly 4 calls after reset")
        check_loop_cleanup("success reset")

        # 4. crash counts as failure
        recorded_runs.clear()
        fake_sequence[:] = [RuntimeError("boom")]
        args = types.SimpleNamespace(**{**base, "max_fails": 1})
        rc = cli.cmd_loop(args, config, db)
        check(rc == 1, "cmd_loop: crash counts as failure, bails")
        check(len(recorded_runs) == 1, "cmd_loop: exactly 1 call after crash")
        check_loop_cleanup("crash")

        # 5. KeyboardInterrupt exits cleanly
        recorded_runs.clear()
        clear_calls.clear()
        fake_sequence[:] = [0, KeyboardInterrupt()]
        args = types.SimpleNamespace(**{**base, "max_fails": 1})
        rc = cli.cmd_loop(args, config, db)
        check(rc == 0, "cmd_loop: KeyboardInterrupt exits cleanly with rc=0")
        check(len(recorded_runs) == 2, "cmd_loop: exactly 2 calls before interrupt")
        check(len(clear_calls) > 0, "cmd_loop: clear recorder called on exit")
        check_loop_cleanup("keyboard interrupt")
    finally:
        cli.cmd_run = orig_cmd_run
        time.sleep = orig_sleep
        loop_state.write_running = orig_write_running
        loop_state.write_sleeping = orig_write_sleeping
        loop_state.scan_done = orig_scan_done
        loop_state.clear = orig_clear
        db.close()


# ── G2. cmd_loop lanes ──────────────────────────────────────────────────────
def scenario_cmd_loop_lanes() -> None:
    tmp = Path(tempfile.mkdtemp())
    main_db = ItemStore.open(str(tmp / "suite.db"))
    store = PolicyStore(tmp / "config.toml")
    lock = threading.Lock()
    hk_event = threading.Event()
    x_hit = threading.Event()
    hk_calls: list = []
    recorded_runs: list = []
    scripts: dict[str | None, list] = {}
    platforms: list = []
    cookie_calls: list[bool] = []
    uniform_calls: list[tuple] = []
    running_calls: list = []
    sleeping_calls: list = []
    scan_done_calls: list = []
    lane_running_calls: list = []
    lane_quiet_calls: list = []
    lane_sleeping_calls: list = []
    lane_exit_calls: list = []
    lane_stopped_calls: list = []
    clear_calls: list = []

    def _rec(bucket: list, item) -> None:
        with lock:
            bucket.append(item)

    class _FakeArch:
        def __init__(self, config, db):
            self.config = config
            self.db = db
            self.ingest_lock = None

        async def ingest_sweep(self):
            return 0

        def housekeeping(self):
            _rec(hk_calls, True)
            hk_event.set()

    def fake_cmd_run(lane_args, config, db, **kw):
        with lock:
            recorded_runs.append((
                lane_args.platform,
                kw.get("shared_tail"),
                db is main_db,
                db,
                threading.current_thread().name,
                kw,
            ))
            seq = scripts.get(lane_args.platform)
            if not seq:
                raise KeyboardInterrupt()
            item = seq.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item()
        return item

    def fake_refresh_cookies(_config, db):
        _rec(cookie_calls, db is main_db)

    def fake_uniform(a, b):
        _rec(uniform_calls, (a, b))
        return a

    def reset() -> None:
        with lock:
            recorded_runs.clear()
            scripts.clear()
            cookie_calls.clear()
            uniform_calls.clear()
            running_calls.clear()
            sleeping_calls.clear()
            scan_done_calls.clear()
            lane_running_calls.clear()
            lane_quiet_calls.clear()
            lane_sleeping_calls.clear()
            lane_exit_calls.clear()
            lane_stopped_calls.clear()
            clear_calls.clear()
            hk_calls.clear()
        hk_event.clear()
        x_hit.clear()

    orig_build_platforms = cli.build_platforms
    orig_archiver = cli.Archiver
    orig_cmd_run = cli.cmd_run
    orig_refresh_cookies = cookies.maybe_refresh_instagram_cookies
    orig_sleep = time.sleep
    orig_uniform = random.uniform
    orig_write_running = loop_state.write_running
    orig_write_sleeping = loop_state.write_sleeping
    orig_scan_done = loop_state.scan_done
    orig_lane_running = loop_state.lane_running
    orig_lane_quiet = loop_state.lane_quiet
    orig_lane_sleeping = loop_state.lane_sleeping
    orig_lane_exit = loop_state.lane_exit
    orig_lane_stopped = loop_state.lane_stopped
    orig_clear = loop_state.clear

    before_sigint = signal.getsignal(signal.SIGINT)
    before_handlers = len(logging.getLogger("archiver.loop").handlers)

    def check_loop_cleanup(label: str) -> None:
        check(signal.getsignal(signal.SIGINT) is before_sigint,
              f"cmd_loop lanes: SIGINT handler restored ({label})")
        check(len(logging.getLogger("archiver.loop").handlers) == before_handlers,
              f"cmd_loop lanes: loop logger handlers restored ({label})")

    try:
        cli.build_platforms = lambda _cfg: list(platforms)
        cli.Archiver = _FakeArch
        cli.cmd_run = fake_cmd_run
        cookies.maybe_refresh_instagram_cookies = fake_refresh_cookies
        time.sleep = lambda *a, **k: None
        random.uniform = fake_uniform
        loop_state.write_running = lambda *a, **kw: _rec(running_calls, (a, kw))
        loop_state.write_sleeping = lambda *a, **kw: _rec(sleeping_calls, (a, kw))
        loop_state.scan_done = lambda *a, **kw: _rec(scan_done_calls, (a, kw))
        loop_state.lane_running = lambda *a, **kw: _rec(lane_running_calls, (a, kw))
        loop_state.lane_quiet = lambda *a, **kw: _rec(lane_quiet_calls, (a, kw))
        loop_state.lane_sleeping = lambda *a, **kw: _rec(lane_sleeping_calls, (a, kw))
        loop_state.lane_exit = lambda *a, **kw: _rec(lane_exit_calls, (a, kw))
        loop_state.lane_stopped = lambda *a, **kw: _rec(lane_stopped_calls, (a, kw))
        loop_state.clear = lambda *a, **kw: _rec(clear_calls, (a, kw))

        config = types.SimpleNamespace(
            log_file=str(tmp / "logs" / "archiver.log"),
            db_path=str(tmp / "suite.db"),
            instagram=None,
            policy_store=store,
            output_dir=str(tmp / "archive"),
            loop_mode="lanes",
            enabled_platforms=frozenset({"x", "tiktok", "instagram"}),
        )
        config.refreshed = lambda c=config: c
        base = dict(min_sleep=1, max_sleep=2, max_fails=1, platform=None,
                    user=None, ingest_interval=60)

        # 1. One lane per fetching platform
        reset()
        config.instagram = None
        config.loop_mode = "lanes"
        platforms[:] = [
            types.SimpleNamespace(name="x", fetches=True),
            types.SimpleNamespace(name="tiktok", fetches=True),
            types.SimpleNamespace(name="pics", fetches=False),
        ]
        scripts.update({"x": [0, 1], "tiktok": [0, 0, 1]})
        args = types.SimpleNamespace(**base)
        rc = cli.cmd_loop(args, config, main_db)
        x_runs = [r for r in recorded_runs if r[0] == "x"]
        tt_runs = [r for r in recorded_runs if r[0] == "tiktok"]
        pics_runs = [r for r in recorded_runs if r[0] == "pics"]
        check(rc == 1, "cmd_loop lanes: all lanes bail returns 1")
        check(len(x_runs) == 2 and len(tt_runs) == 3 and len(pics_runs) == 0,
              "cmd_loop lanes: one lane per fetching platform")
        check(all(r[1] is False and r[2] is False for r in recorded_runs),
              "cmd_loop lanes: shared_tail=False and distinct db from main_db")
        check(all(rx[3] is not rt[3] for rx in x_runs for rt in tt_runs),
              "cmd_loop lanes: x and tiktok use different DB instances")
        check(all(r[4] == "lane-x" for r in x_runs)
              and all(r[4] == "lane-tiktok" for r in tt_runs),
              "cmd_loop lanes: thread names match lane-<platform>")
        check(args.platform is None, "cmd_loop lanes: caller args.platform unchanged")
        check(not running_calls and not sleeping_calls and not scan_done_calls,
              "cmd_loop lanes: never calls write_running/write_sleeping/scan_done")
        check({a[0] for a, _kw in lane_running_calls} >= {"x", "tiktok"},
              "cmd_loop lanes: lane_running called for x and tiktok")
        check(any(a[0] == "x" for a, _kw in lane_sleeping_calls),
              "cmd_loop lanes: lane_sleeping called for x")
        check({a[0] for a, _kw in lane_stopped_calls} == {"x", "tiktok"},
              "cmd_loop lanes: bailed lanes call lane_stopped")
        check(not lane_exit_calls,
              "cmd_loop lanes: bailed lanes never call lane_exit")
        x_kw = x_runs[0][5]
        with lock:
            lane_running_calls.clear()
            lane_quiet_calls.clear()
        x_kw["phase_cb"]("x", "alice")
        x_kw["done_cb"]("x")
        x_kw["quiet_cb"]("x", 123.0)
        check(lane_running_calls == [(("x", 1), {"user": "alice"}),
                                     (("x", 1), {})],
              "cmd_loop lanes: phase_cb and done_cb forward to lane_running")
        check(lane_quiet_calls == [(("x", 123.0), {})],
              "cmd_loop lanes: quiet_cb forwards to lane_quiet")
        check(len(clear_calls) > 0, "cmd_loop lanes: clear called on exit")
        check_loop_cleanup("one lane per fetching platform")

        # 2. Failure isolation
        reset()
        platforms[:] = [
            types.SimpleNamespace(name="x", fetches=True),
            types.SimpleNamespace(name="tiktok", fetches=True),
        ]
        scripts.update({"x": [1], "tiktok": [0, 0, 0, 0, 1]})
        args = types.SimpleNamespace(**base)
        rc = cli.cmd_loop(args, config, main_db)
        check(rc == 1, "cmd_loop lanes: failure isolation exits 1")
        check(sum(1 for r in recorded_runs if r[0] == "x") == 1
              and sum(1 for r in recorded_runs if r[0] == "tiktok") == 5,
              "cmd_loop lanes: tiktok keeps running after x bails")
        check_loop_cleanup("failure isolation")

        # 3. Stop request ends all lanes with rc 0
        reset()

        def _stop_x() -> int:
            x_hit.set()
            raise KeyboardInterrupt()

        def _wait_tt() -> int:
            x_hit.wait(10)
            threading.Event().wait(0.005)
            return 0

        scripts.update({"x": [_stop_x], "tiktok": [_wait_tt] * 1000})
        args = types.SimpleNamespace(**base)
        rc = cli.cmd_loop(args, config, main_db)
        tt_count = sum(1 for r in recorded_runs if r[0] == "tiktok")
        check(rc == 0, "cmd_loop lanes: stop request exits with rc 0")
        check(tt_count < 1000,
              "cmd_loop lanes: tiktok stops early on shared stop flag")
        check({a[0] for a, _kw in lane_exit_calls} == {"x", "tiktok"},
              "cmd_loop lanes: stopped-by-request lanes call lane_exit")
        check(not lane_stopped_calls,
              "cmd_loop lanes: stop request never marks a lane stopped")
        check_loop_cleanup("stop request")

        # 4. --platform filter
        reset()
        scripts.update({"tiktok": [1]})
        args = types.SimpleNamespace(**{**base, "platform": "tiktok"})
        rc = cli.cmd_loop(args, config, main_db)
        check(rc == 1 and len(recorded_runs) == 1
              and all(r[0] == "tiktok" for r in recorded_runs),
              "cmd_loop lanes: --platform filter runs only tiktok")
        check({r[4] for r in recorded_runs} == {"lane-tiktok"},
              "cmd_loop lanes: --platform filter spawns single lane-tiktok thread")
        check_loop_cleanup("platform filter")

        # 4b. DB open failure still marks the lane stopped (F30)
        reset()
        platforms[:] = [
            types.SimpleNamespace(name="x", fetches=True),
            types.SimpleNamespace(name="tiktok", fetches=True),
        ]
        orig_item_store = cli.ItemStore

        class _BoomStore:
            @staticmethod
            def open(path):
                if threading.current_thread().name == "lane-x":
                    raise RuntimeError("db boom")
                return orig_item_store.open(path)

        scripts.update({"tiktok": [1]})
        cli.ItemStore = _BoomStore
        try:
            rc = cli.cmd_loop(types.SimpleNamespace(**base), config, main_db)
        finally:
            cli.ItemStore = orig_item_store
        check((("x", 0), {}) in lane_stopped_calls,
              "cmd_loop lanes: DB open failure marks lane stopped")
        check(not any(r[0] == "x" for r in recorded_runs),
              "cmd_loop lanes: failed lane never runs")
        check(sum(1 for r in recorded_runs if r[0] == "tiktok") == 1,
              "cmd_loop lanes: other lane still runs")
        check_loop_cleanup("db open failure")

        # 5. Instagram lane: own interval and cookie refresh on its own DB
        reset()
        platforms[:] = [
            types.SimpleNamespace(name="x", fetches=True),
            types.SimpleNamespace(name="instagram", fetches=True),
        ]
        config.instagram = types.SimpleNamespace(lane_interval=1000.0,
                                               stories_interval=0.0)
        scripts.update({"x": [0, 1], "instagram": [0, 1]})
        args = types.SimpleNamespace(**base)
        rc = cli.cmd_loop(args, config, main_db)
        ig_runs = [r for r in recorded_runs if r[0] == "instagram"]
        check(rc == 1, "cmd_loop lanes: instagram lane exits 1 after bail")
        check((900.0, 1100.0) in uniform_calls and (1, 2) in uniform_calls,
              "cmd_loop lanes: instagram uses lane_interval while x uses min/max")
        check(len(cookie_calls) >= 1 and not any(cookie_calls)
              and len(cookie_calls) == len(ig_runs),
              "cmd_loop lanes: cookie refresh runs only on instagram lane DB")
        check_loop_cleanup("instagram lane")

        # 6. Hourly housekeeping runs in lanes mode
        reset()
        config.instagram = None
        platforms[:] = [types.SimpleNamespace(name="x", fetches=True)]

        def _wait_hk() -> int:
            hk_event.wait(15)
            return 1

        scripts.update({"x": [_wait_hk]})
        args = types.SimpleNamespace(**base)
        rc = cli.cmd_loop(args, config, main_db)
        check(rc == 1 and len(hk_calls) >= 1,
              "cmd_loop lanes: hourly housekeeping runs in lanes mode")
        check_loop_cleanup("lanes housekeeping")

        # 7. Rollback: loop_mode="single"
        reset()
        config.loop_mode = "single"
        platforms[:] = [
            types.SimpleNamespace(name="x", fetches=True),
            types.SimpleNamespace(name="tiktok", fetches=True),
        ]
        scripts.update({None: [0, 1]})
        args = types.SimpleNamespace(**base)
        rc = cli.cmd_loop(args, config, main_db)
        check(rc == 1 and len(recorded_runs) == 2,
              "cmd_loop lanes: single mode rollback runs 2 cycles")
        check(all(r[0] is None and r[1] is True and r[2] is True
                  and r[4] == "MainThread" for r in recorded_runs),
              "cmd_loop lanes: single mode runs on MainThread with main_db")
        check(len(hk_calls) == 0,
              "cmd_loop lanes: single mode does not run sweeper housekeeping")
        check(all(r[5]["quiet_cb"] is None for r in recorded_runs),
              "cmd_loop lanes: single mode passes quiet_cb=None")
        check(not lane_running_calls and not lane_quiet_calls
              and not lane_sleeping_calls and not lane_exit_calls
              and not lane_stopped_calls,
              "cmd_loop lanes: single mode never calls lane_* writers")
        check_loop_cleanup("rollback single")

        # 8. Lanes need the ingest sweeper
        reset()
        config.loop_mode = "lanes"
        scripts.update({None: [1]})
        args = types.SimpleNamespace(**{**base, "ingest_interval": 0})
        rc = cli.cmd_loop(args, config, main_db)
        check(rc == 1 and len(recorded_runs) == 1
              and recorded_runs[0][0] is None and recorded_runs[0][1] is True,
              "cmd_loop lanes: ingest_interval=0 falls back to single mode")
        check_loop_cleanup("requires ingest sweeper")

        # 9. No fetching platform falls back to single
        reset()
        config.loop_mode = "lanes"
        platforms[:] = [types.SimpleNamespace(name="pics", fetches=False)]
        scripts.update({None: [1]})
        args = types.SimpleNamespace(**base)
        rc = cli.cmd_loop(args, config, main_db)
        check(rc == 1 and len(recorded_runs) == 1
              and recorded_runs[0][0] is None and recorded_runs[0][1] is True,
              "cmd_loop lanes: no fetching platform falls back to single mode")
        check_loop_cleanup("no fetching platform fallback")
    finally:
        cli.build_platforms = orig_build_platforms
        cli.Archiver = orig_archiver
        cli.cmd_run = orig_cmd_run
        cookies.maybe_refresh_instagram_cookies = orig_refresh_cookies
        time.sleep = orig_sleep
        random.uniform = orig_uniform
        loop_state.write_running = orig_write_running
        loop_state.write_sleeping = orig_write_sleeping
        loop_state.scan_done = orig_scan_done
        loop_state.lane_running = orig_lane_running
        loop_state.lane_quiet = orig_lane_quiet
        loop_state.lane_sleeping = orig_lane_sleeping
        loop_state.lane_exit = orig_lane_exit
        loop_state.lane_stopped = orig_lane_stopped
        loop_state.clear = orig_clear
        main_db.close()


# ── G3. loop_state lanes heartbeat ──────────────────────────────────────────
def scenario_loop_state_lanes() -> None:
    p = Path(tempfile.mkdtemp()) / "loop.json"
    try:
        t = time.time()
        loop_state.lane_running("x", 1, user="a", path=p)
        loop_state.lane_sleeping("tiktok", 2, t + 100, path=p)
        s = loop_state.read(p)
        check(s is not None
              and s["phase"] == "running"
              and set(s["lanes"]) == {"x", "tiktok"}
              and s["lanes"]["x"]["user"] == "a"
              and s["lanes"]["x"]["run_n"] == 1
              and "run_n" not in s,
              "loop_state lanes: mixed running/sleeping lanes aggregate")

        loop_state.lane_quiet("x", t + 50, path=p)
        s = loop_state.read(p)
        check(s is not None
              and s["lanes"]["x"]["quiet_until"] == t + 50
              and s["lanes"]["x"]["phase"] == "running",
              "loop_state lanes: lane_quiet sets quiet_until while running")

        prev_updated = s["updated_at"]
        loop_state.lane_quiet("instagram", t + 50, path=p)
        s = loop_state.read(p)
        check(s is not None
              and s["updated_at"] == prev_updated
              and "instagram" not in s["lanes"],
              "loop_state lanes: lane_quiet ignores absent lane")

        loop_state.lane_sleeping("x", 1, t + 30, path=p)
        s = loop_state.read(p)
        check(s is not None
              and s["phase"] == "sleeping"
              and s["wake_at"] == t + 30
              and "quiet_until" not in s["lanes"]["x"],
              "loop_state lanes: sleeping aggregates earliest wake_at and clears quiet_until")

        loop_state.lane_running("x", 2, path=p)
        s = loop_state.read(p)
        check(s is not None
              and s["phase"] == "running"
              and "wake_at" not in s["lanes"]["x"]
              and s["lanes"]["x"]["user"] is None,
              "loop_state lanes: lane_running clears wake_at and resets user")

        loop_state.lane_exit("x", path=p)
        s = loop_state.read(p)
        check(s is not None
              and set(s["lanes"]) == {"tiktok"}
              and s["phase"] == "sleeping"
              and s["wake_at"] == t + 100,
              "loop_state lanes: lane_exit updates remaining lanes")

        loop_state.lane_stopped("tiktok", 3, path=p)
        s = loop_state.read(p)
        check(s is not None
              and s["lanes"]["tiktok"]["phase"] == "stopped"
              and s["lanes"]["tiktok"]["run_n"] == 3
              and s["phase"] == "sleeping"
              and "wake_at" not in s,
              "loop_state lanes: lane_stopped keeps the lane visible as stopped")

        loop_state.lane_exit("tiktok", path=p)
        s = loop_state.read(p)
        check(s is not None and set(s["lanes"]) == {"tiktok"},
              "loop_state lanes: last lane_exit does not rewrite")

        loop_state.clear(p)
        check(loop_state.read(p) is None and loop_state._lanes == {},
              "loop_state lanes: clear removes file and clears _lanes")
    finally:
        loop_state.clear(p)


# ── H. cmd_config ───────────────────────────────────────────────────────────
def scenario_cmd_config() -> None:
    tmp = Path(tempfile.mkdtemp())
    db = ItemStore.open(str(tmp / "suite.db"))
    store = PolicyStore(tmp / "config.toml")
    config = _make_config(tmp, store)
    try:
        args = types.SimpleNamespace(config_cmd="list", platform=None, user=None)
        rc = cli.cmd_config(args, config, db)
        check(rc == 0, "cmd_config: list returns 0")

        args = types.SimpleNamespace(config_cmd="add", platform="x", user="@alice")
        rc = cli.cmd_config(args, config, db)
        check(rc == 0, "cmd_config: add alice returns 0")
        check("alice" in store.list_users("x"), "cmd_config: alice added")

        rc = cli.cmd_config(args, config, db)
        check(rc == 1, "cmd_config: duplicate add returns 1")

        store.ban_user("x", "dave", reason="gone")
        args = types.SimpleNamespace(config_cmd="add", platform="x", user="dave")
        rc = cli.cmd_config(args, config, db)
        check(rc == 0, "cmd_config: add banned user returns 0")
        check("dave" in store.list_users("x"), "cmd_config: dave added")
        check("dave" not in store.list_banned("x"), "cmd_config: dave unbanned")

        args = types.SimpleNamespace(config_cmd="remove", platform="x", user="alice")
        rc = cli.cmd_config(args, config, db)
        check(rc == 0, "cmd_config: remove alice returns 0")
        check("alice" not in store.list_users("x"), "cmd_config: alice removed")

        rc = cli.cmd_config(args, config, db)
        check(rc == 1, "cmd_config: remove missing user returns 1")
    finally:
        db.close()


# ── I. cmd_migrate ──────────────────────────────────────────────────────────
def scenario_cmd_migrate() -> None:
    tmp = Path(tempfile.mkdtemp())
    db = ItemStore.open(str(tmp / "suite.db"))
    store = PolicyStore(tmp / "config.toml")
    config = _make_config(tmp, store)
    managed_keys = set()
    env_snapshot: dict[str, str | None] = {}
    for k in list(os.environ.keys()):
        if (k in ("X_USERS", "TIKTOK_USERS", "INSTAGRAM_USERS",
                  "DELETE_AFTER_UPLOAD") or
                k.startswith("DELETE_AFTER_UPLOAD_")):
            managed_keys.add(k)
            env_snapshot[k] = os.environ.get(k)
    for k in managed_keys:
        os.environ.pop(k, None)

    try:
        os.environ["X_USERS"] = "@alice, bob,"
        os.environ["TIKTOK_USERS"] = "zed"
        os.environ["DELETE_AFTER_UPLOAD"] = "yes"
        os.environ["DELETE_AFTER_UPLOAD_X"] = "0"
        os.environ["DELETE_AFTER_UPLOAD_X_ALICE"] = "true"
        os.environ["DELETE_AFTER_UPLOAD_TIKTOK_ZED"] = "1"
        os.environ["DELETE_AFTER_UPLOAD_X_BOB"] = "maybe"
        os.environ["DELETE_AFTER_UPLOAD_FOO"] = "1"

        store.add_user("x", "alice")

        args = types.SimpleNamespace()
        rc = cli.cmd_migrate(args, config, db)
        check(rc == 0, "cmd_migrate: returns 0")
        x_users = store.list_users("x")
        check(sorted(x_users) == ["alice", "bob"],
              "cmd_migrate: x users are alice and bob")
        check("zed" in store.list_users("tiktok"), "cmd_migrate: tiktok user zed added")

        check(store.get("delete_after_upload") is True,
              "cmd_migrate: global delete_after_upload True")
        check(store.get("delete_after_upload", platform="x") is False,
              "cmd_migrate: platform x delete_after_upload False")
        check(store.get("delete_after_upload", platform="x", username="alice") is True,
              "cmd_migrate: per-user alice delete_after_upload True")
        check(store.get("delete_after_upload", platform="tiktok", username="zed") is True,
              "cmd_migrate: per-user tiktok/zed delete_after_upload True")
        check(store.get("delete_after_upload", platform="x", username="bob") is False,
              "cmd_migrate: per-user bob falls back to platform value False")

        rc = cli.cmd_migrate(args, config, db)
        check(rc == 0, "cmd_migrate: second run returns 0")
        check(len(store.list_users("x")) == 2, "cmd_migrate: idempotent user count")
    finally:
        to_remove = set()
        for k in list(os.environ.keys()):
            if (k in ("X_USERS", "TIKTOK_USERS", "INSTAGRAM_USERS",
                      "DELETE_AFTER_UPLOAD") or
                    k.startswith("DELETE_AFTER_UPLOAD_")):
                to_remove.add(k)
        for k in to_remove:
            os.environ.pop(k, None)
        for k, v in env_snapshot.items():
            if v is not None:
                os.environ[k] = v
        db.close()

    current_managed: dict[str, str | None] = {}
    for k in list(os.environ.keys()):
        if (k in ("X_USERS", "TIKTOK_USERS", "INSTAGRAM_USERS",
                  "DELETE_AFTER_UPLOAD") or
                k.startswith("DELETE_AFTER_UPLOAD_")):
            current_managed[k] = os.environ.get(k)
    check(current_managed == env_snapshot,
          f"cmd_migrate: managed env keys restored to snapshot, got {current_managed!r}")


def scenario_cmd_cookies_seed() -> None:
    import core.browser_cookies as browser_cookies

    parser = cli.build_parser()
    args_ig = parser.parse_args(["cookies", "seed"])
    check(args_ig.ck_cmd == "seed", "cmd_cookies seed: default ck_cmd is seed")
    check(args_ig.platform == "instagram", "cmd_cookies seed: default platform is instagram")
    check(args_ig.timeout == 300.0, "cmd_cookies seed: default timeout is 300.0")

    args_tt = parser.parse_args(["cookies", "seed", "--platform", "tiktok", "--timeout", "60"])
    check(args_tt.ck_cmd == "seed", "cmd_cookies seed: tiktok ck_cmd is seed")
    check(args_tt.platform == "tiktok", "cmd_cookies seed: --platform tiktok parsed")
    check(args_tt.timeout == 60.0, "cmd_cookies seed: --timeout 60 parsed as 60.0")

    tmp = Path(tempfile.mkdtemp())
    db = ItemStore.open(str(tmp / "suite.db"))
    store = PolicyStore(tmp / "config.toml")
    orig_seed = browser_cookies.seed_cookies_interactive
    try:
        cfg = _make_config(tmp, store)
        cfg.instagram = None
        cfg.tiktok = None
        check(cli.cmd_cookies(args_ig, cfg, db) == 2,
              "cmd_cookies seed: unconfigured instagram returns 2")
        check(cli.cmd_cookies(args_tt, cfg, db) == 2,
              "cmd_cookies seed: unconfigured tiktok returns 2")

        ig_cookies = str(tmp / "ig.txt")
        cfg.instagram = types.SimpleNamespace(cookies_file=ig_cookies, browser="firefox")
        captured: dict[str, object] = {}

        def fake_seed(*f_args, **f_kwargs) -> int:
            captured["args"] = f_args
            captured["kwargs"] = f_kwargs
            return 4

        browser_cookies.seed_cookies_interactive = fake_seed
        rc = cli.cmd_cookies(args_ig, cfg, db)
        check(rc == 0, "cmd_cookies seed: configured instagram returns 0")
        check(captured.get("args") == (
            ig_cookies,
            "https://www.instagram.com/accounts/login/",
            {"sessionid", "ds_user_id"},
        ), f"cmd_cookies seed: forwarded positional args, got {captured.get('args')!r}")
        check(captured.get("kwargs") == {
            "browser": "firefox",
            "timeout_s": 300.0,
        }, f"cmd_cookies seed: forwarded kwargs, got {captured.get('kwargs')!r}")
    finally:
        browser_cookies.seed_cookies_interactive = orig_seed
        db.close()


def scenario_ig_keepalive() -> None:
    tmp = Path(tempfile.mkdtemp())
    db = ItemStore.open(str(tmp / "suite.db"))
    store = PolicyStore(tmp / "config.toml")
    cfg = _make_config(tmp, store)
    cfg.instagram = types.SimpleNamespace(
        cookies_file=str(tmp / "ig.txt"),
        browser="firefox",
        download_mode="hybrid",
    )
    cfg.log_file = str(tmp / "logs" / "archiver.log")
    cfg.db_path = str(tmp / "suite.db")

    orig_simulate = browser_cookies.simulate_human_browsing
    orig_refresh = cookies.maybe_refresh_instagram_cookies
    orig_cmd_run = cli.cmd_run
    orig_sleep = time.sleep
    orig_write_running = loop_state.write_running
    orig_write_sleeping = loop_state.write_sleeping
    orig_scan_done = loop_state.scan_done
    orig_clear = loop_state.clear

    sim_calls: list[tuple[tuple, dict]] = []
    sim_outcome: list[object] = [True]

    def fake_simulate(*args, **kwargs):
        sim_calls.append((args, kwargs))
        outcome = sim_outcome[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    try:
        browser_cookies.simulate_human_browsing = fake_simulate

        # 0. Hybrid mode (default) skips standalone keepalive
        sim_calls.clear()
        sim_outcome[0] = True
        ok = cookies.maybe_refresh_instagram_cookies(cfg, db)
        check(ok is False, "ig keepalive: hybrid mode returns False")
        check(len(sim_calls) == 0, "ig keepalive: hybrid mode skips simulate_human_browsing")

        cfg.instagram.download_mode = "gallery-dl"

        # 1. Never refreshed + default download_enabled (True)
        sim_calls.clear()
        sim_outcome[0] = True
        ok = cookies.maybe_refresh_instagram_cookies(cfg, db)
        check(ok is True, "ig keepalive: initial refresh returns True")
        check(len(sim_calls) == 1, "ig keepalive: initial refresh calls simulate_human_browsing once")
        c_args, c_kwargs = sim_calls[0]
        check(
            c_args[0] == cfg.instagram.cookies_file and c_args[1:] == ("https://www.instagram.com/",),
            f"ig keepalive: forwarded positional args, got {c_args!r}",
        )
        check(
            c_kwargs.get("browser") == "firefox",
            f"ig keepalive: forwarded browser='firefox', got {c_kwargs.get('browser')!r}",
        )
        check(
            c_kwargs.get("required_cookies") == {"sessionid", "csrftoken", "ds_user_id"},
            f"ig keepalive: forwarded required_cookies, got {c_kwargs.get('required_cookies')!r}",
        )
        check(
            c_kwargs.get("blocked_url_parts") == ("/accounts/login/", "/challenge/"),
            f"ig keepalive: forwarded blocked_url_parts, got {c_kwargs.get('blocked_url_parts')!r}",
        )
        check(
            bool(db.meta_get("instagram_last_cookie_refresh")),
            "ig keepalive: timestamp written to db meta",
        )

        # 2. Recent refresh (<12h ago)
        recent_ts = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        db.meta_set("instagram_last_cookie_refresh", recent_ts)
        sim_calls.clear()
        ok = cookies.maybe_refresh_instagram_cookies(cfg, db)
        check(ok is False, "ig keepalive: recent refresh returns False")
        check(len(sim_calls) == 0, "ig keepalive: recent refresh skips simulate_human_browsing")

        # 3. Disabled by policy even with >48h old timestamp
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=49)).isoformat()
        db.meta_set("instagram_last_cookie_refresh", old_ts)
        store.set("download_enabled", False, platform="instagram")
        sim_calls.clear()
        ok = cookies.maybe_refresh_instagram_cookies(cfg, db)
        check(ok is False, "ig keepalive: disabled policy returns False")
        check(len(sim_calls) == 0, "ig keepalive: disabled policy skips simulate_human_browsing")
        check(
            db.meta_get("instagram_last_cookie_refresh") == old_ts,
            "ig keepalive: disabled policy preserves old timestamp",
        )

        # 4. Active again + >48h old timestamp: False, RuntimeError, True
        store.set("download_enabled", True, platform="instagram")

        sim_calls.clear()
        sim_outcome[0] = False
        ok = cookies.maybe_refresh_instagram_cookies(cfg, db)
        check(ok is False, "ig keepalive: False outcome returns False")
        check(len(sim_calls) == 1, "ig keepalive: False outcome invoked simulate_human_browsing")
        check(
            db.meta_get("instagram_last_cookie_refresh") == old_ts,
            "ig keepalive: False outcome preserves old timestamp",
        )

        sim_calls.clear()
        sim_outcome[0] = RuntimeError("boom")
        ok = cookies.maybe_refresh_instagram_cookies(cfg, db)
        check(ok is False, "ig keepalive: RuntimeError caught and returns False")
        check(len(sim_calls) == 1, "ig keepalive: RuntimeError case invoked simulate_human_browsing")
        check(
            db.meta_get("instagram_last_cookie_refresh") == old_ts,
            "ig keepalive: RuntimeError preserves old timestamp",
        )

        sim_calls.clear()
        sim_outcome[0] = True
        ok = cookies.maybe_refresh_instagram_cookies(cfg, db)
        check(ok is True, "ig keepalive: True outcome returns True")
        check(len(sim_calls) == 1, "ig keepalive: True outcome invoked simulate_human_browsing")
        new_ts = db.meta_get("instagram_last_cookie_refresh")
        check(
            bool(new_ts) and new_ts != old_ts,
            "ig keepalive: True outcome updates timestamp",
        )

        # 5. cmd_loop integration
        events: list[tuple] = []
        run_outcomes: list[object] = [0, KeyboardInterrupt()]

        def fake_refresh(c, d):
            events.append(("refresh", c, d))
            return False

        def fake_cmd_run(a, c, d, **kw):
            events.append(("run", a.platform))
            outcome = run_outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        cfg.instagram.stories_interval = 0
        cfg.refreshed = lambda: cfg
        cookies.maybe_refresh_instagram_cookies = fake_refresh
        cli.cmd_run = fake_cmd_run
        time.sleep = lambda *a, **k: None
        loop_state.write_running = lambda *a, **k: None
        loop_state.write_sleeping = lambda *a, **k: None
        loop_state.scan_done = lambda *a, **k: None
        loop_state.clear = lambda *a, **k: None

        loop_args = types.SimpleNamespace(
            min_sleep=1,
            max_sleep=1,
            max_fails=1,
            platform=None,
            user=None,
            ingest_interval=0,
        )
        rc = cli.cmd_loop(loop_args, cfg, db)
        check(rc == 0, "ig keepalive: cmd_loop exits cleanly with rc=0")
        check(
            len(events) >= 2 and events[0] == ("refresh", cfg, db) and events[1][0] == "run",
            f"ig keepalive: cmd_loop calls maybe_refresh_instagram_cookies(cfg, db) before cmd_run, got {events!r}",
        )
    finally:
        browser_cookies.simulate_human_browsing = orig_simulate
        cookies.maybe_refresh_instagram_cookies = orig_refresh
        cli.cmd_run = orig_cmd_run
        time.sleep = orig_sleep
        loop_state.write_running = orig_write_running
        loop_state.write_sleeping = orig_write_sleeping
        loop_state.scan_done = orig_scan_done
        loop_state.clear = orig_clear
        db.close()


def _unexpected_prompt(prompt: str = "") -> str:
    raise AssertionError(f"FAILED: unexpected confirmation prompt {prompt!r}")


def main() -> int:
    orig_input = builtins.input
    builtins.input = _unexpected_prompt
    try:
        scenario_purge_sent()
        scenario_reset_all()
        scenario_reset_failed_and_user()
        scenario_validate_chat_id()
        scenario_cmd_run()
        scenario_cmd_stories()
        scenario_cmd_loop()
        scenario_cmd_loop_lanes()
        scenario_loop_state_lanes()
        scenario_cmd_config()
        scenario_cmd_migrate()
        scenario_cmd_cookies_seed()
        scenario_ig_keepalive()
    finally:
        builtins.input = orig_input
    print(f"\nALL PASS ({_checks} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
