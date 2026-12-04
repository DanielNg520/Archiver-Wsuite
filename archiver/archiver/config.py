"""
archiver.config
───────────────
Unified configuration. Two storage backends, with a clear split:

  .env (secrets):
      All credentials (API tokens, session paths, telegram chat IDs).
      Loaded by python-dotenv on import.

  config.toml (behavior):
      User lists per platform, plus behavior policies (delete-after-
      upload, dedup-after-download, ...) in a hierarchical structure
      that supports per-user overrides without env-var encoding hazards.
      Loaded by PolicyStore.

The split is deliberate:
  - Secrets benefit from .env's tight ecosystem (.gitignore, shell tools).
  - Behavior + user lists benefit from TOML's structured + unicode-safe
    representation. Usernames like "user.name!" or "正常用户" work natively.

Per-platform CONFIG SECTIONS are loaded only when both:
  (a) the platform is in ENABLED_PLATFORMS, and
  (b) at least one user is configured for it in config.toml.

This makes enable/disable a one-line toggle without scrubbing TOML.

Why frozen dataclasses?
  - Immutable: config can't be accidentally mutated mid-run.
  - Hashable for the value parts.
  - dataclasses.asdict() for diagnostics.

NOTE on frozen + PolicyStore:
  Config.policy_store IS a mutable object (the CLI mutates it via
  store.set/unset). frozen=True freezes the dataclass's REFERENCES,
  not the referents. So Config.policy_store always points at the
  same store instance, but that store's internal state can change.
  This is exactly what we want.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field, replace

from dotenv import load_dotenv

from core import PolicyStore, DownloadPolicy, db_path as _core_db_path
from core import env
from core.platform import paths as _osp

log = logging.getLogger(__name__)
# Last block-build error per platform, so a persistent one logs once.
_last_block_error: dict[str, str] = {}
# Auth requirement each platform's current block was built under.
_block_require_auth: dict[str, bool] = {}

load_dotenv(_osp.config_dir(_osp.SUITE) / ".env")


# ── env-var primitives (secrets only; shared parsing lives in core.env) ───────

_req = env.req
_opt = env.opt


def _optf(key: str, default: float) -> float:
    """Optional float env var with a numeric fallback. A blank or malformed
    value falls back to `default` rather than crashing the run — pacing knobs
    are safety rails, not hard requirements."""
    raw = _opt(key, "")
    if not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        log.warning("config: %s=%r is not a number — using default %s",
                    key, raw, default)
        return default


def _opti(key: str, default: int) -> int:
    raw = _opt(key, "")
    if not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("config: %s=%r is not an integer — using default %s",
                    key, raw, default)
        return default


def _opt_loop_mode() -> str:
    raw = _opt("ARCHIVER_LOOP_MODE", "")
    val = raw.strip().lower()
    if not val:
        return "lanes"
    if val in ("lanes", "single"):
        return val
    log.warning("config: ARCHIVER_LOOP_MODE=%r unknown — using 'lanes'", raw)
    return "lanes"


def _opt_hours(key: str, default: tuple[int, int] | None) -> tuple[int, int] | None:
    """Optional `HH-HH` local quiet-hours window. Unset falls back to
    `default`; an explicit blank value disables the window (returns None)."""
    if key not in os.environ:
        return default
    raw = os.environ[key]
    stripped = raw.strip()
    if not stripped:
        return None
    parts = stripped.split("-")
    if len(parts) == 2 and all(1 <= len(p) <= 2 and p.isascii() and p.isdigit() for p in parts):
        start, end = int(parts[0]), int(parts[1])
        if 0 <= start <= 23 and 0 <= end <= 23 and start != end:
            return (start, end)
    log.warning("config: %s=%r is not a valid HH-HH hour window — using default %s",
                key, raw, default)
    return default


# gallery-dl's `browser` option accepts "<name>" or "<name>:<platform>" and sets
# a matching User-Agent + TLS cipher order. Only these base names carry a cipher
# profile in gallery-dl; an unknown one silently disables the fingerprint, so we
# validate and fall back rather than ship a mismatched/absent fingerprint.
_KNOWN_BROWSERS = frozenset({"firefox", "chrome"})


def _opt_browser(key: str, default: str) -> str:
    """Read a gallery-dl `browser` fingerprint value (e.g. 'firefox' or
    'firefox:windows'). Unknown base name → warn and fall back to `default`,
    since a typo'd fingerprint is worse than the intended one."""
    raw = _opt(key, "").strip()
    if not raw:
        return default
    base = raw.split(":", 1)[0].lower()
    if base not in _KNOWN_BROWSERS:
        log.warning("config: %s=%r has unknown browser %r (known: %s) — using "
                    "default %r", key, raw, base, sorted(_KNOWN_BROWSERS),
                    default)
        return default
    return raw


# ── Per-platform request pacing ───────────────────────────────────────────────

@dataclass(frozen=True)
class Pacing:
    """Per-platform anti-throttle pacing, decoupled from the global SLEEP_MIN/
    SLEEP_MAX (which only X still uses). Instagram and TikTok each carry their
    own so IG can crawl without dragging the others down.

    The knobs, in order of ban-relevance:
      - sleep_request_[min|max]: random gap BETWEEN API calls. The single most
        important number — this is what turns a burst into human-looking traffic.
      - sleep_[min|max]: extra gap before each file download.
      - sleep_429: hard back-off (seconds) when the site returns HTTP 429
        (rate-limited). Retrying into a 429 is what escalates a soft flag into a
        disabled account, so we STOP and wait instead.
      - retries: per-request retry ceiling. Kept LOW on purpose — see sleep_429.
      - user_gap_[min|max]: random pause between successive accounts in one run,
        so a multi-account cycle reads like a person opening profiles, not a
        scanner sweeping a list.
      - abort_after: gallery-dl `skip=abort:N` — stop the timeline walk after N
        CONSECUTIVE already-archived files. The timeline is newest-first and the
        extractor archive holds everything already downloaded, so once the walk
        crosses into the archived backlog it aborts instead of paging the user's
        entire history every cycle (the `date-min` we pass is a no-op for the
        Twitter/Instagram extractors — they never read it; the archive is the
        real frontier). Only ever engages when a frontier already exists — a
        first run or a --full-history re-arm has no date floor, so it's left to
        walk fully. 0 disables. yt-dlp platforms (TikTok) ignore this — their
        equivalent is break_on_existing.
      - deep_walk_days: X only. The `/with_replies` walk is a deep backfill
        (abort:N rarely fires there because text replies and filtered parent
        tweets write no files). It runs on a user's first run, then once per
        random 1.0-1.5 x N days per user. 0 = every pass.
      - quiet_hours: `(start, end)` local hour window (0–23, may wrap midnight)
        during which scanning pauses to mimic human sleep, or None to disable.
    """
    sleep_request_min: float
    sleep_request_max: float
    sleep_min:         float
    sleep_max:         float
    sleep_429:         float
    retries:           int
    user_gap_min:      float
    user_gap_max:      float
    abort_after:       int = 20
    deep_walk_days:    int = 30
    quiet_hours:       tuple[int, int] | None = None

    @classmethod
    def from_env(cls, prefix: str, *, defaults: "Pacing") -> "Pacing":
        """Load `<PREFIX>_SLEEP_REQUEST_MIN` … overrides, falling back to
        `defaults` for anything unset. `prefix` is the platform env stem, e.g.
        'INSTAGRAM' or 'TIKTOK'."""
        p = prefix.upper()
        return cls(
            sleep_request_min = _optf(f"{p}_SLEEP_REQUEST_MIN", defaults.sleep_request_min),
            sleep_request_max = _optf(f"{p}_SLEEP_REQUEST_MAX", defaults.sleep_request_max),
            sleep_min         = _optf(f"{p}_SLEEP_MIN",         defaults.sleep_min),
            sleep_max         = _optf(f"{p}_SLEEP_MAX",         defaults.sleep_max),
            sleep_429         = _optf(f"{p}_SLEEP_429",         defaults.sleep_429),
            retries           = _opti(f"{p}_RETRIES",           defaults.retries),
            user_gap_min      = _optf(f"{p}_USER_GAP_MIN",      defaults.user_gap_min),
            user_gap_max      = _optf(f"{p}_USER_GAP_MAX",      defaults.user_gap_max),
            abort_after       = _opti(f"{p}_ABORT_AFTER",       defaults.abort_after),
            deep_walk_days    = _opti(f"{p}_DEEP_WALK_DAYS",    defaults.deep_walk_days),
            quiet_hours       = _opt_hours(f"{p}_QUIET_HOURS",  defaults.quiet_hours),
        )


# Conservative "flagged account, safety over speed" defaults. Time is cheap on a
# 24/7 box; a disabled account is not. Loosen per-platform via the env overrides
# once the account is healthy again.
_IG_PACING_DEFAULTS = Pacing(
    sleep_request_min = 30.0, sleep_request_max = 60.0,
    sleep_min         = 8.0,  sleep_max         = 15.0,
    sleep_429         = 900.0,          # 15-min back-off on rate-limit
    retries           = 3,
    user_gap_min      = 180.0, user_gap_max    = 420.0,   # 3–7 min between users
    quiet_hours       = (1, 8),                           # 01:00–08:00 local sleep pause
)
_TIKTOK_PACING_DEFAULTS = Pacing(
    sleep_request_min = 15.0, sleep_request_max = 30.0,
    sleep_min         = 5.0,  sleep_max         = 12.0,
    sleep_429         = 900.0,          # 15-min back-off (safety over speed)
    retries           = 3,             # low on purpose — sleep_429 does the waiting
    user_gap_min      = 120.0, user_gap_max    = 240.0,   # 2–4 min between users
    quiet_hours       = (1, 8),                           # 01:00–08:00 local sleep pause
)
# X/Twitter had NO pacing block before 2026-07-25 — it ran on the flat global
# SLEEP with no request jitter, no 429 back-off, and a fixed user metronome
# (all bot tells), while its auth_token can't be auto-refreshed. Bring it up to
# the same conservative, jittered, safety-over-speed profile as the others. The
# box runs 24/7, so time is the cheap resource; a locked X account is not.
_X_PACING_DEFAULTS = Pacing(
    sleep_request_min = 20.0, sleep_request_max = 45.0,
    sleep_min         = 6.0,  sleep_max         = 12.0,
    sleep_429         = 900.0,          # 15-min back-off on rate-limit
    retries           = 3,
    user_gap_min      = 120.0, user_gap_max    = 300.0,   # 2–5 min between users
    quiet_hours       = (1, 8),                           # 01:00–08:00 local sleep pause
)


def _load_local_platforms(store: PolicyStore) -> tuple[str, ...]:
    """Read + VALIDATE the global `local_platforms` list from config.toml.

    config.toml is hand-editable, and the value is consumed as
    `for name in local_platforms`. If someone writes a bare string
    (`local_platforms = "foo"`), Python would iterate its CHARACTERS into
    phantom platforms — so coerce a lone string to a single-element list,
    reject non-lists, and drop non-string / blank entries with a warning.
    Returns a clean, lowercased, de-duplicated, ordered tuple."""
    raw = store.get("local_platforms", default=[])
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        log.warning("config: local_platforms must be a list of strings, got "
                    "%r — ignoring", raw)
        return ()
    names: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            log.warning("config: local_platforms entry %r is not a non-empty "
                        "string — skipping", item)
            continue
        name = item.strip().lower()
        if name not in names:
            names.append(name)
    return tuple(names)


# NOTE: The archiver no longer holds any Telegram configuration. Post-cutover
# it sends nothing — it only writes pending rows into the shared items table.
# The dispatcher is the sole Telegram session owner and resolves the
# destination peer (TELEGRAM_CHAT_ID_*) at send time from (platform, username).
# Keeping creds here would be dead weight that the archiver would needlessly
# require at startup.


# ── X / Twitter ───────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class XConfig:
    users:      tuple[str, ...]
    auth_token: str
    ct0:        str
    twid:       str
    pacing:     Pacing

    @classmethod
    def from_store(cls, store: PolicyStore, *, require_auth: bool = True) -> "XConfig":
        # When download is disabled for this platform the orchestrator skips
        # fetch + health-check, so auth is never used — don't demand it at load
        # (lets you run a download-off X as reconcile/upload-only, no creds).
        get = _req if require_auth else (lambda k: _opt(k, ""))
        return cls(
            users      = store.list_users("x"),
            auth_token = get("X_AUTH_TOKEN"),
            ct0        = get("X_CT0"),
            twid       = get("X_TWID"),
            pacing     = Pacing.from_env("X", defaults=_X_PACING_DEFAULTS),
        )


# ── TikTok ────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class TikTokConfig:
    users:               tuple[str, ...]
    cookies_file:        str
    firefox_profile:     str
    cookie_refresh_days: float
    pacing:              Pacing
    # gallery-dl fingerprint for the photo-carousel pass. Defaults to the cookie
    # origin (Firefox); the yt-dlp video pass keeps its own curl_cffi chrome
    # impersonation (works; TikTok is tolerant), so this only aligns the photo
    # pass to where the cookies were minted.
    browser:             str

    @classmethod
    def from_store(cls, store: PolicyStore, *, require_auth: bool = True) -> "TikTokConfig":
        # TikTok reads cookies lazily (via _opt), so there's nothing to require
        # at load; require_auth is accepted for a uniform call site.
        return cls(
            users               = store.list_users("tiktok"),
            cookies_file        = _opt("TIKTOK_COOKIES_FILE", "./cookies/tiktok.txt"),
            firefox_profile     = _opt("FIREFOX_PROFILE", ""),
            cookie_refresh_days = float(_opt("COOKIE_REFRESH_DAYS", "3")),
            pacing              = Pacing.from_env("TIKTOK", defaults=_TIKTOK_PACING_DEFAULTS),
            browser             = _opt_browser("TIKTOK_BROWSER", "firefox"),
        )


def _split_stories_from_include(raw_include: str, stories_interval: float) -> str:
    """When the stories fast lane is active (`stories_interval > 0`), remove
    'stories' from the HEAVY posts/reels include so the two passes never double-
    fetch the same content at two different paces. If that leaves the heavy
    include empty (someone set INSTAGRAM_INCLUDE=stories only), fall back to
    'posts,reels' — the heavy pass must still have something to walk, and the
    lane owns stories. When the lane is off, the include is returned untouched
    (legacy behavior: stories, if listed, ride the slow pass)."""
    if stories_interval <= 0:
        return raw_include
    subs = [s.strip() for s in raw_include.split(",") if s.strip()]
    kept = [s for s in subs if s.lower() != "stories"]
    if len(kept) != len(subs):
        log.info("Instagram: 'stories' handled by the dedicated fast lane "
                 "(every %.0fs); heavy include=%s", stories_interval,
                 ",".join(kept) or "posts,reels")
    return ",".join(kept) if kept else "posts,reels"


# ── Instagram ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class InstagramConfig:
    """
    Posts + reels only by default. Stories/highlights are opt-in via
    INSTAGRAM_INCLUDE — higher ban risk + they disappear, which
    complicates incremental-checkpoint logic.
    """
    users:               tuple[str, ...]
    cookies_file:        str
    firefox_profile:     str
    cookie_refresh_days: float
    include:             str
    pacing:              Pacing
    # gallery-dl fingerprint (User-Agent + TLS ciphers). Defaults to the cookie
    # origin (Firefox), so the session we replay presents as the browser that
    # minted it — a UA/TLS mismatch is a primary bot signal on Instagram.
    browser:             str
    # Stories fast lane. Stories vanish in 24h, so they get a SEPARATE pass on a
    # tighter cadence than the slow posts/reels crawl (which is not time-
    # sensitive). `stories_interval` = seconds between story sweeps (0 = lane
    # off); the sweep is stories-only and does NOT touch the posts/reels
    # incremental checkpoints. `stories_user_gap_*` = the (shorter) randomized
    # pause between users in a story sweep — smaller than the heavy pass's gap so
    # a many-friend sweep still finishes well inside the 24h window; per-REQUEST
    # pacing stays the cautious `pacing.sleep_request_*`.
    stories_interval:     float
    stories_user_gap_min: float
    stories_user_gap_max: float
    download_mode:        str = "hybrid"
    daily_min:            int = 2
    daily_max:            int = 3
    # Seconds between Instagram lane ticks in lanes mode (±10% jitter applied by the loop).
    lane_interval:        float = 3600.0

    _ALLOWED_INCLUDE = frozenset({
        "posts", "reels", "stories", "highlights", "tagged", "channel",
    })
    _ALLOWED_DOWNLOAD_MODES = frozenset({"hybrid", "gallery-dl"})

    def __post_init__(self):
        for sub in (s.strip().lower() for s in self.include.split(",")):
            if sub and sub not in self._ALLOWED_INCLUDE:
                raise RuntimeError(
                    f"INSTAGRAM_INCLUDE: unknown subcategory '{sub}'. "
                    f"Allowed: {sorted(self._ALLOWED_INCLUDE)}"
                )
        if self.download_mode not in self._ALLOWED_DOWNLOAD_MODES:
            raise RuntimeError(
                f"INSTAGRAM_DOWNLOAD_MODE: unknown mode '{self.download_mode}'. "
                f"Allowed: {sorted(self._ALLOWED_DOWNLOAD_MODES)}"
            )

    @classmethod
    def from_store(cls, store: PolicyStore, *, require_auth: bool = True) -> "InstagramConfig":
        # Instagram reads cookies lazily (via _opt), so there's nothing to
        # require at load; require_auth is accepted for a uniform call site.
        stories_interval = _optf("INSTAGRAM_STORIES_INTERVAL", 0.0)  # 0=off
        include = _split_stories_from_include(
            _opt("INSTAGRAM_INCLUDE", "posts,reels"), stories_interval)
        download_mode = (
            _opt("INSTAGRAM_DOWNLOAD_MODE", "hybrid").strip().lower() or "hybrid"
        )
        daily_min = _opti("INSTAGRAM_DAILY_MIN", 2)
        daily_max = _opti("INSTAGRAM_DAILY_MAX", 3)
        return cls(
            users               = store.list_users("instagram"),
            cookies_file        = _opt("INSTAGRAM_COOKIES_FILE", "./cookies/instagram.txt"),
            firefox_profile     = _opt("FIREFOX_PROFILE", ""),
            cookie_refresh_days = float(_opt("COOKIE_REFRESH_DAYS", "3")),
            include             = include,
            pacing              = Pacing.from_env("INSTAGRAM", defaults=_IG_PACING_DEFAULTS),
            browser             = _opt_browser("INSTAGRAM_BROWSER", "firefox"),
            stories_interval     = stories_interval,
            stories_user_gap_min = _optf("INSTAGRAM_STORIES_USER_GAP_MIN", 20.0),
            stories_user_gap_max = _optf("INSTAGRAM_STORIES_USER_GAP_MAX", 60.0),
            download_mode        = download_mode,
            daily_min            = daily_min,
            daily_max            = daily_max,
            lane_interval        = _optf("INSTAGRAM_LANE_INTERVAL", 3600.0),
        )


# ── Master config ─────────────────────────────────────────────────────────────

# eq=False on the master config to avoid the frozen-dataclass requirement
# that every field be hashable. PolicyStore wraps an RLock and isn't
# hashable. We don't use Config as a dict key anywhere — equality and
# hashing aren't useful here.
@dataclass(frozen=True, eq=False)
class Config:
    x:            XConfig         | None
    tiktok:       TikTokConfig    | None
    instagram:    InstagramConfig | None
    policy_store: PolicyStore

    output_dir: str = "./downloads"
    # Where the top-level chat_id route folders live. Defaults to output_dir
    # (the historical single-tree layout) so every install is byte-identical
    # until ROUTES_DIR is set; the two-root split (downloads/records internal,
    # routes on another volume) sets it explicitly. ONLY the chat_id ingest
    # scan reads this — platform downloads, archives and quarantine stay under
    # output_dir.
    routes_dir: str = ""
    db_path:    str = ""   # resolved in load() via core.db_path()
    log_file:   str = "./.archiver/archiver.log"
    state_dir:  str = "./.archiver"

    sleep_min: float = 3.0
    sleep_max: float = 8.0

    # How many fetching platforms download concurrently, each on its own DB
    # connection and pace. 0 = all at once (default); 1 = fully sequential (the
    # pre-concurrency behavior, a rollback switch). See orchestrator._run_platforms.
    max_concurrent_platforms: int = 0
    # lanes = one loop thread per fetching platform, no cross-platform barrier;
    # single = one combined run per cycle (pre-lanes behavior, rollback switch).
    # See cli.cmd_loop.
    loop_mode: str = "lanes"

    auth_failure_threshold: int = 3

    # ── Scan ordering (core.scan_order) ──────────────────────────────────────
    # Users are walked staleness-first (oldest-scanned first) so a cycle — or a
    # restart mid-cycle — favors whoever a previous cycle didn't reach, instead
    # of re-sweeping the alphabetical head and starving the tail. `scan_jitter_s`
    # is the width of a random offset added to each user's last-run key before
    # sorting: users within that window of each other shuffle every cycle (breaks
    # the fixed-sweep bot tell); users more stale than the window still lead. 0 =
    # strict staleness, no randomness.
    scan_jitter_s: float = 21600.0   # 6h
    # Priority users (PriorityPolicy) are walked first AND re-injected mid-cycle
    # so regular posters stay fresh through a long roster pass. The re-inject
    # 'fit interval' is a min-of trigger: whichever of these two comes first
    # since the last priority pass. <=0 disables that arm; both<=0 = first-pass
    # only (no re-injection).
    priority_reinject_users:   int   = 8
    priority_reinject_seconds: float = 1800.0   # 30 min
    # SEPARATE caps for the two priority sources, so auto-detected regulars never
    # compete with hand-marked users for slots (default 10 each → up to 20 total).
    # Each bounds re-injection cost independently. 0 = uncapped for that source.
    priority_manual_cap:       int   = 10
    auto_priority_cap:         int   = 10
    # Smart auto-priority: fold 'regular posters' into the priority set without
    # marking them by hand. A user who posted on >= `auto_priority_min_days`
    # distinct days within the last `auto_priority_window_days` qualifies. The
    # auto selection is RECOMPUTED only every `auto_priority_refresh_days` (default
    # 2 weeks) and cached in the DB between refreshes, so membership is stable for
    # a stretch and a user who goes quiet drops off at the next refresh — manual
    # marks never expire. OFF by default; explicit marks apply regardless.
    auto_priority:             bool  = False
    auto_priority_window_days: float = 30.0
    auto_priority_min_days:    int   = 8
    auto_priority_refresh_days: float = 14.0

    enabled_platforms: frozenset[str] = field(default_factory=frozenset)
    reconcile_after_run: bool = False
    # User-managed folders treated as platforms (no download). Names only;
    # users are auto-discovered from {output_dir}/{name}/* subfolders.
    local_platforms: tuple[str, ...] = ()

    @staticmethod
    def _build_platform_blocks(
        store: PolicyStore,
        enabled: frozenset[str],
        *,
        load_platform_configs: bool = True,
        previous: tuple[XConfig | None, TikTokConfig | None, InstagramConfig | None] = (None, None, None),
    ) -> tuple[XConfig | None, TikTokConfig | None, InstagramConfig | None, tuple[str, ...]]:
        # Build per-platform config blocks only for enabled platforms
        # with at least one configured user in config.toml. A platform whose
        # download is disabled (DownloadPolicy) is built WITHOUT requiring
        # auth — it'll be reconcile/upload-only, no credentials needed.
        # A block that fails to build is isolated: previous block if any, else None.
        dlp = DownloadPolicy(store)
        x_cfg = tt_cfg = ig_cfg = None
        if load_platform_configs:
            built: list[XConfig | TikTokConfig | InstagramConfig | None] = []
            for name, cls_, prev in (
                ("x", XConfig, previous[0]),
                ("tiktok", TikTokConfig, previous[1]),
                ("instagram", InstagramConfig, previous[2]),
            ):
                block = None
                if name in enabled and store.list_users(name):
                    require_auth = dlp.enabled_for(name)
                    try:
                        block = cls_.from_store(store, require_auth=require_auth)
                        _last_block_error.pop(name, None)
                        _block_require_auth[name] = require_auth
                    except (RuntimeError, ValueError) as e:
                        keep_prev = prev is not None and _block_require_auth.get(name) == require_auth
                        err = str(e)
                        if _last_block_error.get(name) != err:
                            _last_block_error[name] = err
                            log.error("config: %s settings invalid (%s) — %s", name, e,
                                      "keeping its previous settings with the live roster"
                                      if keep_prev
                                      else "platform off until fixed and the archiver restarts")
                        block = (replace(prev, users=store.list_users(name))
                                 if keep_prev else None)
                built.append(block)
            x_cfg, tt_cfg, ig_cfg = built

        local_platforms = _load_local_platforms(store)
        return x_cfg, tt_cfg, ig_cfg, local_platforms

    def refreshed(self) -> "Config":
        try:
            self.policy_store.reload()
        except RuntimeError as e:
            log.warning("config: config.toml reload failed (%s) — keeping the last good copy", e)
        x_cfg, tt_cfg, ig_cfg, local_platforms = self._build_platform_blocks(
            self.policy_store,
            self.enabled_platforms,
            previous=(self.x, self.tiktok, self.instagram),
        )
        return replace(
            self,
            x=x_cfg,
            tiktok=tt_cfg,
            instagram=ig_cfg,
            local_platforms=local_platforms,
        )

    @classmethod
    def load(cls, *, load_platform_configs: bool = True,
             require_platforms: bool = True) -> "Config":
        # 1. Build the store first — it sources user lists for the rest.
        store = PolicyStore()

        # 2. Resolve enabled platforms (env var; secrets-adjacent setting).
        enabled = frozenset(
            p.strip().lower()
            for p in _opt("ENABLED_PLATFORMS", "x,tiktok,instagram").split(",")
            if p.strip()
        )

        # 3. Build per-platform config blocks from the store and enabled set.
        x_cfg, tt_cfg, ig_cfg, local_platforms = cls._build_platform_blocks(
            store, enabled, load_platform_configs=load_platform_configs
        )

        if require_platforms and not (x_cfg or tt_cfg or ig_cfg or local_platforms):
            raise RuntimeError(
                "No platforms configured. Add users via "
                "`archiver config add --platform <x|tiktok|instagram> "
                "--user <name>`, or add a user-managed folder via "
                "`archiver local add <name>`, and ensure ENABLED_PLATFORMS "
                "includes that platform in .env. If users exist, see the "
                "'config: <platform> settings invalid' errors logged above. "
                f"(config.toml: {store.path})"
            )

        output_dir = _opt("OUTPUT_DIR", "./downloads")
        return cls(
            x                 = x_cfg,
            tiktok            = tt_cfg,
            instagram         = ig_cfg,
            policy_store      = store,
            output_dir        = output_dir,
            routes_dir        = _opt("ROUTES_DIR", "") or output_dir,
            db_path           = str(_core_db_path()),
            log_file          = _opt("LOG_FILE",   "./.archiver/archiver.log"),
            state_dir         = _opt("STATE_DIR",  "./.archiver"),
            sleep_min         = float(_opt("SLEEP_MIN", "3")),
            sleep_max         = float(_opt("SLEEP_MAX", "8")),
            max_concurrent_platforms = _opti("ARCHIVER_MAX_CONCURRENT_PLATFORMS", 0),
            loop_mode = _opt_loop_mode(),
            scan_jitter_s     = _optf("ARCHIVER_SCAN_JITTER_S", 21600.0),
            priority_reinject_users   = _opti("ARCHIVER_PRIORITY_REINJECT_USERS", 8),
            priority_reinject_seconds = _optf("ARCHIVER_PRIORITY_REINJECT_S", 1800.0),
            priority_manual_cap = _opti("ARCHIVER_PRIORITY_MANUAL_CAP", 10),
            auto_priority_cap   = _opti("ARCHIVER_AUTO_PRIORITY_CAP", 10),
            auto_priority     = _opt("ARCHIVER_AUTO_PRIORITY", "false").lower()
                                in {"1", "true", "yes", "on"},
            auto_priority_window_days = _optf("ARCHIVER_AUTO_PRIORITY_WINDOW_DAYS", 30.0),
            auto_priority_min_days    = _opti("ARCHIVER_AUTO_PRIORITY_MIN_DAYS", 8),
            auto_priority_refresh_days = _optf("ARCHIVER_AUTO_PRIORITY_REFRESH_DAYS", 14.0),
            enabled_platforms = enabled,
            reconcile_after_run = _opt("RECONCILE_AFTER_RUN", "false").lower()
                                  in {"1", "true", "yes", "on"},
            local_platforms   = local_platforms,
        )
