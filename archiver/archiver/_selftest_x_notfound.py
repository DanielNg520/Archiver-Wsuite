"""
Regression selftests for lanes ADR L1 (X1, X2, X3): XPlatform log-based
not-found/auth/gone detection, per-instance streak and persistent strike
handling, and Orchestrator inter-user delay skipping.

Run: python archiver/archiver/_selftest_x_notfound.py

Standalone (no pytest). Real ItemStore and PolicyStore on temp dirs,
monkeypatched gallery_dl.job.DownloadJob — no network, no real sleeps.
"""
import asyncio
import logging
import sys
import tempfile
import types
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import gallery_dl.job

_repo = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_repo / "core"))
sys.path.insert(0, str(_repo / "archiver"))

from core import ItemStore, PolicyStore                        # noqa: E402
import core.quarantine as q                                    # noqa: E402
from archiver.config import Pacing                             # noqa: E402
from archiver.orchestrator import Archiver                     # noqa: E402
import archiver.platforms as ap                                # noqa: E402
from archiver.platforms import (                               # noqa: E402
    AccountGoneError,
    AuthError,
    XPlatform,
)

OK = "✓"
_checks = 0

_FAKE_BEHAVIORS: dict[str, dict] = {}
_FAKE_OUTPUT_DIR: Path | None = None
_FAKE_MEDIA_SEQ = 0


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


def _make_x_config(tmp: Path, users: tuple[str, ...]) -> types.SimpleNamespace:
    out = tmp / "archive"
    state = tmp / "state"
    (out / "x").mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    pacing = Pacing(
        sleep_request_min=0,
        sleep_request_max=0,
        sleep_min=0,
        sleep_max=0,
        sleep_429=0,
        retries=0,
        user_gap_min=0,
        user_gap_max=0,
    )
    xcfg = types.SimpleNamespace(
        users=users,
        auth_token="t",
        ct0="c" * 160,
        twid="u%3D1",
        pacing=pacing,
    )
    return types.SimpleNamespace(
        output_dir=str(out),
        state_dir=str(state),
        x=xcfg,
    )


class _FakeDownloadJob:
    def __init__(self, url: str) -> None:
        self.url = url
        self.pathfmt = None

    def run(self) -> None:
        global _FAKE_MEDIA_SEQ
        self.pathfmt = object()
        parts = urlparse(self.url).path.strip("/").split("/")
        username = parts[0] if parts else ""
        spec = _FAKE_BEHAVIORS.get(username, {})
        logger = logging.getLogger("twitter")
        for line in spec.get("lines", ()):
            logger.error(line)
        if spec.get("write_media") and _FAKE_OUTPUT_DIR is not None:
            _FAKE_MEDIA_SEQ += 1
            user_dir = _FAKE_OUTPUT_DIR / "x" / username
            user_dir.mkdir(parents=True, exist_ok=True)
            media_path = user_dir / f"20261128_{_FAKE_MEDIA_SEQ}_1.jpg"
            media_path.write_bytes(b"x" * 300)


_FAKE_DATAJOB_URLS: list[str] = []
_FAKE_DATAJOB_ALIVE = True


class _FakeDataJob:
    def __init__(self, url: str, file=None, **kwargs) -> None:
        self.url = url
        self.exception = None
        self.data: list = []

    def run(self) -> None:
        _FAKE_DATAJOB_URLS.append(self.url)
        if _FAKE_DATAJOB_ALIVE:
            self.data.append((2, {"category": "twitter", "subcategory": "info", "id": 1, "name": "ok"}))
        else:
            self.data.append((2, {"category": "twitter", "subcategory": "info"}))


class FakeXPlatform:
    name = "x"
    fetches = True
    users = ("gone", "nf", "ok1", "ok2")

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
        self.last_not_found = username == "nf"
        if username == "gone":
            raise AccountGoneError("suspended")
        return 0


def _test_x1_x2_notfound() -> None:
    global _FAKE_OUTPUT_DIR, _FAKE_DATAJOB_ALIVE
    orig_download_job = gallery_dl.job.DownloadJob
    orig_data_job = gallery_dl.job.DataJob
    gallery_dl.job.DownloadJob = _FakeDownloadJob
    gallery_dl.job.DataJob = _FakeDataJob
    try:
        # 1. X1 suspended + detector handler cleanup
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_x_config(tmp, ("susp_user",))
            _FAKE_OUTPUT_DIR = Path(cfg.output_dir)
            _FAKE_BEHAVIORS.clear()
            _FAKE_BEHAVIORS["susp_user"] = {
                "lines": ["NotFoundError: User is suspended"],
            }
            db = ItemStore.open(str(tmp / "suite.db"))
            plat = XPlatform(cfg)
            raised_gone = False
            try:
                plat.download("susp_user", db)
            except AccountGoneError:
                raised_gone = True
            twitter_leaked = any(
                isinstance(h, ap._ExtractorErrorDetector)
                for h in logging.getLogger("twitter").handlers
            )
            gdl_leaked = any(
                isinstance(h, ap._ExtractorErrorDetector)
                for h in logging.getLogger("gallery_dl").handlers
            )
            check(
                raised_gone and not twitter_leaked and not gdl_leaked,
                "1. X1 suspended raises AccountGoneError and cleans detector handlers",
            )

        # 2. X1 auth
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_x_config(tmp, ("auth_user",))
            _FAKE_OUTPUT_DIR = Path(cfg.output_dir)
            _FAKE_BEHAVIORS.clear()
            _FAKE_BEHAVIORS["auth_user"] = {
                "lines": ["AuthRequired: authenticated cookies needed"],
            }
            db = ItemStore.open(str(tmp / "suite.db"))
            plat = XPlatform(cfg)
            raised_auth = False
            try:
                plat.download("auth_user", db)
            except AuthError:
                raised_auth = True
            check(raised_auth, "2. X1 auth raises AuthError")

        # 3. Age gate
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_x_config(tmp, ("age_user",))
            _FAKE_OUTPUT_DIR = Path(cfg.output_dir)
            _FAKE_BEHAVIORS.clear()
            _FAKE_BEHAVIORS["age_user"] = {
                "lines": ["NotFoundError: User is age-restricted"],
            }
            db = ItemStore.open(str(tmp / "suite.db"))
            plat = XPlatform(cfg)
            new = plat.download("age_user", db)
            check(
                new == 0 and plat.last_not_found is False,
                "3. Age gate returns 0, no exception, last_not_found False",
            )

        # 4. Deferred strike (session never alive)
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_x_config(tmp, ("nf_first",))
            _FAKE_OUTPUT_DIR = Path(cfg.output_dir)
            _FAKE_BEHAVIORS.clear()
            _FAKE_BEHAVIORS["nf_first"] = {
                "lines": ["NotFoundError: Requested user could not be found"],
            }
            db = ItemStore.open(str(tmp / "suite.db"))
            plat = XPlatform(cfg)
            new = plat.download("nf_first", db)
            check(
                new == 0
                and plat.last_not_found is True
                and db.meta_get("x_notfound:nf_first") is None,
                "4. Deferred strike: first user not-found writes no meta strike",
            )

        # 5. Strikes across 3 alive runs
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_x_config(tmp, ("alive_ok", "dead_u"))
            _FAKE_OUTPUT_DIR = Path(cfg.output_dir)
            _FAKE_BEHAVIORS.clear()
            _FAKE_BEHAVIORS["alive_ok"] = {"lines": []}
            _FAKE_BEHAVIORS["dead_u"] = {
                "lines": ["NotFoundError: Requested user could not be found"],
            }
            db = ItemStore.open(str(tmp / "suite.db"))

            plat1 = XPlatform(cfg)
            plat1.download("alive_ok", db)
            plat1.download("dead_u", db)
            m1 = db.meta_get("x_notfound:dead_u")

            plat2 = XPlatform(cfg)
            plat2.download("alive_ok", db)
            plat2.download("dead_u", db)
            m2 = db.meta_get("x_notfound:dead_u")

            plat3 = XPlatform(cfg)
            plat3.download("alive_ok", db)
            raised_strike3 = False
            try:
                plat3.download("dead_u", db)
            except AccountGoneError:
                raised_strike3 = True
            m3 = db.meta_get("x_notfound:dead_u")

            check(
                m1 == "1" and m2 == "2" and raised_strike3 and m3 == "0",
                "5. Strikes: 1 -> 2 -> AccountGoneError and meta reset to 0",
            )

        # 6. Strike reset when previously struck user is found
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_x_config(tmp, ("alive_ok", "flaky_u"))
            _FAKE_OUTPUT_DIR = Path(cfg.output_dir)
            _FAKE_BEHAVIORS.clear()
            _FAKE_BEHAVIORS["alive_ok"] = {"lines": []}
            _FAKE_BEHAVIORS["flaky_u"] = {
                "lines": ["NotFoundError: Requested user could not be found"],
            }
            db = ItemStore.open(str(tmp / "suite.db"))

            plat1 = XPlatform(cfg)
            plat1.download("alive_ok", db)
            plat1.download("flaky_u", db)
            before_reset = db.meta_get("x_notfound:flaky_u")

            _FAKE_BEHAVIORS["flaky_u"] = {"lines": []}
            plat2 = XPlatform(cfg)
            plat2.download("flaky_u", db)
            after_reset = db.meta_get("x_notfound:flaky_u")

            check(
                before_reset == "1" and after_reset == "0",
                "6. Reset: struck user found in later run resets meta to 0",
            )

        # 7. Streak resets on a found zero-new user
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            nf_users = tuple(f"nf_{i}" for i in range(8))
            users = ("ok_a", *nf_users[:4], "ok_b", *nf_users[4:])
            cfg = _make_x_config(tmp, users)
            _FAKE_OUTPUT_DIR = Path(cfg.output_dir)
            _FAKE_BEHAVIORS.clear()
            _FAKE_BEHAVIORS["ok_a"] = {"lines": []}
            _FAKE_BEHAVIORS["ok_b"] = {"lines": []}
            for u in nf_users:
                _FAKE_BEHAVIORS[u] = {
                    "lines": ["NotFoundError: Requested user could not be found"],
                }
            db = ItemStore.open(str(tmp / "suite.db"))
            plat = XPlatform(cfg)
            auth_tripped = False
            try:
                for u in users:
                    plat.download(u, db)
            except AuthError:
                auth_tripped = True
            check(
                not auth_tripped,
                "7. Streak resets on found zero-new user (no AuthError on 4+found+4)",
            )

        # 8. Streak trips at 5 consecutive not-found users; no strike meta written
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            users = tuple(f"nf_trip_{i}" for i in range(5))
            cfg = _make_x_config(tmp, users)
            _FAKE_OUTPUT_DIR = Path(cfg.output_dir)
            _FAKE_BEHAVIORS.clear()
            for u in users:
                _FAKE_BEHAVIORS[u] = {
                    "lines": ["NotFoundError: Requested user could not be found"],
                }
            db = ItemStore.open(str(tmp / "suite.db"))
            plat = XPlatform(cfg)
            tripped_on_index = -1
            for idx, u in enumerate(users):
                try:
                    plat.download(u, db)
                except AuthError:
                    tripped_on_index = idx
                    break
            no_strikes = all(db.meta_get(f"x_notfound:{u}") is None for u in users)
            check(
                tripped_on_index == 4 and no_strikes,
                "8. Streak trips on 5th consecutive not-found with no strike meta written",
            )

        # 11. Live session: 7 adjacent dead after a resolved user
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            nf_users = tuple(f"nf_live_{i}" for i in range(7))
            users = ("ok_a", *nf_users)
            cfg = _make_x_config(tmp, users)
            _FAKE_OUTPUT_DIR = Path(cfg.output_dir)
            _FAKE_BEHAVIORS.clear()
            _FAKE_BEHAVIORS["ok_a"] = {"lines": []}
            for u in nf_users:
                _FAKE_BEHAVIORS[u] = {
                    "lines": ["NotFoundError: Requested user could not be found"],
                }
            _FAKE_DATAJOB_URLS.clear()
            _FAKE_DATAJOB_ALIVE = True
            db = ItemStore.open(str(tmp / "suite.db"))
            plat = XPlatform(cfg)
            auth_tripped = False
            try:
                for u in users:
                    plat.download(u, db)
            except AuthError:
                auth_tripped = True
            all_struck = all(db.meta_get(f"x_notfound:{u}") == "1" for u in nf_users)
            check(
                not auth_tripped
                and _FAKE_DATAJOB_URLS == ["https://x.com/ok_a/info"]
                and all_struck,
                "11. Live session: probe resets the streak; 7 dead after a resolved user strike, no AuthError",
            )

        # 12. Dead session after a resolved user
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            nf_users = tuple(f"nf_dead_{i}" for i in range(5))
            users = ("ok_a", *nf_users)
            cfg = _make_x_config(tmp, users)
            _FAKE_OUTPUT_DIR = Path(cfg.output_dir)
            _FAKE_BEHAVIORS.clear()
            _FAKE_BEHAVIORS["ok_a"] = {"lines": []}
            for u in nf_users:
                _FAKE_BEHAVIORS[u] = {
                    "lines": ["NotFoundError: Requested user could not be found"],
                }
            _FAKE_DATAJOB_URLS.clear()
            _FAKE_DATAJOB_ALIVE = False
            db = ItemStore.open(str(tmp / "suite.db"))
            plat = XPlatform(cfg)
            tripped_on_index = -1
            for idx, u in enumerate(users):
                try:
                    plat.download(u, db)
                except AuthError:
                    tripped_on_index = idx
                    break
            check(
                tripped_on_index == 5
                and _FAKE_DATAJOB_URLS == ["https://x.com/ok_a/info"],
                "12. Dead session: failed probe still raises AuthError on the 5th dead",
            )
        _FAKE_DATAJOB_ALIVE = True

        # 13. No resolved user this run: no probe, AuthError on the 5th
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            users = tuple(f"nf_noprobe_{i}" for i in range(5))
            cfg = _make_x_config(tmp, users)
            _FAKE_OUTPUT_DIR = Path(cfg.output_dir)
            _FAKE_BEHAVIORS.clear()
            for u in users:
                _FAKE_BEHAVIORS[u] = {
                    "lines": ["NotFoundError: Requested user could not be found"],
                }
            _FAKE_DATAJOB_URLS.clear()
            db = ItemStore.open(str(tmp / "suite.db"))
            plat = XPlatform(cfg)
            tripped_on_index = -1
            for idx, u in enumerate(users):
                try:
                    plat.download(u, db)
                except AuthError:
                    tripped_on_index = idx
                    break
            check(
                tripped_on_index == 4 and _FAKE_DATAJOB_URLS == [],
                "13. No resolved user this run: no probe, AuthError on the 5th",
            )

        # 14. Persisted x_last_resolved probed when new run opens on dead accounts
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_x_config(tmp, ("ok_a",))
            _FAKE_OUTPUT_DIR = Path(cfg.output_dir)
            _FAKE_BEHAVIORS.clear()
            _FAKE_BEHAVIORS["ok_a"] = {"lines": [], "write_media": True}
            _FAKE_DATAJOB_ALIVE = True
            db = ItemStore.open(str(tmp / "suite.db"))
            XPlatform(cfg).download("ok_a", db)
            check(
                db.meta_get("x_last_resolved") == "ok_a",
                "14. A resolved profile is persisted as x_last_resolved",
            )

            _FAKE_BEHAVIORS["ok_b"] = {"lines": []}
            XPlatform(_make_x_config(tmp, ("ok_b",))).download("ok_b", db)
            check(
                db.meta_get("x_last_resolved") == "ok_a",
                "14. A pass with no new files does not overwrite x_last_resolved",
            )

            nf_users = tuple(f"nf_early_{i}" for i in range(7))
            cfg_b = _make_x_config(tmp, nf_users)
            for u in nf_users:
                _FAKE_BEHAVIORS[u] = {
                    "lines": ["NotFoundError: Requested user could not be found"],
                }
            _FAKE_DATAJOB_URLS.clear()
            _FAKE_DATAJOB_ALIVE = True
            plat_b = XPlatform(cfg_b)
            auth_tripped = False
            try:
                for u in nf_users:
                    plat_b.download(u, db)
            except AuthError:
                auth_tripped = True
            all_struck = all(db.meta_get(f"x_notfound:{u}") == "1" for u in nf_users)
            check(
                not auth_tripped
                and _FAKE_DATAJOB_URLS == ["https://x.com/ok_a/info"] * 2
                and all_struck,
                "14. Run opening on dead accounts probes the persisted profile early; no AuthError, every strike recorded",
            )
    finally:
        _FAKE_BEHAVIORS.clear()
        _FAKE_OUTPUT_DIR = None
        gallery_dl.job.DownloadJob = orig_download_job
        gallery_dl.job.DataJob = orig_data_job


def _test_x3_orchestrator() -> None:
    orig_live = q.recorder_lock.live_recording_user
    q.recorder_lock.live_recording_user = lambda: (False, None)
    try:
        # 9. X3 gap skip via orchestrator
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            config, arch, _, store = _tmp_archiver(tmp)
            config.db_path = str(tmp / "suite.db")
            config.scan_jitter_s = 0.0
            arch._priority_users = lambda *a, **k: set()

            plat = FakeXPlatform()
            for u in plat.users:
                store.add_user(plat.name, u)
            res: dict = {}
            _run(
                arch._run_one_platform(
                    plat,
                    None,
                    datetime.now(timezone.utc),
                    res,
                    None,
                    asyncio.Semaphore(1),
                )
            )
            expected_gaps = sum(
                1
                for i in range(1, len(plat.order))
                if plat.order[i - 1] in ("ok1", "ok2")
            )
            all_scanned_once = sorted(plat.order) == sorted(plat.users)
            check(
                len(plat.delays) == expected_gaps
                and res.get("x/gone", {}).get("status") == "banned"
                and all_scanned_once,
                "9. X3 gap skip: delays match ok-predecessors, gone banned, all scanned once",
            )

        # 10. X3 circuit-tripped
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            config, arch, _, store = _tmp_archiver(tmp)
            config.db_path = str(tmp / "suite.db")
            config.scan_jitter_s = 0.0
            arch._priority_users = lambda *a, **k: set()
            arch._tripped.add("x")

            plat = FakeXPlatform()
            for u in plat.users:
                store.add_user(plat.name, u)
            res = {}
            _run(
                arch._run_one_platform(
                    plat,
                    None,
                    datetime.now(timezone.utc),
                    res,
                    None,
                    asyncio.Semaphore(1),
                )
            )
            all_skipped = (
                len(res) == len(plat.users)
                and all(res.get(f"x/{u}", {}).get("status") == "skipped" for u in plat.users)
            )
            check(
                len(plat.delays) == 0 and all_skipped,
                "10. X3 circuit-tripped: zero inter_user_delay calls and all skipped",
            )
    finally:
        q.recorder_lock.live_recording_user = orig_live


def main() -> int:
    _test_x1_x2_notfound()
    _test_x3_orchestrator()
    print(f"ALL PASS ({_checks} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
