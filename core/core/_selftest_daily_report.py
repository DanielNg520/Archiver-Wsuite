"""
Self-test for core.daily_report.

Run: PYTHONPATH=core PYTHONUTF8=1 .venv-test/bin/python3 -m core._selftest_daily_report
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.daily_report import (  # noqa: E402
    PlatformDailySummary,
    active_platform_users,
    daily_meta_key,
    format_daily_report,
    load_daily_summary,
    record_platform_error,
    record_user_scan,
)
from core.store import ItemStore  # noqa: E402

passed = 0


def check(cond: bool, msg: str) -> None:
    global passed
    passed += 1
    assert cond, f"FAIL: {msg}"
    print(f"  ✓ {msg}")


def _write_cfg(
    cfg_dir: Path,
    toml_text: str,
    env_text: str | None = None,
) -> None:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.toml").write_text(toml_text, encoding="utf-8")
    if env_text is not None:
        (cfg_dir / ".env").write_text(env_text, encoding="utf-8")


def test_record_and_load() -> None:
    print("\n── record_user_scan, record_platform_error & pruning ──")
    day = "2026-11-14"
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        db_path = tmp_path / "suite.db"
        cfg_dir = tmp_path / "cfg"
        _write_cfg(
            cfg_dir,
            """
[platform.x]
users = ["alice", "bob", "carol", "dave", "eve", "frank", "grace"]

[platform.tiktok]
users = ["tt1"]

[platform.instagram]
users = ["gina"]
""".lstrip(),
            env_text="ENABLED_PLATFORMS=x,tiktok,instagram\n",
        )

        with ItemStore.open(str(db_path)) as db:
            record_user_scan(db, "x", "alice", "ok", day=day)
            record_user_scan(db, "x", "@bob", "ok", day=day)
            record_user_scan(db, "x", "carol", "error", reason="network timeout", day=day)
            record_user_scan(db, "x", "dave", "auth-failed", reason="401 unauthorized", day=day)
            record_user_scan(db, "x", "eve", "skipped", day=day)
            record_user_scan(db, "x", "frank", "ok", day=day)
            record_user_scan(db, "x", "frank", "banned", day=day)
            record_user_scan(db, "x", "grace", "error", reason="boom", day=day)
            record_user_scan(db, "x", "grace", "banned", day=day)

            by_plat = {s.platform: s for s in load_daily_summary(db_path, cfg_dir, day=day)}
            sx = by_plat["x"]
            check(sx.updated_users == ("alice", "bob"), "ok records alice and @bob; banned removes frank")
            check(
                sx.failed_users == {
                    "carol": "network timeout",
                    "dave": "401 unauthorized",
                    "eve": "skipped",
                },
                "error, auth-failed, skipped recorded in failed_users; banned removes grace",
            )

            record_platform_error(db, "x", "rate limited", day=day)
            sx_err = {s.platform: s for s in load_daily_summary(db_path, cfg_dir, day=day)}["x"]
            check(sx_err.platform_error == "rate limited", "record_platform_error stores platform_error")

            record_user_scan(db, "x", "carol", "ok", day=day)
            record_user_scan(db, "x", "bob", "error", reason="403 forbidden", day=day)
            sx_flip = {s.platform: s for s in load_daily_summary(db_path, cfg_dir, day=day)}["x"]
            check(
                sx_flip.updated_users == ("alice", "carol"),
                "carol moves to updated and bob removed from updated on latest status",
            )
            check(
                sx_flip.failed_users["bob"] == "403 forbidden" and "carol" not in sx_flip.failed_users,
                "bob moves to failed and carol removed from failed",
            )
            check(
                set(sx_flip.updated_users).isdisjoint(sx_flip.failed_users),
                "updated_users and failed_users remain disjoint",
            )
            check(sx_flip.platform_error is None, "subsequent ok clears platform_error")

            record_platform_error(db, "x", "upstream 502", day=day)
            sx_err2 = {s.platform: s for s in load_daily_summary(db_path, cfg_dir, day=day)}["x"]
            check(sx_err2.platform_error == "upstream 502", "platform_error recorded again")
            record_user_scan(db, "x", "alice", "ok", day=day)
            sx_cleared = {s.platform: s for s in load_daily_summary(db_path, cfg_dir, day=day)}["x"]
            check(sx_cleared.platform_error is None, "subsequent ok clears re-recorded platform_error")

            for d in ("2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05"):
                record_user_scan(db, "tiktok", "tt1", "ok", day=d, max_days=3)
            raw_tt = db.meta_get(daily_meta_key("tiktok"))
            check(raw_tt is not None, "tiktok daily metadata persisted")
            tt_keys = sorted(json.loads(raw_tt or "{}").keys())
            check(
                tt_keys == ["2026-11-03", "2026-11-04", "2026-11-05"],
                "max_days=3 retains only 3 newest YYYY-MM-DD keys",
            )

            db.meta_set(daily_meta_key("instagram"), "{not-valid-json")
            sig_bad = {s.platform: s for s in load_daily_summary(db_path, cfg_dir, day=day)}["instagram"]
            check(
                sig_bad.updated_users == () and sig_bad.failed_users == {} and sig_bad.platform_error is None,
                "malformed metadata JSON tolerated cleanly by load_daily_summary",
            )
            record_user_scan(db, "instagram", "gina", "ok", day=day)
            sig_ok = {s.platform: s for s in load_daily_summary(db_path, cfg_dir, day=day)}["instagram"]
            check(sig_ok.updated_users == ("gina",), "record_user_scan recovers from malformed metadata JSON")


def test_active_platform_users_and_checkpoints_merge() -> None:
    print("\n── active_platform_users & checkpoints merge ──")
    day = "2026-11-14"
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        cfg_dir = tmp_path / "cfg"
        db_path = tmp_path / "suite.db"

        check(active_platform_users(cfg_dir) == {}, "missing config.toml returns {}")

        _write_cfg(
            cfg_dir,
            """
[platform.x]
users = ["@alice", "bob", "carol", "retired_del", "alice"]

[platform.x.deleting]
retired_del = "2026-11-10"

[platform.tiktok]
users = ["tt_one", "tt_two", "tt_del"]

[platform.tiktok.deleting]
tt_del = "2026-11-10"

[platform.instagram]
download_enabled = false
users = ["ig_one", "ig_two"]
""".lstrip(),
            env_text="ENABLED_PLATFORMS=x,tiktok,instagram\n",
        )
        rosters = active_platform_users(cfg_dir)
        check(
            rosters == {"x": ("alice", "bob", "carol"), "tiktok": ("tt_one", "tt_two")},
            "active_platform_users respects users, deleting, and platform download_enabled=false",
        )

        _write_cfg(
            cfg_dir,
            """
[global]
download_enabled = false

[platform.x]
download_enabled = true
users = ["alice"]

[platform.tiktok]
users = ["tt_one"]
""".lstrip(),
            env_text="ENABLED_PLATFORMS=x,tiktok\n",
        )
        check(
            active_platform_users(cfg_dir) == {"x": ("alice",)},
            "[global].download_enabled=false skips platforms unless overridden true",
        )

        _write_cfg(
            cfg_dir,
            """
[platform.x]
users = ["alice", "bob", "carol"]

[platform.tiktok]
users = ["tt_one", "tt_two"]
""".lstrip(),
            env_text="ENABLED_PLATFORMS=x\n",
        )
        check(
            active_platform_users(cfg_dir) == {"x": ("alice", "bob", "carol")},
            ".env ENABLED_PLATFORMS filters active platforms",
        )

        _write_cfg(
            cfg_dir,
            """
[platform.x]
users = ["alice", "bob", "carol"]

[platform.tiktok]
users = ["tt_one", "tt_two"]
""".lstrip(),
            env_text="ENABLED_PLATFORMS=x,tiktok\n",
        )
        missing_summaries = load_daily_summary(db_path, cfg_dir, day=day)
        check(
            [s.platform for s in missing_summaries] == ["x", "tiktok"]
            and all(s.updated_users == () and s.failed_users == {} for s in missing_summaries),
            "load_daily_summary returns zeroed summaries gracefully when DB is missing",
        )

        same_day_utc = datetime(2026, 11, 14, 12, 0, 0).astimezone().astimezone(timezone.utc)
        other_day_utc = datetime(2026, 11, 12, 12, 0, 0).astimezone().astimezone(timezone.utc)

        with ItemStore.open(str(db_path)) as db:
            record_user_scan(db, "x", "alice", "ok", day=day)
            record_user_scan(db, "x", "retired_ok", "ok", day=day)
            record_user_scan(db, "x", "carol", "error", reason="timeout", day=day)
            record_user_scan(db, "x", "retired_fail", "error", reason="404", day=day)

            db.set_last_run("x", "bob", same_day_utc)
            db.set_last_run("x", "carol", same_day_utc)
            db.set_last_run("x", "retired_cp", same_day_utc)
            db.set_last_run("tiktok", "tt_one", other_day_utc)
            db.set_last_run("tiktok", "tt_two", same_day_utc)

        merged = {s.platform: s for s in load_daily_summary(db_path, cfg_dir, day=day)}
        sx = merged["x"]
        st = merged["tiktok"]
        check(sx.total_users == 3, "x total_users matches active roster")
        check(
            sx.updated_users == ("alice", "bob"),
            "merges same-day checkpoint for bob, keeps alice, ignores failed carol and retired users",
        )
        check(
            sx.failed_users == {"carol": "timeout"},
            "retired_fail filtered out from failed_users",
        )
        check(
            st.total_users == 2 and st.updated_users == ("tt_two",),
            "same-day checkpoint merged for tt_two while other-day checkpoint tt_one ignored",
        )


def test_format_daily_report() -> None:
    print("\n── format_daily_report ──")
    day = "2026-11-14"

    empty_msg = format_daily_report([], day=day)
    check(
        empty_msg == "Archiver update (2026-11-14): no active platforms.",
        "empty summaries returns expected message",
    )

    few_upd = format_daily_report(
        [
            PlatformDailySummary(
                platform="x",
                total_users=5,
                updated_users=("alice", "bob"),
                failed_users={},
            )
        ],
        day=day,
    )
    check(
        "X: 2/5 users updated" in few_upd and "  updated: @alice, @bob" in few_upd,
        "0 < updated < 10 lists @user handles on updated line",
    )

    many_users = tuple(f"u{i:02d}" for i in range(10))
    many_upd = format_daily_report(
        [
            PlatformDailySummary(
                platform="x",
                total_users=12,
                updated_users=many_users,
                failed_users={},
            )
        ],
        day=day,
    )
    check(
        "X: 10/12 users updated" in many_upd
        and "  updated:" not in many_upd
        and "@u00" not in many_upd,
        "updated >= 10 shows N/M users updated without listing handles",
    )

    zero_err = format_daily_report(
        [
            PlatformDailySummary(
                platform="tiktok",
                total_users=4,
                updated_users=(),
                failed_users={},
                platform_error="auth expired",
            )
        ],
        day=day,
    )
    check(
        "TikTok: 0/4 users updated (auth expired)" in zero_err
        and "  updated:" not in zero_err,
        "0 updated with platform_error shows 0/M with error and no updated line",
    )

    one_fail = format_daily_report(
        [
            PlatformDailySummary(
                platform="instagram",
                total_users=3,
                updated_users=(),
                failed_users={"bad0": "403"},
            )
        ],
        day=day,
    )
    check(
        "Instagram: 0/3 users updated" in one_fail
        and "  updated:" not in one_fail
        and "  1 user failed to update: @bad0" in one_fail,
        "1 failure uses singular user and no updated line when updated == 0",
    )

    twelve_fails = {f"f{i:02d}": "err" for i in range(12)}
    capped_fail = format_daily_report(
        [
            PlatformDailySummary(
                platform="x",
                total_users=15,
                updated_users=("ok1",),
                failed_users=twelve_fails,
                platform_error="partial outage",
            )
        ],
        day=day,
    )
    expected_fail_line = (
        "  12 users failed to update: "
        + ", ".join(f"@f{i:02d}" for i in range(10))
        + " (+2 more)"
    )
    check(
        expected_fail_line in capped_fail and "  error: partial outage" in capped_fail,
        ">10 failures caps at 10 with (+K more) and appends platform error line",
    )


def main() -> int:
    print("core.daily_report self-test")
    test_record_and_load()
    test_active_platform_users_and_checkpoints_merge()
    test_format_daily_report()
    print(f"\nALL PASS ({passed} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
