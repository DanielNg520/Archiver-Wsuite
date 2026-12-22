"""
Standalone selftests for incomplete-walk tracking, error classification,
X/TikTok partial-walk behavior, orchestrator checkpoint gating, and lane
scan-order fairness.

Run: PYTHONPATH=core:archiver python -m archiver._selftest_incomplete_walk

Standalone (no pytest). Real ItemStore and PolicyStore on temp dirs,
monkeypatched extractors and lock reader — no network, no real sleeps.
"""
import asyncio
import sys
import tempfile
import time
import types
from datetime import datetime, timezone
from pathlib import Path

import gallery_dl.config
import gallery_dl.job
import yt_dlp

_repo = Path(__file__).resolve().parents[2]
if str(_repo / "core") not in sys.path:
    sys.path.insert(0, str(_repo / "core"))
if str(_repo / "archiver") not in sys.path:
    sys.path.insert(0, str(_repo / "archiver"))

from core import ItemStore, PolicyStore                        # noqa: E402
import core.quarantine as q                                    # noqa: E402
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

_YDL_OPTS: list[dict] = []
_YDL_URLS: list[list[str]] = []
_YDL_BEHAVIOR: dict[str, object] = {}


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
        _X_CALLS.append(url)
        _X_SKIP_CFG.append(gallery_dl.config.get(("extractor", "twitter"), "skip"))

    def run(self) -> int | None:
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
        logger = self.opts.get("logger")
        errors = _YDL_BEHAVIOR.get("errors", ())
        if isinstance(errors, (list, tuple)) and logger is not None:
            for msg in errors:
                logger.error(msg)
        ret = _YDL_BEHAVIOR.get("ret", 0)
        return int(ret) if ret is not None else 0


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
        "ERROR: [TikTok] 7300000000000000002: Video not available, status code 10204",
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


def _test_x_platform() -> None:
    orig_download_job = gallery_dl.job.DownloadJob
    gallery_dl.job.DownloadJob = _FakeDownloadJob
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_x_config(
                tmp,
                ("u_media", "u_replies", "u_none", "u_abort", "u_full_abort"),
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
            finally:
                db.close()
    finally:
        _X_CALLS.clear()
        _X_SKIP_CFG.clear()
        _X_STATUS_MAP.clear()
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
                ("tt_trans", "tt_perm", "tt_auth", "tt_gone"),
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
                        and opts1.get("skip_playlist_after_errors") == 10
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
                            "ERROR: [TikTok] 7300000000000000003: Video not available, status code 10204",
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
                    raised_gone = False
                    try:
                        n_gone = plat.download("tt_gone", db)
                    except AccountGoneError:
                        raised_gone = True
                        n_gone = -1
                    check(
                        not raised_gone and n_gone == 0,
                        "5f. gone wording from yt-dlp alone does not raise AccountGoneError when photo stub returns ''",
                    )
                finally:
                    plat._download_photo_posts = orig_photos
            finally:
                db.close()
    finally:
        _YDL_OPTS.clear()
        _YDL_URLS.clear()
        _YDL_BEHAVIOR.clear()
        yt_dlp.YoutubeDL = orig_ydl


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
                    and res_tt.get("status") == "ok"
                    and db.get_last_run("tiktok", "dave") is None
                    and db.needs_full_history("tiktok", "dave") is True,
                    "6d. _archive_user tiktok with lock held: download skipped, status ok, no last run, full history still needed",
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
    _test_orchestrator_archive_user()
    _test_lane_fairness()


def main() -> int:
    _run_tests()
    print(f"All {_checks} checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
