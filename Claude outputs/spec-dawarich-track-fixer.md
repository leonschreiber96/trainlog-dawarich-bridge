# Dawarich track fixer: specification

This describes what the tool does, why, and which problems came up in practice and were solved. Deliberately not described: how the current code is structured or how individual rules are implemented. Treat the numbers below as defaults that worked, not as fixed requirements.

## 1. Purpose

One person's location history lives in **Dawarich** (self-hosted location history). It's fed by:

| Source | Quality |
|---|---|
| Dawarich iOS app | good on foot, cuts corners and loses signal on rides (tunnels, underground, trains) |
| iOS Shortcut, every 15 min (OwnTracks endpoint) | coarse; exists so Dawarich's visit detection has data while the app sleeps. May report a stale position. |
| **trainlog.me** (public transport journal: trains, buses, metro, trams, ferries, flights, also car/walk) | exact route geometry per trip, but times only to the minute, and only at the start, the end and some stops |

The goal: **every ride shows up in Dawarich exactly once, along its real route, at the right time**, and the phone's track before and after a ride joins up with it cleanly. When something goes wrong that the tool can't fix itself, the user gets an email.

The tool runs as a small service on a homelab (Docker), with a web UI on the VPN only (no login) and a nightly run.

## 2. Key facts about Dawarich the design rests on

- Dawarich builds **tracks separately per tracker id**. Points of different tracker ids never share a track.
- Within one tracker id, a track is cut by a time gap (default 30 min between routes) and at stops (points staying within a stop radius for ~5 min or more end a track; the stop's points get no track).
- Dawarich cuts the phone's track where **another tracker's track fills the gap**. If a trip gets no track of its own, the phone's track runs in a straight line from where the trip starts to where it ends.
- It cuts there only if the phone has **no point between the trip's first and last point**, and only **when a track is built** (checked with 1.26.1: `app/services/tracks/handoff_splitter.rb` and a running instance). So phone points during a trip have to be deleted before the trip is sent.
- Users can correct a track's transport mode in Dawarich's UI. "**Recalculate tracks & stats**" deletes and rebuilds all tracks of a year, and **loses every manual mode correction**. The tool must never need it as a routine fix.
- Points **recorded up to ~6 hours before they arrive** go into tracks in real time. Older points go through a separate backfill, which only builds tracks from points that have no track yet and leaves existing tracks alone.
- Dawarich **refuses a second point at the same time and place**.
- Deleting points makes Dawarich recalculate the tracks they belonged to.
- Bulk delete runs in a single transaction. If background jobs touch any of those points meanwhile, the whole request fails, so deletes go in small batches with retries.
- Mode of transport can be passed per point: set for sure (walk, cycle, car, run) or only as a hint that Dawarich weighs against speed (train, tram, metro, bus, ferry, flight).
- Older Dawarich versions don't say which track a point belongs to. Checks that need it must skip quietly.
- From 1.26.0 a track's transport modes can be read and set through the API (`/api/v1/tracks/:id/segments`). A mode set that way counts as corrected by the user.

### ⚠ Dawarich's track generation has changed several times while this tool existed

Several of the problems below may come from a Dawarich update that changed how tracks are built, not from a bug in this tool: real-time vs. backfill generation, how and when tracks get cut, stop handling, which points count. The "facts" above were each established at some point and may no longer all hold.

**Before designing anything that depends on how Dawarich builds tracks, check it against the Dawarich version that's actually running.** Read its track generation code or changelog for the relevant versions, and test with real points. Consider recording which Dawarich version a rule was verified against, and having the tool notice when the version changes.

## 3. Features

### 3.1 Syncing trainlog trips into Dawarich
- trainlog's CSV export is downloaded with the user's login each run. If no login is configured, a CSV can be uploaded in the UI.
- Each trip becomes timed points along its route and is sent through Dawarich's points API, **one tracker id per trip**. A shared tracker id merged back-to-back trips into one track.
- **No Dawarich imports**: a trip whose route or times change gets its points deleted and sent again, so nothing is left behind.
- Each trip has a fingerprint of the fields that affect its points. Changing something else, such as a note, sends nothing.
- When the conversion or timing logic changes, all affected trips have to be sent again on purpose (a version number), because resending replaces their tracks.
- Not sent: places (restaurants, POIs, accommodation), trips without exact times, future trips. Future trips are sent once they're over.
- Trips deleted in trainlog are marked as such in the tool and the user is notified. but the points are not deleted from Dawarich, since it might have been a download error or trainlog might have a bug or something. The trip's page offers to delete them.
- Each trip carries its mode of transport (see 3.8).

### 3.2 Removing the phone's duplicate of each ride
- Phone points recorded during a trip only add a second, worse track of the same ride, so they get deleted. That covers points inside the trip's time, plus points a few minutes before or after that lie on the route (trainlog times are minute-precise, and rides run late).
- **Exceptions at the stations:** points at the departure station before departure, or at the arrival station after arrival, are kept. That's where the walk to or from the station ends or starts. Platforms are long, so "at the station" is a radius (~150 m).
- Everything deleted is **backed up** to files first, and recorded for the trip so its page can show it.
- They are deleted **before** the trip is sent (section 2). A ride boarded at a stop starts after the phone's last point there, so that point can stay without overlapping the trip.
- **Safety limits:** no deletion for a trip if most of its phone points are far from its route (the trip's time in trainlog is probably wrong: wrong day or time zone). No deletion at all if one run would delete more than a configurable maximum.
- Trips from the last ~30 days are rechecked every run, because phone points can reach Dawarich days late (phone offline).

### 3.3 Checking that Dawarich made proper tracks
- For recent trips, once Dawarich has had time (~1 h after sending): did the trip get its own track, and was the phone's track cut where the trip is?
- If not, the trip's points are **deleted and sent again once**, after they're over ~6 h old, so they go through the backfill and nothing else is touched. Only if that doesn't help does the run warn. It must never recommend "Recalculate" without saying what it costs.

### 3.4 Timing rides better than trainlog's minutes
trainlog knows the departure, the arrival and some stop times, all to the minute. In between, time is spread evenly by distance. Refinements, in the order they were added:
- **Stops sharing a minute**: spread over the minute, or rides reach impossible speeds.
- **Waiting at stops**: if a stop's departure is in a later minute than its arrival, the ride stands still there rather than crawling to the next stop.
- **Realtime vs. scheduled times**: trainlog stores a stop's realtime time only where it differs from the schedule. In a trip with any realtime data, a stop without it counts as on time. Only trips with no realtime data at all spread their delay over the scheduled times.
- **Phone points as anchors**: the phone's points from during the ride, kept before they're deleted, say where the ride really was at a given second, even though the line between them is bad. Some of them pin the ride's time at that spot:
  - only points on the route; where the route passes a place twice, the pass that fits the time better
  - accurate points, or inaccurate ones (phones in trains often claim km-level inaccuracy for points right on the tracks) that are plausibly close to trainlog's times
  - not points from while waiting at a stop
  - a consistent set: never going backwards along the route, never faster than the top speed for the mode of transport
  - only points that actually change something (more than about a minute off), so a ride that went as planned stays exactly as before
  - a realtime stop time beats a contradicting phone point; a phone point beats a scheduled stop time
  - flights are never timed with phone points
- Phone points that arrive late still count for a limited time after sending (~48 h), because resending later replaces the trip's track.
- A speed limit (relative to the trip's average moving speed) applies to every section except between two phone anchors, whose times are known to the second.
- After sending, a trip that's faster somewhere than its mode can go triggers a warning.

### 3.5 Drawn trips
- For journeys not in trainlog that the phone recorded badly (walks, runs, bike and car rides): draw the route on a map over that day's Dawarich points, optionally snapped to roads and paths by a public OSM routing service.
- Stored in the same row format as a trainlog trip, so it goes through exactly the same pipeline, with its own tracker id namespace. Complete trainlog exports leave drawn trips alone.
- Follows the drawn line much more closely than trainlog trips do (streets, not rails).
- Shows which phone points time it, with the option to leave single points out.

### 3.6 Web UI
- **Overview**: last runs, "Run now", CSV upload, connection tests (Dawarich API key, trainlog login and export, a test email).
- **Runs**: each run's log and problems.
- **Trips list**, and **a page per trip** (drawn trips too): route, stops, and the phone points deleted for it with time, accuracy, what each did for the trip's times and how far off the trip it is, next to the points Dawarich still has. Points can be **left out or used again**, which sends the trip again right away. The choice survives later exports.
- **Drawn trips** editor: every phone point is marked by what happens to it (staying, deleted on save, already deleted, timing the route, left out).
- Explanations are behind "?" buttons rather than on the page.

### 3.7 Health checks (on the last 24 h)
- The Shortcut and the app use the same tracker id, or Dawarich keeps them in separate tracks. Only the latest point of each counts, so a fix during the day clears the warning straight away.
- The Shortcut hasn't gone silent for more than ~1 h.
- Points from the old pre-tool trainlog import still exist (they duplicate the trips).

### 3.8 Transport modes of trips
- Every full run sets each trip's track to the mode of its trainlog type. A mode the user chose in Dawarich counts instead, is stored per trip, and is set again after a re-send or after recalculating all tracks. It's read before the tool deletes a trip's points.
- Trips only: tracks that only the phone recorded aren't covered (the user can live without it).
- A correction made right before a recalculation is lost unless a run happens in between.

### 3.9 Email
One email per run if anything produced a warning or error. Each problem names its trip and links to its page.

### 3.10 One-off repairs and developer tools
- Give old Shortcut points (sent without a tracker id) the app's tracker id: resend each one a second later (Dawarich refuses duplicates), then delete the original. Dry run by default, backed up, safe to run again.
- Rebuild the phone points kept for timing old trips from the deletion backups.
- A script that times **every** trip with two versions of the code and reports how many changed, by how much, and which are too fast. Timing rules were only tested on made-up trips, so a fix for one trip could quietly break others. Its output contains no places or names unless asked for.

## 4. Design decisions and why

- **The user's Dawarich data is precious.** Every deletion is backed up, capped per run, and skipped when the input looks wrong. Prefer warning over guessing.
- **Never cost the user their manual mode corrections.** Those on trips are kept per trip (3.8). Still no routine recalculation, which loses the ones on phone-only tracks, and as little resending as possible: only on real changes, a deliberate version bump, a limited late window, or a one-time repair.
- **One tracker id per trip**, so Dawarich's own partitioning keeps trips separate. Do the work with Dawarich's model, not against it.
- **trainlog stays the source of truth** for routes and nominal times. Phone points only refine timing within plausible bounds.
- **A problem the user can't act on shouldn't be reported.** Warnings that kept coming back for harmless reasons (stops Dawarich leaves out of tracks on purpose) were removed. Each warning should say what's wrong and what fixing it costs.
- **Changes to timing are checked against all trips**, not just the one that prompted them.
- **Tuning values are configurable**. Facts about how Dawarich and trainlog behave stay fixed (and per section 2, should be re-checked when Dawarich changes).

## 5. Problems met and solved (the edge cases a new design must handle)

1. **Duplicate tracks**: a trainlog ride and the phone's points of the same ride became two tracks. Phone points during trips are deleted.
2. **Back-to-back trips merged** into one track: one tracker id per trip.
3. **Shortcut points in their own tracks** (straight lines next to the app's track) because they had no tracker id or a different one. Fixed in the Shortcut setup, with a health check and a one-off repair for old points.
4. **Health check warned all day** after the tracker id was already fixed: it now judges by the latest points only.
5. **Bulk deletes failed** when Dawarich's background jobs touched the points: small batches with retries.
6. **Impossible speeds** between stops that share a minute: spread over the minute.
7. **The walk to or from a station was cut short**: points at the stations are no longer deleted.
8. **A trip got no track**, so the phone's track ran straight across it: detected, the trip is resent once so it goes through the backfill, otherwise a warning. "Recalculate" was first suggested, then dropped as a routine fix because of what it costs.
9. **Trains standing still or cars in traffic jams shown at the wrong place**: timing with phone points.
10. **Phones claiming km-level inaccuracy** in trains for points right on the tracks, so long trips were up to 13 minutes off: inaccurate points are used when they're plausible in time.
11. **Old trips lacked those inaccurate points**, since they had already been deleted: rebuilt from the backups, then all trips resent once on purpose.
12. **Minutes spent waiting at stops turned into slow driving**: the ride waits between arrival and departure.
13. **GPS noise near a stop** looked like a contradiction of the stop's time: points from while waiting at a stop are ignored.
14. **A point just before a corner** was placed on the wrong segment.
15. **Stops without realtime times treated as unknown**, so a train was placed 7 minutes late where the phone showed it on time: no realtime time means on time.
16. **Recurring warnings about trip points without a track** where Dawarich leaves out a stop on purpose (a train waiting 10 minutes, a bus leaving late): no longer warned about when those points stay near the tracked points next to them.
17. **A 1-second ride from a stop to a phone point**: the speed limit now applies next to phone points too, and sections between two phone points are left out of the average speed.
18. **Phone points that lie on the route but are wrong** (underground, the phone guesses from cell towers or Wi-Fi), giving 126 km/h on a metro: can be ignored per trip in the UI, plus a warning when a sent trip goes too fast.
19. **A whole minute of waiting at a stop**, then rushing to the next one, when arrival and departure were in consecutive minutes: the wait is kept short.
20. **The walk to a bus stop ended hundreds of meters short**: the phone records nothing while you wait, and its next point comes when the bus moves off, inside trainlog's departure minute, so that point was deleted. Points at the departure station are now kept during the departure minute. This one led straight to item 21.
21. **The phone's track ran straight across short rides**: the point kept by item 20 lay inside the trip's first minute, and Dawarich doesn't cut the phone's track where the phone has a point during the trip; resending couldn't help. A ride boarded at a stop now starts after that point, and phone points are deleted before a trip is sent. Trips left broken this way are sent again once (within the rechecked days).

## 6. Open problem

None known. The last one (item 21) was checked against Dawarich 1.26.1 with made-up points. The question it raised, whether the tool should change the phone's own points, didn't need an answer: runs only delete them, they never change a time or position.
