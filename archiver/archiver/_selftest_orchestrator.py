"""
Focused validation for three uncovered Archiver paths: disk-full purge with
safebrake, auth recovery and the circuit breaker, and user-set reconciliation.

Run: python archiver/archiver/_selftest_orchestrator.py

Standalone (no pytest). Real PolicyStore and ItemStore on temp dirs, real
folder tree under a temp output_dir. Orchestrator methods are exercised on an
Archiver built with a SimpleNamespace config — no worker machinery, no CLI.
"""
import sys
import asyncio
import concurrent.futures
import logging
import tempfile
import types
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path

_repo = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_repo / "core"))
sys.path.insert(0, str(_repo / "archiver"))

from core import ItemStore, PolicyStore, ProtectionPolicy   # noqa: E402
import core.quarantine as q                                  # noqa: E402
from archiver.orchestrator import Archiver                   # noqa: E402
import archiver.orchestrator as orch                         # noqa: E402
from archiver.platforms import AuthError, AccountGoneError   # noqa: E402

OK = "✓"
_checks = 0


def check(cond: bool, label: str) -> None:
    global _checks
    if not cond:
        raise AssertionError(f"FAILED: {label}")
    _checks += 1
    print(f"{OK} {label}")


class FakePlatform:
    def __init__(self, name: str, users: tuple[str, ...],
                 script: list, recover_result: bool = True):
        self.name = name
        self.users = users
        self._script = list(script)
        self.recover_result = recover_result
        self.download_calls = 0
        self.recovery_calls = 0

    def download(self, username: str, db: ItemStore):
        self.download_calls += 1
        outcome = self._script.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def attempt_recovery(self) -> bool:
        self.recovery_calls += 1
        return self.recover_result


def _write_media(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = b"m" * 300
    path.write_bytes(data)
    return len(data)


def _add_row(db: ItemStore, platform: str, username: str,
             identifier: str, path: Path) -> None:
    db.add_item(source="archiver", platform=platform, username=username,
                identifier=identifier, file_path=str(path))


def _mark_sent(db: ItemStore, identifier: str) -> None:
    db.conn.execute("UPDATE items SET status='sent' WHERE identifier=?",
                    (identifier,))
    db.conn.commit()


def _tmp_archiver(tmp: Path) -> tuple[types.SimpleNamespace, Archiver,
                                      ItemStore, PolicyStore]:
    out = tmp / "archive"
    (out / "x").mkdir(parents=True)
    store = PolicyStore(tmp / "config.toml")
    config = types.SimpleNamespace(policy_store=store, output_dir=str(out),
                                   auth_failure_threshold=3)
    db = ItemStore.open(str(tmp / "suite.db"))
    archiver = Archiver(config, db)
    return config, archiver, db, store


def _run(coro):
    return asyncio.run(coro)


def main() -> int:
    # ── A. Disk-full purge and the ENOSPC branch ───────────────────────────
    tmp_a = Path(tempfile.mkdtemp())
    config_a, arch_a, db_a, store_a = _tmp_archiver(tmp_a)
    q.recorder_lock.live_recording_user = lambda: (False, None)

    out_a = Path(config_a.output_dir)
    f_alice_sent = out_a / "x" / "alice" / "sent.mp4"
    f_alice_pend = out_a / "x" / "alice" / "pending.mp4"
    f_bob_sent = out_a / "x" / "bob" / "sent.mp4"
    size_alice_sent = _write_media(f_alice_sent)
    _write_media(f_alice_pend)
    size_bob_sent = _write_media(f_bob_sent)
    _add_row(db_a, "x", "alice", "a-sent", f_alice_sent)
    _add_row(db_a, "x", "alice", "a-pending", f_alice_pend)
    _add_row(db_a, "x", "bob", "b-sent", f_bob_sent)
    _mark_sent(db_a, "a-sent")
    _mark_sent(db_a, "b-sent")

    freed = arch_a._purge_sent_files("x", "alice", db_a)
    check(freed == size_alice_sent,
          "purge returns the size of the removed sent file")
    check(not f_alice_sent.exists(),
          "alice's sent file is removed")
    check(f_alice_pend.exists(),
          "alice's pending file is untouched")
    check(f_bob_sent.exists(),
          "bob's sent file is untouched")

    # ── A.2 Safebrake protects a sent file from disk-full purge ────────────
    tmp_a2 = Path(tempfile.mkdtemp())
    config_a2, arch_a2, db_a2, store_a2 = _tmp_archiver(tmp_a2)
    out_a2 = Path(config_a2.output_dir)
    f_carol_sent = out_a2 / "x" / "carol" / "sent.mp4"
    _write_media(f_carol_sent)
    _add_row(db_a2, "x", "carol", "c-sent", f_carol_sent)
    _mark_sent(db_a2, "c-sent")
    store_a2.set(ProtectionPolicy.KEY, True, platform="x", username="carol")

    freed2 = arch_a2._purge_sent_files("x", "carol", db_a2)
    check(freed2 == 0,
          "purge returns 0 when the safebrake blocks deletion")
    check(f_carol_sent.exists(),
          "protected sent file is kept on disk")

    # ── A.3 ENOSPC recovery ────────────────────────────────────────────────
    tmp_a3 = Path(tempfile.mkdtemp())
    config_a3, arch_a3, db_a3, store_a3 = _tmp_archiver(tmp_a3)
    out_a3 = Path(config_a3.output_dir)
    f_a3_sent = out_a3 / "x" / "alice" / "sent.mp4"
    _write_media(f_a3_sent)
    _add_row(db_a3, "x", "alice", "a3-sent", f_a3_sent)
    _mark_sent(db_a3, "a3-sent")
    plat_a3 = FakePlatform("x", ("alice",),
                           [OSError(28, "No space left on device"), 5])
    res3 = _run(arch_a3._download_with_recovery(plat_a3, "alice", db_a3))
    check(res3 == {"count": 5},
          "ENOSPC retry returns the successful count")
    check(not f_a3_sent.exists(),
          "ENOSPC retry purged the sent file first")
    check(plat_a3.download_calls == 2,
          "download was called twice after one ENOSPC")

    # ── A.4 ENOSPC unresolved ──────────────────────────────────────────────
    tmp_a4 = Path(tempfile.mkdtemp())
    _, arch_a4, db_a4, _ = _tmp_archiver(tmp_a4)
    plat_a4 = FakePlatform("x", ("alice",),
                           [OSError(28, "No space"), OSError(28, "No space")])
    res4 = _run(arch_a4._download_with_recovery(plat_a4, "alice", db_a4))
    check(res4 == {"_error": {"status": "error",
                              "reason": "disk-full-unresolved"}},
          "second ENOSPC reports disk-full-unresolved")

    # ── A.5 Non-ENOSPC OSError propagates ──────────────────────────────────
    tmp_a5 = Path(tempfile.mkdtemp())
    _, arch_a5, db_a5, _ = _tmp_archiver(tmp_a5)
    plat_a5 = FakePlatform("x", ("alice",), [OSError(13, "Permission denied")])
    raised = None
    try:
        _run(arch_a5._download_with_recovery(plat_a5, "alice", db_a5))
    except OSError as exc:
        raised = exc
    check(raised is not None and raised.errno == 13,
          "non-ENOSPC OSError propagates with its errno")

    # ── B. Auth recovery and circuit breaker ───────────────────────────────
    tmp_b1 = Path(tempfile.mkdtemp())
    config_b1, arch_b1, db_b1, _ = _tmp_archiver(tmp_b1)
    plat_b1 = FakePlatform("x", ("alice",), [AuthError("x"), 7],
                           recover_result=True)
    res_b1 = _run(arch_b1._download_with_recovery(plat_b1, "alice", db_b1))
    check(res_b1 == {"count": 7},
          "auth recovery retry returns the successful count")
    check(db_b1.get_circuit("x")["consecutive_fails"] == 1,
          "one auth failure recorded in the circuit row")
    check("x" not in arch_b1._tripped,
          "platform not tripped after a successful recovery")
    check(plat_b1.recovery_calls == 1,
          "attempt_recovery called once")

    # ── B.2 Second auth failure trips the run flag, no second recovery ─────
    tmp_b2 = Path(tempfile.mkdtemp())
    _, arch_b2, db_b2, _ = _tmp_archiver(tmp_b2)
    plat_b2 = FakePlatform("x", ("alice",),
                           [AuthError("a"), AuthError("b")],
                           recover_result=True)
    res_b2 = _run(arch_b2._download_with_recovery(plat_b2, "alice", db_b2))
    check(res_b2["_error"]["status"] == "auth-failed",
          "double auth failure reports auth-failed")
    check("x" in arch_b2._tripped,
          "platform marked tripped for this run")
    check(plat_b2.recovery_calls == 1,
          "recovery not retried on the second consecutive failure")

    # ── B.3 Failed recovery leaves platform untripped ──────────────────────
    tmp_b3 = Path(tempfile.mkdtemp())
    _, arch_b3, db_b3, _ = _tmp_archiver(tmp_b3)
    plat_b3 = FakePlatform("x", ("alice",), [AuthError("a")],
                           recover_result=False)
    res_b3 = _run(arch_b3._download_with_recovery(plat_b3, "alice", db_b3))
    check(res_b3["_error"]["status"] == "auth-failed",
          "failed recovery reports auth-failed")
    check("x" not in arch_b3._tripped,
          "platform not tripped when recovery itself failed")
    check(plat_b3.download_calls == 1,
          "no download retry after failed recovery")

    # ── B.4 Threshold trip via _handle_auth_failure ────────────────────────
    tmp_b4 = Path(tempfile.mkdtemp())
    config_b4, arch_b4, db_b4, _ = _tmp_archiver(tmp_b4)
    db_b4.bump_circuit_fail("x", "prior")
    db_b4.bump_circuit_fail("x", "prior")
    plat_b4 = FakePlatform("x", ("alice",), [AuthError("third")],
                           recover_result=True)
    res_b4 = _run(arch_b4._download_with_recovery(plat_b4, "alice", db_b4))
    circ4 = db_b4.get_circuit("x")
    check(res_b4["_error"]["status"] == "auth-failed",
          "threshold hit reports auth-failed")
    check("x" in arch_b4._tripped,
          "platform tripped after reaching the threshold")
    until4 = datetime.strptime(circ4["tripped_until_utc"],
                               "%Y-%m-%dT%H:%M:%SZ").replace(
                                   tzinfo=timezone.utc)
    delta4 = until4 - datetime.now(timezone.utc)
    check(5.9 * 3600 <= delta4.total_seconds() <= 6.1 * 3600,
          "trip timestamp is ~6 hours from now")
    check(plat_b4.recovery_calls == 0,
          "recovery not attempted when the circuit trips")

    # ── B.5 AccountGoneError bans the user ─────────────────────────────────
    tmp_b5 = Path(tempfile.mkdtemp())
    config_b5, arch_b5, db_b5, store_b5 = _tmp_archiver(tmp_b5)
    q.recorder_lock.live_recording_user = lambda: (False, None)
    plat_b5 = FakePlatform("x", ("alice",), [AccountGoneError("suspended")])
    res_b5 = _run(arch_b5._download_with_recovery(plat_b5, "alice", db_b5))
    check(res_b5 == {"_error": {"status": "banned", "reason": "suspended"}},
          "AccountGoneError reports banned with the reason")
    check("alice" in store_b5.list_banned("x"),
          "gone account lands on the ban roster")

    # ── B.6 AccountGoneError retires after an AuthError ────────────────────
    tmp_b6 = Path(tempfile.mkdtemp())
    config_b6, arch_b6, db_b6, store_b6 = _tmp_archiver(tmp_b6)
    q.recorder_lock.live_recording_user = lambda: (False, None)
    plat_b6 = FakePlatform("x", ("alice",), [AuthError("expired"), AccountGoneError("deleted")])
    res_b6 = _run(arch_b6._download_with_recovery(plat_b6, "alice", db_b6))
    check(res_b6 == {"_error": {"status": "banned", "reason": "deleted"}},
          "AccountGoneError after an auth failure reports banned with the reason")
    check("alice" in store_b6.list_banned("x"),
          "gone account after an auth failure lands on the ban roster")

    # ── B.7 AccountGoneError retires after an OSError ──────────────────────
    tmp_b7 = Path(tempfile.mkdtemp())
    config_b7, arch_b7, db_b7, store_b7 = _tmp_archiver(tmp_b7)
    q.recorder_lock.live_recording_user = lambda: (False, None)
    plat_b7 = FakePlatform("x", ("alice",), [OSError(28, "No space left on device"), AccountGoneError("deleted")])
    res_b7 = _run(arch_b7._download_with_recovery(plat_b7, "alice", db_b7))
    check(res_b7 == {"_error": {"status": "banned", "reason": "deleted"}},
          "AccountGoneError after an OSError reports banned with the reason")
    check("alice" in store_b7.list_banned("x"),
          "gone account after an OSError lands on the ban roster")

    # ── C. Reconcile user set ──────────────────────────────────────────────
    tmp_c1 = Path(tempfile.mkdtemp())
    config_c1, arch_c1, db_c1, store_c1 = _tmp_archiver(tmp_c1)
    out_c1 = Path(config_c1.output_dir)
    (out_c1 / "x" / "bob").mkdir(parents=True)
    (out_c1 / "x" / "dave").mkdir(parents=True)
    (out_c1 / "x" / "erin").mkdir(parents=True)
    (out_c1 / "x" / ".deleted").mkdir(parents=True)
    (out_c1 / "x" / "loose.mp4").write_bytes(b"n" * 256)
    store_c1.mark_deleting("x", "dave")
    plat_c1 = FakePlatform("x", ("alice", "bob"), [])
    users_c1 = arch_c1._reconcile_users_for_platform(plat_c1, None)
    check(users_c1 == ("alice", "bob", "erin"),
          "roster union disk dirs, minus dot-dirs, plain files, mid-deleting")

    # ── C.2 user_filter bypasses disk discovery ────────────────────────────
    tmp_c2 = Path(tempfile.mkdtemp())
    _, arch_c2, _, _ = _tmp_archiver(tmp_c2)
    plat_c2 = FakePlatform("x", ("alice",), [])
    check(arch_c2._reconcile_users_for_platform(plat_c2, "@zed") == ("zed",),
          "user_filter returns only the requested user")

    # ── C.3 Missing platform directory falls back to roster ────────────────
    tmp_c3 = Path(tempfile.mkdtemp())
    _, arch_c3, _, _ = _tmp_archiver(tmp_c3)
    (Path(arch_c3.config.output_dir) / "x").rmdir()
    plat_c3 = FakePlatform("x", ("erin", "alice"), [])
    check(arch_c3._reconcile_users_for_platform(plat_c3, None)
          == ("alice", "erin"),
          "absent platform dir yields sorted roster only")

    # ── D. Stories lane auth backoff ────────────────────────────────────────
    tmp_d = Path(tempfile.mkdtemp())
    _, arch_d, _, store_d = _tmp_archiver(tmp_d)
    for u in ("u1", "u2", "u3"):
        store_d.add_user("instagram", u)
    arch_d.config.instagram = types.SimpleNamespace(stories_interval=1)
    arch_d.download_policy = types.SimpleNamespace(
        enabled_for=lambda _platform: True)

    async def fake_healthy(_platform):
        return True

    arch_d._ensure_platform_healthy = fake_healthy

    import archiver.platforms as ap
    real_ig_cls = ap.InstagramPlatform
    calls_d = []
    scripts = [("u1", "ok", 2), ("u2", "auth", None), ("u3", "ok", 1)]

    class FakeStoriesPlatform:
        def __init__(self, config):
            self.config = config
            self.users = ("u1", "u2", "u3")

        @staticmethod
        def stories_inter_user_delay():
            return 0

        def download_stories(self, username, db):
            calls_d.append(username)
            for name, kind, count in scripts:
                if name == username:
                    if kind == "auth":
                        raise AuthError("checkpoint")
                    return count
            return 0

    try:
        ap.InstagramPlatform = FakeStoriesPlatform
        res_d1 = _run(arch_d.run_stories())
        check(res_d1["instagram/u1 (stories)"]["status"] == "ok",
              "stories first user ok")
        check(res_d1["instagram/u1 (stories)"]["downloaded"] == 2,
              "stories first user downloaded 2")
        check(res_d1["instagram/u2 (stories)"]["status"] == "auth-failed",
              "stories second user auth-failed stops lane")
        check("instagram/u3 (stories)" not in res_d1,
              "stories third user skipped after auth failure")
        check(len(calls_d) == 2, "stories lane stops after auth failure")

        calls_d.clear()
        scripts[1] = ("u2", "gone", None)

        class FakeGoneStoriesPlatform(FakeStoriesPlatform):
            def download_stories(self, username, db):
                calls_d.append(username)
                for name, kind, count in scripts:
                    if name == username:
                        if kind == "gone":
                            raise AccountGoneError("gone")
                        return count
                return 0

        ap.InstagramPlatform = FakeGoneStoriesPlatform
        res_d2 = _run(arch_d.run_stories())
        check(res_d2["instagram/u2 (stories)"]["status"] == "gone",
              "stories gone account marked gone")
        check(res_d2["instagram/u3 (stories)"]["status"] == "ok",
              "stories lane continues after gone account")

        ap.InstagramPlatform = FakeStoriesPlatform
        scripts[:] = [("u1", "ok", 1), ("u2", "ok", 1), ("u3", "ok", 1)]
        calls_d.clear()
        store_d.remove_user("instagram", "u2")
        res_d3 = _run(arch_d.run_stories())
        check(calls_d == ["u1", "u3"] and "instagram/u2 (stories)" not in res_d3,
              "stories lane skips a user removed from the roster")
    finally:
        ap.InstagramPlatform = real_ig_cls

    # ── E. Instagram daily cycle orchestrator wiring ───────────────────────
    import json
    from core.daily_cycle import IG_DAILY_CYCLE_META_KEY, local_day_key

    tmp_e = Path(tempfile.mkdtemp())
    config_e, arch_e, db_e, store_e = _tmp_archiver(tmp_e)
    config_e.db_path = str(tmp_e / "suite.db")
    config_e.scan_jitter_s = 0.0
    config_e.instagram = types.SimpleNamespace(daily_min=2, daily_max=2)
    calls_e: list[str] = []

    class FakeDailyIGPlatform:
        name = "instagram"
        fetches = True

        def __init__(self, config):
            self.config = config
            self.users = ("u1", "u2", "u3", "u4", "u5")

        @staticmethod
        def maybe_refresh_stale_cookies() -> None:
            return

        @staticmethod
        def health_check():
            return ap.HealthStatus.ok()

        @staticmethod
        def inter_user_delay() -> float:
            return 0.0

        def download(self, username: str, db: ItemStore) -> int:
            calls_e.append(username)
            return 1

    scan_order_calls_e = 0
    priority_calls_e = 0
    real_scan_order = ItemStore.scan_order
    real_priority_users = arch_e._priority_users
    real_ig_cls_e = ap.InstagramPlatform

    def _spy_scan_order(self_db, *args, **kwargs):
        nonlocal scan_order_calls_e
        scan_order_calls_e += 1
        return real_scan_order(self_db, *args, **kwargs)

    def _spy_priority_users(*args, **kwargs):
        nonlocal priority_calls_e
        priority_calls_e += 1
        return real_priority_users(*args, **kwargs)

    try:
        ap.InstagramPlatform = FakeDailyIGPlatform
        ItemStore.scan_order = _spy_scan_order
        arch_e._priority_users = _spy_priority_users

        plat_e = FakeDailyIGPlatform(config_e)
        for u in plat_e.users:
            store_e.add_user(plat_e.name, u)
        run_time_e = datetime.now(timezone.utc)

        res_e1: dict[str, dict] = {}
        _run(arch_e._run_one_platform(
            plat_e, None, run_time_e, res_e1, None, asyncio.Semaphore(1),
        ))
        check(len(calls_e) == 2 and len(set(calls_e)) == 2
              and set(calls_e).issubset(set(plat_e.users)),
              "daily cycle run 1 downloads 2 distinct users from u1..u5")
        check(len(res_e1) == 2
              and all(v.get("status") == "ok" for v in res_e1.values()),
              "daily cycle run 1 records ok results for both users")
        raw_e1 = db_e.meta_get(IG_DAILY_CYCLE_META_KEY)
        check(raw_e1 is not None,
              "instagram_daily_cycle persisted in suite.db meta")
        state_e1 = json.loads(raw_e1)
        check(state_e1.get("day") == local_day_key(),
              "daily cycle state day matches local_day_key")
        check(len(state_e1.get("today_done", [])) == 2
              and set(state_e1["today_done"]) == set(calls_e),
              "daily cycle state records 2 today_done matching downloaded users")
        check(len(state_e1.get("remaining", [])) == 3,
              "daily cycle state leaves 3 remaining users")
        check(scan_order_calls_e == 0 and priority_calls_e == 0,
              "daily cycle bypasses scan_order and priority sweeps")

        calls_e.clear()
        res_e2: dict[str, dict] = {}
        _run(arch_e._run_one_platform(
            plat_e, None, run_time_e, res_e2, None, asyncio.Semaphore(1),
        ))
        check(res_e2 == {} and calls_e == [],
              "daily cycle run 2 same day skips all users")

        calls_e.clear()
        res_e3: dict[str, dict] = {}
        _run(arch_e._run_one_platform(
            plat_e, "u5", run_time_e, res_e3, None, asyncio.Semaphore(1),
        ))
        check(calls_e == ["u5"]
              and res_e3.get("instagram/u5", {}).get("status") == "ok",
              "user_filter='u5' bypasses exhausted daily cap")
    finally:
        ap.InstagramPlatform = real_ig_cls_e
        ItemStore.scan_order = real_scan_order
        arch_e._priority_users = real_priority_users
        db_e.close()

    # ── F. Daily report instrumentation in _run_one_platform ───────────────
    from core.daily_report import load_daily_summary

    tmp_f = Path(tempfile.mkdtemp())
    cfg_dir_f = tmp_f / "cfg"
    cfg_dir_f.mkdir(parents=True, exist_ok=True)
    (cfg_dir_f / "config.toml").write_text(
        '[platform.x]\nusers = ["u1", "u2", "u3"]\n',
        encoding="utf-8",
    )
    (cfg_dir_f / ".env").write_text("ENABLED_PLATFORMS=x\n", encoding="utf-8")

    config_f, arch_f, db_f, store_f = _tmp_archiver(tmp_f)
    for u in ("u1", "u2", "u3"):
        store_f.add_user("x", u)
    db_path_f = tmp_f / "suite.db"
    config_f.db_path = str(db_path_f)
    config_f.scan_jitter_s = 0.0
    calls_f: list[str] = []

    class FakeDailyXPlatform:
        name = "x"
        fetches = True

        def __init__(self, healthy: bool = True):
            self.users = ("u1", "u2", "u3")
            self.healthy = healthy

        @staticmethod
        def maybe_refresh_stale_cookies() -> None:
            return

        def health_check(self):
            return ap.HealthStatus.ok() if self.healthy else ap.HealthStatus.fail("expired")

        @staticmethod
        def attempt_recovery() -> bool:
            return False

        @staticmethod
        def inter_user_delay() -> float:
            return 0.0

        def download(self, username: str, db: ItemStore) -> int:
            calls_f.append(username)
            if username == "u1":
                return 1
            if username == "u2":
                arch_f._tripped.add("x")
                raise RuntimeError("boom")
            raise AssertionError(f"unexpected download for {username}")

    try:
        run_time_f = datetime.now(timezone.utc)
        plat_f = FakeDailyXPlatform(healthy=True)
        res_f1: dict[str, dict] = {}
        _run(arch_f._run_one_platform(
            plat_f, None, run_time_f, res_f1, None, asyncio.Semaphore(1),
        ))
        check(calls_f == ["u1", "u2"],
              "daily report run 1 scanned u1 and u2 before trip skipped u3")
        check(res_f1.get("x/u1", {}).get("status") == "ok"
              and res_f1.get("x/u2", {}).get("status") == "error"
              and res_f1.get("x/u3", {}).get("status") == "skipped",
              "daily report run 1 produced ok, error, and circuit-skipped results")

        sums_f1 = load_daily_summary(db_path_f, cfg_dir_f)
        check(len(sums_f1) == 1 and sums_f1[0].platform == "x",
              "load_daily_summary returns x platform summary")
        check(sums_f1[0].updated_users == ("u1",),
              "daily summary lists u1 in updated_users")
        check(set(sums_f1[0].failed_users) == {"u2", "u3"}
              and sums_f1[0].failed_users.get("u2") == "boom"
              and sums_f1[0].failed_users.get("u3") == "circuit-tripped",
              "daily summary records u2 boom and u3 circuit-tripped in failed_users")
        check(sums_f1[0].platform_error is None,
              "daily summary has no platform_error after healthy run")

        arch_f2 = Archiver(config_f, db_f)
        plat_f.healthy = False
        res_f2: dict[str, dict] = {}
        _run(arch_f2._run_one_platform(
            plat_f, None, run_time_f, res_f2, None, asyncio.Semaphore(1),
        ))
        check(res_f2 == {} and "x" in arch_f2._tripped,
              "daily report run 2 unhealthy platform trips and skips scan")
        sums_f2 = load_daily_summary(db_path_f, cfg_dir_f)
        check(len(sums_f2) == 1
              and sums_f2[0].platform_error == "health check failed",
              "daily summary records platform_error == 'health check failed'")
    finally:
        db_f.close()

    # ── G. Mid-walk ban/remove/delete is honoured (F37) ────────────────────
    tmp_g = Path(tempfile.mkdtemp())
    config_g, arch_g, db_g, store_g = _tmp_archiver(tmp_g)
    config_g.db_path = str(tmp_g / "suite.db")
    config_g.scan_jitter_s = 0.0
    config_g.priority_reinject_users = 1
    config_g.priority_reinject_seconds = 1e9
    for u in ("p", "u1", "u2", "u3", "u4"):
        store_g.add_user("x", u)
    q.recorder_lock.live_recording_user = lambda: (False, None)
    arch_g._priority_users = lambda *a, **k: {"p"}
    calls_g: list[str] = []

    class FakeWalkXPlatform:
        name = "x"
        fetches = True

        def __init__(self):
            self.users = ("p", "u1", "u2", "u3", "u4")

        @staticmethod
        def maybe_refresh_stale_cookies() -> None:
            return

        @staticmethod
        def health_check():
            return ap.HealthStatus.ok()

        @staticmethod
        def attempt_recovery() -> bool:
            return False

        @staticmethod
        def inter_user_delay() -> float:
            return 0.0

        def download(self, username: str, db: ItemStore) -> int:
            calls_g.append(username)
            if username == "p":
                other = PolicyStore(tmp_g / "config.toml")
                other.remove_user("x", "u3")
                other.mark_deleting("x", "u4")
                other.remove_user("x", "u4")
                raise AccountGoneError("suspended")
            return 0

    try:
        res_g: dict[str, dict] = {}
        _run(arch_g._run_one_platform(
            FakeWalkXPlatform(), None, datetime.now(timezone.utc),
            res_g, None, asyncio.Semaphore(1),
        ))
        check(bool(calls_g) and calls_g[0] == "p" and calls_g.count("p") == 1,
              "banned priority user is not rescanned at re-injection")
        check(res_g.get("x/p", {}).get("status") == "banned",
              "banned priority user keeps its banned result")
        check(sorted(calls_g) == ["p", "u1", "u2"],
              "users removed or deleting mid-walk are not downloaded")
        check("x/u3" not in res_g and "x/u4" not in res_g,
              "skipped mid-walk users get no result entry")
    finally:
        db_g.close()

    # Lane runs filter platforms AFTER validation; overrides for users on
    # other platforms must still validate against the full roster.
    tmp = Path(tempfile.mkdtemp())
    config, archiver, db, store = _tmp_archiver(tmp)
    store.set("priority", True, platform="x", username="xu")
    store.set("priority", True, platform="x", username="typo_user")
    config.reconcile_after_run = False

    orig_build = orch.build_platforms
    warnings: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.levelno == logging.WARNING:
                warnings.append(record.getMessage())

    async def _noop_run_platforms(platforms, user_filter, run_time, results,
                                  on_user=None, on_platform_done=None,
                                  on_quiet=None):
        return None

    handler = _Capture()
    logger = logging.getLogger("archiver.orchestrator")
    logger.addHandler(handler)
    orch.build_platforms = lambda _config: [
        FakePlatform("instagram", ("igu",), []),
        FakePlatform("x", ("xu",), []),
    ]
    archiver._run_platforms = _noop_run_platforms
    archiver._report_banned = lambda: None
    try:
        _run(archiver.run(platform_filter="instagram", shared_tail=False))
    finally:
        orch.build_platforms = orig_build
        logger.removeHandler(handler)
        db.close()
    check(not any('[platform.x.user."xu"]' in w for w in warnings),
          "lane run does not warn on another platform's valid override")
    check(sum(1 for w in warnings if '[platform.x.user."typo_user"]' in w) == 1,
          "lane run warns once on a typo override for another platform")

    # _verify_output_dir: concurrent probes and unwritable dir
    tmp = Path(tempfile.mkdtemp())
    config, archiver, db, _ = _tmp_archiver(tmp)
    out_dir = Path(config.output_dir)
    before = sorted(p.name for p in out_dir.iterdir())
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            probe_results = list(
                pool.map(lambda _: archiver._verify_output_dir(), range(400))
            )
        after = sorted(p.name for p in out_dir.iterdir())
        with unittest.mock.patch(
            "tempfile.TemporaryFile",
            side_effect=PermissionError(13, "denied"),
        ):
            unwritable = archiver._verify_output_dir()
    finally:
        db.close()
    check(len(probe_results) == 400 and all(r is True for r in probe_results),
          "_verify_output_dir returns True across 400 concurrent calls")
    check(after == before,
          "_verify_output_dir leaves output_dir entries unchanged")
    check(unwritable is False,
          "_verify_output_dir returns False when output_dir is unwritable")

    print(f"\nALL PASS ({_checks} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
