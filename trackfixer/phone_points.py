"""Finding phone points (Dawarich app, iOS Shortcut) that were recorded during a trip
(from trainlog, or drawn in this app).

trainlog routes follow the real tracks and roads, phone points cut corners. Phone
points recorded during a trip only create a second, worse track for the same ride,
so they get deleted.

Points here are dicts with "timestamp", "latitude" and "longitude", either from
Dawarich's API or from converter.convert_trip.
"""

import math

from .config import tuning_number

TRAINLOG_TRACKER_PREFIX = "trainlog-"

# Trips drawn on a map in this app (see drawn_trips.py) have uids like "drawn-3" and tracker ids
# like "trackfixer-drawn-3". trainlog's uids are numbers, so they never clash.
DRAWN_TRIP_UID_PREFIX = "drawn-"
DRAWN_TRIP_TRACKER_PREFIX = "trackfixer-"

# trainlog times are only accurate to the minute, and rides can run late. Phone points
# up to this long before/after a trip are deleted too, but only if they lie on the route.
TIME_BUFFER_SECONDS = tuning_number("PHONE_POINTS_TIME_BUFFER_MINUTES", 3) * 60
MAX_DISTANCE_FROM_ROUTE_METERS = tuning_number("PHONE_POINTS_MAX_DISTANCE_FROM_ROUTE_METERS", 50)

# ...except at the station itself: a point there before departure or after arrival is you
# waiting or getting off. It's where your walk to or from the station starts, so it stays, even
# inside the trip's time. (Platforms are long, and the station's position in trainlog is just one
# spot of it.)
STATION_RADIUS_METERS = tuning_number("STATION_RADIUS_METERS", 150)
# trainlog only has the departure's minute, and the trip starts at its first second. The phone mostly
# records nothing while you wait, and its next point when the ride moves off, in that minute: at the
# station, it's still where your walk ends, as a point there just after the arrival minute began is.
# Inside the trip's time, though, Dawarich doesn't cut the phone's track where the trip is: it ran in a
# straight line to the next phone point after the trip. So such a point is moved to just before the
# trip starts (points_waiting_in_departure_minute).
DEPARTURE_MINUTE_SECONDS = 59

# If most phone points recorded during a trip are this far from its route, the trip's
# time in trainlog is probably wrong (wrong day, time zone...). Nothing gets deleted then.
FAR_FROM_ROUTE_METERS = tuning_number("WRONG_TRIP_TIME_DISTANCE_METERS", 1000)
MIN_POINTS_TO_JUDGE_TRIP_TIME = 3

METERS_PER_DEGREE_LATITUDE = 111_320


def is_drawn_trip(trip_uid):
    return trip_uid.startswith(DRAWN_TRIP_UID_PREFIX)


def tracker_id_for_trip(trip_uid):
    if is_drawn_trip(trip_uid):
        return f"{DRAWN_TRIP_TRACKER_PREFIX}{trip_uid}"
    return f"{TRAINLOG_TRACKER_PREFIX}{trip_uid}"


def is_trip_point(point):
    """A point of a trainlog trip or a drawn trip, i.e. not a phone point."""
    return (point.get("tracker_id") or "").startswith((TRAINLOG_TRACKER_PREFIX, DRAWN_TRIP_TRACKER_PREFIX))


def phone_points_during_trip(route, points_around_trip):
    """Phone points recorded while riding: all of them inside the trip's time, plus
    those just before or after it that lie on the route, except at the station."""
    trip_start = route[0]["timestamp"]
    trip_end = route[-1]["timestamp"]

    found = []
    for point in points_around_trip:
        if is_trip_point(point) or at_station(point, route):
            continue
        inside_trip_time = trip_start <= point["timestamp"] <= trip_end
        inside_buffer_time = trip_start - TIME_BUFFER_SECONDS <= point["timestamp"] <= trip_end + TIME_BUFFER_SECONDS
        if inside_trip_time:
            found.append(point)
        elif inside_buffer_time and distance_to_route_meters(point, route) <= MAX_DISTANCE_FROM_ROUTE_METERS:
            found.append(point)
    return found


def points_waiting_in_departure_minute(route, points_around_trip):
    """Phone points kept at the departure station (see at_station) that are inside the trip's time,
    each with the timestamp it's moved to, oldest first: [(point, new timestamp), ...]. The last of
    them gets the second before the trip starts, the one before it the second before that..."""
    trip_start = route[0]["timestamp"]
    waiting = sorted((point for point in points_around_trip
                      if not is_trip_point(point) and trip_start <= point["timestamp"] <= trip_start + DEPARTURE_MINUTE_SECONDS
                      and at_station(point, route)),
                     key=lambda point: point["timestamp"])
    return [(point, trip_start - (len(waiting) - index)) for index, point in enumerate(waiting)]


def at_station(point, route):
    """Is it at the departure station before the ride left (until its departure minute is over),
    or at the arrival station after the ride arrived?"""
    if point["timestamp"] <= route[0]["timestamp"] + DEPARTURE_MINUTE_SECONDS:
        station = route[0]
    elif point["timestamp"] > route[-1]["timestamp"]:
        station = route[-1]
    else:
        return False
    return distance_to_segment_meters(point, station, station) <= STATION_RADIUS_METERS


def trip_time_looks_wrong(route, phone_points):
    """True if most phone points recorded during the trip were nowhere near its route."""
    trip_start = route[0]["timestamp"]
    trip_end = route[-1]["timestamp"]
    inside_trip_time = [point for point in phone_points if trip_start <= point["timestamp"] <= trip_end]
    far_away = [point for point in inside_trip_time if distance_to_route_meters(point, route) > FAR_FROM_ROUTE_METERS]
    return len(far_away) >= MIN_POINTS_TO_JUDGE_TRIP_TIME and len(far_away) > len(inside_trip_time) / 2


def distance_to_route_meters(point, route):
    """Shortest distance from a point to the line connecting the route's points."""
    route_segments = list(zip(route, route[1:])) or [(route[0], route[0])]
    return min(distance_to_segment_meters(point, start, end) for start, end in route_segments)


def distance_to_segment_meters(point, segment_start, segment_end):
    # At these distances the earth is flat enough: turn lat/lon into x/y meters around the point.
    point_latitude = float(point["latitude"])
    point_longitude = float(point["longitude"])
    meters_per_degree_longitude = METERS_PER_DEGREE_LATITUDE * math.cos(math.radians(point_latitude))

    def to_meters(other):
        x = (float(other["longitude"]) - point_longitude) * meters_per_degree_longitude
        y = (float(other["latitude"]) - point_latitude) * METERS_PER_DEGREE_LATITUDE
        return x, y

    # The point itself is now at (0, 0).
    start_x, start_y = to_meters(segment_start)
    end_x, end_y = to_meters(segment_end)
    segment_x, segment_y = end_x - start_x, end_y - start_y
    segment_length_squared = segment_x**2 + segment_y**2

    if segment_length_squared == 0:
        return math.hypot(start_x, start_y)

    # How far along the segment (0 = start, 1 = end) the point is closest to it.
    position_on_segment = -(start_x * segment_x + start_y * segment_y) / segment_length_squared
    position_on_segment = max(0.0, min(1.0, position_on_segment))

    closest_x = start_x + position_on_segment * segment_x
    closest_y = start_y + position_on_segment * segment_y
    return math.hypot(closest_x, closest_y)
