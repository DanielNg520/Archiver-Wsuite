"""
Regression selftests for XPlatform /with_replies deep-walk cadence and
extractor configuration.

Run: PYTHONPATH=core:archiver python -m archiver._selftest_x_deepwalk

Standalone (no pytest). Real ItemStore on a temp dir, monkeypatched
gallery_dl.job.DownloadJob — no network, no sleeps.
"""
import sys
import tempfile
import time
import types
from pathlib import Path

import gallery_dl.config
import gallery_dl.job

_repo = Path(__file__).resolve().parents[2]
if str(_repo / "core") not in sys.path:
    sys.path.insert(0, str(_repo / "core"))
if str(_repo / "archiver") not in sys.path:
    sys.path.insert(0, str(_repo / "archiver"))

from core import ItemStore                                     # noqa: E402
from archiver.config import Pacing                             # noqa: E402
import archiver.platforms as ap                                # noqa: E402
from archiver.platforms import XPlatform                       # noqa: E402

OK = "✓"
_checks = 0

CALLS: list[str] = []
CFG: list[dict[str, object]] = []
RAISE_REPLIES: bool = False


def check(cond: bool, label: str) -> None:
    global _checks
    if not cond:
        raise AssertionError(f"FAILED: {label}")
    _checks += 1
    print(f"{OK} {label}")


def _parse_int(val: str | None) -> int | None:
    if val is None:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _make_x_config(
    tmp: Path,
    users: tuple[str, ...],
    deep_walk_days: int = 30,
) -> types.SimpleNamespace:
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
        deep_walk_days=deep_walk_days,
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
        CALLS.append(url)
        CFG.append({
            k: gallery_dl.config.get(("extractor", "twitter"), k)
            for k in ("replies", "post-filter", "image-filter")
        })

    def run(self) -> None:
        if self.url.endswith("/with_replies") and RAISE_REPLIES:
            raise RuntimeError("boom")
        self.pathfmt = object()


def _run_tests() -> None:
    global RAISE_REPLIES
    orig_download_job = gallery_dl.job.DownloadJob
    orig_compute_date_min = ap._compute_date_min
    gallery_dl.job.DownloadJob = _FakeDownloadJob
    try:
        ap._compute_date_min = lambda *a, **k: 1_700_000_000
        try:
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                cfg = _make_x_config(tmp, ("alice",), deep_walk_days=30)
                db = ItemStore.open(str(tmp / "suite.db"))
                try:
                    plat = XPlatform(cfg)

                    # 1. Fresh DB, days=30
                    CALLS.clear()
                    CFG.clear()
                    now1 = time.time()
                    plat.download("alice", db)
                    meta1 = db.meta_get("x_deepwalk:alice")
                    ts1 = _parse_int(meta1)
                    check(
                        len(CALLS) == 2
                        and CALLS[0].endswith("/media")
                        and CALLS[1].endswith("/with_replies")
                        and ts1 is not None
                        and (now1 + 30 * 86400 - 5) <= ts1 <= (now1 + 45 * 86400 + 5),
                        "1. Fresh DB, days=30 calls /media then /with_replies and sets 30-45d meta",
                    )

                    # 2. Same DB again -> only /media; meta unchanged
                    CALLS.clear()
                    CFG.clear()
                    plat.download("alice", db)
                    check(
                        len(CALLS) == 1
                        and CALLS[0].endswith("/media")
                        and db.meta_get("x_deepwalk:alice") == meta1,
                        "2. Same DB again calls only /media and leaves meta unchanged",
                    )

                    # 3. Expired meta -> both URLs; meta re-armed
                    now3 = time.time()
                    db.meta_set("x_deepwalk:alice", str(int(now3) - 10))
                    CALLS.clear()
                    CFG.clear()
                    plat.download("alice", db)
                    ts3 = _parse_int(db.meta_get("x_deepwalk:alice"))
                    check(
                        len(CALLS) == 2
                        and CALLS[0].endswith("/media")
                        and CALLS[1].endswith("/with_replies")
                        and ts3 is not None
                        and (now3 + 30 * 86400 - 5) <= ts3 <= (now3 + 45 * 86400 + 5),
                        "3. Expired meta runs both URLs and re-arms 30-45d window",
                    )

                    # 4. Garbage meta -> treated as due
                    db.meta_set("x_deepwalk:alice", "garbage")
                    CALLS.clear()
                    CFG.clear()
                    plat.download("alice", db)
                    check(
                        len(CALLS) == 2
                        and CALLS[0].endswith("/media")
                        and CALLS[1].endswith("/with_replies"),
                        "4. Garbage meta is treated as due and runs both URLs",
                    )
                finally:
                    db.close()

            # 5. days=0 -> both URLs on consecutive downloads; meta stays None
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                cfg = _make_x_config(tmp, ("bob",), deep_walk_days=0)
                db = ItemStore.open(str(tmp / "suite.db"))
                try:
                    plat = XPlatform(cfg)
                    CALLS.clear()
                    CFG.clear()
                    plat.download("bob", db)
                    calls1 = list(CALLS)
                    meta_after_1 = db.meta_get("x_deepwalk:bob")

                    CALLS.clear()
                    CFG.clear()
                    plat.download("bob", db)
                    calls2 = list(CALLS)
                    meta_after_2 = db.meta_get("x_deepwalk:bob")
                    check(
                        len(calls1) == 2
                        and calls1[0].endswith("/media")
                        and calls1[1].endswith("/with_replies")
                        and len(calls2) == 2
                        and calls2[0].endswith("/media")
                        and calls2[1].endswith("/with_replies")
                        and meta_after_1 is None
                        and meta_after_2 is None,
                        "5. days=0 runs both URLs consecutively and keeps meta None",
                    )
                finally:
                    db.close()

            # 6. RAISE_REPLIES=True -> both URLs called, meta stays None
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                cfg = _make_x_config(tmp, ("carol",), deep_walk_days=30)
                db = ItemStore.open(str(tmp / "suite.db"))
                try:
                    plat = XPlatform(cfg)
                    CALLS.clear()
                    CFG.clear()
                    RAISE_REPLIES = True
                    try:
                        plat.download("carol", db)
                    finally:
                        RAISE_REPLIES = False
                    check(
                        len(CALLS) == 2
                        and CALLS[0].endswith("/media")
                        and CALLS[1].endswith("/with_replies")
                        and db.meta_get("x_deepwalk:carol") is None,
                        "6. Failed pass 2 does not stamp deep-walk meta",
                    )
                finally:
                    db.close()
        finally:
            ap._compute_date_min = orig_compute_date_min

        # 7. date_min None (first run) with future meta -> both URLs
        ap._compute_date_min = lambda *a, **k: None
        try:
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                cfg = _make_x_config(tmp, ("dave",), deep_walk_days=30)
                db = ItemStore.open(str(tmp / "suite.db"))
                try:
                    db.meta_set(
                        "x_deepwalk:dave",
                        str(int(time.time()) + 30 * 86400),
                    )
                    plat = XPlatform(cfg)
                    CALLS.clear()
                    CFG.clear()
                    plat.download("dave", db)
                    check(
                        len(CALLS) == 2
                        and CALLS[0].endswith("/media")
                        and CALLS[1].endswith("/with_replies"),
                        "7. First run (date_min None) deep-walks even with future meta",
                    )
                finally:
                    db.close()
        finally:
            ap._compute_date_min = orig_compute_date_min

        # 8. Pass-1 config snapshot
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_x_config(tmp, ("SomeUser",), deep_walk_days=30)
            db = ItemStore.open(str(tmp / "suite.db"))
            try:
                plat = XPlatform(cfg)
                CALLS.clear()
                CFG.clear()
                plat.download("SomeUser", db)
                snap = CFG[0] if CFG else {}
                check(
                    snap.get("replies") is True
                    and snap.get("post-filter") == "author['name'].lower() == 'someuser'"
                    and snap.get("image-filter") == "type != 'animated_gif'",
                    "8. Pass-1 config sets replies, lowercased post-filter, and image-filter",
                )
            finally:
                db.close()
    finally:
        RAISE_REPLIES = False
        CALLS.clear()
        CFG.clear()
        gallery_dl.config.clear()
        ap._compute_date_min = orig_compute_date_min
        gallery_dl.job.DownloadJob = orig_download_job


def main() -> int:
    _run_tests()
    print(f"All {_checks} checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
