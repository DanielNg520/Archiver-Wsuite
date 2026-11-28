from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import tomllib
from typing import Any

from core.daily_cycle import local_day_key
from core.env import read_env_file

DAILY_META_PREFIX = "archiver_daily:"
DEFAULT_MAX_DAYS = 14
DEFAULT_LIST_THRESHOLD = 10
_PLATFORM_DISPLAY = {"x": "X", "tiktok": "TikTok", "instagram": "Instagram"}
_BUILTIN_PLATFORMS = ("x", "tiktok", "instagram")

_DATE_KEY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class PlatformDailySummary:
    platform: str
    total_users: int
    updated_users: tuple[str, ...]
    failed_users: dict[str, str]
    platform_error: str | None = None


def daily_meta_key(platform: str) -> str:
    return f"{DAILY_META_PREFIX}{platform}"


def _is_valid_day_key(key: object) -> bool:
    if not isinstance(key, str) or not _DATE_KEY_RE.fullmatch(key):
        return False
    try:
        date.fromisoformat(key)
    except ValueError:
        return False
    return True


def _prune_days(data: dict[str, Any], max_days: int = DEFAULT_MAX_DAYS) -> dict[str, Any]:
    if max_days <= 0 or not isinstance(data, dict):
        return {}
    valid = [
        (k, v)
        for k, v in data.items()
        if _is_valid_day_key(k) and isinstance(v, dict)
    ]
    valid.sort(key=lambda item: item[0], reverse=True)
    return dict(valid[:max_days])


def _load_platform_days(conn_or_cur: Any, platform: str) -> dict[str, Any]:
    row = conn_or_cur.execute(
        "SELECT value FROM metadata WHERE key=?",
        (daily_meta_key(platform),),
    ).fetchone()
    if not row:
        return {}
    raw = row[0]
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _save_platform_days(cur: Any, platform: str, days: dict[str, Any]) -> None:
    cur.execute(
        "INSERT INTO metadata (key, value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (daily_meta_key(platform), json.dumps(days, separators=(",", ":"), sort_keys=True)),
    )


def _extract_day_entry(
    days: dict[str, Any],
    day: str,
) -> tuple[set[str], dict[str, str], str | None]:
    raw = days.get(day)
    if not isinstance(raw, dict):
        return set(), {}, None

    raw_upd = raw.get("updated")
    updated: set[str] = set()
    if isinstance(raw_upd, list):
        for item in raw_upd:
            if isinstance(item, str):
                clean = item.lstrip("@").strip()
                if clean:
                    updated.add(clean)

    raw_fail = raw.get("failed")
    failed: dict[str, str] = {}
    if isinstance(raw_fail, dict):
        for k, v in raw_fail.items():
            if isinstance(k, str):
                clean = k.lstrip("@").strip()
                if clean:
                    msg = v if isinstance(v, str) else ("" if v is None else str(v))
                    failed[clean] = msg.strip()[:160]

    raw_err = raw.get("platform_error")
    platform_error = (
        raw_err.strip()[:160]
        if isinstance(raw_err, str) and raw_err.strip()
        else None
    )
    return updated, failed, platform_error


def _build_day_entry(
    updated: set[str],
    failed: dict[str, str],
    platform_error: str | None,
) -> dict[str, Any]:
    return {
        "updated": sorted(updated),
        "failed": dict(sorted(failed.items())),
        "platform_error": platform_error,
    }


def record_user_scan(
    db: Any,
    platform: str,
    username: str,
    status: str,
    *,
    reason: str = "",
    day: str | None = None,
    max_days: int = DEFAULT_MAX_DAYS,
) -> None:
    target_day = day or local_day_key()
    clean_user = username.lstrip("@").strip()
    if not clean_user:
        return

    with db._immediate() as cur:
        days = _load_platform_days(cur, platform)
        updated, failed, platform_error = _extract_day_entry(days, target_day)
        if status == "ok":
            updated.add(clean_user)
            failed.pop(clean_user, None)
            platform_error = None
        elif status == "banned":
            updated.discard(clean_user)
            failed.pop(clean_user, None)
        else:
            updated.discard(clean_user)
            failed[clean_user] = (reason or status).strip()[:160]

        days[target_day] = _build_day_entry(updated, failed, platform_error)
        _save_platform_days(cur, platform, _prune_days(days, max_days))


def record_platform_error(
    db: Any,
    platform: str,
    reason: str,
    *,
    day: str | None = None,
    max_days: int = DEFAULT_MAX_DAYS,
) -> None:
    target_day = day or local_day_key()

    with db._immediate() as cur:
        days = _load_platform_days(cur, platform)
        updated, failed, _ = _extract_day_entry(days, target_day)
        platform_error = (reason or "error").strip()[:160]
        days[target_day] = _build_day_entry(updated, failed, platform_error)
        _save_platform_days(cur, platform, _prune_days(days, max_days))


def active_platform_users(config_dir: Path) -> dict[str, tuple[str, ...]]:
    cfg_dir = Path(config_dir)
    config_path = cfg_dir / "config.toml"
    if not config_path.is_file():
        return {}
    try:
        with config_path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}

    env_values = read_env_file(cfg_dir / ".env")
    raw_enabled = env_values.get("ENABLED_PLATFORMS", "").strip()
    if not raw_enabled:
        raw_enabled = os.environ.get("ENABLED_PLATFORMS", "x,tiktok,instagram").strip()
    enabled_set = {
        p.strip().lower()
        for p in raw_enabled.split(",")
        if p.strip()
    }

    platforms_cfg = data.get("platform", {})
    if not isinstance(platforms_cfg, dict):
        platforms_cfg = {}
    global_cfg = data.get("global", {})
    if not isinstance(global_cfg, dict):
        global_cfg = {}

    rosters: dict[str, tuple[str, ...]] = {}
    for plat in _BUILTIN_PLATFORMS:
        if plat not in enabled_set:
            continue
        plat_cfg = platforms_cfg.get(plat, {})
        if not isinstance(plat_cfg, dict):
            plat_cfg = {}

        if "download_enabled" in plat_cfg:
            download_enabled = plat_cfg["download_enabled"]
        elif "download_enabled" in global_cfg:
            download_enabled = global_cfg["download_enabled"]
        else:
            download_enabled = True
        if download_enabled is False:
            continue

        raw_users = plat_cfg.get("users", [])
        if not isinstance(raw_users, list):
            continue

        deleting = plat_cfg.get("deleting", {})
        deleting_keys = (
            {k.lstrip("@").strip() for k in deleting if isinstance(k, str)}
            if isinstance(deleting, dict)
            else set()
        )

        seen: set[str] = set()
        users: list[str] = []
        for raw_u in raw_users:
            if not isinstance(raw_u, str) or not raw_u.strip():
                continue
            clean = raw_u.lstrip("@").strip()
            if not clean or clean in deleting_keys or clean in seen:
                continue
            seen.add(clean)
            users.append(clean)

        if users:
            rosters[plat] = tuple(users)

    return rosters


def load_daily_summary(
    db_path: Path,
    config_dir: Path,
    *,
    day: str | None = None,
) -> list[PlatformDailySummary]:
    target_day = day or local_day_key()
    rosters = active_platform_users(config_dir)
    if not rosters:
        return []

    def _zeroed() -> list[PlatformDailySummary]:
        return [
            PlatformDailySummary(
                platform=plat,
                total_users=len(roster),
                updated_users=(),
                failed_users={},
                platform_error=None,
            )
            for plat, roster in rosters.items()
        ]

    db_file = Path(db_path)
    if not db_file.exists():
        return _zeroed()

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        summaries: list[PlatformDailySummary] = []

        for platform, roster in rosters.items():
            roster_set = set(roster)
            days = _load_platform_days(conn, platform)
            updated_set, failed_map, platform_error = _extract_day_entry(days, target_day)
            updated_set = {u for u in updated_set if u in roster_set}
            failed_map = {u: r for u, r in failed_map.items() if u in roster_set}

            for row in conn.execute(
                "SELECT username, last_run_utc FROM checkpoints WHERE platform=?",
                (platform,),
            ):
                username = row["username"]
                if not isinstance(username, str) or username not in roster_set or username in failed_map:
                    continue
                raw_ts = row["last_run_utc"]
                if not isinstance(raw_ts, str) or not raw_ts.strip():
                    continue
                try:
                    dt = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                except ValueError:
                    continue
                if dt.tzinfo is None or dt.utcoffset() is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if local_day_key(dt) == target_day:
                    updated_set.add(username)

            summaries.append(
                PlatformDailySummary(
                    platform=platform,
                    total_users=len(roster),
                    updated_users=tuple(sorted(updated_set)),
                    failed_users=dict(sorted(failed_map.items())),
                    platform_error=platform_error,
                )
            )
        return summaries
    except sqlite3.Error:
        return _zeroed()
    finally:
        if conn is not None:
            conn.close()


def format_daily_report(
    summaries: list[PlatformDailySummary],
    *,
    day: str | None = None,
    list_threshold: int = DEFAULT_LIST_THRESHOLD,
) -> str:
    target_day = day or local_day_key()
    if not summaries:
        return f"Archiver update ({target_day}): no active platforms."

    lines = [f"Archiver update ({target_day}):"]
    for s in summaries:
        label = _PLATFORM_DISPLAY.get(s.platform, s.platform.capitalize())
        n_upd = len(s.updated_users)
        n_fail = len(s.failed_users)

        base = f"{label}: {n_upd}/{s.total_users} users updated"
        if s.platform_error and n_upd == 0 and n_fail == 0:
            base += f" ({s.platform_error})"
        lines.append(base)

        if 0 < n_upd < list_threshold:
            lines.append("  updated: " + ", ".join(f"@{u}" for u in s.updated_users))

        if n_fail > 0:
            noun = "user" if n_fail == 1 else "users"
            failed_names = sorted(s.failed_users)
            failed_list = ", ".join(f"@{u}" for u in failed_names[:10])
            if n_fail > 10:
                failed_list += f" (+{n_fail - 10} more)"
            lines.append(f"  {n_fail} {noun} failed to update: {failed_list}")

        if s.platform_error and (n_upd > 0 or n_fail > 0):
            lines.append(f"  error: {s.platform_error}")

    return "\n".join(lines)
