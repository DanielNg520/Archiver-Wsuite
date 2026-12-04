"""
Selftest for PolicyStore cross-instance/process concurrency, reload() error
resilience, Config.refreshed(), and cli.cmd_loop roster refresh.
Also covers roster_watch new-user detection and service restart wiring.

Run: python -m archiver._selftest_roster_refresh

Standalone (no pytest). Isolates all config, log, state, and output paths
inside a single temporary directory before importing core or archiver.
"""
from __future__ import annotations

import atexit
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

_repo = Path(__file__).resolve().parents[2]
for _path in (_repo / "core", _repo / "archiver", _repo / "ops"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

_ISO_ROOT = Path(tempfile.mkdtemp(prefix="archiver_selftest_roster_"))
atexit.register(shutil.rmtree, _ISO_ROOT, ignore_errors=True)

os.environ["ARCHIVER_CONFIG_HOME"] = str(_ISO_ROOT / "config_home")
os.environ["ARCHIVER_SUITE_CONFIG"] = str(_ISO_ROOT / "suite" / "config.toml")
os.environ["LOG_FILE"] = str(_ISO_ROOT / "logs" / "archiver.log")
os.environ["STATE_DIR"] = str(_ISO_ROOT / "state")
os.environ["OUTPUT_DIR"] = str(_ISO_ROOT / "output")
os.environ["ENABLED_PLATFORMS"] = "x"
os.environ["X_AUTH_TOKEN"] = "fake_auth_token"
os.environ["X_CT0"] = "fake_ct0"
os.environ["X_TWID"] = "fake_twid"

from core import ItemStore, PolicyStore       # noqa: E402
from archiver.config import Config            # noqa: E402
import archiver.cli as cli                    # noqa: E402
import archiver.loop_state as loop_state      # noqa: E402
import archiver.roster_watch as roster_watch  # noqa: E402
from ops.health import LABELS                 # noqa: E402

OK = "✓"
_checks = 0


def check(cond: bool, label: str) -> None:
    global _checks
    if not cond:
        raise AssertionError(f"FAILED: {label}")
    _checks += 1
    print(f"{OK} {label}")


def scenario_concurrent_loop_and_cli() -> None:
    cfg_path = _ISO_ROOT / "case1" / "config.toml"
    seed = PolicyStore(cfg_path)
    seed.add_user("x", "alice")

    loop_store = PolicyStore(cfg_path)
    cli_store = PolicyStore(cfg_path)

    check(cli_store.add_user("x", "bob") is True, "case1: cli adds bob")
    check(
        loop_store.ban_user(
            "x", "alice", reason="suspended", detected_at="2026-12-03T00:00:00Z"
        )
        is True,
        "case1: loop bans alice",
    )

    fresh = PolicyStore(cfg_path)
    check(fresh.list_users("x") == ("bob",), "case1: disk keeps bob and drops alice")
    check(fresh.list_banned("x") == ("alice",), "case1: disk records alice ban")
    check(
        fresh.banned_details("x").get("alice")
        == {"reason": "suspended", "detected_at": "2026-12-03T00:00:00Z"},
        "case1: disk keeps alice ban metadata",
    )


def scenario_stale_mutators_preserve_added_user() -> None:
    base = _ISO_ROOT / "case2"

    # 1. set
    p = base / "set.toml"
    stale = PolicyStore(p)
    PolicyStore(p).add_user("x", "added_user")
    stale.set("timeout", 30, platform="x")
    fresh = PolicyStore(p)
    check("added_user" in fresh.list_users("x"), "case2/set: preserves added user")
    check(fresh.get("timeout", platform="x") == 30, "case2/set: persists set value")

    # 2. unset
    p = base / "unset.toml"
    PolicyStore(p).set("timeout", 30, platform="x")
    stale = PolicyStore(p)
    PolicyStore(p).add_user("x", "added_user")
    check(stale.unset("timeout", platform="x") is True, "case2/unset: returns True")
    fresh = PolicyStore(p)
    check("added_user" in fresh.list_users("x"), "case2/unset: preserves added user")
    check(fresh.get("timeout", platform="x") is None, "case2/unset: persists removal")

    # 3. remove_user
    p = base / "remove_user.toml"
    PolicyStore(p).add_user("x", "victim")
    stale = PolicyStore(p)
    PolicyStore(p).add_user("x", "added_user")
    check(stale.remove_user("x", "victim") is True, "case2/remove_user: returns True")
    fresh = PolicyStore(p)
    check(
        fresh.list_users("x") == ("added_user",),
        "case2/remove_user: preserves added user and removes victim",
    )

    # 4. unban_user
    p = base / "unban_user.toml"
    PolicyStore(p).ban_user("x", "old_ban", reason="r", detected_at="2026-01-01")
    stale = PolicyStore(p)
    PolicyStore(p).add_user("x", "added_user")
    check(stale.unban_user("x", "old_ban") is True, "case2/unban_user: returns True")
    fresh = PolicyStore(p)
    check(
        "added_user" in fresh.list_users("x"),
        "case2/unban_user: preserves added user",
    )
    check("old_ban" not in fresh.list_banned("x"), "case2/unban_user: persists unban")

    # 5. mark_deleting
    p = base / "mark_deleting.toml"
    stale = PolicyStore(p)
    PolicyStore(p).add_user("x", "added_user")
    check(
        stale.mark_deleting("x", "del_u", requested_at="2026-01-01") is True,
        "case2/mark_deleting: returns True",
    )
    fresh = PolicyStore(p)
    check(
        "added_user" in fresh.list_users("x"),
        "case2/mark_deleting: preserves added user",
    )
    check(
        "del_u" in fresh.list_deleting("x"),
        "case2/mark_deleting: persists deletion mark",
    )

    # 6. set_deleting_field
    p = base / "set_deleting_field.toml"
    PolicyStore(p).mark_deleting("x", "del_u", requested_at="2026-01-01")
    stale = PolicyStore(p)
    PolicyStore(p).add_user("x", "added_user")
    check(
        stale.set_deleting_field("x", "del_u", "trashed_at", "2026-01-02") is True,
        "case2/set_deleting_field: returns True",
    )
    fresh = PolicyStore(p)
    check(
        "added_user" in fresh.list_users("x"),
        "case2/set_deleting_field: preserves added user",
    )
    check(
        fresh.deleting_details("x").get("del_u", {}).get("trashed_at") == "2026-01-02",
        "case2/set_deleting_field: persists field update",
    )

    # 7. unmark_deleting
    p = base / "unmark_deleting.toml"
    PolicyStore(p).mark_deleting("x", "del_u", requested_at="2026-01-01")
    stale = PolicyStore(p)
    PolicyStore(p).add_user("x", "added_user")
    check(
        stale.unmark_deleting("x", "del_u") is True,
        "case2/unmark_deleting: returns True",
    )
    fresh = PolicyStore(p)
    check(
        "added_user" in fresh.list_users("x"),
        "case2/unmark_deleting: preserves added user",
    )
    check(
        "del_u" not in fresh.list_deleting("x"),
        "case2/unmark_deleting: persists unmark",
    )


def scenario_multiprocess_add_users() -> None:
    cfg_path = _ISO_ROOT / "case3" / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)

    n_procs = 4
    per_proc = 25
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(p or os.getcwd() for p in sys.path)

    worker_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from core import PolicyStore\n"
        "store = PolicyStore(Path(sys.argv[1]))\n"
        "prefix, count = sys.argv[2], int(sys.argv[3])\n"
        "for i in range(count):\n"
        "    if not store.add_user('x', f'{prefix}_{i}'):\n"
        "        raise RuntimeError(f'duplicate or failed add: {prefix}_{i}')\n"
    )

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_code, str(cfg_path), f"p{idx}", str(per_proc)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for idx in range(n_procs)
    ]

    for idx, proc in enumerate(procs):
        _out, err = proc.communicate(timeout=30)
        check(proc.returncode == 0, f"case3: worker p{idx} exited 0 ({err.strip()})")

    fresh = PolicyStore(cfg_path)
    users = fresh.list_users("x")
    expected = {f"p{p}_{i}" for p in range(n_procs) for i in range(per_proc)}
    check(
        len(users) == n_procs * per_proc and set(users) == expected,
        f"case3: all {n_procs * per_proc} concurrent users present",
    )


def scenario_reload_and_malformed() -> None:
    cfg_path = _ISO_ROOT / "case4" / "config.toml"
    writer = PolicyStore(cfg_path)
    writer.add_user("x", "alice")

    reader = PolicyStore(cfg_path)
    check(reader.list_users("x") == ("alice",), "case4: reader sees initial user")

    writer.add_user("x", "bob")
    check(reader.list_users("x") == ("alice",), "case4: stale before reload")
    reader.reload()
    check(reader.list_users("x") == ("alice", "bob"), "case4: reload picks up change")

    cfg_path.write_text("not valid toml = = [\n", encoding="utf-8")
    raised = False
    try:
        reader.reload()
    except RuntimeError:
        raised = True
    check(raised, "case4: reload raises RuntimeError on malformed config")
    check(
        reader.list_users("x") == ("alice", "bob"),
        "case4: failed reload keeps previous data",
    )

    cfg_path.write_bytes(b'[platform.x]\nusers = ["caf\xe9"]\n')
    raised_utf8 = False
    try:
        reader.reload()
    except RuntimeError:
        raised_utf8 = True
    check(raised_utf8, "case4: reload raises RuntimeError on non-UTF-8 config")


def scenario_config_refreshed() -> None:
    suite_cfg = Path(os.environ["ARCHIVER_SUITE_CONFIG"])
    suite_cfg.unlink(missing_ok=True)

    seed = PolicyStore()
    seed.add_user("x", "u1")
    seed.add_user("x", "u2")

    orig = Config.load()
    check(orig.x is not None and orig.x.users == ("u1", "u2"), "case5: initial x.users")

    other = PolicyStore()
    other.ban_user("x", "u1", reason="suspended", detected_at="2026-12-03T00:00:00Z")
    other.add_user("x", "u3")

    refreshed = orig.refreshed()
    check(
        refreshed.x is not None and refreshed.x.users == ("u2", "u3"),
        "case5: refreshed config reflects ban and add",
    )
    check(
        orig.x is not None and orig.x.users == ("u1", "u2"),
        "case5: original config x.users unchanged",
    )
    check(
        refreshed.policy_store is orig.policy_store,
        "case5: policy_store is same object",
    )


def scenario_cmd_loop_roster_refresh() -> None:
    suite_cfg = Path(os.environ["ARCHIVER_SUITE_CONFIG"])
    suite_cfg.unlink(missing_ok=True)

    seed = PolicyStore()
    seed.add_user("x", "keep_user")
    seed.add_user("x", "ban_user")

    cfg = Config.load()
    Path(cfg.db_path).parent.mkdir(parents=True, exist_ok=True)
    Path(cfg.log_file).parent.mkdir(parents=True, exist_ok=True)
    db = ItemStore.open(cfg.db_path)

    recorded_rosters: list[tuple[str, ...] | None] = []

    def fake_cmd_run(args, run_config, run_db, **kw):
        recorded_rosters.append(run_config.x.users if run_config.x else None)
        if len(recorded_rosters) == 1:
            PolicyStore(run_config.policy_store.path).ban_user(
                "x",
                "ban_user",
                reason="suspended",
                detected_at="2026-12-03T00:00:00Z",
            )
            return 0
        raise KeyboardInterrupt()

    orig_cmd_run = cli.cmd_run
    orig_sleep = time.sleep
    orig_write_running = loop_state.write_running
    orig_write_sleeping = loop_state.write_sleeping
    orig_scan_done = loop_state.scan_done
    orig_clear = loop_state.clear

    try:
        cli.cmd_run = fake_cmd_run
        time.sleep = lambda *a, **k: None
        loop_state.write_running = lambda *a, **k: None
        loop_state.write_sleeping = lambda *a, **k: None
        loop_state.scan_done = lambda *a, **k: None
        loop_state.clear = lambda *a, **k: None

        args = types.SimpleNamespace(
            min_sleep=1,
            max_sleep=1,
            max_fails=1,
            platform="x",
            user=None,
            ingest_interval=0,
        )
        cli.cmd_loop(args, cfg, db)
    finally:
        cli.cmd_run = orig_cmd_run
        time.sleep = orig_sleep
        loop_state.write_running = orig_write_running
        loop_state.write_sleeping = orig_write_sleeping
        loop_state.scan_done = orig_scan_done
        loop_state.clear = orig_clear
        db.close()

    check(len(recorded_rosters) == 2, "case6: cmd_run called twice")
    check(
        recorded_rosters[0] == ("keep_user", "ban_user"),
        "case6: first run receives full initial roster",
    )
    check(
        recorded_rosters[1] == ("keep_user",),
        "case6: second run receives roster without banned user",
    )


def scenario_roster_watch_semantics() -> None:
    cfg_path = _ISO_ROOT / "case7" / "config.toml"
    store = PolicyStore(cfg_path)
    store.add_user("x", "alice")
    cfg = types.SimpleNamespace(
        enabled_platforms=frozenset({"x", "tiktok"}),
        policy_store=store,
    )
    watch = roster_watch.RosterWatch(cfg)

    check(watch.observe(cfg) == frozenset(), "case7: unchanged roster returns empty")

    store.add_user("x", "bob")
    check(watch.observe(cfg) == frozenset(), "case7: add settles on first observe")
    check(
        watch.observe(cfg) == frozenset({("x", "bob")}),
        "case7: second observe reports added user",
    )
    check(
        watch.observe(cfg) == frozenset({("x", "bob")}),
        "case7: third observe keeps added user until cleared",
    )
    watch.clear()
    check(watch.observe(cfg) == frozenset(), "case7: clear empties pending users")

    store.add_user("x", "carol")
    check(watch.observe(cfg) == frozenset(), "case7: consecutive add 1 settles")
    store.add_user("tiktok", "dave")
    check(watch.observe(cfg) == frozenset(), "case7: consecutive add 2 settles")
    check(
        watch.observe(cfg) == frozenset({("x", "carol"), ("tiktok", "dave")}),
        "case7: consecutive adds report together once settled",
    )
    watch.clear()

    store.add_user("x", "eve")
    check(watch.observe(cfg) == frozenset(), "case7: add before removal settles")
    store.remove_user("x", "eve")
    check(
        watch.observe(cfg) == frozenset(),
        "case7: removed before settling returns empty",
    )
    check(
        watch.observe(cfg) == frozenset(),
        "case7: later tick after early removal stays empty",
    )

    store.remove_user("x", "carol")
    check(watch.observe(cfg) == frozenset(), "case7: removal alone never reports")
    check(watch.observe(cfg) == frozenset(), "case7: removal stays empty on next tick")
    store.add_user("x", "carol")
    check(
        watch.observe(cfg) == frozenset(),
        "case7: re-added user settles on first observe",
    )
    check(
        watch.observe(cfg) == frozenset({("x", "carol")}),
        "case7: re-added user reports after settling",
    )
    watch.clear()

    store.add_user("instagram", "ig_user")
    check(
        watch.observe(cfg) == frozenset(),
        "case7: disabled platform add first observe empty",
    )
    check(
        watch.observe(cfg) == frozenset(),
        "case7: disabled platform add never reports",
    )


def scenario_restart_if_users_added() -> None:
    check(
        roster_watch.ARCHIVER_LABEL == LABELS["archiver"],
        "case8: ARCHIVER_LABEL equals ops.health.LABELS['archiver']",
    )

    cfg_path = _ISO_ROOT / "case8" / "config.toml"
    store = PolicyStore(cfg_path)
    store.add_user("x", "alice")
    cfg = types.SimpleNamespace(
        enabled_platforms=frozenset({"x"}),
        policy_store=store,
    )
    watch = roster_watch.RosterWatch(cfg)
    lock = threading.Lock()
    logger = logging.getLogger("selftest.roster")

    orig_running_pid = roster_watch._service.running_pid
    orig_restart = roster_watch._service.restart
    pid_value = os.getpid()
    restart_calls: list[tuple[str, bool]] = []
    restart_result = (True, "ok")

    def fake_restart(label: str) -> tuple[bool, str]:
        restart_calls.append((label, lock.locked()))
        return restart_result

    try:
        roster_watch._service.running_pid = lambda _label: pid_value
        roster_watch._service.restart = fake_restart

        store.add_user("x", "bob")
        roster_watch.restart_if_users_added(watch, cfg, lock, logger)
        check(
            len(restart_calls) == 0,
            "case8: first call after add does not restart",
        )
        roster_watch.restart_if_users_added(watch, cfg, lock, logger)
        check(
            restart_calls == [(roster_watch.ARCHIVER_LABEL, True)],
            "case8: second call restarts once with label and lock held",
        )
        check(not lock.locked(), "case8: lock released after restart")

        watch.clear()
        restart_calls.clear()
        restart_result = (False, "boom")
        store.add_user("x", "carol")
        roster_watch.restart_if_users_added(watch, cfg, lock, logger)
        roster_watch.restart_if_users_added(watch, cfg, lock, logger)
        check(len(restart_calls) == 1, "case8: failed restart attempted once")
        roster_watch.restart_if_users_added(watch, cfg, lock, logger)
        check(len(restart_calls) == 2, "case8: failed restart retries on next call")

        watch.clear()
        restart_calls.clear()
        restart_result = (True, "ok")
        pid_value = os.getpid() + 1
        store.add_user("x", "dave")
        roster_watch.restart_if_users_added(watch, cfg, lock, logger)
        roster_watch.restart_if_users_added(watch, cfg, lock, logger)
        check(
            len(restart_calls) == 0,
            "case8: non-service process never calls restart",
        )
        check(
            watch.observe(cfg) == frozenset(),
            "case8: non-service clears pending users",
        )
    finally:
        roster_watch._service.running_pid = orig_running_pid
        roster_watch._service.restart = orig_restart


def scenario_cmd_loop_roster_watch_wiring() -> None:
    suite_cfg = Path(os.environ["ARCHIVER_SUITE_CONFIG"])
    suite_cfg.unlink(missing_ok=True)

    seed = PolicyStore()
    seed.add_user("x", "keep_user")

    cfg = Config.load()
    PolicyStore().add_user("x", "new_user")

    Path(cfg.db_path).parent.mkdir(parents=True, exist_ok=True)
    Path(cfg.log_file).parent.mkdir(parents=True, exist_ok=True)
    db = ItemStore.open(cfg.db_path)

    called_event = threading.Event()
    recorded: list[tuple] = []

    class FakeArchiver:
        def __init__(self, config, arch_db) -> None:
            self.config = config
            self.db = arch_db
            self.ingest_lock = None

        async def ingest_sweep(self) -> int:
            return 0

        def housekeeping(self) -> None:
            pass

    def fake_restart_if_users_added(watch, config, ingest_lock, logger) -> None:
        recorded.append((watch, config, ingest_lock, logger))
        watch.observe(config)
        called_event.set()

    def fake_cmd_run(*_a, **_kw):
        called_event.wait(timeout=20)
        raise KeyboardInterrupt()

    ls_names = (
        "write_running",
        "write_sleeping",
        "scan_done",
        "clear",
        "lane_running",
        "lane_sleeping",
        "lane_exit",
        "lane_stopped",
        "lane_quiet",
    )
    orig_ls = {name: getattr(loop_state, name) for name in ls_names}
    orig_archiver = cli.Archiver
    orig_cmd_run = cli.cmd_run
    orig_restart_if_users_added = roster_watch.restart_if_users_added
    orig_running_pid = roster_watch._service.running_pid
    orig_restart = roster_watch._service.restart

    try:
        for name in ls_names:
            setattr(loop_state, name, lambda *a, **k: None)
        cli.Archiver = FakeArchiver
        cli.cmd_run = fake_cmd_run
        roster_watch.restart_if_users_added = fake_restart_if_users_added
        roster_watch._service.running_pid = lambda _label: os.getpid() + 1
        roster_watch._service.restart = lambda _label: (False, "unexpected")

        args = types.SimpleNamespace(
            min_sleep=1,
            max_sleep=1,
            max_fails=1,
            platform="x",
            user=None,
            ingest_interval=30,
        )
        cli.cmd_loop(args, cfg, db)
    finally:
        for name, fn in orig_ls.items():
            setattr(loop_state, name, fn)
        cli.Archiver = orig_archiver
        cli.cmd_run = orig_cmd_run
        roster_watch.restart_if_users_added = orig_restart_if_users_added
        roster_watch._service.running_pid = orig_running_pid
        roster_watch._service.restart = orig_restart
        db.close()

    check(bool(recorded), "case9: restart_if_users_added wrapper was called")
    received_watch, received_config, received_lock, _logger = recorded[0]
    check(
        received_config.x is not None and "new_user" in received_config.x.users,
        "case9: refreshed config includes new_user",
    )
    check(
        hasattr(received_lock, "acquire"),
        "case9: ingest_lock has acquire attribute",
    )
    check(
        received_watch.observe(received_config) == frozenset({("x", "new_user")}),
        "case9: second observe settles to new_user from startup baseline",
    )


def scenario_platform_block_isolation() -> None:
    suite_cfg = Path(os.environ["ARCHIVER_SUITE_CONFIG"])
    suite_cfg.unlink(missing_ok=True)

    env_keys = ("ENABLED_PLATFORMS", "X_AUTH_TOKEN", "X_CT0", "X_TWID")
    saved_env = {k: os.environ.get(k) for k in env_keys}
    os.environ["ENABLED_PLATFORMS"] = "x,tiktok"
    try:
        seed = PolicyStore()
        seed.add_user("x", "a")
        seed.add_user("tiktok", "t1")

        os.environ.pop("X_AUTH_TOKEN", None)
        load_ok = True
        initial = None
        try:
            initial = Config.load()
        except Exception:
            load_ok = False
        check(
            load_ok and initial is not None,
            "case10: Config.load does not raise when X_AUTH_TOKEN is missing",
        )
        check(
            initial.x is None,
            "case10: missing X_AUTH_TOKEN leaves x block None",
        )
        check(
            initial.tiktok is not None and initial.tiktok.users == ("t1",),
            "case10: healthy tiktok block loads when x fails",
        )

        os.environ["X_AUTH_TOKEN"] = saved_env["X_AUTH_TOKEN"] or "fake_auth_token"
        cfg = Config.load()
        check(cfg.x is not None, "case10: restored X_AUTH_TOKEN loads x block")

        os.environ.pop("X_AUTH_TOKEN", None)
        PolicyStore().add_user("x", "b")
        PolicyStore().add_user("tiktok", "t2")
        r = cfg.refreshed()
        check(r.x is not None and r.x.users == ("a", "b")
              and r.x.auth_token == cfg.x.auth_token,
              "case10: broken x block keeps previous settings with the live roster")
        check(
            r.tiktok is not None and r.tiktok.users == ("t1", "t2"),
            "case10: healthy tiktok block still refreshes",
        )

        PolicyStore().set("download_enabled", False, platform="x")
        r_off = cfg.refreshed()
        check(
            r_off.x is not None,
            "case10: download-off x block builds without credentials",
        )
        PolicyStore().set("download_enabled", True, platform="x")
        r_on = r_off.refreshed()
        check(
            r_on.x is None,
            "case10: enabling download without credentials turns x off, not the credential-less block",
        )
        PolicyStore().unset("download_enabled", platform="x")

        os.environ["X_AUTH_TOKEN"] = saved_env["X_AUTH_TOKEN"] or "fake_auth_token"
        suite_cfg.write_text("not valid toml = = [\n", encoding="utf-8")
        refreshed_ok = True
        r2 = None
        try:
            r2 = cfg.refreshed()
        except Exception:
            refreshed_ok = False
        check(
            refreshed_ok and r2 is not None,
            "case10: refreshed does not raise on malformed config.toml",
        )
        check(
            r2.x is not None
            and r2.x.users == ("a", "b")
            and r2.tiktok is not None
            and r2.tiktok.users == ("t1", "t2"),
            "case10: malformed config.toml keeps last good roster",
        )
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        suite_cfg.unlink(missing_ok=True)


def main() -> int:
    scenario_concurrent_loop_and_cli()
    scenario_stale_mutators_preserve_added_user()
    scenario_multiprocess_add_users()
    scenario_reload_and_malformed()
    scenario_config_refreshed()
    scenario_platform_block_isolation()
    scenario_cmd_loop_roster_refresh()
    scenario_roster_watch_semantics()
    scenario_restart_if_users_added()
    scenario_cmd_loop_roster_watch_wiring()
    print(f"ALL PASS ({_checks} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
