"""
Self-test for recorder.cli._acquire_recorder_lock (manual-record handoff wait).

Pins the lock-acquisition polling contract: returns None immediately while
holding the InstanceLock when free, waits until an active InstanceLock holder
releases rather than giving up early, and returns the holder's PID without
holding the lock when it remains held past timeout_s.

Run: PYTHONPATH=core:recorder python3 -m recorder._selftest_record_handoff
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import InstanceLock  # noqa: E402
from recorder.cli import _acquire_recorder_lock  # noqa: E402

_checks = 0


def check(cond: bool, label: str) -> None:
    global _checks
    _checks += 1
    if not cond:
        print(f"✗ FAIL: {label}")
        raise SystemExit(1)
    print(f"✓ {label}")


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

    print(f"\nALL PASS ({_checks} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
