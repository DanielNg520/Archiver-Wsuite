from __future__ import annotations

import asyncio
import time
import logging
import os
import random
from datetime import datetime, timezone
import subprocess
import sys
import tempfile
from pathlib import Path
from weakref import WeakKeyDictionary

logger = logging.getLogger(__name__)

_BROWSER_MAP: dict[str, str] = {
    "chromium": "chromium",
    "chrome": "chromium",
    "firefox": "firefox",
}

_INSTALL_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    WeakKeyDictionary()
)
_INSTALLED_BROWSERS: set[str] = set()


def _resolve_browser_name(browser: str) -> str:
    key = browser.split(":", 1)[0].strip().lower()
    pw_name = _BROWSER_MAP.get(key)
    if pw_name is None:
        raise ValueError(f"Unsupported browser: {browser!r}")
    return pw_name


def _get_install_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _INSTALL_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _INSTALL_LOCKS[loop] = lock
    return lock


def _install_browser(pw_name: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "playwright", "install", pw_name],
        check=True,
    )


def netscape_to_playwright(path: str | Path) -> list[dict]:
    """Parse a Netscape cookies.txt file into Playwright cookie dictionaries."""
    cookie_path = Path(path).expanduser()
    try:
        content = cookie_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    cookies: list[dict] = []
    for raw_line in content.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            continue

        http_only = False
        if line.startswith("#HttpOnly_"):
            http_only = True
            line = line[len("#HttpOnly_") :]
        elif line.lstrip().startswith("#"):
            continue

        parts = line.split("\t")
        if len(parts) < 7:
            continue

        domain, _subdomains, req_path, secure, expires_raw, name, value = parts[:7]
        if not domain:
            continue
        if not domain.startswith("."):
            domain = f".{domain}"

        cookie: dict = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": req_path or "/",
            "secure": secure.strip().upper() == "TRUE",
            "httpOnly": http_only,
        }
        try:
            expires = int(float(expires_raw))
        except ValueError:
            expires = -1
        if expires > 0:
            cookie["expires"] = expires

        cookies.append(cookie)
    return cookies


def playwright_to_netscape(cookies: list[dict]) -> str:
    """Serialize Playwright cookie dictionaries into Netscape cookies.txt format."""
    lines = ["# Netscape HTTP Cookie File"]
    for cookie in cookies:
        domain = str(cookie.get("domain", ""))
        prefix = "#HttpOnly_" if cookie.get("httpOnly") else ""
        include_subdomains = "TRUE" if domain.startswith(".") else "FALSE"
        req_path = str(cookie.get("path") or "/")
        secure = "TRUE" if cookie.get("secure") else "FALSE"

        raw_expires = cookie.get("expires", -1)
        if raw_expires is None:
            expires_str = "0"
        else:
            try:
                expires_num = float(raw_expires)
                expires_str = "0" if expires_num < 0 else str(int(expires_num))
            except (TypeError, ValueError):
                expires_str = "0"

        name = str(cookie.get("name", ""))
        value = str(cookie.get("value", ""))
        lines.append(
            f"{prefix}{domain}\t{include_subdomains}\t{req_path}\t{secure}\t{expires_str}\t{name}\t{value}"
        )
    return "\n".join(lines) + "\n"


def write_atomic(path: str | Path, text: str) -> None:
    """Write UTF-8 text atomically to path using a same-directory temp file."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path_str = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
    )
    tmp_path = Path(tmp_path_str)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


async def launch_browser(pw, browser: str = "chromium", *, headless: bool = True):
    """Launch a Playwright browser, installing the binary once on missing-executable errors."""
    pw_name = _resolve_browser_name(browser)
    launcher = getattr(pw, pw_name)
    try:
        return await launcher.launch(headless=headless)
    except Exception as exc:
        if "Executable doesn't exist" not in str(exc):
            raise

    lock = _get_install_lock()
    async with lock:
        if pw_name not in _INSTALLED_BROWSERS:
            await asyncio.to_thread(_install_browser, pw_name)
            _INSTALLED_BROWSERS.add(pw_name)

    return await launcher.launch(headless=headless)


async def _browse_and_collect_cookies(
    cookies_path: Path,
    url: str,
    *,
    browser: str,
    timeout_ms: int,
    scroll_range: tuple[int, int],
    required_cookies: set[str] | None,
    blocked_url_parts: tuple[str, ...],
) -> list[dict] | None:
    pw_name = _resolve_browser_name(browser)

    initial_cookies = netscape_to_playwright(cookies_path)

    async with _import_async_playwright(pw_name)() as pw:
        browser_obj = await launch_browser(pw, browser, headless=True)
        try:
            ctx = await browser_obj.new_context()
            try:
                if initial_cookies:
                    await ctx.add_cookies(initial_cookies)
                page = await ctx.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)

                for _ in range(random.randint(*scroll_range)):
                    await page.mouse.wheel(0, random.randint(200, 800))
                    await asyncio.sleep(random.uniform(3.0, 7.0))

                current_url = page.url or ""
                if blocked_url_parts and any(
                    part in current_url for part in blocked_url_parts
                ):
                    logger.warning("Blocked URL detected during browsing: %s", current_url)
                    return None

                updated = await ctx.cookies()
                if required_cookies:
                    present_names = {c.get("name") for c in updated}
                    missing = required_cookies - present_names
                    if missing:
                        logger.warning(
                            "Missing required cookies after browsing: %s",
                            sorted(missing),
                        )
                        return None

                return updated
            finally:
                await ctx.close()
        finally:
            await browser_obj.close()


def simulate_human_browsing(
    cookies_file: str | Path,
    url: str,
    *,
    browser: str = "chromium",
    timeout_ms: int = 30000,
    scroll_range: tuple[int, int] = (4, 8),
    required_cookies: set[str] | None = None,
    blocked_url_parts: tuple[str, ...] = (),
) -> bool:
    """Run a headless browsing session with cookies, scroll behavior, and guarded write-back."""
    if not cookies_file:
        logger.info("No cookies file provided; skipping browsing session.")
        return False

    cookies_path = Path(cookies_file).expanduser()
    try:
        stat = cookies_path.stat()
    except OSError:
        logger.info("Cookies file missing or unreadable: %s", cookies_path)
        return False

    if not cookies_path.is_file() or stat.st_size == 0:
        logger.info("Cookies file missing or empty: %s", cookies_path)
        return False

    updated = asyncio.run(
        _browse_and_collect_cookies(
            cookies_path,
            url,
            browser=browser,
            timeout_ms=timeout_ms,
            scroll_range=scroll_range,
            required_cookies=required_cookies,
            blocked_url_parts=blocked_url_parts,
        )
    )
    if updated is None:
        return False

    write_atomic(cookies_path, playwright_to_netscape(updated))
    return True


def _import_async_playwright(pw_name: str):
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError(
            f"Playwright is not available; install it and run: python -m playwright install {pw_name}"
        ) from exc
    return async_playwright


def seed_cookies_interactive(
    cookies_file: str | Path,
    login_url: str,
    required_cookies: set[str],
    *,
    browser: str = "firefox",
    timeout_s: float = 300.0,
    poll_interval_s: float = 1.0,
) -> int:
    async def _seed_async() -> int:
        pw_name = _resolve_browser_name(browser)
        async with _import_async_playwright(pw_name)() as pw:
            browser_obj = await launch_browser(pw, browser, headless=False)
            ctx = await browser_obj.new_context()
            page = await ctx.new_page()
            closed = asyncio.Event()
            page.on("close", lambda *_: closed.set())
            try:
                await page.goto(login_url, wait_until="domcontentloaded")
                deadline = time.monotonic() + timeout_s
                while time.monotonic() < deadline:
                    if closed.is_set():
                        raise RuntimeError("Browser closed before required cookies were set")
                    cookies = await ctx.cookies()
                    if all(
                        any(c.get("name") == name and c.get("value") for c in cookies)
                        for name in required_cookies
                    ):
                        write_atomic(
                            Path(cookies_file).expanduser(),
                            playwright_to_netscape(cookies),
                        )
                        return len(cookies)
                    await asyncio.sleep(poll_interval_s)
                raise RuntimeError("Timed out waiting for required cookies")
            finally:
                await ctx.close()
                await browser_obj.close()

    return asyncio.run(_seed_async())


def should_refresh_cookies(last_refresh_raw: str | None) -> bool:
    if not last_refresh_raw:
        return True
    try:
        parsed = datetime.fromisoformat(last_refresh_raw.replace("Z", "+00:00"))
    except ValueError:
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    hours_since = (datetime.now(timezone.utc) - parsed).total_seconds() / 3600.0
    if hours_since > 48:
        return True
    if hours_since > 24:
        return random.random() < 0.30
    if hours_since > 12:
        return random.random() < 0.10
    return False
