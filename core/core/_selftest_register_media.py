"""
Validation harness for core.ingest.register_media — the media-prep layer over
register_file that the recorder's live enqueue and startup sweep now share, so a
big recording can never be enqueued whole onto Telegram's FilePartsInvalid wall.

The prep step (ffmpeg/AutoSplitter) is exercised by _selftest_media_prep; here
we pin the SEAM logic deterministically by stubbing media_prep.prepare to return
each PrepResult shape, then assert what register_media did with a REAL temp
ItemStore: rows inserted, split parts share one album group_key, per-output
identifier/caption overrides applied, and the original retired only when prep
transformed it AND every output was accounted for.

Run: PYTHONPATH=core python core/core/_selftest_register_media.py
"""

import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import ItemStore, register_media                   # noqa: E402
from core import ingest                                      # noqa: E402
from core.ingest import IngestOutcome                         # noqa: E402
from core.media_prep import PrepResult                        # noqa: E402

OK = "✓"
_checks = 0


def check(cond: bool, label: str) -> None:
    global _checks
    _checks += 1
    if not cond:
        print(f"✗ FAIL: {label}")
        raise SystemExit(1)
    print(f"{OK} {label}")


def _make_stable_file(path: Path, *, kb: int = 1) -> Path:
    """A real on-disk file big enough and old enough to pass stability.is_stable
    instantly (no 1.5s probe sleep)."""
    path.write_bytes(os.urandom(kb * 1024))
    old = time.time() - 3600
    os.utime(path, (old, old))
    return path


def _rows(store: ItemStore) -> list[dict]:
    cur = store.conn.execute(
        "SELECT identifier, file_path, caption, group_key, source, platform, "
        "username, priority FROM items ORDER BY id")
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _run(tmp: Path) -> None:
    # ── 1. passthrough: an already-streamable in-ceiling file → one row,
    #       no album key, original NOT retired (it IS the upload). ───────────
    store = ItemStore.open(str(tmp / "pass.db"))
    src = _make_stable_file(tmp / "clip.mp4")
    retired: list[Path] = []
    ingest.media_prep.prepare = (                              # type: ignore
        lambda p, split_seconds=None: PrepResult.passthrough(p))
    res = register_media(
        store, src, source="recorder", platform="tiktok", username="alice",
        caption="cap-alice", retire_original=retired.append,
        identifier_for=lambda o: f"recorder_{o.stem}",
        caption_for=lambda o: f"@alice · {o.stem}",
    )
    rows = _rows(store)
    check(res.prep_ok and res.transformed is False, "passthrough: prep ok, not transformed")
    check(res.outcomes == [IngestOutcome.INSERTED], "passthrough: one INSERTED output")
    check(res.any_inserted, "passthrough: any_inserted True")
    check(len(rows) == 1 and rows[0]["group_key"] is None,
          "passthrough: single row, no album group_key")
    check(rows[0]["identifier"] == "recorder_clip", "passthrough: identifier_for applied")
    check(rows[0]["caption"] == "@alice · clip", "passthrough: caption_for applied")
    check(retired == [], "passthrough: original NOT retired (it is the upload)")
    check(rows[0]["priority"] == 100,
          "passthrough: priority NOT demoted (only split parts are)")
    store.close()

    # ── 2. oversize split: 3 parts → 3 rows sharing ONE album key, and the
    #       original retired exactly once (all parts accounted). ─────────────
    store = ItemStore.open(str(tmp / "split.db"))
    big = _make_stable_file(tmp / "big.mp4")
    parts = [_make_stable_file(tmp / f"big_part{i:03d}.mp4") for i in range(3)]
    retired = []
    ingest.media_prep.prepare = (                             # type: ignore
        lambda p, split_seconds=None: PrepResult(
            outputs=parts, transformed=True, individual=True))
    res = register_media(
        store, big, source="recorder", platform="tiktok", username="bob",
        caption="cap-bob", retire_original=retired.append,
        identifier_for=lambda o: f"recorder_{o.stem}",
    )
    rows = _rows(store)
    check(res.outcomes == [IngestOutcome.INSERTED] * 3, "split: 3 INSERTED outputs")
    check(len(rows) == 3, "split: 3 rows enqueued")
    gks = {r["group_key"] for r in rows}
    check(len(gks) == 1 and None not in gks,
          "split: all parts share ONE non-null album group_key")
    check({r["identifier"] for r in rows} == {f"recorder_big_part{i:03d}" for i in range(3)},
          "split: per-part identifier_for applied")
    check(res.transformed and retired == [big],
          "split: original retired exactly once (all parts accounted)")
    check(all(r["priority"] == 100 + ingest.SPLIT_PART_PRIORITY_DEMOTE
              for r in rows),
          "split: every part demoted by SPLIT_PART_PRIORITY_DEMOTE")
    store.close()

    # ── 3. split with one UNSTABLE part → original NOT retired (bytes would
    #       be lost). The stable parts still enqueue. ────────────────────────
    store = ItemStore.open(str(tmp / "partial.db"))
    big2 = _make_stable_file(tmp / "big2.mp4")
    good = _make_stable_file(tmp / "big2_part000.mp4")
    unstable = tmp / "big2_part001.mp4.part"      # .part suffix → never stable
    unstable.write_bytes(os.urandom(2048))
    retired = []
    ingest.media_prep.prepare = (                             # type: ignore
        lambda p, split_seconds=None: PrepResult(
            outputs=[good, unstable], transformed=True, individual=True))
    res = register_media(
        store, big2, source="recorder", platform="tiktok", username="cara",
        retire_original=retired.append)
    check(IngestOutcome.UNSTABLE in res.outcomes, "partial: unstable part reported UNSTABLE")
    check(res.all_accounted is False, "partial: not all_accounted (an output failed)")
    check(retired == [], "partial: original KEPT (a part failed to register — no data loss)")
    store.close()

    # ── 4. prep failure → no rows, prep_ok False, original kept. ────────────
    store = ItemStore.open(str(tmp / "fail.db"))
    bad = _make_stable_file(tmp / "bad.mkv")
    retired = []
    ingest.media_prep.prepare = (                             # type: ignore
        lambda p, split_seconds=None: PrepResult.failed("conversion failed"))
    res = register_media(
        store, bad, source="recorder", platform="tiktok", username="dan",
        retire_original=retired.append)
    check(res.prep_ok is False and res.error == "conversion failed",
          "prep-fail: prep_ok False with error surfaced")
    check(res.outcomes == [] and not res.any_inserted, "prep-fail: nothing enqueued")
    check(_rows(store) == [], "prep-fail: no rows written")
    check(retired == [], "prep-fail: original kept on disk")
    store.close()

    # ── 5. split_seconds is threaded through to media_prep.prepare ──
    seen: dict = {}

    def _spy(p, split_seconds=None):
        seen["seconds"] = split_seconds
        return PrepResult.passthrough(p)

    ingest.media_prep.prepare = _spy                          # type: ignore
    store = ItemStore.open(str(tmp / "thr.db"))
    f = _make_stable_file(tmp / "thr.mp4")
    register_media(store, f, source="recorder", platform="tiktok",
                   username="e", split_seconds=900.0)
    check(seen.get("seconds") == 900.0,
          "split mode: split_seconds forwarded to media_prep.prepare")
    store.close()

    # ── 6. mark_duets labels split part captions ──
    duet_calls: list = []

    def _duet_spy(p):
        duet_calls.append(p)
        return ["solo", "", "duet"]

    ingest.media_prep.duet_labels = _duet_spy                 # type: ignore
    parts = [_make_stable_file(tmp / f"live_part{i:03d}.mp4") for i in range(3)]
    ingest.media_prep.prepare = (                             # type: ignore
        lambda p, split_seconds=None: PrepResult(
            outputs=parts, transformed=True, individual=True
        )
    )
    store = ItemStore.open(str(tmp / "duet.db"))
    live = _make_stable_file(tmp / "live.mp4")
    register_media(
        store, live, source="recorder", platform="tiktok", username="f",
        caption_for=lambda o: f"@f · {o.stem}",
        identifier_for=lambda o: f"recorder_{o.stem}",
        mark_duets=True,
    )
    check(
        [r["caption"] for r in _rows(store)] == [
            "@f · live_part000 · solo",
            "@f · live_part001",
            "@f · live_part002 · duet",
        ],
        "mark_duets=True: appends non-empty duet labels to split captions",
    )
    check(duet_calls == [parts],
          "mark_duets=True: duet_labels called once with split parts")
    store.close()

    parts2 = [_make_stable_file(tmp / f"live2_part{i:03d}.mp4") for i in range(3)]
    ingest.media_prep.prepare = (                             # type: ignore
        lambda p, split_seconds=None: PrepResult(
            outputs=parts2, transformed=True, individual=True
        )
    )
    store2 = ItemStore.open(str(tmp / "duet_off.db"))
    live2 = _make_stable_file(tmp / "live2.mp4")
    register_media(
        store2, live2, source="recorder", platform="tiktok", username="f",
        caption_for=lambda o: f"@f · {o.stem}",
        identifier_for=lambda o: f"recorder_{o.stem}",
    )
    check(
        [r["caption"] for r in _rows(store2)] == [
            "@f · live2_part000",
            "@f · live2_part001",
            "@f · live2_part002",
        ],
        "mark_duets=False: split captions carry no duet label",
    )
    check(len(duet_calls) == 1,
          "mark_duets=False: duet_labels not called")
    store2.close()

    ingest.media_prep.prepare = (                             # type: ignore
        lambda p, split_seconds=None: PrepResult.passthrough(p)
    )
    store3 = ItemStore.open(str(tmp / "duet_pass.db"))
    live3 = _make_stable_file(tmp / "live3.mp4")
    register_media(
        store3, live3, source="recorder", platform="tiktok", username="f",
        caption_for=lambda o: f"@f · {o.stem}",
        identifier_for=lambda o: f"recorder_{o.stem}",
        mark_duets=True,
    )
    check(len(duet_calls) == 1,
          "mark_duets=True passthrough: duet_labels not called")
    store3.close()

    # ── 7. reconnect session: explicit group_key keeps priority 100 and
    #       preserves A part 0, A part 1, B send/claim order. ────────────────
    parts_a = [_make_stable_file(tmp / f"seg_a_part{i:03d}.mp4") for i in range(2)]
    ingest.media_prep.prepare = (                             # type: ignore
        lambda p, split_seconds=None: PrepResult(
            outputs=parts_a, transformed=True, individual=True
        )
    )
    store4 = ItemStore.open(str(tmp / "reconnect.db"))
    seg_a = _make_stable_file(tmp / "seg_a.mp4")
    register_media(
        store4, seg_a, source="recorder", platform="tiktok", username="f",
        caption_for=lambda o: f"@f · {o.stem}",
        identifier_for=lambda o: f"recorder_{o.stem}",
        group_key="session_1",
        mark_duets=False,
    )
    ingest.media_prep.prepare = (                             # type: ignore
        lambda p, split_seconds=None: PrepResult.passthrough(p)
    )
    seg_b = _make_stable_file(tmp / "seg_b.mp4")
    register_media(
        store4, seg_b, source="recorder", platform="tiktok", username="f",
        caption_for=lambda o: f"@f · {o.stem}",
        identifier_for=lambda o: f"recorder_{o.stem}",
        group_key="session_1",
        mark_duets=False,
    )
    rows4 = _rows(store4)
    check(
        len(rows4) == 3 and all(r["priority"] == 100 for r in rows4),
        "reconnect: explicit group_key keeps priority 100 on all rows",
    )
    expected_order = [parts_a[0].name, parts_a[1].name, seg_b.name]
    by_id = dict(
        store4.conn.execute("SELECT id, file_path FROM items").fetchall()
    )
    group_ids = store4.group_item_ids("tiktok", "f", "session_1")
    check(
        [Path(by_id[i]).name for i in group_ids] == expected_order,
        "reconnect: group_item_ids yields A part 0, A part 1, B",
    )
    claimed = store4.claim_batch()
    check(
        [Path(item.file_path).name for item in claimed] == expected_order,
        "reconnect: claim_batch returns A part 0, A part 1, B",
    )
    store4.close()

    # ── 8. mark_duets=True with all-solo (duet_labels -> []) keeps both
    #       split rows registered with unchanged captions. ───────────────────
    ingest.media_prep.duet_labels = lambda p: []              # type: ignore
    parts_solo = [_make_stable_file(tmp / f"solo_part{i:03d}.mp4") for i in range(2)]
    ingest.media_prep.prepare = (                             # type: ignore
        lambda p, split_seconds=None: PrepResult(
            outputs=parts_solo, transformed=True, individual=True
        )
    )
    store5 = ItemStore.open(str(tmp / "duet_all_solo.db"))
    live5 = _make_stable_file(tmp / "live5.mp4")
    register_media(
        store5, live5, source="recorder", platform="tiktok", username="f",
        caption_for=lambda o: f"@f · {o.stem}",
        identifier_for=lambda o: f"recorder_{o.stem}",
        mark_duets=True,
    )
    check(
        [r["caption"] for r in _rows(store5)] == [
            "@f · solo_part000",
            "@f · solo_part001",
        ],
        "mark_duets=True all-solo: both rows registered, captions unchanged",
    )
    store5.close()

    # 9. Split group becomes visible atomically to another connection
    def _peer_row_count(db_path: str) -> int:
        import sqlite3

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            return conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        finally:
            conn.close()

    parts_atomic = [_make_stable_file(tmp / f"atomic_part{i:03d}.mp4") for i in range(4)]
    ingest.media_prep.prepare = (                             # type: ignore
        lambda p, split_seconds=None: PrepResult(
            outputs=parts_atomic, transformed=True, individual=True
        )
    )
    db6_path = str(tmp / "atomic_split.db")
    store6 = ItemStore.open(db6_path)
    live6 = _make_stable_file(tmp / "live6.mp4")

    orig_full_hash = ingest.full_hash
    orig_add_item = store6.add_item
    counts_during_hash: list[int] = []
    counts_after_insert: list[int] = []

    def _spy_full_hash(*args, **kwargs):
        counts_during_hash.append(_peer_row_count(db6_path))
        return orig_full_hash(*args, **kwargs)

    def _spy_add_item(*args, **kwargs):
        result = orig_add_item(*args, **kwargs)
        counts_after_insert.append(_peer_row_count(db6_path))
        return result

    ingest.full_hash = _spy_full_hash                         # type: ignore
    store6.add_item = _spy_add_item                           # type: ignore
    try:
        register_media(
            store6, live6, source="recorder", platform="tiktok", username="g",
            caption_for=lambda o: f"@g · {o.stem}",
            identifier_for=lambda o: f"recorder_{o.stem}",
        )
    finally:
        ingest.full_hash = orig_full_hash
        store6.add_item = orig_add_item                       # type: ignore

    check(
        bool(counts_during_hash) and all(c == 0 for c in counts_during_hash),
        "atomic split: peer connection sees 0 rows during every hash call",
    )
    check(
        bool(counts_after_insert) and all(c == 0 for c in counts_after_insert),
        "atomic split: peer connection sees 0 rows after every insert",
    )
    check(
        _peer_row_count(db6_path) == 4,
        "atomic split: peer connection sees all 4 rows after register_media returns",
    )
    check(
        len(counts_during_hash) == 4,
        "atomic split: ingest.full_hash called exactly 4 times",
    )
    if not live6.exists():
        live6 = _make_stable_file(tmp / "live6.mp4")
    repeat_outcomes = register_media(
        store6, live6, source="recorder", platform="tiktok", username="g",
        caption_for=lambda o: f"@g · {o.stem}",
        identifier_for=lambda o: f"recorder_{o.stem}",
    ).outcomes
    check(
        len(repeat_outcomes) == 4
        and all(o == IngestOutcome.ALREADY_KNOWN for o in repeat_outcomes),
        "atomic split repeat: all outcomes are ALREADY_KNOWN",
    )
    check(
        all(p.exists() for p in parts_atomic),
        "atomic split repeat: all 4 part files still exist on disk",
    )
    check(
        len(_rows(store6)) == 4,
        "atomic split repeat: store still has 4 rows",
    )
    store6.close()

    single_atomic = _make_stable_file(tmp / "atomic_single.mp4")
    ingest.media_prep.prepare = (                             # type: ignore
        lambda p, split_seconds=None: PrepResult(
            outputs=[p], transformed=False, individual=False
        )
    )
    store7 = ItemStore.open(str(tmp / "atomic_single.db"))
    register_media(
        store7, single_atomic, source="recorder", platform="tiktok", username="h",
        caption_for=lambda o: f"@h · {o.stem}",
        identifier_for=lambda o: f"recorder_{o.stem}",
    )
    check(
        len(_rows(store7)) == 1,
        "atomic split: single-file passthrough still inserts 1 row",
    )
    store7.close()


def main() -> int:
    _orig = ingest.media_prep.prepare
    _orig_duet = ingest.media_prep.duet_labels
    try:
        with tempfile.TemporaryDirectory() as d:
            _run(Path(d))
    finally:
        ingest.media_prep.prepare = _orig                     # type: ignore
        ingest.media_prep.duet_labels = _orig_duet            # type: ignore
    print(f"\nALL PASS ({_checks} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
