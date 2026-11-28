"""
Self-test for core.daily_cycle.

Run: PYTHONPATH=core PYTHONUTF8=1 .venv-test/bin/python3 -m core._selftest_daily_cycle
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import random
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.daily_cycle import (  # noqa: E402
    IG_DAILY_CYCLE_META_KEY,
    cycle_summary,
    dump_cycle_state,
    load_cycle_state,
    local_day_key,
    mark_user_done,
    plan_daily_users,
    quiet_wait_seconds,
)
from core.store import ItemStore  # noqa: E402

passed = 0


def check(cond: bool, msg: str) -> None:
    global passed
    passed += 1
    assert cond, f"FAIL: {msg}"
    print(f"  ✓ {msg}")


def test_local_day_key() -> None:
    print("\n── local_day_key ──")
    today_str = local_day_key()
    check(
        len(today_str) == 10 and date.fromisoformat(today_str).isoformat() == today_str,
        "None returns valid YYYY-MM-DD local date",
    )
    check(
        today_str == datetime.now().astimezone().strftime("%Y-%m-%d"),
        "None matches current local date",
    )

    utc_dt = datetime(2026, 6, 15, 23, 30, 0, tzinfo=timezone.utc)
    naive_dt = datetime(2026, 6, 15, 23, 30, 0)
    plus_dt = utc_dt.astimezone(timezone(timedelta(hours=5, minutes=30)))
    minus_dt = utc_dt.astimezone(timezone(timedelta(hours=-8)))
    expected = utc_dt.astimezone().strftime("%Y-%m-%d")

    check(local_day_key(utc_dt) == expected, "aware UTC datetime converts to local day")
    check(local_day_key(naive_dt) == expected, "naive datetime treated as UTC and converted")
    check(local_day_key(plus_dt) == expected, "aware +05:30 datetime converts to local day")
    check(local_day_key(minus_dt) == expected, "aware -08:00 datetime converts to local day")


def test_load_cycle_state() -> None:
    print("\n── load_cycle_state ──")
    clean = {
        "day": "",
        "quota": 0,
        "today_picked": [],
        "today_done": [],
        "remaining": [],
        "cycle_done": [],
        "cycle_n": 0,
    }
    for label, raw in (
        ("None", None),
        ("empty string", ""),
        ("invalid JSON", "{not-json"),
        ("JSON array", "[]"),
        ("JSON string", '"abc"'),
        ("JSON number", "42"),
    ):
        check(load_cycle_state(raw) == clean, f"{label} -> clean state")

    malformed = json.dumps(
        {
            "day": 123,
            "quota": True,
            "today_picked": ["a", 1, None, "a", "b"],
            "today_done": "bad",
            "remaining": -9,
            "cycle_done": [False, "c", "c"],
            "cycle_n": "-4",
        }
    )
    st = load_cycle_state(malformed)
    check(st["day"] == "", "non-str day normalized to ''")
    check(st["quota"] == 0, "bool quota normalized to 0")
    check(st["today_picked"] == ["a", "b"], "today_picked deduplicated and filtered to str")
    check(st["today_done"] == [], "non-list today_done normalized to []")
    check(st["remaining"] == [], "non-list remaining normalized to []")
    check(st["cycle_done"] == ["c"], "cycle_done filtered to str")
    check(st["cycle_n"] == 0, "negative int string cycle_n clamped to 0")

    valid_str_ints = load_cycle_state(
        json.dumps({"day": "2026-11-14", "quota": "3", "cycle_n": "2"})
    )
    check(
        valid_str_ints["day"] == "2026-11-14"
        and valid_str_ints["quota"] == 3
        and valid_str_ints["cycle_n"] == 2,
        "valid string integers and day preserved",
    )


def test_multiday_completion_without_repeat() -> None:
    print("\n── multi-day completion without repeat ──")
    users = [f"u{i}" for i in range(1, 8)]
    rng = random.Random(2)
    raw: str | None = None
    visited_cycle1: list[str] = []

    for day_idx in range(1, 10):
        day = f"2026-11-{day_idx:02d}"
        due, raw = plan_daily_users(
            users, raw, today=day, min_daily=2, max_daily=3, rng=rng
        )
        check(2 <= len(due) <= 3, f"day {day_idx} picks 2..3 users (got {len(due)})")
        st = load_cycle_state(raw)
        check(st["cycle_n"] == 1, f"day {day_idx} still in cycle 1")
        for u in due:
            check(u not in visited_cycle1, f"{u} not repeated in cycle 1")
            visited_cycle1.append(u)
            raw = mark_user_done(raw, u, today=day)
        exhausted, raw = plan_daily_users(
            users, raw, today=day, min_daily=2, max_daily=3, rng=rng
        )
        check(exhausted == (), f"day {day_idx} exhausted after marking all done")
        if len(visited_cycle1) == len(users):
            break

    check(
        len(visited_cycle1) == 7 and set(visited_cycle1) == set(users),
        "all 7 users visited exactly once in cycle 1",
    )

    due_next, raw = plan_daily_users(
        users, raw, today="2026-11-10", min_daily=2, max_daily=3, rng=rng
    )
    st_next = load_cycle_state(raw)
    check(2 <= len(due_next) <= 3, "first day of cycle 2 returns 2..3 users")
    check(st_next["cycle_n"] == 2, "cycle_n incremented to 2 after all 7 completed")


def test_same_day_reruns_and_partial_completion() -> None:
    print("\n── same-day reruns & partial completion ──")
    users = ["a", "b", "c", "d", "e"]
    day = "2026-11-10"
    due, raw = plan_daily_users(
        users, None, today=day, min_daily=3, max_daily=3, rng=random.Random(11)
    )
    check(len(due) == 3 and len(set(due)) == 3, "quota=3 picks 3 distinct users")

    due_rerun, raw = plan_daily_users(
        users, raw, today=day, min_daily=3, max_daily=3, rng=random.Random(99)
    )
    check(due_rerun == due, "same-day rerun before any done returns exact same tuple")

    raw = mark_user_done(raw, due[0], today=day)
    due_partial, raw = plan_daily_users(
        users, raw, today=day, min_daily=3, max_daily=3, rng=random.Random(99)
    )
    check(
        due_partial == due[1:],
        "marking first done leaves remaining 2 without picking replacement",
    )

    raw = mark_user_done(raw, due[1], today=day)
    raw = mark_user_done(raw, due[2], today=day)
    due_done, raw = plan_daily_users(
        users, raw, today=day, min_daily=3, max_daily=3, rng=random.Random(99)
    )
    check(due_done == (), "marking all picked done exhausts today's quota")


def test_failed_user_carried_across_rollover() -> None:
    print("\n── failed user carried across day rollover ──")
    users = ["a", "b", "c", "d"]
    day1 = "2026-11-11"
    day2 = "2026-11-12"
    day3 = "2026-11-13"

    due1, raw = plan_daily_users(
        users, None, today=day1, min_daily=3, max_daily=3, rng=random.Random(2)
    )
    check("b" in due1, "b selected on day 1")
    for u in due1:
        if u != "b":
            raw = mark_user_done(raw, u, today=day1)

    due2, raw = plan_daily_users(
        users, raw, today=day2, min_daily=1, max_daily=1, rng=random.Random(3)
    )
    st2 = load_cycle_state(raw)
    check(st2["cycle_n"] == 1, "remains in cycle 1 on rollover")
    check("b" in st2["remaining"], "failed user b returned to remaining on day rollover")
    check("b" not in st2["cycle_done"], "failed user b not marked in cycle_done")
    raw = mark_user_done(raw, due2[0], today=day2)

    due3, raw = plan_daily_users(
        users, raw, today=day3, min_daily=1, max_daily=1, rng=random.Random(3)
    )
    check(due3 == ("b",), "failed user b picked on subsequent day in same cycle")
    check(load_cycle_state(raw)["cycle_n"] == 1, "cycle 1 finishes without losing b")


def test_cycle_rollover_mid_day_no_duplicate() -> None:
    print("\n── cycle rollover mid-day without duplicate ──")
    users = ["a", "b", "c", "d", "e"]
    raw = dump_cycle_state(
        {
            "day": "2026-11-01",
            "quota": 2,
            "today_picked": ["c", "d"],
            "today_done": ["c", "d"],
            "remaining": ["e"],
            "cycle_done": ["a", "b", "c", "d"],
            "cycle_n": 1,
        }
    )

    due, raw = plan_daily_users(
        users, raw, today="2026-11-02", min_daily=3, max_daily=3, rng=random.Random(7)
    )
    st = load_cycle_state(raw)
    check(len(due) == 3 and len(set(due)) == 3, "returns 3 distinct users across rollover")
    check(due[0] == "e", "remaining user e picked first before new cycle")
    check(set(due[1:]).issubset({"a", "b", "c", "d"}), "other 2 picks come from a..d")
    check(st["cycle_n"] == 2, "cycle_n increments to 2 on mid-day rollover")
    check("e" in st["remaining"], "e remains in cycle 2 remaining")

    for u in due:
        raw = mark_user_done(raw, u, today="2026-11-02")
    st_after = load_cycle_state(raw)
    check("e" in st_after["remaining"], "e still in cycle 2 remaining after day completion")
    check("e" not in st_after["cycle_done"], "e not prematurely marked done for cycle 2")

    due_next, raw = plan_daily_users(
        users, raw, today="2026-11-03", min_daily=3, max_daily=3, rng=random.Random(7)
    )
    check(len(due_next) == 3 and "e" in due_next, "e is visited once in cycle 2")
    check(
        set(due[1:]) | set(due_next) == set(users),
        "all 5 users covered in cycle 2 without duplicate",
    )


def test_mid_cycle_membership_changes() -> None:
    print("\n── mid-cycle membership changes ──")
    users = ["u1", "u2", "u3", "u4", "u5"]
    day1 = "2026-11-01"
    due0, raw = plan_daily_users(
        users, None, today=day1, min_daily=2, max_daily=2, rng=random.Random(5)
    )
    st0 = load_cycle_state(raw)
    removed_picked = due0[1]
    removed_remaining = st0["remaining"][0]
    updated_users = [u for u in users if u not in (removed_picked, removed_remaining)] + ["newbie"]

    due1, raw = plan_daily_users(
        updated_users, raw, today=day1, min_daily=2, max_daily=2, rng=random.Random(5)
    )
    st1 = load_cycle_state(raw)
    check(
        removed_picked not in due1 and removed_remaining not in due1,
        "removed users absent from due",
    )
    for field in ("remaining", "today_picked", "today_done", "cycle_done"):
        check(
            removed_picked not in st1[field] and removed_remaining not in st1[field],
            f"removed users pruned from {field}",
        )
    check(
        "newbie" in st1["remaining"] or "newbie" in st1["today_picked"],
        "newbie folded into active cycle 1",
    )

    visited = list(due1)
    for u in due1:
        raw = mark_user_done(raw, u, today=day1)

    due2, raw = plan_daily_users(
        updated_users,
        raw,
        today="2026-11-02",
        min_daily=2,
        max_daily=2,
        rng=random.Random(5),
    )
    visited.extend(due2)
    check(load_cycle_state(raw)["cycle_n"] == 1, "still cycle 1 while finishing remaining 2")
    check(
        set(visited) == set(updated_users) and "newbie" in visited,
        "newbie visited before cycle 1 finishes",
    )


def test_small_roster_and_edge_cases() -> None:
    print("\n── small roster & edge cases ──")
    due_small, raw_small = plan_daily_users(
        ["x", "y"], None, today="2026-11-14", min_daily=3, max_daily=3, rng=random.Random(1)
    )
    check(
        len(due_small) == 2 and set(due_small) == {"x", "y"},
        "2-user roster with quota=3 returns 2 distinct users without looping",
    )

    due_empty, _ = plan_daily_users(
        [], raw_small, today="2026-11-15", min_daily=2, max_daily=3, rng=random.Random(1)
    )
    check(due_empty == (), "empty active_users returns ()")

    due_zero, _ = plan_daily_users(
        ["u1", "u2", "u3", "u4"],
        None,
        today="2026-11-14",
        min_daily=2,
        max_daily=0,
        rng=random.Random(1),
    )
    check(due_zero == ("u1", "u2", "u3", "u4"), "max_daily=0 returns all active users")

    due_neg, _ = plan_daily_users(
        ["u1", "u2", "u3"],
        raw_small,
        today="2026-11-15",
        min_daily=2,
        max_daily=-1,
        rng=random.Random(1),
    )
    check(due_neg == ("u1", "u2", "u3"), "max_daily<0 returns all active users")


def test_itemstore_persistence() -> None:
    print("\n── ItemStore meta_get / meta_set persistence ──")
    users = ["a", "b", "c", "d"]
    day = "2026-11-14"
    with tempfile.TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "suite.db")
        with ItemStore.open(db_path) as db:
            check(db.meta_get(IG_DAILY_CYCLE_META_KEY) is None, "initial meta_get is None")
            due, raw = plan_daily_users(
                users, None, today=day, min_daily=2, max_daily=2, rng=random.Random(42)
            )
            raw = mark_user_done(raw, due[0], today=day)
            db.meta_set(IG_DAILY_CYCLE_META_KEY, raw)

        with ItemStore.open(db_path) as db2:
            loaded = db2.meta_get(IG_DAILY_CYCLE_META_KEY)
            check(loaded == raw, "meta_get reloads persisted state from disk")
            due_rem, _ = plan_daily_users(
                users, loaded, today=day, min_daily=2, max_daily=2, rng=random.Random(42)
            )
            check(due_rem == (due[1],), "reloaded state preserves partial day progress")


def test_cycle_summary() -> None:
    print("\n── cycle_summary ──")
    s_empty = cycle_summary(None, 10)
    check(
        isinstance(s_empty, str) and bool(s_empty.strip()),
        "empty state summary is non-empty string",
    )
    check(
        "day=-" in s_empty and "0/0" in s_empty and "cycle=0" in s_empty,
        "empty state summary includes day, count, cycle",
    )

    raw = dump_cycle_state(
        {
            "day": "2026-11-14",
            "quota": 3,
            "today_picked": ["a", "b", "c"],
            "today_done": ["a"],
            "remaining": ["d", "e", "f", "g"],
            "cycle_done": ["a", "h", "i", "j"],
            "cycle_n": 2,
        }
    )
    s_active = cycle_summary(raw, 10)
    check("2026-11-14" in s_active, "active summary contains day")
    check("1/3" in s_active and "4/10" in s_active, "active summary contains counts")
    check("cycle=2" in s_active, "active summary contains cycle number")


def test_quiet_wait_seconds() -> None:
    print("\n[quiet_wait_seconds]")

    def local_dt(day: int, hour: int, minute: int = 0) -> datetime:
        return datetime(2026, 11, day, hour, minute).astimezone()

    check(
        quiet_wait_seconds(None, salt="acct", now=local_dt(20, 4), rng=random.Random(1)) == 0.0,
        "None hours returns 0.0",
    )
    check(
        quiet_wait_seconds((3, 3), salt="acct", now=local_dt(20, 3, 30), rng=random.Random(1))
        == 0.0,
        "equal start and end hours returns 0.0",
    )
    check(
        quiet_wait_seconds((1, 8), salt="acct", now=local_dt(20, 12), rng=random.Random(1)) == 0.0,
        "outside quiet window returns 0.0",
    )

    deep_wait = quiet_wait_seconds(
        (1, 8), salt="acct", now=local_dt(20, 4), rng=random.Random(2)
    )
    check(
        4 * 3600 <= deep_wait <= 4 * 3600 + 30 * 60,
        "deep inside window waits between 4h and 4h30m",
    )

    check(
        quiet_wait_seconds((1, 8), salt="acct", now=local_dt(20, 1, 31), rng=random.Random(3))
        > 0.0,
        "just past max jittered start is active",
    )
    check(
        quiet_wait_seconds((1, 8), salt="acct", now=local_dt(20, 0, 59), rng=random.Random(3))
        == 0.0,
        "just before window start hour returns 0.0",
    )
    check(
        quiet_wait_seconds((1, 8), salt="acct", now=local_dt(20, 8, 0), rng=random.Random(3))
        == 0.0,
        "exact window end returns 0.0",
    )

    check(
        quiet_wait_seconds((22, 6), salt="acct", now=local_dt(20, 23, 45), rng=random.Random(4))
        > 0.0,
        "midnight-wrap window active before midnight",
    )
    wrap_wait = quiet_wait_seconds(
        (22, 6), salt="acct", now=local_dt(21, 3, 0), rng=random.Random(5)
    )
    check(wrap_wait > 0.0, "midnight-wrap window active after midnight")
    check(
        3 * 3600 <= wrap_wait <= 3 * 3600 + 30 * 60,
        "midnight-wrap 03:00 waits between 3h and 3h30m",
    )
    check(
        quiet_wait_seconds((22, 6), salt="acct", now=local_dt(21, 12, 0), rng=random.Random(5))
        == 0.0,
        "outside midnight-wrap window returns 0.0",
    )

    def first_positive_minute(day: int, salt: str) -> int | None:
        for minute in range(32):
            wait = quiet_wait_seconds(
                (1, 8), salt=salt, now=local_dt(day, 1, minute), rng=random.Random(6)
            )
            if wait > 0.0:
                return minute
        return None

    scan_a = first_positive_minute(20, "acct-a")
    scan_b = first_positive_minute(20, "acct-a")
    check(scan_a is not None and scan_a == scan_b, "start jitter stable across scans")

    distinct_days = {first_positive_minute(day, "acct-a") for day in range(15, 25)}
    distinct_salts = {first_positive_minute(20, f"acct-{idx}") for idx in range(8)}
    check(
        len(distinct_days) >= 2 and len(distinct_salts) >= 2,
        "start jitter varies across days and salts",
    )


def main() -> int:
    print("core.daily_cycle self-test")
    test_local_day_key()
    test_load_cycle_state()
    test_multiday_completion_without_repeat()
    test_same_day_reruns_and_partial_completion()
    test_failed_user_carried_across_rollover()
    test_cycle_rollover_mid_day_no_duplicate()
    test_mid_cycle_membership_changes()
    test_small_roster_and_edge_cases()
    test_itemstore_persistence()
    test_cycle_summary()
    test_quiet_wait_seconds()
    print(f"\nALL PASS ({passed} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
