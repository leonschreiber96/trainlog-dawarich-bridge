import unittest
import unittest.mock

from trackfixer import database, runner
from trackfixer.dawarich import VERSION_CHECKED, DawarichClient
from trackfixer.web import create_app

from .helpers import FakeDawarich, temporary_settings


class DawarichVersionTest(unittest.TestCase):
    def setUp(self):
        self.settings = temporary_settings(smtp_host="mail.test", email_from="a@test", email_to="b@test")
        self.client = create_app(self.settings).test_client()

    def run_with_version(self, version):
        """The run log's entries about the version. No email is sent for them."""
        dawarich = FakeDawarich()
        dawarich.version = version
        with unittest.mock.patch("trackfixer.runner.DawarichClient", return_value=dawarich), \
                unittest.mock.patch("trackfixer.runner.send_problem_email") as send_email:
            run_id = runner.run(self.settings, runner.DRAWN_TRIP)
        send_email.assert_not_called()
        self.assertEqual(database.get_run(run_id)["outcome"], database.OK)
        return [event["message"] for event in database.run_events(run_id) if "version" in event["message"]]

    def test_another_version_is_mentioned_once_and_on_the_overview_page(self):
        self.assertEqual(len(self.run_with_version("1.27.0")), 1)
        self.assertEqual(self.run_with_version("1.27.0"), [])
        self.assertIn(b"Dawarich is version 1.27.0, not 1.26.1", self.client.get("/").data)

    def test_the_checked_version_is_not_mentioned(self):
        self.assertEqual(self.run_with_version(VERSION_CHECKED), [])
        self.assertNotIn(b"Dawarich is version", self.client.get("/").data)

    def test_the_client_takes_the_version_from_dawarichs_answers(self):
        client = DawarichClient("http://dawarich.test", "key")
        for headers, version in (({}, None), ({"X-Dawarich-Version": "1.27.0"}, "1.27.0"), ({}, "1.27.0")):
            response = unittest.mock.MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = b"[]"
            response.headers = headers
            with unittest.mock.patch("urllib.request.urlopen", return_value=response):
                self.assertEqual(client.get_points(0, 1), [])
            self.assertEqual(client.version, version)

    def test_a_run_that_learned_no_version_keeps_the_last_one(self):
        self.run_with_version("1.27.0")
        self.assertEqual(self.run_with_version(None), [])
        self.assertEqual(database.get_state(database.DAWARICH_VERSION), "1.27.0")
