import dataclasses
import json
import math
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

from trackfixer import database, runner
from trackfixer.backed_up_phone_fixes import record_deleted_points_from_backups
from trackfixer.converter import convert_trip, distance_meters
from trackfixer.dawarich import DawarichError
from trackfixer.phone_point_cleanup import update_dawarich
from trackfixer.run_log import RunLog
from trackfixer.notifications import send_problem_email
from trackfixer.trip_sync import (CONVERTER_VERSION, delete_points_of_gone_trip, is_gone_with_points,
                                  trip_fingerprint)
from trackfixer.web import create_app

from . import helpers
from .helpers import (APP_TRACKER_ID, BERLIN, FakeDawarich, example_bus_trip_row, example_day_points,
                      meters_to_latitude_longitude, position_along_bus_route, sync_stored_trip, sync_trips,
                      temporary_settings)


def new_run_log():
    return RunLog(database.start_run("manual"))


def points_of_tracker(dawarich, tracker_id):
    return [point for point in dawarich.points if point.get("tracker_id") == tracker_id]


class TripSyncTest(unittest.TestCase):
    def setUp(self):
        self.settings = temporary_settings()
        self.dawarich = FakeDawarich()

    def test_new_trip_is_sent_as_its_own_tracker(self):
        log = new_run_log()
        sync_trips([example_bus_trip_row()], True, self.dawarich, log)

        expected_route, _ = convert_trip(example_bus_trip_row())
        self.assertEqual(log.trips_sent, 1)
        self.assertEqual(len(points_of_tracker(self.dawarich, "trainlog-1234")), len(expected_route))
        self.assertEqual(database.get_trip("1234")["status"], database.IN_DAWARICH)

    def test_points_tell_dawarich_the_mode_of_transport(self):
        sync_trips([example_bus_trip_row(), example_bus_trip_row(uid="2", type="walk", utc_start_datetime="2026-11-09 11:16:00",
                                                                 utc_end_datetime="2026-11-09 11:25:00")],
                   True, self.dawarich, new_run_log())

        bus_hints = {str(point["motion_data"]) for point in points_of_tracker(self.dawarich, "trainlog-1234")}
        walk_hints = {str(point["motion_data"]) for point in points_of_tracker(self.dawarich, "trainlog-2")}
        self.assertEqual(bus_hints, {"{'activity': 'IN_BUS'}"})
        self.assertEqual(walk_hints, {"{'motion': ['walking'], 'motion_authoritative': True}"})

    def test_changing_the_trip_type_in_trainlog_sends_the_trip_again(self):
        sync_trips([example_bus_trip_row()], True, self.dawarich, new_run_log())
        log = new_run_log()
        sync_trips([example_bus_trip_row(type="tram")], True, self.dawarich, log)

        self.assertEqual(log.trips_sent, 1)
        tram_hints = {str(point["motion_data"]) for point in points_of_tracker(self.dawarich, "trainlog-1234")}
        self.assertEqual(tram_hints, {"{'activity': 'IN_TRAM'}"})

    def test_unchanged_trip_is_not_sent_again(self):
        sync_trips([example_bus_trip_row()], True, self.dawarich, new_run_log())
        points_before = points_of_tracker(self.dawarich, "trainlog-1234")
        log = new_run_log()
        sync_trips([example_bus_trip_row(notes="edited a note")], True, self.dawarich, log)

        self.assertEqual(log.trips_sent, 0)
        self.assertEqual(points_of_tracker(self.dawarich, "trainlog-1234"), points_before)

    def test_changed_trip_replaces_its_points(self):
        sync_trips([example_bus_trip_row()], True, self.dawarich, new_run_log())
        old_points = points_of_tracker(self.dawarich, "trainlog-1234")

        log = new_run_log()
        sync_trips([example_bus_trip_row(arrival_delay="120")], True, self.dawarich, log)
        new_points = points_of_tracker(self.dawarich, "trainlog-1234")
        expected_route, _ = convert_trip(example_bus_trip_row(arrival_delay="120"))

        self.assertEqual(log.trips_sent, 1)
        self.assertEqual([point["timestamp"] for point in new_points], [point["timestamp"] for point in expected_route])
        self.assertEqual(new_points[-1]["timestamp"], old_points[-1]["timestamp"] + 120)

    def test_a_change_in_trainlog_names_the_changed_columns(self):
        sync_trips([example_bus_trip_row()], True, self.dawarich, new_run_log())
        log = new_run_log()
        sync_trips([example_bus_trip_row(arrival_delay="120")], True, self.dawarich, log)

        messages = [event["message"] for event in database.run_events(log.run_id)]
        self.assertTrue(any("changed in trainlog (arrival_delay)" in message for message in messages))

    def test_trips_sent_again_after_an_app_update_are_not_blamed_on_trainlog(self):
        sync_trips([example_bus_trip_row()], True, self.dawarich, new_run_log())
        log = new_run_log()
        with unittest.mock.patch("trackfixer.trip_sync.CONVERTER_VERSION", CONVERTER_VERSION + 1):
            sync_trips([example_bus_trip_row()], True, self.dawarich, log)

        messages = [event["message"] for event in database.run_events(log.run_id)]
        self.assertEqual(log.trips_sent, 1)
        self.assertFalse(any("changed in trainlog" in message for message in messages))
        self.assertTrue(any("1 of them didn't change in trainlog" in message for message in messages))

    def send_two_trips_then_drop_one(self):
        """Trip 1234 is sent, then missing from the next export. Returns (its points, the other trip's row)."""
        other = example_bus_trip_row(uid="99", utc_start_datetime="2026-11-09 11:16:00",
                                     utc_end_datetime="2026-11-09 11:25:00")
        sync_trips([example_bus_trip_row(), other], True, self.dawarich, new_run_log())
        sent = points_of_tracker(self.dawarich, "trainlog-1234")
        sync_trips([other], True, self.dawarich, new_run_log())
        return sent, other

    def test_a_trip_gone_from_trainlog_keeps_its_points_and_is_warned_about_once(self):
        sent, other = self.send_two_trips_then_drop_one()

        self.assertEqual(points_of_tracker(self.dawarich, "trainlog-1234"), sent)
        self.assertTrue(is_gone_with_points(database.get_trip("1234")))
        log = new_run_log()
        sync_trips([other], True, self.dawarich, log)
        self.assertEqual(log.problems, [])

    def test_a_trip_back_unchanged_isnt_sent_again(self):
        sent, other = self.send_two_trips_then_drop_one()

        log = new_run_log()
        sync_trips([example_bus_trip_row(), other], True, self.dawarich, log)

        self.assertEqual((log.trips_sent, database.get_trip("1234")["status"]), (0, database.IN_DAWARICH))
        self.assertEqual(points_of_tracker(self.dawarich, "trainlog-1234"), sent)

    def test_a_trip_back_changed_has_its_points_replaced(self):
        sent, other = self.send_two_trips_then_drop_one()

        log = new_run_log()
        sync_trips([example_bus_trip_row(arrival_delay="120"), other], True, self.dawarich, log)

        self.assertEqual((log.trips_sent, database.get_trip("1234")["status"]), (1, database.IN_DAWARICH))
        points = points_of_tracker(self.dawarich, "trainlog-1234")
        self.assertEqual(points[-1]["timestamp"], sent[-1]["timestamp"] + 120)
        self.assertEqual(len(points), len(sent))

    def test_the_points_of_a_gone_trip_are_deleted_when_asked(self):
        sent, _ = self.send_two_trips_then_drop_one()
        other_points = points_of_tracker(self.dawarich, "trainlog-99")
        stray = dict(sent[0], id=999, tracker_id=APP_TRACKER_ID)
        self.dawarich.points.append(stray)

        log = new_run_log()
        delete_points_of_gone_trip("1234", self.dawarich, log)

        self.assertEqual(points_of_tracker(self.dawarich, "trainlog-1234"), [])
        self.assertEqual(points_of_tracker(self.dawarich, "trainlog-99"), other_points)
        self.assertIn(stray, self.dawarich.points)
        self.assertEqual(log.trips_removed, 1)
        self.assertFalse(is_gone_with_points(database.get_trip("1234")))

    def test_only_a_gone_trips_points_can_be_deleted(self):
        sync_trips([example_bus_trip_row()], True, self.dawarich, new_run_log())
        points = list(self.dawarich.points)

        for uid in ("1234", "no-such-trip"):
            delete_points_of_gone_trip(uid, self.dawarich, new_run_log())

        self.assertEqual(self.dawarich.points, points)

    def test_the_trip_page_offers_deleting_only_for_a_gone_trip_with_points(self):
        sync_trips([example_bus_trip_row()], True, self.dawarich, new_run_log())
        client = create_app(helpers.latest_settings).test_client()
        with unittest.mock.patch("trackfixer.runner.start_run_in_background", return_value=True) as start_run:
            self.assertNotIn(b"Delete its points", client.get("/trips/1234").data)
            self.assertEqual(client.post("/trips/1234/delete-points").status_code, 404)

            sync_trips([], True, self.dawarich, new_run_log())
            self.assertIn(b"Delete its points", client.get("/trips/1234").data)
            self.assertEqual(client.post("/trips/1234/delete-points").status_code, 302)
            start_run.assert_called_once_with(helpers.latest_settings, runner.DELETE_TRIP_POINTS, trip_uid="1234")

            # As earlier versions left a removed trip: without points, so nothing to offer.
            database.record_trip_points_removed("1234")
            self.assertNotIn(b"Delete its points", client.get("/trips/1234").data)
            self.assertEqual(client.post("/trips/1234/delete-points").status_code, 404)

    def test_nothing_is_deleted_while_a_run_is_going(self):
        self.send_two_trips_then_drop_one()
        client = create_app(helpers.latest_settings).test_client()
        with unittest.mock.patch("trackfixer.runner.is_running", return_value=True):
            response = client.post("/trips/1234/delete-points", follow_redirects=True)

        self.assertIn(b"A run is still going", response.data)
        self.assertTrue(is_gone_with_points(database.get_trip("1234")))

    def test_too_many_trips_missing_at_once_marks_none(self):
        sync_trips([example_bus_trip_row()], True, self.dawarich, new_run_log())
        log = new_run_log()
        with unittest.mock.patch("trackfixer.trip_sync.MAX_TRIPS_REMOVED_PER_RUN", 0):
            sync_trips([], True, self.dawarich, log)

        self.assertEqual(database.get_trip("1234")["status"], database.IN_DAWARICH)
        self.assertEqual(len(log.problems), 1)

    def test_trips_missing_from_a_partial_upload_are_kept(self):
        sync_trips([example_bus_trip_row()], True, self.dawarich, new_run_log())
        sync_trips([], False, self.dawarich, new_run_log())
        self.assertEqual(database.get_trip("1234")["status"], database.IN_DAWARICH)

    def test_places_planned_trips_and_broken_trips_are_not_sent(self):
        log = new_run_log()
        sync_trips([
            example_bus_trip_row(uid="1", type="restaurant"),
            example_bus_trip_row(uid="2", utc_start_datetime="2099-01-01 10:00:00", utc_end_datetime="2099-01-01 11:00:00"),
            example_bus_trip_row(uid="3", path=""),
        ], True, self.dawarich, log)

        self.assertEqual(self.dawarich.points, [])
        self.assertEqual(database.get_trip("1")["status"], database.SKIPPED)
        self.assertEqual(database.get_trip("2")["status"], database.PLANNED)
        self.assertEqual(database.get_trip("3")["status"], database.FAILED)
        self.assertEqual(len(log.problems), 1)  # only the broken trip is a problem


class PhonePointCleanupTest(unittest.TestCase):
    def test_deletes_the_phone_points_of_the_bus_ride_and_backs_them_up(self):
        settings = temporary_settings()
        dawarich = FakeDawarich(example_day_points())
        log = new_run_log()
        sync_trips([example_bus_trip_row()], True, dawarich, log)

        # The points waiting at the stop and getting off at the other are kept.
        self.assertEqual(log.phone_points_deleted, 6)
        # The phone was still at the stop at 12:16:41, so the trip starts a second later, and the walk to
        # the stop keeps its last point, unchanged.
        self.assertEqual(points_of_tracker(dawarich, "trainlog-1234")[0]["timestamp"], berlin_timestamp("12:16:42"))
        self.assertIn(berlin_timestamp("12:16:41"),
                      [point["timestamp"] for point in points_of_tracker(dawarich, APP_TRACKER_ID)])
        self.assertIn("departure stop (", database.get_trip("1234")["status_detail"])
        self.assertEqual(database.get_trip("1234")["phone_points_deleted"], 6)
        self.assertEqual(len(list(settings.deleted_points_directory.glob("*.json"))), 1)
        # The old trainlog import of the example day is still there, which is reported.
        self.assertIn("old trainlog imports", log.problems[0][1])

        second_log = new_run_log()
        update_dawarich(dawarich, settings, second_log)
        self.assertEqual(second_log.phone_points_deleted, 0)

    def test_a_trip_that_started_after_your_wait_spares_no_point_at_the_stop(self):
        settings = temporary_settings()
        dawarich = FakeDawarich(example_day_points())
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())
        # A point at the stop that reached Dawarich too late to time the trip, 10 seconds into it.
        self.assertIn("departure stop (", database.get_trip("1234")["status_detail"])
        latitude, longitude = meters_to_latitude_longitude(position_along_bus_route(0.01))
        late = {"id": 900, "timestamp": berlin_timestamp("12:16:52"), "latitude": str(latitude),
                "longitude": str(longitude), "tracker_id": APP_TRACKER_ID, "accuracy": 10}
        set_sent_at(days_ago=3)
        dawarich.points.append(late)

        update_dawarich(dawarich, settings, new_run_log())

        self.assertNotIn(900, [point["id"] for point in dawarich.points])

    def test_above_the_safety_limit_nothing_is_deleted_and_the_trip_waits(self):
        temporary_settings(max_phone_points_deleted_per_run=5)
        dawarich = FakeDawarich(example_day_points())
        log = new_run_log()
        sync_trips([example_bus_trip_row()], True, dawarich, log)

        # Sent over these phone points, Dawarich would never cut the phone's track there.
        self.assertEqual(log.phone_points_deleted, 0)
        self.assertEqual(dawarich.points, example_day_points())
        self.assertEqual(log.trips_sent, 0)
        self.assertTrue(log.has_errors)
        self.assertIn("1 trip(s) they were recorded during weren't sent",
                      " ".join(message for _, message, _ in log.problems))
        # Nothing is kept of it, so the next run plans it just the same.
        self.assertIsNone(database.get_trip("1234"))
        self.assertEqual(database.phone_fixes("1234"), [])

        temporary_settings()
        log = new_run_log()
        sync_trips([example_bus_trip_row()], True, dawarich, log)
        self.assertEqual((log.trips_sent, log.phone_points_deleted), (1, 6))

    def test_a_changed_trip_keeps_its_old_points_while_the_limit_holds_it_back(self):
        settings = temporary_settings()
        dawarich = FakeDawarich(example_day_points())
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())
        sent = points_of_tracker(dawarich, "trainlog-1234")
        stored = dict(database.get_trip("1234"))

        # Now it ran half an hour later: phone points at the canteen would have to go.
        later = example_bus_trip_row(departure_delay="1800", arrival_delay="1800")
        log = new_run_log()
        sync_trips([later], True, dawarich, log,
                   settings=dataclasses.replace(settings, max_phone_points_deleted_per_run=0))

        self.assertEqual(log.trips_sent, 0)
        self.assertEqual(points_of_tracker(dawarich, "trainlog-1234"), sent)
        self.assertEqual(dict(database.get_trip("1234")), stored)

    def test_phone_points_are_deleted_before_the_trip_is_sent(self):
        temporary_settings()
        dawarich = FakeDawarich(example_day_points())
        calls = []
        for name in ("delete_points", "create_points"):
            method = getattr(dawarich, name)
            setattr(dawarich, name, lambda *args, name=name, method=method: (calls.append(name), method(*args)))

        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())

        self.assertEqual(calls, ["delete_points", "create_points"])

    def test_a_trip_dawarich_wont_take_doesnt_keep_the_others_back(self):
        temporary_settings()
        other = example_bus_trip_row(uid="99", utc_start_datetime="2026-11-09 11:16:00",
                                     utc_end_datetime="2026-11-09 11:25:00")
        dawarich = FakeDawarich(example_day_points())
        create_points = dawarich.create_points

        def refuse_one_trip(route, tracker_id, motion_hint=None):
            if tracker_id == "trainlog-1234":
                raise DawarichError("Dawarich answered with HTTP 422", status_code=422)
            create_points(route, tracker_id, motion_hint)

        dawarich.create_points = refuse_one_trip
        log = new_run_log()
        sync_trips([example_bus_trip_row(), other], True, dawarich, log)

        self.assertEqual(log.trips_sent, 1)
        self.assertTrue(points_of_tracker(dawarich, "trainlog-99"))
        self.assertIn("Couldn't send the trip", " ".join(message for _, message, _ in log.problems))
        # What it was timed with is kept, and the next run sends it.
        dawarich.create_points = create_points
        log = new_run_log()
        sync_trips([example_bus_trip_row(), other], True, dawarich, log)
        self.assertEqual(log.trips_sent, 1)
        self.assertEqual(points_of_tracker(dawarich, "trainlog-1234")[0]["timestamp"], berlin_timestamp("12:16:42"))

    def test_the_run_stops_at_once_if_dawarich_cant_be_reached(self):
        temporary_settings()
        other = example_bus_trip_row(uid="99", utc_start_datetime="2026-11-09 11:16:00",
                                     utc_end_datetime="2026-11-09 11:25:00")
        dawarich = FakeDawarich(example_day_points())
        dawarich.create_points = unittest.mock.Mock(side_effect=DawarichError("Could not reach Dawarich"))

        with self.assertRaises(DawarichError):
            sync_trips([example_bus_trip_row(), other], True, dawarich, new_run_log())

        self.assertEqual(dawarich.create_points.call_count, 1)

    def test_a_trip_sent_again_for_its_track_counts_as_sent(self):
        temporary_settings()
        dawarich = FakeDawarich(example_day_points())
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())
        for point in dawarich.points:
            point["track_id"] = None if point["tracker_id"] == "trainlog-1234" else 1
        set_sent_at(days_ago=2)

        log = new_run_log()
        sync_trips([example_bus_trip_row()], True, dawarich, log)

        self.assertEqual(log.trips_sent, 1)

    def test_a_track_repair_dawarich_wont_take_doesnt_stop_the_run(self):
        settings = temporary_settings()
        dawarich = FakeDawarich(example_day_points())
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())
        for point in dawarich.points:
            point["track_id"] = None if point["tracker_id"] == "trainlog-1234" else 1
        set_sent_at(days_ago=2)
        create_points = dawarich.create_points

        def refuse_one_trip(route, tracker_id, motion_hint=None):
            if tracker_id == "trainlog-1234":
                raise DawarichError("Dawarich answered with HTTP 422", status_code=422)
            create_points(route, tracker_id, motion_hint)

        dawarich.create_points = refuse_one_trip
        other = example_bus_trip_row(uid="99", utc_start_datetime="2026-11-09 11:16:00",
                                     utc_end_datetime="2026-11-09 11:25:00")
        log = new_run_log()
        sync_trips([example_bus_trip_row(), other], True, dawarich, log, settings=settings)

        self.assertEqual(log.trips_sent, 1)
        self.assertIn("Couldn't send the trip 2026-11-10", " ".join(message for _, message, _ in log.problems))

    def test_above_the_limit_a_trip_that_is_still_sent_keeps_its_phone_point(self):
        # One ride with only a point at the departure stop (nothing to delete), another with points to delete.
        temporary_settings(max_phone_points_deleted_per_run=0)
        other = example_bus_trip_row(uid="99", utc_start_datetime="2026-11-10 11:46:00",
                                     utc_end_datetime="2026-11-10 11:55:00")
        points = app_points_on_the_bus([("12:16:30", 0.01), ("12:50:00", 0.5)])
        dawarich = FakeDawarich(points)
        log = new_run_log()
        sync_trips([example_bus_trip_row(), other], True, dawarich, log)
        self.assertEqual(log.trips_sent, 1)
        self.assertEqual(len(database.phone_fixes("1234")), 1)

        log = new_run_log()
        sync_trips([example_bus_trip_row(), other], True, dawarich, log)
        self.assertEqual(log.trips_sent, 0)

    def test_a_stored_trip_that_cant_be_converted_doesnt_stop_the_run(self):
        temporary_settings()
        dawarich = FakeDawarich(example_day_points())
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())
        broken = dict(example_bus_trip_row(), path="")
        with database.connect() as connection:
            connection.execute("UPDATE trips SET csv_row = ?", (json.dumps(broken),))

        other = example_bus_trip_row(uid="99", utc_start_datetime="2026-11-09 11:16:00",
                                     utc_end_datetime="2026-11-09 11:25:00")
        log = new_run_log()
        sync_trips([other], False, dawarich, log)

        self.assertEqual(log.trips_sent, 1)
        self.assertIn("Couldn't check the trip", " ".join(message for _, message, _ in log.problems))

    def test_the_old_imports_warning_names_a_trip(self):
        temporary_settings()
        log = new_run_log()
        sync_trips([example_bus_trip_row()], True, FakeDawarich(example_day_points()), log)

        self.assertIn("e.g. the trip 2026-11-10 12:16 Elm Street",
                      " ".join(message for _, message, _ in log.problems))

    def test_a_point_at_the_stop_too_late_to_start_after_is_deleted_before_sending(self):
        # 1.8 km in one minute, by trainlog: the ride can't start at :58 (see phone_anchors.can_start_after).
        temporary_settings()
        dawarich = FakeDawarich(app_points_on_the_bus([("12:16:58", 0.01)]))
        sync_trips([example_bus_trip_row(utc_end_datetime="2026-11-10 11:17:00")], True, dawarich, new_run_log())

        self.assertEqual(points_of_tracker(dawarich, APP_TRACKER_ID), [])

    def test_a_point_without_accuracy_at_the_stop_is_deleted_before_sending(self):
        # It can't move the trip's start (the Shortcut's position may be old), so it has to go.
        temporary_settings()
        points = app_points_on_the_bus([("12:16:30", 0.01)])
        points[0]["accuracy"] = None
        dawarich = FakeDawarich(points)
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())

        self.assertEqual(points_of_tracker(dawarich, APP_TRACKER_ID), [])
        self.assertEqual(points_of_tracker(dawarich, "trainlog-1234")[0]["timestamp"], berlin_timestamp("12:16:00"))

    def test_a_kept_point_at_the_stop_doesnt_send_a_trip_again_if_the_phone_track_was_cut(self):
        settings = temporary_settings()
        dawarich = sent_with_a_point_kept_at_the_stop(example_bus_trip_row(), track_ids=(7, 7, 8))
        sent = points_of_tracker(dawarich, "trainlog-1234")

        log = new_run_log()
        update_dawarich(dawarich, settings, log)

        self.assertEqual(points_of_tracker(dawarich, "trainlog-1234"), sent)
        self.assertEqual(len(points_of_tracker(dawarich, APP_TRACKER_ID)), 3)
        self.assertEqual(database.phone_fixes("1234"), [])

    def test_sends_a_trip_again_once_if_a_kept_point_left_the_phone_track_whole(self):
        settings = temporary_settings()
        dawarich = sent_with_a_point_kept_at_the_stop(example_bus_trip_row(), track_ids=(7, 7, 7))
        database.record_trip_resent_for_track("1234")  # which mustn't keep it from being sent again

        log = new_run_log()
        update_dawarich(dawarich, settings, log)

        # The trip starts after the point now, which stays.
        self.assertEqual(log.trips_sent, 1)
        self.assertEqual(points_of_tracker(dawarich, "trainlog-1234")[0]["timestamp"], berlin_timestamp("12:16:31"))
        self.assertEqual(len(points_of_tracker(dawarich, APP_TRACKER_ID)), 3)
        messages = [event["message"] for event in database.run_events(log.run_id)]
        self.assertTrue(any("straight across" in message and "Elm Street" in message
                            and "corrected on this trip in Dawarich is lost" in message for message in messages))

        give_trip_points_a_track(dawarich)
        cut_the_phone_track(dawarich)
        set_sent_at(days_ago=3)
        log = new_run_log()
        update_dawarich(dawarich, settings, log)
        self.assertEqual((log.trips_sent, log.phone_points_deleted), (0, 0))

    def test_no_trip_is_sent_again_if_dawarich_doesnt_say_which_track_points_are_in(self):
        settings = temporary_settings()
        dawarich = sent_with_a_point_kept_at_the_stop(example_bus_trip_row(), track_ids=(None, None, None))

        log = new_run_log()
        update_dawarich(dawarich, settings, log)

        self.assertEqual((log.trips_sent, log.phone_points_deleted), (0, 0))

    def test_a_kept_point_without_accuracy_is_deleted_when_the_trip_is_sent_again(self):
        settings = temporary_settings()
        dawarich = sent_with_a_point_kept_at_the_stop(example_bus_trip_row(), track_ids=(7, 7, 7))
        dawarich.points[-2]["accuracy"] = None

        log = new_run_log()
        update_dawarich(dawarich, settings, log)

        self.assertEqual((log.trips_sent, log.phone_points_deleted), (1, 1))
        self.assertEqual(points_of_tracker(dawarich, "trainlog-1234")[0]["timestamp"], berlin_timestamp("12:16:00"))
        give_trip_points_a_track(dawarich)
        cut_the_phone_track(dawarich)
        set_sent_at(days_ago=3)
        log = new_run_log()
        update_dawarich(dawarich, settings, log)
        self.assertEqual((log.trips_sent, log.phone_points_deleted), (0, 0))

    def test_above_the_limit_the_trip_waits_and_is_sent_again_later(self):
        temporary_settings()
        row = example_bus_trip_row(utc_end_datetime="2026-11-10 11:17:00")
        dawarich = sent_with_a_point_kept_at_the_stop(row, track_ids=(7, 7, 7), time="12:16:58")
        settings = dataclasses.replace(helpers.latest_settings, max_phone_points_deleted_per_run=0)

        log = new_run_log()
        update_dawarich(dawarich, settings, log)
        self.assertEqual((log.trips_sent, log.phone_points_deleted), (0, 0))

        log = new_run_log()
        update_dawarich(dawarich, helpers.latest_settings, log)
        self.assertEqual((log.trips_sent, log.phone_points_deleted), (1, 1))

    def test_deletes_the_kept_point_if_the_ride_cant_start_after_it(self):
        # 1.8 km in one minute, by trainlog: the ride can't start at :58.
        settings = temporary_settings()
        row = example_bus_trip_row(utc_end_datetime="2026-11-10 11:17:00")
        dawarich = sent_with_a_point_kept_at_the_stop(row, track_ids=(7, 7, 7), time="12:16:58")

        log = new_run_log()
        update_dawarich(dawarich, settings, log)

        self.assertEqual((log.trips_sent, log.phone_points_deleted), (1, 1))
        self.assertEqual(points_of_tracker(dawarich, "trainlog-1234")[0]["timestamp"], berlin_timestamp("12:16:00"))

    def test_sends_a_trip_dawarich_made_no_track_from_again_once_then_warns(self):
        settings = temporary_settings()
        dawarich = FakeDawarich(example_day_points())
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())
        update_dawarich(dawarich, settings, new_run_log())
        for point in dawarich.points:
            point["track_id"] = None if point["tracker_id"] == "trainlog-1234" else 1

        def trip_point_ids():
            return [point["id"] for point in points_of_tracker(dawarich, "trainlog-1234")]

        def track_warnings(log):
            return [message for _, message, _ in log.problems if "no track" in message]

        def an_hour_passes():
            set_sent_at(days_ago=2 / 24)

        # Right after sending, Dawarich is still building tracks.
        ids_as_sent = trip_point_ids()
        just_sent_log = new_run_log()
        update_dawarich(dawarich, settings, just_sent_log)
        self.assertEqual(trip_point_ids(), ids_as_sent)
        self.assertEqual(track_warnings(just_sent_log), [])

        # Later, the trip still has no track: its points are sent again.
        an_hour_passes()
        resending_log = new_run_log()
        update_dawarich(dawarich, settings, resending_log)
        self.assertNotEqual(trip_point_ids(), ids_as_sent)
        self.assertEqual(len(trip_point_ids()), len(ids_as_sent))
        self.assertIsNotNone(database.get_trip("1234")["resent_for_track_at"])
        self.assertEqual(track_warnings(resending_log), [])

        # Still no track after that: only a warning, no endless resending.
        an_hour_passes()
        resent_ids = trip_point_ids()
        warning_log = new_run_log()
        update_dawarich(dawarich, settings, warning_log)
        self.assertEqual(trip_point_ids(), resent_ids)
        self.assertEqual(len(track_warnings(warning_log)), 1)
        self.assertIn("Sending its points again didn't help", track_warnings(warning_log)[0])


def sent_with_a_point_kept_at_the_stop(row, track_ids, time="12:16:30"):
    """As an earlier version left a trip: a phone point at the stop inside its first minute. With one phone
    point before and after the trip, and the tracks Dawarich made of the three."""
    dawarich = FakeDawarich()
    sync_trips([row], True, dawarich, new_run_log())
    set_sent_at(days_ago=3)
    give_trip_points_a_track(dawarich)
    points = app_points_on_the_bus([("12:10:00", 0), (time, 0.01), ("12:30:00", 1)])
    for point, track_id in zip(points, track_ids):
        if track_id is not None:
            point["track_id"] = track_id
    dawarich.points += points
    return dawarich


def give_trip_points_a_track(dawarich):
    """As Dawarich does once it has built the trip's track; without one the app sends the trip again."""
    for point in points_of_tracker(dawarich, "trainlog-1234"):
        point["track_id"] = 100


class DeletedPointsTest(unittest.TestCase):
    def setUp(self):
        self.settings = temporary_settings()
        self.dawarich = FakeDawarich(example_day_points())

    def send_the_bus_trip(self):
        log = new_run_log()
        sync_trips([example_bus_trip_row()], True, self.dawarich, log)
        return log

    def test_each_deleted_point_is_recorded_for_its_trip(self):
        log = self.send_the_bus_trip()

        recorded = database.deleted_points("1234")
        self.assertEqual(len(recorded), log.phone_points_deleted)
        self.assertEqual({point["tracker_id"] for point in recorded}, {APP_TRACKER_ID})
        deleted = next(point for point in example_day_points() if point["timestamp"] == recorded[0]["timestamp"])
        self.assertEqual((recorded[0]["latitude"], recorded[0]["longitude"], recorded[0]["accuracy"]),
                         (float(deleted["latitude"]), float(deleted["longitude"]), deleted.get("accuracy")))

        database.record_deleted_points([("1234", deleted, database.now_iso())])
        self.assertEqual(database.deleted_points("1234"), recorded)

    def test_what_was_deleted_before_a_failed_batch_is_recorded(self):
        delete_points, batches = self.dawarich.delete_points, []

        def fail_on_the_second_batch(point_ids):
            batches.append(point_ids)
            if len(batches) == 2:
                raise RuntimeError("Dawarich is down")
            delete_points(point_ids)

        self.dawarich.delete_points = fail_on_the_second_batch
        with unittest.mock.patch("trackfixer.phone_point_cleanup.POINTS_PER_DELETE_REQUEST", 4):
            with self.assertRaises(RuntimeError):
                self.send_the_bus_trip()

        self.assertEqual(len(database.deleted_points("1234")), 4)

    def forget_what_was_recorded(self):
        with database.connect() as connection:
            connection.execute("DELETE FROM deleted_points")

    def test_earlier_deletions_are_recorded_from_the_run_backups_once(self):
        self.send_the_bus_trip()
        recorded = database.deleted_points("1234")
        # A backup of the Shortcut tracker id repair holds points that were changed, not deleted.
        repair = self.settings.deleted_points_directory / "shortcut-points-without-tracker-id_2026-11.json"
        repair.write_text(json.dumps([dict(example_day_points()[20], timestamp=recorded[0]["timestamp"] + 1)]))
        (self.settings.deleted_points_directory / "2026-11-10_12-30-00_run-9.json").write_text("half a fi")
        (self.settings.deleted_points_directory / "2026-11-10_12-40-00_run-10.json").write_text('[{"id": 1}, 2]')
        odd = [dict(example_day_points()[20], timestamp=None), dict(example_day_points()[20], latitude="north")]
        (self.settings.deleted_points_directory / "2026-11-10_12-50-00_run-11.json").write_text(json.dumps(odd))
        self.forget_what_was_recorded()
        fixes, sent = database.phone_fixes("1234"), list(self.dawarich.points)
        count = database.get_trip("1234")["phone_points_deleted"]

        record_deleted_points_from_backups(self.settings)

        imported = database.deleted_points("1234")
        self.assertEqual([(point["timestamp"], point["latitude"]) for point in imported],
                         [(point["timestamp"], point["latitude"]) for point in recorded])
        self.assertEqual(database.get_trip("1234")["phone_points_deleted"], count)
        self.assertEqual(database.phone_fixes("1234"), fixes)
        log = self.send_the_bus_trip()
        self.assertEqual((log.trips_sent, log.phone_points_deleted), (0, 0))
        self.assertEqual(self.dawarich.points, sent)

        self.forget_what_was_recorded()
        record_deleted_points_from_backups(self.settings)
        self.assertEqual(database.deleted_points("1234"), [])

    def test_a_failing_import_doesnt_stop_the_app_and_is_tried_again(self):
        self.send_the_bus_trip()
        recorded = database.deleted_points("1234")
        self.forget_what_was_recorded()
        with unittest.mock.patch("trackfixer.backed_up_phone_fixes.trips_of_deleted_points",
                                 side_effect=RuntimeError("something odd")):
            with self.assertLogs("trackfixer", "ERROR"):
                record_deleted_points_from_backups(self.settings)

        record_deleted_points_from_backups(self.settings)
        self.assertEqual(len(database.deleted_points("1234")), len(recorded))

    def test_points_at_the_stop_in_the_departure_minute_arent_taken_as_deleted(self):
        # An earlier version moved them, keeping the original in the run's backup.
        self.send_the_bus_trip()
        self.forget_what_was_recorded()
        moved = app_points_on_the_bus([("12:16:50", 0.01)])
        self.settings.deleted_points_directory.mkdir(parents=True, exist_ok=True)
        (self.settings.deleted_points_directory / "2026-11-10_13-00-00_run-7.json").write_text(json.dumps(moved))
        for backup_file in self.settings.deleted_points_directory.glob("*_run-1.json"):
            backup_file.unlink()

        record_deleted_points_from_backups(self.settings)

        self.assertEqual(database.deleted_points("1234"), [])


def cut_the_phone_track(dawarich):
    """As Dawarich does once it builds the trip's track with no phone point during it."""
    for point in points_of_tracker(dawarich, APP_TRACKER_ID):
        if point["timestamp"] > berlin_timestamp("12:20:00"):
            point["track_id"] = 8


def set_sent_at(days_ago):
    """Relative to now: only trips sent (or taken) in the last RECHECK_DAYS are checked."""
    sent_at = datetime.now(timezone.utc) - timedelta(days=days_ago)
    with database.connect() as connection:
        connection.execute("UPDATE trips SET sent_at = ?", (sent_at.isoformat(timespec="seconds"),))


def berlin_timestamp(time_text):
    hours, minutes, seconds = (int(part) for part in time_text.split(":"))
    return int(datetime(2026, 11, 10, hours, minutes, seconds, tzinfo=BERLIN).timestamp())


def app_points_on_the_bus(progress_by_time, first_id=1000):
    """Accurate app points on the bus ride of the example day, at a share (0 to 1) of the route at each time."""
    points = []
    for index, (time_text, progress) in enumerate(progress_by_time):
        latitude, longitude = meters_to_latitude_longitude(position_along_bus_route(progress))
        points.append({"id": first_id + index, "timestamp": berlin_timestamp(time_text), "latitude": str(latitude),
                       "longitude": str(longitude), "tracker_id": APP_TRACKER_ID, "accuracy": 8})
    return points


# The bus stood still a quarter of the way for five minutes (12:17:30 to 12:22:30), then hurried on.
BUS_STOOD_STILL = [("12:17:00", 0.15), ("12:17:30", 0.25), ("12:18:30", 0.25), ("12:19:30", 0.25),
                   ("12:20:30", 0.25), ("12:21:30", 0.25), ("12:22:30", 0.25), ("12:23:30", 0.6), ("12:24:30", 0.95)]
# A steady ride: where the evenly spread time has the bus anyway.
BUS_WENT_STEADILY = [("12:17:00", 0.11), ("12:19:00", 0.33), ("12:21:00", 0.56), ("12:23:00", 0.78)]


def time_at_progress(points, progress):
    """When the trip's points have the bus at a share of the route: time spread by distance between them."""
    positions = [[float(point["longitude"]), float(point["latitude"])] for point in points]
    lengths = [distance_meters(a, b) for a, b in zip(positions, positions[1:])]
    remaining = progress * sum(lengths)
    for (point, next_point), length in zip(zip(points, points[1:]), lengths):
        if remaining <= length:
            return point["timestamp"] + remaining / length * (next_point["timestamp"] - point["timestamp"])
        remaining -= length
    return points[-1]["timestamp"]


class PhoneAnchorSyncTest(unittest.TestCase):
    """trainlog trips timed with the accurate phone points recorded during them."""

    def setUp(self):
        self.settings = temporary_settings()

    def trip_points(self, dawarich):
        return points_of_tracker(dawarich, "trainlog-1234")

    def assert_bus_stood_still(self, dawarich):
        points = self.trip_points(dawarich)
        # Evenly spread, the bus would be 60 % along at 12:21:24; it was there at 12:23:30.
        self.assertLess(abs(time_at_progress(points, 0.6) - berlin_timestamp("12:23:30")), 30)
        self.assertLess(abs(time_at_progress(points, 0.25) - berlin_timestamp("12:20:00")), 3 * 60)

    def test_a_bus_that_stood_still_is_timed_by_the_phone(self):
        dawarich = FakeDawarich(app_points_on_the_bus(BUS_STOOD_STILL))
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())

        self.assert_bus_stood_still(dawarich)
        self.assertIn("Timed with", database.get_trip("1234")["status_detail"])
        self.assertEqual(len(database.phone_fixes("1234")), len(BUS_STOOD_STILL))

    def test_the_timing_survives_deleting_the_phone_points(self):
        dawarich = FakeDawarich(app_points_on_the_bus(BUS_STOOD_STILL))
        first_log = new_run_log()
        sync_trips([example_bus_trip_row()], True, dawarich, first_log)
        self.assertEqual(first_log.phone_points_deleted, len(BUS_STOOD_STILL))

        log = new_run_log()
        sync_trips([example_bus_trip_row(type="tram")], True, dawarich, log)
        self.assertEqual(log.trips_sent, 1)
        self.assert_bus_stood_still(dawarich)

    def test_a_steady_ride_converts_as_without_phone_points(self):
        dawarich = FakeDawarich(app_points_on_the_bus(BUS_WENT_STEADILY))
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())

        expected_route, _ = convert_trip(example_bus_trip_row())
        self.assertEqual([point["timestamp"] for point in self.trip_points(dawarich)],
                         [point["timestamp"] for point in expected_route])
        self.assertIsNone(database.get_trip("1234")["sent_anchors"])

    def test_only_a_trips_own_phone_fixes_change_its_fingerprint(self):
        fingerprint = trip_fingerprint(example_bus_trip_row())
        fix = {"timestamp": berlin_timestamp("12:20:00"), "latitude": 50.0, "longitude": 10.0, "accuracy": 8}
        database.add_phone_fixes("another-trip", [fix])
        self.assertEqual(trip_fingerprint(example_bus_trip_row()), fingerprint)
        database.add_phone_fixes("1234", [fix])
        self.assertNotEqual(trip_fingerprint(example_bus_trip_row()), fingerprint)

    def test_phone_points_that_reach_dawarich_late_time_the_trip_again(self):
        dawarich = FakeDawarich()
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())
        dawarich.points += app_points_on_the_bus(BUS_STOOD_STILL)

        log = new_run_log()
        update_dawarich(dawarich, self.settings, log)

        self.assertEqual(log.trips_sent, 1)
        self.assert_bus_stood_still(dawarich)
        self.assertTrue(any("reached Dawarich late" in event["message"] for event in database.run_events(log.run_id)))
        self.assertEqual(log.phone_points_deleted, len(BUS_STOOD_STILL))

        later_log = new_run_log()
        sync_trips([example_bus_trip_row()], True, dawarich, later_log)
        self.assertEqual(later_log.trips_sent, 0)

    def test_late_phone_points_that_change_nothing_dont_send_the_trip_again(self):
        dawarich = FakeDawarich()
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())
        point_ids = [point["id"] for point in self.trip_points(dawarich)]
        dawarich.points += app_points_on_the_bus(BUS_WENT_STEADILY)

        update_dawarich(dawarich, self.settings, new_run_log())
        log = new_run_log()
        sync_trips([example_bus_trip_row()], True, dawarich, log)

        self.assertEqual([point["id"] for point in self.trip_points(dawarich)], point_ids)
        self.assertEqual(log.trips_sent, 0)

    def test_phone_points_reaching_dawarich_days_later_dont_change_the_trip(self):
        # It would lose a transport mode corrected in Dawarich meanwhile.
        dawarich = FakeDawarich()
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())
        with database.connect() as connection:
            connection.execute("UPDATE trips SET sent_at = '2026-11-10T12:00:00+00:00'")
        point_ids = [point["id"] for point in self.trip_points(dawarich)]
        dawarich.points += app_points_on_the_bus(BUS_STOOD_STILL)

        with unittest.mock.patch("trackfixer.phone_point_cleanup.datetime") as fake_datetime:
            fake_datetime.now.return_value = datetime(2026, 11, 14, 12, 0, tzinfo=BERLIN)
            fake_datetime.fromisoformat = datetime.fromisoformat
            update_dawarich(dawarich, self.settings, new_run_log())

        self.assertEqual([point["id"] for point in self.trip_points(dawarich)], point_ids)
        self.assertEqual(database.phone_fixes("1234"), [])

    def test_a_phone_point_ignored_on_the_trip_page_no_longer_times_the_trip(self):
        # Like the U9 on 2026-11-17: underground, the phone had the train still near the start.
        wrong_point = app_points_on_the_bus([("12:22:00", 0.05)])
        dawarich = FakeDawarich(wrong_point)
        sync_trips([example_bus_trip_row()], True, dawarich, new_run_log())
        self.assertIsNotNone(database.get_trip("1234")["sent_anchors"])

        database.set_phone_fix_ignored("1234", wrong_point[0]["timestamp"], True)
        log = new_run_log()
        sync_stored_trip("1234", dawarich, log)

        expected_route, _ = convert_trip(example_bus_trip_row())
        self.assertEqual([point["timestamp"] for point in self.trip_points(dawarich)],
                         [point["timestamp"] for point in expected_route])
        self.assertIsNone(database.get_trip("1234")["sent_anchors"])
        self.assertTrue(any("chosen on the trip page" in event["message"]
                            for event in database.run_events(log.run_id)))

        # The next export doesn't change it back.
        later_log = new_run_log()
        sync_trips([example_bus_trip_row()], True, dawarich, later_log)
        self.assertEqual(later_log.trips_sent, 0)

    def test_a_trip_faster_than_its_type_can_go_is_reported(self):
        # 1.8 km on foot in 4 minutes: trainlog's time must be wrong.
        log = new_run_log()
        sync_trips([example_bus_trip_row(type="walk", utc_end_datetime="2026-11-10 11:20:00")], True,
                   FakeDawarich(), log)

        self.assertEqual(len(log.problems), 1)
        level, message, trip_uid = log.problems[0]
        self.assertEqual((level, trip_uid), ("warning", "1234"))
        self.assertIn("faster than a walk can (15 km/h)", message)
        self.assertIn("a time in trainlog is probably wrong", message)

    def test_a_trip_at_plausible_speeds_is_not_reported(self):
        log = new_run_log()
        sync_trips([example_bus_trip_row()], True, FakeDawarich(app_points_on_the_bus(BUS_STOOD_STILL)), log)
        self.assertEqual(log.problems, [])

    def test_the_problem_email_links_the_trip_page(self):
        settings = temporary_settings(app_url="http://homelab:8000")
        with unittest.mock.patch("trackfixer.notifications.send_email") as send_email:
            send_problem_email(settings, 7, [("warning", "Something about a trip", "1234"),
                                             ("warning", "Something else", None)])
        text = send_email.call_args[0][2]
        self.assertIn("- WARNING: Something about a trip\n  http://homelab:8000/trips/1234\n", text)
        self.assertIn("- WARNING: Something else\n\nDetails: http://homelab:8000/runs/7", text)


if __name__ == "__main__":
    unittest.main()
