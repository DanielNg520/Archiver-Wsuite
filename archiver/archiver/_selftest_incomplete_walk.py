"""
Standalone selftests for incomplete-walk tracking, error classification,
X/TikTok partial-walk behavior, orchestrator checkpoint gating, and lane
scan-order fairness.

Run: PYTHONPATH=core:archiver python -m archiver._selftest_incomplete_walk

Standalone (no pytest). Real ItemStore and PolicyStore on temp dirs,
monkeypatched extractors and lock reader — no network, no real sleeps.
"""
import asyncio
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
from datetime import datetime, timezone
from pathlib import Path

import gallery_dl.config
import gallery_dl.exception
import gallery_dl.job
import yt_dlp

_repo = Path(__file__).resolve().parents[2]
if str(_repo / "core") not in sys.path:
    sys.path.insert(0, str(_repo / "core"))
if str(_repo / "archiver") not in sys.path:
    sys.path.insert(0, str(_repo / "archiver"))

from core import ItemStore, PolicyStore                        # noqa: E402
import core.quarantine as q                                    # noqa: E402
import core.store                                              # noqa: E402
from archiver.config import Pacing                             # noqa: E402
from archiver.orchestrator import Archiver                     # noqa: E402
import archiver.orchestrator as orch                           # noqa: E402
import archiver.platforms as ap                                # noqa: E402
from archiver.platforms import (                               # noqa: E402
    AccountGoneError,
    AuthError,
    Platform,
    TikTokPlatform,
    XPlatform,
    close_walk,
)

OK = "✓"
_checks = 0

_X_CALLS: list[str] = []
_X_SKIP_CFG: list[object] = []
_X_STATUS_MAP: dict[str, int | None] = {}
_X_NO_POST: set[str] = set()
_X_AUTH_ERR: set[str] = set()

_YDL_OPTS: list[dict] = []
_YDL_URLS: list[list[str]] = []
_YDL_BEHAVIOR: dict[str, object] = {}
_YDL_OPENED: list[str] = []
_YDL_PROBED: list[str] = []


def check(cond: bool, label: str) -> None:
    global _checks
    if not cond:
        raise AssertionError(f"FAILED: {label}")
    _checks += 1
    print(f"{OK} {label}")


def _run(coro):
    return asyncio.run(coro)


def _write_media(path: Path, data: bytes = b"m" * 200) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _zero_pacing(*, abort_after: int = 20, deep_walk_days: int = 30) -> Pacing:
    return Pacing(
        sleep_request_min=0,
        sleep_request_max=0,
        sleep_min=0,
        sleep_max=0,
        sleep_429=0,
        retries=0,
        user_gap_min=0,
        user_gap_max=0,
        abort_after=abort_after,
        deep_walk_days=deep_walk_days,
    )


def _make_x_config(
    tmp: Path,
    users: tuple[str, ...],
    *,
    abort_after: int = 20,
    deep_walk_days: int = 30,
) -> types.SimpleNamespace:
    out = tmp / "archive"
    state = tmp / "state"
    (out / "x").mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    xcfg = types.SimpleNamespace(
        users=users,
        auth_token="t",
        ct0="c" * 160,
        twid="u%3D1",
        pacing=_zero_pacing(
            abort_after=abort_after,
            deep_walk_days=deep_walk_days,
        ),
    )
    return types.SimpleNamespace(
        output_dir=str(out),
        state_dir=str(state),
        x=xcfg,
    )


def _make_tiktok_config(
    tmp: Path,
    users: tuple[str, ...],
) -> types.SimpleNamespace:
    out = tmp / "archive"
    state = tmp / "state"
    (out / "tiktok").mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    tt_cfg = types.SimpleNamespace(
        users=users,
        cookies_file=str(tmp / "tiktok_cookies.txt"),
        firefox_profile="",
        cookie_refresh_days=0.0,
        pacing=_zero_pacing(),
        browser="firefox",
    )
    return types.SimpleNamespace(
        output_dir=str(out),
        state_dir=str(state),
        tiktok=tt_cfg,
    )


def _tmp_archiver(
    tmp: Path,
    *,
    tiktok_users: tuple[str, ...] = (),
) -> tuple[types.SimpleNamespace, Archiver, ItemStore, PolicyStore]:
    out = tmp / "archive"
    state = tmp / "state"
    (out / "x").mkdir(parents=True, exist_ok=True)
    (out / "tiktok").mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    store = PolicyStore(tmp / "config.toml")
    tt_cfg = types.SimpleNamespace(
        users=tiktok_users,
        cookies_file=str(tmp / "tiktok_cookies.txt"),
        firefox_profile="",
        cookie_refresh_days=0.0,
        pacing=_zero_pacing(),
        browser="firefox",
    )
    config = types.SimpleNamespace(
        policy_store=store,
        output_dir=str(out),
        state_dir=str(state),
        auth_failure_threshold=3,
        tiktok=tt_cfg,
    )
    db = ItemStore.open(str(tmp / "suite.db"))
    archiver = Archiver(config, db)
    return config, archiver, db, store


class _FakeDownloadJob:
    def __init__(self, url: str) -> None:
        self.url = url
        self.pathfmt: object | None = None
        _X_CALLS.append(url)
        _X_SKIP_CFG.append(gallery_dl.config.get(("extractor", "twitter"), "skip"))

    def run(self) -> int | None:
        if not any(self.url.endswith(suffix) for suffix in _X_NO_POST):
            self.pathfmt = object()
        if any(self.url.endswith(suffix) for suffix in _X_AUTH_ERR):
            raise gallery_dl.exception.AuthenticationError("auth failed")
        for suffix, code in _X_STATUS_MAP.items():
            if self.url.endswith(suffix):
                return code
        return 0


class _FakeYoutubeDL:
    def __init__(self, opts: dict) -> None:
        self.opts = opts
        _YDL_OPTS.append(opts)

    def __enter__(self) -> "_FakeYoutubeDL":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def download(self, urls: list[str]) -> int:
        _YDL_URLS.append(list(urls))
        write_name = _YDL_BEHAVIOR.get("write_file")
        if isinstance(write_name, str) and write_name:
            out_dir = Path(self.opts["outtmpl"]).parent
            _write_media(out_dir / write_name, b"V" * 200)
        match_filter = self.opts.get("match_filter")
        infos = _YDL_BEHAVIOR.get("infos")
        if callable(match_filter) and isinstance(infos, (list, tuple)):
            for info in infos:
                match_filter(info, incomplete=False)
        logger = self.opts.get("logger")
        entries = _YDL_BEHAVIOR.get("entries")
        if isinstance(entries, (list, tuple)):
            for info, err in entries:
                if callable(match_filter) and isinstance(
                    match_filter(info, incomplete=True), str
                ):
                    continue
                _YDL_OPENED.append(info["id"])
                if err is not None:
                    if logger is not None:
                        logger.error(err)
                elif callable(match_filter):
                    match_filter(info, incomplete=False)
        errors = _YDL_BEHAVIOR.get("errors", ())
        if isinstance(errors, (list, tuple)) and logger is not None:
            for msg in errors:
                logger.error(msg)
        ret = _YDL_BEHAVIOR.get("ret", 0)
        return int(ret) if ret is not None else 0

    def extract_info(
        self, url: str, download: bool = True, process: bool = True
    ) -> dict[str, str]:
        _YDL_PROBED.append(url)
        post_id = url.rstrip("/").rsplit("/", 1)[-1]
        probe_ok = _YDL_BEHAVIOR.get("probe_ok", ())
        if (
            isinstance(probe_ok, (list, tuple, set, frozenset))
            and post_id in probe_ok
        ):
            return {"id": post_id}
        probe_error = _YDL_BEHAVIOR.get("probe_error")
        msg = (
            probe_error
            if isinstance(probe_error, str) and probe_error
            else (
                f"ERROR: [TikTok] {post_id}: "
                "Your IP address is blocked from accessing this post"
            )
        )
        logger = self.opts.get("logger")
        if logger is not None:
            logger.error(msg)
        raise yt_dlp.utils.DownloadError(msg)


class _FakePlatform(Platform):
    name = "x"

    def __init__(
        self,
        config: types.SimpleNamespace,
        users: tuple[str, ...],
        outcomes: list[tuple[int, str] | Exception],
    ) -> None:
        super().__init__(config)
        self._users = users
        self._outcomes = list(outcomes)
        self.download_calls: list[str] = []

    @property
    def users(self) -> tuple[str, ...]:
        return self._users

    def health_check(self):
        return ap.HealthStatus.ok()

    def attempt_recovery(self) -> bool:
        return False

    def archive_path(self, username: str) -> Path:
        d = Path(self.config.state_dir) / "fake" / self.name
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{username}.txt"

    def seed_archive(self, username: str, entries) -> int:
        return 0

    def download(self, username: str, db: ItemStore) -> int:
        self.download_calls.append(username)
        self.last_incomplete = ""
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        count, incomplete = outcome
        self.last_incomplete = incomplete
        return count


def _test_walk_helpers() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        db = ItemStore.open(str(tmp / "helpers.db"))
        try:
            prev0 = ap._open_walk(db, "x", "alice", 1_700_000_000)
            check(
                prev0 == 0 and db.meta_get("open_walk:x:alice") == "1700000000:1",
                "1a. first _open_walk returns 0 and stores '<cutoff>:1'",
            )

            prev1 = ap._open_walk(db, "x", "alice", 1_700_000_000)
            check(
                prev1 == 1 and db.meta_get("open_walk:x:alice") == "1700000000:2",
                "1b. second _open_walk returns 1 and increments count to 2",
            )

            close_walk(db, "x", "alice")
            check(
                db.meta_get("open_walk:x:alice") == "",
                "1c. close_walk sets open_walk metadata value to ''",
            )

            changes_closed = db.conn.total_changes
            close_walk(db, "x", "alice")
            check(
                db.conn.total_changes == changes_closed,
                "1d. close_walk does not write when already closed",
            )

            changes_fresh = db.conn.total_changes
            close_walk(db, "x", "never_opened")
            check(
                db.conn.total_changes == changes_fresh
                and db.meta_get("open_walk:x:never_opened") is None,
                "1e. close_walk does not write when never opened",
            )

            for idx, bad in enumerate(("garbage", "1700000000:bad", "bad:2")):
                user = f"bad_{idx}"
                db.meta_set(f"open_walk:x:{user}", bad)
                prev_bad = ap._open_walk(db, "x", user, 1_700_000_100)
                check(
                    prev_bad == 0
                    and db.meta_get(f"open_walk:x:{user}") == "1700000100:1",
                    f"1f. malformed value {bad!r} counts as none",
                )

            prev_none0 = ap._open_walk(db, "x", "carol", None)
            after_first = db.meta_get("open_walk:x:carol")
            prev_none1 = ap._open_walk(db, "x", "carol", None)
            check(
                prev_none0 == 0
                and after_first == ":1"
                and prev_none1 == 1
                and db.meta_get("open_walk:x:carol") == ":2",
                "1g. _open_walk with cutoff None records ':<count>' and returns prior count",
            )

            db.mark_full_history_done("x", "erin")
            db.set_last_run("x", "erin", datetime(2026, 1, 10, tzinfo=timezone.utc))
            expected_min = ap._compute_date_min(db, "x", "erin", slack_days=1)
            db.meta_set("open_walk:x:erin", ":2")
            actual_min = ap._compute_date_min(db, "x", "erin", slack_days=1)
            check(
                expected_min is not None
                and expected_min != 0
                and actual_min == expected_min,
                "1h. _compute_date_min ignores ':<count>' open_walk entry",
            )

            ap._open_walk(db, "x", "dave", 1_700_000_200)
            check(
                ap._compute_date_min(db, "x", "dave", slack_days=1) is None,
                "1i. _compute_date_min returns None while needs_full_history is True",
            )
        finally:
            db.close()


def _test_data_loss_regression() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        db = ItemStore.open(str(tmp / "regression.db"))
        try:
            f1 = _write_media(tmp / "20260101_1_0.mp4", b"A" * 200)
            db.add_item(
                source="archiver",
                platform="x",
                username="alice",
                identifier="post_1",
                file_path=str(f1),
                upload_date="20260101",
            )
            for item in db.claim_batch():
                db.mark_sent(item.id)
            db.mark_full_history_done("x", "alice")

            c1 = ap._compute_date_min(db, "x", "alice", slack_days=1)
            check(
                c1 is not None and db.max_sent_upload_date("x", "alice") == "20260101",
                "2a. initial sent post 20260101 yields non-None cutoff C1",
            )

            ap._open_walk(db, "x", "alice", c1)

            f2 = _write_media(tmp / "20260201_2_0.mp4", b"B" * 200)
            db.add_item(
                source="archiver",
                platform="x",
                username="alice",
                identifier="post_2",
                file_path=str(f2),
                upload_date="20260201",
            )
            for item in db.claim_batch():
                db.mark_sent(item.id)

            check(
                db.max_sent_upload_date("x", "alice") == "20260201"
                and ap._compute_date_min(db, "x", "alice", slack_days=1) == c1,
                "2b. open walk holds _compute_date_min at C1 after newer 20260201 post is sent",
            )

            close_walk(db, "x", "alice")
            c2 = ap._compute_date_min(db, "x", "alice", slack_days=1)
            check(
                c2 is not None and c1 is not None and c2 > c1,
                "2c. after close_walk, _compute_date_min advances later than C1",
            )
        finally:
            db.close()


def _test_classifier_table() -> None:
    res_dns = ap._classify_ytdlp_errors([
        "ERROR: [TikTok] 7300000000000000001: Unable to download webpage: [Errno -2] Name or service not known",
    ])
    check(
        res_dns[0] is False and res_dns[1] == "" and bool(res_dns[2]),
        "3a. DNS error on a video is incomplete without auth or gone",
    )

    permanent_msgs = [
        "ERROR: [TikTok] 7300000000000000003: Your IP address is blocked from accessing this post",
        "ERROR: [TikTok] 7300000000000000004: You do not have permission to view this post",
        "ERROR: [TikTok] alice: This account does not have any videos posted",
    ]
    for idx, msg in enumerate(permanent_msgs, start=1):
        auth_f, gone_r, inc_r = ap._classify_ytdlp_errors([msg])
        check(
            auth_f is False and gone_r == "" and inc_r == "",
            f"3b.{idx} permanent message is complete: {msg[:48]}",
        )

    res_perm_list = ap._classify_ytdlp_errors(permanent_msgs)
    check(
        res_perm_list == (False, "", ""),
        "3c. list containing only permanent messages is complete",
    )

    res_sec_uid = ap._classify_ytdlp_errors([
        "ERROR: [tiktok:user] alice: Unable to extract secondary user ID",
    ])
    check(
        res_sec_uid[0] is False and res_sec_uid[1] == "" and bool(res_sec_uid[2]),
        "3d. walk-level secondary-user-ID failure is incomplete",
    )

    res_vid_403_dns = ap._classify_ytdlp_errors([
        "ERROR: [TikTok] 7300403000000000001: Unable to download webpage: [Errno -2] Name or service not known",
    ])
    check(
        res_vid_403_dns[0] is False and res_vid_403_dns[1] == "" and bool(res_vid_403_dns[2]),
        "3e. video id containing '403' with DNS error is not auth",
    )

    res_walk_403 = ap._classify_ytdlp_errors([
        "ERROR: [tiktok:user] alice: HTTP Error 403: Forbidden",
    ])
    check(
        res_walk_403[0] is True,
        "3f. walk-level 403 is auth failure",
    )

    res_per_vid_403 = ap._classify_ytdlp_errors([
        "ERROR: [TikTok] 7300000000000000005: HTTP Error 403: Forbidden",
    ])
    check(
        res_per_vid_403[0] is False and bool(res_per_vid_403[2]),
        "3g. per-video 403 alone is incomplete, not auth failure",
    )

    res_per_vid_403_cap = ap._classify_ytdlp_errors([
        "ERROR: [TikTok] 7300000000000000005: HTTP Error 403: Forbidden",
        "ERROR: Skipping the remaining entries in playlist after 10 errors",
    ])
    check(
        res_per_vid_403_cap[0] is True,
        "3h. per-video 403 paired with 'Skipping the remaining entries' is auth failure",
    )

    for code in (100001, 10204):
        res_sc = ap._classify_ytdlp_errors([
            f"ERROR: [TikTok] 7300000000000000002: Video not available, status code {code}",
        ])
        check(
            res_sc[0] is False and res_sc[1] == "" and bool(res_sc[2]),
            f"3i.{code} status code {code} is incomplete without auth or gone",
        )


def _test_x_platform() -> None:
    orig_download_job = gallery_dl.job.DownloadJob
    gallery_dl.job.DownloadJob = _FakeDownloadJob
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_x_config(
                tmp,
                (
                    "u_media",
                    "u_replies",
                    "u_none",
                    "u_abort",
                    "u_full_abort",
                    "u_auth_abort",
                    "u_nopost_abort",
                    "u_auth_first",
                    "u_auth_reached",
                ),
                abort_after=20,
                deep_walk_days=30,
            )
            db = ItemStore.open(str(tmp / "x.db"))
            try:
                plat = XPlatform(cfg)
                check(
                    plat.last_incomplete == "",
                    "4a. XPlatform starts with last_incomplete == ''",
                )

                _X_CALLS.clear()
                _X_SKIP_CFG.clear()
                _X_STATUS_MAP.clear()
                _X_STATUS_MAP.update({"/media": 4, "/with_replies": 0})
                plat.download("u_media", db)
                check(
                    plat.last_incomplete != "",
                    "4b. status 4 on /media sets last_incomplete != ''",
                )

                _X_CALLS.clear()
                _X_SKIP_CFG.clear()
                _X_STATUS_MAP.clear()
                _X_STATUS_MAP.update({"/media": 0, "/with_replies": 4})
                db.mark_full_history_done("x", "u_replies")
                db.set_last_run("x", "u_replies", datetime(2026, 1, 10, tzinfo=timezone.utc))
                plat.download("u_replies", db)
                check(
                    len(_X_CALLS) == 2
                    and _X_CALLS[0].endswith("/media")
                    and _X_CALLS[1].endswith("/with_replies")
                    and plat.last_incomplete != ""
                    and db.meta_get("x_deepwalk:u_replies") is None,
                    "4c. status 4 on /with_replies sets last_incomplete and leaves x_deepwalk unset",
                )

                _X_CALLS.clear()
                _X_SKIP_CFG.clear()
                _X_STATUS_MAP.clear()
                _X_STATUS_MAP.update({"/media": 0, "/with_replies": 0})
                plat.download("u_replies", db)
                check(
                    plat.last_incomplete == ""
                    and db.meta_get("x_deepwalk:u_replies") is not None,
                    "4d. clean recovery run resets last_incomplete to '' and stamps x_deepwalk",
                )

                _X_CALLS.clear()
                _X_SKIP_CFG.clear()
                _X_STATUS_MAP.clear()
                _X_STATUS_MAP.update({"/media": 4, "/with_replies": 0})
                plat.download("u_none", db)
                check(plat.last_incomplete != "", "4e. precondition: u_none marked incomplete")
                _X_STATUS_MAP.update({"/media": None, "/with_replies": None})
                plat.download("u_none", db)
                check(
                    plat.last_incomplete == "",
                    "4f. DownloadJob.run() returning None counts as complete and resets last_incomplete",
                )

                db.mark_full_history_done("x", "u_abort")
                db.set_last_run("x", "u_abort", datetime(2026, 1, 10, tzinfo=timezone.utc))
                db.meta_set("x_deepwalk:u_abort", str(int(time.time()) + 30 * 86400))
                _X_STATUS_MAP.clear()
                _X_STATUS_MAP.update({"/media": 4, "/with_replies": 0})
                skips: list[object] = []
                for _ in range(5):
                    _X_CALLS.clear()
                    _X_SKIP_CFG.clear()
                    plat.download("u_abort", db)
                    skips.append(_X_SKIP_CFG[0])
                check(
                    skips == ["abort:20", None, None, None, "abort:20"],
                    "4g. skip-abort sequence across 5 failing walks is ['abort:20', None, None, None, 'abort:20']",
                )

                _X_STATUS_MAP.clear()
                _X_STATUS_MAP.update({"/media": 4, "/with_replies": 0})
                full_skips: list[object] = []
                for _ in range(5):
                    _X_CALLS.clear()
                    _X_SKIP_CFG.clear()
                    plat.download("u_full_abort", db)
                    full_skips.append(_X_SKIP_CFG[0])
                check(
                    full_skips == [None, None, None, None, "abort:20"],
                    "4h. brand-new X user failing 5 times on /media gives skip [None, None, None, None, 'abort:20']",
                )

                for u in ("u_auth_abort", "u_nopost_abort", "u_auth_first", "u_auth_reached"):
                    db.mark_full_history_done("x", u)
                    db.set_last_run("x", u, datetime(2026, 1, 10, tzinfo=timezone.utc))
                    db.meta_set(f"x_deepwalk:{u}", str(int(time.time()) + 30 * 86400))

                _X_CALLS.clear()
                _X_SKIP_CFG.clear()
                _X_STATUS_MAP.clear()
                _X_NO_POST.clear()
                _X_AUTH_ERR.clear()
                _X_STATUS_MAP.update({"/media": 4, "/with_replies": 0})
                plat.download("u_auth_abort", db)
                skip_auth_1 = _X_SKIP_CFG[0]
                auth_key = core.store.open_walk_key("x", "u_auth_abort")
                m_auth_1 = db.meta_get(auth_key)
                _X_AUTH_ERR.add("/media")
                _X_NO_POST.add("/media")
                auth_raised = 0
                auth_markers_same = True
                for _ in range(5):
                    _X_CALLS.clear()
                    _X_SKIP_CFG.clear()
                    try:
                        plat.download("u_auth_abort", db)
                    except AuthError:
                        auth_raised += 1
                    if db.meta_get(auth_key) != m_auth_1:
                        auth_markers_same = False
                _X_AUTH_ERR.clear()
                _X_NO_POST.clear()
                _X_CALLS.clear()
                _X_SKIP_CFG.clear()
                plat.download("u_auth_abort", db)
                skip_after_auth = _X_SKIP_CFG[0]
                m_auth_2 = db.meta_get(auth_key)
                assert m_auth_1 is not None and m_auth_2 is not None
                cutoff_auth_1 = m_auth_1.rsplit(":", 1)[0]
                check(
                    skip_auth_1 == "abort:20"
                    and m_auth_1.endswith(":1")
                    and auth_raised == 5
                    and auth_markers_same
                    and skip_after_auth is None
                    and m_auth_2 == f"{cutoff_auth_1}:2",
                    "4i. 5 auth-failing walks leave open_walk count and cutoff unchanged; next partial walk has skip None",
                )

                _X_CALLS.clear()
                _X_SKIP_CFG.clear()
                _X_STATUS_MAP.clear()
                _X_NO_POST.clear()
                _X_AUTH_ERR.clear()
                _X_STATUS_MAP.update({"/media": 4, "/with_replies": 0})
                plat.download("u_nopost_abort", db)
                skip_np_1 = _X_SKIP_CFG[0]
                np_key = core.store.open_walk_key("x", "u_nopost_abort")
                m_np_1 = db.meta_get(np_key)
                _X_NO_POST.update({"/media", "/with_replies"})
                np_markers_same = True
                for _ in range(5):
                    _X_CALLS.clear()
                    _X_SKIP_CFG.clear()
                    plat.download("u_nopost_abort", db)
                    if db.meta_get(np_key) != m_np_1:
                        np_markers_same = False
                _X_NO_POST.clear()
                _X_CALLS.clear()
                _X_SKIP_CFG.clear()
                plat.download("u_nopost_abort", db)
                skip_after_np = _X_SKIP_CFG[0]
                m_np_2 = db.meta_get(np_key)
                assert m_np_1 is not None and m_np_2 is not None
                cutoff_np_1 = m_np_1.rsplit(":", 1)[0]
                check(
                    skip_np_1 == "abort:20"
                    and m_np_1.endswith(":1")
                    and np_markers_same
                    and skip_after_np is None
                    and m_np_2 == f"{cutoff_np_1}:2",
                    "4j. 5 no-post status-4 walks leave open_walk count and cutoff unchanged; next partial walk has skip None",
                )

                _X_CALLS.clear()
                _X_SKIP_CFG.clear()
                _X_STATUS_MAP.clear()
                _X_NO_POST.clear()
                _X_AUTH_ERR.clear()
                _X_STATUS_MAP.update({"/media": 4, "/with_replies": 0})
                _X_AUTH_ERR.add("/media")
                _X_NO_POST.add("/media")
                first_key = core.store.open_walk_key("x", "u_auth_first")
                first_auth_raised = False
                try:
                    plat.download("u_auth_first", db)
                except AuthError:
                    first_auth_raised = True
                m_first_1 = db.meta_get(first_key)
                _X_AUTH_ERR.clear()
                _X_NO_POST.clear()
                _X_CALLS.clear()
                _X_SKIP_CFG.clear()
                plat.download("u_auth_first", db)
                skip_first_next = _X_SKIP_CFG[0]
                m_first_2 = db.meta_get(first_key)
                assert m_first_1 is not None and m_first_2 is not None
                cutoff_first_1 = m_first_1.rsplit(":", 1)[0]
                check(
                    first_auth_raised
                    and m_first_1.endswith(":1")
                    and skip_first_next is None
                    and m_first_2 == f"{cutoff_first_1}:2",
                    "4k. first walk failing on auth leaves count 1 and cutoff set; next walk has skip None with unchanged cutoff",
                )

                _X_CALLS.clear()
                _X_SKIP_CFG.clear()
                _X_STATUS_MAP.clear()
                _X_NO_POST.clear()
                _X_AUTH_ERR.clear()
                _X_STATUS_MAP.update({"/media": 4, "/with_replies": 0})
                reached_cfg: list[object] = []
                for _ in range(5):
                    _X_CALLS.clear()
                    _X_SKIP_CFG.clear()
                    _X_NO_POST.clear()
                    _X_AUTH_ERR.clear()
                    _X_AUTH_ERR.add("/media")
                    try:
                        plat.download("u_auth_reached", db)
                    except AuthError:
                        pass
                    reached_cfg.append(_X_SKIP_CFG[0])
                check(
                    reached_cfg == ["abort:20", None, None, None, "abort:20"],
                    "4l. 5 walks that reach a post and then fail auth still count, so early stop returns on the fifth",
                )
            finally:
                db.close()
    finally:
        _X_CALLS.clear()
        _X_SKIP_CFG.clear()
        _X_STATUS_MAP.clear()
        _X_NO_POST.clear()
        _X_AUTH_ERR.clear()
        gallery_dl.config.clear()
        gallery_dl.job.DownloadJob = orig_download_job


def _test_tiktok_platform() -> None:
    orig_ydl = yt_dlp.YoutubeDL
    yt_dlp.YoutubeDL = _FakeYoutubeDL
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_tiktok_config(
                tmp,
                (
                    "tt_trans",
                    "tt_perm",
                    "tt_auth",
                    "tt_gone",
                    "tt_perm12",
                    "tt_sc100001",
                    "tt_dns12",
                    "tt_perm35",
                    "tt_perm_reset",
                    "tt_cutoff_err",
                    "tt_block12",
                    "tt_block9",
                ),
            )
            db = ItemStore.open(str(tmp / "tiktok.db"))
            try:
                plat = TikTokPlatform(cfg)
                orig_photos = plat._download_photo_posts
                plat._download_photo_posts = lambda *a, **k: ""
                try:
                    _YDL_OPTS.clear()
                    _YDL_URLS.clear()
                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "write_file": "20260115_7300000000000000001.mp4",
                        "errors": [
                            "ERROR: [TikTok] 7300000000000000002: Unable to download webpage: [Errno -2] Name or service not known",
                        ],
                        "ret": 1,
                    })
                    n1 = plat.download("tt_trans", db)
                    opts1 = _YDL_OPTS[0] if _YDL_OPTS else {}
                    check(
                        opts1.get("ignoreerrors") == "only_download"
                        and "skip_playlist_after_errors" not in opts1
                        and _YDL_URLS[0] == ["https://www.tiktok.com/@tt_trans"]
                        and n1 == 1
                        and plat.last_incomplete != "",
                        "5a. TikTok transient error with written file sets ydl opts, registers 1 item, and is incomplete",
                    )

                    _YDL_OPTS.clear()
                    _YDL_URLS.clear()
                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "errors": [
                            "ERROR: [TikTok] 7300000000000000003: You do not have permission to view this post",
                        ],
                        "ret": 1,
                    })
                    n2 = plat.download("tt_perm", db)
                    check(
                        n2 == 0 and plat.last_incomplete == "",
                        "5b. TikTok permanent error only is complete (last_incomplete == '')",
                    )

                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "errors": [
                            "ERROR: [TikTok] 7300000000000000004: [Errno -2] Name or service not known",
                        ],
                        "ret": 1,
                    })
                    plat.download("tt_perm", db)
                    check(
                        plat.last_incomplete != "",
                        "5c. precondition: transient error marks plat.last_incomplete non-empty",
                    )
                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({"errors": [], "ret": 0})
                    plat.download("tt_perm", db)
                    check(
                        plat.last_incomplete == "",
                        "5d. later clean TikTok run resets last_incomplete to ''",
                    )

                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "errors": [
                            "ERROR: [tiktok:user] tt_auth: Login required to view this profile",
                        ],
                        "ret": 1,
                    })
                    raised_auth = False
                    try:
                        plat.download("tt_auth", db)
                    except AuthError:
                        raised_auth = True
                    check(
                        raised_auth,
                        "5e. walk-level 'login' error from yt-dlp raises AuthError",
                    )

                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "errors": [
                            "ERROR: [tiktok:user] tt_gone: User not found",
                        ],
                        "ret": 1,
                    })
                    orig_gone = plat._profile_gone_reason
                    plat._profile_gone_reason = lambda _u: ""
                    try:
                        raised_gone = False
                        try:
                            n_gone = plat.download("tt_gone", db)
                        except AccountGoneError:
                            raised_gone = True
                            n_gone = -1
                        check(
                            not raised_gone and n_gone == 0,
                            "5f. gone wording from yt-dlp alone does not raise AccountGoneError when _profile_gone_reason returns ''",
                        )

                        plat._profile_gone_reason = lambda _u: "user not found"
                        raised_gone_both = False
                        try:
                            plat.download("tt_gone", db)
                        except AccountGoneError:
                            raised_gone_both = True
                        check(
                            raised_gone_both,
                            "5g. gone wording from yt-dlp with _profile_gone_reason reason raises AccountGoneError",
                        )
                    finally:
                        plat._profile_gone_reason = orig_gone

                    _YDL_OPENED.clear()
                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "entries": [
                            (
                                {"id": f"p12_{i}"},
                                f"ERROR: [TikTok] p12_{i}: You do not have permission to view this post",
                            )
                            for i in range(12)
                        ]
                        + [({"id": "p12_good", "formats": [{"vcodec": "h264"}]}, None)],
                    })
                    plat.download("tt_perm12", db)
                    check(
                        len(_YDL_OPENED) == 13 and plat.last_incomplete == "",
                        "5h. 12 permanent errors then a good video opens all 13 and is complete",
                    )

                    _YDL_OPENED.clear()
                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "entries": [
                            (
                                {"id": "sc100001_1"},
                                "ERROR: [TikTok] sc100001_1: Video not available, status code 100001",
                            ),
                        ],
                    })
                    plat.download("tt_sc100001", db)
                    check(
                        plat.last_incomplete != "",
                        "5i. status code 100001 marks walk incomplete",
                    )

                    _YDL_OPENED.clear()
                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "entries": [
                            (
                                {"id": f"dns_{i}"},
                                f"ERROR: [TikTok] dns_{i}: Unable to download webpage: [Errno -2] Name or service not known",
                            )
                            for i in range(12)
                        ]
                        + [({"id": "dns_good", "formats": [{"vcodec": "h264"}]}, None)],
                    })
                    raised_dns = False
                    try:
                        plat.download("tt_dns12", db)
                    except Exception:
                        raised_dns = True
                    check(
                        not raised_dns
                        and len(_YDL_OPENED) == 10
                        and plat.last_incomplete != "",
                        "5j. 12 DNS errors then a good video opens exactly 10, is incomplete, and raises no exception",
                    )

                    _YDL_OPENED.clear()
                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "entries": [
                            (
                                {"id": f"perm35_{i}"},
                                f"ERROR: [TikTok] perm35_{i}: "
                                + (
                                    "You do not have permission to view this post"
                                    if i % 2 == 0
                                    else "Your IP address is blocked from accessing this post"
                                ),
                            )
                            for i in range(35)
                        ]
                        + [({"id": "perm35_good", "formats": [{"vcodec": "h264"}]}, None)],
                    })
                    raised_perm_auth = False
                    try:
                        plat.download("tt_perm35", db)
                    except AuthError:
                        raised_perm_auth = True
                    check(
                        not raised_perm_auth
                        and len(_YDL_OPENED) == 30
                        and plat.last_incomplete != "",
                        "5k. 35 permission/IP-block errors then a good video opens exactly 30, is incomplete, and raises no AuthError",
                    )

                    _YDL_OPENED.clear()
                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "entries": [
                            (
                                {"id": f"pr1_{i}"},
                                f"ERROR: [TikTok] pr1_{i}: You do not have permission to view this post",
                            )
                            for i in range(20)
                        ]
                        + [({"id": "pr_mid", "formats": [{"vcodec": "h264"}]}, None)]
                        + [
                            (
                                {"id": f"pr2_{i}"},
                                f"ERROR: [TikTok] pr2_{i}: You do not have permission to view this post",
                            )
                            for i in range(20)
                        ]
                        + [({"id": "pr_end", "formats": [{"vcodec": "h264"}]}, None)],
                    })
                    plat.download("tt_perm_reset", db)
                    check(
                        len(_YDL_OPENED) == 42 and plat.last_incomplete == "",
                        "5l. 20 permanent, good, 20 permanent, good opens all 42 and is complete",
                    )

                    _YDL_OPENED.clear()
                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "entries": [
                            (
                                {"id": f"block12_{i}"},
                                "ERROR: [TikTok] block12_"
                                + f"{i}: You do not have permission to view this post",
                            )
                            for i in range(12)
                        ],
                    })
                    raised_block12 = False
                    try:
                        plat.download("tt_block12", db)
                    except AuthError:
                        raised_block12 = True
                    check(
                        len(_YDL_OPENED) == 12
                        and plat.last_incomplete != ""
                        and not raised_block12,
                        "5n. 12 permission errors only opens all 12, marks incomplete, and raises no AuthError",
                    )

                    _YDL_OPENED.clear()
                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "entries": [
                            (
                                {"id": f"block9_{i}"},
                                "ERROR: [TikTok] block9_"
                                + f"{i}: You do not have permission to view this post",
                            )
                            for i in range(9)
                        ],
                    })
                    plat.download("tt_block9", db)
                    check(
                        plat.last_incomplete == "",
                        "5o. 9 permission errors only leaves last_incomplete empty",
                    )

                    _YDL_OPENED.clear()
                    _YDL_BEHAVIOR.clear()
                    _YDL_BEHAVIOR.update({
                        "entries": [
                            ({"id": "good_late"}, None),
                        ]
                        + [
                            (
                                {"id": f"blocklate_{i}"},
                                "ERROR: [TikTok] blocklate_"
                                + f"{i}: You do not have permission to view this post",
                            )
                            for i in range(35)
                        ],
                    })
                    plat.download("tt_block_late", db)
                    check(
                        "Skipping the remaining entries" in plat.last_incomplete
                        and len(_YDL_OPENED) == 31,
                        "5p. good entry then 35 permission errors opens 31 and marks incomplete",
                    )

                    collected_cutoff: list[str] = []
                    opts_cutoff = plat._build_ydl_opts(
                        plat.download_root("tt_cutoff_err"),
                        "20261217",
                        "tt_cutoff_err",
                        collected_cutoff,
                    )
                    mf_cutoff = opts_cutoff["match_filter"]
                    logger_cutoff = opts_cutoff["logger"]
                    for i in range(10):
                        logger_cutoff.error(
                            f"ERROR: [TikTok] cut_{i}: Unable to download webpage: [Errno -2] Name or service not known"
                        )
                    r_cut1 = mf_cutoff(
                        {"id": "cut_old1", "timestamp": 1797379200}, incomplete=True
                    )
                    r_cut2 = mf_cutoff(
                        {"id": "cut_old2", "timestamp": 1797379200}, incomplete=True
                    )
                    check(
                        isinstance(r_cut1, str)
                        and isinstance(r_cut2, str)
                        and not any(
                            "Skipping the remaining entries" in e
                            for e in logger_cutoff.errors
                        ),
                        "5m. date cutoff rejects old entries after 10 DNS errors without logging 'Skipping the remaining entries'",
                    )
                finally:
                    plat._download_photo_posts = orig_photos
            finally:
                db.close()
    finally:
        _YDL_OPTS.clear()
        _YDL_URLS.clear()
        _YDL_BEHAVIOR.clear()
        _YDL_OPENED.clear()
        yt_dlp.YoutubeDL = orig_ydl


def _test_tiktok_block_probe() -> None:
    def _dead_entries(prefix: str, count: int) -> list[tuple[dict, str]]:
        return [
            (
                {"id": f"{prefix}_{i}"},
                f"ERROR: [TikTok] {prefix}_{i}: "
                "You do not have permission to view this post",
            )
            for i in range(count)
        ]

    orig_ydl = yt_dlp.YoutubeDL
    yt_dlp.YoutubeDL = _FakeYoutubeDL
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_tiktok_config(
                tmp,
                (
                    "tt_probe_top",
                    "tt_probe_third",
                    "tt_probe_all_fail",
                    "tt_probe_tgprep_only",
                    "tt_probe_nine",
                    "tt_probe_35_ok",
                    "tt_probe_65_ok",
                    "tt_probe_35_fail",
                    "tt_probe_dns12",
                    "tt_probe_leak",
                ),
            )
            db = ItemStore.open(str(tmp / "tiktok_probe.db"))
            try:
                plat = TikTokPlatform(cfg)
                orig_photos = plat._download_photo_posts
                plat._download_photo_posts = lambda *a, **k: ""
                try:
                    _YDL_OPTS.clear()
                    _YDL_URLS.clear()
                    _YDL_BEHAVIOR.clear()
                    _YDL_OPENED.clear()
                    _YDL_PROBED.clear()

                    plat.seed_archive(
                        "tt_probe_top",
                        [
                            "tiktok 7300000000000000010",
                            "tiktok 7300000000000000099.tgprep",
                            "tiktok 7300000000000000020",
                        ],
                    )
                    _YDL_BEHAVIOR.update({
                        "entries": _dead_entries("p5q", 12),
                        "probe_ok": ("7300000000000000020",),
                    })
                    plat.download("tt_probe_top", db)
                    check(
                        plat.last_incomplete == ""
                        and _YDL_PROBED
                        == [
                            "https://www.tiktok.com/@tt_probe_top/video/7300000000000000020"
                        ],
                        "5q. 12 dead posts with newest archived post resolving is complete after one lookup of largest numeric id",
                    )

                    _YDL_OPENED.clear()
                    _YDL_PROBED.clear()
                    _YDL_BEHAVIOR.clear()
                    plat.seed_archive(
                        "tt_probe_third",
                        [
                            "tiktok 7300000000000000010",
                            "tiktok 7300000000000000030",
                            "tiktok 7300000000000000020",
                        ],
                    )
                    _YDL_BEHAVIOR.update({
                        "entries": _dead_entries("p5r", 12),
                        "probe_ok": ("7300000000000000010",),
                    })
                    plat.download("tt_probe_third", db)
                    check(
                        plat.last_incomplete == ""
                        and _YDL_PROBED
                        == [
                            "https://www.tiktok.com/@tt_probe_third/video/7300000000000000030",
                            "https://www.tiktok.com/@tt_probe_third/video/7300000000000000020",
                            "https://www.tiktok.com/@tt_probe_third/video/7300000000000000010",
                        ],
                        "5r. 12 dead posts with third archived post resolving is complete after 3 descending lookups",
                    )

                    _YDL_OPENED.clear()
                    _YDL_PROBED.clear()
                    _YDL_BEHAVIOR.clear()
                    plat.seed_archive(
                        "tt_probe_all_fail",
                        [
                            "tiktok 7300000000000000010",
                            "tiktok 7300000000000000020",
                            "tiktok 7300000000000000030",
                            "tiktok 7300000000000000040",
                        ],
                    )
                    _YDL_BEHAVIOR.update({
                        "entries": _dead_entries("p5s", 12),
                    })
                    raised_auth = False
                    try:
                        plat.download("tt_probe_all_fail", db)
                    except AuthError:
                        raised_auth = True
                    check(
                        not raised_auth
                        and plat.last_incomplete != ""
                        and _YDL_PROBED
                        == [
                            "https://www.tiktok.com/@tt_probe_all_fail/video/7300000000000000040",
                            "https://www.tiktok.com/@tt_probe_all_fail/video/7300000000000000030",
                            "https://www.tiktok.com/@tt_probe_all_fail/video/7300000000000000020",
                        ],
                        "5s. 12 dead posts with 4 failing archived posts is incomplete after 3 lookups without AuthError",
                    )

                    _YDL_OPENED.clear()
                    _YDL_PROBED.clear()
                    _YDL_BEHAVIOR.clear()
                    plat.seed_archive(
                        "tt_probe_tgprep_only",
                        ["tiktok 7300000000000000099.tgprep"],
                    )
                    _YDL_BEHAVIOR.update({
                        "entries": _dead_entries("p5t", 12),
                        "probe_ok": (
                            "7300000000000000099",
                            "7300000000000000099.tgprep",
                        ),
                    })
                    plat.download("tt_probe_tgprep_only", db)
                    check(
                        plat.last_incomplete != "" and _YDL_PROBED == [],
                        "5t. 12 dead posts with only a .tgprep archive line is incomplete with no lookup",
                    )

                    _YDL_OPENED.clear()
                    _YDL_PROBED.clear()
                    _YDL_BEHAVIOR.clear()
                    plat.seed_archive(
                        "tt_probe_nine",
                        ["tiktok 7300000000000000010"],
                    )
                    _YDL_BEHAVIOR.update({
                        "entries": _dead_entries("p5u", 9),
                        "probe_ok": ("7300000000000000010",),
                    })
                    plat.download("tt_probe_nine", db)
                    check(
                        plat.last_incomplete == "" and _YDL_PROBED == [],
                        "5u. 9 dead posts with an archive is complete with no lookup",
                    )

                    _YDL_OPENED.clear()
                    _YDL_PROBED.clear()
                    _YDL_BEHAVIOR.clear()
                    plat.seed_archive(
                        "tt_probe_35_ok",
                        ["tiktok 7300000000000000010"],
                    )
                    _YDL_BEHAVIOR.update({
                        "entries": _dead_entries("p5v", 35)
                        + [({"id": "p5v_good", "formats": [{"vcodec": "h264"}]}, None)],
                        "probe_ok": ("7300000000000000010",),
                    })
                    plat.download("tt_probe_35_ok", db)
                    check(
                        len(_YDL_OPENED) == 36
                        and plat.last_incomplete == ""
                        and len(_YDL_PROBED) == 1,
                        "5v. 35 dead posts then a good one with resolving probe opens all 36, is complete, with 1 lookup",
                    )

                    _YDL_OPENED.clear()
                    _YDL_PROBED.clear()
                    _YDL_BEHAVIOR.clear()
                    plat.seed_archive(
                        "tt_probe_65_ok",
                        ["tiktok 7300000000000000010"],
                    )
                    _YDL_BEHAVIOR.update({
                        "entries": _dead_entries("p5w", 65)
                        + [({"id": "p5w_good", "formats": [{"vcodec": "h264"}]}, None)],
                        "probe_ok": ("7300000000000000010",),
                    })
                    plat.download("tt_probe_65_ok", db)
                    check(
                        len(_YDL_OPENED) == 66
                        and plat.last_incomplete == ""
                        and len(_YDL_PROBED) == 2,
                        "5w. 65 dead posts then a good one with resolving probe opens all 66, is complete, with 2 lookups",
                    )

                    _YDL_OPENED.clear()
                    _YDL_PROBED.clear()
                    _YDL_BEHAVIOR.clear()
                    plat.seed_archive(
                        "tt_probe_35_fail",
                        [
                            "tiktok 7300000000000000010",
                            "tiktok 7300000000000000020",
                            "tiktok 7300000000000000030",
                        ],
                    )
                    _YDL_BEHAVIOR.update({
                        "entries": _dead_entries("p5x", 35)
                        + [({"id": "p5x_good", "formats": [{"vcodec": "h264"}]}, None)],
                    })
                    plat.download("tt_probe_35_fail", db)
                    check(
                        len(_YDL_OPENED) == 30
                        and "Skipping the remaining entries" in plat.last_incomplete
                        and _YDL_PROBED
                        == [
                            "https://www.tiktok.com/@tt_probe_35_fail/video/7300000000000000030",
                            "https://www.tiktok.com/@tt_probe_35_fail/video/7300000000000000020",
                            "https://www.tiktok.com/@tt_probe_35_fail/video/7300000000000000010",
                        ],
                        "5x. 35 dead posts then a good one with failing probe opens 30, skips remaining, and probes 3 archived ids once",
                    )

                    _YDL_OPENED.clear()
                    _YDL_PROBED.clear()
                    _YDL_BEHAVIOR.clear()
                    plat.seed_archive(
                        "tt_probe_dns12",
                        ["tiktok 7300000000000000010"],
                    )
                    _YDL_BEHAVIOR.update({
                        "entries": [
                            (
                                {"id": f"p5y_{i}"},
                                f"ERROR: [TikTok] p5y_{i}: Unable to download webpage: "
                                "<urlopen error [Errno -2] Name or service not known>",
                            )
                            for i in range(12)
                        ]
                        + [({"id": "p5y_good", "formats": [{"vcodec": "h264"}]}, None)],
                        "probe_ok": ("7300000000000000010",),
                    })
                    plat.download("tt_probe_dns12", db)
                    check(
                        len(_YDL_OPENED) == 10
                        and plat.last_incomplete != ""
                        and _YDL_PROBED == [],
                        "5y. 12 DNS errors with a resolving archive opens 10, is incomplete, with no lookup",
                    )

                    _YDL_OPENED.clear()
                    _YDL_PROBED.clear()
                    _YDL_BEHAVIOR.clear()
                    plat.seed_archive(
                        "tt_probe_leak",
                        [
                            "tiktok 7300000000000000010",
                            "tiktok 7300000000000000020",
                        ],
                    )
                    _YDL_BEHAVIOR.update({
                        "entries": _dead_entries("p5z", 35)
                        + [({"id": "p5z_good", "formats": [{"vcodec": "h264"}]}, None)],
                        "probe_ok": ("7300000000000000010",),
                        "probe_error": (
                            "ERROR: [TikTok] 7300000000000000020: "
                            "Video not available, status code 100001"
                        ),
                    })
                    plat.download("tt_probe_leak", db)
                    check(
                        len(_YDL_OPENED) == 36
                        and plat.last_incomplete == ""
                        and _YDL_PROBED
                        == [
                            "https://www.tiktok.com/@tt_probe_leak/video/7300000000000000020",
                            "https://www.tiktok.com/@tt_probe_leak/video/7300000000000000010",
                        ],
                        "5z. 35 dead posts then a good one with a retryable probe error opens all 36, is complete, with 2 lookups",
                    )
                finally:
                    plat._download_photo_posts = orig_photos
            finally:
                db.close()
    finally:
        _YDL_OPTS.clear()
        _YDL_URLS.clear()
        _YDL_BEHAVIOR.clear()
        _YDL_OPENED.clear()
        _YDL_PROBED.clear()
        yt_dlp.YoutubeDL = orig_ydl


def _test_tiktok_photos() -> None:
    orig_run = ap.subprocess.run
    orig_sleep = ap.time.sleep
    orig_ydl = yt_dlp.YoutubeDL

    cmds: list[list[str]] = []
    sleeps: list[float] = []
    actions: dict[str, str] = {}
    profile_mode: dict[str, str] = {"mode": "gone"}

    def _fake_sleep(secs: float) -> None:
        sleeps.append(secs)

    def _fake_run(cmd, *args, **kwargs):
        cmd_list = [str(c) for c in cmd]
        cmds.append(cmd_list)
        target = cmd_list[-1]
        if "/video/" in target:
            post_id = target.rsplit("/", 1)[-1]
            action = actions.get(post_id, "nothing")
            if action == "save":
                out_dir = Path(cmd_list[cmd_list.index("--directory") + 1])
                _write_media(out_dir / f"20260201_{post_id}_1.jpg", b"P" * 200)
                archive_path = Path(cmd_list[cmd_list.index("--download-archive") + 1])
                archive_path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(archive_path)
                try:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS archive (entry TEXT PRIMARY KEY)"
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO archive (entry) VALUES (?)",
                        (f"tiktok{post_id}_1_x",),
                    )
                    conn.commit()
                finally:
                    conn.close()
                return subprocess.CompletedProcess(cmd_list, 0, stdout="", stderr="")
            if action == "fail":
                return subprocess.CompletedProcess(
                    cmd_list,
                    4,
                    stdout="",
                    stderr=f"[tiktok][error] {post_id}: download failed\n",
                )
            if action == "silent":
                return subprocess.CompletedProcess(
                    cmd_list,
                    0,
                    stdout="",
                    stderr=f"[tiktok][error] {post_id}: silent error\n",
                )
            if action == "gone":
                return subprocess.CompletedProcess(
                    cmd_list,
                    0,
                    stdout="",
                    stderr=f"[tiktok][error] https://www.tiktok.com/@u/video/{post_id}: Requested post not available\n",
                )
            if action == "status":
                return subprocess.CompletedProcess(
                    cmd_list,
                    0,
                    stdout="",
                    stderr=f"[tiktok][error] https://www.tiktok.com/@u/video/{post_id}: Received unknown error code 100001 ('x')\n",
                )
            if action == "timeout":
                raise subprocess.TimeoutExpired(cmd_list, kwargs.get("timeout", 300))
            return subprocess.CompletedProcess(cmd_list, 0, stdout="", stderr="")

        mode = profile_mode["mode"]
        if mode == "gone":
            return subprocess.CompletedProcess(
                cmd_list,
                0,
                stdout="",
                stderr="[tiktok][error] https://www.tiktok.com/@u: User not found\n",
            )
        if mode == "timeout":
            raise subprocess.TimeoutExpired(cmd_list, kwargs.get("timeout", 120))
        return subprocess.CompletedProcess(cmd_list, 0, stdout="", stderr="")

    ap.subprocess.run = _fake_run
    ap.time.sleep = _fake_sleep
    yt_dlp.YoutubeDL = _FakeYoutubeDL
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_tiktok_config(
                tmp,
                (
                    "u_save",
                    "u_retry",
                    "u_skip",
                    "u_fail5",
                    "u_seq5",
                    "u_empty",
                    "u_sleep",
                    "u_e2e_ok",
                    "u_e2e_fail",
                    "u_noncount",
                    "u_noreset",
                    "u_e2e_nothing",
                    "u_uncounted",
                    "u_uncounted_reset",
                    "u",
                ),
            )
            db = ItemStore.open(str(tmp / "tiktok_photos.db"))
            try:
                plat = TikTokPlatform(cfg)

                # a. match_filter collection
                collected: list[str] = []
                ydl_opts = plat._build_ydl_opts(
                    plat.download_root("u_save"), None, "u_save", collected
                )
                mf = ydl_opts["match_filter"]
                r_audio1 = mf(
                    {"id": "101", "formats": [{"vcodec": "none", "acodec": "mp4a"}]},
                    incomplete=False,
                )
                r_audio2 = mf(
                    {"id": "101", "formats": [{"vcodec": "none", "acodec": "mp4a"}]},
                    incomplete=False,
                )
                r_empty1 = mf({"id": "102", "formats": []}, incomplete=False)
                r_empty2 = mf({"id": "102", "formats": []}, incomplete=False)
                r_video = mf({"id": "103", "formats": [{"vcodec": "h264"}]}, incomplete=False)
                r_inc = mf({"id": "104", "formats": []}, incomplete=True)
                check(
                    isinstance(r_audio1, str)
                    and isinstance(r_audio2, str)
                    and isinstance(r_empty1, str)
                    and isinstance(r_empty2, str)
                    and r_video is None
                    and r_inc is None
                    and collected == ["101", "102"],
                    "8a. match_filter collects audio-only and empty-format posts once and ignores video or incomplete calls",
                )

                # a2. match_filter date_after on incomplete entries
                collected_date: list[str] = []
                mf_date = plat._build_ydl_opts(
                    plat.download_root("u_save"), "20261217", "u_save", collected_date
                )["match_filter"]
                r_old = mf_date({"id": "105", "timestamp": 1797379200}, incomplete=True)
                r_on_date = mf_date({"id": "106", "timestamp": 1797465600}, incomplete=True)
                r_no_ts = mf_date({"id": "107"}, incomplete=True)
                collected_no_date: list[str] = []
                mf_no_date = plat._build_ydl_opts(
                    plat.download_root("u_save"), None, "u_save", collected_no_date
                )["match_filter"]
                r_no_date_old = mf_no_date(
                    {"id": "108", "timestamp": 1797379200}, incomplete=True
                )
                check(
                    isinstance(r_old, str)
                    and r_on_date is None
                    and r_no_ts is None
                    and r_no_date_old is None
                    and collected_date == []
                    and collected_no_date == [],
                    "8a2. match_filter rejects entries before date_after on incomplete calls without collecting",
                )

                # b. saved post
                cmds.clear()
                actions["201"] = "save"
                res_save = plat._download_photo_posts(
                    "u_save", plat.download_root("u_save"), ["201"]
                )
                txt_save = plat.archive_path("u_save").read_text(encoding="utf-8")
                check(
                    res_save == ""
                    and "tiktok 201" in txt_save
                    and len(cmds) == 1
                    and cmds[0][-1] == "https://www.tiktok.com/@u_save/video/201"
                    and "extractor.tiktok.videos=false" in cmds[0],
                    "8b. saved photo post returns '', records id in yt-dlp archive, and passes single URL + videos=false",
                )

                # c. fail, silent error, timeout, and retry
                actions["301"] = "fail"
                actions["302"] = "silent"
                actions["303"] = "timeout"
                res_fail = plat._download_photo_posts(
                    "u_retry", plat.download_root("u_retry"), ["301"]
                )
                res_silent = plat._download_photo_posts(
                    "u_retry", plat.download_root("u_retry"), ["302"]
                )
                res_timeout = plat._download_photo_posts(
                    "u_retry", plat.download_root("u_retry"), ["303"]
                )
                txt_retry_path = plat.archive_path("u_retry")
                txt_retry_before = (
                    txt_retry_path.read_text(encoding="utf-8")
                    if txt_retry_path.exists()
                    else ""
                )
                actions["301"] = "save"
                res_retry_ok = plat._download_photo_posts(
                    "u_retry", plat.download_root("u_retry"), ["301"]
                )
                txt_retry_after = txt_retry_path.read_text(encoding="utf-8")
                check(
                    bool(res_fail)
                    and "301" in res_fail
                    and bool(res_silent)
                    and "302" in res_silent
                    and bool(res_timeout)
                    and "303" in res_timeout
                    and "301" not in txt_retry_before
                    and "302" not in txt_retry_before
                    and "303" not in txt_retry_before
                    and res_retry_ok == ""
                    and "tiktok 301" in txt_retry_after,
                    "8c. fail, silent error, and timeout return reason with post id and omit archive; retry save returns '' and records id",
                )

                # d. gone and nothing
                actions["401"] = "gone"
                actions["402"] = "nothing"
                res_gone = plat._download_photo_posts(
                    "u_skip", plat.download_root("u_skip"), ["401"]
                )
                res_nothing = plat._download_photo_posts(
                    "u_skip", plat.download_root("u_skip"), ["402"]
                )
                txt_skip_path = plat.archive_path("u_skip")
                txt_skip = (
                    txt_skip_path.read_text(encoding="utf-8")
                    if txt_skip_path.exists()
                    else ""
                )
                check(
                    res_gone == ""
                    and "402" in res_nothing
                    and "nothing saved" in res_nothing
                    and "401" not in txt_skip
                    and "402" not in txt_skip,
                    "8d. gone returns '' and nothing returns reason with id and 'nothing saved'; neither is recorded",
                )

                # d2. non-counting failures do not trigger 3-failure stop
                noncount_seq = [
                    ("411", "nothing"),
                    ("412", "status"),
                    ("413", "nothing"),
                    ("414", "status"),
                    ("415", "nothing"),
                    ("416", "save"),
                ]
                for pid, act in noncount_seq:
                    actions[pid] = act
                cmds.clear()
                res_noncount = plat._download_photo_posts(
                    "u_noncount",
                    plat.download_root("u_noncount"),
                    [pid for pid, _ in noncount_seq],
                )
                txt_noncount = plat.archive_path("u_noncount").read_text(encoding="utf-8")
                check(
                    len(cmds) == 6
                    and "tiktok 416" in txt_noncount
                    and bool(res_noncount),
                    "8d2. nothing/status sequence runs all 6 ids, records saved id, and returns non-empty reason",
                )

                # d3. non-counting failures do not reset consecutive-failure counter
                noreset_seq = [
                    ("421", "fail"),
                    ("422", "nothing"),
                    ("423", "fail"),
                    ("424", "status"),
                    ("425", "fail"),
                    ("426", "save"),
                ]
                for pid, act in noreset_seq:
                    actions[pid] = act
                cmds.clear()
                res_noreset = plat._download_photo_posts(
                    "u_noreset",
                    plat.download_root("u_noreset"),
                    [pid for pid, _ in noreset_seq],
                )
                check(
                    len(cmds) == 5 and bool(res_noreset),
                    "8d3. fail-nothing-fail-status-fail-save stops after 5 calls (non-counting failures do not reset counter)",
                )

                # d4. uncounted-failure cap (30) and reset on save
                uncounted_ids = [str(90001 + i) for i in range(35)]
                for pid in uncounted_ids:
                    actions[pid] = "nothing"
                cmds.clear()
                plat._download_photo_posts(
                    "u_uncounted",
                    plat.download_root("u_uncounted"),
                    uncounted_ids,
                )
                check(
                    len(cmds) == 30,
                    "8d4. 35 nothing ids stop at exactly 30 calls",
                )

                uncounted_reset_ids = (
                    [str(90101 + i) for i in range(20)]
                    + ["90150"]
                    + [str(90151 + i) for i in range(20)]
                )
                for pid in uncounted_reset_ids:
                    actions[pid] = "save" if pid == "90150" else "nothing"
                cmds.clear()
                plat._download_photo_posts(
                    "u_uncounted_reset",
                    plat.download_root("u_uncounted_reset"),
                    uncounted_reset_ids,
                )
                check(
                    len(cmds) == 41,
                    "8d4b. 20 nothing, one save, 20 nothing runs all 41 calls",
                )

                # e. consecutive-failure cap and reset on save
                for pid in ("501", "502", "503", "504", "505"):
                    actions[pid] = "fail"
                cmds.clear()
                res_5fail = plat._download_photo_posts(
                    "u_fail5",
                    plat.download_root("u_fail5"),
                    ["501", "502", "503", "504", "505"],
                )
                calls_5fail = len(cmds)

                actions["601"] = "fail"
                actions["602"] = "fail"
                actions["603"] = "save"
                actions["604"] = "fail"
                actions["605"] = "fail"
                cmds.clear()
                plat._download_photo_posts(
                    "u_seq5",
                    plat.download_root("u_seq5"),
                    ["601", "602", "603", "604", "605"],
                )
                calls_seq5 = len(cmds)
                txt_seq5 = plat.archive_path("u_seq5").read_text(encoding="utf-8")
                check(
                    bool(res_5fail)
                    and calls_5fail == 3
                    and calls_seq5 == 5
                    and "tiktok 603" in txt_seq5,
                    "8e. 5 failing ids stop after 3 calls; fail-fail-save-fail-fail runs all 5",
                )

                # f. empty id list
                cmds.clear()
                res_empty_ids = plat._download_photo_posts(
                    "u_empty", plat.download_root("u_empty"), []
                )
                check(
                    res_empty_ids == "" and len(cmds) == 0,
                    "8f. empty id list returns '' with no subprocess call",
                )

                # g. sleeps between posts
                for pid in ("701", "702", "703"):
                    actions[pid] = "save"
                sleeps.clear()
                res_3save = plat._download_photo_posts(
                    "u_sleep", plat.download_root("u_sleep"), ["701", "702", "703"]
                )
                check(
                    res_3save == "" and len(sleeps) == 2,
                    "8g. 3 saved photo ids perform exactly 2 inter-post sleeps",
                )

                # h. download() end to end through _FakeYoutubeDL
                actions["801"] = "save"
                _YDL_OPTS.clear()
                _YDL_URLS.clear()
                _YDL_BEHAVIOR.clear()
                _YDL_BEHAVIOR.update({
                    "infos": [{"id": "801", "formats": [{"vcodec": "none"}]}],
                    "ret": 0,
                })
                n_e2e_ok = plat.download("u_e2e_ok", db)
                inc_e2e_ok = plat.last_incomplete

                actions["802"] = "fail"
                _YDL_OPTS.clear()
                _YDL_URLS.clear()
                _YDL_BEHAVIOR.clear()
                _YDL_BEHAVIOR.update({
                    "infos": [{"id": "802", "formats": []}],
                    "ret": 0,
                })
                n_e2e_fail = plat.download("u_e2e_fail", db)
                inc_e2e_fail = plat.last_incomplete
                check(
                    n_e2e_ok == 1
                    and inc_e2e_ok == ""
                    and n_e2e_fail == 0
                    and inc_e2e_fail != "",
                    "8h. download() end-to-end registers 1 saved photo with last_incomplete == '' and sets last_incomplete on failure",
                )

                # h2. F50 full-path check: empty formats with gallery-dl action "nothing"
                actions["803"] = "nothing"
                _YDL_OPTS.clear()
                _YDL_URLS.clear()
                _YDL_BEHAVIOR.clear()
                _YDL_BEHAVIOR.update({
                    "infos": [{"id": "803", "formats": []}],
                    "ret": 0,
                })
                n_e2e_nothing = plat.download("u_e2e_nothing", db)
                inc_e2e_nothing = plat.last_incomplete
                check(
                    n_e2e_nothing == 0 and inc_e2e_nothing != "",
                    "8h2. download() end-to-end with empty-format post returning nothing sets last_incomplete != ''",
                )

                # i. _profile_gone_reason
                cmds.clear()
                profile_mode["mode"] = "gone"
                gone_reason = plat._profile_gone_reason("u")
                gone_cmd = cmds[-1] if cmds else []

                profile_mode["mode"] = "empty"
                empty_reason = plat._profile_gone_reason("u")

                profile_mode["mode"] = "timeout"
                timeout_reason = plat._profile_gone_reason("u")

                check(
                    bool(gone_reason)
                    and empty_reason == ""
                    and timeout_reason == ""
                    and "--simulate" in gone_cmd
                    and "--download-archive" not in gone_cmd,
                    "8i. _profile_gone_reason detects gone stderr, returns '' on empty/timeout, and uses --simulate without --download-archive",
                )
            finally:
                db.close()
    finally:
        _YDL_OPTS.clear()
        _YDL_URLS.clear()
        _YDL_BEHAVIOR.clear()
        _YDL_OPENED.clear()
        yt_dlp.YoutubeDL = orig_ydl
        ap.subprocess.run = orig_run
        ap.time.sleep = orig_sleep


def _test_orchestrator_archive_user() -> None:
    orig_live = q.recorder_lock.live_recording_user
    orig_tt_lock = orch.tiktok_lock_held
    q.recorder_lock.live_recording_user = lambda: (False, None)
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg, arch, db, _ = _tmp_archiver(tmp, tiktok_users=("dave",))
            run_time = datetime(2026, 2, 1, 12, 0, tzinfo=timezone.utc)
            try:
                # 6a. complete
                ap._open_walk(db, "x", "alice", 1_700_000_000)
                plat_ok = _FakePlatform(cfg, ("alice",), [(2, "")])
                res_ok = _run(arch._archive_user(plat_ok, "alice", run_time, db))
                check(
                    res_ok.get("status") == "ok"
                    and db.get_last_run("x", "alice") == run_time
                    and db.needs_full_history("x", "alice") is False
                    and db.meta_get("open_walk:x:alice") == "",
                    "6a. _archive_user complete: status ok, last run set, full history done, walk closed",
                )

                # 6b. incomplete
                ap._open_walk(db, "x", "bob", 1_700_000_000)
                plat_inc = _FakePlatform(cfg, ("bob",), [(1, "walk hit error cap")])
                res_inc = _run(arch._archive_user(plat_inc, "bob", run_time, db))
                open_val_bob = db.meta_get("open_walk:x:bob")
                check(
                    res_inc.get("status") == "partial"
                    and res_inc.get("reason") == "walk hit error cap"
                    and db.get_last_run("x", "bob") == run_time
                    and db.needs_full_history("x", "bob") is True
                    and bool(open_val_bob),
                    "6b. _archive_user incomplete: status partial with reason, last run set, history still needed, walk open",
                )

                # 6c. download raises
                ap._open_walk(db, "x", "carol", 1_700_000_000)
                plat_err = _FakePlatform(cfg, ("carol",), [RuntimeError("boom")])
                raised_rt = False
                try:
                    _run(arch._archive_user(plat_err, "carol", run_time, db))
                except RuntimeError:
                    raised_rt = True
                check(
                    raised_rt
                    and db.get_last_run("x", "carol") is None
                    and db.needs_full_history("x", "carol") is True
                    and db.meta_get("open_walk:x:carol") == "1700000000:1",
                    "6c. _archive_user exception: RuntimeError propagates, checkpoints unchanged, walk stays open",
                )

                # 6d. tiktok lock held
                orch.tiktok_lock_held = lambda: True
                plat_tt = TikTokPlatform(cfg)
                tt_calls: list[str] = []
                orig_tt_dl = plat_tt.download
                plat_tt.download = lambda u, _db: tt_calls.append(u) or 0
                try:
                    res_tt = _run(arch._archive_user(plat_tt, "dave", run_time, db))
                finally:
                    plat_tt.download = orig_tt_dl
                check(
                    len(tt_calls) == 0
                    and res_tt.get("status") == "partial"
                    and "recorder live" in (res_tt.get("reason") or "")
                    and db.get_last_run("tiktok", "dave") is None
                    and db.needs_full_history("tiktok", "dave") is True,
                    "6d. _archive_user tiktok with lock held: download skipped, status partial with reason, no last run, full history still needed",
                )
            finally:
                db.close()
    finally:
        q.recorder_lock.live_recording_user = orig_live
        orch.tiktok_lock_held = orig_tt_lock


def _test_lane_fairness() -> None:
    orig_live = q.recorder_lock.live_recording_user
    q.recorder_lock.live_recording_user = lambda: (False, None)
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg, arch, db, _ = _tmp_archiver(tmp)
            try:
                users = ("always_incomplete", "healthy")
                plat_inc = _FakePlatform(
                    cfg,
                    users,
                    [(0, "transient"), (0, "transient")],
                )
                plat_ok = _FakePlatform(cfg, users, [(0, "")])

                t1 = datetime(2026, 2, 1, 10, 0, tzinfo=timezone.utc)
                t2 = datetime(2026, 2, 1, 11, 0, tzinfo=timezone.utc)
                t3 = datetime(2026, 2, 1, 12, 0, tzinfo=timezone.utc)

                _run(arch._archive_user(plat_inc, "always_incomplete", t1, db))
                _run(arch._archive_user(plat_ok, "healthy", t2, db))
                _run(arch._archive_user(plat_inc, "always_incomplete", t3, db))

                order = db.scan_order("x", users, jitter_seconds=0.0)
                check(
                    order == ("healthy", "always_incomplete")
                    and order[0] != "always_incomplete",
                    "7. lane fairness: always-incomplete user is not first in scan_order after increasing run times",
                )
            finally:
                db.close()
    finally:
        q.recorder_lock.live_recording_user = orig_live


def _run_tests() -> None:
    _test_walk_helpers()
    _test_data_loss_regression()
    _test_classifier_table()
    _test_x_platform()
    _test_tiktok_platform()
    _test_tiktok_block_probe()
    _test_tiktok_photos()
    _test_orchestrator_archive_user()
    _test_lane_fairness()


def main() -> int:
    _run_tests()
    print(f"All {_checks} checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
