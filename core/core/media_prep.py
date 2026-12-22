"""
core.media_prep
───────────────
Make a loose (orphaned / chat_id-folder) media file ready for Telegram BEFORE
it is enqueued. Two concerns, applied only to video:

  1. FORMAT — Telegram streams a video inline only when it is an mp4/mov
     container carrying h264 video and aac/mp3 audio. Anything else (mkv, avi,
     ts, wmv, flv, HEVC/VP9/AV1, …) either uploads as a non-previewable
     document or is refused outright. We normalize it:
       • lossless REMUX when the codecs are already fine but the container
         isn't (ffmpeg -c copy + faststart) — zero quality loss; or
       • a high-quality RE-ENCODE (libx264 CRF 18 + aac) when the codecs
         themselves aren't streamable. Visually lossless, the necessary cost
         of an incompatible codec.

  2. SIZE — a single Telegram upload is capped (4 GiB on a Premium account).
     A file over the ceiling is split into <=1 GiB chunks by the AutoSplitter
     project (lossless stream-copy segmenting with its own integrity check),
     and each verified chunk is enqueued as its own message. Separately, a
     caller may pass prepare(split_seconds=N) to cut every recording longer
     than N seconds into ~N-second parts regardless of file size — the
     recorder-output "split mode" (see archiver.reconcile). The upload ceiling
     still applies on its own.

ORDER: convert FIRST, then split. Re-encoding an incompatible file often drops
it under the ceiling on its own (no split needed), and splitting on the final
streamable bytes gives correct chunk sizes. When both apply, the intermediate
converted file is staged hidden, split, then discarded.

ROBUSTNESS CONTRACT: this module never raises for an expected problem. A probe
that fails, an ffmpeg error, a missing AutoSplitter, or a failed integrity
check all return a PrepResult with ok=False and the original left untouched —
the caller quarantines the file (so it is not retried every sweep) rather than
shipping something broken or oversized. A file we don't need to touch
(compatible + within size) is returned as a no-op passthrough.

OUTPUT PLACEMENT: derived files are written NEXT TO the source so the orphaned
ingester's subfolder→album routing keeps working unchanged. Split parts are
the exception — the .individual flag marks them as the chunks of ONE oversize
video; the caller (orphaned/reconcile) stamps every part with a shared
split_group_key so the dispatcher ships them as a single ordered album.
"""

from __future__ import annotations

import bisect
import contextlib
import glob
import hashlib
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import env, ffmpeg, ffprobe, paths
from .files import VIDEO_EXTS
from .platform import filelock as _flock

log = logging.getLogger(__name__)

# ── Tunables (env-overridable so a deployment can adjust without code edits) ──
#
# ARCHIVER_MEDIA_PREP=0            → disable the whole pre-flight (pure passthrough)
# ARCHIVER_TG_MAX_UPLOAD_BYTES=N  → upload ceiling; over it we split (default below)
# ARCHIVER_SPLIT_CHUNK_BYTES=N    → target chunk size when splitting (default 1 GiB)
# ARCHIVER_DELETE_AFTER_SPLIT=0   → keep the original after a successful transform
# AUTOSPLITTER_HOME=/path         → where the AutoSplitter package lives, if not importable


def prep_enabled() -> bool:
    return env.opt_bool("ARCHIVER_MEDIA_PREP", True)


# The real ceiling is NOT the account's 4 GiB file-size cap — it's the upload
# PART-COUNT limit. The uploader (dispatcher.fast_upload) sends fixed 512 KiB
# parts, and Telegram's SaveBigFilePart accepts at most ~8000 parts (the Premium
# "4 GB" tier). 8000 × 512 KiB = 4,194,304,000 B ≈ 3.906 GiB is the largest a
# single shot can carry; a file above it needs ≥8001 parts and Telegram rejects
# the whole upload with FilePartsInvalidError. The old 4 GiB default sat ABOVE
# this wall, so a file in the 3.906–4.0 GiB band converted fine, never tripped
# the split, then died at upload. We default to 8000 parts minus a small margin
# so such files split into ≤1 GiB chunks (which upload trivially) instead.
_PART_SIZE = 512 * 1024          # must track dispatcher.fast_upload.PART_SIZE
_SAFE_MAX_PARTS = 7936           # 8000 server cap − 64-part safety margin


def max_upload_bytes() -> int:
    return env.opt_int(
        "ARCHIVER_TG_MAX_UPLOAD_BYTES", _SAFE_MAX_PARTS * _PART_SIZE, min_value=1)


def split_chunk_bytes() -> int:
    return env.opt_int("ARCHIVER_SPLIT_CHUNK_BYTES", 1 * 1024 ** 3, min_value=1)


def delete_after_split() -> bool:
    return env.opt_bool("ARCHIVER_DELETE_AFTER_SPLIT", True)


DEFAULT_SPLIT_MINUTES = 15.0


def split_seconds_from_minutes(raw: object) -> float | None:
    """Return split interval in seconds from a minutes config value.

    Missing/None -> 15-minute default; exactly 0 -> None (off);
    non-numeric, bool, NaN, infinite or negative -> warn and use the default.
    """
    if raw is None:
        return DEFAULT_SPLIT_MINUTES * 60.0
    if isinstance(raw, bool):
        minutes = math.nan
    else:
        try:
            minutes = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            minutes = math.nan
    if math.isnan(minutes) or math.isinf(minutes) or minutes < 0:
        log.warning("Invalid split_minutes value %r; using default %.0f minutes", raw, DEFAULT_SPLIT_MINUTES)
        return DEFAULT_SPLIT_MINUTES * 60.0
    if minutes == 0:
        return None
    return minutes * 60.0


# These legacy/non-inline containers used to live ONLY here — rescued by
# conversion in the orphaned path but deliberately absent from the canonical
# MEDIA_EXTENSIONS, so the general scanners (reconcile/dedup/sorter) skipped
# them. They are now part of core.files.DOCUMENT_VIDEO_EXTS (hence VIDEO_EXTS),
# so every scanner ingests them and prep still converts them to a streamable
# .mp4. Kept as an (empty) alias only so any external caller importing the name
# doesn't break.
CONVERTIBLE_VIDEO_EXTS: set[str] = set()

# A file is a prep candidate iff it is video by the canonical set. Every
# convertible container is now a member of VIDEO_EXTS.
PREP_VIDEO_EXTS = VIDEO_EXTS | CONVERTIBLE_VIDEO_EXTS

# Telegram streams a video inline only for these. Everything else is converted.
_STREAMABLE_CONTAINERS = {"mp4", "mov", "m4a"}   # ffprobe format_name tokens
_STREAMABLE_VCODECS    = {"h264"}
_STREAMABLE_ACODECS    = {"aac", "mp3", None}    # None → no audio stream

# ffprobe/ffmpeg time caps. Conversions of a many-GB file can be slow, so the
# convert cap is generous; a probe must answer fast or we treat it as "unknown,
# leave it alone".
_PROBE_TIMEOUT_S   = 30.0
_CONVERT_TIMEOUT_S = 6 * 3600.0

# Marker so prep never re-processes its own output (defensive belt-and-braces;
# converted outputs are already compatible so they passthrough anyway).
_PREP_TAG = ".tgprep"
# In-progress suffix; not a media extension, so sweeps never pick up a
# killed conversion's debris.
_TMP_SUFFIX = ".tgtmp"


@dataclass
class PrepResult:
    """Outcome of preparing one file.

    outputs     — files to enqueue. For a no-op this is [original]; for a
                  convert it is [converted]; for a split it is the parts.
    transformed — True when the original was replaced (caller deletes it).
    individual  — True when each output must be its own message (split parts),
                  False when normal subfolder→album grouping applies.
    converted   — True when a FORMAT conversion happened (the original was
                  non-streamable). Distinct from a pure oversize split: it tells
                  the caller the original is a full-quality non-streamable source
                  worth keeping and uploading as a document alongside the
                  streamable copy. False for passthroughs and split-only outputs.
    ok / error  — ok=False means "could not prepare safely"; the original is
                  left on disk and outputs is empty. Caller quarantines.
    busy        — True when ANOTHER worker is already converting/splitting this
                  same source (the per-file prep lock is held). NOT a failure:
                  outputs is empty, ok stays True, the original is untouched, and
                  the caller must simply SKIP the file this cycle and retry next
                  sweep — never quarantine it, never register it raw. This is what
                  stops two workers (recorder sweep + archiver sweep) from
                  re-encoding the same file into the same output at once.
    retry_later — set with ok=False when a split failed or is in backoff: the
                  split's own backoff decides when to retry, so callers must not
                  memoize the failure as permanent.
    """
    outputs:     list[Path]
    transformed: bool       = False
    individual:  bool       = False
    converted:   bool       = False
    ok:          bool       = True
    error:       str | None = None
    busy:        bool       = False
    retry_later: bool       = False
    temps:       list[Path] = field(default_factory=list)  # intermediates to clean

    @classmethod
    def passthrough(cls, path: Path) -> "PrepResult":
        return cls(outputs=[path])

    @classmethod
    def failed(cls, error: str, *, retry_later: bool = False) -> "PrepResult":
        return cls(outputs=[], ok=False, error=error, retry_later=retry_later)

    @classmethod
    def busy_(cls) -> "PrepResult":
        return cls(outputs=[], busy=True)


# ── Probe ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _Probe:
    container: str          # ffprobe format_name (comma list)
    vcodec:    str | None
    acodec:    str | None
    size:      int
    duration:  float        # seconds; 0.0 if unknown


def _probe(path: Path) -> _Probe | None:
    """Container + first video/audio codec + size + duration, or None if the
    file isn't a readable video (ffprobe missing/failed, or no video stream)."""
    data = ffprobe.probe_json(
        path,
        show_entries=("format=format_name,duration,size:"
                      "stream=codec_type,codec_name:stream_disposition=attached_pic"),
        timeout=_PROBE_TIMEOUT_S,
    )
    if data is None:
        return None

    fmt = data.get("format") or {}
    acodec = None
    # Collect every video stream as (is_attached_pic, codec). A cover-art
    # thumbnail (ASF/.wmv, some .mp4/.mkv) is itself a video stream, so the naive
    # "first video stream" both MISREADS the file's real codec and — via the
    # matching -map 0:V:0 in the convert step — would encode the thumbnail
    # instead of the content. Prefer a real (non-attached-pic) stream; fall back
    # to the first video only if every video stream is an attached picture.
    video_codecs: list[tuple[bool, str | None]] = []
    for s in data.get("streams") or []:
        kind = s.get("codec_type")
        if kind == "video":
            attached = bool((s.get("disposition") or {}).get("attached_pic"))
            video_codecs.append(
                (attached, (s.get("codec_name") or "").lower() or None))
        elif kind == "audio" and acodec is None:
            acodec = (s.get("codec_name") or "").lower() or None
    if not video_codecs:
        return None  # audio-only / image / not a video we should touch
    real = [c for attached, c in video_codecs if not attached]
    vcodec = real[0] if real else video_codecs[0][1]

    try:
        size = int(fmt.get("size") or path.stat().st_size)
    except (ValueError, OSError):
        size = -1
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    return _Probe(
        container=(fmt.get("format_name") or "").lower(),
        vcodec=vcodec, acodec=acodec, size=size, duration=duration,
    )


def _is_streamable(p: _Probe) -> bool:
    container_ok = any(tok in _STREAMABLE_CONTAINERS
                       for tok in p.container.split(","))
    return (
        container_ok
        and p.vcodec in _STREAMABLE_VCODECS
        and p.acodec in _STREAMABLE_ACODECS
    )


def _codecs_copyable(p: _Probe) -> bool:
    """Codecs are already Telegram-friendly; only the container is wrong, so a
    lossless remux (stream copy into mp4) suffices."""
    return p.vcodec in _STREAMABLE_VCODECS and p.acodec in _STREAMABLE_ACODECS


# ── Convert ───────────────────────────────────────────────────────────────────

def _run_ffmpeg(cmd: list[str], what: str) -> bool:
    return ffmpeg.run_ffmpeg(cmd, what=what, timeout=_CONVERT_TIMEOUT_S)


def _run_ffmpeg_remux(cmd: list[str], what: str) -> bool:
    ok, stderr = ffmpeg.run_ffmpeg_with_stderr(cmd, what=what, timeout=_CONVERT_TIMEOUT_S)
    if not ok:
        return False
    # If the remux succeeded but the timestamps were severely broken (typical for
    # reconnected live streams), the resulting MP4 will be unwatchable on Telegram.
    # Reject it so it falls back to a re-encode, which rebuilds timestamps.
    if "Non-monotonous DTS" in stderr or "timestamp discontinuity" in stderr:
        log.warning("media_prep: %s produced discontinuous timestamps — rejecting for re-encode", what)
        return False
    return True


def _remux_cmd(src: Path, dst: Path) -> list[str]:
    return ["ffmpeg", "-y", "-v", "warning", "-i", str(src),
            "-map", "0:V:0", "-map", "0:a:0?",
            "-c", "copy", "-movflags", "+faststart",
            "-f", "mp4", str(dst)]


def _reencode_cmd(src: Path, dst: Path) -> list[str]:
    # -fflags +genpts rebuilds presentation timestamps from a source whose own
    # are missing/irregular (chiefly a live-recorded .mkv), so the output mp4
    # carries a real duration instead of a 0-length moov.
    return ["ffmpeg", "-y", "-v", "error", "-fflags", "+genpts", "-i", str(src),
            "-map", "0:V:0", "-map", "0:a:0?",
            "-c:v", "libx264", "-crf", "18", "-preset", "medium",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "256k",
            "-movflags", "+faststart",
            "-f", "mp4", str(dst)]


def _accept(p: _Probe, dst: Path, mode: str, src_name: str) -> bool:
    """Integrity gate for a freshly produced `dst`: a non-empty, readable,
    streamable mp4 with a POSITIVE duration of (about) the source length. A
    remux must match closely; a re-encode can drift slightly. Returns False
    (caller discards) on any failure; never unlinks."""
    try:
        if not dst.exists() or dst.stat().st_size == 0:
            return False
    except OSError:
        return False
    out = _probe(dst)
    if out is None or not _is_streamable(out):
        log.warning("media_prep: %s of %s produced a non-streamable file",
                    mode, src_name)
        return False
    # A 0-duration output is the silent-failure case that motivated this gate:
    # a stream-copy of a timestamp-less .mkv yields an mp4 that plays in tolerant
    # local players but reads as 0:00 on Telegram. The source duration is often
    # unknown (0) for such files, so this MUST be checked independently of the
    # tolerance comparison below — never gate it behind p.duration > 0.
    if out.duration <= 0:
        log.warning("media_prep: %s of %s produced a 0-duration file — "
                    "discarding", mode, src_name)
        return False
    if p.duration > 0:
        tol = max(2.0, p.duration * 0.02)
        if abs(out.duration - p.duration) > tol:
            log.warning("media_prep: %s of %s changed duration %.1fs→%.1fs "
                        "(>%.1fs) — discarding", mode, src_name,
                        p.duration, out.duration, tol)
            return False
    return True


def _convert(src: Path, p: _Probe) -> Path | None:
    """Produce a streamable mp4 next to `src`. Lossless remux when the codecs
    already pass; otherwise a visually-lossless libx264/aac re-encode. Output
    is written to a temporary in-progress file and atomically renamed onto a
    hidden staged path after validation. Returns the hidden staged path (sweeps
    skip dotfiles, so a kill at any point never leaves a sweep-visible copy;
    the visible name is staged.name minus its leading dot), or None on failure
    (output cleaned up)."""
    # Prefer a clean "<stem>.mp4" so the UPLOADED filename carries no internal
    # marker — the output path is what every send path names the Telegram file
    # after. Fall back to the "<stem>.tgprep.mp4" tag (and numbered variants if
    # that is also taken) only when a candidate would clobber bytes we don't
    # own: the source itself (an incompatible-codec .mp4), a pre-existing file,
    # or pre-existing "<stem>_part*" split siblings. The tag stays a defensive
    # last resort, not the default, so it never reaches Telegram in the common
    # case.
    def _is_free(cand: Path) -> bool:
        return (cand != src
                and not cand.exists()
                and not any(src.parent.glob(f"{glob.escape(cand.stem)}_part*")))

    dst = src.with_name(f"{src.stem}.mp4")
    if not _is_free(dst):
        dst = src.with_name(f"{src.stem}{_PREP_TAG}.mp4")
        n = 2
        while not _is_free(dst):
            dst = src.with_name(f"{src.stem}{_PREP_TAG}.{n}.mp4")
            n += 1
    work = dst.with_name("." + dst.name)
    tmp = work.with_name(f"{work.name}{_TMP_SUFFIX}")

    def _publish(mode: str) -> Path | None:
        try:
            os.replace(tmp, work)
        except OSError as e:
            log.warning("media_prep: could not publish %s → %s: %s",
                        tmp.name, work.name, e)
            _unlink(tmp)
            return None
        log.info("media_prep: %s %s → %s (%.2f GB)", mode, src.name, work.name,
                 work.stat().st_size / 1e9)
        return work

    # A lossless remux is preferred whenever the codecs already pass, but a
    # stream-copy CANNOT repair a source with missing/irregular timestamps — it
    # can produce a 0-duration mp4 that fails _accept. When the cheap remux is
    # unusable, fall back to a full re-encode, which rebuilds timestamps and
    # durations from decoded frames. (-c copy ignores -fflags +genpts, so the
    # re-encode is the only path that actually fixes such a source.)
    if _codecs_copyable(p):
        if (_run_ffmpeg_remux(_remux_cmd(src, tmp), what=f"remux {src.name}")
                and _accept(p, tmp, "remux", src.name)):
            return _publish("remux")
        _unlink(tmp)
        log.info("media_prep: remux of %s unusable — re-encoding", src.name)

    if (_run_ffmpeg(_reencode_cmd(src, tmp), what=f"re-encode {src.name}")
            and _accept(p, tmp, "re-encode", src.name)):
        return _publish("re-encode")

    _unlink(tmp)
    return None


def _unhide(staged: Path) -> Path | None:
    """Atomically reveal a hidden staged file by stripping its leading dot."""
    dst = staged.with_name(staged.name[1:])
    if dst.exists():
        log.warning("media_prep: could not publish %s → %s: %s",
                    staged.name, dst.name, "destination already exists")
        _unlink(staged)
        return None
    try:
        os.replace(staged, dst)
    except OSError as e:
        log.warning("media_prep: could not publish %s → %s: %s",
                    staged.name, dst.name, e)
        _unlink(staged)
        return None
    return dst


def streamable_temp(path: Path) -> Path | None:
    """Send-time safety net: if `path` is a video Telegram can't stream inline
    (wrong container and/or codec), produce a streamable .mp4 next to it and
    return that temp path; otherwise return None.

    Returns None for the common cases that need no work — a probe failure (not
    a readable video: image, audio-only, ffprobe missing), an already-streamable
    video, or a conversion that fails — so the caller simply sends the original.
    The caller owns the returned temp and must unlink it after sending. The temp
    is a dotfile so a killed send never leaves a sweep-visible copy, and the
    upload is named via clean_upload_name.

    Unlike prepare(), this never splits: it is a last-line guard for producers
    that bypass ingest-time prep (chiefly the recorder, whose remux is allowed
    to fall back to the raw container so a recording is never lost). Oversize
    handling stays prepare()'s job; a too-large remux fails to send exactly as
    the raw file would have, which is no worse than the status quo."""
    if not prep_enabled():
        return None
    # Extension gate, matching prepare(). WITHOUT it a still image (.jpg/.webp)
    # slips through: ffprobe reports a single-frame mjpeg/png "video" stream, so
    # _is_streamable says False and we'd "re-encode" the photo into a 0-second
    # h264 .mp4 Telegram can't play. Only real video containers are candidates.
    if path.suffix.lower() not in PREP_VIDEO_EXTS:
        return None
    p = _probe(path)
    if p is None or _is_streamable(p):
        return None
    return _convert(path, p)


def clean_upload_name(path: "str | Path") -> str:
    """The basename to show on Telegram, with the internal '.tgprep' marker
    stripped. _convert stores its output as '<stem>.tgprep.mp4' whenever the
    clean '<stem>.mp4' would clobber bytes we don't own — chiefly an
    incompatible-codec .mp4 source (clean name == source) or a pre-existing
    sibling. That on-disk tag is fine, but it must NEVER reach the upload, so
    every send path names the Telegram file after this. Idempotent for names
    that already carry no tag. Send-time temps are hidden dotfiles; queued files
    never are (sweeps skip dotfiles)."""
    name = Path(path).name
    tag = f"{_PREP_TAG}."
    cleaned = name.replace(tag, ".", 1) if tag in name else name
    return cleaned[1:] if cleaned.startswith(".") else cleaned


def clean_upload_stem(path: "str | Path") -> str:
    """The display STEM (no extension) with the internal '.tgprep' marker
    stripped — for captions that list filenames (orphaned-folder batches, split
    albums). Path(...).stem alone leaves the tag visible (a '<stem>.tgprep.mp4'
    file stems to '<stem>.tgprep'), leaking the internal marker into the message;
    this is the caption-side companion to clean_upload_name (which keeps the
    extension for the file's display name)."""
    return Path(clean_upload_name(path)).stem


def is_nonstreamable_video(path: Path) -> bool:
    """True when `path` is a readable video Telegram CAN'T stream inline (wrong
    container/codec). Used by producers that deliberately ship a non-streamable
    file as-is (a .mkv kept as a full-quality document alongside its .mp4
    preview): such a file should go up as a downloadable DOCUMENT, not as a
    half-broken streaming video that just duplicates its own preview.

    False for non-videos (images/audio/probe failure) and already-streamable
    videos — those keep the normal streaming-video send path."""
    # Extension gate, matching prepare()/streamable_temp: a still image probes as
    # a single-frame mjpeg/png "video", which would otherwise be misreported here
    # as a non-streamable video and shipped as a document.
    if path.suffix.lower() not in PREP_VIDEO_EXTS:
        return False
    p = _probe(path)
    return p is not None and not _is_streamable(p)


# ── Split (AutoSplitter) ──────────────────────────────────────────────────────
#
# AutoSplitter ships two ways and we support both. Typically it is installed
# stand-alone (uv tool → its own isolated interpreter), so it CANNOT be imported
# into this process; we drive its CLI as a subprocess. If it instead happens to
# be importable in this same venv (editable install / sibling checkout on the
# path) we call run_split() in-process to skip the subprocess hop. Either way a
# missing AutoSplitter degrades to "can't split" — never a crash.

_run_split_cache: "object | None" = None
_cli_cache: "str | None | bool" = None


def _load_run_split():
    """Return an importable AutoSplitter run_split(), or None. Tried first; the
    CLI is the fallback when AutoSplitter lives in its own (e.g. uv tool) venv."""
    global _run_split_cache
    if _run_split_cache is not None:
        return None if _run_split_cache is False else _run_split_cache
    try:
        from autosplitter.splitter import run_split  # type: ignore
        _run_split_cache = run_split
        return run_split
    except ImportError:
        pass
    # Sibling source checkout on the path (dev convenience).
    candidates = []
    home = os.environ.get("AUTOSPLITTER_HOME")
    if home:
        candidates.append(Path(home))
    candidates.append(Path(__file__).resolve().parents[3] / "autosplitter")
    for cand in candidates:
        if (cand / "autosplitter" / "splitter.py").exists():
            sys.path.insert(0, str(cand))
            try:
                from autosplitter.splitter import run_split  # type: ignore
                _run_split_cache = run_split
                return run_split
            except ImportError:
                continue
    _run_split_cache = False
    return None


def _find_cli() -> str | None:
    """The AutoSplitter CLI executable (AUTOSPLITTER_BIN override, else on PATH),
    or None if it isn't installed."""
    global _cli_cache
    if _cli_cache is not None:
        return None if _cli_cache is False else _cli_cache
    cli = os.environ.get("AUTOSPLITTER_BIN") or shutil.which("autosplitter")
    _cli_cache = cli or False
    return cli


def _splitter_available() -> bool:
    return _load_run_split() is not None or _find_cli() is not None


def _segment_parts(src: Path) -> list[Path]:
    """Read AutoSplitter's <stem>_segments.txt to learn the exact part files it
    wrote (basenames, one per line), resolved against src's directory."""
    listing = src.parent / f"{src.stem}_segments.txt"
    try:
        lines = listing.read_text().splitlines()
    except OSError:
        return []
    return [src.parent / ln.strip() for ln in lines if ln.strip()]


def _published_parts(src: Path) -> frozenset[Path]:
    """Existing non-hidden <stem>_partNNN*<ext> files beside src."""
    stem = glob.escape(src.stem)
    ext = glob.escape(src.suffix)
    return frozenset(src.parent.glob(f"{stem}_part[0-9][0-9][0-9]*{ext}"))


def _cleanup_split_debris(src: Path, keep: frozenset[Path] = frozenset()) -> None:
    """Remove a failed split's partial parts + segment list so a retry (or the
    next sweep) starts clean and nothing half-written gets enqueued. Paths in
    `keep` are spared so pre-existing published parts survive."""
    stem = glob.escape(src.stem)
    ext = glob.escape(src.suffix)
    # Published parts and AutoSplitter's hidden in-progress parts alike.
    for pattern in (f"{stem}_part[0-9][0-9][0-9]*{ext}",
                    f".{stem}_part[0-9][0-9][0-9]*{ext}"):
        for stray in src.parent.glob(pattern):
            if stray in keep:
                continue
            _unlink(stray)
    _unlink(src.parent / f"{src.stem}_segments.txt")
    _unlink(src.parent / f".{src.stem}_segments.txt")


_KEYFRAME_SCAN_TIMEOUT_S = 600  # ffprobe keyframe scan timeout; a 4 h file scans in ~10 s
_KEYFRAME_JUMP_S = 30.0  # a keyframe this much later than the previous one starts a new group
_MIN_GROUP_S = 30.0  # shorter size groups merge into the group before them
_MIN_TAIL_FRACTION = 0.05  # no duration cut closer than step_s * this to a group's end
_MAX_CUT_SHIFT_S = 60.0  # a periodic cut moves at most this much later to open on its group's size


def _keyframes(path: Path) -> list[tuple[float, int, int]] | None:
    """(pts_seconds, width, height) for each keyframe of the first video stream,
    in ffprobe's order. None if the probe fails or finds no usable keyframes."""
    data = ffprobe.probe_json(
        path,
        show_entries="frame=pts_time,width,height",
        select_streams="v:0",
        skip_frame="nokey",
        timeout=_KEYFRAME_SCAN_TIMEOUT_S,
    )
    if not data:
        return None
    frames = data.get("frames")
    if not frames:
        return None
    out: list[tuple[float, int, int]] = []
    for frame in frames:
        try:
            pts = float(frame["pts_time"])
            width = int(frame["width"])
            height = int(frame["height"])
        except (KeyError, TypeError, ValueError):
            continue
        out.append((pts, width, height))
    return out or None


def _has_extradata_switch(path: Path) -> bool:
    """True if the first video stream has a "New Extradata" packet side data
    entry; a failed probe counts as False."""
    data = ffprobe.probe_json(
        path,
        show_entries="packet_side_data=side_data_type",
        select_streams="v:0",
        timeout=_KEYFRAME_SCAN_TIMEOUT_S,
    )
    if not data:
        return False
    packets = data.get("packets")
    if not packets:
        return False
    for packet in packets:
        for entry in packet.get("side_data_list") or ():
            if entry.get("side_data_type") == "New Extradata":
                return True
    return False


@dataclass(frozen=True)
class _SizeGroup:
    start: float
    last: float
    width: int
    height: int


def _size_groups(keyframes: list[tuple[float, int, int]]) -> list[_SizeGroup]:
    """Group consecutive same-size keyframes into segments, each cut at its
    first keyframe. A run of exactly one keyframe is a switch "blip": it joins
    the group before it when one exists and no timestamp jump separates them.
    Otherwise (at the file start or right after a jump) it becomes its own
    group with its own size, so it never opens a longer group of another size
    and forces that whole part to draw at the wrong size. A following blip
    extends that group by the same rule. A timestamp jump always forces a new
    group even when the size is unchanged."""
    if not keyframes:
        return []

    # Runs break on a size change or a timestamp jump; each run remembers
    # whether a jump (or the file start) precedes it.
    runs: list[tuple[bool, list[tuple[float, int, int]]]] = []
    prev: tuple[float, int, int] | None = None
    for kf in keyframes:
        jumped = prev is None or kf[0] - prev[0] > _KEYFRAME_JUMP_S
        if runs and not jumped and kf[1:] == prev[1:]:
            runs[-1][1].append(kf)
        else:
            runs.append((jumped, [kf]))
        prev = kf

    groups: list[_SizeGroup] = []
    for jumped, run in runs:
        start, width, height = run[0]
        last = run[-1][0]
        joinable = bool(groups) and not jumped
        if len(run) == 1 and joinable:
            # Blip: extend the group before it; with none (file start or
            # after a jump) it falls through to become its own group, so it
            # never opens a longer group of another size.
            g = groups[-1]
            groups[-1] = _SizeGroup(g.start, last, g.width, g.height)
        elif joinable and (groups[-1].width, groups[-1].height) == (width, height):
            g = groups[-1]
            groups[-1] = _SizeGroup(g.start, last, g.width, g.height)
        else:
            groups.append(_SizeGroup(start, last, width, height))
    return groups


def _merge_short_groups(groups: list[_SizeGroup]) -> list[_SizeGroup]:
    """Merge groups shorter than _MIN_GROUP_S into the previous group when no
    jump separates them. Never merges forward, so a short group cannot open a
    longer group of another size and distort frames after it; with no previous
    neighbour it stays as it is. Coalesces adjacent same-size groups without a
    jump after merging, repeating until no short group can merge."""
    out = list(groups)
    while True:
        for i, g in enumerate(out):
            has_next = i + 1 < len(out) and out[i + 1].start - g.last <= _KEYFRAME_JUMP_S
            length = (out[i + 1].start if has_next else g.last) - g.start
            if length >= _MIN_GROUP_S:
                continue
            if i > 0 and g.start - out[i - 1].last <= _KEYFRAME_JUMP_S:
                n = out[i - 1]
                out[i - 1 : i + 1] = [
                    _SizeGroup(min(n.start, g.start), max(n.last, g.last), n.width, n.height)
                ]
            else:
                # Never merge forward: a short group must not open the next part.
                continue
            coalesced: list[_SizeGroup] = [out[0]]
            for item in out[1:]:
                prev = coalesced[-1]
                if ((prev.width, prev.height) == (item.width, item.height)
                        and item.start - prev.last <= _KEYFRAME_JUMP_S):
                    coalesced[-1] = _SizeGroup(prev.start, max(prev.last, item.last),
                                               prev.width, prev.height)
                else:
                    coalesced.append(item)
            out = coalesced
            break
        else:
            break
    return out


def _settle_cut(cut: float, g: _SizeGroup, own: list[tuple[float, int, int]],
                opening: int, tail: float) -> float | None:
    """Adjust a periodic cut to open on the group's size, or return None to drop it."""
    _, w, h = own[opening]
    if (w, h) == (g.width, g.height):
        return cut
    nxt = next(
        (j for j in range(opening + 1, len(own))
         if (own[j][1], own[j][2]) == (g.width, g.height)),
        None,
    )
    if nxt is None:
        return None if g.last - cut <= _MAX_CUT_SHIFT_S else cut
    shifted = (own[nxt - 1][0] + own[nxt][0]) / 2
    if shifted - cut > _MAX_CUT_SHIFT_S:
        return cut
    if shifted >= g.last - tail:
        return None
    return shifted


def _cut_times(groups: list[_SizeGroup], step_s: float,
               keyframes: list[tuple[float, int, int]]) -> list[float]:
    """Ascending cut times: the midpoint between each group's last keyframe
    and the next group's start keyframe (the segment muxer measures cut
    times from the file's first timestamp, not 0, so cutting at start can
    miss the keyframe and land one late), plus periodic cuts inside each
    group kept away from its end. A periodic cut that would open a part on
    another size moves later (at most _MAX_CUT_SHIFT_S) or is dropped,
    because the part would be drawn distorted."""
    if not groups:
        return []
    cuts: list[float] = [
        (prev.last + g.start) / 2 for prev, g in zip(groups, groups[1:])
    ]
    if step_s > 0:
        tail = step_s * _MIN_TAIL_FRACTION
        stamps = [k[0] for k in keyframes]
        for g in groups:
            lo = bisect.bisect_left(stamps, g.start)
            hi = bisect.bisect_right(stamps, g.last)
            own = keyframes[lo:hi]
            own_stamps = stamps[lo:hi]
            last_op = -1
            k = 1
            t = g.start + step_s
            while t < g.last - tail:
                cut = t
                k += 1
                t = g.start + k * step_s
                opening = bisect.bisect_left(own_stamps, cut)
                if opening >= len(own):
                    cuts.append(cut)
                    continue
                final = _settle_cut(cut, g, own, opening, tail)
                if final is None:
                    continue
                op = (bisect.bisect_left(own_stamps, final)
                      if final != cut else opening)
                if op == last_op:
                    continue
                last_op = op
                cuts.append(final)
    cuts.sort()
    return cuts


def _plan_cuts(src: Path, size: int, duration: float,
               split_seconds: float | None, ceiling: int) -> list[float] | None:
    """Cut plan for a recording: size/switch groups plus periodic cuts inside
    them. Short groups merge into the group before them; split_seconds None/<=0 does a
    size-only split. Returns None when the keyframe scan fails (caller keeps
    the old duration-split decision). In recorder split mode, a file within
    ceiling that needs no cut but changes extradata midway gets one cut past
    the end so it is rewritten as a single part."""
    keyframes = _keyframes(src)
    if keyframes is None:
        return None
    if split_seconds is not None and split_seconds > 0:
        step = split_seconds
        if duration > 0 and size > 0 and size * split_seconds / duration > ceiling:
            step = duration * split_chunk_bytes() / size
    else:
        step = duration * split_chunk_bytes() / size if duration > 0 and size > 0 else 0.0
    groups = _merge_short_groups(_size_groups(keyframes))
    cuts = _cut_times(groups, step, keyframes)
    if len(groups) > 1:
        log.info("media_prep: %s has %d size group(s) → %d part(s)",
                 src.name, len(groups), len(cuts) + 1)
    if (split_seconds is not None and split_seconds > 0
            and not cuts and 0 < size <= ceiling
            and _has_extradata_switch(src)):
        end = max(duration, *(k[0] for k in keyframes))
        log.info("media_prep: %s changes extradata midway → 1 rewritten part", src.name)
        return [end + 60.0]
    return cuts


_SAMPLE_POSITIONS = (0.25, 0.5, 0.75)  # fractions of duration
_SAMPLE_FRAMES    = 20                 # frames decoded per sample
_BAR_HEIGHT_FRAC  = 0.9                # content height <= this * frame height → barred
_SAMPLE_TIMEOUT_S = 60.0
_LABEL_BUDGET_S   = 300.0              # caps total cropdetect time across all parts


def _has_bars(path: Path, deadline: float | None = None) -> bool | None:
    """True/False for dark letterbox bars, or None when undeterminable."""
    info = ffprobe.probe_json(
        path, show_entries="stream=height", select_streams="v:0",
        timeout=_PROBE_TIMEOUT_S)
    try:
        frame_h = int(info["streams"][0]["height"])
    except (TypeError, KeyError, IndexError, ValueError):
        return None
    probe = _probe(path)
    duration = probe.duration if probe else 0.0
    if frame_h <= 0 or duration <= 0:
        return None
    parsed: list[int] = []
    for pos in _SAMPLE_POSITIONS:
        timeout = _SAMPLE_TIMEOUT_S
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            timeout = min(_SAMPLE_TIMEOUT_S, remaining)
        cmd = [
            "ffmpeg", "-v", "info", "-nostdin",
            "-ss", f"{duration * pos:.3f}", "-i", str(path),
            "-frames:v", str(_SAMPLE_FRAMES),
            "-vf", "cropdetect=limit=24:round=2:reset=0",
            "-f", "null", "-",
        ]
        ok, stderr = ffmpeg.run_ffmpeg_with_stderr(
            cmd, what="cropdetect", timeout=timeout)
        if not ok:
            continue
        last_h: int | None = None
        for line in stderr.splitlines():
            idx = line.find("crop=")
            if idx < 0:
                continue
            parts = line[idx + 5:].split(":", 2)
            if len(parts) < 2:
                continue
            try:
                last_h = int(parts[1])
            except ValueError:
                continue
        if last_h is not None and last_h > 0:
            parsed.append(last_h)
    if not parsed:
        return None
    threshold = _BAR_HEIGHT_FRAC * frame_h
    barred = sum(1 for h in parsed if h <= threshold)
    return barred * 2 > len(parsed)


DUET_LABELS = ("duet", "solo")  # labels duet_labels emits, parsed back from captions by dispatcher


def duet_labels(parts: list[Path]) -> list[str]:
    """Label each part "duet" (dark bars), "solo", or "" (unknown); [] if none barred."""
    deadline = time.monotonic() + _LABEL_BUDGET_S
    labels: list[str] = []
    for part in parts:
        if time.monotonic() >= deadline:
            labels.append("")
            continue
        verdict = _has_bars(part, deadline)
        if verdict is None:
            log.warning("media_prep: could not determine bar state for %s",
                        part.name)
            labels.append("")
        else:
            labels.append("duet" if verdict else "solo")
    if "duet" not in labels:
        return []
    return labels


def _split(src: Path, chunk_bytes: int | None = None,
           cut_times: list[float] | None = None) -> list[Path] | None:
    """Split `src` into <=chunk-size parts beside it via AutoSplitter. Returns
    the verified part paths, or None on any failure (no parts trusted).

    `chunk_bytes` overrides the default target part size (split_chunk_bytes);
    used when a caller drives a smaller split trigger (recorder split mode).
    `cut_times` (when non-empty) is passed to the in-process splitter so parts
    cut at the planned keyframes; a CLI-only fallback cannot cut at times and
    falls back to today's size split, logging one warning."""
    target_gib = (chunk_bytes if chunk_bytes is not None
                  else split_chunk_bytes()) / (1024 ** 3)

    run_split = _load_run_split()
    if run_split is not None:
        return _split_in_process(run_split, src, target_gib, cut_times)

    cli = _find_cli()
    if cli is not None:
        if cut_times:
            log.warning("media_prep: CLI splitter cannot use the cut plan for "
                        "%s — ignoring it and doing the size split", src.name)
        return _split_via_cli(cli, src, target_gib)

    log.error("media_prep: AutoSplitter not found (import or CLI; set "
              "AUTOSPLITTER_BIN/AUTOSPLITTER_HOME) — cannot split oversized files")
    return None


def _split_in_process(run_split, src: Path, target_gib: float,
                      cut_times: list[float] | None = None) -> list[Path] | None:
    published = _published_parts(src)
    try:
        result = run_split(
            input_path=str(src),
            target_size_gb=target_gib,
            output_dir=str(src.parent),
            **({"cut_times": cut_times} if cut_times else {}),
        )
    except Exception as e:   # AutoSplitter raises ValueError/RuntimeError
        log.warning("media_prep: AutoSplitter failed on %s: %s", src.name, e)
        _cleanup_split_debris(src, keep=published)
        return None
    if not result.integrity_ok or not result.parts:
        log.warning("media_prep: AutoSplitter integrity check FAILED on %s — "
                    "discarding parts", src.name)
        _cleanup_split_debris(src, keep=published)
        return None
    _unlink(src.parent / f"{src.stem}_segments.txt")
    if cut_times:
        log.info("media_prep: split %s → %d part(s) at %d cut point(s)",
                 src.name, len(result.parts), len(cut_times))
    else:
        log.info("media_prep: split %s → %d part(s) of <=%.2f GiB",
                 src.name, len(result.parts), target_gib)
    return [Path(p) for p in result.parts]


def _split_via_cli(cli: str, src: Path, target_gib: float) -> list[Path] | None:
    """Run the AutoSplitter CLI in single-file mode. Exit 0 means it both split
    and passed its own integrity check; exit 2 is an integrity failure. We learn
    the parts from the segment-list it writes, then verify they exist."""
    # AutoSplitter's CLI auto-classifies the positional arg as file-vs-folder and
    # always writes parts NEXT TO the source (no --output flag); for a file that
    # is src.parent, exactly where _segment_parts() looks. (The in-process
    # run_split still takes an explicit output_dir; only the CLI dropped it.)
    # We deliberately do NOT pass --remove-original: media_prep owns retiring the
    # source after its outputs are registered, so the split must leave it in place.
    published = _published_parts(src)
    cmd = [
        cli, str(src),
        "--size", repr(target_gib), "--size-unit", "GiB",
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=_CONVERT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("media_prep: AutoSplitter CLI failed on %s: %s", src.name, e)
        _cleanup_split_debris(src, keep=published)
        return None
    if r.returncode != 0:
        log.warning("media_prep: AutoSplitter CLI rc=%d on %s (integrity?): %s",
                    r.returncode, src.name, (r.stderr or "").strip()[:300])
        _cleanup_split_debris(src, keep=published)
        return None
    parts = _segment_parts(src)
    if not parts or not all(p.exists() and p.stat().st_size > 0 for p in parts):
        log.warning("media_prep: AutoSplitter CLI produced no usable parts for "
                    "%s — discarding", src.name)
        _cleanup_split_debris(src, keep=published)
        return None
    _unlink(src.parent / f"{src.stem}_segments.txt")
    log.info("media_prep: split %s → %d part(s) of <=%.2f GiB (cli)",
             src.name, len(parts), target_gib)
    return parts


# ── Orchestrator ──────────────────────────────────────────────────────────────

def _prep_key(src: Path) -> str:
    return hashlib.sha1(str(src.resolve()).encode("utf-8", "surrogatepass")).hexdigest()[:16]


@contextlib.contextmanager
def _prep_lock(src: Path):
    """Cross-process exclusive lock for preparing ONE source file. Yields True if
    we acquired it, False if another worker already holds it (is converting the
    same file right now).

    Why this exists: recorder and archiver BOTH run an ingest sweep over the same
    record folder, and a large HEVC re-encode takes far longer than the 180s
    sweep interval — so without serialization the next sweep (in either worker)
    launches a SECOND ffmpeg on the same source, writing the SAME deterministic
    '<stem>.mp4'/'.tgprep.mp4' output. They clobber each other, neither ever
    produces an acceptable file, the source is never registered, and the loop
    repeats forever at 2×CPU. The per-worker InstanceLock can't help: recorder
    and archiver are DIFFERENT named singletons. The contended resource is the
    FILE, so the lock is keyed on the file.

    flock (not a PID file) so the kernel frees it if the holder crashes/SIGKILLs —
    no stale-lock wedge. Non-blocking: a busy file is skipped this cycle and
    retried next sweep, never queued behind a multi-minute encode.
    The lock file name is a hash of the resolved source path (paths can contain
    spaces / arbitrary chars; a hash is a safe fixed-width filename)."""
    key = _prep_key(src)
    lock_path = paths.locks_dir() / f"prep-{key}.lock"
    handle = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+", encoding="utf-8")
        if not _flock.try_acquire_exclusive(handle):
            handle.close()
            yield False
            return
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()} {src.name}\n")
        handle.flush()
        yield True
    finally:
        if handle is not None and not handle.closed:
            try:
                _flock.release(handle)
            finally:
                handle.close()
            # The lock file is deliberately left in place: unlinking would
            # split future lockers across two inodes.


_SPLIT_BACKOFF_BASE_S = 15 * 60       # first retry delay after a failed split
_SPLIT_BACKOFF_MAX_S = 24 * 3600      # cap; the delay doubles per failure
_SPLIT_BACKOFF_PRUNE_S = 7 * 24 * 3600  # prune stale files 7 days past `until`


def _source_sig(src: Path) -> list[int] | None:
    try:
        st = src.stat()
    except OSError:
        return None
    return [st.st_size, st.st_mtime_ns]


def _source_changed(src: Path, sig: list[int] | None) -> bool:
    """True if src disappeared or changed since sig was taken before the lock,
    meaning another worker already processed or replaced it."""
    return sig is None or _source_sig(src) != sig


def _split_backoff_path(src: Path) -> Path:
    return paths.locks_dir() / f"prep-{_prep_key(src)}.backoff"


def _split_backoff_state(src: Path) -> dict | None:
    """Backoff state for src's CURRENT bytes, or None (no failure, or the file changed since)."""
    sig = _source_sig(src)
    if sig is None:
        return None
    try:
        data = json.loads(_split_backoff_path(src).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("sig") != sig:
        return None
    return data


def split_backoff_wait(src: Path) -> float:
    """Seconds until a failed split of src may be retried; 0 when free."""
    state = _split_backoff_state(src)
    if state is None:
        return 0.0
    try:
        until = float(state.get("until", 0))
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, until - time.time())


def _prune_split_backoffs() -> None:
    cutoff = time.time() - _SPLIT_BACKOFF_PRUNE_S
    try:
        entries = list(paths.locks_dir().glob("prep-*.backoff"))
    except OSError:
        return
    for p in entries:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            stale = not isinstance(data, dict) or float(data["until"]) < cutoff
        except (OSError, ValueError, KeyError, TypeError):
            stale = True
        if stale:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def _record_split_failure(src: Path) -> None:
    _prune_split_backoffs()
    state = _split_backoff_state(src)
    raw_failures = state.get("failures", 0) if state is not None else 0
    prior = raw_failures if isinstance(raw_failures, int) and not isinstance(raw_failures, bool) else 0
    failures = max(0, prior) + 1
    sig = _source_sig(src)
    if sig is None:
        return
    delay = min(_SPLIT_BACKOFF_BASE_S * 2 ** (failures - 1), _SPLIT_BACKOFF_MAX_S)
    payload = {
        "sig": sig,
        "failures": failures,
        "until": time.time() + delay,
    }
    backoff_path = _split_backoff_path(src)
    try:
        backoff_path.parent.mkdir(parents=True, exist_ok=True)
        backoff_path.write_text(json.dumps(payload), encoding="utf-8")
    except OSError as e:
        log.warning("media_prep: could not write split backoff for %s: %s", src.name, e)
        return
    log.warning("media_prep: split of %s failed %d time(s); next try in %d min",
                src.name, failures, delay // 60)


def _clear_split_backoff(src: Path) -> None:
    try:
        _split_backoff_path(src).unlink(missing_ok=True)
    except OSError:
        pass


def prepare(path: Path, *, split_seconds: float | None = None) -> PrepResult:
    """Prepare one file for Telegram. See module docstring for the contract.

    `split_seconds` (optional) enables recorder "split mode": every probed
    recording longer than N seconds is cut into parts of ~N seconds each,
    regardless of file size. The ~3.9 GiB upload ceiling still applies on its
    own — a part never exceeds it. None or <=0 disables duration splitting
    (ceiling-only split with default chunk sizes).

    Never raises. Cleans up its own intermediate files before returning; the
    caller is responsible only for deleting the ORIGINAL when .transformed."""
    if not prep_enabled():
        return PrepResult.passthrough(path)
    if path.suffix.lower() not in PREP_VIDEO_EXTS:
        return PrepResult.passthrough(path)        # images / non-video untouched

    sig = _source_sig(path)
    ceiling = max_upload_bytes()
    chunk_target = split_chunk_bytes()

    probe = _probe(path)
    if probe is None:
        # Unreadable or not actually a video. Leave it to the normal ingest path
        # (it will hash/skip as today). Not our failure to own — and crucially the
        # recorder's raw-fallback contract DEPENDS on this: a non-streamable or
        # not-yet-probeable recording is enqueued RAW and the dispatcher's
        # send-time streamable net converts it at upload, so a recording is never
        # lost. Refusing here would strand legitimate raw recordings. The
        # incomplete-file case that wedged the queue is caught upstream by the
        # ingest layer's stabilize-before-prep gate (register_media, orphaned, and
        # reconcile all is_stable() first), so a half-written file never reaches
        # prep to be passthrough-registered raw.
        #
        # ONE exception to the raw fallback: the upload ceiling needs NO probe —
        # st_size alone decides. Passing an over-ceiling file through raw
        # enqueues a guaranteed FilePartsInvalid (Telegram hard-rejects >8000
        # parts), which quarantines only after uploading the whole multi-GB file
        # per attempt. Try a split (AutoSplitter runs its own integrity check);
        # if the file really is unreadable the split fails and we refuse, so an
        # undeliverable file is never registered.
        raw_size = _stat_size(path)
        if raw_size <= ceiling:
            return PrepResult.passthrough(path)
        with _prep_lock(path) as acquired:
            if not acquired:
                return PrepResult.busy_()
            if _source_changed(path, sig):
                log.info("media_prep: %s changed or gone before lock acquired "
                         "— skipping this cycle", path.name)
                return PrepResult.busy_()
            wait = split_backoff_wait(path)
            if wait > 0:
                return PrepResult.failed(
                    f"split backoff: earlier split of {path.name} failed; "
                    f"retry in {math.ceil(wait / 60)} min",
                    retry_later=True)
            parts = _split(path, chunk_target)
            if parts is None:
                if _splitter_available():
                    _record_split_failure(path)
                return PrepResult.failed(
                    f"unprobeable and over the upload ceiling "
                    f"({raw_size} B > {ceiling} B), split failed: {path.name}",
                    retry_later=True)
            _clear_split_backoff(path)
            return PrepResult(outputs=parts, transformed=True, individual=True)

    streamable = _is_streamable(probe)
    # ffprobe occasionally reports no/zero size — fall back to stat so the
    # ceiling gate never goes blind on a probeable file.
    known_size = probe.size if probe.size > 0 else _stat_size(path)
    oversize = known_size > ceiling if known_size > 0 else False

    has_split_seconds = split_seconds is not None and split_seconds > 0
    # Duration split trigger (recorder split mode): a probed file longer than
    # split_seconds is split even under the ceiling and even if streamable.
    duration_split = has_split_seconds and probe.duration > split_seconds
    plan: list[float] | None = None
    if streamable and (oversize or has_split_seconds):
        plan = _plan_cuts(path, known_size, probe.duration, split_seconds, ceiling)
        if has_split_seconds and plan is not None:
            duration_split = bool(plan)

    if streamable and not oversize and not duration_split:
        return PrepResult.passthrough(path)        # already perfect

    # Real work (convert and/or split) needed. Serialize it per source file
    # across ALL workers: if another sweep is already preparing this exact file,
    # skip it this cycle rather than launch a second clobbering encode. The lock
    # spans convert AND split so the whole deterministic-output section is
    # single-writer; it releases the instant we return.
    with _prep_lock(path) as acquired:
        if not acquired:
            log.info("media_prep: %s already being prepared by another worker "
                     "— skipping this cycle", path.name)
            return PrepResult.busy_()
        if _source_changed(path, sig):
            log.info("media_prep: %s changed or gone before lock acquired "
                     "— skipping this cycle", path.name)
            return PrepResult.busy_()
        wait = split_backoff_wait(path)
        if wait > 0:
            return PrepResult.failed(
                f"split backoff: earlier split of {path.name} failed; "
                f"retry in {math.ceil(wait / 60)} min",
                retry_later=True)

        # 1. Convert first (only when needed). The to-split source becomes the
        #    converted file so we split final, streamable bytes; the converted
        #    file stays hidden until published.
        to_split = path
        converted: Path | None = None
        if not streamable:
            converted = _convert(path, probe)
            if converted is None:
                return PrepResult.failed(f"conversion failed: {path.name}")
            to_split = converted
            # Re-encoding may have brought it under the ceiling.
            try:
                oversize = converted.stat().st_size > ceiling
            except OSError:
                oversize = False
            if oversize or has_split_seconds:
                conv_size = _stat_size(converted)
                plan = _plan_cuts(converted, conv_size, probe.duration,
                                  split_seconds, ceiling)
                if has_split_seconds and plan is not None:
                    duration_split = bool(plan)

        # 2. Split if oversized or duration split mode demands it.
        if oversize or duration_split:
            if duration_split and probe.duration > 0:
                split_size = _stat_size(to_split)
                if split_size > 0:
                    chunk_target = int(split_size * (split_seconds / probe.duration))
                    if chunk_target > ceiling:
                        chunk_target = split_chunk_bytes()
            if converted is not None:
                _cleanup_split_debris(converted)
            if plan:
                parts = _split(to_split, chunk_target, cut_times=plan)
            else:
                parts = _split(to_split, chunk_target)
            if parts is None:
                if _splitter_available():
                    _record_split_failure(path)
                _unlink(converted)                 # clean the intermediate
                return PrepResult.failed(f"split failed: {path.name}", retry_later=True)
            _clear_split_backoff(path)
            if converted is not None:
                # The intermediate goes first so a kill between steps leaves
                # only hidden debris that the next run's cleanup clears.
                _unlink(converted)
                revealed: list[Path] = []
                for p in parts:
                    pub = _unhide(p)
                    if pub is None:
                        for r in revealed:
                            _unlink(r)
                        for unrev in parts:
                            _unlink(unrev)
                        return PrepResult.failed(
                            f"could not publish split parts: {path.name}")
                    revealed.append(pub)
                parts = revealed
            return PrepResult(outputs=parts, transformed=True, individual=True,
                              converted=converted is not None)

        # Converted but within size → single streamable output.
        assert converted is not None
        published = _unhide(converted)
        if published is None:
            return PrepResult.failed(f"could not publish converted file: {path.name}")
        return PrepResult(outputs=[published], transformed=True, individual=False,
                          converted=True)


def _stat_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return -1


def split_for_upload(path: Path) -> list[Path] | None:
    """Split `path` into <=1 GiB parts beside it (stream-copy, quality
    preserved) under the cross-worker prep lock. Returns the verified part
    paths, or None on any failure INCLUDING lock contention.

    Public entry for callers that must ship a file's ORIGINAL bytes but find it
    over the upload ceiling — chiefly the orphaned sweep's keep-original-as-
    document path, whose source file prepare() deliberately leaves untouched
    (its outputs are the converted copies, not the original). The caller owns
    registering the parts and retiring the source."""
    sig = _source_sig(path)
    with _prep_lock(path) as acquired:
        if not acquired:
            log.info("media_prep: %s busy (another worker) — split skipped",
                     path.name)
            return None
        if _source_changed(path, sig):
            log.info("media_prep: %s changed or gone before lock acquired "
                     "— split skipped", path.name)
            return None
        wait = split_backoff_wait(path)
        if wait > 0:
            log.info("media_prep: %s split in backoff — retry in %d min",
                     path.name, math.ceil(wait / 60))
            return None
        parts = _split(path)
        if parts is None:
            if _splitter_available():
                _record_split_failure(path)
        else:
            _clear_split_backoff(path)
        return parts


def _unlink(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        log.warning("media_prep: could not remove %s: %s", path, e)
