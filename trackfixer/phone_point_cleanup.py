"""Bringing Dawarich up to date: delete the phone points recorded during trips (with a backup of
everything deleted), send the planned trips, and check the tracks of those sent before."""

import json
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from . import database
from .config import tuning_number
from .dawarich import POINTS_PER_DELETE_REQUEST, DawarichError
from .health_checks import TRACK_GAP_SECONDS, phone_track_runs_across, trip_track_problem
from .phone_anchors import starts_after_a_wait
from .phone_points import (OLD_TRAINLOG_IMPORT_TRACKER_ID, is_drawn_trip, phone_points_during_trip,
                           trip_time_looks_wrong)
from .trip_sync import (describe_csv_row, describe_stored_trip, exact_anchors_for, plan_sending, resend_trip,
                        route_of_trip, send_trip, trip_fingerprint, warn_time_looks_wrong, with_fixes_from,
                        with_ignored_phone_fixes)

# Trips sent to Dawarich, or that took place, within this many days are checked every run.
# That catches phone points that reach Dawarich late, e.g. after the phone was offline on a train.
# Whether Dawarich made proper tracks from them is checked too, once it had time for that.
RECHECK_DAYS = tuning_number("RECHECK_DAYS", 30)
TIME_FOR_DAWARICH_TO_BUILD_TRACKS = timedelta(hours=1)

# Dawarich builds tracks from points up to 6 hours old as they come in (Tracks::IncrementalGenerator),
# and from older ones in a separate backfill. Trips sent by the nightly run, mostly over 6 hours after
# the ride, have got their tracks; the first one seen without was sent by a run during the same day.
# So in case that's what went wrong, a trip is only sent again once its points go through the backfill.
DAWARICH_REALTIME_WINDOW_SECONDS = 6 * 60 * 60

# Accurate phone points that reach Dawarich after their trip was sent (the phone was offline) still
# time it (see phone_anchors.py), for this long after sending. The trip is sent again then, which
# replaces its track, so not days later.
LATE_PHONE_FIXES_HOURS = tuning_number("PHONE_ANCHOR_LATE_POINTS_HOURS", 48)


def update_dawarich(dawarich, settings, log, planned=()):
    """Delete the phone points recorded during the planned trips and recently sent ones, then send the
    planned trips. In that order: Dawarich only cuts the phone's track where a trip is if the phone has
    no point during it, and only when it builds the trip's track.

    If more points would be deleted than the limit allows, none are, and the trips that had points to
    delete aren't sent (or sent again) in this run."""
    planned = list(planned)
    recheck = recheck_sent_trips(dawarich, log, skip={trip.row["uid"] for trip in planned})
    planned += recheck.to_send
    with_old_imports = recheck.trips_with_old_imports + [trip.row["uid"] for trip in planned if trip.old_imports_nearby]

    points_of_trip = dict(recheck.phone_points)
    points_of_trip.update({trip.row["uid"]: trip.phone_points for trip in planned if trip.phone_points})
    points = {point["id"]: (uid, point) for uid, found in points_of_trip.items() for point in found}

    if len(points) > settings.max_phone_points_deleted_per_run:
        held_back = [trip for trip in planned if trip.phone_points]
        planned = [trip for trip in planned if not trip.phone_points]
        log.error(
            f"{len(points)} phone points would be deleted, more than the limit of "
            f"{settings.max_phone_points_deleted_per_run} per run, so none were"
            + (f", and the {len(held_back)} trip(s) they were recorded during weren't sent" if held_back else "")
            + ". If that's expected (e.g. on the first run over your whole history), raise "
            "MAX_PHONE_POINTS_DELETED_PER_RUN for one run."
        )
        points = {}
    else:
        for uid, (row, new_fixes) in recheck.late_fixes.items():
            database.add_phone_fixes(uid, new_fixes)
            database.record_trip_fingerprint(uid, trip_fingerprint(row))

    # Keep what times the trips before deleting it.
    for trip in planned:
        database.add_phone_fixes(trip.row["uid"], trip.new_fixes)
    deleted_per_trip = delete_phone_points(points, dawarich, settings, log)
    not_counted = {uid: count for uid, count in deleted_per_trip.items()  # new trips aren't stored yet
                   if not database.add_phone_points_deleted(uid, count)}

    sent = []
    for trip in planned:
        try:
            send_trip(trip, dawarich, log)
        except DawarichError as error:
            log_trip_not_sent(describe_csv_row(trip.row), trip.row["uid"], error, log)
            continue
        sent.append(trip)
        database.add_phone_points_deleted(trip.row["uid"], not_counted.get(trip.row["uid"], 0))
    report_sent(sent, log)
    warn_about_old_imports(with_old_imports, log)


def log_trip_not_sent(trip_name, uid, error, log):
    """Dawarich refused one trip: the others still go. Without an answer at all, the run stops instead."""
    if error.status_code is None:
        raise error
    log.error(f"Couldn't send {trip_name}: {error}. It's tried again in the next run.", uid)


def report_sent(sent, log):
    trainlog_trips = [trip for trip in sent if not is_drawn_trip(trip.row["uid"])]
    if trainlog_trips:
        log.info(f"{len(trainlog_trips)} new or changed trainlog trip(s) sent to Dawarich.")
    because_of_the_app = sum(trip.sent_before is not None and not trip.why_replaced for trip in trainlog_trips)
    if because_of_the_app:
        log.info(f"{because_of_the_app} of them didn't change in trainlog, but were sent again because this app "
                 "now converts or sends trips differently (after an update of the app).")
    if len(sent) > len(trainlog_trips):
        log.info(f"{len(sent) - len(trainlog_trips)} drawn trip(s) were new or changed and sent to Dawarich.")


class Recheck(NamedTuple):
    """What there is to do about the trips sent before."""
    phone_points: dict  # trip uid -> phone points to delete
    late_fixes: dict  # trip uid -> (row, new phone fixes that don't change how it's timed)
    to_send: list  # PlannedTrips to send again
    trips_with_old_imports: list  # uids


def recheck_sent_trips(dawarich, log, skip):
    """Trips sent recently can have phone points again: they reach Dawarich late, e.g. after the phone was
    offline. Those with nothing to delete get their track checked."""
    since = datetime.now(timezone.utc) - timedelta(days=RECHECK_DAYS)
    recheck = Recheck({}, {}, [], [])

    for trip in database.trips_to_check_for_phone_points(since):
        if trip["uid"] in skip:
            continue
        row = json.loads(trip["csv_row"])
        sent_anchors = database.sent_exact_anchors(trip)
        try:
            route, _ = route_of_trip(row, sent_anchors)
        except ValueError as error:
            log.warning(f"Couldn't check {describe_stored_trip(trip)}: {error}", trip["uid"])
            continue
        points_around_trip = dawarich.get_points(
            route[0]["timestamp"] - TRACK_GAP_SECONDS, route[-1]["timestamp"] + TRACK_GAP_SECONDS
        )
        if any(point.get("tracker_id") == OLD_TRAINLOG_IMPORT_TRACKER_ID for point in points_around_trip):
            recheck.trips_with_old_imports.append(trip["uid"])

        # A trip that started after your wait at the stop left nothing there to spare inside its time.
        keep_departure_minute = not starts_after_a_wait(sent_anchors)
        found = phone_points_during_trip(route, points_around_trip, keep_departure_minute)
        if trip_time_looks_wrong(route, found):
            warn_time_looks_wrong(describe_stored_trip(trip), trip["uid"], log)
            continue

        kept = kept_points_in_trip(route, points_around_trip) if keep_departure_minute else []
        if kept and sent_long_enough_ago(trip) and phone_track_runs_across(route, points_around_trip):
            planned = plan_sending(
                with_ignored_phone_fixes(row), trip, dawarich, log,
                because="Dawarich ran the phone's track straight across it, because of the phone point kept at the "
                        "departure stop",
            )
            if planned and resolves(planned, kept):
                recheck.to_send.append(planned)
                continue

        if sent_recently(trip):
            fixes, new_fixes = with_fixes_from(row, found)
            if new_fixes and exact_anchors_for(row, fixes)[0] != sent_anchors:
                planned = plan_sending(
                    with_ignored_phone_fixes(row), trip, dawarich, log,
                    because=f"{len(new_fixes)} accurate phone point(s) of it reached Dawarich late and change "
                            "its times",
                )
                if planned:
                    recheck.to_send.append(planned)
                continue
            if new_fixes:
                recheck.late_fixes[trip["uid"]] = (row, new_fixes)

        if found:
            recheck.phone_points[trip["uid"]] = found
        else:
            repair_trip_track(trip, route, points_around_trip, keep_departure_minute, dawarich, log)
    return recheck


def kept_points_in_trip(route, points_around_trip):
    """Phone points at the departure stop inside the trip's time that are spared from deletion. Dawarich
    can't cut the phone's track there while they are."""
    spared = {point["id"] for point in phone_points_during_trip(route, points_around_trip, keep_departure_minute=True)}
    return [point for point in phone_points_during_trip(route, points_around_trip) if point["id"] not in spared]


def resolves(planned, kept_points):
    """Would sending this leave none of these points inside the trip: each deleted, or before its new start?
    If not, sending it again wouldn't help, and would happen every run."""
    deleted = {point["id"] for point in planned.phone_points}
    return all(point["id"] in deleted or point["timestamp"] < planned.route[0]["timestamp"] for point in kept_points)


def sent_recently(trip):
    """Recently enough to send it again for phone points that reached Dawarich late."""
    return bool(trip["sent_at"]) and (datetime.now(timezone.utc) - datetime.fromisoformat(trip["sent_at"])
                                      <= timedelta(hours=LATE_PHONE_FIXES_HOURS))


def warn_about_old_imports(trip_uids, log):
    if not trip_uids:
        return
    example = next((trip for trip in map(database.get_trip, trip_uids) if trip), None)
    example_name = f", e.g. {describe_stored_trip(example)}" if example else ""
    log.warning(
        f"Points from old trainlog imports (tracker id {OLD_TRAINLOG_IMPORT_TRACKER_ID}) are still in Dawarich "
        f"around {len(trip_uids)} trip(s){example_name}. They duplicate the trips this app sends: delete the old "
        "trainlog imports on Dawarich's Imports page."
    )


def delete_phone_points(points, dawarich, settings, log):
    """points: {point id: (trip uid, point)}. Backed up first. How many were deleted per trip uid."""
    if not points:
        return {}
    backup_file = back_up_points([point for _, point in points.values()], settings, log.run_id)
    deleted_per_trip = Counter(uid for uid, _ in points.values())
    log.info(f"Deleting {len(points)} phone points recorded during {len(deleted_per_trip)} trips. "
             f"Backup: {backup_file}")
    point_ids = list(points)
    for batch_start in range(0, len(point_ids), POINTS_PER_DELETE_REQUEST):
        batch = point_ids[batch_start : batch_start + POINTS_PER_DELETE_REQUEST]
        dawarich.delete_points(batch)
        deleted_at = database.now_iso()
        database.record_deleted_points([(*points[point_id], deleted_at) for point_id in batch])
        log.phone_points_deleted += len(batch)
    return deleted_per_trip


def repair_trip_track(trip, route, points_around_trip, keep_departure_minute, dawarich, log):
    """If Dawarich made no proper track from a trip, send its points again, once.

    "Recalculate tracks & stats" in Dawarich would fix it too, but it deletes and rebuilds
    all tracks of a year, and with them every manual transport mode correction (trips get theirs
    back, see transport_modes.py; tracks only the phone recorded don't)."""
    if not sent_long_enough_ago(trip):
        return
    problem = trip_track_problem(describe_stored_trip(trip), trip["uid"], route, points_around_trip,
                                 keep_departure_minute)
    if problem is None:
        return
    description, resending_can_fix_it = problem
    if not resending_can_fix_it:
        log.warning(description, trip["uid"])
    elif trip["resent_for_track_at"]:
        log.warning(f"{description} Sending its points again didn't help. \"Recalculate tracks & stats\" in "
                    "Dawarich fixes it, but also deletes the transport mode corrections of that year on tracks only "
                    "your phone recorded (trips get theirs back with the next run).",
                    trip["uid"])
    elif time.time() - route[-1]["timestamp"] >= DAWARICH_REALTIME_WINDOW_SECONDS:
        try:
            resend_trip(trip, route, dawarich)
        except DawarichError as error:
            log_trip_not_sent(describe_stored_trip(trip), trip["uid"], error, log)
            return
        log.trips_sent += 1
        database.record_trip_resent_for_track(trip["uid"])
        log.info(f"{description} Its points were sent again, so Dawarich builds its track.", trip["uid"])


def sent_long_enough_ago(trip):
    """Dawarich builds tracks from points sent hours after they were recorded with a delay
    (a minute, then a few more for cutting the phone's track), so fresh trips aren't judged yet."""
    if not trip["sent_at"]:
        return False
    return datetime.now(timezone.utc) - datetime.fromisoformat(trip["sent_at"]) >= TIME_FOR_DAWARICH_TO_BUILD_TRACKS


def back_up_points(points, settings, run_id):
    settings.deleted_points_directory.mkdir(parents=True, exist_ok=True)
    backup_file = settings.deleted_points_directory / f"{datetime.now():%Y-%m-%d_%H-%M-%S}_run-{run_id}.json"
    backup_file.write_text(json.dumps(points, indent=2))
    return backup_file
