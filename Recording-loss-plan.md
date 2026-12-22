# Plan: stop recording loss, then close the smaller gaps

Temporary file, indexed in `AGENTS.md` Carryover. One part per session, in order (owner, 2026-12-21).
Code is written through TriAPI; Claude plans, checks and applies. TriAPI cost per part is not estimated.

## Progress
- [x] Session 1: archiver deletes recorder parts (F44)
- [x] Session 2: lost recordings visible in health (F45)
- [x] Session 3: `/record` leaves recorder off (F46)
- [ ] Session 4: failed TikTok scans count as complete (F47)
- [ ] Owner: Wi-Fi
- [ ] Cleanup

## Session 1: archiver deletes the recorder's finished parts
- Cause: in `core/core/media_prep.py`, the second worker probes before the lock and splits after the source is retired.
- Its failed split runs `_cleanup_split_debris`, which deletes the first worker's published parts. Reproduced on a synthetic clip.
- Repro: wrap `_plan_cuts` so a full `prepare` plus source delete runs inside it; the outer `prepare` then deletes the parts.
- Fix 1: `prepare` (both lock sites) and `split_for_upload` recheck after locking that the source exists and is unchanged.
- If not, `prepare` returns busy and `split_for_upload` returns `None`, with no backoff recorded.
- Fix 2: cleanup never deletes published parts that existed before this attempt; hidden partials are still cleaned.
- Tests, both failing on current code: source gone before the lock; source deleted during the second split.
- Check `_publish_parts` in `~/Documents/Coding/autosplitter`: its error path also deletes published parts. A fix there is its own commit.
- Remaining: a second split can succeed and repeat work; confirm by test that dedup suppresses the copies.

## Session 2: make lost recordings visible
- Dispatcher housekeeping calls `delete_failed_missing` (`core/core/store.py`), so health shows 0 failed after a loss.
- Save count, last file and time for recorder rows in the existing `meta` table; no new table.
- `ops health` warns for 7 days. Test both sides.

## Session 3: `/record` must not leave the recorder off
- `recorder record` calls `ops unload`, which disables the unit; only a clean exit enables it again.
- Add a stop-only option to `ops unload` that keeps the service enabled, on systemd and launchd; `recorder record` uses it.
- If the process is killed without a reboot, the bot's `/record` waiter runs `ops load recorder`.
- Uncovered: a killed terminal run, or a `/record` killed after a bot restart, stays down until reboot. Plain `ops unload recorder` still disables.
- Tests: normal exit, kill, deliberate unload.

## Session 4: failed TikTok scans count as complete
- `TikTokPlatform.download` swallows yt-dlp errors, then the orchestrator calls `set_last_run` and `mark_full_history_done`.
- Effect: a new user's older videos may never be fetched.
- Report the scan as incomplete: keep new files, leave the full-history flag and last-run time unchanged.
- Check X and Instagram for the same pattern.
- A permanently failing user must not block or monopolise the lane; test that.
- List users who may be affected. Ask owner: re-run their full history?

## Owner: Wi-Fi
- Reboot the AT&T gateway. If drops return, turn off band steering or use Ethernet.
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
