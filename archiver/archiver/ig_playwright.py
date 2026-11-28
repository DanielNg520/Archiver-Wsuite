"""Hybrid Playwright Instagram downloader.

Browses Instagram profiles with Playwright (headless Firefox by default),
captures GraphQL/v1 API and SSR JSON payloads, falls back in-session to
``/p/<shortcode>/`` for unexpanded carousels or videos, downloads media via
``ctx.request.get`` into ``gallery-dl``/``core.identity``-compatible filenames,
updates the ``gallery-dl`` SQLite archive, and atomically writes back refreshed
cookies.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import random
import re
import sqlite3
from typing import Any, Iterable
from urllib.parse import urlparse

from core.browser_cookies import (
    launch_browser,
    netscape_to_playwright,
    playwright_to_netscape,
    write_atomic,
)

log = logging.getLogger(__name__)

_DEFAULT_REQUIRED_COOKIES: set[str] = {"sessionid", "csrftoken", "ds_user_id"}
_BLOCKED_URL_PARTS: tuple[str, ...] = (
    "/accounts/login/",
    "/challenge/",
    "/accounts/suspended/",
)
_AUTH_MARKERS: tuple[str, ...] = (
    "login_required",
    "challenge_required",
    "checkpoint_required",
)
_AUTH_TEXT_KEYS: tuple[str, ...] = (
    "message",
    "error",
    "error_type",
    "reason",
    "title",
    "detail",
    "feedback_title",
    "checkpoint_url",
)
_KNOWN_MEDIA_EXTS: set[str] = {
    "jpg",
    "jpeg",
    "png",
    "webp",
    "heic",
    "mp4",
    "mov",
    "m4v",
    "webm",
}
_POST_LINK_RE = re.compile(
    r"(?:https?://[^/\"'\s]+)?"
    r"(?:/[A-Za-z0-9._-]+)?"
    r"/(p|reel)/([A-Za-z0-9_-]+)/?"
)
_POST_SIGNAL_KEYS: tuple[str, ...] = (
    "image_versions2",
    "video_versions",
    "display_url",
    "display_resources",
    "video_url",
    "carousel_media",
    "edge_sidecar_to_children",
    "carousel_media_count",
)
_MAX_ABORT_SCROLL_DEFAULT = 25
_MAX_INCR_SCROLL_DEFAULT = 8


@dataclass(frozen=True)
class IgMediaAsset:
    """Single downloadable photo or video belonging to an Instagram post."""

    num: int
    url: str
    ext: str
    media_id: str = ""


@dataclass(frozen=True)
class IgPost:
    """Normalized Instagram post or reel metadata extracted from JSON or DOM."""

    shortcode: str
    media_id: str
    taken_at: int
    is_pinned: bool
    assets: tuple[IgMediaAsset, ...]
    needs_detail: bool = False


@dataclass(frozen=True)
class HybridRunResult:
    """Outcome summary of one hybrid Playwright user download run."""

    downloaded_files: int
    not_found: bool = False
    rate_limited: bool = False
    cookies_refreshed: bool = False


class IgAuthError(RuntimeError):
    """Raised when Instagram cookies are missing, expired, or challenged."""


class IgAccountGoneError(RuntimeError):
    """Raised when the target Instagram account no longer exists."""


class IgRateLimitError(RuntimeError):
    """Raised when Instagram returns HTTP 429 rate limiting."""


def _as_str(value: Any) -> str:
    if value in (None, ""):
        return ""
    return str(value).strip()


def _as_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _dim_area(item: dict[str, Any]) -> int:
    width = _as_int(item.get("width") or item.get("config_width"), 0)
    height = _as_int(item.get("height") or item.get("config_height"), 0)
    return max(0, width) * max(0, height)


def _infer_ext(url: str, *, is_video: bool) -> str:
    path = urlparse(url).path
    suffix = Path(path).suffix.lstrip(".").lower()
    if suffix == "jpeg":
        return "jpg"
    if suffix in _KNOWN_MEDIA_EXTS:
        return suffix
    return "mp4" if is_video else "jpg"


def _pick_best_video_url(item: dict[str, Any]) -> str | None:
    versions = item.get("video_versions")
    if isinstance(versions, list):
        best_url = ""
        best_area = -1
        for cand in versions:
            if not isinstance(cand, dict):
                continue
            url = _as_str(cand.get("url"))
            if not url:
                continue
            area = _dim_area(cand)
            if area > best_area:
                best_area = area
                best_url = url
        if best_url:
            return best_url

    direct = _as_str(item.get("video_url"))
    return direct or None


def _pick_best_image_url(item: dict[str, Any]) -> str | None:
    best_url = ""
    best_area = -1

    iv2 = item.get("image_versions2")
    if isinstance(iv2, dict) and isinstance(iv2.get("candidates"), list):
        for cand in iv2["candidates"]:
            if not isinstance(cand, dict):
                continue
            url = _as_str(cand.get("url"))
            if not url:
                continue
            area = _dim_area(cand)
            if area > best_area:
                best_area = area
                best_url = url

    resources = item.get("display_resources")
    if isinstance(resources, list):
        for res in resources:
            if not isinstance(res, dict):
                continue
            url = _as_str(res.get("src") or res.get("url"))
            if not url:
                continue
            area = _dim_area(res)
            if area > best_area:
                best_area = area
                best_url = url

    if best_url:
        return best_url

    direct = _as_str(item.get("display_url"))
    return direct or None


def _is_post_dict(obj: dict[str, Any]) -> bool:
    shortcode = _as_str(obj.get("shortcode") or obj.get("code"))
    if shortcode:
        return any(
            k in obj
            for k in (
                *_POST_SIGNAL_KEYS,
                "taken_at",
                "taken_at_timestamp",
                "media_type",
                "is_video",
                "owner",
                "user",
                "pk",
                "id",
            )
        )
    media_id = _as_str(obj.get("pk") or obj.get("id"))
    return bool(media_id) and any(k in obj for k in _POST_SIGNAL_KEYS)


def _owner_matches(obj: dict[str, Any], target_username: str | None) -> bool:
    if target_username is None:
        return True
    target_low = target_username.strip().lower()

    owner_name = ""
    for key in ("owner", "user"):
        sub = obj.get(key)
        if isinstance(sub, dict) and sub.get("username"):
            owner_name = _as_str(sub["username"]).lower()
            break

    if not owner_name or owner_name == target_low:
        return True

    coauthors = obj.get("coauthor_producers")
    if isinstance(coauthors, list):
        for entry in coauthors:
            if isinstance(entry, dict):
                node = entry.get("node") if isinstance(entry.get("node"), dict) else entry
                name = _as_str(node.get("username")).lower()
            else:
                name = _as_str(entry).lower()
            if name == target_low:
                return True
    return False


def _extract_carousel_children(obj: dict[str, Any]) -> list[dict[str, Any]]:
    carousel = obj.get("carousel_media")
    if isinstance(carousel, list) and carousel:
        return [c for c in carousel if isinstance(c, dict)]

    sidecar = obj.get("edge_sidecar_to_children")
    if isinstance(sidecar, dict) and isinstance(sidecar.get("edges"), list):
        children: list[dict[str, Any]] = []
        for edge in sidecar["edges"]:
            if isinstance(edge, dict) and isinstance(edge.get("node"), dict):
                children.append(edge["node"])
        return children
    return []


def _build_post_from_dict(obj: dict[str, Any]) -> IgPost | None:
    shortcode = _as_str(obj.get("shortcode") or obj.get("code"))
    media_id = _as_str(obj.get("pk") or obj.get("id"))
    if not shortcode and not media_id:
        return None

    taken_at = _as_int(
        obj.get("taken_at")
        or obj.get("taken_at_timestamp")
        or obj.get("created_at"),
        0,
    )
    pinned_ids = obj.get("timeline_pinned_user_ids")
    is_pinned = bool(pinned_ids) or bool(obj.get("is_pinned"))

    children = _extract_carousel_children(obj)
    assets: list[IgMediaAsset] = []
    missing_video = False

    if children:
        for idx, child in enumerate(children, start=1):
            child_id = _as_str(child.get("pk") or child.get("id"))
            is_vid = child.get("media_type") == 2 or bool(child.get("is_video"))
            if is_vid:
                url = _pick_best_video_url(child)
                if not url:
                    missing_video = True
                    continue
                assets.append(
                    IgMediaAsset(
                        num=idx,
                        url=url,
                        ext=_infer_ext(url, is_video=True),
                        media_id=child_id,
                    )
                )
            else:
                url = _pick_best_image_url(child)
                if not url:
                    continue
                assets.append(
                    IgMediaAsset(
                        num=idx,
                        url=url,
                        ext=_infer_ext(url, is_video=False),
                        media_id=child_id,
                    )
                )
    elif obj.get("media_type") == 8:
        # Unexpanded carousel in v1/GraphQL feed payload; fetch detail page.
        pass
    else:
        is_vid = obj.get("media_type") == 2 or bool(obj.get("is_video"))
        if is_vid:
            url = _pick_best_video_url(obj)
            if url:
                assets.append(
                    IgMediaAsset(
                        num=1,
                        url=url,
                        ext=_infer_ext(url, is_video=True),
                        media_id=media_id,
                    )
                )
            else:
                missing_video = True
        else:
            url = _pick_best_image_url(obj)
            if url:
                assets.append(
                    IgMediaAsset(
                        num=1,
                        url=url,
                        ext=_infer_ext(url, is_video=False),
                        media_id=media_id,
                    )
                )

    expected_carousel = _as_int(obj.get("carousel_media_count"), 0)
    needs_detail = bool(shortcode) and (
        (expected_carousel > 0 and len(assets) < expected_carousel)
        or (obj.get("media_type") == 8 and not children)
        or missing_video
        or not assets
    )
    return IgPost(
        shortcode=shortcode,
        media_id=media_id,
        taken_at=taken_at,
        is_pinned=is_pinned,
        assets=tuple(assets),
        needs_detail=needs_detail,
    )


def _merge_posts(existing: IgPost, incoming: IgPost) -> IgPost:
    prefer_incoming = (
        (existing.needs_detail and not incoming.needs_detail)
        or (len(incoming.assets) > len(existing.assets))
    )
    assets = incoming.assets if prefer_incoming and incoming.assets else existing.assets
    if not assets:
        assets = incoming.assets
    needs_detail = (
        incoming.needs_detail
        if prefer_incoming
        else (existing.needs_detail and incoming.needs_detail)
    )
    return IgPost(
        shortcode=existing.shortcode or incoming.shortcode,
        media_id=existing.media_id or incoming.media_id,
        taken_at=existing.taken_at or incoming.taken_at,
        is_pinned=existing.is_pinned or incoming.is_pinned,
        assets=assets,
        needs_detail=needs_detail,
    )


def extract_posts_from_json(
    payload: Any,
    target_username: str | None = None,
) -> list[IgPost]:
    """Recursively extract deduplicated posts from Instagram GraphQL/REST JSON."""
    by_key: dict[str, IgPost] = {}

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return

        if _is_post_dict(node):
            if _owner_matches(node, target_username):
                post = _build_post_from_dict(node)
                if post is not None:
                    key = post.shortcode or post.media_id
                    if key in by_key:
                        by_key[key] = _merge_posts(by_key[key], post)
                    else:
                        by_key[key] = post
            return

        for value in node.values():
            if isinstance(value, (dict, list)):
                _walk(value)

    _walk(payload)
    return list(by_key.values())


def inspect_profile_payload(
    payload: Any,
    target_username: str,
) -> tuple[bool | None, bool]:
    """Inspect JSON payload for target user existence and auth/challenge signals."""
    target_low = target_username.strip().lower()
    user_exists: bool | None = None
    auth_problem = False

    def _walk(node: Any) -> None:
        nonlocal user_exists, auth_problem
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return

        if node.get("require_login") is True:
            auth_problem = True
        for key in _AUTH_TEXT_KEYS:
            val = node.get(key)
            if isinstance(val, str):
                low = val.lower()
                if any(marker in low for marker in _AUTH_MARKERS):
                    auth_problem = True

        data_obj = node.get("data")
        if isinstance(data_obj, dict) and "user" in data_obj:
            user_val = data_obj["user"]
            if user_val is None and user_exists is None:
                user_exists = False
            elif isinstance(user_val, dict):
                uname = _as_str(user_val.get("username")).lower()
                if uname == target_low:
                    user_exists = True

        user_obj = node.get("user")
        if isinstance(user_obj, dict):
            uname = _as_str(user_obj.get("username")).lower()
            if uname == target_low:
                user_exists = True

        for value in node.values():
            if isinstance(value, (dict, list)):
                _walk(value)

    _walk(payload)
    return (user_exists, auth_problem)


def _extract_typed_post_links(hrefs: Iterable[str] | str) -> list[tuple[str, str]]:
    items = [hrefs] if isinstance(hrefs, str) else hrefs
    seen: set[str] = set()
    results: list[tuple[str, str]] = []
    for raw in items:
        if not raw:
            continue
        for match in _POST_LINK_RE.finditer(raw):
            kind = match.group(1)
            shortcode = match.group(2)
            if shortcode and shortcode not in seen:
                seen.add(shortcode)
                results.append((kind, shortcode))
    return results


def extract_post_links_from_html_or_hrefs(hrefs: Iterable[str]) -> list[str]:
    """Extract unique Instagram post/reel shortcodes from hrefs or HTML snippets."""
    return [shortcode for _, shortcode in _extract_typed_post_links(hrefs)]


def load_archived_entries(archive_path: Path) -> set[str]:
    """Load all recorded archive entry keys from a gallery-dl SQLite archive."""
    if not archive_path.is_file():
        return set()
    conn = sqlite3.connect(archive_path, timeout=10.0)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive'"
        ).fetchone()
        if not has_table:
            return set()
        rows = conn.execute("SELECT entry FROM archive").fetchall()
        return {str(row[0]) for row in rows if row and row[0]}
    finally:
        conn.close()


def record_archived_entries(archive_path: Path, entries: Iterable[str]) -> int:
    """Idempotently insert archive keys into the gallery-dl SQLite archive."""
    items = [str(entry) for entry in entries if entry]
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(archive_path, timeout=10.0)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS archive (entry PRIMARY KEY) WITHOUT ROWID"
        )
        added = 0
        for item in items:
            cur = conn.execute("INSERT OR IGNORE INTO archive VALUES (?)", (item,))
            added += cur.rowcount
        conn.commit()
        return added
    finally:
        conn.close()


def post_archive_keys(post: IgPost) -> set[str]:
    """Build archive keys compatible with gallery-dl and core.identity."""
    keys: set[str] = set()
    if post.shortcode:
        keys.add(f"instagram{post.shortcode}")
        if post.assets:
            for asset in post.assets:
                keys.add(f"instagram{post.shortcode}_{asset.num}")
        else:
            keys.add(f"instagram{post.shortcode}_1")
    if post.media_id:
        keys.add(f"instagram{post.media_id}")
    for asset in post.assets:
        if asset.media_id:
            keys.add(f"instagram{asset.media_id}")
    return keys


def _asset_archive_keys(post: IgPost, asset: IgMediaAsset) -> set[str]:
    keys: set[str] = set()
    if post.shortcode:
        keys.add(f"instagram{post.shortcode}_{asset.num}")
    if asset.media_id:
        keys.add(f"instagram{asset.media_id}")
    return keys


def target_filename(post: IgPost, asset: IgMediaAsset) -> str:
    """Format ``{YYYYMMDD}_{shortcode|media_id}_{num}.{ext}`` in UTC."""
    dt: datetime
    if post.taken_at > 0:
        try:
            dt = datetime.fromtimestamp(post.taken_at, tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            dt = datetime.now(timezone.utc)
    else:
        dt = datetime.now(timezone.utc)
    ident = post.shortcode or post.media_id
    return f"{dt.strftime('%Y%m%d')}_{ident}_{asset.num}.{asset.ext}"


def _write_bytes_atomic(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.part.{os.getpid()}"
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _is_blocked_url(url: str | None) -> bool:
    current = url or ""
    return any(part in current for part in _BLOCKED_URL_PARTS)


async def _drain_tasks(pending: set[asyncio.Task[Any]]) -> None:
    if not pending:
        return
    snapshot = list(pending)
    await asyncio.gather(*snapshot, return_exceptions=True)


async def _read_ssr_payloads(page: Any) -> list[Any]:
    try:
        raw_blocks = await page.evaluate(
            """() => Array.from(
                document.querySelectorAll('script[type="application/json"]')
            ).map(el => el.textContent || '')"""
        )
    except Exception:
        return []
    payloads: list[Any] = []
    if not isinstance(raw_blocks, list):
        return payloads
    for text in raw_blocks:
        if not isinstance(text, str) or not text.strip():
            continue
        try:
            payloads.append(json.loads(text))
        except ValueError:
            continue
    return payloads


async def _read_og_fallback_assets(page: Any) -> tuple[IgMediaAsset, ...]:
    try:
        meta = await page.evaluate(
            """() => {
                const pick = (prop) => {
                    const el = document.querySelector(`meta[property="${prop}"]`);
                    return el ? (el.getAttribute('content') || '') : '';
                };
                return {
                    video: pick('og:video') || pick('og:video:secure_url'),
                    image: pick('og:image')
                };
            }"""
        )
    except Exception:
        return ()
    if not isinstance(meta, dict):
        return ()
    video_url = _as_str(meta.get("video"))
    if video_url:
        return (IgMediaAsset(num=1, url=video_url, ext=_infer_ext(video_url, is_video=True)),)
    image_url = _as_str(meta.get("image"))
    if image_url:
        return (IgMediaAsset(num=1, url=image_url, ext=_infer_ext(image_url, is_video=False)),)
    return ()


async def _read_dom_hrefs(page: Any) -> list[str]:
    try:
        hrefs = await page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href]'))
                .map(a => a.getAttribute('href') || '')"""
        )
    except Exception:
        return []
    return [h for h in hrefs if isinstance(h, str)] if isinstance(hrefs, list) else []


async def _read_body_text(page: Any) -> str:
    try:
        text = await page.evaluate(
            "() => (document.body && document.body.innerText) ? document.body.innerText : ''"
        )
        return text if isinstance(text, str) else ""
    except Exception:
        return ""


async def _read_scroll_height(page: Any) -> int:
    try:
        height = await page.evaluate(
            "() => document.body ? document.body.scrollHeight : 0"
        )
        return _as_int(height, 0)
    except Exception:
        return 0


def _merge_payload_posts(
    payloads: list[Any],
    post_map: dict[str, IgPost],
    order: list[str],
    target_username: str | None,
) -> None:
    for payload in payloads:
        for post in extract_posts_from_json(payload, target_username=target_username):
            key = post.shortcode or post.media_id
            if key in post_map:
                post_map[key] = _merge_posts(post_map[key], post)
            else:
                post_map[key] = post
                order.append(key)


def _should_abort_on_archived(
    post_map: dict[str, IgPost],
    order: list[str],
    archived: set[str],
    abort_after: int,
) -> bool:
    if abort_after <= 0:
        return False
    consec = 0
    for key in order:
        post = post_map[key]
        if post.is_pinned:
            continue
        if post_archive_keys(post) & archived:
            consec += 1
            if consec >= abort_after:
                return True
        else:
            consec = 0
    return False


async def _maybe_refresh_cookies(
    ctx: Any,
    cookies_path: Path,
    required_cookies: set[str],
) -> bool:
    updated = await ctx.cookies()
    present = {
        c.get("name")
        for c in updated
        if isinstance(c, dict) and c.get("name") and c.get("value")
    }
    if required_cookies - present:
        return False
    write_atomic(cookies_path, playwright_to_netscape(updated))
    return True


async def _fetch_post_detail(
    page: Any,
    post: IgPost,
    username: str,
    captured_payloads: list[Any],
    pending_tasks: set[asyncio.Task[Any]],
    state: dict[str, bool],
    timeout_ms: int,
    rng: random.Random,
) -> IgPost:
    if not post.shortcode:
        return post
    start_idx = len(captured_payloads)
    detail_url = f"https://www.instagram.com/p/{post.shortcode}/"
    await page.goto(detail_url, wait_until="domcontentloaded", timeout=timeout_ms)
    await asyncio.sleep(rng.uniform(1.5, 3.0))
    await _drain_tasks(pending_tasks)

    if _is_blocked_url(page.url):
        state["auth_failed"] = True
        return post
    if state["auth_failed"] or state["rate_limited"]:
        return post

    detail_payloads = list(captured_payloads[start_idx:])
    detail_payloads.extend(await _read_ssr_payloads(page))

    for payload in detail_payloads:
        _, auth_problem = inspect_profile_payload(payload, username)
        if auth_problem:
            state["auth_failed"] = True
            return post

    detail_map: dict[str, IgPost] = {}
    detail_order: list[str] = []
    _merge_payload_posts(detail_payloads, detail_map, detail_order, username)
    if post.shortcode not in detail_map:
        _merge_payload_posts(detail_payloads, detail_map, detail_order, None)

    resolved = detail_map.get(post.shortcode)
    if resolved is not None:
        merged = _merge_posts(post, resolved)
        if merged.assets:
            return merged
        post = merged

    og_assets = await _read_og_fallback_assets(page)
    if og_assets:
        return IgPost(
            shortcode=post.shortcode,
            media_id=post.media_id,
            taken_at=post.taken_at,
            is_pinned=post.is_pinned,
            assets=og_assets,
            needs_detail=False,
        )
    return post


async def _browse_and_download(
    username: str,
    user_dir: Path,
    archive_path: Path,
    cookies_path: Path,
    *,
    browser: str = "firefox",
    include: str = "posts,reels",
    date_min_ts: int | None = None,
    abort_after: int = 6,
    max_scrolls: int | None = None,
    required_cookies: set[str] | None = None,
    timeout_ms: int = 45000,
    rng: random.Random | None = None,
) -> HybridRunResult:
    """Async Playwright session that browses a profile and downloads new media."""
    if not cookies_path.is_file() or cookies_path.stat().st_size == 0:
        raise IgAuthError(f"Instagram cookies file missing or empty: {cookies_path}")
    initial_cookies = netscape_to_playwright(cookies_path)
    if not initial_cookies:
        raise IgAuthError(f"No valid cookies loaded from: {cookies_path}")

    rand = rng or random.Random()
    req_cookies = (
        set(required_cookies)
        if required_cookies is not None
        else set(_DEFAULT_REQUIRED_COOKIES)
    )
    archived = load_archived_entries(archive_path)
    downloaded_files = 0
    cookies_refreshed = False

    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError(
            f"Playwright is not available; install it and run: python -m playwright install {browser}"
        ) from exc

    async with async_playwright() as pw:
        browser_obj = await launch_browser(pw, browser, headless=True)
        try:
            ctx = await browser_obj.new_context()
            pending_tasks: set[asyncio.Task[Any]] = set()
            try:
                await ctx.add_cookies(initial_cookies)
                page = await ctx.new_page()

                captured_payloads: list[Any] = []
                state = {"auth_failed": False, "rate_limited": False}

                async def _capture_json(response: Any) -> None:
                    try:
                        data = await response.json()
                    except Exception:
                        return
                    captured_payloads.append(data)

                def _on_response(response: Any) -> None:
                    url = getattr(response, "url", "") or ""
                    status = getattr(response, "status", 0) or 0
                    is_api = "graphql" in url or "/api/v1/" in url
                    if status == 429:
                        state["rate_limited"] = True
                        return
                    if status in (401, 403) and (is_api or f"/{username}/" in url):
                        state["auth_failed"] = True
                        return
                    if status < 400 and is_api:
                        task = asyncio.create_task(_capture_json(response))
                        pending_tasks.add(task)
                        task.add_done_callback(pending_tasks.discard)

                page.on("response", _on_response)

                profile_url = f"https://www.instagram.com/{username}/"
                await page.goto(
                    profile_url, wait_until="domcontentloaded", timeout=timeout_ms
                )
                await asyncio.sleep(rand.uniform(2.0, 4.0))
                await _drain_tasks(pending_tasks)

                if _is_blocked_url(page.url):
                    raise IgAuthError(
                        f"Redirected to blocked Instagram URL: {page.url}"
                    )

                ssr_payloads = await _read_ssr_payloads(page)
                all_initial = list(captured_payloads) + ssr_payloads

                user_exists: bool | None = None
                for payload in all_initial:
                    exists, auth_problem = inspect_profile_payload(payload, username)
                    if auth_problem:
                        state["auth_failed"] = True
                    if exists is True:
                        user_exists = True
                    elif exists is False and user_exists is None:
                        user_exists = False

                if state["auth_failed"]:
                    raise IgAuthError("Instagram session requires login or challenge")
                if state["rate_limited"]:
                    raise IgRateLimitError("Instagram returned HTTP 429")

                body_text = await _read_body_text(page)
                if (
                    "Sorry, this page isn't available." in body_text
                    or user_exists is False
                ):
                    cookies_refreshed = await _maybe_refresh_cookies(
                        ctx, cookies_path, req_cookies
                    )
                    return HybridRunResult(
                        downloaded_files=0,
                        not_found=True,
                        rate_limited=False,
                        cookies_refreshed=cookies_refreshed,
                    )

                post_map: dict[str, IgPost] = {}
                post_order: list[str] = []
                processed_payload_count = len(captured_payloads)
                _merge_payload_posts(all_initial, post_map, post_order, username)

                include_parts = {
                    p.strip().lower() for p in include.split(",") if p.strip()
                }
                skip_reels = "reels" not in include_parts and "posts" in include_parts

                seen_dom_links: list[tuple[str, str]] = []
                seen_dom_codes: set[str] = set()

                def _record_dom_links(hrefs: list[str]) -> int:
                    added = 0
                    for kind, sc in _extract_typed_post_links(hrefs):
                        if skip_reels and kind == "reel":
                            continue
                        if sc not in seen_dom_codes:
                            seen_dom_codes.add(sc)
                            seen_dom_links.append((kind, sc))
                            added += 1
                    return added

                _record_dom_links(await _read_dom_hrefs(page))
                prev_height = await _read_scroll_height(page)
                no_growth_streak = 0

                scroll_cap = (
                    max_scrolls
                    if max_scrolls is not None
                    else (
                        _MAX_INCR_SCROLL_DEFAULT
                        if date_min_ts is not None
                        else _MAX_ABORT_SCROLL_DEFAULT
                    )
                )

                for _ in range(max(0, scroll_cap)):
                    if state["rate_limited"] or state["auth_failed"]:
                        break
                    if _should_abort_on_archived(
                        post_map, post_order, archived, abort_after
                    ):
                        break

                    await page.mouse.wheel(0, rand.randint(400, 900))
                    await asyncio.sleep(rand.uniform(2.0, 4.5))
                    await _drain_tasks(pending_tasks)

                    if _is_blocked_url(page.url):
                        state["auth_failed"] = True
                        break

                    new_payloads = captured_payloads[processed_payload_count:]
                    processed_payload_count = len(captured_payloads)
                    for payload in new_payloads:
                        _, auth_problem = inspect_profile_payload(payload, username)
                        if auth_problem:
                            state["auth_failed"] = True
                    _merge_payload_posts(new_payloads, post_map, post_order, username)

                    new_links = _record_dom_links(await _read_dom_hrefs(page))
                    cur_height = await _read_scroll_height(page)
                    if cur_height <= prev_height and new_links == 0:
                        no_growth_streak += 1
                    else:
                        no_growth_streak = 0
                    prev_height = cur_height
                    if no_growth_streak >= 2:
                        break

                if state["auth_failed"]:
                    raise IgAuthError("Instagram session requires login or challenge")
                if state["rate_limited"]:
                    raise IgRateLimitError("Instagram returned HTTP 429")

                for _, sc in seen_dom_links:
                    if sc not in post_map:
                        post_map[sc] = IgPost(
                            shortcode=sc,
                            media_id="",
                            taken_at=0,
                            is_pinned=False,
                            assets=(),
                            needs_detail=True,
                        )
                        post_order.append(sc)

                candidates = [
                    post_map[key]
                    for key in post_order
                    if not (post_archive_keys(post_map[key]) & archived)
                ]

                for post in candidates:
                    if state["auth_failed"] or state["rate_limited"]:
                        break
                    if (
                        date_min_ts is not None
                        and post.taken_at > 0
                        and post.taken_at < date_min_ts
                    ):
                        continue

                    if post.needs_detail or not post.assets:
                        post = await _fetch_post_detail(
                            page,
                            post,
                            username,
                            captured_payloads,
                            pending_tasks,
                            state,
                            timeout_ms,
                            rand,
                        )
                        if state["auth_failed"] or state["rate_limited"]:
                            break

                    if (
                        date_min_ts is not None
                        and post.taken_at > 0
                        and post.taken_at < date_min_ts
                    ):
                        continue
                    if not post.assets:
                        continue

                    all_assets_done = True
                    for idx, asset in enumerate(post.assets):
                        asset_keys = _asset_archive_keys(post, asset)
                        if asset_keys & archived:
                            continue

                        fname = target_filename(post, asset)
                        dest = user_dir / fname
                        if dest.exists() and dest.stat().st_size >= 100:
                            record_archived_entries(archive_path, asset_keys)
                            archived.update(asset_keys)
                            continue

                        resp = await ctx.request.get(
                            asset.url,
                            headers={"Referer": profile_url},
                            timeout=timeout_ms,
                        )
                        if resp.status == 429:
                            state["rate_limited"] = True
                            all_assets_done = False
                            break
                        if resp.status >= 400:
                            all_assets_done = False
                            continue

                        body = await resp.body()
                        if len(body) < 100:
                            all_assets_done = False
                            continue

                        _write_bytes_atomic(dest, body)
                        downloaded_files += 1
                        immediate_keys = set(asset_keys)
                        if len(post.assets) == 1:
                            immediate_keys.update(post_archive_keys(post))
                        record_archived_entries(archive_path, immediate_keys)
                        archived.update(immediate_keys)

                        if idx < len(post.assets) - 1:
                            await asyncio.sleep(rand.uniform(0.5, 1.5))

                    if all_assets_done:
                        full_keys = post_archive_keys(post)
                        record_archived_entries(archive_path, full_keys)
                        archived.update(full_keys)

                if state["auth_failed"]:
                    raise IgAuthError("Instagram session requires login or challenge")
                if state["rate_limited"]:
                    raise IgRateLimitError("Instagram returned HTTP 429")

                if not _is_blocked_url(page.url):
                    cookies_refreshed = await _maybe_refresh_cookies(
                        ctx, cookies_path, req_cookies
                    )

                return HybridRunResult(
                    downloaded_files=downloaded_files,
                    not_found=False,
                    rate_limited=False,
                    cookies_refreshed=cookies_refreshed,
                )
            finally:
                await _drain_tasks(pending_tasks)
                await ctx.close()
        finally:
            await browser_obj.close()


def download_user_hybrid(
    username: str,
    user_dir: Path,
    archive_path: Path,
    cookies_file: str | Path,
    *,
    browser: str = "firefox",
    include: str = "posts,reels",
    date_min_ts: int | None = None,
    abort_after: int = 6,
    max_scrolls: int | None = None,
    required_cookies: set[str] | None = None,
    timeout_ms: int = 45000,
    rng: random.Random | None = None,
) -> HybridRunResult:
    """Download unarchived Instagram posts and reels for a user via Playwright."""
    if not cookies_file:
        raise IgAuthError("Instagram cookies file path is empty")
    cookies_path = Path(cookies_file).expanduser()
    if not cookies_path.is_file() or cookies_path.stat().st_size == 0:
        raise IgAuthError(f"Instagram cookies file missing or empty: {cookies_path}")

    return asyncio.run(
        _browse_and_download(
            username,
            Path(user_dir),
            Path(archive_path),
            cookies_path,
            browser=browser,
            include=include,
            date_min_ts=date_min_ts,
            abort_after=abort_after,
            max_scrolls=max_scrolls,
            required_cookies=required_cookies,
            timeout_ms=timeout_ms,
            rng=rng,
        )
    )
