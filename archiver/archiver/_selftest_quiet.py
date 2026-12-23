"""Standalone selftest for Q1 quiet-window config parsing and scan-loop enforcement.

Run: python archiver/archiver/_selftest_quiet.py
"""

import asyncio
import dataclasses
import os
import sys
import tempfile
import time
import types
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

_repo = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_repo / "core"))
sys.path.insert(0, str(_repo / "archiver"))

from core import ItemStore, PolicyStore                        # noqa: E402
import core.quarantine as q                                    # noqa: E402
from archiver.config import (                                  # noqa: E402
    Pacing,
    _IG_PACING_DEFAULTS,
    _TIKTOK_PACING_DEFAULTS,
    _X_PACING_DEFAULTS,
)
from archiver.orchestrator import Archiver                     # noqa: E402
import archiver.orchestrator as orch                           # noqa: E402
import archiver.platforms as ap                                # noqa: E402

OK = "✓"
_checks = 0
_ENV_PREFIX = "QSELFTEST"
_ENV_KEY = f"{_ENV_PREFIX}_QUIET_HOURS"


def check(cond: bool, label: str) -> None:
    global _checks
    if not cond:
        raise AssertionError(f"FAILED: {label}")
    _checks += 1
    print(f"{OK} {label}")


def _tmp_archiver(tmp: Path) -> tuple[types.SimpleNamespace, Archiver,
                                      ItemStore, PolicyStore]:
    out = tmp / "archive"
    (out / "x").mkdir(parents=True, exist_ok=True)
    store = PolicyStore(tmp / "config.toml")
    config = types.SimpleNamespace(policy_store=store, output_dir=str(out),
                                   auth_failure_threshold=3)
    db = ItemStore.open(str(tmp / "suite.db"))
    archiver = Archiver(config, db)
    return config, archiver, db, store


def _run(coro):
    return asyncio.run(coro)


class _FakeNoQuietPlatform:
    name = "x"
    fetches = True
    users = ("a", "b", "c")

    def __init__(self) -> None:
        self.last_not_found = False
        self.delays: list[int] = []
        self.order: list[str] = []

    def maybe_refresh_stale_cookies(self) -> None:
        pass

    def health_check(self):
        return ap.HealthStatus.ok()

    def attempt_recovery(self) -> bool:
        return False

    def inter_user_delay(self) -> float:
        self.delays.append(len(self.order))
        return 0.0

    def download(self, username: str, db: ItemStore) -> int:
        self.order.append(username)
        return 0


class _FakeXPlatform(_FakeNoQuietPlatform):
    quiet_hours = (1, 8)


class _FakeTikTokPlatform(_FakeNoQuietPlatform):
    name = "tiktok"


def _parse_quiet_env(
    value: str | None,
    *,
    defaults: Pacing,
) -> tuple[int, int] | None:
    prev = os.environ.get(_ENV_KEY)
    try:
        if value is None:
            os.environ.pop(_ENV_KEY, None)
        else:
            os.environ[_ENV_KEY] = value
        return Pacing.from_env(_ENV_PREFIX, defaults=defaults).quiet_hours
    finally:
        if prev is None:
            os.environ.pop(_ENV_KEY, None)
        else:
            os.environ[_ENV_KEY] = prev


def _run_scan(
    plat: _FakeNoQuietPlatform,
    wait_fn: Callable[[int], float],
    *,
    on_quiet: Callable[[str, float], None] | None = None,
    lock_fn: Callable[[], bool] = lambda: False,
) -> tuple[list[tuple[tuple[int, int] | None, str]], list[float], dict]:
    quiet_calls: list[tuple[tuple[int, int] | None, str]] = []
    sleeps: list[float] = []

    def fake_quiet(hours: tuple[int, int] | None, salt: str = "") -> float:
        quiet_calls.append((hours, salt))
        return wait_fn(len(quiet_calls))

    async def fake_sleep(seconds: float, result=None):
        sleeps.append(seconds)
        return result

    orig_live = q.recorder_lock.live_recording_user
    orig_lock = orch.tiktok_lock_held
    orig_quiet = orch.quiet_wait_seconds
    orig_sleep = orch.asyncio.sleep
    q.recorder_lock.live_recording_user = lambda: (False, None)
    orch.tiktok_lock_held = lock_fn
    orch.quiet_wait_seconds = fake_quiet
    orch.asyncio.sleep = fake_sleep
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            config, arch, _, store = _tmp_archiver(tmp)
            for u in plat.users:
                store.add_user(plat.name, u)
            config.db_path = str(tmp / "suite.db")
            config.scan_jitter_s = 0.0
            arch._priority_users = lambda *a, **k: set()

            res: dict = {}
            _run(
                arch._run_one_platform(
                    plat,
                    None,
                    datetime.now(timezone.utc),
                    res,
                    None,
                    asyncio.Semaphore(1),
                    on_quiet=on_quiet,
                )
            )
    finally:
        q.recorder_lock.live_recording_user = orig_live
        orch.tiktok_lock_held = orig_lock
        orch.quiet_wait_seconds = orig_quiet
        orch.asyncio.sleep = orig_sleep

    return quiet_calls, sleeps, res


def _test_config() -> None:
    check(_X_PACING_DEFAULTS.quiet_hours == (1, 8), "X pacing default quiet_hours is (1, 8)")
    check(_TIKTOK_PACING_DEFAULTS.quiet_hours == (1, 8), "TikTok pacing default quiet_hours is (1, 8)")
    check(_IG_PACING_DEFAULTS.quiet_hours == (1, 8), "IG pacing default quiet_hours is (1, 8)")

    custom_defaults = dataclasses.replace(_X_PACING_DEFAULTS, quiet_hours=(3, 9))

    check(
        _parse_quiet_env(None, defaults=custom_defaults) == (3, 9),
        "unset quiet_hours uses defaults.quiet_hours",
    )
    for raw in ("", "   "):
        check(
            _parse_quiet_env(raw, defaults=custom_defaults) is None,
            f"blank quiet_hours ({raw!r}) disables window (None)",
        )

    check(
        _parse_quiet_env("22-06", defaults=custom_defaults) == (22, 6),
        "quiet_hours '22-06' parses to (22, 6)",
    )
    check(
        _parse_quiet_env("1-8", defaults=custom_defaults) == (1, 8),
        "quiet_hours '1-8' parses to (1, 8)",
    )

    for bad in ("25-03", "5-5", "abc", "1-2-3"):
        check(
            _parse_quiet_env(bad, defaults=custom_defaults) == (3, 9),
            f"malformed quiet_hours {bad!r} falls back to defaults.quiet_hours",
        )


def _test_scan() -> None:
    plat1 = _FakeXPlatform()
    calls1, sleeps1, res1 = _run_scan(plat1, lambda _n: 0.0)
    check(len(calls1) == 3, "case 1: quiet_wait_seconds called once per user")
    check(
        all(hours == plat1.quiet_hours and salt == "x" for hours, salt in calls1),
        "case 1: quiet_wait_seconds received plat.quiet_hours and salt='x'",
    )
    check(not any(s > 0.0 for s in sleeps1), "case 1: no positive quiet sleep recorded")
    check(len(plat1.delays) == 2, "case 1: inter_user_delay called twice (before 2nd and 3rd users)")
    check(
        len(plat1.order) == 3 and set(plat1.order) == {"a", "b", "c"},
        "case 1: all three users scanned",
    )
    check(
        all(res1.get(f"x/{u}", {}).get("status") == "ok" for u in plat1.users),
        "case 1: all three user results have status 'ok'",
    )

    plat2 = _FakeXPlatform()
    calls2, sleeps2, res2 = _run_scan(plat2, lambda n: 3600.0 if n == 2 else 0.0)
    check(len(calls2) == 3, "case 2: quiet_wait_seconds called once per user")
    check(sleeps2.count(3600.0) == 1, "case 2: recorded sleeps include exactly one 3600.0")
    check(
        len(plat2.delays) == 1 and plat2.delays == [2],
        "case 2: inter_user_delay called once before the 3rd user only",
    )
    check(
        len(plat2.order) == 3 and set(plat2.order) == {"a", "b", "c"},
        "case 2: all three users scanned",
    )
    check(
        all(res2.get(f"x/{u}", {}).get("status") == "ok" for u in plat2.users),
        "case 2: all three user results have status 'ok'",
    )

    plat3 = _FakeNoQuietPlatform()
    check(not hasattr(plat3, "quiet_hours"), "case 3: platform lacks quiet_hours attribute")
    calls3, sleeps3, res3 = _run_scan(plat3, lambda _n: 0.0)
    check(len(calls3) == 3, "case 3: quiet_wait_seconds called once per user")
    check(
        all(hours is None and salt == "x" for hours, salt in calls3),
        "case 3: quiet_wait_seconds received hours=None when attribute missing",
    )
    check(not any(s > 0.0 for s in sleeps3), "case 3: no positive quiet sleep recorded")
    check(
        len(plat3.order) == 3 and set(plat3.order) == {"a", "b", "c"},
        "case 3: all three users scanned",
    )
    check(
        all(res3.get(f"x/{u}", {}).get("status") == "ok" for u in plat3.users),
        "case 3: all three user results have status 'ok'",
    )

    hook: list[tuple[str, float]] = []
    t0 = time.time()
    _run_scan(
        _FakeXPlatform(),
        lambda n: 3600.0 if n == 2 else 0.0,
        on_quiet=lambda name, until: hook.append((name, until)),
    )
    t1 = time.time()
    check(len(hook) == 1, "case 4: on_quiet called once, only for the quiet pause")
    check(hook[0][0] == "x", "case 4: on_quiet receives the platform name")
    check(
        t0 + 3600.0 <= hook[0][1] <= t1 + 3600.0,
        "case 4: on_quiet until = now + wait",
    )

    def _raise_quiet(_name: str, _until: float) -> None:
        raise RuntimeError("boom")

    plat5 = _FakeXPlatform()
    _, _, res5 = _run_scan(
        plat5,
        lambda n: 3600.0 if n == 2 else 0.0,
        on_quiet=_raise_quiet,
    )
    check(
        len(plat5.order) == 3,
        "case 5: raising on_quiet does not break the run: all three users scanned",
    )
    check(
        all(res5.get(f"x/{u}", {}).get("status") == "ok" for u in plat5.users),
        "case 5: raising on_quiet does not break the run: all results have status 'ok'",
    )


def _test_recorder_wait() -> None:
    plat6 = _FakeTikTokPlatform()
    hook6: list[tuple[str, float]] = []
    held_downloads6: list[int] = []
    lock6_calls = 0

    def lock6() -> bool:
        nonlocal lock6_calls
        lock6_calls += 1
        if lock6_calls <= 3:
            held_downloads6.append(len(plat6.order))
            return True
        return False

    _, sleeps6, res6 = _run_scan(
        plat6,
        lambda _n: 0.0,
        on_quiet=lambda name, until: hook6.append((name, until)),
        lock_fn=lock6,
    )
    check(
        sorted(plat6.order) == ["a", "b", "c"],
        "case 6: all three users downloaded once each after lock released",
    )
    check(
        all(res6.get(f"tiktok/{u}", {}).get("status") == "ok" for u in plat6.users),
        "case 6: all three user results have status 'ok'",
    )
    check(
        sleeps6.count(orch._RECORDER_POLL_S) == 3,
        "case 6: exactly three sleeps of _RECORDER_POLL_S",
    )
    check(
        len(hook6) == 3 and all(name == "tiktok" for name, _ in hook6),
        "case 6: on_quiet called 3 times with name 'tiktok'",
    )
    check(
        held_downloads6 == [0, 0, 0],
        "case 6: nothing downloaded while lock was held",
    )

    plat7 = _FakeTikTokPlatform()
    hook7: list[tuple[str, float]] = []
    lock7_calls = 0

    def lock7() -> bool:
        nonlocal lock7_calls
        lock7_calls += 1
        return lock7_calls <= 2

    _, sleeps7, _ = _run_scan(
        plat7,
        lambda n: 3600.0 if n == 2 else 0.0,
        on_quiet=lambda name, until: hook7.append((name, until)),
        lock_fn=lock7,
    )
    check(
        sleeps7.count(3600.0) == 1,
        "case 7: recorded sleeps include 3600.0 once",
    )
    check(
        sleeps7.count(orch._RECORDER_POLL_S) == 1,
        "case 7: recorded sleeps include _RECORDER_POLL_S once",
    )
    check(
        sorted(plat7.order) == ["a", "b", "c"],
        "case 7: all three users downloaded",
    )

    plat8 = _FakeTikTokPlatform()
    _, sleeps8, res8 = _run_scan(
        plat8,
        lambda _n: 0.0,
        lock_fn=lambda: True,
    )
    check(not plat8.order, "case 8: nothing downloaded when lock held without hook")
    check(
        orch._RECORDER_POLL_S not in sleeps8,
        "case 8: no sleep of _RECORDER_POLL_S without hook",
    )
    check(
        all(
            res8.get(f"tiktok/{u}", {}).get("status") == "partial"
            and "recorder live" in res8.get(f"tiktok/{u}", {}).get("reason", "")
            for u in plat8.users
        ),
        "case 8: every status is 'partial' with 'recorder live' in reason",
    )

    plat9 = _FakeNoQuietPlatform()
    hook9: list[tuple[str, float]] = []
    _, sleeps9, res9 = _run_scan(
        plat9,
        lambda _n: 0.0,
        on_quiet=lambda name, until: hook9.append((name, until)),
        lock_fn=lambda: True,
    )
    check(
        orch._RECORDER_POLL_S not in sleeps9 and not hook9,
        "case 9: non-tiktok platform does not wait on tiktok lock",
    )
    check(
        sorted(plat9.order) == ["a", "b", "c"],
        "case 9: all three users downloaded",
    )
    check(
        all(res9.get(f"x/{u}", {}).get("status") == "ok" for u in plat9.users),
        "case 9: all three user results have status 'ok'",
    )

    def _raise_quiet(_name: str, _until: float) -> None:
        raise RuntimeError("boom")

    plat10 = _FakeTikTokPlatform()
    lock10_calls = 0

    def lock10() -> bool:
        nonlocal lock10_calls
        lock10_calls += 1
        return lock10_calls <= 1

    _run_scan(
        plat10,
        lambda _n: 0.0,
        on_quiet=_raise_quiet,
        lock_fn=lock10,
    )
    check(
        sorted(plat10.order) == ["a", "b", "c"],
        "case 10: raising on_quiet during recorder wait still downloads all three users",
    )


def main() -> int:
    _test_config()
    _test_scan()
    _test_recorder_wait()
    print(f"ALL PASS ({_checks} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
