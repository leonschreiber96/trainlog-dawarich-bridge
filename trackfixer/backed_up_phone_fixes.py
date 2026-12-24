"""One-off: keep the phone points in the backups of deleted points as phone fixes of their trips.

Phone points the phone reports as inaccurate can time a trip now (see phone_anchors.py). Before, only
the accurate ones were kept as phone fixes; the others were deleted from Dawarich, so they're only in
deleted-points/. This keeps those recorded during each trip in Dawarich as its phone fixes. A trip that
gets new ones gets a new fingerprint, so the next run converts it and sends it again. Running it again
is harmless: fixes already kept are skipped.

    python -m trackfixer phone-fixes-from-backups            # dry run: shows what would be added
    python -m trackfixer phone-fixes-from-backups --apply
"""

import bisect
import json
import logging
import math
from datetime import datetime

from . import database, phone_anchors
from .converter import trip_time_range
from .phone_points import TIME_BUFFER_SECONDS, phone_points_during_trip
from .trip_sync import describe_stored_trip, route_of_trip

logger = logging.getLogger("trackfixer")

DELETED_POINTS_IMPORTED = "deleted points imported from backups"


def record_deleted_points_from_backups(settings):
    """Once, after the update that started recording deleted points: record those of earlier runs, from their
    backups, so the trip pages show them. Changes nothing else: no trip is sent again because of it.
    Never stops the app from starting: if it fails, the next start tries again."""
    if database.get_state(DELETED_POINTS_IMPORTED):
        return
    try:
        database.record_deleted_points(trips_of_deleted_points(points_in_run_backups(settings)))
        database.set_state(DELETED_POINTS_IMPORTED, database.now_iso())
    except Exception:
        logger.exception("Couldn't record the deleted points of earlier runs from their backups")


def points_in_run_backups(settings):
    """(point, when it was deleted), in time order."""
    points = []
    # Only the runs' backups: the others hold points that were changed, not deleted.
    for backup_file in sorted(settings.deleted_points_directory.glob("*_run-*.json")):
        try:
            deleted_at = datetime.strptime(backup_file.name.split("_run-")[0], "%Y-%m-%d_%H-%M-%S")
            backed_up = json.loads(backup_file.read_text())
            points += [(point, deleted_at.astimezone().isoformat(timespec="seconds"))
                       for point in backed_up if has_time_and_place(point)]
        except (OSError, ValueError, TypeError) as error:
            logger.warning("Skipped the backup %s: %s", backup_file.name, error)

    return sorted(points, key=lambda entry: entry[0]["timestamp"])


def has_time_and_place(point):
    try:
        return isinstance(point["timestamp"], (int, float)) and all(
            math.isfinite(float(point[key])) for key in ("latitude", "longitude"))
    except (KeyError, TypeError, ValueError):
        return False


def trips_of_deleted_points(points):
    """(trip uid, point, when deleted) for the backed-up points that a trip now in Dawarich had deleted. The
    backups don't say which: it's the trip it was recorded during, or else one it was close to. Points at the
    departure stop in the departure minute are left out: an earlier version moved those."""
    timestamps = [point["timestamp"] for point, _ in points]
    found = {}  # index in points -> (trip uid, inside the trip's time)
    for trip in database.all_trips():
        if not trip["sent_fingerprint"]:
            continue
        try:
            route, _ = route_of_trip(json.loads(trip["csv_row"]), database.sent_exact_anchors(trip))
        except ValueError:
            continue
        start, end = route[0]["timestamp"], route[-1]["timestamp"]
        for index in range(bisect.bisect_left(timestamps, start - TIME_BUFFER_SECONDS),
                           bisect.bisect_right(timestamps, end + TIME_BUFFER_SECONDS)):
            point = points[index][0]
            if not phone_points_during_trip(route, [point], keep_departure_minute=True):
                continue
            inside = start <= point["timestamp"] <= end
            if index not in found or (inside and not found[index][1]):
                found[index] = (trip["uid"], inside)
    return [(uid, *points[index]) for index, (uid, _) in sorted(found.items())]


def phone_fixes_from_backups(settings, apply):
    points = backed_up_points(settings)
    timestamps = [point["timestamp"] for point in points]
    trips_with_new_fixes = total = 0

    for trip in database.all_trips(database.IN_DAWARICH):
        row = json.loads(trip["csv_row"])
        if row.get("type") in phone_anchors.TRIP_TYPES_WITHOUT_PHONE_ANCHORS:
            continue
        try:
            start, end = trip_time_range(row)
        except ValueError:
            continue
        during_trip = points[bisect.bisect_left(timestamps, start):bisect.bisect_right(timestamps, end)]
        kept = {fix["timestamp"] for fix in database.phone_fixes(trip["uid"])}
        new_fixes = [fix for fix in phone_anchors.fixes_from_points(during_trip, start, end)
                     if fix["timestamp"] not in kept]
        if not new_fixes:
            continue

        trips_with_new_fixes += 1
        total += len(new_fixes)
        print(f"{describe_stored_trip(trip)}: {len(new_fixes)} phone points")
        if apply:
            database.add_phone_fixes(trip["uid"], new_fixes)

    if not apply:
        print(f"Dry run: {total} phone points would be kept for {trips_with_new_fixes} trips. Add --apply to do it.")
    elif total:
        print(f"Done: {total} phone points kept for {trips_with_new_fixes} trips. The next run sends those trips again.")
    else:
        print("Nothing to add.")


def backed_up_points(settings):
    """All points in deleted-points/, oldest first, each once."""
    by_id = {}
    for backup_file in sorted(settings.deleted_points_directory.glob("*.json")):
        try:
            points = json.loads(backup_file.read_text())
        except (OSError, ValueError) as error:
            print(f"Skipped {backup_file.name}: {error}")
            continue
        for point in points:
            if isinstance(point, dict) and isinstance(point.get("timestamp"), (int, float)):
                by_id[point.get("id", (point["timestamp"], point.get("latitude"), point.get("longitude")))] = point
    return sorted(by_id.values(), key=lambda point: point["timestamp"])
