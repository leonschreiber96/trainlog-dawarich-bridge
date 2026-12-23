"""The page of a trip: what happened to the phone points around it."""

import json
import unittest
import unittest.mock

from trackfixer import database, runner
from trackfixer.dawarich import DawarichError
from trackfixer.phone_anchors import NOT_A_FIX, USED, explain_phone_fixes
from trackfixer.trip_page import trip_points
from trackfixer.web import create_app

from .helpers import (FakeDawarich, example_bus_trip_row, example_day_points, sync_drawn_trips, sync_trips,
                      temporary_settings)
from .test_drawn_trips import save_walk
from .test_trip_sync import app_points_on_the_bus, berlin_timestamp, new_run_log


class TripPageTest(unittest.TestCase):
    def setUp(self):
        self.settings = temporary_settings()
        self.client = create_app(self.settings).test_client()
        self.dawarich = FakeDawarich(example_day_points())
        start_run = unittest.mock.patch("trackfixer.web.runner.start_run_in_background", return_value=True)
        self.start_run = start_run.start()
        self.addCleanup(start_run.stop)

    def send_the_bus_trip(self, dawarich=None):
        log = new_run_log()
        sync_trips([example_bus_trip_row()], True, dawarich or self.dawarich, log)
        return log

    def page(self, uid="1234"):
        response = self.client.get(f"/trips/{uid}")
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_lists_the_deleted_points_with_time_accuracy_and_role(self):
        log = self.send_the_bus_trip()
        page = self.page()

        self.assertIn(f"{log.phone_points_deleted} phone points deleted", page)
        _, _, points, summary = trip_points(database.get_trip("1234"), example_bus_trip_row())
        self.assertEqual(summary["deleted"], log.phone_points_deleted)
        for point in database.deleted_points("1234"):
            entry = next(entry for entry in points if entry["timestamp"] == point["timestamp"])
            self.assertEqual((entry["accuracy"], entry["deleted"]), (point["accuracy"], True))
            self.assertIn(f'data-time="{point["timestamp"]}"', page)

    def test_a_trip_sent_by_an_earlier_version_is_shown_as_it_was_sent(self):
        # Sent from the first second of its minute, without the point at the stop, which is kept as a
        # fix but has no record of being deleted.
        row = example_bus_trip_row()
        database.save_trip(row, "fingerprint", database.IN_DAWARICH)
        database.record_trip_sent("1234", "fingerprint", berlin_timestamp("12:16:00"), berlin_timestamp("12:24:00"),
                                  6, [])
        [at_the_stop] = app_points_on_the_bus([("12:16:30", 0.0)])
        database.add_phone_fixes("1234", [at_the_stop])

        _, _, [point], summary = trip_points(database.get_trip("1234"), row)

        self.assertEqual(point["role"], "at the departure stop; not used when this trip was sent")
        self.assertEqual((point["deleted"], summary["deleted"], summary["timing"]), (False, 0, 0))
        page = self.page()
        self.assertIn(">unknown</span>", page)  # until Dawarich is asked
        self.assertNotIn("in Dawarich</td>", page)

    def test_an_earlier_point_at_the_stop_is_just_waiting(self):
        points = app_points_on_the_bus([("12:16:20", 0.0), ("12:16:40", 0.0)])
        self.send_the_bus_trip(FakeDawarich(points))

        _, _, entries, _ = trip_points(database.get_trip("1234"), example_bus_trip_row())

        self.assertEqual([entry["role"] for entry in entries],
                         ["waiting at the departure stop, before the trip starts",
                          "times the trip: it starts right after"])

    def test_a_drawn_trip_has_the_page_too(self):
        save_walk()
        sync_drawn_trips(self.dawarich, new_run_log())
        page = self.page("drawn-1")

        self.assertIn("7 phone points deleted", page)
        self.assertIn('href="/drawn-trips/1"', page)
        self.assertNotIn("Delete its points", page)

    def test_a_trip_without_deleted_points(self):
        self.send_the_bus_trip(FakeDawarich())
        self.assertIn("No deleted phone points are recorded for this trip.", self.page())

    def test_points_without_accuracy_say_why_they_arent_used(self):
        points = app_points_on_the_bus([("12:20:00", 0.4)])
        points[0]["accuracy"] = None
        self.send_the_bus_trip(FakeDawarich(points))

        page = self.page()
        self.assertIn(">unknown</span>", page)
        self.assertIn("no accuracy (not from the Dawarich app)", page)

    def test_hundreds_of_deleted_points(self):
        self.send_the_bus_trip(FakeDawarich())
        start = berlin_timestamp("12:17:00")
        database.record_deleted_points([("1234", {"timestamp": start + second, "latitude": 50.0, "longitude": 10.0,
                                                  "accuracy": 5}, database.now_iso()) for second in range(400)])
        self.assertIn("400 phone points deleted", self.page())

    def test_shows_the_transport_mode_and_whose_choice_it_is(self):
        self.send_the_bus_trip()
        self.assertIn("<strong>bus</strong>, from its type in trainlog", self.page())

        database.record_trip_mode_chosen("1234", "train")
        self.assertIn("<strong>train</strong>, chosen by you in Dawarich", self.page())

    def test_a_trip_that_cant_be_converted_still_lists_its_points(self):
        self.send_the_bus_trip()
        broken = dict(example_bus_trip_row(), path="")
        database.save_trip(broken, "fingerprint", database.FAILED, "Missing path")

        page = self.page()
        self.assertIn("converted: Missing path", page)
        self.assertIn("phone points deleted", page)

    def test_a_point_of_a_drawn_trip_can_be_left_out_and_used_again(self):
        save_walk()
        sync_drawn_trips(self.dawarich, new_run_log())
        timestamp = database.phone_fixes("drawn-1")[0]["timestamp"]

        def ignored():
            return json.loads(database.get_drawn_trip(1)["csv_row"]).get("ignored_phone_fixes")

        response = self.client.post(f"/trips/drawn-1/phone-points/{timestamp}", data={"ignored": "yes"})
        self.assertEqual((response.status_code, ignored()), (302, [timestamp]))
        self.start_run.assert_called_once_with(self.settings, runner.DRAWN_TRIP)
        self.assertIn("left out by you", self.page("drawn-1"))

        self.client.post(f"/trips/drawn-1/phone-points/{timestamp}", data={"ignored": "no"})
        self.assertIsNone(ignored())
        self.assertEqual(self.client.post("/trips/drawn-1/phone-points/1", data={"ignored": "yes"}).status_code, 404)

    def test_nothing_can_be_chosen_on_a_gone_trip(self):
        self.send_the_bus_trip()
        timestamp = database.phone_fixes("1234")[0]["timestamp"]
        sync_trips([], True, self.dawarich, new_run_log())

        self.assertNotIn("Leave out</button>", self.page())
        self.assertEqual(self.client.post(f"/trips/1234/phone-points/{timestamp}", data={"ignored": "yes"}).status_code,
                         404)

    def test_the_map_is_told_if_dawarich_cant_be_reached(self):
        with unittest.mock.patch("trackfixer.web.DawarichClient") as client:
            client.return_value.get_points.side_effect = DawarichError("Could not reach Dawarich")
            response = self.client.get("/dawarich-points?start=0&end=60")

        self.assertEqual((response.status_code, response.get_json()["error"]), (502, "Could not reach Dawarich"))


class ExplainFurtherPointsTest(unittest.TestCase):
    def test_they_take_no_part_in_the_timing(self):
        row = example_bus_trip_row()
        further = app_points_on_the_bus([("12:17:30", 0.9)])

        timing = explain_phone_fixes(row, [], others=further)

        [point] = timing["fixes"]
        self.assertEqual(point["status"], NOT_A_FIX)
        self.assertEqual(point["timed_time"], point["trainlog_time"])

    def test_times_are_those_of_the_trip_as_sent(self):
        row = example_bus_trip_row()
        fixes = app_points_on_the_bus([("12:20:00", 0.9)])

        as_assessed = explain_phone_fixes(row, fixes)["fixes"][0]
        as_sent_without_it = explain_phone_fixes(row, fixes, sent_anchors=[])["fixes"][0]

        self.assertEqual(as_assessed["status"], USED)
        self.assertAlmostEqual(as_assessed["timed_time"], as_assessed["timestamp"], delta=1)
        self.assertEqual(as_sent_without_it["timed_time"], as_sent_without_it["trainlog_time"])
        self.assertGreater(abs(as_sent_without_it["timed_time"] - as_sent_without_it["timestamp"]), 60)
