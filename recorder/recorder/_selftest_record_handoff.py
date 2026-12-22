"""
Self-test for recorder.cli._acquire_recorder_lock and cmd_record service handoff.

Pins the lock-acquisition polling contract: returns None immediately while
holding the InstanceLock when free, waits until an active InstanceLock holder
releases rather than giving up early, and returns the holder's PID without
holding the lock when it remains held past timeout_s.
Also covers cmd_record's unload/reload handoff and suppress-reload flag handling.

Run: PYTHONPATH=core:recorder python3 -m recorder._selftest_record_handoff
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
import tempfile
import threading
import time
import types
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import InstanceLock  # noqa: E402
from recorder.cli import _acquire_recorder_lock, cmd_record  # noqa: E402

_checks = 0


def check(cond: bool, label: str) -> None:
    global _checks
    _checks += 1
    if not cond:
        print(f"✗ FAIL: {label}")
        raise SystemExit(1)
    print(f"✓ {label}")


def _run_cmd_record(
    *,
    running: bool,
    on_record,
    leftover_flag: bool = False,
) -> types.SimpleNamespace:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        lock_dir = root / "locks"
        lock_dir.mkdir()
        state_dir = root / "state"
        flag_path = root / "suppress_reload"
        if leftover_flag:
            flag_path.write_text("1")

        config = types.SimpleNamespace(
            state_dir=state_dir,
            tiktok_cookies_file=root / "cookies.txt",
            output_dir=root / "out",
            stall_timeout_s=60,
            db_path=root / "queue.db",
            split_seconds=0,
            lock_path=root / "tiktok.lock",
        )

        class _FakeMachine:
            def record_once(self, _username: str) -> bool:
                return on_record(flag_path)

        real_lock = InstanceLock

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("recorder.cli.RecorderConfig.load", return_value=config))
            stack.enter_context(patch("recorder.cli._load_toml", return_value={}))
            stack.enter_context(
                patch(
                    "core.InstanceLock",
                    side_effect=lambda name, *a, **kw: real_lock(
                        name, *a, **{**kw, "lock_dir": lock_dir}
                    ),
                )
            )
            stack.enter_context(
                patch("core.paths.recorder_suppress_reload_flag", return_value=flag_path)
            )
            stack.enter_context(patch("recorder.capture.StreamCapture"))
            stack.enter_context(patch("recorder.enqueue.EnqueueClient"))
            stack.enter_context(patch("recorder.lock.TikTokLock"))
            stack.enter_context(patch("recorder.platforms.tiktok.TikTokLivePlatform"))
            stack.enter_context(patch("recorder.state.StateMachine", return_value=_FakeMachine()))
            stack.enter_context(patch("recorder.cli._signals.install_sync"))
            reload_mock = stack.enter_context(patch("recorder.cli._reload_recorder_service"))
            stack.enter_context(patch("recorder.cli._resolve_ops_bin", return_value="/x/ops"))
            run_mock = stack.enter_context(patch("recorder.cli.subprocess.run"))
            stack.enter_context(patch("recorder.cli._recorder_running", return_value=running))

            rc = None
            exc = None
            try:
                rc = cmd_record(argparse.Namespace(user="alice", no_reload=False))
            except Exception as e:
                exc = e

        return types.SimpleNamespace(
            rc=rc,
            exc=exc,
            run_calls=list(run_mock.call_args_list),
            reload_count=reload_mock.call_count,
            pid_exists=(state_dir / "pid").exists(),
            flag_exists=flag_path.exists(),
        )


def _test_cmd_record_handoff() -> None:
    res1 = _run_cmd_record(running=True, on_record=lambda _flag: True)
    check(res1.exc is None, "running recorder: no exception")
    check(
        len(res1.run_calls) == 1
        and res1.run_calls[0].args == (["/x/ops", "unload", "recorder", "--keep-enabled"],),
        "running recorder: ops unload called once with expected argv",
    )
    check(res1.rc == 0, "running recorder: exit code 0")
    check(res1.reload_count == 1, "running recorder: service reloaded once")
    check(not res1.pid_exists, "running recorder: pid file gone")

    res2 = _run_cmd_record(running=False, on_record=lambda _flag: True)
    check(res2.exc is None and res2.rc == 0, "not running: exits 0")
    check(len(res2.run_calls) == 0, "not running: subprocess.run not called")

    seen_flag: list[bool] = []

    def _check_cleared(flag: Path) -> bool:
        seen_flag.append(flag.exists())
        return True

    res3 = _run_cmd_record(running=False, on_record=_check_cleared, leftover_flag=True)
    check(res3.exc is None and res3.rc == 0, "leftover flag: exits 0")
    check(seen_flag == [False], "leftover flag: cleared before record_once")
    check(res3.reload_count == 1, "leftover flag: service reloaded once")

    def _create_flag(flag: Path) -> bool:
        flag.write_text("1")
        return True

    res4 = _run_cmd_record(running=False, on_record=_create_flag)
    check(res4.exc is None and res4.rc == 0, "suppress flag: exits 0")
    check(res4.reload_count == 0, "suppress flag: service not reloaded")
    check(not res4.flag_exists, "suppress flag: flag consumed")

    def _raise_err(_flag: Path) -> bool:
        raise RuntimeError("boom")

    res5 = _run_cmd_record(running=False, on_record=_raise_err)
    check(isinstance(res5.exc, RuntimeError), "record_once error: RuntimeError propagates")
    check(res5.reload_count == 1, "record_once error: service reloaded once")


def main() -> int:
    print("recorder.cli record-handoff self-test")
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)

        lock_dir_1 = root / "case1"
        lock_dir_1.mkdir()
        lock_1 = InstanceLock("recorder", lock_dir=lock_dir_1)
        try:
            t0 = time.monotonic()
            res_1 = _acquire_recorder_lock(lock_1, timeout_s=5.0, poll_s=0.1)
            elapsed_1 = time.monotonic() - t0
            probe_1 = InstanceLock("recorder", lock_dir=lock_dir_1).holder_pid()
        finally:
            lock_1.__exit__(None, None, None)
        check(
            res_1 is None and elapsed_1 < 0.5 and probe_1 == os.getpid(),
            "free lock → None in <0.5s and held by current pid",
        )

        lock_dir_2 = root / "case2"
        lock_dir_2.mkdir()
        holder_2 = InstanceLock("recorder", lock_dir=lock_dir_2)
        holder_2.__enter__()
        lock_2 = InstanceLock("recorder", lock_dir=lock_dir_2)
        timer = threading.Timer(1.0, holder_2.__exit__, args=(None, None, None))
        timer.start()
        try:
            t0 = time.monotonic()
            res_2 = _acquire_recorder_lock(lock_2, timeout_s=10.0, poll_s=0.1)
            elapsed_2 = time.monotonic() - t0
        finally:
            timer.join()
            holder_2.__exit__(None, None, None)
            lock_2.__exit__(None, None, None)
        check(
            res_2 is None and 0.9 <= elapsed_2 < 5.0,
            "holder released at 1.0s → waits for release and returns None",
        )

        lock_dir_3 = root / "case3"
        lock_dir_3.mkdir()
        holder_3 = InstanceLock("recorder", lock_dir=lock_dir_3)
        holder_3.__enter__()
        lock_3 = InstanceLock("recorder", lock_dir=lock_dir_3)
        try:
            res_3 = _acquire_recorder_lock(lock_3, timeout_s=0.5, poll_s=0.1)
        finally:
            lock_3.__exit__(None, None, None)
            holder_3.__exit__(None, None, None)
        check(
            res_3 == os.getpid(),
            "holder stays held past timeout → returns holder pid",
        )

    _test_cmd_record_handoff()

    print(f"\nALL PASS ({_checks} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
