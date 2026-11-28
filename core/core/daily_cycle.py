from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
import json
import random

IG_DAILY_CYCLE_META_KEY = "instagram_daily_cycle"


def _fresh_state() -> dict:
    return {
        "day": "",
        "quota": 0,
        "today_picked": [],
        "today_done": [],
        "remaining": [],
        "cycle_done": [],
        "cycle_n": 0,
    }


def _normalize_int(val: object) -> int:
    if isinstance(val, bool):
        return 0
    if isinstance(val, int):
        return max(0, val)
    if isinstance(val, str):
        try:
            return max(0, int(val))
        except ValueError:
            return 0
    return 0


def _normalize_str_list(val: object) -> list[str]:
    if not isinstance(val, list):
        return []
    return list(dict.fromkeys(item for item in val if isinstance(item, str)))


def local_day_key(now: datetime | None = None) -> str:
    """Return the local calendar date formatted as YYYY-MM-DD."""
    if now is None:
        local_dt = datetime.now().astimezone()
    elif now.tzinfo is None or now.utcoffset() is None:
        local_dt = now.replace(tzinfo=timezone.utc).astimezone()
    else:
        local_dt = now.astimezone()
    return local_dt.strftime("%Y-%m-%d")


def quiet_wait_seconds(
    hours: tuple[int, int] | None,
    *,
    salt: str,
    now: datetime | None = None,
    rng: random.Random | None = None,
) -> float:
    """Return seconds to pause inside the daily local quiet window, or 0.0.

    Window start gets a deterministic 0-30 min per-day/salt jitter and active
    waits add 0-30 min from ``rng``; DST shifts can make the pause up to an
    hour off (accepted).
    """
    if hours is None:
        return 0.0
    start_hour, end_hour = hours
    if start_hour == end_hour:
        return 0.0

    if now is None:
        local_dt = datetime.now().astimezone()
    elif now.tzinfo is None or now.utcoffset() is None:
        local_dt = now.replace(tzinfo=timezone.utc).astimezone()
    else:
        local_dt = now.astimezone()

    today = local_dt.date()
    active_rng = random if rng is None else rng
    for day_offset in (-1, 0):
        start_date = today + timedelta(days=day_offset)
        end_date = start_date if start_hour < end_hour else start_date + timedelta(days=1)
        start_base = datetime(
            start_date.year, start_date.month, start_date.day, start_hour, tzinfo=local_dt.tzinfo
        )
        end_dt = datetime(
            end_date.year, end_date.month, end_date.day, end_hour, tzinfo=local_dt.tzinfo
        )
        start_jitter = random.Random(f"{salt}:{start_date.isoformat()}").uniform(0.0, 30 * 60)
        start_dt = start_base + timedelta(seconds=start_jitter)
        if start_dt <= local_dt < end_dt:
            return (end_dt - local_dt).total_seconds() + active_rng.uniform(0.0, 30 * 60)
    return 0.0


def load_cycle_state(raw: str | None) -> dict:
    """Parse and defensively normalize serialized daily-cycle JSON state."""
    if not raw or not isinstance(raw, str):
        return _fresh_state()
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return _fresh_state()
    if not isinstance(data, dict):
        return _fresh_state()

    day = data.get("day")
    return {
        "day": day if isinstance(day, str) else "",
        "quota": _normalize_int(data.get("quota")),
        "today_picked": _normalize_str_list(data.get("today_picked")),
        "today_done": _normalize_str_list(data.get("today_done")),
        "remaining": _normalize_str_list(data.get("remaining")),
        "cycle_done": _normalize_str_list(data.get("cycle_done")),
        "cycle_n": _normalize_int(data.get("cycle_n")),
    }


def dump_cycle_state(state: dict) -> str:
    """Serialize daily-cycle state into compact deterministic JSON."""
    return json.dumps(state, sort_keys=True, separators=(",", ":"))


def _rollover_day(
    state: dict,
    active_set: set[str],
    *,
    today: str,
    min_daily: int,
    max_daily: int,
    rng: random.Random,
) -> None:
    done_yesterday = set(state["today_done"])
    known = set(state["remaining"]) | set(state["cycle_done"])
    for user in state["today_picked"]:
        if user not in done_yesterday and user in active_set and user not in known:
            state["remaining"].append(user)
            known.add(user)

    state["day"] = today
    state["today_picked"] = []
    state["today_done"] = []
    if max_daily <= 0:
        state["quota"] = 0
        return

    lo = max(0, min(min_daily, max_daily))
    hi = max(lo, max_daily)
    state["quota"] = rng.randint(lo, hi)


def plan_daily_users(
    active_users: Sequence[str],
    raw_state: str | None,
    *,
    today: str,
    min_daily: int = 2,
    max_daily: int = 3,
    rng: random.Random | None = None,
) -> tuple[tuple[str, ...], str]:
    """Select and persist today's due users for the active cycle."""
    active_list = list(dict.fromkeys(active_users))
    active_set = set(active_list)
    state = load_cycle_state(raw_state)
    r = rng if rng is not None else random.Random()

    for key in ("remaining", "cycle_done", "today_picked", "today_done"):
        state[key] = [u for u in dict.fromkeys(state[key]) if u in active_set]

    if state["day"] != today:
        _rollover_day(
            state,
            active_set,
            today=today,
            min_daily=min_daily,
            max_daily=max_daily,
            rng=r,
        )
        if max_daily <= 0:
            return tuple(active_list), dump_cycle_state(state)

    if max_daily <= 0:
        return tuple(active_list), dump_cycle_state(state)

    tracked = set(state["remaining"]) | set(state["today_picked"]) | set(state["cycle_done"])
    for user in active_list:
        if user not in tracked:
            state["remaining"].append(user)
            tracked.add(user)

    if state["cycle_n"] <= 0 and (state["remaining"] or active_list):
        state["cycle_n"] = 1

    while len(state["today_picked"]) < state["quota"]:
        picked_set = set(state["today_picked"])
        eligible = [u for u in state["remaining"] if u not in picked_set]
        if not eligible:
            if not state["remaining"] and active_list:
                state["cycle_n"] += 1
                state["cycle_done"] = []
                state["remaining"] = list(active_list)
                r.shuffle(state["remaining"])
                eligible = [u for u in state["remaining"] if u not in picked_set]
            if not eligible:
                break
        choice = r.choice(eligible)
        state["remaining"].remove(choice)
        state["today_picked"].append(choice)

    done_set = set(state["today_done"])
    due = tuple(u for u in state["today_picked"] if u not in done_set)
    return due, dump_cycle_state(state)


def mark_user_done(raw_state: str | None, username: str, *, today: str) -> str:
    """Record a picked user as completed for today and return updated JSON state."""
    state = load_cycle_state(raw_state)
    if state["day"] == today and username in state["today_picked"]:
        if username not in state["today_done"]:
            state["today_done"].append(username)
        if username not in state["remaining"] and username not in state["cycle_done"]:
            state["cycle_done"].append(username)
    return dump_cycle_state(state)


def cycle_summary(raw_state: str | None, active_count: int) -> str:
    """Return a concise one-line human status string for the cycle state."""
    state = load_cycle_state(raw_state)
    day = state["day"] or "-"
    return (
        f"day={day} today={len(state['today_done'])}/{state['quota']} "
        f"cycle={state['cycle_n']} remaining={len(state['remaining'])}/{active_count}"
    )
