"""
Self-test for core.browser_cookies.

Covers import isolation without Playwright, Netscape/Playwright cookie
round-tripping, atomic writes with rollback on os.replace failure,
browser launch mapping and self-heal install, and simulate_human_browsing
guards and write-back with a fake playwright.async_api module.

No real network, no real Playwright binary.

Run: PYTHONPATH=core .venv-test/bin/python3 -m core._selftest_browser_cookies
"""

from __future__ import annotations

import asyncio
import builtins
import importlib
import sys
import tempfile
import types
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import core  # noqa: E402
from core import browser_cookies  # noqa: E402

_checks = 0


def check(cond: bool, label: str) -> None:
    global _checks
    _checks += 1
    if not cond:
        print(f"✗ FAIL: {label}")
        raise SystemExit(1)
    print(f"✓ {label}")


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
def noop_sleep():
    orig_sleep = asyncio.sleep

    async def fast_sleep(_delay: float) -> None:
        return None

    asyncio.sleep = fast_sleep
    try:
        yield
    finally:
        asyncio.sleep = orig_sleep


@contextmanager
def fake_playwright_module(pw_obj):
    saved = {
        name: sys.modules.get(name)
        for name in ("playwright", "playwright.async_api")
    }
    pw_pkg = types.ModuleType("playwright")
    async_api_mod = types.ModuleType("playwright.async_api")

    class _AsyncPlaywrightCtx:
        async def __aenter__(self):
            return pw_obj

        async def __aexit__(self, exc_type, exc, tb):
            return False

    def async_playwright():
        return _AsyncPlaywrightCtx()

    async_api_mod.async_playwright = async_playwright
    pw_pkg.async_api = async_api_mod
    sys.modules["playwright"] = pw_pkg
    sys.modules["playwright.async_api"] = async_api_mod
    try:
        yield
    finally:
        for name, orig in saved.items():
            if orig is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = orig


class FakeMouse:
    def __init__(self) -> None:
        self.wheels: list[tuple[int, int]] = []

    async def wheel(self, dx: int, dy: int) -> None:
        self.wheels.append((dx, dy))


class FakePage:
    def __init__(self, final_url: str) -> None:
        self.url = final_url
        self.goto_calls: list[tuple[str, str | None, int | None]] = []
        self.mouse = FakeMouse()
        self._handlers: dict[str, list] = {}

    def on(self, event: str, cb) -> None:
        self._handlers.setdefault(event, []).append(cb)

    def emit(self, event: str, *args) -> None:
        for cb in list(self._handlers.get(event, ())):
            cb(*args)

    async def goto(self, url: str, *, wait_until: str | None = None, timeout: int | None = None) -> None:
        self.goto_calls.append((url, wait_until, timeout))


class FakeContext:
    def __init__(self, page: FakePage, cookies: list[dict] | list[list[dict]]) -> None:
        self._page = page
        if cookies and isinstance(cookies[0], list):
            self._snapshots: list[list[dict]] = [list(snap) for snap in cookies]
        else:
            self._snapshots = [list(cookies)]  # type: ignore[arg-type]
        self._cookie_idx = 0
        self.added_cookies: list[dict] = []
        self.closed = False

    async def add_cookies(self, cookies: list[dict]) -> None:
        self.added_cookies.extend(cookies)

    async def new_page(self) -> FakePage:
        return self._page

    async def cookies(self) -> list[dict]:
        snap = self._snapshots[min(self._cookie_idx, len(self._snapshots) - 1)]
        self._cookie_idx += 1
        return list(snap)

    async def close(self) -> None:
        self.closed = True


class FakeBrowser:
    def __init__(self, ctx: FakeContext | None = None) -> None:
        self._ctx = ctx
        self.closed = False

    async def new_context(self) -> FakeContext:
        assert self._ctx is not None
        return self._ctx

    async def close(self) -> None:
        self.closed = True


class FakeLauncher:
    def __init__(self, browser_obj: FakeBrowser, fail_first_with: Exception | None = None) -> None:
        self._browser = browser_obj
        self._fail_first_with = fail_first_with
        self.calls = 0
        self.last_headless: bool | None = None

    async def launch(self, *, headless: bool = True) -> FakeBrowser:
        self.calls += 1
        self.last_headless = headless
        if self.calls == 1 and self._fail_first_with is not None:
            raise self._fail_first_with
        return self._browser


class FakePlaywright:
    def __init__(self, chromium: FakeLauncher, firefox: FakeLauncher) -> None:
        self.chromium = chromium
        self.firefox = firefox


def test_import_isolation() -> None:
    print("\n── import isolation without playwright ──")
    orig_mod = sys.modules.get("core.browser_cookies")
    sys.modules.pop("core.browser_cookies", None)
    try:
        with block_playwright_imports():
            mod = importlib.import_module("core.browser_cookies")
        for attr in (
            "netscape_to_playwright",
            "playwright_to_netscape",
            "write_atomic",
            "launch_browser",
            "simulate_human_browsing",
        ):
            check(callable(getattr(mod, attr, None)), f"exports {attr} without playwright")
    finally:
        if orig_mod is not None:
            sys.modules["core.browser_cookies"] = orig_mod
            core.browser_cookies = orig_mod


def test_netscape_round_trip(tmp: Path) -> None:
    print("\n── netscape_to_playwright & playwright_to_netscape ──")
    work = tmp / "netscape"
    work.mkdir(parents=True, exist_ok=True)

    check(
        browser_cookies.netscape_to_playwright(work / "missing.txt") == [],
        "missing file returns empty list",
    )

    raw_file = work / "raw_cookies.txt"
    raw_file.write_text(
        "\n".join([
            "# Netscape HTTP Cookie File",
            "",
            "   ",
            "  # indented comment",
            "malformed\tline\tonly\tfour",
            "\tTRUE\t/\tFALSE\t0\tempty_domain\tignored",
            "#HttpOnly_example.com\tFALSE\t/app\tTRUE\t1735689600\tsid\tsession-val",
            ".example.com\tTRUE\t/\tFALSE\t-1\tpref\tdark",
            ".example.com\tTRUE\t/\tFALSE\t0\teph\ttemp",
        ]) + "\n",
        encoding="utf-8",
    )
    parsed = browser_cookies.netscape_to_playwright(raw_file)
    check(len(parsed) == 3, f"malformed/blank/comment lines ignored (got {len(parsed)})")

    by_name = {c["name"]: c for c in parsed}
    check(by_name["sid"]["domain"] == ".example.com", "bare domain normalized to leading dot")
    check(by_name["sid"]["httpOnly"] is True, "#HttpOnly_ sets httpOnly=True")
    check(by_name["sid"]["secure"] is True, "secure TRUE parsed as True")
    check(by_name["sid"]["expires"] == 1735689600, "positive int expires preserved")
    check(by_name["pref"]["httpOnly"] is False, "non-#HttpOnly_ sets httpOnly=False")
    check(by_name["pref"]["secure"] is False, "secure FALSE parsed as False")
    check("expires" not in by_name["pref"], "negative expires omitted in playwright dict")
    check("expires" not in by_name["eph"], "zero expires omitted in playwright dict")

    input_cookies = [
        {
            "name": "sid",
            "value": "s1",
            "domain": ".example.com",
            "path": "/app",
            "secure": True,
            "httpOnly": True,
            "expires": 1735689600,
        },
        {
            "name": "neg_exp",
            "value": "n1",
            "domain": ".example.com",
            "path": "/",
            "secure": False,
            "httpOnly": False,
            "expires": -1,
        },
        {
            "name": "no_exp",
            "value": "m1",
            "domain": "sub.example.com",
            "path": "/",
            "secure": False,
            "httpOnly": False,
        },
    ]
    serialized = browser_cookies.playwright_to_netscape(input_cookies)
    lines = serialized.splitlines()
    check(lines[0] == "# Netscape HTTP Cookie File", "netscape header written")

    sid_line = next(line for line in lines if "\tsid\t" in line)
    neg_line = next(line for line in lines if "\tneg_exp\t" in line)
    noexp_line = next(line for line in lines if "\tno_exp\t" in line)
    check(
        sid_line == "#HttpOnly_.example.com\tTRUE\t/app\tTRUE\t1735689600\tsid\ts1",
        "httpOnly, secure TRUE, and positive expires serialized",
    )
    check(
        neg_line == ".example.com\tTRUE\t/\tFALSE\t0\tneg_exp\tn1",
        "expires -1 serialized as '0' with secure FALSE",
    )
    check(
        noexp_line == "sub.example.com\tFALSE\t/\tFALSE\t0\tno_exp\tm1",
        "missing expires serialized as '0'",
    )

    rt_file = work / "roundtrip.txt"
    rt_file.write_text(serialized, encoding="utf-8")
    rt_cookies = {c["name"]: c for c in browser_cookies.netscape_to_playwright(rt_file)}
    check(rt_cookies["sid"]["httpOnly"] is True, "#HttpOnly_ preserved on round-trip")
    check(rt_cookies["sid"]["expires"] == 1735689600, "positive expires preserved on round-trip")
    check(rt_cookies["no_exp"]["domain"] == ".sub.example.com", "bare domain normalized on reload")
    check("expires" not in rt_cookies["neg_exp"] and "expires" not in rt_cookies["no_exp"],
          "expires '0' round-trips without positive expires")


def test_write_atomic(tmp: Path) -> None:
    print("\n── write_atomic ──")
    work = tmp / "atomic"
    work.mkdir(parents=True, exist_ok=True)
    target = work / "cookies.txt"

    browser_cookies.write_atomic(target, "ORIGINAL\n")
    check(target.read_text(encoding="utf-8") == "ORIGINAL\n", "writes initial content cleanly")
    check(list(work.glob("*.tmp")) == [], "no leftover .tmp files after write")

    real_replace = browser_cookies.os.replace

    def fail_replace(_src, _dst) -> None:
        raise OSError("disk error")

    browser_cookies.os.replace = fail_replace
    try:
        try:
            browser_cookies.write_atomic(target, "UPDATED\n")
            check(False, "write_atomic should raise OSError when os.replace fails")
        except OSError:
            check(True, "write_atomic propagates OSError on os.replace failure")
    finally:
        browser_cookies.os.replace = real_replace

    check(target.read_text(encoding="utf-8") == "ORIGINAL\n",
          "original file content preserved after replace failure")
    check(list(work.glob("*.tmp")) == [], "temp file cleaned up after replace failure")

    browser_cookies.write_atomic(target, "UPDATED\n")
    check(target.read_text(encoding="utf-8") == "UPDATED\n", "subsequent write_atomic succeeds")
    check(list(work.glob("*.tmp")) == [], "no leftover .tmp files after subsequent write")


def test_launch_browser() -> None:
    print("\n── launch_browser ──")
    chromium_browser = FakeBrowser()
    firefox_browser = FakeBrowser()
    chromium_launcher = FakeLauncher(chromium_browser)
    firefox_launcher = FakeLauncher(firefox_browser)
    pw = FakePlaywright(chromium_launcher, firefox_launcher)

    res_chromium = asyncio.run(browser_cookies.launch_browser(pw, "chromium", headless=True))
    check(res_chromium is chromium_browser and chromium_launcher.calls == 1,
          "chromium maps to pw.chromium")

    res_chrome = asyncio.run(browser_cookies.launch_browser(pw, "chrome", headless=False))
    check(res_chrome is chromium_browser and chromium_launcher.calls == 2
          and chromium_launcher.last_headless is False,
          "chrome maps to pw.chromium")

    res_firefox = asyncio.run(browser_cookies.launch_browser(pw, "firefox", headless=True))
    check(res_firefox is firefox_browser and firefox_launcher.calls == 1,
          "firefox maps to pw.firefox")

    res_firefox_profile = asyncio.run(
        browser_cookies.launch_browser(pw, "firefox:windows", headless=True)
    )
    check(res_firefox_profile is firefox_browser and firefox_launcher.calls == 2,
          "firefox:windows maps to pw.firefox")

    try:
        asyncio.run(browser_cookies.launch_browser(pw, "safari"))
        check(False, "unsupported browser should raise ValueError")
    except ValueError:
        check(True, "unsupported browser raises ValueError")

    orig_installed = set(browser_cookies._INSTALLED_BROWSERS)
    orig_install = browser_cookies._install_browser
    install_calls: list[str] = []

    def fake_install(pw_name: str) -> None:
        install_calls.append(pw_name)

    browser_cookies._INSTALLED_BROWSERS.clear()
    browser_cookies._install_browser = fake_install
    try:
        heal_browser = FakeBrowser()
        heal_launcher = FakeLauncher(
            heal_browser,
            fail_first_with=RuntimeError("Executable doesn't exist at /missing/chromium"),
        )
        heal_pw = FakePlaywright(heal_launcher, FakeLauncher(FakeBrowser()))
        healed = asyncio.run(browser_cookies.launch_browser(heal_pw, "chromium", headless=True))
        check(healed is heal_browser, "self-heal succeeds on retry")
        check(install_calls == ["chromium"], "self-heal invokes _install_browser once")
        check(heal_launcher.calls == 2, "launch retried once after self-heal install")
    finally:
        browser_cookies._install_browser = orig_install
        browser_cookies._INSTALLED_BROWSERS.clear()
        browser_cookies._INSTALLED_BROWSERS.update(orig_installed)


def test_simulate_human_browsing(tmp: Path) -> None:
    print("\n── simulate_human_browsing ──")
    work = tmp / "sim"
    work.mkdir(parents=True, exist_ok=True)

    with block_playwright_imports():
        check(
            browser_cookies.simulate_human_browsing("", "https://example.com") is False,
            "empty cookies_file path returns False without touching Playwright",
        )
        check(
            browser_cookies.simulate_human_browsing(work / "missing.txt", "https://example.com") is False,
            "missing cookies_file returns False without touching Playwright",
        )
        empty_file = work / "empty.txt"
        empty_file.write_bytes(b"")
        check(
            browser_cookies.simulate_human_browsing(empty_file, "https://example.com") is False,
            "zero-byte cookies_file returns False without touching Playwright",
        )

    initial_cookies = [
        {
            "name": "sessionid",
            "value": "old-sess",
            "domain": ".example.com",
            "path": "/",
            "secure": True,
            "httpOnly": True,
            "expires": 1735689600,
        },
        {
            "name": "csrftoken",
            "value": "old-csrf",
            "domain": ".example.com",
            "path": "/",
            "secure": False,
            "httpOnly": False,
            "expires": 1735689600,
        },
    ]
    initial_text = browser_cookies.playwright_to_netscape(initial_cookies)
    cookies_file = work / "cookies.txt"
    cookies_file.write_text(initial_text, encoding="utf-8")

    required = {"sessionid", "csrftoken", "ds_user_id"}
    blocked = ("/accounts/login/", "/challenge/")

    with noop_sleep():
        for blocked_url in (
            "https://example.com/accounts/login/?next=/",
            "https://example.com/challenge/1234/",
        ):
            page = FakePage(blocked_url)
            ctx = FakeContext(page, initial_cookies)
            browser = FakeBrowser(ctx)
            pw = FakePlaywright(FakeLauncher(browser), FakeLauncher(FakeBrowser()))
            with fake_playwright_module(pw):
                ok = browser_cookies.simulate_human_browsing(
                    cookies_file,
                    "https://example.com/",
                    scroll_range=(1, 1),
                    required_cookies=required,
                    blocked_url_parts=blocked,
                )
            check(ok is False, f"blocked URL ({blocked_url}) returns False")
            check(cookies_file.read_text(encoding="utf-8") == initial_text,
                  f"blocked URL ({blocked_url}) does not overwrite cookies_file")

        missing_cookie_list = [
            {
                "name": "sessionid",
                "value": "s2",
                "domain": ".example.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "expires": 1735689600,
            },
            {
                "name": "csrftoken",
                "value": "c2",
                "domain": ".example.com",
                "path": "/",
                "secure": False,
                "httpOnly": False,
                "expires": 1735689600,
            },
        ]
        page_missing = FakePage("https://example.com/feed")
        ctx_missing = FakeContext(page_missing, missing_cookie_list)
        browser_missing = FakeBrowser(ctx_missing)
        pw_missing = FakePlaywright(FakeLauncher(browser_missing), FakeLauncher(FakeBrowser()))
        with fake_playwright_module(pw_missing):
            ok_missing = browser_cookies.simulate_human_browsing(
                cookies_file,
                "https://example.com/",
                scroll_range=(1, 1),
                required_cookies=required,
                blocked_url_parts=blocked,
            )
        check(ok_missing is False, "missing required cookie returns False")
        check(cookies_file.read_text(encoding="utf-8") == initial_text,
              "missing required cookie does not overwrite cookies_file")

        updated_cookies = [
            {
                "name": "sessionid",
                "value": "new-sess",
                "domain": ".example.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "expires": 1800000000,
            },
            {
                "name": "csrftoken",
                "value": "new-csrf",
                "domain": ".example.com",
                "path": "/",
                "secure": False,
                "httpOnly": False,
                "expires": 1800000000,
            },
            {
                "name": "ds_user_id",
                "value": "42",
                "domain": ".example.com",
                "path": "/",
                "secure": True,
                "httpOnly": False,
                "expires": 1800000000,
            },
        ]
        page_ok = FakePage("https://example.com/feed")
        ctx_ok = FakeContext(page_ok, updated_cookies)
        browser_ok = FakeBrowser(ctx_ok)
        pw_ok = FakePlaywright(FakeLauncher(browser_ok), FakeLauncher(FakeBrowser()))
        with fake_playwright_module(pw_ok):
            ok_healthy = browser_cookies.simulate_human_browsing(
                cookies_file,
                "https://example.com/",
                scroll_range=(2, 2),
                required_cookies=required,
                blocked_url_parts=blocked,
            )
        check(ok_healthy is True, "healthy session returns True")
        check(len(ctx_ok.added_cookies) == 2, "initial cookies loaded into context")
        check(len(page_ok.mouse.wheels) == 2, "scroll actions executed")
        check(ctx_ok.closed and browser_ok.closed, "context and browser closed")
        check(list(work.glob("*.tmp")) == [], "no leftover .tmp files after healthy write-back")

        reloaded = {c["name"]: c for c in browser_cookies.netscape_to_playwright(cookies_file)}
        check(reloaded.get("sessionid", {}).get("value") == "new-sess"
              and reloaded["sessionid"]["httpOnly"] is True,
              "updated sessionid written atomically with httpOnly preserved")
        check(reloaded.get("ds_user_id", {}).get("value") == "42",
              "updated ds_user_id written atomically")

    with block_playwright_imports():
        try:
            browser_cookies.simulate_human_browsing(cookies_file, "https://example.com/")
            check(False, "missing playwright should raise RuntimeError")
        except RuntimeError as exc:
            msg = str(exc).lower()
            check("playwright" in msg and "install" in msg,
                  "missing playwright raises RuntimeError with install hint")


def test_seed_cookies_interactive(tmp: Path) -> None:
    print("\n── seed_cookies_interactive ──")
    work = tmp / "seed"
    work.mkdir(parents=True, exist_ok=True)
    login_url = "https://example.com/accounts/login/"
    required = {"sessionid", "ds_user_id"}

    cookies_file = work / "cookies.txt"
    first_snap = [
        {
            "name": "csrftoken",
            "value": "c1",
            "domain": ".example.com",
            "path": "/",
            "secure": False,
            "httpOnly": False,
            "expires": 1800000000,
        },
    ]
    second_snap = [
        {
            "name": "sessionid",
            "value": "sess-123",
            "domain": ".example.com",
            "path": "/",
            "secure": True,
            "httpOnly": True,
            "expires": 1800000000,
        },
        {
            "name": "ds_user_id",
            "value": "99",
            "domain": ".example.com",
            "path": "/",
            "secure": True,
            "httpOnly": False,
            "expires": 1800000000,
        },
    ]
    page_ok = FakePage(login_url)
    ctx_ok = FakeContext(page_ok, [first_snap, second_snap])
    browser_ok = FakeBrowser(ctx_ok)
    firefox_ok = FakeLauncher(browser_ok)
    pw_ok = FakePlaywright(FakeLauncher(FakeBrowser()), firefox_ok)
    with noop_sleep(), fake_playwright_module(pw_ok):
        count = browser_cookies.seed_cookies_interactive(
            cookies_file,
            login_url,
            required,
            browser="firefox",
            timeout_s=10.0,
            poll_interval_s=0.01,
        )
    check(count == 2, f"seed_cookies_interactive returns cookie count (got {count})")
    check(firefox_ok.calls == 1 and firefox_ok.last_headless is False,
          "seed_cookies_interactive launches browser with headless=False")
    check(ctx_ok.closed and browser_ok.closed,
          "seed_cookies_interactive closes context and browser on success")
    check(cookies_file.is_file() and list(work.glob("*.tmp")) == [],
          "seed_cookies_interactive writes cookies_file atomically")
    reloaded = {c["name"]: c for c in browser_cookies.netscape_to_playwright(cookies_file)}
    check(reloaded.get("sessionid", {}).get("value") == "sess-123"
          and reloaded["sessionid"]["httpOnly"] is True,
          "seeded sessionid written with httpOnly preserved")
    check(reloaded.get("ds_user_id", {}).get("value") == "99",
          "seeded ds_user_id written")

    class CloseOnPollContext(FakeContext):
        async def cookies(self) -> list[dict]:
            self._page.emit("close")
            return await super().cookies()

    closed_file = work / "closed.txt"
    page_close = FakePage(login_url)
    ctx_close = CloseOnPollContext(page_close, [])
    browser_close = FakeBrowser(ctx_close)
    pw_close = FakePlaywright(FakeLauncher(FakeBrowser()), FakeLauncher(browser_close))
    with noop_sleep(), fake_playwright_module(pw_close):
        try:
            browser_cookies.seed_cookies_interactive(
                closed_file,
                login_url,
                required,
                browser="firefox",
                timeout_s=10.0,
                poll_interval_s=0.01,
            )
            check(False, "early page close should raise RuntimeError")
        except RuntimeError:
            check(True, "early page close raises RuntimeError")
    check(not closed_file.exists(), "early page close does not write cookies_file")
    check(ctx_close.closed and browser_close.closed,
          "early page close closes context and browser")

    timeout_file = work / "timeout.txt"
    page_timeout = FakePage(login_url)
    ctx_timeout = FakeContext(page_timeout, [])
    browser_timeout = FakeBrowser(ctx_timeout)
    pw_timeout = FakePlaywright(FakeLauncher(FakeBrowser()), FakeLauncher(browser_timeout))
    with noop_sleep(), fake_playwright_module(pw_timeout):
        try:
            browser_cookies.seed_cookies_interactive(
                timeout_file,
                login_url,
                required,
                browser="firefox",
                timeout_s=0.0,
                poll_interval_s=0.0,
            )
            check(False, "timeout should raise RuntimeError")
        except RuntimeError:
            check(True, "timeout raises RuntimeError")
    check(not timeout_file.exists(), "timeout does not write cookies_file")
    check(ctx_timeout.closed and browser_timeout.closed,
          "timeout closes context and browser")


def main() -> int:
    print("core.browser_cookies self-test")
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        test_import_isolation()
        test_netscape_round_trip(tmp)
        test_write_atomic(tmp)
        test_launch_browser()
        test_simulate_human_browsing(tmp)
        test_seed_cookies_interactive(tmp)
    print(f"\nALL PASS ({_checks} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
