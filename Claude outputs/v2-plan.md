# Track fixer v2: plan

Scale: a one-person homelab tool behind a VPN. Solid and tested, not production-grade: no auth,
no build step, standard library + Flask + SQLite + server-rendered pages with a little JavaScript.

## Goal

1. A calmer UI that says what things are (short texts, tooltips, a legend that matches the map).
2. See, per trip (trainlog and drawn), which phone points were deleted, with time and accuracy.
3. Fewer special cases, built on how Dawarich 1.26.1 really cuts tracks.

## The rule underneath (Dawarich 1.26.1)

`Tracks::HandoffSplitter` cuts the phone's track at a trip's track only if the phone has **no point
between the trip's first and last point**, and only runs after a track is generated. Deleting a
point later recalculates the phone's track but doesn't by itself cut it.

So: **while a ride runs, Dawarich holds only the ride's points, and they're cleared before the ride
is sent.** Verified against a throwaway 1.26.1: see "Verified" below.

## Verified

Against a throwaway Dawarich 1.26.1 (Docker, made-up points only):

| Case | Phone track |
|---|---|
| Ride's phone points deleted, then trip sent (backfill and realtime) | cut around the trip |
| One phone point at the departure stop left inside the trip's time (the open problem) | straight across |
| The trip starts after that point instead | cut |
| Two rides with one phone point at the transfer | cut around both |
| Trip sent while the phone points still exist | straight across |
| Late points (they arrive after the trip's track exists) | straight across |
| ... deleted, then the trip sent again at once | cut |
| Points deleted after sending, nothing else happening | stays straight across |
| ... but other points arriving within an hour | cut after all |

The last two: the splitter only runs when Dawarich builds a track, and only looks at tracks created in
the last hour (`HandoffSplitter::RECENT_WINDOW`). So deleting afterwards can't be relied on.

## Behaviour changes

Approved by the Opus agent standing in for the user (2026-12-23), with the conditions below.

1. **The phone's points are never moved or changed** (answers the spec's open question). Instead a
   ride **starts one second after the last app point still at the departure stop** within trainlog's
   departure minute, `:00` included: trainlog only has the minute, and the phone shows the ride hadn't
   left. Replaces the WIP `move_points` / `points_waiting_in_departure_minute`.
   - Only train, rail, tram, metro, funicular, bus, ferry.
   - Ignored points don't count.
   - If the later start makes the trip unconvertible or faster than its type can go, it starts at
     `:00` and the point is deleted like any other point of the ride.
   - Stored as a phone anchor at 0 m, so `sent_anchors` covers it.
2. **Delete, then send.** A run plans which trips to (re)send, converts them, clears the phone points
   for those and the rechecked ones in one pass (one backup, one safety limit), then sends. Over the
   limit: nothing is deleted, trips that had something to delete aren't sent, and nothing is saved for
   them (no new phone fixes either). Trips with nothing to delete are still sent.
3. **Trips already sent keep their station points** in the departure minute (they were left there
   on purpose). Only if such a trip is within `RECHECK_DAYS` and Dawarich shows one phone track
   running across it (same `track_id` before and after) is it sent again, once, starting after the
   point. Each such trip is logged by name with what re-sending can cost.
4. **A trip missing from trainlog keeps its points** (spec 3.1; today they're deleted). Marked "gone
   from trainlog" and warned about once. Its page gets "Delete its points": only for such trips, only
   that trip's tracker id, under the one-run lock, with a confirmation that the phone points deleted
   for it don't come back. `MAX_TRIPS_REMOVED_PER_RUN` stays. If the trip comes back unchanged it
   isn't sent again. Drawn trips you delete are still removed.
5. **Deleted phone points are recorded** in the database, per trip, after each successful delete batch.
6. **A Dawarich update is noticed**: a line on the overview when the running version differs from the
   one the track rules were checked with, and one info entry in the run log. No warning, no email.

## Files

- `converter.py`: a 0 m exact anchor moves the trip's start.
- `phone_anchors.py`: departure wait, its status; `explain_phone_fixes` also explains deleted points
  that aren't phone fixes, without letting them influence the timing.
- `phone_points.py`: station points in the departure minute are no longer spared when a trip is
  (re)sent; trips already sent keep theirs.
- `trip_sync.py`: `plan_*` (what to send, and which phone points that needs gone) and sending.
- `phone_point_cleanup.py`: `update_dawarich(to_send, ...)`: recheck, limit, backup, delete, record,
  send, track check.
- `dawarich.py`: drop `move_points`; remember the version header.
- `runner.py`, `drawn_trips.py`: use plan + update.
- `database.py`: new tables; `backed_up_phone_fixes.py`: one-time import of deleted points.
- `web.py`, templates, new `static/` (CSS and the map/legend JavaScript both trip pages share).
- README, `.env.example`, CLAUDE.md; tests.

## Data model

Additive only, so the old code still opens the database.

- `deleted_points(trip_uid, timestamp, latitude, longitude, accuracy NULL, tracker_id, deleted_at)`,
  unique on trip, timestamp and position; repeats are ignored
- `app_state(name, value)`: Dawarich version, "backups imported".
- "Gone from trainlog" is status `removed` with `sent_fingerprint` still set.

## API impact

- Dawarich: same calls; `POST /points` no longer used to move phone points.
- Web: `/trips/<uid>` also for drawn trips (no redirect); `/drawn-trips/dawarich-points` becomes
  `/dawarich-points`; new `POST /trips/<uid>/delete-points`; the editor's preview endpoint also says
  which points saving would delete and which were deleted before.

## Frontend

- Base: tooltips (hover and keyboard focus), badges that explain themselves.
- Overview: one status line with "Run now"; runs table with a "Changes" summary instead of three
  number columns; connections and upload folded away.
- Trips: Date, Trip, Status, Phone points deleted.
- Trip page (trainlog and drawn): map with legend; one table of phone points by time: deleted ones
  with accuracy, their role in the timing and how far off the sent trip they are, plus the ones still
  in Dawarich just before and after (fetched live). Stops and technical details folded away.
- Drawn trip editor: start/end markers; distinct symbols for stays / deleted on save / already
  deleted / times the route / left out / other trips, each in the legend with a count and tooltip.

## Migration

- Schema is added at startup. **No `CONVERTER_VERSION` / `PHONE_ANCHOR_VERSION` bump**, so the
  upgrade sends nothing again (no lost mode corrections), except the broken trips of change 3.
- Deletions made before v2 are imported once from the run backups in `deleted-points/`. Not from the
  Shortcut repair's backups (those points weren't removed). Backups from the WIP code also hold
  points that were moved, not deleted: they were at the departure stop in the departure minute, so
  the import skips points there. It leaves `phone_fixes` and the per-trip counts alone, so it
  can't cause a re-send.
- `scripts/compare_timing.py` reads stored phone fixes, so it can't show the effect of change 1 for
  station points that were kept rather than stored: run it on a copy of the database before deploying.
- The trip page compares phone points with the trip **as sent** (`sent_anchors`).

## Tests

Fix the date-dependent failing test. New: departure wait (also a phone point at exactly `:00`, and
the fallback for short rides); station points of already-sent trips are kept; delete-before-send
order; limit holds back trips; late points; gone trips keep points / come back / button; deleted
points recorded and imported, and a run after the import sends nothing; version notice; the new pages
and endpoints. Screenshots of the pages with made-up data.

## Risks and trade-offs

- A trip can now start up to 59 s later than trainlog's minute.
- Delete-then-send: if sending fails after deleting, the phone's track has a gap until the next run
  sends the trip (points are backed up; phone fixes are stored before deleting).
- Keeping points of vanished trips: a trip deleted and re-entered in trainlog shows twice until you
  press the button. That's what the spec asks for; the warning says so.

## Commits

Each diff and message goes to the Opus agent before committing.

1. CLAUDE.md and this plan
2. Fix the test that only passes within 30 days of its example day
3. Start a ride after the phone's last point at the departure stop, instead of moving it
4. Clear phone points before sending a trip
5. Send trips again whose track a kept station point stopped Dawarich from cutting
6. Keep the points of trips that disappear from trainlog
7. Record deleted phone points, and import them from the backups
8. Notice Dawarich updates
9. UI: shared styles and tooltips; calmer overview, trip list and run page
10. UI: a page for every trip that shows its deleted phone points
11. UI: clear point kinds in the drawn trip editor
12. README, spec (3.1, item 20, section 6) and settings docs

A sub agent on a cheap model reviews the changes with fresh eyes, after the backend and after the UI.

## Not doing (suggestions only)

- Keep manual mode corrections across resends through Dawarich's `tracks/:id/segments` API.
- Motion hints for trainlog's newer types (aerialway, ski, scooter, other).
- A time/distance chart on the trip page.
