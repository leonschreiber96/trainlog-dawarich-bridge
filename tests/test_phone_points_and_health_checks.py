import unittest

from trackfixer.converter import convert_trip
from trackfixer.health_checks import check_phone_tracker_ids, check_shortcut_heartbeat, trip_track_problem
from trackfixer.phone_points import phone_points_during_trip, trip_time_looks_wrong

from .helpers import (APP_TRACKER_ID, encode_path, example_bus_trip_row, example_day_points,
                      meters_to_latitude_longitude, position_along_bus_route)


def berlin_time(timestamp):
    from datetime import datetime, timedelta, timezone
    return datetime.fromtimestamp(timestamp, timezone(timedelta(hours=1))).strftime("%H:%M:%S")


class PhonePointsDuringTripTest(unittest.TestCase):
    def test_finds_the_app_points_of_the_bus_ride_but_keeps_the_walk_to_the_stop(self):
        # The ride starts after the last point at the stop, 12:16:41 (see phone_anchors.departure_wait).
        waited_until = next(point["timestamp"] for point in example_day_points()
                            if berlin_time(point["timestamp"]) == "12:16:41")
        route, _ = convert_trip(example_bus_trip_row(), exact_anchors=[[waited_until, 0.0]])
        self.assertEqual(route[0]["timestamp"], waited_until + 1)
        found = phone_points_during_trip(route, example_day_points())

        # 12:16:41 (waiting at the stop, in trainlog's departure minute) and 12:25:33 (getting off at the
        # destination stop, just after trainlog's arrival time) are kept: the walks end and start there.
        self.assertEqual(
            [berlin_time(point["timestamp"]) for point in found],
            ["12:17:41", "12:19:48", "12:20:52", "12:21:56", "12:23:04", "12:24:15"],
        )
        self.assertFalse(trip_time_looks_wrong(route, found))

    def test_points_on_the_route_just_outside_the_trip_time_are_only_kept_at_the_station(self):
        # Just before departure and just after arrival, both on the route.
        route, _ = convert_trip(example_bus_trip_row())
        trip_start, trip_end = route[0]["timestamp"], route[-1]["timestamp"]

        def phone_point(timestamp, position):
            latitude, longitude = meters_to_latitude_longitude(position)
            return {"timestamp": timestamp, "latitude": str(latitude), "longitude": str(longitude),
                    "tracker_id": APP_TRACKER_ID}

        waiting_at_the_stop = phone_point(trip_start - 60, position_along_bus_route(0.02))  # ~40 m from the stop
        getting_off = phone_point(trip_end + 60, position_along_bus_route(0.98))  # ~40 m from the stop
        still_on_the_bus = phone_point(trip_end + 60, position_along_bus_route(0.85))  # ~270 m before the stop
        found = phone_points_during_trip(route, [waiting_at_the_stop, getting_off, still_on_the_bus])
        self.assertEqual(found, [still_on_the_bus])

    def test_a_point_at_the_stop_in_the_departure_minute_is_kept_for_trips_sent_before(self):
        # Earlier versions started the trip at :00 and left such a point where the walk ends.
        route, _ = convert_trip(example_bus_trip_row())
        trip_start = route[0]["timestamp"]

        def phone_point(timestamp, position):
            latitude, longitude = meters_to_latitude_longitude(position)
            return {"timestamp": timestamp, "latitude": str(latitude), "longitude": str(longitude),
                    "tracker_id": APP_TRACKER_ID}

        moving_off = phone_point(trip_start + 40, position_along_bus_route(0.02))  # ~40 m from the stop
        a_minute_later = phone_point(trip_start + 70, position_along_bus_route(0.02))
        points = [moving_off, a_minute_later]
        self.assertEqual(phone_points_during_trip(route, points, keep_departure_minute=True), [a_minute_later])
        # A trip being sent has no phone point during its time, or Dawarich wouldn't cut the phone's track.
        self.assertEqual(phone_points_during_trip(route, points), points)

    def test_a_trip_logged_at_the_wrong_time_is_recognized(self):
        # A trip at the same time as the bus ride, but about 5 km away: the phone was
        # somewhere else, so this trip's time in trainlog must be wrong.
        bus_route, _ = convert_trip(example_bus_trip_row())
        route_5_km_north = [[point["longitude"], point["latitude"] + 0.045] for point in bus_route]
        route, _ = convert_trip(example_bus_trip_row(path=encode_path(route_5_km_north)))
        found = phone_points_during_trip(route, example_day_points())
        self.assertTrue(trip_time_looks_wrong(route, found))


class TripTrackCheckTest(unittest.TestCase):
    """The bus ride as sent by this app, after its phone points were deleted: the walk to the
    stop before it and the canteen after it are left, and Dawarich has assigned points to tracks."""

    TRIP_TRACK, WALK_TRACK, CANTEEN_TRACK = 7, 8, 9

    def setUp(self):
        self.route, _ = convert_trip(example_bus_trip_row())
        trip_start, trip_end = self.route[0]["timestamp"], self.route[-1]["timestamp"]
        self.walk_to_the_stop = [dict(point, track_id=self.WALK_TRACK) for point in example_day_points()
                                 if point["tracker_id"] == APP_TRACKER_ID and point["timestamp"] < trip_start]
        self.canteen = [dict(point, track_id=self.CANTEEN_TRACK) for point in example_day_points()
                        if point["tracker_id"] == APP_TRACKER_ID and point["timestamp"] > trip_end + 5 * 60]
        self.trip_points = [dict(point, tracker_id="trainlog-1234", track_id=self.TRIP_TRACK, anomaly=False)
                            for point in self.route]

    def check(self, points):
        return trip_track_problem("the bus ride", "1234", self.route, points)

    def test_all_is_well(self):
        self.assertIsNone(self.check(self.walk_to_the_stop + self.trip_points + self.canteen))

    def test_trip_without_a_track_is_fixed_by_sending_it_again(self):
        trip_points = [dict(point, track_id=None) for point in self.trip_points]
        description, resending_can_fix_it = self.check(self.walk_to_the_stop + trip_points + self.canteen)
        self.assertIn(f"{len(trip_points)} of the {len(trip_points)} points of the bus ride belonged to no track",
                      description)
        self.assertTrue(resending_can_fix_it)

    def test_stop_left_out_of_the_tracks_is_fine(self):
        # As Dawarich did with a 10 minute wait at Dortmund Hbf: the track ends on arriving, the
        # point of leaving belongs to no track, and a new track starts with the next point.
        middle = len(self.trip_points) // 2
        before, after = self.trip_points[:middle + 1], self.trip_points[middle + 1:]
        leaving = dict(before[-1], timestamp=(before[-1]["timestamp"] + after[0]["timestamp"]) // 2, track_id=None)
        after = [dict(point, track_id=self.TRIP_TRACK + 10) for point in after]
        self.assertIsNone(self.check(self.walk_to_the_stop + before + [leaving] + after + self.canteen))

    def test_stop_at_the_end_left_out_of_the_tracks_is_fine(self):
        # Waiting at the destination, a few meters from the last tracked point.
        last = self.trip_points[-1]
        waiting = [dict(last, timestamp=last["timestamp"] + seconds, track_id=None,
                        latitude=last["latitude"] + 0.0005) for seconds in (300, 360)]
        self.assertIsNone(self.check(self.walk_to_the_stop + self.trip_points + waiting + self.canteen))

    def test_untracked_point_away_from_a_stop_still_counts(self):
        middle = len(self.trip_points) // 2
        trip_points = list(self.trip_points)
        trip_points[middle] = dict(trip_points[middle], track_id=None, latitude=trip_points[middle]["latitude"] + 0.01)
        description, _ = self.check(self.walk_to_the_stop + trip_points + self.canteen)
        self.assertIn(f"1 of the {len(trip_points)} points of the bus ride belonged to no track", description)

    def test_trip_flagged_as_gps_noise_is_not(self):
        trip_points = [dict(point, track_id=None, anomaly=True) for point in self.trip_points]
        description, resending_can_fix_it = self.check(self.walk_to_the_stop + trip_points + self.canteen)
        self.assertIn("as GPS noise", description)
        self.assertFalse(resending_can_fix_it)

    def test_phone_track_running_straight_across_the_trip(self):
        canteen_in_the_walk_track = [dict(point, track_id=self.WALK_TRACK) for point in self.canteen]
        description, resending_can_fix_it = self.check(
            self.walk_to_the_stop + self.trip_points + canteen_in_the_walk_track)
        self.assertIn("straight line across the bus ride", description)
        self.assertTrue(resending_can_fix_it)

    def test_walk_ending_at_the_stop_in_the_departure_minute(self):
        # As trips sent by earlier versions have it: such a point doesn't stop the check.
        last = self.walk_to_the_stop[-1]
        at_the_stop = dict(last, timestamp=self.route[0]["timestamp"] + 30,
                           latitude=self.route[0]["latitude"], longitude=self.route[0]["longitude"])
        self.assertIsNone(self.check(self.walk_to_the_stop + [at_the_stop] + self.trip_points + self.canteen))

        canteen_in_the_walk_track = [dict(point, track_id=self.WALK_TRACK) for point in self.canteen]
        description, _ = self.check(self.walk_to_the_stop + [at_the_stop] + self.trip_points
                                    + canteen_in_the_walk_track)
        self.assertIn("straight line across the bus ride", description)

    def test_nothing_is_judged_without_track_ids(self):
        # Older Dawarich versions don't say which track a point belongs to.
        points = [{key: value for key, value in point.items() if key != "track_id"}
                  for point in self.walk_to_the_stop + self.trip_points + self.canteen]
        self.assertIsNone(self.check(points))


class HealthCheckTest(unittest.TestCase):
    def test_warns_when_the_shortcut_sends_no_tracker_id(self):
        warnings = check_phone_tracker_ids(example_day_points())
        self.assertEqual(len(warnings), 1)
        self.assertIn("without a tracker id", warnings[0])

    def test_no_warning_when_all_phone_points_share_one_tracker_id(self):
        points = [dict(point, tracker_id=APP_TRACKER_ID) if not point["tracker_id"] else point
                  for point in example_day_points()]
        self.assertEqual(check_phone_tracker_ids(points), [])

    def test_no_warning_once_the_shortcut_was_fixed_during_the_day(self):
        # Shortcut points before 13:00 still have no tracker id, later ones have the app's.
        one_pm = example_day_points()[0]["timestamp"] + 13 * 60 * 60
        points = [dict(point, tracker_id=APP_TRACKER_ID) if not point["tracker_id"] and point["timestamp"] > one_pm
                  else point for point in example_day_points()]
        self.assertEqual(check_phone_tracker_ids(points), [])

    def test_warns_when_the_app_got_a_new_tracker_id(self):
        # E.g. after reinstalling the app: the Shortcut still sends the old id.
        points = [dict(point, tracker_id=APP_TRACKER_ID) if not point["tracker_id"] else point
                  for point in example_day_points()]
        points = [dict(point, tracker_id="NEW-APP-ID") if point["tracker_id"] == APP_TRACKER_ID
                  and point["accuracy"] is not None else point for point in points]
        warnings = check_phone_tracker_ids(points)
        self.assertEqual(len(warnings), 1)
        self.assertIn(f"sends tracker id {APP_TRACKER_ID}, but the Dawarich app now uses NEW-APP-ID", warnings[0])

    def test_shortcut_heartbeat(self):
        points = example_day_points()
        day_start, day_end = points[0]["timestamp"], points[-1]["timestamp"] + 60
        # The longest silence that day was 30 minutes (15:15 to 15:45).
        self.assertEqual(check_shortcut_heartbeat(points, day_start, day_end, max_silence_minutes=60), [])
        self.assertEqual(len(check_shortcut_heartbeat(points, day_start, day_end, max_silence_minutes=20)), 1)
        self.assertEqual(len(check_shortcut_heartbeat([], day_start, day_end, max_silence_minutes=60)), 1)


if __name__ == "__main__":
    unittest.main()
