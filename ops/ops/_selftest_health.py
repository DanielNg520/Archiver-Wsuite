"""
ops._selftest_health
─────────────────────
Regression coverage for `ops.health`'s pure/lightly-coupled logic:
drain_eta_fields, _humanize_eta, queue_health, recorder_stall_warning, recorder_missing_warning, _same_volume, _disk_fields, _archiver_lane_rows.
Found untested in the 2026-09-19 codebase-wide gap audit (AGENTS.md's
"Repo audit backlog") -- this is the tool every restart/deploy go/no-go
call in the suite runs through, and had zero coverage anywhere.

drain_eta_fields/queue_health hit SQLite, so they get a real ItemStore-built
temp DB (same convention as core/core/_selftest_drain_eta.py) with
`health.SUITE_DB` monkeypatched to point at it -- no mocking of sqlite
itself, `@_memo()` has _DATA_TTL=0.0 by default so no caching to work
around.

Run: python3 -m ops._selftest_health
Style matches the other _selftest scripts: plain asserts, checkmark per
assertion, nonzero exit on first failure.
"""

from __future__ import annotations

import json
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core import ItemStore
from core.store import RECORDER_MISSING_KEY

from . import health as h

_checks = 0


def ok(cond: bool, label: str) -> None:
    global _checks
    if not cond:
        raise AssertionError(f"✗ {label}")
    _checks += 1
    print(f"✓ {label}")


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> int:
    print("ops.health selftest")

    # ── _humanize_eta: bucket boundaries ────────────────────────────────
    ok(h._humanize_eta(None) == "n/a", "humanize_eta: None -> n/a")
    ok(h._humanize_eta(45) == "~45s", "humanize_eta: seconds bucket")
    ok(h._humanize_eta(150) == "~2m", "humanize_eta: minutes bucket")
    ok(h._humanize_eta(7920) == "~2h 12m", "humanize_eta: hours bucket")
    ok(h._humanize_eta(2 * 86400 + 4 * 3600) == "~2d 4h",
       "humanize_eta: days bucket")

    # ── _same_volume ─────────────────────────────────────────────────────
    ok(h._same_volume(None, "/tmp") is False, "same_volume: None a -> False")
    ok(h._same_volume("/tmp", None) is False, "same_volume: None b -> False")
    with tempfile.TemporaryDirectory() as d:
        a = str(Path(d) / "a"); b = str(Path(d) / "b")
        Path(a).write_text("x"); Path(b).write_text("y")
        ok(h._same_volume(a, b) is True,
           "same_volume: two real files under one tmp dir -> same st_dev")
        ok(h._same_volume(a, a) is True, "same_volume: identical path -> True")
    ok(h._same_volume("/no/such/path/a", "/no/such/path/a") is True,
       "same_volume: both vanished, equal strings -> True via a==b fallback")
    ok(h._same_volume("/no/such/path/a", "/no/such/path/b") is False,
       "same_volume: both vanished, different strings -> False")

    # ── _disk_fields ─────────────────────────────────────────────────────
    with tempfile.TemporaryDirectory() as d:
        fields = h._disk_fields(d)
        ok(fields is not None, "disk_fields: real path returns a result")
        label, frac = fields
        ok(label.endswith("GB free"), "disk_fields: label is '<N>GB free'")
        ok(0.0 <= frac <= 1.0, "disk_fields: fraction-used is in [0,1]")
    ok(h._disk_fields("/no/such/mount/point/at/all") is None,
       "disk_fields: unstat-able path -> None")

    # ── drain_eta_fields / queue_health: real ItemStore-built temp DB ────
    tmp = Path(tempfile.mkdtemp())
    db = ItemStore.open(str(tmp / "suite.db"))
    GB = 1_000_000_000
    real_suite_db = h.SUITE_DB
    h.SUITE_DB = tmp / "suite.db"
    try:
        eta = h.drain_eta_fields(60)
        ok(eta is not None and eta["remaining_files"] == 0
           and eta["eta_seconds"] is None,
           "drain_eta_fields: empty queue -> nothing remaining, eta None")

        db.add_item(source="archiver", platform="x", username="alice",
                    identifier="p1", file_path=str(tmp / "p1.mp4"),
                    file_size_bytes=2 * GB)
        eta = h.drain_eta_fields(60)
        ok(eta["remaining_files"] == 1 and eta["eta_seconds"] is None,
           "drain_eta_fields: pending but nothing sent in window -> n/a, "
           "never a guess")

        # 3 GB sent over the last 30 minutes -> ~1.67 MB/s; 2 GB left -> ~20m
        for ident, mins_ago in (("s1", 30), ("s2", 20), ("s3", 10)):
            db.add_item(source="archiver", platform="x", username="alice",
                        identifier=ident, file_path=str(tmp / f"{ident}.mp4"),
                        file_size_bytes=1 * GB)
            db.conn.execute(
                "UPDATE items SET status='sent', sent_at=? WHERE identifier=?",
                (_iso(datetime.now(timezone.utc) - timedelta(minutes=mins_ago)),
                 ident))
        db.conn.commit()
        eta = h.drain_eta_fields(60)
        ok(eta["remaining_bytes"] == 2 * GB,
           "drain_eta_fields: remaining_bytes counts only pending/sending")
        expect_rate = 3 * GB / 1800.0  # 3 GB / 30 min span
        ok(eta["rate_bps"] is not None
           and abs(eta["rate_bps"] - expect_rate) / expect_rate < 0.05,
           "drain_eta_fields: rate_bps ~= bytes-sent / window-span")
        expect_eta = (2 * GB) / eta["rate_bps"]
        ok(abs(eta["eta_seconds"] - expect_eta) < 1,
           "drain_eta_fields: eta_seconds = remaining_bytes / rate_bps")

        qh = h.queue_health()
        ok(qh is not None and qh["null_hash"] == 1,
           "queue_health: null_hash counts only unsent rows with no content_hash")
        ok(qh["oldest_pending"] is not None,
           "queue_health: oldest_pending set while p1 is still pending")
        ok(qh["last_sent"] is not None,
           "queue_health: last_sent reflects the most recent send")

        db.conn.execute(
            "UPDATE items SET status='sending', claimed_at=? "
            "WHERE identifier='p1'", (_iso(datetime.now(timezone.utc)),))
        db.conn.commit()
        qh = h.queue_health()
        ok(qh["oldest_sending"] is not None,
           "queue_health: oldest_sending set once a row is claimed")
        # recorder_pending is None before any recorder row exists
        ok(h.queue_health()["oldest_recorder_pending"] is None,
           "queue_health: oldest_recorder_pending None before recorder row")
        # add a pending recorder row
        db.add_item(
            source="recorder",
            platform="tiktok",
            username="testuser",
            identifier="rec123",
            file_path=str(tmp / "recorder_test.mp4"),
            file_size_bytes=1024,
        )
        # now oldest_recorder_pending should be set
        qh2 = h.queue_health()
        ok(qh2["oldest_recorder_pending"] is not None,
           "queue_health: oldest_recorder_pending set after recorder row")
        ok(qh2["recorder_missing"] is None,
           "queue_health: recorder_missing None before write")
        missing_payload = json.dumps({
            "count": 2,
            "last_file": "clip.mp4",
            "last_at": _iso(datetime.now(timezone.utc)),
        })
        db.meta_set(RECORDER_MISSING_KEY, missing_payload)
        qh3 = h.queue_health()
        ok(qh3 is not None and qh3["recorder_missing"] == missing_payload,
           "queue_health: recorder_missing equals stored string")
    finally:
        db.close()
        h.SUITE_DB = real_suite_db

    # ── down_services ────────────────────────────────────────────────────
    live = {"archiver": (1234, "running"), "bot": (None, "idle"),
            "recorder": (None, "running"), "subtitle": (5678, "running")}
    ok(h.down_services(live, "running") == ["bot", "recorder"],
       "down_services: pid None -> down, bot running -> down; order = input")
    ok(h.down_services(live, "enabled") == ["bot", "recorder"],
       "down_services: bot enabled -> down")
    ok(h.down_services(live, "disabled") == ["recorder"],
       "down_services: bot disabled -> not down")
    ok(h.down_services(live, None) == ["recorder"],
       "down_services: bot_job None -> bot not down")
    ok(h.down_services({"bot": (None, "idle")}, "enabled") == ["bot"],
       "down_services: only bot, enabled -> down")
    ok(h.down_services({"bot": (None, "idle")}, "disabled") == [],
       "down_services: only bot, disabled -> not down")
    ok(h.down_services({"archiver": (1234, "running")}, "running") == [],
       "down_services: live pid -> not down")
    order_live = {"third": (None, "x"), "first": (None, "x"),
                  "second": (None, "x")}
    ok(h.down_services(order_live, "disabled") == ["third", "first", "second"],
       "down_services: output order follows input dict order")

    # recorder_stall_warning pure checks
    now = datetime.now(timezone.utc)
    # qh=None
    ok(h.recorder_stall_warning(None, now=now) is None,
       "recorder_stall_warning: None for qh=None")
    # 10 minutes old -> no warning
    ten_min_ago = _iso(now - timedelta(minutes=10))
    ok(h.recorder_stall_warning({"oldest_recorder_pending": ten_min_ago},
           now=now) is None,
       "recorder_stall_warning: None for 10min old pending")
    # 2 hours old, last_sent=None -> warning
    two_hours_ago = _iso(now - timedelta(hours=2))
    warn = h.recorder_stall_warning({"oldest_recorder_pending": two_hours_ago},
             now=now)
    ok(warn is not None and warn != "",
       "recorder_stall_warning: non-empty for 2hr old pending, last_sent=None")
    # 2 hours old, with last_sent timestamp -> warning
    qh_with_last = {"oldest_recorder_pending": two_hours_ago,
                    "last_sent": _iso(now - timedelta(hours=1))}
    warn2 = h.recorder_stall_warning(qh_with_last, now=now)
    ok(warn2 is not None and warn2 != "",
       "recorder_stall_warning: non-empty for 2hr old pending with last_sent")
    # unparseable timestamp -> None
    ok(h.recorder_stall_warning({"oldest_recorder_pending": "not-a-date"},
           now=now) is None,
       "recorder_stall_warning: None for unparseable timestamp")

    # recorder_missing_warning pure checks
    ok(h.recorder_missing_warning(None, now=now) is None,
       "recorder_missing_warning: None for qh=None")
    ok(h.recorder_missing_warning({"recorder_missing": None},
           now=now) is None,
       "recorder_missing_warning: None for recorder_missing=None")
    two_h_loss = json.dumps({
        "count": 3,
        "last_file": "a.mp4",
        "last_at": _iso(now - timedelta(hours=2)),
    })
    miss_2h = h.recorder_missing_warning({"recorder_missing": two_h_loss},
                                         now=now)
    ok(miss_2h is not None
       and miss_2h.startswith(
           "3 recording(s) missing before upload, last a.mp4"),
       "recorder_missing_warning: prefix matches for 2hr old loss")
    near_expiry = json.dumps({
        "count": 1,
        "last_file": "b.mp4",
        "last_at": _iso(now - timedelta(days=6, hours=23)),
    })
    ok(h.recorder_missing_warning({"recorder_missing": near_expiry},
           now=now) is not None,
       "recorder_missing_warning: still warns at 6d 23h")
    expired = json.dumps({
        "count": 1,
        "last_file": "c.mp4",
        "last_at": _iso(now - timedelta(days=7, hours=1)),
    })
    ok(h.recorder_missing_warning({"recorder_missing": expired},
           now=now) is None,
       "recorder_missing_warning: None at 7d 1h")
    malformed = (
        ("not json", "not json"),
        ("[]", "[]"),
        ("{}", "{}"),
        ("string count", json.dumps({
            "count": "3",
            "last_file": "a.mp4",
            "last_at": _iso(now - timedelta(hours=1)),
        })),
        ("unparseable last_at", json.dumps({
            "count": 1,
            "last_file": "a.mp4",
            "last_at": "not-a-date",
        })),
    )
    for label, raw in malformed:
        ok(h.recorder_missing_warning({"recorder_missing": raw},
               now=now) is None,
           f"recorder_missing_warning: None for malformed ({label})")

    # ── _archiver_lane_rows ───────────────────────────────────────────
    old_color = h._USE_COLOR
    h._USE_COLOR = False
    try:
        now = time.time()
        mixed_phase = {
            "phase": "running",
            "lanes": {
                "x": {
                    "phase": "running",
                    "run_n": 3,
                    "user": "alice",
                    "since": now - 120,
                },
                "tiktok": {
                    "phase": "sleeping",
                    "run_n": 2,
                    "since": now,
                    "wake_at": now + 1830,
                },
                "instagram": {
                    "phase": "running",
                    "run_n": 5,
                    "user": None,
                    "since": now - 10,
                    "quiet_until": now + 7260,
                },
            },
        }
        rows = h._archiver_lane_rows(mixed_phase, anim=None)
        ok(len(rows) == 4, "_archiver_lane_rows: mixed lanes returns 4 rows")
        ok("2/3 lanes scanning" in rows[0] and "phase" in rows[0],
           "_archiver_lane_rows: header shows 2/3 lanes scanning")
        ok("instagram  quiet" in rows[1] and "resumes in 2h" in rows[1]
           and "run #5" in rows[1],
           "_archiver_lane_rows: instagram quiet row sorted first")
        ok("tiktok  resting" in rows[2] and "next run in 30m" in rows[2]
           and "run #2" in rows[2],
           "_archiver_lane_rows: tiktok resting row sorted second")
        ok("x/@alice" in rows[3] and "2m ago" in rows[3]
           and "run #3" in rows[3],
           "_archiver_lane_rows: x active user row sorted third")

        expired_quiet_phase = {
            "phase": "running",
            "lanes": {
                "x": {
                    "phase": "running",
                    "run_n": 1,
                    "user": None,
                    "since": now,
                    "quiet_until": now - 5,
                },
            },
        }
        rows = h._archiver_lane_rows(expired_quiet_phase, anim=None)
        ok(len(rows) == 2 and "x  scanning" in rows[1]
           and "quiet" not in rows[1],
           "_archiver_lane_rows: expired quiet falls back to scanning")

        resting_phase = {
            "phase": "sleeping",
            "wake_at": now + 630,
            "lanes": {
                "x": {
                    "phase": "sleeping",
                    "run_n": 1,
                    "since": now,
                    "wake_at": now + 630,
                },
            },
        }
        rows = h._archiver_lane_rows(resting_phase, anim=None)
        ok(len(rows) == 2, "_archiver_lane_rows: all resting returns 2 rows")
        ok("all lanes resting" in rows[0] and "next run in 10m" in rows[0],
           "_archiver_lane_rows: header shows all lanes resting with next run")
        rows = h._archiver_lane_rows(
            {
                "phase": "running",
                "lanes": {
                    "tiktok": {"phase": "running", "run_n": 2, "user": "bob", "since": now},
                    "x": {"phase": "stopped", "run_n": 4, "since": now - 150},
                },
            },
            anim=None,
        )
        ok("1/2 lanes scanning" in rows[0],
           "_archiver_lane_rows: stopped lane excluded from running count")
        ok("x  stopped" in rows[2] and "since 2m ago" in rows[2] and "run #4" in rows[2],
           "_archiver_lane_rows: stopped lane shows stopped, age, and run")
    finally:
        h._USE_COLOR = old_color

    print(f"\nALL PASS ({_checks} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
