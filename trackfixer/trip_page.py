"""What a trip's page shows: the phone points deleted for it and those kept to time it, each against the
trip as it was sent. And for the drawn trip editor, what saving a trip would do."""

import statistics

from . import database
from .converter import trip_time_range
from .phone_anchors import (AT_A_STOP, AT_DEPARTURE, CONTRADICTS_STOP, IGNORED, NOT_A_FIX, NOT_NEEDED, UNUSABLE, USED,
                            assess_phone_fixes, explain_phone_fixes)
from .phone_points import TIME_BUFFER_SECONDS, phone_points_during_trip, trip_time_looks_wrong
from .trip_sync import reason_not_to_send, route_of_trip, with_fixes_from

# The trip as sent didn't use the point, though today's rules would (e.g. sent by an earlier version).
NOT_SENT = "not sent with it"
NOT_SENT_AT_DEPARTURE = "at the departure stop, not sent with it"
# At the departure stop before the point the trip as sent starts after: nothing to use it for.
WAITING_BEFORE_DEPARTURE = "waiting before departure"

# What a point did for the trip's times, in the page's words.
ROLES = {
    USED: "times the trip",
    AT_DEPARTURE: "times the trip: it starts right after",
    NOT_NEEDED: "not needed",
    AT_A_STOP: "not needed: waiting at a stop",
    IGNORED: "left out by you",
    CONTRADICTS_STOP: "contradicts a stop time",
    UNUSABLE: "not used",
    NOT_A_FIX: "not used",
    NOT_SENT: "not used when this trip was sent",
    NOT_SENT_AT_DEPARTURE: "at the departure stop; not used when this trip was sent",
    WAITING_BEFORE_DEPARTURE: "waiting at the departure stop, before the trip starts",
}


def trip_points(trip, row):
    """(timing, error, points, summary) for a trip's page. If the trip can't be converted, timing is None,
    error says why, and the points only have what was recorded of them."""
    deleted = database.deleted_points(trip["uid"])
    fixes = database.phone_fixes(trip["uid"])
    fix_places = {place(fix) for fix in fixes}
    others = [point for point in deleted if place(point) not in fix_places]
    deleted_places = {place(point) for point in deleted}
    sent_anchors = database.sent_exact_anchors(trip) if trip["sent_fingerprint"] else None

    try:
        timing = explain_phone_fixes(row, fixes, others, sent_anchors)
        points, error = timing.pop("fixes"), None
    except ValueError as problem:
        timing, error = None, str(problem)
        points = [{"timestamp": point["timestamp"], "latitude": point["latitude"], "longitude": point["longitude"],
                   "accuracy": point["accuracy"], "status": NOT_A_FIX, "why": "the trip can't be converted", "meters": None,
                   "trainlog_time": None, "timed_time": None, "contradicted_stops": []}
                  for point in sorted([*fixes, *others], key=lambda point: point["timestamp"])]

    for point in points:
        point["is_fix"] = place(point) in fix_places
        if point["is_fix"] and sent_anchors is not None and timing:
            point["status"] = status_as_sent(point, sent_anchors)
        # Only what was recorded counts as deleted here. About other points, the page asks Dawarich.
        point["deleted"] = place(point) in deleted_places
        point["role"] = ROLES[point["status"]]
        if point["status"] == NOT_A_FIX and not point["why"]:
            point["why"] = "not kept for timing when it was deleted"
        point["off_by"] = point["timestamp"] - point["timed_time"] if point["timed_time"] is not None else None
        point["relevant"] = point["status"] in (USED, AT_DEPARTURE, IGNORED, CONTRADICTS_STOP) \
            or bool(point["contradicted_stops"])
    return timing, error, points, summarise(points)


def status_as_sent(point, sent_anchors):
    """What a phone fix did for the trip as Dawarich has it, whatever would be chosen for it today."""
    if point["status"] == IGNORED:  # just chosen on the page; the trip is sent again for it
        return IGNORED
    meters_sent_with = {int(timestamp): float(meters) for timestamp, meters in sent_anchors}
    if point["timestamp"] in meters_sent_with:
        return AT_DEPARTURE if meters_sent_with[point["timestamp"]] == 0 else USED
    starts_after = max((timestamp for timestamp, meters in meters_sent_with.items() if meters == 0), default=None)
    if starts_after is not None and point["timestamp"] < starts_after:
        return WAITING_BEFORE_DEPARTURE
    return {USED: NOT_SENT, AT_DEPARTURE: NOT_SENT_AT_DEPARTURE}.get(point["status"], point["status"])


def place(point):
    """Tells points apart: two devices can record at the same second."""
    return int(point["timestamp"]), round(float(point["latitude"]), 6), round(float(point["longitude"]), 6)


def summarise(points):
    deleted = [point for point in points if point["deleted"]]
    accuracies = [point["accuracy"] for point in deleted if point["accuracy"] is not None]
    apart = [abs(point["off_by"]) for point in deleted if point["off_by"] is not None]
    return {
        "deleted": len(deleted),
        "timing": sum(point["status"] == USED for point in deleted),
        "typical_accuracy": statistics.median(accuracies) if accuracies else None,
        "worst_accuracy": max(accuracies, default=None),
        "typical_apart": statistics.median(apart) if apart else None,
        "worst_apart": max(apart, default=None),
    }


def preview_of_saving(row, get_points):
    """What saving a drawn trip as it is now would do with the phone points: the same steps a run takes
    (trip_sync.plan_sending), without changing anything. get_points(start, end): Dawarich's points.
    Returns the phone fixes with what becomes of each, the points that would be deleted (two devices can
    record in the same second),
    whether most points are so far from the route that none would be, and why the trip wouldn't be
    sent yet, if so. Raises ValueError if the trip can't be converted."""
    status, reason = reason_not_to_send(row)
    if status:
        return {"fixes": [], "doomed": [], "time_looks_wrong": False, "not_sent": reason}

    start, end = trip_time_range(row)
    points_around = get_points(start - TIME_BUFFER_SECONDS, end + TIME_BUFFER_SECONDS)
    nominal_route, _ = route_of_trip(row)
    recorded = phone_points_during_trip(nominal_route, points_around)
    looks_wrong = trip_time_looks_wrong(nominal_route, recorded)
    fixes, _ = with_fixes_from(row, [] if looks_wrong else recorded)
    exact_anchors, statuses = assess_phone_fixes(row, fixes)
    route, _ = route_of_trip(row, exact_anchors)
    doomed = [] if looks_wrong else phone_points_during_trip(route, points_around)
    return {
        "fixes": [dict(fix, status=statuses[fix["timestamp"]]) for fix in fixes if start < fix["timestamp"] < end],
        "doomed": [{"timestamp": point["timestamp"], "latitude": float(point["latitude"]),
                    "longitude": float(point["longitude"])} for point in doomed],
        "time_looks_wrong": looks_wrong,
        "not_sent": "",
    }
