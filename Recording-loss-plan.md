# Plan: stop recording loss, then close the smaller gaps

Temporary file, indexed in `AGENTS.md` Carryover. One part per session, in order (owner, 2026-12-21).
Code is written through TriAPI; Claude plans, checks and applies. TriAPI cost per part is not estimated.

## Progress
- [x] Session 1: archiver deletes recorder parts (F44)
- [x] Session 2: lost recordings visible in health (F45)
- [x] Session 3: `/record` leaves recorder off (F46)
- [x] Session 4: failed TikTok scans count as complete (F47)
- [x] Session 5: TikTok photo pass times out (F48)
- [x] Session 6: walk gaps F49, F50, F51
- [ ] Owner: Wi-Fi (waits until the owner is home)
- [ ] Last, before Cleanup: re-run full history for the users in the list
- [ ] Cleanup

## Re-run full history (owner approved, 2026-12-21)
- Users: `$CONFIG/archiver-suite/f47-rearm-users.txt`: failed walks (F47) plus users with photo posts never fetched (F48).
- `f48-backup/` beside it holds the old yt-dlp archives and `missing-photo-ids.txt`; check those ids against the photo archives after the run, then delete it.
- `missing-photo-ids.txt` is the only record of the missing posts; the soundtracks were deleted (owner, 2026-12-22).
- Start when the Wi-Fi check below passes and the queue has no failed or sending rows; groups waiting to fill an album may stay pending (owner, 2026-12-22).
- After the run also check posts `7574315841924140318`, `7720788749738593569`: live, never saved, absent from `missing-photo-ids.txt`.
- Skip names no longer on the roster.
- All 49 users re-armed 2026-12-23 12:20; do not re-arm again. The TikTok lane walks them on its next passes.
- Progress: `select username from checkpoints where platform='tiktok' and full_history_done=0`; the run is done when no listed user remains. Then delete the list.
- Expect a batch of old posts to be sent.

## Owner: Wi-Fi
- Owner is away from home (2026-12-21); reboot the AT&T gateway on return. If drops return, turn off band steering or use Ethernet.
- The gateway steers this machine to 5 GHz, where authentication times out; about 1,500 drops a day since 2026-12-20.
- Check counts breaks, not `no lease` lines (4 per break): `journalctl -u NetworkManager --since "24 hours ago" | grep -c "(wls1): supplicant interface state: completed -> "`.
- Accepted for the re-run: about 20 breaks a day of 2 to 6 s, as measured 2026-12-23; start after 12:15 that day (owner, 2026-12-23).

## Every session
- Before coding: recheck callers. After: relevant selftests plus all seam checks.
- Restart affected workers by the restart gates in `AGENTS.md` Carryover, then run `ops health`.
- Tick Progress here, delete the fixed finding from `AGENTS.md`, commit and push.
- Undo is a git revert plus restart; no database migration.

## Cleanup (last session)
- Move lasting traps and decisions to `AGENTS.md`.
- Delete this file and its Carryover and Index entries; grep for `Recording-loss-plan` to confirm none remain.

## Not recoverable
- 6 parts of `ptr.k04_1797701781` and 3 of `micah.yuantian_1796691657`: no copies found.
