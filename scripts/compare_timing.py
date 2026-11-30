"""Compare how two versions of the code time your trips, before sending them all again.

    python3 scripts/compare_timing.py path/to/trackfixer.sqlite [--baseline HEAD] [--show-trips]

Times every trip of the database twice, with the code as it is at --baseline (a git revision, default
HEAD) and as it is in the working tree, each with the trip's phone points, and prints what changed.
Run it from a copy of the database: it only reads it.

The output has no places, times or names: only counts, seconds and speeds. So it can be shared to
discuss a change without sharing where you've been. --show-trips adds which trips changed most or
are still too fast (uid, date, from and to), to look at them on their trip pages: that part is for
your eyes.

Tuning numbers (PHONE_ANCHOR_... and others) are read from the environment, as by the app: export the
ones you changed in your .env, or both versions are compared with the defaults.
"""

import argparse
import json
import math
import os
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from io import BytesIO
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
SAMPLES_PER_TRIP = 200  # times compared at this many places along each trip's route
STATUSES_COMPARED = ("in_dawarich", "failed")  # sent to Dawarich, or meant to be


# --- Timing every trip with one version of the code (run in a child process) ---------


def measure(database_file):
    """One JSON line per trip on stdout: times at evenly spread places along the route, the
    fastest section between two anchors, how many phone points timed it, or why it failed."""
    from trackfixer import converter, phone_anchors

    connection = sqlite3.connect(f"file:{database_file}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    trips = connection.execute(
        f"SELECT uid, csv_row FROM trips WHERE status IN ({', '.join('?' * len(STATUSES_COMPARED))})",
        STATUSES_COMPARED).fetchall()
    can_be_ignored = "ignored" in {column["name"] for column in connection.execute("PRAGMA table_info(phone_fixes)")}
    for trip in trips:
        row = dict(json.loads(trip["csv_row"]), uid=trip["uid"])
        fixes = [dict(fix) for fix in connection.execute(
            "SELECT timestamp, latitude, longitude, accuracy FROM phone_fixes WHERE trip_uid = ? ORDER BY timestamp",
            (trip["uid"],))]
        if can_be_ignored and not trip["uid"].startswith("drawn-"):  # ignored on a trainlog trip's page
            row.pop("ignored_phone_fixes", None)
            ignored = [fix["timestamp"] for fix in connection.execute(
                "SELECT timestamp FROM phone_fixes WHERE trip_uid = ? AND ignored", (trip["uid"],))]
            if ignored:
                row["ignored_phone_fixes"] = ignored
        result = {"uid": trip["uid"], "type": row.get("type") or "", "trip": describe(row)}
        try:
            exact_anchors = phone_anchors.choose_exact_anchors(row, fixes) if fixes else []
            route, times, anchor_indices = converter.timed_route(row, [], exact_anchors)
            distances = converter.distances_along(route)
            result.update(
                phone_anchors=len(exact_anchors),
                samples=[time_at(distances, times, distances[-1] * step / SAMPLES_PER_TRIP)
                         for step in range(SAMPLES_PER_TRIP + 1)],
                fastest_kmh=fastest_section_kmh(distances, times, anchor_indices),
            )
        except Exception as error:  # noqa: BLE001 (a trip that can't be converted is a result too)
            result["error"] = type(error).__name__
        print(json.dumps(result))


def describe(row):
    """When and from where to where, as trainlog has it (only printed with --show-trips)."""
    start = str(row.get("start_datetime") or "")[:16]
    return f"{start}  {row.get('origin_station') or '?'} → {row.get('destination_station') or '?'}"


def time_at(distances, times, meters):
    for index in range(1, len(distances)):
        if meters <= distances[index]:
            length = distances[index] - distances[index - 1]
            share = (meters - distances[index - 1]) / length if length else 1.0
            return times[index - 1] + share * (times[index] - times[index - 1])
    return times[-1]


def fastest_section_kmh(distances, times, anchor_indices):
    """The highest speed between two anchors next to each other (what the timing decides)."""
    fastest = 0.0
    for before, after in zip(anchor_indices, anchor_indices[1:]):
        meters, seconds = distances[after] - distances[before], times[after] - times[before]
        if meters > 0:
            fastest = max(fastest, meters / max(seconds, 1) * 3.6)
    return fastest


# --- Comparing the two versions ------------------------------------------------------


def timings(package_root, database_file):
    """{uid: what measure() found} with the trackfixer package in package_root."""
    environment = dict(os.environ, PYTHONPATH=str(package_root))
    completed = subprocess.run([sys.executable, __file__, "--measure", str(database_file)], env=environment,
                               cwd=package_root, capture_output=True, text=True, check=False)
    if completed.returncode:
        sys.exit(f"Timing the trips with {package_root} failed:\n{completed.stderr}")
    return {result["uid"]: result for result in map(json.loads, completed.stdout.splitlines())}


def extract_baseline(revision, directory):
    archive = subprocess.run(["git", "archive", revision, "trackfixer"], cwd=REPOSITORY, capture_output=True,
                             check=False)
    if archive.returncode:
        sys.exit(f"Couldn't get the code at {revision}: {archive.stderr.decode().strip()}")
    with tarfile.open(fileobj=BytesIO(archive.stdout)) as tar:
        tar.extractall(directory)


def top_speed_kmh(trip_type):
    """As in the working tree's phone_anchors.py; infinite for flights, which have none."""
    from trackfixer import phone_anchors
    top = phone_anchors.top_speed_kmh(trip_type)
    return math.inf if top is None else top


def report(old, new, baseline, show_trips):
    both = [uid for uid in new if uid in old]
    converted = [uid for uid in both if "error" not in old[uid] and "error" not in new[uid]]
    shifts = {uid: max(abs(a - b) for a, b in zip(old[uid]["samples"], new[uid]["samples"])) for uid in converted}
    changed = [uid for uid in converted if shifts[uid] > 1]

    def too_fast(results):
        return sum(1 for uid in converted if results[uid]["fastest_kmh"] > top_speed_kmh(results[uid]["type"]))

    print(f"Compared {len(both)} trips: the code at {baseline} (old) and the working tree (new).")
    print(f"  timed with phone points: old {sum(1 for uid in converted if old[uid]['phone_anchors'])}, "
          f"new {sum(1 for uid in converted if new[uid]['phone_anchors'])}")
    print(f"  couldn't be converted: old {sum('error' in old[uid] for uid in both)}, "
          f"new {sum('error' in new[uid] for uid in both)}")
    print(f"  only in one of them: {len(set(old) ^ set(new))}")
    print()
    print(f"Times changed by more than a second somewhere: {len(changed)} trips")
    print(f"  of them timed with phone points (new): {sum(1 for uid in changed if new[uid]['phone_anchors'])}")
    for low, high in ((1, 5), (5, 30), (30, 60), (60, 300), (300, None)):
        count = sum(1 for uid in changed if shifts[uid] > low and (high is None or shifts[uid] <= high))
        print(f"  most changed by {low}-{high} s: {count}" if high else f"  most changed by over {low} s: {count}")
    print()
    print("Fastest section between two anchors (stops, phone points, start and end):")
    print(f"  faster than the trip type's top speed: old {too_fast(old)} trips, new {too_fast(new)} trips")
    faster = sum(1 for uid in converted if new[uid]["fastest_kmh"] > old[uid]["fastest_kmh"] + 1)
    slower = sum(1 for uid in converted if new[uid]["fastest_kmh"] < old[uid]["fastest_kmh"] - 1)
    print(f"  got faster: {faster} trips, got slower: {slower} trips")

    if show_trips:
        print()
        print("For your eyes only from here: which trips these are. Open one at /trips/<uid> in the web UI.")
        print()
        print("Trips that changed most:")
        print(f"  {'uid':>12}  {'type':8} {'phone pts':>9} {'changed by':>10}  {'fastest old -> new':>20}  trip")
        for uid in sorted(changed, key=lambda uid: -shifts[uid])[:30]:
            speeds = f"{old[uid]['fastest_kmh']:.0f} -> {new[uid]['fastest_kmh']:.0f} km/h"
            print(f"  {uid:>12}  {new[uid]['type'][:8]:8} {new[uid]['phone_anchors']:>9} {shifts[uid]:>8.0f} s"
                  f"  {speeds:>20}  {new[uid]['trip']}")
        still_too_fast = [uid for uid in converted if new[uid]["fastest_kmh"] > top_speed_kmh(new[uid]["type"])]
        if still_too_fast:
            print()
            print("Trips still faster than their type's top speed somewhere (new):")
            print(f"  {'uid':>12}  {'type':8} {'phone pts':>9}  {'fastest old -> new':>20} {'(top)':>9}  trip")
            for uid in sorted(still_too_fast, key=lambda uid: -new[uid]["fastest_kmh"]):
                speeds = f"{old[uid]['fastest_kmh']:.0f} -> {new[uid]['fastest_kmh']:.0f} km/h"
                top = f"({top_speed_kmh(new[uid]['type'])} km/h)"
                print(f"  {uid:>12}  {new[uid]['type'][:8]:8} {new[uid]['phone_anchors']:>9}  {speeds:>20} {top:>9}"
                      f"  {new[uid]['trip']}")


def has_trips_table(database_file):
    connection = sqlite3.connect(f"file:{database_file}?mode=ro", uri=True)
    try:
        return connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'trips'").fetchone()
    except sqlite3.DatabaseError:  # not an SQLite file at all
        return False
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("database", type=Path, help="a copy of trackfixer.sqlite")
    parser.add_argument("--baseline", default="HEAD", help="git revision to compare with (default: HEAD)")
    parser.add_argument("--show-trips", action="store_true", help="list the trips that changed most, by uid")
    parser.add_argument("--measure", action="store_true", help=argparse.SUPPRESS)
    arguments = parser.parse_args()

    if arguments.measure:
        measure(arguments.database)
        return
    database_file = arguments.database.resolve()
    if not database_file.is_file():
        sys.exit(f"No database at {database_file}")
    if not has_trips_table(database_file):
        sys.exit(f"{database_file} isn't a trackfixer database (no trips table). "
                 "An empty file left from a copy that failed?")
    sys.path.insert(0, str(REPOSITORY))
    with tempfile.TemporaryDirectory() as baseline_root:
        extract_baseline(arguments.baseline, baseline_root)
        old = timings(baseline_root, database_file)
    new = timings(REPOSITORY, database_file)
    report(old, new, arguments.baseline, arguments.show_trips)


if __name__ == "__main__":
    main()
