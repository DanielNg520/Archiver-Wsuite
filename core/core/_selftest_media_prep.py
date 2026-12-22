"""
Validation harness for media_prep + the orphaned ingester's pre-flight
(convert non-streamable formats; split oversize files via AutoSplitter).

Generates REAL tiny videos with ffmpeg and drives the actual code paths — no
mocks — asserting the on-disk + DB outcome of each branch:

    passthrough · remux · re-encode · split · idempotency · delete-after-split

Run: PYTHONPATH=core python core/core/_selftest_media_prep.py
Requires ffmpeg/ffprobe on PATH and the AutoSplitter sibling checkout (for the
split test); both are part of the suite's normal toolchain.
"""

import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import ItemStore, media_prep                      # noqa: E402
from core.orphaned import (                                  # noqa: E402
    CHAT_ID_PRIORITY, ORPHANED_PLATFORM, _PREPPED_META_KEY, ingest_folder,
)

OK = "✓"
_checks = 0


def check(cond: bool, label: str) -> None:
    global _checks
    _checks += 1
    if not cond:
        print(f"✗ FAIL: {label}")
        raise SystemExit(1)
    print(f"{OK} {label}")


def _ffmpeg(args: list[str]) -> None:
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", *args],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg setup failed: {r.stderr.strip()[:300]}")


def make_video(path: Path, *, seconds: float, vcodec: str, acodec: str,
               bitrate: str | None = None, gop: int | None = None) -> None:
    """Synthesize a tiny test clip with the requested codecs/container."""
    args = [
        "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=240x160:rate=10",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
        "-shortest", "-pix_fmt", "yuv420p",
        "-c:v", vcodec, "-c:a", acodec,
    ]
    if gop:
        # Frequent keyframes so a -c copy segment split can actually cut.
        args += ["-g", str(gop), "-force_key_frames", f"expr:gte(t,n_forced*1)"]
    if bitrate:
        args += ["-b:v", bitrate]
    if path.suffix.lower() == ".mp4":
        args += ["-movflags", "+faststart"]
    _ffmpeg([*args, str(path)])


def rows_for(store: ItemStore, chat_id: str):
    return store.pending_items(ORPHANED_PLATFORM, chat_id)


# ── Unit: decision logic ──────────────────────────────────────────────────────

def test_decisions(tmp: Path) -> None:
    print("\n── media_prep.prepare branches ──")
    chat = tmp  # not a chat folder here; we call prepare() directly

    # 1. Compatible mp4 within size → passthrough (untouched).
    good = chat / "good.mp4"
    make_video(good, seconds=2, vcodec="libx264", acodec="aac")
    res = media_prep.prepare(good)
    check(res.ok and not res.transformed and res.outputs == [good],
          "compatible mp4 → passthrough (no transform)")
    check(good.exists(), "passthrough leaves original in place")

    # 2. h264/aac in an mkv → lossless remux to mp4, original superseded.
    mkv = chat / "remuxme.mkv"
    make_video(mkv, seconds=2, vcodec="libx264", acodec="aac")
    res = media_prep.prepare(mkv)
    check(res.ok and res.transformed and not res.individual,
          "mkv(h264/aac) → transformed, single output")
    check(len(res.outputs) == 1 and res.outputs[0].suffix == ".mp4"
          and res.outputs[0].exists(), "remux produced one .mp4 output")
    probe = media_prep._probe(res.outputs[0])
    check(probe is not None and media_prep._is_streamable(probe),
          "remux output is Telegram-streamable")
    media_prep._unlink(res.outputs[0])

    # 3. mpeg4 video in an avi → re-encode to h264 mp4.
    avi = chat / "reencode.avi"
    make_video(avi, seconds=2, vcodec="mpeg4", acodec="mp3")
    res = media_prep.prepare(avi)
    check(res.ok and res.transformed and len(res.outputs) == 1,
          "avi(mpeg4) → transformed single output")
    probe = media_prep._probe(res.outputs[0])
    check(probe is not None and probe.vcodec == "h264"
          and media_prep._is_streamable(probe),
          "re-encode output is h264 / streamable")
    media_prep._unlink(res.outputs[0])

    # 4. Disabled master switch → always passthrough.
    os.environ["ARCHIVER_MEDIA_PREP"] = "0"
    try:
        res = media_prep.prepare(mkv)
        check(not res.transformed and res.outputs == [mkv],
              "ARCHIVER_MEDIA_PREP=0 disables prep (passthrough)")
    finally:
        del os.environ["ARCHIVER_MEDIA_PREP"]

    # 5. Non-video (image extension) → passthrough untouched.
    img = chat / "pic.jpg"
    img.write_bytes(b"not really a jpeg")
    res = media_prep.prepare(img)
    check(res.outputs == [img] and not res.transformed,
          "image extension → passthrough (not a prep candidate)")


# ── Unit: split via AutoSplitter ──────────────────────────────────────────────

def test_split(tmp: Path) -> None:
    print("\n── media_prep split (AutoSplitter) ──")
    if media_prep._load_run_split() is None:
        print("  (AutoSplitter not found — skipping split test)")
        return
    big = tmp / "long.mp4"
    make_video(big, seconds=20, vcodec="libx264", acodec="aac",
               bitrate="300k", gop=10)
    size = big.stat().st_size
    # Force the oversize path: ceiling + chunk a third of the file, so a ~20s
    # clip yields ~3 parts each well over AutoSplitter's 5s chunk floor.
    os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"] = str(size // 3)
    os.environ["ARCHIVER_SPLIT_CHUNK_BYTES"] = str(size // 3)
    try:
        res = media_prep.prepare(big)
    finally:
        del os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"]
        del os.environ["ARCHIVER_SPLIT_CHUNK_BYTES"]
    check(res.ok and res.transformed and res.individual,
          "oversize mp4 → split, individual=True")
    check(len(res.outputs) >= 2, f"split produced {len(res.outputs)} parts (>=2)")
    check(all(p.exists() and p.stat().st_size > 0 for p in res.outputs),
          "all split parts exist and are non-empty")
    check(not (big.parent / f"{big.stem}_segments.txt").exists(),
          "AutoSplitter segment-list sidecar was cleaned up")
    for p in res.outputs:
        media_prep._unlink(p)


def test_split_seconds(tmp: Path) -> None:
    """Recorder split mode: a streamable mp4 UNDER the default upload ceiling but
    LONGER than split_seconds is split into parts of about split_seconds, with no
    env override — the duration both triggers the split and caps each part."""
    print("\n── media_prep split_seconds (recorder split mode) ──")
    if media_prep._load_run_split() is None:
        print("  (AutoSplitter not found — skipping split-seconds test)")
        return
    big = tmp / "rec_long.mp4"
    make_video(big, seconds=20, vcodec="libx264", acodec="aac",
               bitrate="300k", gop=10)
    # No env tunables touched: this tiny clip sits far below the upload ceiling,
    # so a split_seconds of 6 is the only reason the recorder splits at all.
    res = media_prep.prepare(big, split_seconds=6)
    check(res.ok and res.transformed and res.individual,
          "20 s mp4 over split_seconds → split, individual=True")
    check(len(res.outputs) >= 3,
          f"duration split produced {len(res.outputs)} parts (>=3)")
    durations = [media_prep._probe(p).duration for p in res.outputs]
    check(all(p.exists() and 0 < p.stat().st_size for p in res.outputs),
          "all parts exist and are non-empty")
    check(all(d <= 6 + 1.5 for d in durations),
          "all parts respect the split_seconds duration cap")
    check(abs(sum(durations) - 20) <= 2,
          f"sum of part durations ≈ 20 s (got {sum(durations):.2f})")
    # A clip SHORTER than split_seconds is a no-op: nothing to split.
    big2 = tmp / "rec_small.mp4"
    make_video(big2, seconds=3, vcodec="libx264", acodec="aac")
    res2 = media_prep.prepare(big2, split_seconds=6)
    check(res2.ok and not res2.transformed and len(res2.outputs) == 1
          and res2.outputs[0] == big2,
          "3 s mp4 under split_seconds → passthrough (no split)")
    # split_seconds=None disables duration splitting entirely.
    big3 = tmp / "rec_none.mp4"
    make_video(big3, seconds=20, vcodec="libx264", acodec="aac",
               bitrate="300k", gop=10)
    res3 = media_prep.prepare(big3, split_seconds=None)
    check(res3.ok and not res3.transformed and len(res3.outputs) == 1
          and res3.outputs[0] == big3,
          "split_seconds=None → passthrough (no duration split)")
    for p in res.outputs:
        media_prep._unlink(p)


def test_split_via_cli(tmp: Path) -> None:
    """Force the CLI path (how AutoSplitter is reached when installed stand-alone
    via uv tool, i.e. not importable into this interpreter)."""
    print("\n── media_prep split via CLI ──")
    if media_prep._find_cli() is None:
        print("  (autosplitter CLI not on PATH — skipping)")
        return
    big = tmp / "clivid.mp4"
    make_video(big, seconds=20, vcodec="libx264", acodec="aac",
               bitrate="300k", gop=10)
    size = big.stat().st_size
    # Disable the in-process import path so _split must shell out to the CLI.
    saved = media_prep._run_split_cache
    media_prep._run_split_cache = False
    os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"] = str(size // 3)
    os.environ["ARCHIVER_SPLIT_CHUNK_BYTES"] = str(size // 3)
    try:
        res = media_prep.prepare(big)
    finally:
        media_prep._run_split_cache = saved
        del os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"]
        del os.environ["ARCHIVER_SPLIT_CHUNK_BYTES"]
    check(res.ok and res.transformed and res.individual and len(res.outputs) >= 2,
          f"CLI split produced {len(res.outputs)} parts via subprocess")
    check(all(p.exists() and p.stat().st_size > 0 for p in res.outputs),
          "all CLI split parts exist and are non-empty")
    check(not (big.parent / f"{big.stem}_segments.txt").exists(),
          "CLI segment-list sidecar cleaned up")
    for p in res.outputs:
        media_prep._unlink(p)


# ── Integration: ingest_folder end to end ─────────────────────────────────────

def test_ingest_folder(tmp: Path) -> None:
    print("\n── orphaned.ingest_folder integration ──")
    chat_id = "100200300"
    folder = tmp / chat_id
    (folder / "album").mkdir(parents=True)

    # Top-level compatible file → individual message, untouched.
    make_video(folder / "loose.mp4", seconds=2, vcodec="libx264", acodec="aac")
    # Subfolder incompatible container → remux, album-grouped by subfolder.
    make_video(folder / "album" / "clip.mkv", seconds=2,
               vcodec="libx264", acodec="aac")

    store = ItemStore.open(str(tmp / "t.db"))
    rep = ingest_folder(store, folder, chat_id=chat_id, guard=None)

    # mkv is KEPT (uploaded as a document) AND converted, so it yields TWO rows
    # on top of loose.mp4: clip.mp4 (streamable preview) + clip.mkv (original).
    check(rep.scanned == 2, f"scanned both files (got {rep.scanned})")
    check(rep.inserted == 3, f"inserted 3 rows (got {rep.inserted})")
    rows = {Path(r.file_path).name: r for r in rows_for(store, chat_id)}
    check(len(rows) == 3, "three pending rows present (loose + mp4 + kept mkv)")
    check(all(r.priority == CHAT_ID_PRIORITY for r in rows.values()),
          "default ingest priority is second only to live recordings")

    # The mkv is KEPT on disk and the converted .mp4 sits beside it with a CLEAN
    # name (no internal .tgprep tag — that is what Telegram names the upload).
    check((folder / "album" / "clip.mkv").exists(),
          "kept original .mkv stays on disk for the full-quality upload")
    check((folder / "album" / "clip.mp4").exists()
          and not (folder / "album" / "clip.tgprep.mp4").exists(),
          "converted file is the clean clip.mp4 (no .tgprep tag)")
    conv = rows.get("clip.mp4")
    check(conv is not None and conv.group_key == f"{chat_id}/album"
          and conv.caption is None,
          "converted preview keeps subfolder album routing")
    kept = rows.get("clip.mkv")
    check(kept is not None and kept.group_key is None
          and kept.caption == "clip.mkv",
          "kept original sends individually (never albums with its own preview)")
    loose = rows.get("loose.mp4")
    check(loose is not None and loose.group_key is None
          and loose.caption == "loose.mp4",
          "top-level compatible file routes as individual message")

    # Idempotency: a second sweep enqueues nothing new and adds no rows.
    rep2 = ingest_folder(store, folder, chat_id=chat_id, guard=None)
    check(rep2.inserted == 0, "second sweep inserts nothing (idempotent)")
    check(len(rows_for(store, chat_id)) == 3, "still exactly three rows")
    store.close()


def test_delete_after_split_off(tmp: Path) -> None:
    print("\n── non-streamable original kept as a document + memoized ──")
    chat_id = "100200301"
    folder = tmp / chat_id
    folder.mkdir(parents=True)
    # A .ts is non-streamable, so it is converted for the album AND its original
    # is kept and uploaded as a full-quality document — regardless of the
    # delete-after-split policy, which now governs only true oversize splits.
    make_video(folder / "keep.ts", seconds=2, vcodec="libx264", acodec="aac")

    store = ItemStore.open(str(tmp / "k.db"))
    # delete-after-split ON (the default) must NOT delete a converted original.
    os.environ["ARCHIVER_DELETE_AFTER_SPLIT"] = "1"
    try:
        rep = ingest_folder(store, folder, chat_id=chat_id, guard=None)
        check(rep.inserted == 2,
              "two rows: converted .mp4 preview + kept .ts document")
        check((folder / "keep.ts").exists(),
              "non-streamable original KEPT on disk for the document upload")
        rows = {Path(r.file_path).name: r for r in rows_for(store, chat_id)}
        doc = rows.get("keep.ts")
        check(doc is not None and doc.group_key is None
              and doc.caption == "keep.ts",
              "kept .ts is an individual document (never albums with its preview)")
        memo = store.meta_get(_PREPPED_META_KEY)
        check(memo and "keep.ts" in memo,
              "kept original is memoized so it won't be reprocessed")
        # Second sweep must NOT re-convert (memo hit) → no new rows.
        rep2 = ingest_folder(store, folder, chat_id=chat_id, guard=None)
        check(rep2.inserted == 0 and rep2.known >= 1,
              "memoized original skipped on the next sweep")
    finally:
        del os.environ["ARCHIVER_DELETE_AFTER_SPLIT"]
    store.close()


def test_clean_upload_name() -> None:
    print("\n── clean_upload_name strips the internal .tgprep marker ──")
    cun = media_prep.clean_upload_name
    check(cun("clip.tgprep.mp4") == "clip.mp4",
          "the .tgprep marker is stripped from the upload name")
    check(cun("/a/b/My Clip.tgprep.mp4") == "My Clip.mp4",
          "works on a full path, returns basename only")
    check(cun("clip.mp4") == "clip.mp4", "a clean name is returned unchanged")
    check(cun("keep.mkv") == "keep.mkv", "a non-mp4 original is untouched")
    check(cun("a.tgprep.mp4") == cun(cun("a.tgprep.mp4")), "idempotent")
    check(cun(".clip.mp4") == "clip.mp4",
          "leading dot stripped from upload name")
    check(cun(".clip.tgprep.mp4") == "clip.mp4",
          "leading dot and .tgprep marker both stripped")
    check(cun(cun(".clip.mp4")) == "clip.mp4",
          "leading dot stripping is idempotent")


def test_flv_not_kept_as_document(tmp: Path) -> None:
    print("\n── low-value .flv original is converted, NOT kept as a document ──")
    chat_id = "100200302"
    folder = tmp / chat_id
    folder.mkdir(parents=True)
    # .flv is non-streamable but excluded from keep-original: only the converted
    # .mp4 is uploaded; the raw stream dump is deleted, not archived.
    make_video(folder / "stream.flv", seconds=2, vcodec="libx264", acodec="aac")

    store = ItemStore.open(str(tmp / "f.db"))
    rep = ingest_folder(store, folder, chat_id=chat_id, guard=None)
    check(rep.inserted == 1, "only the converted .mp4 is enqueued (no document)")
    rows = {Path(r.file_path).name: r for r in rows_for(store, chat_id)}
    check("stream.flv" not in rows, "the .flv original is NOT registered")
    check((folder / "stream.mp4").exists(), "converted .mp4 sits in the folder")
    check(not (folder / "stream.flv").exists(),
          "the raw .flv original is deleted, not kept on disk")
    store.close()


def test_prep_lock_busy(tmp: Path) -> None:
    print("\n── concurrent prepare() of one file: second is 'busy', not a "
          "second encode ──")
    # A file that needs real work (mkv → remux). While one worker holds the
    # per-file prep lock, a second prepare() of the SAME file must return busy
    # (skip this cycle) instead of launching a clobbering parallel encode.
    mkv = tmp / "contended.mkv"
    make_video(mkv, seconds=2, vcodec="libx264", acodec="aac")

    with media_prep._prep_lock(mkv) as acquired:
        check(acquired, "first holder acquires the per-file prep lock")
        res = media_prep.prepare(mkv)
        check(res.busy and res.ok and not res.transformed and res.outputs == [],
              "prepare() while the lock is held → busy (no output, original kept)")
        check(mkv.exists(), "the contended source is left untouched while busy")

    # Lock released → prepare() now does the real work.
    res = media_prep.prepare(mkv)
    check(res.ok and res.transformed and not res.busy and len(res.outputs) == 1,
          "once the lock is free, prepare() converts normally")
    media_prep._unlink(res.outputs[0])


def test_convert_publishes_atomically(tmp: Path) -> None:
    print("\n── convert publishes atomically (in-progress .tgtmp replaced onto final name) ──")
    # 1. Happy path: an .mkv with copyable codecs -> transformed, clean <stem>.mp4 output, no .tgtmp left.
    mkv1 = tmp / "pub_atomic_happy.mkv"
    clean1 = tmp / "pub_atomic_happy.mp4"
    make_video(mkv1, seconds=2, vcodec="libx264", acodec="aac")
    res1 = media_prep.prepare(mkv1)
    check(res1.ok and res1.transformed and res1.outputs == [clean1],
          "happy path: prepare() succeeds, single output is clean <stem>.mp4")
    check(clean1.exists(), "happy path: clean output exists")
    check(not list(tmp.glob("*.tgtmp")), "happy path: no *.tgtmp file left in directory")
    check(not list(tmp.glob(".pub_atomic_happy*")),
          "happy path: no dotfile named after stem remains")
    media_prep._unlink(clean1)

    # 2. Stale debris from a killed run: pre-created .tgtmp overwritten and published.
    mkv2 = tmp / "pub_atomic_debris.mkv"
    clean2 = tmp / "pub_atomic_debris.mp4"
    debris2 = tmp / f".{clean2.name}{media_prep._TMP_SUFFIX}"
    debris2.write_bytes(b"corrupt partial ffmpeg output from killed worker")
    make_video(mkv2, seconds=2, vcodec="libx264", acodec="aac")
    res2 = media_prep.prepare(mkv2)
    check(res2.ok and res2.transformed and res2.outputs == [clean2],
          "stale debris: prepare() succeeds with clean <stem>.mp4")
    check(clean2.exists(), "stale debris: clean output exists")
    check(not debris2.exists(), "stale debris: stale in-progress file is gone")
    check(not list(tmp.glob("*.tgtmp")), "stale debris: no *.tgtmp file left in directory")
    media_prep._unlink(clean2)

    # 3 & 4. Failing fakes: replace runner functions and restore in finally.
    recorded_paths: list[str] = []

    def fake_runner(cmd: list[str], what: str = "") -> bool:
        out = Path(cmd[-1])
        recorded_paths.append(str(out))
        out.write_bytes(b"garbage bytes from fake ffmpeg")
        return False

    orig_remux = media_prep._run_ffmpeg_remux
    orig_ffmpeg = media_prep._run_ffmpeg
    media_prep._run_ffmpeg_remux = fake_runner
    media_prep._run_ffmpeg = fake_runner
    try:
        # 3. Failed conversion never writes the final name.
        mkv3 = tmp / "pub_atomic_fail.mkv"
        clean3 = tmp / "pub_atomic_fail.mp4"
        make_video(mkv3, seconds=2, vcodec="libx264", acodec="aac")
        res3 = media_prep.prepare(mkv3)
        check(not res3.ok, "failed conversion: prepare() returns ok=False")
        check(len(recorded_paths) > 0 and all(p.endswith(media_prep._TMP_SUFFIX) for p in recorded_paths),
              "failed conversion: every recorded output path ends with .tgtmp")
        check(not clean3.exists(), "failed conversion: clean <stem>.mp4 never written")
        check(not list(tmp.glob("*.tgtmp")), "failed conversion: no *.tgtmp left after cleanup")
        check(mkv3.exists(), "failed conversion: source still exists")

        # 4. Failed conversion targeting .tgprep fallback preserves existing siblings.
        recorded_paths.clear()
        mkv4 = tmp / "pub_atomic_fallback.mkv"
        clean4 = tmp / "pub_atomic_fallback.mp4"
        tgprep4 = tmp / f"{mkv4.stem}{media_prep._PREP_TAG}.mp4"
        clean_bytes = b"pre-existing clean sibling bytes"
        tgprep_bytes = b"pre-existing fallback tag bytes"
        clean4.write_bytes(clean_bytes)
        tgprep4.write_bytes(tgprep_bytes)
        make_video(mkv4, seconds=2, vcodec="libx264", acodec="aac")
        res4 = media_prep.prepare(mkv4)
        check(not res4.ok, "failed fallback conversion: prepare() returns ok=False")
        check(clean4.exists() and clean4.read_bytes() == clean_bytes,
              "failed fallback conversion: pre-existing clean .mp4 preserved with original bytes")
        check(tgprep4.exists() and tgprep4.read_bytes() == tgprep_bytes,
              "failed fallback conversion: pre-existing .tgprep.mp4 preserved with original bytes")
        check(not list(tmp.glob("*.tgtmp")),
              "failed fallback conversion: no *.tgtmp left after cleanup")
        check(mkv4.exists(), "failed fallback conversion: source still exists")
        media_prep._unlink(clean4)
        media_prep._unlink(tgprep4)
    finally:
        media_prep._run_ffmpeg_remux = orig_remux
        media_prep._run_ffmpeg = orig_ffmpeg


def test_streamable_temp_hidden(tmp: Path) -> None:
    print("\n── streamable_temp produces a hidden staged dotfile ──")
    src = tmp / "st_hidden.flv"
    make_video(src, seconds=2, vcodec="libx264", acodec="aac")
    out = media_prep.streamable_temp(src)
    check(out is not None, "streamable_temp produced an output path")
    assert out is not None
    check(out.name.startswith("."), "streamable_temp output is a hidden dotfile")
    check(out.exists(), "streamable_temp output exists")
    check(media_prep.clean_upload_name(out) == "st_hidden.mp4",
          "clean_upload_name returns clean .mp4 for hidden temp")
    check(not (tmp / "st_hidden.mp4").exists(),
          "visible .mp4 was not created")
    media_prep._unlink(out)


def test_kill_between_convert_and_split(tmp: Path) -> None:
    print("\n── kill between convert and split leaves no visible debris (F25) ──")
    if media_prep._load_run_split() is None:
        print("  (AutoSplitter not found — skipping split kill test)")
        return
    chat_id = "100200399"
    folder = tmp / chat_id
    folder.mkdir(parents=True)
    src = folder / "stream.flv"
    make_video(src, seconds=20, vcodec="libx264", acodec="aac",
               bitrate="300k", gop=10)
    size = src.stat().st_size
    os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"] = str(size // 3)
    os.environ["ARCHIVER_SPLIT_CHUNK_BYTES"] = str(size // 3)
    try:
        class _Killed(BaseException):
            pass

        recorded_to_split: list[Path] = []
        recorded_visible_mp4: list[list[str]] = []
        orig_split = media_prep._split

        def fake_split(to_split: Path, chunk_bytes: int | None = None, cut_times: object = None) -> list[Path] | None:
            recorded_to_split.append(to_split)
            visible = [p.name for p in folder.iterdir()
                       if p.name.endswith(".mp4") and not p.name.startswith(".")]
            recorded_visible_mp4.append(visible)
            raise _Killed

        media_prep._split = fake_split
        try:
            try:
                media_prep.prepare(src)
            except _Killed:
                pass
        finally:
            media_prep._split = orig_split

        check(len(recorded_to_split) == 1,
              "kill simulation: fake _split was called")
        check(recorded_to_split[0].name.startswith("."),
              "kill simulation: to_split target starts with '.'")
        check(recorded_visible_mp4[0] == [],
              "kill simulation: no visible *.mp4 existed at split time")
        visible_after_kill = [p.name for p in folder.iterdir()
                              if p.name.endswith(".mp4") and not p.name.startswith(".")]
        check(visible_after_kill == [],
              "kill simulation: no visible *.mp4 in folder after kill (F25)")

        stale_part = folder / ".stream_part009.mp4"
        stale_part.write_bytes(b"stale partial split bytes from previous kill")

        store = ItemStore.open(str(tmp / "kill.db"))
        rep = ingest_folder(store, folder, chat_id=chat_id, guard=None)
        row_names = [Path(r.file_path).name for r in rows_for(store, chat_id)]
        check(all(re.fullmatch(r"stream_part\d+\.mp4", name) for name in row_names),
              "every registered row name matches stream_part\\d+\\.mp4")
        check(len(row_names) >= 2,
              f"split produced >= 2 parts (got {len(row_names)})")
        check("stream.mp4" not in row_names,
              "stream.mp4 is not among registered rows")
        dotfiles = [p for p in folder.iterdir() if p.name.startswith(".")]
        check(dotfiles == [], "folder holds no dotfiles after ingest")
        tgtmps = [p for p in folder.iterdir() if p.name.endswith(media_prep._TMP_SUFFIX)]
        check(tgtmps == [], "folder holds no *.tgtmp files")
        store.close()
    finally:
        del os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"]
        del os.environ["ARCHIVER_SPLIT_CHUNK_BYTES"]


def test_convert_never_clobbers(tmp: Path) -> None:
    print("\n── convert never clobbers existing files or part siblings ──")
    tag = media_prep._PREP_TAG.lstrip(".")

    mkv1 = tmp / "never_clobber_dup.mkv"
    clean1 = tmp / "never_clobber_dup.mp4"
    prep1 = tmp / f"never_clobber_dup.{tag}.mp4"
    expected1 = tmp / f"never_clobber_dup.{tag}.2.mp4"
    clean1_bytes = b"existing-clean-mp4-bytes"
    prep1_bytes = b"existing-tgprep-mp4-bytes"
    clean1.write_bytes(clean1_bytes)
    prep1.write_bytes(prep1_bytes)
    make_video(mkv1, seconds=2, vcodec="libx264", acodec="aac")
    res1 = media_prep.prepare(mkv1)
    check(res1.ok and res1.transformed and res1.outputs == [expected1],
          "existing clean and .tgprep outputs -> prepares <stem>.tgprep.2.mp4")
    check(expected1.exists(), "fallback .tgprep.2.mp4 output exists")
    check(clean1.read_bytes() == clean1_bytes, "existing clean .mp4 bytes are untouched")
    check(prep1.read_bytes() == prep1_bytes, "existing .tgprep.mp4 bytes are untouched")

    mkv2 = tmp / "never_clobber_part.mkv"
    part2 = tmp / "never_clobber_part_part001.mp4"
    expected2 = tmp / f"never_clobber_part.{tag}.mp4"
    part2_bytes = b"existing-part001-bytes"
    part2.write_bytes(part2_bytes)
    make_video(mkv2, seconds=2, vcodec="libx264", acodec="aac")
    res2 = media_prep.prepare(mkv2)
    check(res2.ok and res2.transformed and res2.outputs == [expected2],
          "existing _part001 sibling -> prepares <stem>.tgprep.mp4")
    check(expected2.exists(), "fallback .tgprep.mp4 output exists")
    check(part2.read_bytes() == part2_bytes, "existing _part001 sibling bytes are untouched")

    visible3 = tmp / "never_clobber_unhide.mp4"
    staged3 = tmp / ".never_clobber_unhide.mp4"
    visible3_bytes = b"existing-visible-bytes"
    visible3.write_bytes(visible3_bytes)
    staged3.write_bytes(b"staged-replacement-bytes")
    unhid = media_prep._unhide(staged3)
    check(unhid is None, "_unhide returns None when destination already exists")
    check(visible3.read_bytes() == visible3_bytes, "_unhide leaves existing destination bytes untouched")
    check(not staged3.exists(), "_unhide unlinks the staged dotfile when destination exists")

    for p in (mkv1, clean1, prep1, expected1, mkv2, part2, expected2, visible3, staged3):
        if p.exists():
            media_prep._unlink(p)


def test_split_seconds_from_minutes() -> None:
    print("\n── split_seconds_from_minutes parses the split_minutes setting ──")
    ssfm = media_prep.split_seconds_from_minutes
    check(ssfm(15) == 900.0, "15 minutes converts to 900 seconds")
    check(ssfm("10") == 600.0, 'the string "10" converts to 600 seconds')
    check(ssfm(0) is None, "0 disables splitting")
    check(ssfm(0.0) is None, "0.0 disables splitting")
    check(ssfm(-5) == 900.0, "a negative value falls back to the default")
    check(ssfm("abc") == 900.0, "a non-numeric value falls back to the default")
    check(ssfm(None) == 900.0, "None falls back to the default")
    check(ssfm(float("nan")) == 900.0, "NaN falls back to the default")
    check(ssfm(float("inf")) == 900.0, "infinite falls back to the default")
    check(ssfm(True) == 900.0, "True falls back to the default")
    check(ssfm(False) == 900.0, "False falls back to the default")


def test_split_backoff(tmp: Path) -> None:
    print("\n── media_prep split backoff ──")
    if media_prep._load_run_split() is None:
        print("  (AutoSplitter not found — skipping split backoff test)")
        return
    src = tmp / "backoff.mp4"
    make_video(src, seconds=20, vcodec="libx264", acodec="aac",
               bitrate="300k", gop=10)
    size = src.stat().st_size
    os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"] = str(size // 3)
    os.environ["ARCHIVER_SPLIT_CHUNK_BYTES"] = str(size // 3)
    calls: list[Path] = []
    orig_split = media_prep._split

    def fake_split(to_split: Path, *args, **kwargs) -> list[Path] | None:
        calls.append(to_split)
        return None

    media_prep._split = fake_split
    try:
        res_a = media_prep.prepare(src)
        wait_a = media_prep.split_backoff_wait(src)
        bf_path = media_prep._split_backoff_path(src)
        check(not res_a.ok, "failed split: prepare() returns ok=False")
        check(res_a.retry_later, "failed split: retry_later is set")
        check(len(calls) == 1, "failed split: _split called once")
        check(850 < wait_a <= 900,
              f"failed split: backoff wait in (850, 900] (got {wait_a:.1f})")
        data_a = json.loads(bf_path.read_text(encoding="utf-8"))
        check(data_a.get("failures") == 1,
              f"failed split: backoff JSON failures == 1 (got {data_a.get('failures')})")

        res_b = media_prep.prepare(src)
        check(not res_b.ok and (res_b.error or "").startswith("split backoff:"),
              "while in backoff: prepare() returns ok=False with 'split backoff:' error")
        check(res_b.retry_later, "while in backoff: retry_later is set")
        check(len(calls) == 1, "while in backoff: prepare() does not call _split")

        res_c = media_prep.split_for_upload(src)
        check(res_c is None, "while in backoff: split_for_upload() returns None")
        check(len(calls) == 1,
              "while in backoff: split_for_upload() does not call _split")

        data_a["until"] = time.time() - 1
        bf_path.write_text(json.dumps(data_a), encoding="utf-8")
        res_d = media_prep.prepare(src)
        wait_d = media_prep.split_backoff_wait(src)
        data_d = json.loads(bf_path.read_text(encoding="utf-8"))
        check(not res_d.ok and len(calls) == 2,
              "after backoff expiry: prepare() retries _split (calls == 2)")
        check(res_d.retry_later, "after backoff expiry, failed again: retry_later is set")
        check(data_d.get("failures") == 2,
              f"second failed split: backoff JSON failures == 2 (got {data_d.get('failures')})")
        check(1750 < wait_d <= 1800,
              f"second failed split: backoff wait doubled to (1750, 1800] (got {wait_d:.1f})")

        st = src.stat()
        os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        check(media_prep.split_backoff_wait(src) == 0.0,
              "mtime change clears split backoff (wait == 0.0)")

        media_prep._split = orig_split
        res_f = media_prep.prepare(src)
        check(res_f.ok and res_f.transformed and len(res_f.outputs) >= 2,
              f"after reset: real split succeeds with {len(res_f.outputs)} parts")
        check(not bf_path.exists(), "successful split removes backoff file")
        for p in res_f.outputs:
            media_prep._unlink(p)
    finally:
        media_prep._split = orig_split
        del os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"]
        del os.environ["ARCHIVER_SPLIT_CHUNK_BYTES"]


def test_cleanup_split_debris(tmp: Path) -> None:
    print("\n── media_prep _cleanup_split_debris ──")
    check(not media_prep.PrepResult.failed("x").retry_later, "PrepResult.failed defaults retry_later to False")
    folder = tmp / "debris"
    folder.mkdir(parents=True)
    src = folder / "a[1].mp4"
    src.write_bytes(b"x")

    removed = [
        folder / "a[1]_part001.mp4",
        folder / ".a[1]_part002.mp4",
        folder / "a[1]_segments.txt",
        folder / ".a[1]_segments.txt",
    ]
    kept = [
        folder / "a[1]_party.mp4",
        folder / "a1_part001.mp4",
        folder / "a[1]_part004.ts",
    ]
    for p in (*removed, *kept):
        p.write_bytes(b"x")

    media_prep._cleanup_split_debris(src)

    for p in removed:
        check(not p.exists(), f"debris removed: {p.name}")
    for p in kept:
        check(p.exists(), f"non-debris survived: {p.name}")


def test_race_source_retired_before_lock(tmp: Path) -> None:
    print("\n── media_prep race: source retired before lock ──")
    if media_prep._load_run_split() is None:
        print("  (skipped: splitter unavailable)")
        return
    folder = tmp / "race_before_lock"
    folder.mkdir(parents=True)
    big = folder / "big.mp4"
    make_video(big, seconds=20, vcodec="libx264", acodec="aac", bitrate="300k", gop=10)

    orig_plan_cuts = media_prep._plan_cuts
    inner_outputs: list[Path] = []

    def _racing_plan_cuts(*args, **kwargs):
        plan = orig_plan_cuts(*args, **kwargs)
        media_prep._plan_cuts = orig_plan_cuts
        inner = media_prep.prepare(big, split_seconds=6)
        inner_outputs.extend(inner.outputs)
        big.unlink()
        return plan

    media_prep._plan_cuts = _racing_plan_cuts
    try:
        outer = media_prep.prepare(big, split_seconds=6)
    finally:
        media_prep._plan_cuts = orig_plan_cuts

    check(outer.busy, "outer prepare returns busy when source retired before lock")
    check(not media_prep._split_backoff_path(big).exists(), "no backoff file created on busy")
    check(len(inner_outputs) >= 3, f"inner prepare produced >=3 outputs (got {len(inner_outputs)})")
    for p in inner_outputs:
        check(p.exists(), f"inner output survived: {p.name}")


def test_race_source_retired_during_split(tmp: Path) -> None:
    print("\n── media_prep race: source retired during split ──")
    if media_prep._load_run_split() is None:
        print("  (skipped: splitter unavailable)")
        return
    folder = tmp / "race_during_split"
    folder.mkdir(parents=True)
    big = folder / "big.mp4"
    make_video(big, seconds=20, vcodec="libx264", acodec="aac", bitrate="300k", gop=10)

    first = media_prep.prepare(big, split_seconds=6)
    check(first.ok and len(first.outputs) >= 3, f"first prepare produced >=3 outputs (got {len(first.outputs)})")
    check(big.exists(), "source still present after first prepare")
    first_bytes = {p: p.read_bytes() for p in first.outputs}

    orig_run_split = media_prep._run_split_cache
    partial = folder / f".{big.stem}_part000{big.suffix}"
    called = False

    def _failing_run_split(input_path, target_size_gb=None, output_dir=None, **kw):
        nonlocal called
        called = True
        src = Path(input_path)
        out_dir = Path(output_dir) if output_dir is not None else src.parent
        (out_dir / f".{src.stem}_part000{src.suffix}").write_bytes(b"partial")
        src.unlink()
        raise RuntimeError("source gone")

    media_prep._run_split_cache = _failing_run_split
    try:
        second = media_prep.prepare(big, split_seconds=6)
    finally:
        media_prep._run_split_cache = orig_run_split

    check(called, "wrapped run_split was called")
    check(not second.ok, "second prepare is not ok when splitter raises")
    for p, data in first_bytes.items():
        check(p.exists() and p.read_bytes() == data, f"first output intact: {p.name}")
    check(not partial.exists(), f"hidden partial removed: {partial.name}")


def test_split_for_upload_source_retired(tmp: Path) -> None:
    print("\n── media_prep split_for_upload source retired ──")
    folder = tmp / "upload_retired"
    folder.mkdir(parents=True)
    big = folder / "big.mp4"
    big.write_bytes(b"dummy")
    part = folder / f"{big.stem}_part000.mp4"
    part.write_bytes(b"existing part")

    orig_prep_lock = media_prep._prep_lock
    orig_split = media_prep._split
    split_calls = []

    @contextlib.contextmanager
    def _retiring_lock(src):
        Path(src).unlink(missing_ok=True)
        with orig_prep_lock(src) as acquired:
            yield acquired

    def _recording_split(*args, **kwargs):
        split_calls.append((args, kwargs))
        return orig_split(*args, **kwargs)

    media_prep._prep_lock = _retiring_lock
    media_prep._split = _recording_split
    try:
        res = media_prep.split_for_upload(big)
    finally:
        media_prep._prep_lock = orig_prep_lock
        media_prep._split = orig_split

    check(res is None, "split_for_upload returns None when source retired")
    check(not split_calls, "splitter not called when source retired")
    check(part.exists() and part.read_bytes() == b"existing part", "pre-existing part survived")


def test_second_split_adds_no_rows(tmp: Path) -> None:
    print("\n── register_media second split adds no rows ──")
    if media_prep._load_run_split() is None:
        print("  (skipped: splitter unavailable)")
        return
    from core import register_media

    folder = tmp / "second_split"
    folder.mkdir(parents=True)
    big = folder / "big.mp4"
    make_video(big, seconds=20, vcodec="libx264", acodec="aac", bitrate="300k", gop=10)
    hour_ago = time.time() - 3600
    os.utime(big, (hour_ago, hour_ago))

    store = ItemStore.open(str(folder / "race.db"))
    try:
        register_media(
            store, big, source="recorder", platform="tiktok", username="race",
            split_seconds=6, identifier_for=lambda o: f"recorder_{o.stem}",
        )
        count1 = store.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        check(count1 >= 3, f"first register_media inserted >=3 rows (got {count1})")

        res2 = register_media(
            store, big, source="recorder", platform="tiktok", username="race",
            split_seconds=6, identifier_for=lambda o: f"recorder_{o.stem}",
        )
        count2 = store.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        check(count2 == count1, f"second register_media added no rows ({count2} == {count1})")
        check(not res2.any_inserted, "second result has any_inserted False")
        check(res2.all_accounted, "second result has all_accounted True")
    finally:
        store.close()


def test_split_backoff_env_and_prune(tmp: Path) -> None:
    print("\n── media_prep split backoff missing-splitter guard and prune ──")
    src = tmp / "envfail.mp4"
    src.write_bytes(b"x")

    orig_load_run_split = media_prep._load_run_split
    orig_find_cli = media_prep._find_cli
    media_prep._load_run_split = lambda: None
    media_prep._find_cli = lambda: None
    try:
        check(media_prep._split(src) is None,
              "missing splitter: _split() returns None")
        check(not media_prep._splitter_available(),
              "missing splitter: _splitter_available() is False")
    finally:
        media_prep._load_run_split = orig_load_run_split
        media_prep._find_cli = orig_find_cli

    locks_dir = media_prep.paths.locks_dir()
    locks_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    stale = locks_dir / "prep-selftest-stale.backoff"
    fresh = locks_dir / "prep-selftest-fresh.backoff"
    junk = locks_dir / "prep-selftest-junk.backoff"
    stale.write_text(json.dumps({
        "sig": [1, 1],
        "failures": 3,
        "until": now - media_prep._SPLIT_BACKOFF_PRUNE_S - 60,
    }), encoding="utf-8")
    fresh.write_text(json.dumps({
        "sig": [1, 1],
        "failures": 1,
        "until": now + 600,
    }), encoding="utf-8")
    junk.write_text("not json", encoding="utf-8")
    try:
        media_prep._prune_split_backoffs()
        check(not stale.exists(), "prune removes stale backoff file")
        check(not junk.exists(), "prune removes unreadable backoff file")
        check(fresh.exists(), "prune keeps fresh backoff file")
    finally:
        for p in (stale, fresh, junk):
            p.unlink(missing_ok=True)


def test_recover_oversize_skips_backoff(tmp: Path) -> None:
    print("\n── ingest.recover_oversize_failed skips backoff ──")
    from core import ingest

    folder = tmp / "recover"
    folder.mkdir(parents=True)
    stuck = folder / "stuck.mp4"
    nxt = folder / "next.mp4"
    stuck.write_bytes(b"x" * 2000)
    nxt.write_bytes(b"x" * 2000)

    rows = [
        SimpleNamespace(id=1, file_path=str(stuck),
                        last_error=f"x {ingest._OVERSIZE_ERROR_SIG} y"),
        SimpleNamespace(id=2, file_path=str(nxt),
                        last_error=f"x {ingest._OVERSIZE_ERROR_SIG} y"),
    ]
    store = SimpleNamespace(list_items=lambda **kw: rows,
                            rearm_failed=lambda i: False)
    tried: list[Path] = []

    orig_wait = media_prep.split_backoff_wait
    orig_split_for_upload = media_prep.split_for_upload
    os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"] = "1000"
    media_prep.split_backoff_wait = lambda p: 600.0 if Path(p) == stuck else 0.0

    def fake_split_for_upload(p: Path, *args, **kwargs):
        tried.append(Path(p))
        return None

    media_prep.split_for_upload = fake_split_for_upload
    try:
        ingest.recover_oversize_failed(store, max_splits=1)
    finally:
        media_prep.split_backoff_wait = orig_wait
        media_prep.split_for_upload = orig_split_for_upload
        del os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"]

    check(tried == [nxt], "row in backoff takes no split slot; next row is tried")


def test_size_groups() -> None:
    print("\n── size_groups ──")
    S, D, B = (640, 1280), (720, 1280), (544, 988)

    def run(kf):
        return [(g.start, g.last, (g.width, g.height))
                for g in media_prep._size_groups(kf)]

    check(run([(0, *S), (2, *S), (4, *D), (6, *D), (8, *S), (10, *S)])
          == [(0, 2, S), (4, 6, D), (8, 10, S)], "alternating sizes")
    check(run([(0, *S), (2, *S), (3, *B), (200, *D), (202, *D)])
          == [(0, 3, S), (200, 202, D)], "blip then jump")
    check(run([(0, *S), (2, *S), (200, *B), (202, *D), (204, *D)])
          == [(0, 2, S), (200, 200, B), (202, 204, D)],
          "jump then blip is its own group")
    check(run([(0, *B), (2, *S), (4, *S)])
          == [(0, 0, B), (2, 4, S)], "leading blip is its own group")
    check(run([(0, *B), (2, *D), (4, *S), (6, *S)])
          == [(0, 2, B), (4, 6, S)], "leading blip extended by next blip")
    check(run([(0, *S), (2, *S), (4, *B)])
          == [(0, 4, S)], "trailing blip")
    check(run([(0, *S), (2, *S), (3, *B), (4, *S), (6, *S)])
          == [(0, 6, S)], "blip between same sizes")
    check(run([(0, *S), (2, *S), (100, *S), (102, *S)])
          == [(0, 2, S), (100, 102, S)], "jump inside a same-size run")
    check(run([(0, *S), (2, *S), (200, *D)])
          == [(0, 2, S), (200, 200, D)],
          "trailing post-jump keyframe is its own group")
    check(run([(0, *S), (2, *S), (3, *B), (200, *D)])
          == [(0, 3, S), (200, 200, D)], "blip, jump, trailing keyframe")
    check(run([(0, *S)]) == [(0, 0, S)], "single keyframe")
    check(run([]) == [], "empty")


def test_cut_times() -> None:
    print("\n── cut_times ──")
    S, D = (640, 1280), (720, 1280)

    def grp(start, last, size):
        return media_prep._SizeGroup(start, last, size[0], size[1])

    def kfs(start, end, size, step=2):
        return [(t, size[0], size[1]) for t in range(start, end + 1, step)]

    check(media_prep._cut_times([grp(0, 100, S)], 30, kfs(0, 100, S))
          == [30, 60, 90], "single group step cuts")
    check(media_prep._cut_times(
        [grp(0, 2, S), grp(4, 6, D)], 0, kfs(0, 2, S) + kfs(4, 6, D))
          == [3.0], "step 0 gives midpoint switch cut only")
    check(media_prep._cut_times(
        [grp(0, 25, S), grp(30, 50, D)], 10, kfs(0, 25, S) + kfs(30, 50, D))
          == [10, 20, 27.5, 40], "step cuts with midpoint switch cut")
    check(media_prep._cut_times([], 10, []) == [], "no groups")

    kf_run = kfs(0, 28, S) + kfs(30, 48, D) + kfs(50, 100, S)
    check(media_prep._cut_times([grp(0, 100, S)], 30, kf_run)
          == [49.0, 60, 90], "cut moved past absorbed 20 s run")

    kf_blip = kfs(0, 28, S) + [(30, *D)] + kfs(32, 100, S)
    check(media_prep._cut_times([grp(0, 100, S)], 30, kf_blip)
          == [31.0, 60, 90], "cut moved past single-keyframe blip")

    kf_second = (kfs(0, 60, S) + kfs(70, 98, D)
                 + kfs(100, 118, S) + kfs(120, 170, D))
    check(media_prep._cut_times(
        [grp(0, 60, S), grp(70, 170, D)], 30, kf_second)
          == [30, 65.0, 119.0, 130, 160], "cut moved in second group")

    kf_tail = kfs(0, 28, S) + kfs(30, 48, D) + [(50, *S)]
    check(media_prep._cut_times([grp(0, 50, S)], 30, kf_tail) == [],
          "moved cut near group end dropped")

    kf_drop = kfs(0, 28, S) + kfs(30, 60, D)
    check(media_prep._cut_times([grp(0, 60, S)], 30, kf_drop) == [],
          "no matching keyframe dropped when <= 60 s left")

    kf_keep = kfs(0, 28, S) + kfs(30, 100, D)
    check(media_prep._cut_times([grp(0, 100, S)], 30, kf_keep) == [30],
          "no matching keyframe kept when > 60 s left")

    kf_far = kfs(0, 98, S) + kfs(100, 168, D) + kfs(170, 200, S)
    check(media_prep._cut_times([grp(0, 200, S)], 100, kf_far) == [100],
          "cut move over max shift unchanged")

    kf_gap = [(t, *S) for t in (0, 10, 30, 40, 50)]
    check(media_prep._cut_times([grp(0, 50, S)], 10, kf_gap) == [10, 20, 40],
          "cuts sharing opening keyframe keep first")

    kf_merged = kfs(0, 24, S) + kfs(26, 44, D) + kfs(46, 100, S)
    merged = media_prep._merge_short_groups(media_prep._size_groups(kf_merged))
    cuts = media_prep._cut_times(merged, 30, kf_merged)
    check(bool(cuts) and all(
        next(k for k in kf_merged if k[0] >= c)[1:] == S for c in cuts),
        "merged duet cuts land on solo keyframes")


def test_merge_short_groups() -> None:
    print("\n── merge_short_groups ──")
    S, D = (640, 1280), (720, 1280)

    def grp(start, last, size):
        return media_prep._SizeGroup(start, last, size[0], size[1])

    def run(groups):
        return [(g.start, g.last, (g.width, g.height))
                for g in media_prep._merge_short_groups(groups)]

    check(run([grp(0, 100, S), grp(102, 110, D), grp(112, 200, S)])
          == [(0, 200, S)], "short middle merges into prev then joins next")
    check(run([grp(0, 10, D), grp(12, 200, S)])
          == [(0, 10, D), (12, 200, S)], "short leading stays separate")
    check(run([grp(0, 100, S), grp(300, 300, D)])
          == [(0, 100, S), (300, 300, D)],
          "short group after jump stays separate")
    check(run([grp(0, 100, S), grp(102, 200, D)])
          == [(0, 100, S), (102, 200, D)],
          "two long groups remain unchanged")
    check(run([grp(0, 100, S), grp(102, 110, D), grp(300, 400, S)])
          == [(0, 110, S), (300, 400, S)],
          "short middle merges into prev, jump blocks next")
    check(run([grp(0, 10, D), grp(12, 30, S), grp(32, 900, D)])
          == [(0, 900, D)],
          "short leading absorbs short middle then joins long")
    check(run([grp(0, 100, S), grp(300, 310, D), grp(312, 400, S)])
          == [(0, 100, S), (300, 310, D), (312, 400, S)],
          "short group after jump does not merge into next")
    check(run([grp(0, 100, S), grp(102, 120, D), grp(140, 200, S)])
          == [(0, 100, S), (102, 120, D), (140, 200, S)],
          "length spans to next start when adjacent")
    check(run([]) == [], "empty")


def _make_duet(tmp: Path, name: str) -> tuple[Path, Path]:
    a_flv = tmp / f"{name}_a.flv"
    b_flv = tmp / f"{name}_b.flv"
    joined_flv = tmp / f"{name}_joined.flv"
    joined_mp4 = tmp / f"{name}_joined.mp4"
    list_txt = tmp / f"{name}_list.txt"
    _ffmpeg(["-f", "lavfi", "-i", "testsrc=size=240x160:rate=10:duration=4",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
             "-c:v", "libx264", "-g", "10", "-pix_fmt", "yuv420p",
             "-c:a", "aac", str(a_flv)])
    _ffmpeg(["-f", "lavfi", "-i", "testsrc=size=320x160:rate=10:duration=4",
             "-f", "lavfi", "-i", "sine=frequency=660:duration=4",
             "-c:v", "libx264", "-g", "10", "-pix_fmt", "yuv420p",
             "-c:a", "aac", str(b_flv)])
    list_txt.write_text(f"file '{a_flv}'\nfile '{b_flv}'\n")
    _ffmpeg(["-f", "concat", "-safe", "0", "-i", str(list_txt),
             "-c", "copy", str(joined_flv)])
    _ffmpeg(["-i", str(joined_flv), "-c", "copy",
             "-movflags", "+faststart", str(joined_mp4)])
    return joined_flv, joined_mp4


def test_duet_split(tmp: Path) -> None:
    print("\n── duet split on size change ──")
    if media_prep._load_run_split() is None:
        print("  skip: AutoSplitter unavailable")
        return
    _, joined_mp4 = _make_duet(tmp, "duet")
    orig_min = media_prep._MIN_GROUP_S
    media_prep._MIN_GROUP_S = 1.0
    try:
        res = media_prep.prepare(joined_mp4, split_seconds=600)
    finally:
        media_prep._MIN_GROUP_S = orig_min
    check(res.ok, "duet prepare succeeded")
    check(res.transformed, "duet prepare transformed")
    check(res.individual, "duet prepare individual")
    check(len(res.outputs) == 2, "duet split produced two outputs")
    w1 = {w for _, w, _ in (media_prep._keyframes(res.outputs[0]) or [])}
    w2 = {w for _, w, _ in (media_prep._keyframes(res.outputs[1]) or [])}
    check(w1 == {240}, "first output keyframes are all 240 wide")
    check(w2 == {320}, "second output keyframes are all 320 wide")
    for p in res.outputs:
        p.unlink(missing_ok=True)


def test_duet_size_only_split(tmp: Path) -> None:
    print("\n── duet split on size change (over ceiling, no split_seconds) ──")
    if media_prep._load_run_split() is None:
        print("  skip: AutoSplitter unavailable")
        return
    _, joined_mp4 = _make_duet(tmp, "duet_size_only")
    size = joined_mp4.stat().st_size
    orig_min = media_prep._MIN_GROUP_S
    media_prep._MIN_GROUP_S = 1.0
    os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"] = str(size - 1)
    os.environ["ARCHIVER_SPLIT_CHUNK_BYTES"] = str(size)
    try:
        res = media_prep.prepare(joined_mp4)
    finally:
        media_prep._MIN_GROUP_S = orig_min
        del os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"]
        del os.environ["ARCHIVER_SPLIT_CHUNK_BYTES"]
    check(res.ok, "duet size-only prepare succeeded")
    check(len(res.outputs) == 2, "duet size-only split produced two outputs")
    w1 = {w for _, w, _ in (media_prep._keyframes(res.outputs[0]) or [])}
    w2 = {w for _, w, _ in (media_prep._keyframes(res.outputs[1]) or [])}
    check(w1 == {240}, "first output keyframes are all 240 wide")
    check(w2 == {320}, "second output keyframes are all 320 wide")
    for p in res.outputs:
        p.unlink(missing_ok=True)


def test_duet_converted_split(tmp: Path) -> None:
    print("\n── duet split after conversion ──")
    if media_prep._load_run_split() is None:
        print("  skip: AutoSplitter unavailable")
        return
    joined_flv, joined_mp4 = _make_duet(tmp, "duet_converted")
    joined_mp4.unlink(missing_ok=True)
    orig_min = media_prep._MIN_GROUP_S
    media_prep._MIN_GROUP_S = 1.0
    try:
        res = media_prep.prepare(joined_flv, split_seconds=600)
    finally:
        media_prep._MIN_GROUP_S = orig_min
    check(res.ok, "duet converted prepare succeeded")
    check(res.converted, "duet converted prepare converted")
    check(len(res.outputs) == 2, "duet converted split produced two outputs")
    w1 = {w for _, w, _ in (media_prep._keyframes(res.outputs[0]) or [])}
    w2 = {w for _, w, _ in (media_prep._keyframes(res.outputs[1]) or [])}
    check(w1 == {240}, "first output keyframes are all 240 wide")
    check(w2 == {320}, "second output keyframes are all 320 wide")
    for p in res.outputs:
        p.unlink(missing_ok=True)


def test_config_change_unsplit(tmp: Path) -> None:
    print("\n── config change unsplit ──")
    if media_prep._load_run_split() is None:
        print("  skip: AutoSplitter unavailable")
        return
    a_flv = tmp / "cfg_unsplit_a.flv"
    b_flv = tmp / "cfg_unsplit_b.flv"
    joined_flv = tmp / "cfg_unsplit_joined.flv"
    joined_mp4 = tmp / "cfg_unsplit_joined.mp4"
    flv_copy = tmp / "cfg_unsplit_flv_only.flv"
    single_mp4 = tmp / "cfg_unsplit_single.mp4"
    # Live recordings omit duration/filesize in the FLV header; keeping either clip's makes conversion reject the joined file.
    _ffmpeg(["-f", "lavfi", "-i", "testsrc=size=240x160:rate=10:duration=4",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
             "-c:v", "libx264", "-g", "10", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-flvflags", "no_duration_filesize", str(a_flv)])
    _ffmpeg(["-f", "lavfi", "-i", "testsrc=size=320x160:rate=10:duration=4",
             "-f", "lavfi", "-i", "sine=frequency=660:duration=4",
             "-c:v", "libx264", "-g", "10", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-output_ts_offset", "4.1",
             "-flvflags", "no_duration_filesize", str(b_flv)])
    # Concat demuxer does not preserve multiple avcC entries; append raw FLV tags past the 13-byte header.
    joined_flv.write_bytes(a_flv.read_bytes() + b_flv.read_bytes()[13:])
    flv_copy.write_bytes(joined_flv.read_bytes())
    _ffmpeg(["-i", str(joined_flv), "-c", "copy",
             "-movflags", "+faststart", str(joined_mp4)])
    _ffmpeg(["-i", str(a_flv), "-c", "copy",
             "-movflags", "+faststart", str(single_mp4)])

    check(joined_mp4.read_bytes().count(b"avcC") > 1,
          "fixture mp4 lists multiple configurations")

    outputs: list[Path] = []
    try:
        res_nosplit = media_prep.prepare(joined_mp4)
        outputs.extend(res_nosplit.outputs)
        check(res_nosplit.ok, "prepare without split_seconds succeeded")
        check(not res_nosplit.transformed,
              "prepare without split_seconds not transformed")
        check(len(res_nosplit.outputs) == 1
              and res_nosplit.outputs[0].resolve() == joined_mp4.resolve(),
              "prepare without split_seconds returned mp4 untouched")

        size = joined_mp4.stat().st_size
        prev_max = os.environ.get("ARCHIVER_TG_MAX_UPLOAD_BYTES")
        os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"] = str(size - 1)
        try:
            cuts = media_prep._plan_cuts(joined_mp4, size, 8.0, 600, size - 1)
        finally:
            if prev_max is None:
                os.environ.pop("ARCHIVER_TG_MAX_UPLOAD_BYTES", None)
            else:
                os.environ["ARCHIVER_TG_MAX_UPLOAD_BYTES"] = prev_max
        check(all(t < 8.5 for t in cuts), "planned cuts stay before end")

        res = media_prep.prepare(joined_mp4, split_seconds=600)
        outputs.extend(res.outputs)
        check(res.ok, "config-change mp4 prepare succeeded")
        check(res.transformed, "config-change mp4 prepare transformed")
        check(res.individual, "config-change mp4 prepare individual")
        check(len(res.outputs) == 1, "config-change mp4 produced one output")
        if res.outputs:
            check(res.outputs[0].read_bytes().count(b"avcC") == 1,
                  "config-change mp4 output lists one configuration")
            widths = {w for _, w, _ in (media_prep._keyframes(res.outputs[0]) or [])}
            check(widths == {240, 320},
                  "config-change mp4 output keyframes have widths {240, 320}")

        res_flv = media_prep.prepare(flv_copy, split_seconds=600)
        outputs.extend(res_flv.outputs)
        check(res_flv.ok, "config-change flv prepare succeeded")
        check(res_flv.converted, "config-change flv prepare converted")
        check(len(res_flv.outputs) == 1, "config-change flv produced one output")
        if res_flv.outputs:
            check(res_flv.outputs[0].read_bytes().count(b"avcC") == 1,
                  "config-change flv output lists one configuration")

        res_single = media_prep.prepare(single_mp4, split_seconds=600)
        outputs.extend(res_single.outputs)
        check(res_single.ok, "single-config mp4 prepare succeeded")
        check(not res_single.transformed, "single-config mp4 not transformed")
        check(len(res_single.outputs) == 1
              and res_single.outputs[0].resolve() == single_mp4.resolve(),
              "single-config mp4 passed through untouched")
    finally:
        for p in outputs:
            p.unlink(missing_ok=True)


def test_duet_labels(tmp: Path) -> None:
    print("\n── duet labels ──")
    solo = tmp / "labels_solo.mp4"
    duet = tmp / "labels_duet.mp4"
    black = tmp / "labels_black.mp4"
    specs = [
        (solo, "testsrc=size=240x320:rate=10:duration=4", None),
        (duet, "testsrc=size=240x160:rate=10:duration=4", "pad=240:320:0:80:black"),
        (black, "color=c=black:size=240x320:rate=10:duration=4", None),
    ]
    for path, src, vf in specs:
        args = ["-y", "-f", "lavfi", "-i", src]
        if vf is not None:
            args += ["-vf", vf]
        args += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(path)]
        _ffmpeg(args)

    check(
        media_prep.duet_labels([solo, duet]) == ["solo", "duet"],
        "duet_labels identifies solo and duet parts",
    )
    check(
        media_prep.duet_labels([solo]) == [],
        "duet_labels returns [] when no part has bars",
    )
    check(
        media_prep._has_bars(black) is None,
        "_has_bars returns None for all-black video",
    )
    check(
        media_prep.duet_labels([black, duet]) == ["", "duet"],
        "duet_labels leaves unknown part label empty",
    )
    check(
        media_prep._has_bars(duet, deadline=time.monotonic() - 1) is None,
        "_has_bars returns None when deadline has passed",
    )
    orig_budget = media_prep._LABEL_BUDGET_S
    media_prep._LABEL_BUDGET_S = 0.0
    try:
        budget_res = media_prep.duet_labels([duet])
    finally:
        media_prep._LABEL_BUDGET_S = orig_budget
    check(
        budget_res == [],
        "duet_labels returns [] when label budget is exhausted",
    )


def main() -> None:
    print("media_prep self-test")
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir()
        prev_cfg = os.environ.get("ARCHIVER_CONFIG_HOME")
        os.environ["ARCHIVER_CONFIG_HOME"] = str(cfg_dir)
        try:
            test_decisions(tmp)
            test_split(tmp)
            test_split_seconds(tmp)
            test_duet_split(tmp)
            test_duet_size_only_split(tmp)
            test_duet_converted_split(tmp)
            test_config_change_unsplit(tmp)
            test_duet_labels(tmp)
            test_split_via_cli(tmp)
            test_ingest_folder(tmp)
            test_delete_after_split_off(tmp)
            test_flv_not_kept_as_document(tmp)
            test_prep_lock_busy(tmp)
            test_convert_publishes_atomically(tmp)
            test_convert_never_clobbers(tmp)
            test_streamable_temp_hidden(tmp)
            test_kill_between_convert_and_split(tmp)
            test_split_backoff(tmp)
            test_cleanup_split_debris(tmp)
            test_race_source_retired_before_lock(tmp)
            test_race_source_retired_during_split(tmp)
            test_split_for_upload_source_retired(tmp)
            test_second_split_adds_no_rows(tmp)
            test_split_backoff_env_and_prune(tmp)
            test_recover_oversize_skips_backoff(tmp)
        finally:
            if prev_cfg is None:
                os.environ.pop("ARCHIVER_CONFIG_HOME", None)
            else:
                os.environ["ARCHIVER_CONFIG_HOME"] = prev_cfg
    test_clean_upload_name()
    test_size_groups()
    test_cut_times()
    test_merge_short_groups()
    test_split_seconds_from_minutes()
    print(f"\nALL PASS ({_checks} checks)")


if __name__ == "__main__":
    main()
