"""Keep a TikTok session cookie file alive via simulated headless browsing."""

import logging
from pathlib import Path

from core.browser_cookies import (
    playwright_to_netscape as _playwright_to_netscape,
    simulate_human_browsing as _simulate_human_browsing,
    write_atomic as _write_atomic,
)

log = logging.getLogger(__name__)


def simulate_human_browsing(config) -> bool:
    cookies_file = config.tiktok_cookies_file
    if not cookies_file or not Path(cookies_file).exists() or Path(cookies_file).stat().st_size == 0:
        log.info("Skipping TikTok cookie refresh: no valid cookies file found")
        return False
    return _simulate_human_browsing(
        cookies_file,
        "https://www.tiktok.com/foryou",
        browser="chromium",
    )
