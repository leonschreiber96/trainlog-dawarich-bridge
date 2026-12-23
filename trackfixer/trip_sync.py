"""Keeping Dawarich in sync with the trips in trainlog.

Each trip's points go to Dawarich as their own tracker, "trainlog-<trip uid>", so
Dawarich makes a separate track per trip, even for tight connections. No Dawarich
imports are used: a trip whose route or times change in trainlog gets its points
deleted and sent again, without leaving empty imports behind.

This module plans what to send (PlannedTrip) and sends it. In between, the phone
points recorded during the planned trips are deleted (phone_point_cleanup.update_dawarich):
Dawarich only cuts the phone's track where a trip is if they're gone before it arrives.
"""

import hashlib
import json
import time
from typing import NamedTuple

from . import database, phone_anchors, transport_modes
from .config import tuning_number
from .converter import (CHECKPOINT_INTERVAL_SECONDS, SIMPLIFY_TOLERANCE_METERS, convert_trip, fastest_section_kmh,
                        parse_utc_timestamp, trip_time_range)
from .dawarich import DawarichError
from .phone_points import (OLD_TRAINLOG_IMPORT_TRACKER_ID, TIME_BUFFER_SECONDS, is_drawn_trip,
                           phone_points_during_trip, tracker_id_for_trip, trip_time_looks_wrong)

NOT_A_JOURNEY_TYPES = {"accommodation", "restaurant", "poi"}

# What Dawarich's transportation mode detection is told about a trip's points, by trainlog trip type.
# Walking, cycling and driving can be set for sure ("motion_authoritative"). For bus, train, boat and
# flying, Dawarich only takes a hint that it weighs against the speeds it sees (Google's activity
# names, see Dawarich's TransportationModes::HintScorer). Bus and boat are only ever chosen with such
# a hint; trains, and slow trams and metros in particular, may still be detected as something else.
MOTION_HINTS_BY_TRIP_TYPE = {
    "train": {"activity": "IN_TRAIN"},
    "rail": {"activity": "IN_TRAIN"},
    "tram": {"activity": "IN_TRAM"},
    "metro": {"activity": "IN_SUBWAY"},
    "funicular": {"activity": "IN_RAIL_VEHICLE"},
    "bus": {"activity": "IN_BUS"},
    "ferry": {"activity": "IN_FERRY"},
    "air": {"activity": "IN_AIRPLANE"},
    "helicopter": {"activity": "FLYING"},
    "car": {"motion": ["driving"], "motion_authoritative": True},
    "cycle": {"motion": ["cycling"], "motion_authoritative": True},
    "walk": {"motion": ["walking"], "motion_authoritative": True},
    "run": {"motion": ["running"], "motion_authoritative": True},  # only in drawn trips
}

# Only these columns change a trip's points. Editing e.g. a note in trainlog changes nothing.
FINGERPRINT_COLUMNS = (
    "path", "utc_start_datetime", "utc_end_datetime", "departure_delay", "arrival_delay", "waypoints", "type",
)

# A drawn trip follows the route as drawn more closely than a trainlog trip (25 m is a lot on a street of
# houses, it cuts corners), at the cost of a few more points.
DRAWN_TRIP_SIMPLIFY_TOLERANCE_METERS = tuning_number("DRAWN_TRIP_ROUTE_TOLERANCE_METERS", 2)

# Increase this after changing converter.py, so all trips get converted and sent again.
CONVERTER_VERSION = 4
# Increase this after changing how phone_anchors.py chooses anchors, or how converter.py times a trip
# with them: trips with phone fixes are sent again.
PHONE_ANCHOR_VERSION = 4

# More trips than this missing from one export at once looks like an incomplete download.
MAX_TRIPS_REMOVED_PER_RUN = tuning_number("MAX_TRIPS_REMOVED_PER_RUN", 10)


class PlannedTrip(NamedTuple):
    """A new or changed trip, ready to be sent once the phone points during it are gone."""
    row: dict
    sent_before: object  # the stored trip whose points it replaces, or None
    route: list
    exact_anchors: list
    notes: str
    fingerprint: str
    fastest_kmh: float
    new_fixes: list  # phone fixes found around it, not stored yet
    phone_points: list  # to delete before it's sent
    why_replaced: str  # for the run log; empty if only this app changed
    old_imports_nearby: bool


def plan_trips(rows, is_complete_export, dawarich, log):
    """The new and changed trips of a trainlog export, ready to send. If the CSV holds all trips, also
    mark those that are gone from trainlog."""
    trip_uids_in_export = set()
    planned = []
    for row in rows:
        row["uid"] = (row.get("uid") or "").strip()
        if not row["uid"]:
            log.warning("A row of the trainlog CSV has no uid and was skipped.")
            continue
        trip_uids_in_export.add(row["uid"])
        planned.append(plan_trip(row, dawarich, log))
    planned = [trip for trip in planned if trip]

    log.info(f"The trainlog CSV has {len(trip_uids_in_export)} trips; {len(planned)} to send.")
    if is_complete_export:
        mark_trips_gone_from_trainlog(trip_uids_in_export, log)
    return planned


def plan_trip(row, dawarich, log):
    """The trip as a PlannedTrip if it's new or changed, otherwise None."""
    row = with_ignored_phone_fixes(row)
    stored_trip = database.get_trip(row["uid"])
    fingerprint = trip_fingerprint(row)
    if is_gone_with_points(stored_trip) and stored_trip["sent_fingerprint"] == fingerprint:
        database.save_trip(row, fingerprint, database.IN_DAWARICH, "Back in trainlog.")
        log.info(f"{describe_csv_row(row)} is back in trainlog; its points were still in Dawarich.", row["uid"])
        return None
    if is_up_to_date(stored_trip, fingerprint):
        return None
    return plan_sending(row, stored_trip, dawarich, log)


def plan_stored_trip(uid, dawarich, log):
    """A trainlog trip as it was in the last export, planned if it changed, e.g. after phone points were
    ignored on its page. As a list: empty if there's nothing to send."""
    trip = database.get_trip(uid)
    if trip is None or trip["status"] in (database.REMOVED, database.SKIPPED, database.PLANNED):
        return []
    planned = plan_trip(json.loads(trip["csv_row"]), dawarich, log)
    return [planned] if planned else []


def plan_sending(row, stored_trip, dawarich, log, because=None):
    """Convert a trip and find the phone points that must be gone before it's sent. because: why it's sent
    again, if not for a change in trainlog or the app. None if it isn't to be sent: then that's recorded,
    and points sent for it before are removed."""
    uid = row["uid"]
    sent_before = stored_trip if stored_trip is not None and stored_trip["sent_fingerprint"] else None

    status, reason = reason_not_to_send(row)
    if status:
        if sent_before and not remove_points_unless_refused(sent_before, dawarich, log):
            return None
        database.save_trip(row, trip_fingerprint(row), status, reason)
        return None

    try:
        nominal_route, _ = route_of_trip(row)  # without phone fixes
        start, end = trip_time_range(row)
        points_around = dawarich.get_points(start - TIME_BUFFER_SECONDS, end + TIME_BUFFER_SECONDS)
        recorded = phone_points_during_trip(nominal_route, points_around)
        time_looks_wrong = trip_time_looks_wrong(nominal_route, recorded)
        fixes, new_fixes = with_fixes_from(row, [] if time_looks_wrong else recorded)
        exact_anchors, anchor_notes = exact_anchors_for(row, fixes)
        route, converter_warnings = route_of_trip(row, exact_anchors)
        fastest_kmh = fastest_section_kmh(row, exact_anchors)
    except ValueError as error:
        if sent_before and not remove_points_unless_refused(sent_before, dawarich, log):
            return None
        database.save_trip(row, trip_fingerprint(row), database.FAILED, str(error))
        log.warning(f"Couldn't convert {describe_csv_row(row)}: {error}", uid)
        return None

    if time_looks_wrong:
        warn_time_looks_wrong(describe_csv_row(row), uid, log)
    return PlannedTrip(
        row=row, sent_before=sent_before, route=route, exact_anchors=exact_anchors,
        notes="; ".join(anchor_notes + converter_warnings), fingerprint=trip_fingerprint(row, fixes),
        fastest_kmh=fastest_kmh, new_fixes=new_fixes,
        phone_points=[] if time_looks_wrong else phone_points_during_trip(route, points_around),
        why_replaced=why_replaced(row, sent_before, because) if sent_before else "",
        old_imports_nearby=any(point.get("tracker_id") == OLD_TRAINLOG_IMPORT_TRACKER_ID for point in points_around),
    )


def why_replaced(row, sent_before, because):
    """For the run log, why points already in Dawarich are replaced; empty if only this app changed."""
    uid = row["uid"]
    stored_row = json.loads(sent_before["csv_row"])
    changed_columns = [column for column in FINGERPRINT_COLUMNS + ("ignored_phone_fixes",)
                       if stored_row.get(column, "") != row.get(column, "")]
    if changed_columns == ["ignored_phone_fixes"] and not is_drawn_trip(uid):
        return f"Phone points to ignore were chosen on the trip page of {describe_csv_row(row)}; its points are replaced."
    if changed_columns:
        return (f"{describe_csv_row(row)} changed {where_trip_is_kept(uid)} ({', '.join(changed_columns)}); "
                "its points are replaced.")
    if because:
        return f"{because}; the points of {describe_csv_row(row)} are replaced."
    return ""


def send_trip(planned, dawarich, log):
    """Send a planned trip, replacing what was sent for it before. Its phone points must be gone already."""
    row, uid = planned.row, planned.row["uid"]
    if planned.sent_before is not None:
        remove_trip_points(planned.sent_before, dawarich)
        if planned.why_replaced:
            log.info(planned.why_replaced, uid)
    send_trip_points(row, planned.route, dawarich)
    database.save_trip(row, planned.fingerprint, database.IN_DAWARICH, planned.notes)
    database.record_trip_sent(uid, planned.fingerprint, planned.route[0]["timestamp"], planned.route[-1]["timestamp"],
                              len(planned.route), planned.exact_anchors)
    log.trips_sent += 1
    warn_if_too_fast(row, planned.fastest_kmh, len(planned.exact_anchors), log)


def warn_time_looks_wrong(trip_name, uid, log):
    log.warning(
        f"Most phone points recorded during {trip_name} were more than 1 km from its route, so its time "
        f"{where_trip_is_kept(uid)} is probably wrong. No phone points were deleted for it.",
        uid,
    )


def warn_if_too_fast(row, fastest_kmh, phone_point_count, log):
    """A trip that's faster somewhere than its type can go has a wrong time: usually a phone point
    (one guessed from cell towers, e.g. underground), sometimes a time in trainlog."""
    top_kmh = phone_anchors.top_speed_kmh(row.get("type"))
    if top_kmh is None or fastest_kmh <= top_kmh:
        return
    if phone_point_count:
        hint = (f"It's timed with {phone_point_count} phone point(s): if one of them is wrong, leave it out on "
                "the trip's page.")
    else:
        hint = f"It's not timed with phone points, so a time {where_trip_is_kept(row['uid'])} is probably wrong."
    log.warning(f"{describe_csv_row(row)} goes {fastest_kmh:.0f} km/h somewhere, faster than a {row.get('type')} "
                f"can ({top_kmh} km/h). {hint}", row["uid"])


def with_ignored_phone_fixes(row):
    """A trainlog trip's row with the phone fixes ignored on its trip page as "ignored_phone_fixes",
    as a drawn trip has them (only if there are some, so other trips keep their fingerprint)."""
    if is_drawn_trip(row["uid"]):
        return row
    row = {column: value for column, value in row.items() if column != "ignored_phone_fixes"}
    ignored = database.ignored_phone_fixes(row["uid"])
    if ignored:
        row["ignored_phone_fixes"] = ignored
    return row


def with_fixes_from(row, phone_points):
    """(The trip's phone fixes including those among these phone points, the ones not stored yet).
    Accurate app points recorded during a trip time it (see phone_anchors.py), and are kept as its
    phone fixes, since they're deleted from Dawarich."""
    stored = database.phone_fixes(row["uid"])
    if row.get("type") in phone_anchors.TRIP_TYPES_WITHOUT_PHONE_ANCHORS:
        return stored, []
    start, end = trip_time_range(row)
    known = {fix["timestamp"] for fix in stored}
    new = {}
    for fix in phone_anchors.fixes_from_points(phone_points, start, end):
        if fix["timestamp"] not in known:
            new.setdefault(fix["timestamp"], fix)
    return sorted(stored + list(new.values()), key=lambda fix: fix["timestamp"]), list(new.values())


def exact_anchors_for(row, fixes=None):
    """(exact anchors from the trip's phone fixes (those stored, unless given), notes about them for the
    trip's status). Raises ValueError if the trip can't be converted."""
    if fixes is None:
        fixes = database.phone_fixes(row["uid"])
    if not fixes:
        return [], []
    exact_anchors, statuses = phone_anchors.assess_phone_fixes(row, fixes)
    notes = []
    waited_until = [timestamp for timestamp, meters in exact_anchors if meters == 0]
    if waited_until:
        notes.append(f"Starts after your last phone point at the departure stop "
                     f"({time.strftime('%H:%M:%S', time.localtime(waited_until[0]))})")
    if len(exact_anchors) > len(waited_until):
        notes.append(f"Timed with {len(exact_anchors) - len(waited_until)} phone point(s)")
    contradicting = sum(status == phone_anchors.CONTRADICTS_STOP for status in statuses.values())
    if contradicting:
        notes.append(f"{contradicting} phone point(s) contradicted trainlog's realtime stop times and weren't used")
    return exact_anchors, notes


def send_trip_points(row, route, dawarich):
    motion_hint = MOTION_HINTS_BY_TRIP_TYPE.get(row.get("type", ""), {})
    dawarich.create_points(route, tracker_id_for_trip(row["uid"]), motion_hint)


def resend_trip(trip, route, dawarich):
    """Delete a trip's points in Dawarich and send the same points again. Dawarich then builds
    a track from them like from any points it gets late: only from points without a track,
    so no other track (or its manual corrections) is touched."""
    remove_trip_points(trip, dawarich)
    send_trip_points(json.loads(trip["csv_row"]), route, dawarich)
    database.record_trip_sent(trip["uid"], trip["sent_fingerprint"], route[0]["timestamp"], route[-1]["timestamp"],
                              len(route), database.sent_exact_anchors(trip))


def is_up_to_date(stored_trip, fingerprint):
    if stored_trip is None:
        return False
    if stored_trip["status"] == database.IN_DAWARICH:
        return stored_trip["sent_fingerprint"] == fingerprint
    if stored_trip["status"] in (database.SKIPPED, database.FAILED):
        return stored_trip["fingerprint"] == fingerprint
    return False  # planned trips are checked every run, removed ones may be back


def reason_not_to_send(row):
    """(status, reason) if the trip shouldn't go to Dawarich (yet), otherwise (None, "")."""
    trip_type = row.get("type", "")
    if trip_type in NOT_A_JOURNEY_TYPES:
        return database.SKIPPED, f"A {trip_type} is a place, not a journey."
    try:
        parse_utc_timestamp(row.get("utc_start_datetime"), "utc_start_datetime")
        trip_end = parse_utc_timestamp(row.get("utc_end_datetime"), "utc_end_datetime")
    except ValueError:
        return database.SKIPPED, "No exact date and time in trainlog."
    if trip_end > time.time():
        return database.PLANNED, "Will be sent once the trip is over."
    return None, ""


def mark_trips_gone_from_trainlog(trip_uids_in_export, log):
    """Trips missing from a complete export keep their points in Dawarich: an export can be wrong, and the
    phone points deleted for a trip don't come back. The trip's page offers to delete them."""
    gone_trips = [trip for trip in database.trainlog_trips_not_removed() if trip["uid"] not in trip_uids_in_export]
    if not gone_trips:
        return
    if len(gone_trips) > MAX_TRIPS_REMOVED_PER_RUN:
        log.warning(
            f"{len(gone_trips)} known trips are missing from the trainlog export. That's more than "
            f"{MAX_TRIPS_REMOVED_PER_RUN} at once, so none were marked as deleted, in case the export "
            "was incomplete. If you really deleted them in trainlog, raise MAX_TRIPS_REMOVED_PER_RUN "
            "in the .env file for one run (then `docker compose up -d`)."
        )
        return

    for trip in gone_trips:
        if trip["sent_fingerprint"]:
            database.set_trip_status(trip["uid"], database.REMOVED,
                                     "Gone from trainlog. Its points are still in Dawarich.")
            log.warning(f"{describe_stored_trip(trip)} is gone from trainlog. Its points are still in Dawarich: "
                        "if you deleted the trip, delete them on the trip's page.", trip["uid"])
        else:
            database.set_trip_status(trip["uid"], database.REMOVED, "Deleted in trainlog.")
            log.info(f"{describe_stored_trip(trip)} was deleted in trainlog.", trip["uid"])


def is_gone_with_points(trip):
    """Gone from trainlog, with its points still in Dawarich."""
    return trip is not None and trip["status"] == database.REMOVED and bool(trip["sent_fingerprint"])


def delete_points_of_gone_trip(uid, dawarich, log):
    """Asked for on the page of a trip that's gone from trainlog."""
    trip = database.get_trip(uid)
    if not is_gone_with_points(trip):
        log.warning("No points were deleted: the trip isn't gone from trainlog, or has none in Dawarich.", uid)
        return
    remove_trip_points(trip, dawarich)
    database.set_trip_status(uid, database.REMOVED, "Gone from trainlog. You deleted its points from Dawarich.")
    log.trips_removed += 1
    log.info(f"The points of {describe_stored_trip(trip)} were deleted from Dawarich.", uid)


def remove_deleted_trip(trip, dawarich, log):
    """Remove a trip that was deleted on the Drawn trips page from Dawarich."""
    if trip["sent_fingerprint"] and not remove_points_unless_refused(trip, dawarich, log):
        return
    where = where_trip_is_kept(trip["uid"])
    database.set_trip_status(trip["uid"], database.REMOVED, f"Deleted {where}.")
    log.trips_removed += 1
    log.info(f"{describe_stored_trip(trip)} was deleted {where}; its points were removed.", trip["uid"])


def remove_trip_points(trip, dawarich):
    """Delete the points this app sent for a trip, after noting the transport mode you chose for it."""
    tracker_id = tracker_id_for_trip(trip["uid"])
    points = [point for point in dawarich.get_points(trip["sent_start_timestamp"], trip["sent_end_timestamp"])
              if point.get("tracker_id") == tracker_id]
    transport_modes.remember_mode(trip, points, dawarich)
    dawarich.delete_points([point["id"] for point in points])
    database.record_trip_points_removed(trip["uid"])


def remove_points_unless_refused(trip, dawarich, log):
    """remove_trip_points, for a trip that isn't sent again. False if Dawarich failed on it: the trip
    then stays as it is for the next run, and the others go on."""
    try:
        remove_trip_points(trip, dawarich)
    except DawarichError as error:
        if error.status_code is None:  # no answer at all: the run stops
            raise
        log.error(f"Couldn't remove the points of {describe_stored_trip(trip)}: {error}. It's tried again in "
                  "the next run.", trip["uid"])
        return False
    return True


def route_of_trip(row, exact_anchors=()):
    """convert_trip with the right simplification for the trip. Returns (route points, warnings)."""
    return convert_trip(row, simplify_tolerance_for(row["uid"]), exact_anchors)


def simplify_tolerance_for(trip_uid):
    return DRAWN_TRIP_SIMPLIFY_TOLERANCE_METERS if is_drawn_trip(trip_uid) else SIMPLIFY_TOLERANCE_METERS


def trip_fingerprint(row, fixes=None):
    """Changes when the trip's points would. Phone fixes (those stored, unless given) only count for trips
    that have some, so trips without them kept their fingerprint when phone fixes were introduced."""
    relevant = {column: row.get(column, "") for column in FINGERPRINT_COLUMNS}
    relevant["converter_version"] = CONVERTER_VERSION
    if fixes is None:
        fixes = database.phone_fixes(row["uid"])
    if fixes:
        relevant["phone_fixes"] = [[fix["timestamp"], fix["latitude"], fix["longitude"], fix["accuracy"]]
                                   for fix in fixes]
        relevant["phone_anchor_version"] = PHONE_ANCHOR_VERSION
    if row.get("ignored_phone_fixes"):
        relevant["ignored_phone_fixes"] = row["ignored_phone_fixes"]
    if is_drawn_trip(row["uid"]):
        # Only for drawn trips, so changing these sends them again without touching trainlog trips
        # (that would rebuild their tracks and lose their manual mode corrections).
        relevant["simplify_tolerance_meters"] = DRAWN_TRIP_SIMPLIFY_TOLERANCE_METERS
        relevant["checkpoint_interval_seconds"] = CHECKPOINT_INTERVAL_SECONDS
        if fixes:
            relevant["phone_anchor_settings"] = [phone_anchors.MAX_ACCURACY_METERS,
                                                 phone_anchors.MAX_DISTANCE_FROM_ROUTE_METERS,
                                                 phone_anchors.MIN_DEVIATION_SECONDS,
                                                 phone_anchors.INACCURATE_MAX_TIME_OFF_SECONDS]
    return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode()).hexdigest()[:16]


def where_trip_is_kept(trip_uid):
    return "on the Drawn trips page" if is_drawn_trip(trip_uid) else "in trainlog"


def describe_csv_row(row):
    return describe_trip(row.get("start_datetime"), row.get("origin_station"), row.get("destination_station"))


def describe_stored_trip(trip):
    return describe_trip(trip["start_datetime"], trip["origin"], trip["destination"])


def describe_trip(start_datetime, origin, destination):
    """e.g. "the trip 2026-11-10 12:16 Elm Street → Harbour Gate"."""
    date = str(start_datetime or "")[:16] if len(str(start_datetime or "")) > 2 else "(no date)"
    return f"the trip {date} {origin} → {destination}"
