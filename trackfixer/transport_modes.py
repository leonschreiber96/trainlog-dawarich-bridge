"""The transport mode of each trip's track in Dawarich.

Dawarich detects the mode from speeds, but trainlog knows it: every full run (nightly, "Run now", upload)
sets it. Where you correct it in Dawarich, your choice counts instead. A correction there is lost when the
trip's points are sent again, or with "Recalculate tracks & stats", so your choice is read from Dawarich and
kept here per trip (trips.mode_chosen): before a trip's points are deleted, and in every full run.

trips.mode_set is the mode a trip's track had when this app last set it, so that a correction to another
one is known to be yours.
"""

from collections import Counter

from . import database
from .dawarich import DawarichError
from .phone_points import tracker_id_for_trip

# Dawarich's mode for each trainlog trip type. It has none for trams and metros. Other types (aerialway,
# scooter, ski, other) keep what Dawarich detects, unless you choose one.
MODE_BY_TRIP_TYPE = {
    "walk": "walking",
    "run": "running",  # only in drawn trips
    "cycle": "cycling",
    "car": "driving",
    "bus": "bus",
    "train": "train",
    "rail": "train",
    "tram": "train",
    "metro": "train",
    "funicular": "train",
    "ferry": "boat",
    "air": "flying",
    "helicopter": "flying",
}

# A correction to one of these is about a stop or a gap, not about how you travelled.
NOT_A_CHOICE = {"stationary", "unknown"}


def mode_of(trip):
    """(Dawarich's mode a trip gets, or None; whether you chose it)."""
    if trip["mode_chosen"]:
        return trip["mode_chosen"], True
    return MODE_BY_TRIP_TYPE.get(trip["trip_type"]), False


def keep_trip_modes(dawarich, log):
    """At the end of a full run: note your corrections, and set each trip's mode on the tracks that lack it."""
    from .trip_sync import describe_stored_trip  # trip_sync imports this module

    changed, switched_off = 0, Counter()
    for trip in database.trips_with_points():
        try:
            changed += keep_trip_mode(trip, dawarich, switched_off)
        except DawarichError as error:
            if error.status_code in (None, 404):  # no answer, or a Dawarich without this part of its API
                needs = " They need Dawarich 1.26 or newer." if error.status_code == 404 else ""
                log.warning(f"Couldn't set the trips' transport modes: {error}.{needs}")
                break
            log.warning(f"Couldn't set the transport mode of {describe_stored_trip(trip)}: {error}", trip["uid"])
    for mode, count in switched_off.items():
        log.warning(f"The transport mode \"{mode}\" is switched off in Dawarich (Settings, Data processing), so "
                    f"{count} trip(s) don't have it.")
    if changed:
        log.info(f"Set the transport mode of {changed} trip(s) in Dawarich.")


def keep_trip_mode(trip, dawarich, switched_off):
    """True if the trip's track in Dawarich was given another mode. switched_off: counts the modes wanted
    that Dawarich doesn't allow."""
    tracker_id = tracker_id_for_trip(trip["uid"])
    points = dawarich.get_points(trip["sent_start_timestamp"], trip["sent_end_timestamp"])
    segments, enabled_modes = segments_of([p for p in points if p.get("tracker_id") == tracker_id], dawarich)
    if not segments:
        return False  # no track yet

    wanted, may_change = read_choice(trip, segments)
    if not may_change or not wanted:
        return False
    if wanted not in enabled_modes:
        switched_off[wanted] += 1
        return False
    moving = [segment for segment in segments if segment["transportation_mode"] != "stationary"]
    to_change = [segment for segment in moving or segments
                 if segment["transportation_mode"] != wanted
                 and not (segment["manually_corrected"] and segment["transportation_mode"] in NOT_A_CHOICE)]
    for segment in to_change:
        dawarich.set_segment_mode(segment["track_id"], segment["id"], wanted)
    database.record_trip_mode_set(trip["uid"], wanted)  # only once all of them have it
    return bool(to_change)


def remember_mode(trip, points, dawarich):
    """Before a trip's points are deleted: keep the mode you chose for it. points: the trip's. Raises
    DawarichError if Dawarich can't say, so that they stay."""
    segments, _ = segments_of(points, dawarich, skip_missing=True)
    if segments:
        read_choice(trip, segments)


def segments_of(points, dawarich, skip_missing=False):
    """(the segments of the tracks these points are in, the modes switched on in Dawarich).
    skip_missing: leave out tracks it answers 404 for (just rebuilt, or a Dawarich without this part of its API)."""
    segments, enabled_modes = [], []
    for track_id in sorted({point["track_id"] for point in points if point.get("track_id")}):
        try:
            track = dawarich.track_segments(track_id)
        except DawarichError as error:
            if skip_missing and error.status_code == 404:
                continue
            raise
        segments += [dict(segment, track_id=track_id) for segment in track["segments"]]
        enabled_modes = track["enabled_modes"]
    return segments, enabled_modes


def read_choice(trip, segments):
    """Store the mode you chose for the trip in Dawarich, if you did. Returns (the mode the trip should
    have, or None; whether its segments may be changed)."""
    chosen, mode_set = trip["mode_chosen"], trip["mode_set"]
    corrected = [segment for segment in segments
                 if segment["manually_corrected"] and segment["transportation_mode"] not in NOT_A_CHOICE]
    modes = {segment["transportation_mode"] for segment in corrected}
    default = MODE_BY_TRIP_TYPE.get(trip["trip_type"])
    wanted = chosen or default
    new = modes - {mode_set, wanted}
    may_change = True
    if len(new) == 1 and modes - new <= {mode_set}:
        chosen = new.pop()
    elif not modes <= {mode_set, wanted}:
        # Parts of the trip have different modes of yours: they stay as they are. If the track is rebuilt,
        # the trip gets the one that covered the most time.
        chosen, may_change = mode_covering_most_time(corrected), False
        database.record_trip_mode_set(trip["uid"], None)  # so that one mode for all parts is seen as yours again
    if chosen != trip["mode_chosen"]:
        database.record_trip_mode_chosen(trip["uid"], chosen)
    return chosen or default, may_change


def mode_covering_most_time(segments):
    seconds = Counter()
    for segment in segments:
        seconds[segment["transportation_mode"]] += segment.get("duration") or 0
    return max(sorted(seconds), key=seconds.__getitem__)
