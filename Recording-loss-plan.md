# Plan: stop recording loss, then close the smaller gaps

Temporary file, indexed in `AGENTS.md` Carryover. One part per session, in order (owner, 2026-12-21).
Code is written through TriAPI; Claude plans, checks and applies. TriAPI cost per part is not estimated.

## Progress
- [x] Session 1: archiver deletes recorder parts (F44)
- [x] Session 2: lost recordings visible in health (F45)
- [x] Session 3: `/record` leaves recorder off (F46)
- [x] Session 4: failed TikTok scans count as complete (F47)
- [x] Session 5: TikTok photo pass times out (F48)
- [ ] Session 6: walk gaps F49, F50, F51 (before the full-history re-run)
- [ ] Owner: Wi-Fi (waits until the owner is home; does not block Session 6)
- [ ] Last, before Cleanup: re-run full history for the users in the list
- [ ] Cleanup

## Session 6: walk gaps (findings in `AGENTS.md`)
- F49, proposed: only non-permanent failures count toward the yt-dlp cap and the gallery-dl consecutive-failure break.
- F50, proposed: a clean gallery-dl run with no archive entry for the post is a retryable failure.
- F51, proposed: count a resume walk only when extraction ran; an `AuthError` attempt restores the prior count.
- `reset user` leaves the `open_walk` marker behind; clear it there too.
- From F44, untested: a second split can succeed and repeat work; confirm by test that dedup suppresses the copies.
- Tests: 10 permanent videos then a good one; format-less video post; partial walk, then auth failures, then resume.

## Re-run full history (owner approved, 2026-12-21)
- Users: `$CONFIG/archiver-suite/f47-rearm-users.txt`: failed walks (F47) plus users with photo posts never fetched (F48).
- `f48-backup/` beside it holds the old yt-dlp archives and `missing-photo-ids.txt`; check those ids against the photo archives after the run, then delete it.
- `missing-photo-ids.txt` is the only record of the missing posts; the soundtracks were deleted (owner, 2026-12-22).
- Only when all fixes are done and the dispatcher queue is drained (owner, 2026-12-21), and the Wi-Fi check below passes.
- Skip names no longer on the roster.
- For each: `ItemStore.rearm_full_history("tiktok", user)` and `platforms.close_walk`; the loop then walks them. Delete the list afterwards.
- Expect a batch of old posts to be sent.

## Owner: Wi-Fi
- Owner is away from home (2026-12-21); reboot the AT&T gateway on return. If drops return, turn off band steering or use Ethernet.
- The gateway steers this machine to 5 GHz, where authentication times out; about 1,500 drops a day since 2026-12-20.
- Check: `no lease` events in the NetworkManager log return to under 20 a day.

## Every session
- Before coding: recheck callers. After: relevant selftests plus all seam checks.
- Restart affected workers only when nothing is recording, then run `ops health`.
- Tick Progress here, delete the fixed finding from `AGENTS.md`, commit and push.
- Undo is a git revert plus restart; no database migration.

## Cleanup (last session)
- Move lasting traps and decisions to `AGENTS.md`.
- Delete this file and its Carryover and Index entries; grep for `Recording-loss-plan` to confirm none remain.

## Not recoverable
- 6 parts of `ptr.k04_1797701781` and 3 of `micah.yuantian_1796691657`: no copies found.
