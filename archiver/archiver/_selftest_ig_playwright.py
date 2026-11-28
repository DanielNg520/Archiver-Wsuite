"""
Self-test for archiver.ig_playwright.

Covers import isolation without Playwright, JSON post extraction, profile
payload inspection, link/filename/archive helpers, and fake Playwright
integration scenarios (normal download + cookie write-back, detail fallback &
archived skip, login/challenge redirect, HTTP 429 rate limit, and unavailable
profile).

No real network, no real Playwright binary.

Run: PYTHONPATH=core:archiver PYTHONUTF8=1 .venv-test/bin/python3 -m archiver._selftest_ig_playwright
"""

from __future__ import annotations

import asyncio
import builtins
from contextlib import contextmanager
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import random
import sqlite3
import sys
import tempfile
import types
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core"))

from archiver import ig_playwright  # noqa: E402
from archiver.ig_playwright import (  # noqa: E402
    HybridRunResult,
    IgAuthError,
    IgMediaAsset,
    IgPost,
    IgRateLimitError,
    download_user_hybrid,
    extract_post_links_from_html_or_hrefs,
    extract_posts_from_json,
    inspect_profile_payload,
    load_archived_entries,
    post_archive_keys,
    record_archived_entries,
    target_filename,
)
from core.browser_cookies import netscape_to_playwright  # noqa: E402

passed = 0


def check(cond: bool, msg: str) -> None:
    global passed
    passed += 1
    assert cond, f"FAIL: {msg}"
    print(f"✓ {msg}")


def _write_netscape_cookies(path: Path, cookies: list[tuple[str, str]]) -> str:
    lines = ["# Netscape HTTP Cookie File"]
    for name, value in cookies:
        lines.append(
            f".instagram.com\tTRUE\t/\tTRUE\t1893456000\t{name}\t{value}"
        )
    text = "\n".join(lines) + "\n"
    path.write_text(text, encoding="utf-8")
    return text


@contextmanager
def block_playwright_imports():
    orig_import = builtins.__import__
    saved_pw = {
        name: mod
        for name, mod in list(sys.modules.items())
        if name == "playwright" or name.startswith("playwright.")
    }
    for name in saved_pw:
        sys.modules.pop(name, None)

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "playwright" or name.startswith("playwright."):
            raise ImportError(f"Blocked import: {name}")
        return orig_import(name, globals, locals, fromlist, level)

    builtins.__import__ = guarded_import
    try:
        yield
    finally:
        builtins.__import__ = orig_import
        for name in list(sys.modules):
            if name == "playwright" or name.startswith("playwright."):
                sys.modules.pop(name, None)
        sys.modules.update(saved_pw)


@contextmanager
def patched_playwright(fake_pw: Any, fake_launch: Any):
    saved_mods = {
        name: sys.modules.get(name)
        for name in ("playwright", "playwright.async_api")
    }
    orig_launch = ig_playwright.launch_browser
    orig_sleep = asyncio.sleep

    pw_pkg = types.ModuleType("playwright")
    async_api_mod = types.ModuleType("playwright.async_api")

    class _AsyncPlaywrightCtx:
        async def __aenter__(self) -> Any:
            return fake_pw

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

    def async_playwright() -> _AsyncPlaywrightCtx:
        return _AsyncPlaywrightCtx()

    async_api_mod.async_playwright = async_playwright
    pw_pkg.async_api = async_api_mod
    sys.modules["playwright"] = pw_pkg
    sys.modules["playwright.async_api"] = async_api_mod
    ig_playwright.launch_browser = fake_launch

    async def fast_sleep(_delay: float) -> None:
        await orig_sleep(0)

    asyncio.sleep = fast_sleep
    try:
        yield
    finally:
        asyncio.sleep = orig_sleep
        ig_playwright.launch_browser = orig_launch
        for name, orig in saved_mods.items():
            if orig is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = orig


class FakeApiResponse:
    def __init__(self, status: int, data: bytes) -> None:
        self.status = status
        self._data = data

    async def body(self) -> bytes:
        return self._data


class FakePageResponse:
    def __init__(self, url: str, status: int, payload: Any = None) -> None:
        self.url = url
        self.status = status
        self._payload = payload

    async def json(self) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeRequestContext:
    def __init__(self, routes: dict[str, FakeApiResponse]) -> None:
        self._routes = routes
        self.urls: list[str] = []

    async def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: int | None = None,
    ) -> FakeApiResponse:
        self.urls.append(url)
        return self._routes.get(url, FakeApiResponse(404, b""))


class FakeMouse:
    def __init__(self) -> None:
        self.wheels: list[tuple[int, int]] = []

    async def wheel(self, dx: int, dy: int) -> None:
        self.wheels.append((dx, dy))


class FakePage:
    def __init__(self, route_handlers: dict[str, dict[str, Any]]) -> None:
        self._route_handlers = route_handlers
        self.url = ""
        self.mouse = FakeMouse()
        self._handlers: dict[str, list[Any]] = {}
        self._ssr_payloads: list[Any] = []
        self._dom_hrefs: list[str] = []
        self._body_text = ""
        self._scroll_height = 1000
        self._og_meta: dict[str, str] = {"video": "", "image": ""}
        self.goto_urls: list[str] = []

    def on(self, event: str, cb: Any) -> None:
        self._handlers.setdefault(event, []).append(cb)

    def emit(self, event: str, *args: Any) -> None:
        for cb in list(self._handlers.get(event, ())):
            cb(*args)

    async def goto(
        self,
        url: str,
        *,
        wait_until: str | None = None,
        timeout: int | None = None,
    ) -> None:
        self.goto_urls.append(url)
        spec = self._route_handlers.get(url, {})
        self.url = spec.get("final_url", url)
        self._ssr_payloads = list(spec.get("ssr_payloads", ()))
        self._dom_hrefs = list(spec.get("dom_hrefs", ()))
        self._body_text = spec.get("body_text", "")
        self._scroll_height = spec.get("scroll_height", 1000)
        self._og_meta = dict(spec.get("og_meta", {"video": "", "image": ""}))
        for resp in spec.get("responses", ()):
            self.emit("response", resp)

    async def evaluate(self, script: str) -> Any:
        if 'script[type="application/json"]' in script:
            return [json.dumps(item) for item in self._ssr_payloads]
        if "og:video" in script:
            return dict(self._og_meta)
        if "a[href]" in script:
            return list(self._dom_hrefs)
        if "innerText" in script:
            return self._body_text
        if "scrollHeight" in script:
            return self._scroll_height
        return None


class FakeContext:
    def __init__(
        self,
        page: FakePage,
        request_routes: dict[str, FakeApiResponse],
        updated_cookies: list[dict[str, Any]],
    ) -> None:
        self._page = page
        self.request = FakeRequestContext(request_routes)
        self._updated_cookies = updated_cookies
        self.added_cookies: list[dict[str, Any]] = []
        self.closed = False

    async def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
        self.added_cookies.extend(cookies)

    async def new_page(self) -> FakePage:
        return self._page

    async def cookies(self) -> list[dict[str, Any]]:
        return list(self._updated_cookies)

    async def close(self) -> None:
        self.closed = True


class FakeBrowser:
    def __init__(self, ctx: FakeContext) -> None:
        self._ctx = ctx
        self.closed = False

    async def new_context(self) -> FakeContext:
        return self._ctx

    async def close(self) -> None:
        self.closed = True


def test_import_isolation() -> None:
    print("\n── import isolation ──")
    orig_mod = sys.modules.pop("archiver.ig_playwright", None)
    try:
        with block_playwright_imports():
            fresh_mod = importlib.import_module("archiver.ig_playwright")
            check(
                hasattr(fresh_mod, "download_user_hybrid")
                and hasattr(fresh_mod, "extract_posts_from_json"),
                "archiver.ig_playwright imports without playwright installed",
            )
            check(
                "playwright" not in sys.modules
                and "playwright.async_api" not in sys.modules,
                "playwright is not imported at module load time",
            )
    finally:
        if orig_mod is not None:
            sys.modules["archiver.ig_playwright"] = orig_mod


def test_extract_posts_from_json() -> None:
    print("\n── extract_posts_from_json ──")
    timeline_payload = {
        "data": {
            "xdt_api__v1__feed__user_timeline_graphql_connection": {
                "edges": [
                    {
                        "node": {
                            "shortcode": "PIN_IMG",
                            "pk": "101",
                            "taken_at": 1700000000,
                            "timeline_pinned_user_ids": ["999"],
                            "media_type": 1,
                            "owner": {"username": "Alice"},
                            "image_versions2": {
                                "candidates": [
                                    {"url": "https://cdn.ig/small.jpg", "width": 640, "height": 640},
                                    {"url": "https://cdn.ig/large.jpg", "width": 1080, "height": 1350},
                                ]
                            },
                        }
                    },
                    {
                        "node": {
                            "code": "VID_1",
                            "pk": "102",
                            "taken_at": 1700000500,
                            "media_type": 2,
                            "user": {"username": "alice"},
                            "video_versions": [
                                {"url": "https://cdn.ig/v_low.mp4", "width": 480, "height": 854},
                                {"url": "https://cdn.ig/v_hd.mp4", "width": 1080, "height": 1920},
                            ],
                        }
                    },
                ]
            }
        }
    }
    posts = extract_posts_from_json(timeline_payload, target_username="alice")
    check(len(posts) == 2, "extracts both timeline posts")
    pin_post, vid_post = posts[0], posts[1]
    check(
        pin_post.shortcode == "PIN_IMG"
        and pin_post.is_pinned is True
        and pin_post.needs_detail is False
        and len(pin_post.assets) == 1
        and pin_post.assets[0].url == "https://cdn.ig/large.jpg"
        and pin_post.assets[0].ext == "jpg",
        "pinned photo picks highest-res image candidate",
    )
    check(
        vid_post.shortcode == "VID_1"
        and vid_post.is_pinned is False
        and vid_post.needs_detail is False
        and len(vid_post.assets) == 1
        and vid_post.assets[0].url == "https://cdn.ig/v_hd.mp4"
        and vid_post.assets[0].ext == "mp4",
        "unpinned video picks highest-res video_versions",
    )

    carousel_v1 = {
        "items": [
            {
                "code": "CAR_V1",
                "pk": "201",
                "taken_at": 1700001000,
                "media_type": 8,
                "carousel_media_count": 2,
                "user": {"username": "alice"},
                "carousel_media": [
                    {
                        "pk": "201_1",
                        "media_type": 1,
                        "image_versions2": {
                            "candidates": [
                                {"url": "https://cdn.ig/c1.jpeg", "width": 1080, "height": 1080}
                            ]
                        },
                    },
                    {
                        "pk": "201_2",
                        "media_type": 2,
                        "video_versions": [
                            {"url": "https://cdn.ig/c2.mp4", "width": 720, "height": 1280}
                        ],
                    },
                ],
            }
        ]
    }
    car1_posts = extract_posts_from_json(carousel_v1, target_username="alice")
    check(
        len(car1_posts) == 1
        and [a.num for a in car1_posts[0].assets] == [1, 2]
        and [a.ext for a in car1_posts[0].assets] == ["jpg", "mp4"]
        and car1_posts[0].needs_detail is False,
        "carousel_media produces multi-asset IgPost (num=1..2)",
    )

    sidecar_gql = {
        "shortcode": "CAR_GQL",
        "id": "301",
        "taken_at_timestamp": 1700002000,
        "owner": {"username": "alice"},
        "edge_sidecar_to_children": {
            "edges": [
                {
                    "node": {
                        "id": "301_1",
                        "is_video": False,
                        "display_resources": [
                            {"src": "https://cdn.ig/s1_sm.jpg", "config_width": 640, "config_height": 640},
                            {"src": "https://cdn.ig/s1_lg.jpg", "config_width": 1080, "config_height": 1080},
                        ],
                    }
                },
                {
                    "node": {
                        "id": "301_2",
                        "is_video": True,
                        "video_url": "https://cdn.ig/s2.mp4",
                    }
                },
                {
                    "node": {
                        "id": "301_3",
                        "is_video": False,
                        "display_url": "https://cdn.ig/s3.webp",
                    }
                },
            ]
        },
    }
    car2_posts = extract_posts_from_json(sidecar_gql, target_username="alice")
    check(
        len(car2_posts) == 1
        and [a.num for a in car2_posts[0].assets] == [1, 2, 3]
        and car2_posts[0].assets[0].url == "https://cdn.ig/s1_lg.jpg"
        and car2_posts[0].assets[1].ext == "mp4"
        and car2_posts[0].assets[2].ext == "webp"
        and car2_posts[0].needs_detail is False,
        "edge_sidecar_to_children produces multi-asset IgPost (num=1..3)",
    )

    needs_detail_payload = [
        {
            "code": "UNEXP_CAR",
            "pk": "401",
            "media_type": 8,
            "carousel_media_count": 3,
            "user": {"username": "alice"},
        },
        {
            "code": "MISS_VID",
            "pk": "402",
            "media_type": 2,
            "user": {"username": "alice"},
            "image_versions2": {
                "candidates": [{"url": "https://cdn.ig/thumb.jpg", "width": 640, "height": 640}]
            },
        },
    ]
    nd_posts = extract_posts_from_json(needs_detail_payload, target_username="alice")
    check(
        len(nd_posts) == 2 and all(p.needs_detail is True for p in nd_posts),
        "unexpanded carousel and missing video set needs_detail=True",
    )

    owner_filter_payload = [
        {
            "shortcode": "OTHER_ONLY",
            "pk": "501",
            "owner": {"username": "someone_else"},
            "display_url": "https://cdn.ig/other.jpg",
        },
        {
            "shortcode": "COAUTHOR_OK",
            "pk": "502",
            "owner": {"username": "someone_else"},
            "coauthor_producers": [{"username": "Alice"}],
            "display_url": "https://cdn.ig/coauthor.jpg",
        },
    ]
    filtered = extract_posts_from_json(owner_filter_payload, target_username="alice")
    check(
        [p.shortcode for p in filtered] == ["COAUTHOR_OK"],
        "filters out mismatched owner unless listed in coauthor_producers",
    )


def test_inspect_profile_payload() -> None:
    print("\n── inspect_profile_payload ──")
    check(
        inspect_profile_payload({"message": "login_required"}, "alice") == (None, True),
        "login_required sets auth_problem=True",
    )
    check(
        inspect_profile_payload({"error_type": "challenge_required"}, "alice") == (None, True),
        "challenge_required sets auth_problem=True",
    )
    check(
        inspect_profile_payload({"require_login": True}, "alice") == (None, True),
        "require_login=True sets auth_problem=True",
    )
    check(
        inspect_profile_payload({"data": {"user": None}}, "alice") == (False, False),
        "data.user is None sets user_exists=False",
    )
    check(
        inspect_profile_payload({"data": {"user": {"username": "Alice"}}}, "alice")
        == (True, False),
        "matching user.username sets user_exists=True, auth_problem=False",
    )


def test_links_filenames_and_sqlite_archive() -> None:
    print("\n── links, filenames, and SQLite archive ──")
    links = extract_post_links_from_html_or_hrefs(
        [
            "/p/ABC123/",
            "https://www.instagram.com/alice/p/ABC123/?img_index=1",
            "/reel/XYZ_9/",
            '<a href="/alice/reel/REEL_2/">watch</a>',
            "/reel/XYZ_9/",
            "/alice/followers/",
        ]
    )
    check(
        links == ["ABC123", "XYZ_9", "REEL_2"],
        "extract_post_links_from_html_or_hrefs extracts unique /p/ and /reel/ codes",
    )

    ts = int(datetime(2024, 3, 15, 18, 0, 0, tzinfo=timezone.utc).timestamp())
    post_sc = IgPost(
        shortcode="SC_ONE",
        media_id="9001",
        taken_at=ts,
        is_pinned=False,
        assets=(IgMediaAsset(num=1, url="https://cdn.ig/a.jpg", ext="jpg", media_id="9001_1"),),
    )
    post_mid = IgPost(
        shortcode="",
        media_id="9002",
        taken_at=ts,
        is_pinned=False,
        assets=(IgMediaAsset(num=2, url="https://cdn.ig/b.mp4", ext="mp4"),),
    )
    check(
        target_filename(post_sc, post_sc.assets[0]) == "20240315_SC_ONE_1.jpg",
        "target_filename formats YYYYMMDD_shortcode_num.ext",
    )
    check(
        target_filename(post_mid, post_mid.assets[0]) == "20240315_9002_2.mp4",
        "target_filename falls back to media_id when shortcode is empty",
    )
    check(
        post_archive_keys(post_sc)
        == {"instagramSC_ONE", "instagramSC_ONE_1", "instagram9001", "instagram9001_1"},
        "post_archive_keys builds expected gallery-dl/identity keys",
    )

    with tempfile.TemporaryDirectory() as tmp:
        archive_db = Path(tmp) / "archive.sqlite"
        check(
            load_archived_entries(archive_db) == set(),
            "missing SQLite archive returns empty set",
        )
        added1 = record_archived_entries(
            archive_db, ["instagramSC_ONE", "instagramSC_ONE_1", "instagramSC_ONE"]
        )
        check(added1 == 2, "record_archived_entries inserts unique keys")
        added2 = record_archived_entries(
            archive_db, ["instagramSC_ONE_1", "instagramSC_TWO"]
        )
        check(added2 == 1, "record_archived_entries is idempotent (INSERT OR IGNORE)")
        check(
            load_archived_entries(archive_db)
            == {"instagramSC_ONE", "instagramSC_ONE_1", "instagramSC_TWO"},
            "load_archived_entries returns persisted keys",
        )


def test_integration_normal_download_and_cookie_writeback() -> None:
    print("\n── integration: normal download + cookie write-back ──")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        user_dir = root / "alice"
        archive_db = root / "archive.sqlite"
        cookies_file = root / "instagram.txt"
        _write_netscape_cookies(
            cookies_file,
            [("sessionid", "sess1"), ("csrftoken", "csrf_old"), ("ds_user_id", "42")],
        )

        ts1 = int(datetime(2024, 5, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        ts2 = int(datetime(2024, 5, 2, 12, 0, 0, tzinfo=timezone.utc).timestamp())
        api_payload = {
            "data": {
                "xdt_api__v1__feed__user_timeline_graphql_connection": {
                    "edges": [
                        {
                            "node": {
                                "shortcode": "SC_PHOTO",
                                "pk": "701",
                                "taken_at": ts1,
                                "media_type": 1,
                                "owner": {"username": "alice"},
                                "image_versions2": {
                                    "candidates": [
                                        {"url": "https://cdn.ig/photo1.jpg", "width": 1080, "height": 1080}
                                    ]
                                },
                            }
                        }
                    ]
                }
            }
        }
        ssr_payload = {
            "data": {"user": {"username": "alice"}},
            "posts": [
                {
                    "shortcode": "SC_CAR",
                    "pk": "702",
                    "taken_at": ts2,
                    "media_type": 8,
                    "carousel_media_count": 2,
                    "owner": {"username": "alice"},
                    "carousel_media": [
                        {
                            "pk": "702_1",
                            "media_type": 1,
                            "image_versions2": {
                                "candidates": [
                                    {"url": "https://cdn.ig/car1.jpg", "width": 1080, "height": 1080}
                                ]
                            },
                        },
                        {
                            "pk": "702_2",
                            "media_type": 2,
                            "video_versions": [
                                {"url": "https://cdn.ig/car2.mp4", "width": 1080, "height": 1920}
                            ],
                        },
                    ],
                }
            ],
        }

        b_photo = b"JPEGDATA" * 20
        b_car1 = b"CARIMG1_" * 20
        b_car2 = b"CARVID2_" * 20

        page = FakePage(
            {
                "https://www.instagram.com/alice/": {
                    "responses": [
                        FakePageResponse(
                            "https://www.instagram.com/graphql/query",
                            200,
                            api_payload,
                        )
                    ],
                    "ssr_payloads": [ssr_payload],
                }
            }
        )
        updated_cookies = [
            {"name": "sessionid", "value": "sess1", "domain": ".instagram.com", "path": "/", "secure": True, "httpOnly": True, "expires": 1893456000},
            {"name": "csrftoken", "value": "csrf_new", "domain": ".instagram.com", "path": "/", "secure": True, "httpOnly": False, "expires": 1893456000},
            {"name": "ds_user_id", "value": "42", "domain": ".instagram.com", "path": "/", "secure": True, "httpOnly": False, "expires": 1893456000},
        ]
        ctx = FakeContext(
            page,
            {
                "https://cdn.ig/photo1.jpg": FakeApiResponse(200, b_photo),
                "https://cdn.ig/car1.jpg": FakeApiResponse(200, b_car1),
                "https://cdn.ig/car2.mp4": FakeApiResponse(200, b_car2),
            },
            updated_cookies,
        )
        fake_browser = FakeBrowser(ctx)

        async def fake_launch(pw: Any, browser: str = "firefox", *, headless: bool = True) -> FakeBrowser:
            return fake_browser

        with patched_playwright(object(), fake_launch):
            res = download_user_hybrid(
                "alice",
                user_dir,
                archive_db,
                cookies_file,
                rng=random.Random(1),
            )

        check(
            res == HybridRunResult(downloaded_files=3, not_found=False, rate_limited=False, cookies_refreshed=True),
            "normal download returns expected HybridRunResult",
        )
        check(
            (user_dir / "20240501_SC_PHOTO_1.jpg").read_bytes() == b_photo
            and (user_dir / "20240502_SC_CAR_1.jpg").read_bytes() == b_car1
            and (user_dir / "20240502_SC_CAR_2.mp4").read_bytes() == b_car2,
            "saves photo and carousel assets with exact YYYYMMDD_shortcode_num.ext filenames",
        )
        archived = load_archived_entries(archive_db)
        check(
            {"instagramSC_PHOTO", "instagramSC_PHOTO_1", "instagramSC_CAR", "instagramSC_CAR_1", "instagramSC_CAR_2"}
            <= archived,
            "SQLite archive records downloaded post and asset keys",
        )
        parsed_cookies = {c["name"]: c["value"] for c in netscape_to_playwright(cookies_file)}
        check(
            parsed_cookies.get("csrftoken") == "csrf_new",
            "atomically writes refreshed cookies back to cookies_file",
        )
        check(ctx.closed and fake_browser.closed, "context and browser closed cleanly")


def test_integration_detail_fallback_and_archived_skip() -> None:
    print("\n── integration: detail fallback & archived skip ──")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        user_dir = root / "alice"
        archive_db = root / "archive.sqlite"
        cookies_file = root / "instagram.txt"
        _write_netscape_cookies(
            cookies_file,
            [("sessionid", "sess1"), ("csrftoken", "csrf1"), ("ds_user_id", "42")],
        )
        record_archived_entries(archive_db, ["instagramSC_DONE", "instagramSC_DONE_1"])

        ts = int(datetime(2024, 6, 10, 8, 0, 0, tzinfo=timezone.utc).timestamp())
        profile_ssr = {
            "data": {"user": {"username": "alice"}},
            "feed": [
                {
                    "shortcode": "SC_DONE",
                    "pk": "801",
                    "taken_at": ts,
                    "media_type": 1,
                    "owner": {"username": "alice"},
                    "image_versions2": {
                        "candidates": [{"url": "https://cdn.ig/done.jpg", "width": 1080, "height": 1080}]
                    },
                },
                {
                    "shortcode": "SC_DETAIL",
                    "pk": "802",
                    "taken_at": ts,
                    "media_type": 8,
                    "carousel_media_count": 1,
                    "owner": {"username": "alice"},
                },
            ],
        }
        detail_ssr = {
            "items": [
                {
                    "shortcode": "SC_DETAIL",
                    "pk": "802",
                    "taken_at": ts,
                    "media_type": 8,
                    "carousel_media_count": 1,
                    "owner": {"username": "alice"},
                    "carousel_media": [
                        {
                            "pk": "802_1",
                            "media_type": 1,
                            "image_versions2": {
                                "candidates": [
                                    {"url": "https://cdn.ig/detail1.jpg", "width": 1080, "height": 1080}
                                ]
                            },
                        }
                    ],
                }
            ]
        }

        b_detail = b"DETAILIMG" * 20
        page = FakePage(
            {
                "https://www.instagram.com/alice/": {"ssr_payloads": [profile_ssr]},
                "https://www.instagram.com/p/SC_DETAIL/": {"ssr_payloads": [detail_ssr]},
            }
        )
        ctx = FakeContext(
            page,
            {"https://cdn.ig/detail1.jpg": FakeApiResponse(200, b_detail)},
            [{"name": "sessionid", "value": "sess1", "domain": ".instagram.com", "path": "/"}, {"name": "csrftoken", "value": "csrf1", "domain": ".instagram.com", "path": "/"}, {"name": "ds_user_id", "value": "42", "domain": ".instagram.com", "path": "/"}],
        )
        fake_browser = FakeBrowser(ctx)

        async def fake_launch(pw: Any, browser: str = "firefox", *, headless: bool = True) -> FakeBrowser:
            return fake_browser

        with patched_playwright(object(), fake_launch):
            res = download_user_hybrid(
                "alice",
                user_dir,
                archive_db,
                cookies_file,
                rng=random.Random(2),
            )

        check(
            page.goto_urls
            == ["https://www.instagram.com/alice/", "https://www.instagram.com/p/SC_DETAIL/"],
            "navigates to /p/<shortcode>/ for needs_detail post",
        )
        check(
            ctx.request.urls == ["https://cdn.ig/detail1.jpg"],
            "fetches detail asset only and skips archived post (0 requests for SC_DONE)",
        )
        check(
            res.downloaded_files == 1
            and (user_dir / "20240610_SC_DETAIL_1.jpg").read_bytes() == b_detail
            and "instagramSC_DETAIL_1" in load_archived_entries(archive_db),
            "saves and archives detail-fetched post",
        )


def test_integration_auth_redirect_preserves_cookies() -> None:
    print("\n── integration: login/challenge redirect -> IgAuthError ──")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        user_dir = root / "alice"
        archive_db = root / "archive.sqlite"
        cookies_file = root / "instagram.txt"
        orig_cookies_text = _write_netscape_cookies(
            cookies_file,
            [("sessionid", "sess1"), ("csrftoken", "csrf_orig"), ("ds_user_id", "42")],
        )

        for redirect_url in (
            "https://www.instagram.com/accounts/login/?next=/alice/",
            "https://www.instagram.com/challenge/123/",
        ):
            page = FakePage(
                {
                    "https://www.instagram.com/alice/": {
                        "final_url": redirect_url,
                    }
                }
            )
            ctx = FakeContext(
                page,
                {},
                [{"name": "sessionid", "value": "mutated", "domain": ".instagram.com", "path": "/"}],
            )
            fake_browser = FakeBrowser(ctx)

            async def fake_launch(pw: Any, browser: str = "firefox", *, headless: bool = True) -> FakeBrowser:
                return fake_browser

            raised = False
            with patched_playwright(object(), fake_launch):
                try:
                    download_user_hybrid("alice", user_dir, archive_db, cookies_file)
                except IgAuthError:
                    raised = True

            check(raised, f"redirect to {redirect_url} raises IgAuthError")
            check(
                cookies_file.read_text(encoding="utf-8") == orig_cookies_text,
                f"cookies file preserved unchanged on {redirect_url}",
            )


def test_integration_rate_limit_429() -> None:
    print("\n── integration: HTTP 429 -> IgRateLimitError ──")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        user_dir = root / "alice"
        archive_db = root / "archive.sqlite"
        cookies_file = root / "instagram.txt"
        _write_netscape_cookies(
            cookies_file,
            [("sessionid", "sess1"), ("csrftoken", "csrf1"), ("ds_user_id", "42")],
        )

        page = FakePage(
            {
                "https://www.instagram.com/alice/": {
                    "responses": [
                        FakePageResponse(
                            "https://www.instagram.com/graphql/query",
                            429,
                            {},
                        )
                    ],
                }
            }
        )
        ctx = FakeContext(page, {}, [])
        fake_browser = FakeBrowser(ctx)

        async def fake_launch(pw: Any, browser: str = "firefox", *, headless: bool = True) -> FakeBrowser:
            return fake_browser

        raised = False
        with patched_playwright(object(), fake_launch):
            try:
                download_user_hybrid("alice", user_dir, archive_db, cookies_file)
            except IgRateLimitError:
                raised = True

        check(raised, "HTTP 429 response raises IgRateLimitError")


def test_integration_profile_unavailable() -> None:
    print("\n── integration: profile unavailable -> not_found=True ──")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        archive_db = root / "archive.sqlite"
        cookies_file = root / "instagram.txt"
        _write_netscape_cookies(
            cookies_file,
            [("sessionid", "sess1"), ("csrftoken", "csrf1"), ("ds_user_id", "42")],
        )
        valid_cookies = [
            {"name": "sessionid", "value": "sess1", "domain": ".instagram.com", "path": "/"},
            {"name": "csrftoken", "value": "csrf1", "domain": ".instagram.com", "path": "/"},
            {"name": "ds_user_id", "value": "42", "domain": ".instagram.com", "path": "/"},
        ]

        cases = (
            (
                "body text notice",
                {
                    "body_text": "Sorry, this page isn't available.\nThe link you followed may be broken.",
                    "ssr_payloads": [],
                },
            ),
            (
                "data.user is None",
                {
                    "body_text": "Instagram",
                    "ssr_payloads": [{"data": {"user": None}}],
                },
            ),
        )
        for idx, (label, spec) in enumerate(cases, start=1):
            page = FakePage({"https://www.instagram.com/missing_user/": spec})
            ctx = FakeContext(page, {}, valid_cookies)
            fake_browser = FakeBrowser(ctx)

            async def fake_launch(pw: Any, browser: str = "firefox", *, headless: bool = True) -> FakeBrowser:
                return fake_browser

            with patched_playwright(object(), fake_launch):
                res = download_user_hybrid(
                    "missing_user",
                    root / f"u{idx}",
                    archive_db,
                    cookies_file,
                )

            check(
                res.downloaded_files == 0 and res.not_found is True,
                f"{label} returns HybridRunResult(downloaded_files=0, not_found=True)",
            )


def test_cookies_file_health_http_only() -> None:
    print("\n── cookies file health (#HttpOnly_) ──")
    from archiver.platforms import _cookies_file_health

    required = {"sessionid", "csrftoken", "ds_user_id"}
    padding = "# " + ("padding_" * 15)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        valid_file = root / "valid_httponly.txt"
        valid_file.write_text(
            "\n".join(
                [
                    "# Netscape HTTP Cookie File",
                    padding,
                    "#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t1999999999\tsessionid\tVAL",
                    ".instagram.com\tTRUE\t/\tTRUE\t1999999999\tcsrftoken\tCSRF_VAL",
                    ".instagram.com\tTRUE\t/\tTRUE\t1999999999\tds_user_id\t42",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        ok_res = _cookies_file_health(str(valid_file), required)
        check(
            ok_res.healthy is True,
            "_cookies_file_health accepts #HttpOnly_ sessionid cookie line",
        )

        comment_file = root / "comment_only.txt"
        comment_file.write_text(
            "\n".join(
                [
                    "# Netscape HTTP Cookie File",
                    padding,
                    "# .instagram.com\tTRUE\t/\tTRUE\t1999999999\tsessionid\tVAL",
                    ".instagram.com\tTRUE\t/\tTRUE\t1999999999\tcsrftoken\tCSRF_VAL",
                    ".instagram.com\tTRUE\t/\tTRUE\t1999999999\tds_user_id\t42",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        bad_res = _cookies_file_health(str(comment_file), required)
        check(
            bad_res.healthy is False and "sessionid" in bad_res.reason,
            "_cookies_file_health rejects sessionid inside regular # comment line",
        )


def main() -> int:
    test_import_isolation()
    test_extract_posts_from_json()
    test_inspect_profile_payload()
    test_links_filenames_and_sqlite_archive()
    test_integration_normal_download_and_cookie_writeback()
    test_integration_detail_fallback_and_archived_skip()
    test_integration_auth_redirect_preserves_cookies()
    test_integration_rate_limit_429()
    test_integration_profile_unavailable()
    test_cookies_file_health_http_only()
    print(f"\nALL PASS ({passed} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
