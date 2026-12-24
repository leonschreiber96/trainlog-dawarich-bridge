"""One run: get trainlog's trips, plan what to send of them and of the drawn trips, delete the duplicate
phone points and send (in that order), check tracking health, and email about any problems. Only one run
at a time."""

import logging
import threading
import time

from . import database
from .dawarich import VERSION_CHECKED, DawarichClient
from .drawn_trips import plan_drawn_trips
from .health_checks import check_phone_tracker_ids, check_shortcut_heartbeat
from .notifications import send_problem_email
from .phone_point_cleanup import update_dawarich
from .run_log import RunLog
from .transport_modes import keep_trip_modes
from .trainlog import TrainlogError, download_trips_csv, parse_trips_csv
from .trip_sync import delete_points_of_gone_trip, plan_stored_trip, plan_trips

logger = logging.getLogger("trackfixer")

# What started a run:
NIGHTLY = "nightly"
MANUAL = "manual"
UPLOAD = "upload"
DRAWN_TRIP = "drawn trip"  # a drawn trip was saved or deleted: no trainlog download, no health checks
TRIP_PAGE = "trip page"  # phone points were ignored on a trainlog trip's page: that trip is sent again
DELETE_TRIP_POINTS = "delete trip points"  # asked for a trip gone from trainlog: nothing else is done

_one_run_at_a_time = threading.Lock()


def is_running():
    return _one_run_at_a_time.locked()


def start_run_in_background(settings, trigger, uploaded_csv=None, upload_is_complete_export=False, trip_uid=None):
    """Returns False if another run is still going."""
    if is_running():
        return False
    threading.Thread(
        target=run, args=(settings, trigger, uploaded_csv, upload_is_complete_export, trip_uid), daemon=True
    ).start()
    return True


def run(settings, trigger, uploaded_csv=None, upload_is_complete_export=False, trip_uid=None):
    """trip_uid: for TRIP_PAGE and DELETE_TRIP_POINTS, the trainlog trip concerned."""
    if not _one_run_at_a_time.acquire(blocking=False):
        logger.info("Skipping the %s run: another run is still going", trigger)
        return None
    try:
        run_id = database.start_run(trigger)
        log = RunLog(run_id)
        dawarich = DawarichClient(settings.dawarich_url, settings.dawarich_api_key)
        try:
            if trigger == DELETE_TRIP_POINTS:
                delete_points_of_gone_trip(trip_uid, dawarich, log)
            else:
                planned = []
                if trigger == TRIP_PAGE:
                    planned += plan_stored_trip(trip_uid, dawarich, log)
                elif trigger != DRAWN_TRIP:
                    csv_text, is_complete_export = get_trainlog_csv(settings, uploaded_csv, upload_is_complete_export,
                                                                    log)
                    if csv_text is not None:
                        planned += plan_trips_from_csv(csv_text, is_complete_export, dawarich, log)
                planned += plan_drawn_trips(dawarich, log)
                update_dawarich(dawarich, settings, log, planned)
                if trigger in (NIGHTLY, MANUAL, UPLOAD):  # the quick runs leave it to the next of these
                    keep_trip_modes(dawarich, log)
                if trigger in (NIGHTLY, MANUAL):
                    run_health_checks(dawarich, settings, log)
        except Exception as error:
            logger.exception("Run %s stopped", run_id)
            log.error(f"The run stopped: {error}")

        note_dawarich_version(dawarich.version, log)
        finish(settings, log)
        return run_id
    finally:
        _one_run_at_a_time.release()


def note_dawarich_version(version, log):
    """Say once when Dawarich changes to a version the track rules weren't checked with."""
    if not version or version == database.get_state(database.DAWARICH_VERSION):
        return
    database.set_state(database.DAWARICH_VERSION, version)
    if version != VERSION_CHECKED:
        log.info(f"Dawarich is now version {version}. How this app expects it to cut the phone's tracks was "
                 f"checked with {VERSION_CHECKED}: if a track looks wrong, that may be why.")


def get_trainlog_csv(settings, uploaded_csv, upload_is_complete_export, log):
    """(CSV text or None, whether it holds all trips)."""
    if uploaded_csv is not None:
        settings.latest_trainlog_export_file.write_text(uploaded_csv)
        log.info("Using the uploaded trainlog CSV.")
        return uploaded_csv, upload_is_complete_export

    if not settings.trainlog_download_configured:
        log.info("trainlog download is not configured; only uploaded CSVs are used.")
        return None, False

    try:
        csv_text = download_trips_csv(settings.trainlog_url, settings.trainlog_username, settings.trainlog_password)
    except TrainlogError as error:
        log.error(f"Downloading the trainlog export failed: {error}")
        return None, False
    settings.latest_trainlog_export_file.write_text(csv_text)
    log.info("Downloaded the trainlog export.")
    return csv_text, True


def plan_trips_from_csv(csv_text, is_complete_export, dawarich, log):
    try:
        rows = parse_trips_csv(csv_text)
    except TrainlogError as error:
        log.error(str(error))
        return []
    return plan_trips(rows, is_complete_export, dawarich, log)


def run_health_checks(dawarich, settings, log):
    now = time.time()
    one_day_ago = now - 24 * 60 * 60
    points = dawarich.get_points(one_day_ago, now)
    warnings = check_phone_tracker_ids(points)
    warnings += check_shortcut_heartbeat(points, one_day_ago, now, settings.shortcut_max_silence_minutes)
    for message in warnings:
        log.warning(message)


def finish(settings, log):
    if log.has_errors:
        outcome = database.FAILED_RUN
    elif log.problems:
        outcome = database.WARNINGS
    else:
        outcome = database.OK
    database.finish_run(log.run_id, outcome, log.trips_sent, log.trips_removed, log.phone_points_deleted)

    if log.problems and settings.email_configured:
        try:
            send_problem_email(settings, log.run_id, log.problems)
        except Exception as error:
            logger.exception("Couldn't send the problem email")
            database.add_run_event(log.run_id, "error", f"Couldn't send the problem email: {error}")
