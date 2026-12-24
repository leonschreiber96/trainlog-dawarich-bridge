import unittest
import unittest.mock

from trackfixer import database
from trackfixer.dawarich import DawarichError
from trackfixer.run_log import RunLog
from trackfixer.transport_modes import keep_trip_modes

from .helpers import FakeDawarich, example_bus_trip_row, sync_trips, temporary_settings

TRIP = "trainlog-1234"


def new_run_log():
    return RunLog(database.start_run("manual"))


def failing(method, call_number, status_code=500):
    """method, but its call_number-th call fails."""
    calls = []

    def call(*args):
        calls.append(args)
        if len(calls) == call_number:
            raise DawarichError("made-up failure", status_code=status_code)
        return method(*args)
    return call


class TransportModeTest(unittest.TestCase):
    def setUp(self):
        temporary_settings()
        self.dawarich = FakeDawarich()

    def send(self, **changes):
        sync_trips([example_bus_trip_row(**changes)], True, self.dawarich, new_run_log())

    def full_run(self):
        log = new_run_log()
        keep_trip_modes(self.dawarich, log)
        return log

    def sent_and_built(self, **kwargs):
        self.send()
        self.dawarich.build_tracks(**kwargs)

    def correct(self, mode, part=0):
        """You, in Dawarich."""
        self.dawarich.segments_of_tracker(TRIP)[part].update(transportation_mode=mode, manually_corrected=True)

    def resend(self):
        """A delay entered in trainlog: the trip is sent again, and Dawarich builds a new track."""
        self.send(departure_delay="60", arrival_delay="60")
        self.dawarich.build_tracks()

    def chosen(self):
        return database.get_trip("1234")["mode_chosen"]

    def modes(self):
        return self.dawarich.modes_of_tracker(TRIP)

    def test_every_trip_gets_the_mode_of_its_type_and_it_is_not_your_choice(self):
        self.sent_and_built()

        log = self.full_run()
        self.dawarich.rebuild_tracks()
        self.full_run()

        self.assertEqual((self.modes(), self.chosen()), (["bus"], None))
        self.assertEqual(log.problems, [])

    def test_a_reset_to_automatic_is_set_again(self):
        self.sent_and_built()
        self.full_run()
        self.dawarich.segments_of_tracker(TRIP)[0].update(transportation_mode="driving", manually_corrected=False)

        self.full_run()

        self.assertEqual(self.modes(), ["bus"])

    def test_going_back_to_the_mode_of_the_type_is_your_choice_too(self):
        self.sent_and_built()
        self.full_run()
        for mode in ["train", "bus"]:
            self.correct(mode)
            self.full_run()
            self.assertEqual(self.modes(), [mode])

    def test_a_type_dawarich_has_no_mode_for_keeps_what_it_detects_until_you_choose(self):
        self.send(type="ski")
        self.dawarich.build_tracks()

        self.full_run()
        self.assertFalse(self.dawarich.segments_of_tracker(TRIP)[0]["manually_corrected"])

        self.correct("cycling")
        self.full_run()
        self.dawarich.rebuild_tracks()
        self.full_run()
        self.assertEqual(self.modes(), ["cycling"])

    def test_a_trip_without_a_track_yet_is_done_in_a_later_run(self):
        self.send()

        self.assertEqual(self.full_run().problems, [])
        self.dawarich.build_tracks()
        self.full_run()

        self.assertEqual(self.modes(), ["bus"])

    def test_your_correction_comes_back_after_the_trip_is_sent_again_without_a_run_in_between(self):
        self.sent_and_built()
        self.correct("train")

        self.resend()
        self.assertEqual(self.modes(), ["driving"])
        self.full_run()
        self.assertEqual(self.modes(), ["train"])

    def test_your_correction_comes_back_after_dawarich_rebuilds_all_tracks(self):
        self.sent_and_built()
        self.correct("train")
        self.full_run()

        self.dawarich.rebuild_tracks()
        log = self.full_run()

        self.assertEqual(self.modes(), ["train"])
        self.assertTrue(self.dawarich.segments_of_tracker(TRIP)[0]["manually_corrected"])
        self.assertEqual(log.problems, [])

    def test_a_later_correction_replaces_the_earlier_one(self):
        self.sent_and_built()
        for mode in ["train", "bus", "train"]:
            self.correct(mode)
            self.full_run()
            self.assertEqual((self.modes(), self.chosen()), ([mode], mode))

    def test_a_correction_on_the_new_track_counts_after_the_trip_was_sent_again(self):
        self.sent_and_built()
        self.correct("bus")
        self.full_run()
        self.correct("train")
        self.resend()

        self.correct("bus")
        self.full_run()

        self.assertEqual((self.modes(), self.chosen()), (["bus"], "bus"))

    def test_your_correction_of_one_part_applies_to_the_whole_trip_but_not_to_stops(self):
        self.sent_and_built(parts=3)
        self.dawarich.segments_of_tracker(TRIP)[2]["transportation_mode"] = "stationary"
        self.correct("train")

        self.full_run()

        self.assertEqual(self.modes(), ["train", "train", "stationary"])

    def test_a_correction_to_stationary_is_not_a_choice_for_the_trip(self):
        self.sent_and_built(parts=2)
        self.correct("stationary")

        self.full_run()

        self.assertIsNone(self.chosen())
        self.assertEqual(self.modes(), ["stationary", "bus"])

    def test_two_different_corrections_both_stay(self):
        self.sent_and_built(parts=2)
        self.correct("bus", 0)
        self.correct("train", 1)
        self.dawarich.segments_of_tracker(TRIP)[1]["duration"] = 600

        for _ in range(3):
            self.full_run()
            self.assertEqual(self.modes(), ["bus", "train"])

        self.dawarich.rebuild_tracks()
        self.full_run()
        self.assertEqual(self.modes(), ["train"])  # the one that covered the most time

    def test_after_two_different_corrections_going_back_to_one_mode_counts(self):
        self.sent_and_built(parts=2)
        self.full_run()
        self.correct("train", 0)
        self.correct("cycling", 1)
        self.full_run()

        self.correct("bus", 0)
        self.correct("bus", 1)
        self.full_run()

        self.assertEqual((self.modes(), self.chosen()), (["bus", "bus"], "bus"))

    def test_a_correction_is_read_although_another_track_of_the_trip_is_gone(self):
        self.sent_and_built()
        self.correct("train")
        next(p for p in self.dawarich.points if p.get("tracker_id") == TRIP)["track_id"] = 999

        self.resend()
        self.full_run()

        self.assertEqual(self.modes(), ["train"])

    def test_a_failure_while_setting_the_mode_does_not_make_it_your_choice(self):
        for failing_call in [2, None]:  # between two changes, and after the last one
            temporary_settings()
            self.dawarich = FakeDawarich()
            self.sent_and_built(parts=2)
            self.correct("train")
            self.full_run()
            self.dawarich.rebuild_tracks(parts=2)

            if failing_call:
                broken = failing(self.dawarich.set_segment_mode, failing_call)
                with unittest.mock.patch.object(self.dawarich, "set_segment_mode", broken):
                    self.full_run()
            else:
                with unittest.mock.patch.object(database, "record_trip_mode_set", side_effect=RuntimeError):
                    with self.assertRaises(RuntimeError):
                        self.full_run()
            self.full_run()

            self.assertEqual((self.modes(), self.chosen()), (["train", "train"], "train"))

    def test_your_choice_is_stored_before_anything_is_changed(self):
        self.sent_and_built(parts=2)
        self.correct("train")

        with unittest.mock.patch.object(self.dawarich, "set_segment_mode", failing(None, 1)):
            log = self.full_run()

        self.assertEqual(self.chosen(), "train")
        self.assertEqual(len(log.problems), 1)

    def test_a_trip_is_not_replaced_if_dawarich_cannot_say_which_mode_you_chose(self):
        self.sent_and_built()
        self.correct("train")
        points = list(self.dawarich.points)

        with unittest.mock.patch.object(self.dawarich, "track_segments", failing(None, 1)):
            self.send(departure_delay="60", arrival_delay="60")
        self.assertEqual(self.dawarich.points, points)

        self.resend()
        self.full_run()
        self.assertEqual(self.modes(), ["train"])

    def test_a_trip_that_is_no_longer_sendable_keeps_its_points_until_the_mode_could_be_read(self):
        self.sent_and_built()
        self.correct("train")

        with unittest.mock.patch.object(self.dawarich, "track_segments", failing(None, 1)):
            self.send(utc_start_datetime="", utc_end_datetime="")
        self.assertTrue(self.dawarich.modes_of_tracker(TRIP))
        self.assertEqual(database.get_trip("1234")["status"], database.IN_DAWARICH)

        self.send(utc_start_datetime="", utc_end_datetime="")
        self.assertEqual(self.dawarich.modes_of_tracker(TRIP), [])
        self.assertEqual(self.chosen(), "train")

    def test_a_new_type_in_trainlog_drops_your_choice(self):
        self.sent_and_built()
        self.correct("train")
        self.full_run()

        self.send(type="ferry")
        self.dawarich.build_tracks()
        self.full_run()

        self.assertIsNone(self.chosen())
        self.assertEqual(self.modes(), ["boat"])

    def test_a_dawarich_without_the_segments_api_still_gets_changed_trips(self):
        self.sent_and_built()

        with unittest.mock.patch.object(self.dawarich, "track_segments",
                                        side_effect=DawarichError("HTTP 404", status_code=404)):
            self.send(departure_delay="60", arrival_delay="60")
            log = self.full_run()

        self.assertEqual(database.get_trip("1234")["sent_fingerprint"], database.get_trip("1234")["fingerprint"])
        self.assertEqual(log.problems, [])  # its points have no track yet, so nothing was asked

        self.dawarich.build_tracks()
        with unittest.mock.patch.object(self.dawarich, "track_segments",
                                        side_effect=DawarichError("HTTP 404", status_code=404)):
            log = self.full_run()
        self.assertIn("1.26", log.problems[0][1])

    def test_a_mode_switched_off_in_dawarich_is_left_out_with_a_warning(self):
        self.sent_and_built()
        self.correct("train")
        self.full_run()
        self.dawarich.rebuild_tracks()
        self.dawarich.enabled_modes = ("driving",)

        log = self.full_run()

        self.assertEqual(self.modes(), ["driving"])
        self.assertIn("switched off", log.problems[0][1])


if __name__ == "__main__":
    unittest.main()
