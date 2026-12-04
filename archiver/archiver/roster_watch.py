"""Watch for newly added users in config and restart the archiver service.

Relies on the OS service manager to bring the process back after a restart.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from core.platform import service as _service

if TYPE_CHECKING:
    import logging
    import threading

    from .config import Config

ARCHIVER_LABEL = "com.duy.archiver"
USER_PLATFORMS = ("x", "tiktok", "instagram")


def roster(config: Config) -> frozenset[tuple[str, str]]:
    """Return all (platform, username) pairs for enabled user platforms."""
    return frozenset(
        (platform, user)
        for platform in USER_PLATFORMS
        if platform in config.enabled_platforms
        for user in config.policy_store.list_users(platform)
    )


class RosterWatch:
    """Track newly added users across config reloads until they settle."""

    def __init__(self, config: Config) -> None:
        """Initialize the baseline roster with no pending additions."""
        self._seen: frozenset[tuple[str, str]] = roster(config)
        self._pending: frozenset[tuple[str, str]] = frozenset()

    def observe(self, config: Config) -> frozenset[tuple[str, str]]:
        """Update pending additions and return them once settled."""
        current = roster(config)
        added = current - self._seen
        self._seen = current
        self._pending = (self._pending | added) & current
        if added:
            return frozenset()
        return self._pending

    def clear(self) -> None:
        """Forget any pending added users."""
        self._pending = frozenset()


def restart_if_users_added(
    watch: RosterWatch,
    config: Config,
    ingest_lock: threading.Lock,
    logger: logging.Logger,
) -> None:
    """Restart the archiver service when newly added users have settled."""
    ready = watch.observe(config)
    if not ready:
        return
    users = ", ".join(f"{platform}/@{user}" for platform, user in sorted(ready))
    if _service.running_pid(ARCHIVER_LABEL) != os.getpid():
        logger.warning(
            "Users added (%s), but this process is not the archiver service; "
            "restart the loop to scan them now",
            users,
        )
        watch.clear()
        return
    logger.warning("Users added (%s); restarting archiver service", users)
    with ingest_lock:
        ok, msg = _service.restart(ARCHIVER_LABEL)
    if not ok:
        logger.error("Failed to restart archiver service (%s); retrying next sweep", msg)
