"""What the list pages of the web UI show."""

import unittest

from trackfixer import database
from trackfixer.web import create_app, run_changes

from .helpers import FakeDawarich, example_bus_trip_row, example_day_points, sync_trips, temporary_settings
from .test_trip_sync import new_run_log


class ListPagesTest(unittest.TestCase):
    def setUp(self):
        self.settings = temporary_settings()
        self.client = create_app(self.settings).test_client()
        self.log = new_run_log()
        sync_trips([example_bus_trip_row()], True, FakeDawarich(example_day_points()), self.log)

    def page(self, path):
        return self.client.get(path).get_data(as_text=True)

    def test_the_trip_list_counts_the_recorded_deleted_points(self):
        self.assertIn(f'<td class="number">{self.log.phone_points_deleted}</td>', self.page("/trips"))

    def test_a_trip_gone_from_trainlog_with_points_says_so(self):
        sync_trips([], True, FakeDawarich(), new_run_log())
        self.assertIn('class="badge removed"', self.page("/trips"))
        self.assertIn(">gone from trainlog</span>", self.page("/trips"))
        database.record_trip_points_removed("1234")
        self.assertIn(">deleted</span>", self.page("/trips"))

    def test_the_run_page_links_the_trips_it_mentions(self):
        log = new_run_log()
        sync_trips([example_bus_trip_row(arrival_delay="120")], True, FakeDawarich(), log)
        self.assertIn('href="/trips/1234"', self.page(f"/runs/{log.run_id}"))

    def test_the_overview_says_what_the_last_run_changed(self):
        run_id = database.start_run("manual")
        database.finish_run(run_id, database.OK, 2, 0, 1)
        self.assertIn("2 trips sent, 1 phone point deleted", self.page("/"))

    def test_a_run_without_changes(self):
        counts = {"trips_sent": 0, "trips_removed": 0, "phone_points_deleted": 0}
        self.assertEqual(run_changes(dict(counts, outcome=database.OK)), "nothing changed")
        self.assertEqual(run_changes(dict(counts, outcome=database.WARNINGS)), "nothing changed")
        # Counts are stored at the end: a run going on, or stopped half way, may have changed things.
        self.assertEqual(run_changes(dict(counts, outcome=database.RUNNING)), "")
        self.assertEqual(run_changes(dict(counts, outcome=database.FAILED_RUN)), "see its log")

    def test_the_status_links_cover_gone_and_deleted_trips(self):
        sync_trips([], True, FakeDawarich(), new_run_log())
        for path in ("/", "/trips"):
            self.assertIn("1 gone or deleted</a>", " ".join(self.page(path).split()).replace("</strong>", ""))

    def test_the_stylesheet_is_served(self):
        response = self.client.get("/static/app.css")
        self.assertEqual(response.status_code, 200)
        response.close()
