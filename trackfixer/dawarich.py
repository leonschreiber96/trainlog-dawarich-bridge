"""The parts of Dawarich's REST API this app uses."""

import json
import time
import urllib.error
import urllib.parse
import urllib.request

POINTS_PER_PAGE = 10_000  # Dawarich's maximum
POINTS_PER_CREATE_REQUEST = 1_000

# Dawarich allows 5000, but deletes them one by one in a single transaction: if any of
# those points is changed meanwhile (e.g. by Dawarich's background jobs after new points
# arrived), the whole request fails with HTTP 500. Smaller batches rarely collide, and a
# failed batch changed nothing, so it's simply tried again after a pause.
POINTS_PER_DELETE_REQUEST = 500
PAUSES_BEFORE_RETRYING_SECONDS = (10, 30, 60)

# How Dawarich builds and cuts tracks changes between versions; the rules this app relies on were checked
# against this one (phone_points.py, phone_point_cleanup.py, health_checks.py).
VERSION_CHECKED = "1.26.1"


class DawarichError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class DawarichClient:
    def __init__(self, url, api_key):
        self.url = url
        self.api_key = api_key
        self.version = None  # Dawarich's, once it has answered

    def get_points(self, start_timestamp, end_timestamp):
        """All points in the time range (both ends included), oldest first.
        Includes points Dawarich flagged as GPS noise ("anomalies")."""
        points = []
        page = 1
        while True:
            query = {
                "start_at": int(start_timestamp),
                "end_at": int(end_timestamp),
                "include_anomalies": "true",
                "order": "asc",
                "per_page": POINTS_PER_PAGE,
                "page": page,
            }
            points_on_page, headers = self._call("GET", "/api/v1/points", query=query)
            points += points_on_page
            if page >= int(headers.get("X-Total-Pages") or 1):
                return points
            page += 1

    def create_points(self, route_points, tracker_id, motion_hint=None):
        """Send route points (dicts with timestamp, latitude, longitude) as one tracker.
        motion_hint: extra properties for every point that tell Dawarich the mode of transport.
        Dawarich skips points that already exist at the same time and place."""
        locations = [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [point["longitude"], point["latitude"]]},
                "properties": {"timestamp": point["timestamp"], "device_id": tracker_id, **(motion_hint or {})},
            }
            for point in route_points
        ]
        self.create_raw_points(locations)

    def create_raw_points(self, locations):
        """Send points already in the format of Dawarich's points API (GeoJSON features)."""
        for batch_start in range(0, len(locations), POINTS_PER_CREATE_REQUEST):
            batch = locations[batch_start : batch_start + POINTS_PER_CREATE_REQUEST]
            self._call("POST", "/api/v1/points", body={"locations": batch})

    def track_segments(self, track_id):
        """{"segments": the parts of a track with their transport modes, "enabled_modes": [...]}.
        Dawarich 1.26 or newer."""
        return self._call("GET", f"/api/v1/tracks/{track_id}/segments")[0]

    def set_segment_mode(self, track_id, segment_id, mode):
        """Like correcting the mode in Dawarich's UI: it then counts as corrected by you."""
        self._call("PATCH", f"/api/v1/tracks/{track_id}/segments/{segment_id}", body={"transportation_mode": mode})

    def delete_points(self, point_ids):
        """Delete points by id. Dawarich then recalculates the tracks they belonged to."""
        for batch_start in range(0, len(point_ids), POINTS_PER_DELETE_REQUEST):
            batch = point_ids[batch_start : batch_start + POINTS_PER_DELETE_REQUEST]
            self._call_with_retries("DELETE", "/api/v1/points/bulk_destroy", body={"point_ids": batch})

    def _call_with_retries(self, method, path, body):
        """Like _call, but tries again after a pause when Dawarich fails with a server error (HTTP 5xx)."""
        for pause in PAUSES_BEFORE_RETRYING_SECONDS:
            try:
                return self._call(method, path, body=body)
            except DawarichError as error:
                if not (error.status_code and error.status_code >= 500):
                    raise
                time.sleep(pause)
        return self._call(method, path, body=body)

    def _call(self, method, path, query=None, body=None):
        url = self.url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)

        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"

        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                self.version = response.headers.get("X-Dawarich-Version") or self.version
                return json.load(response), response.headers
        except urllib.error.HTTPError as error:
            details = error.read().decode(errors="replace")[:300]
            raise DawarichError(f"Dawarich answered {method} {path} with HTTP {error.code}: {details}",
                                status_code=error.code) from error
        except urllib.error.URLError as error:
            raise DawarichError(f"Could not reach Dawarich at {self.url}: {error.reason}") from error


def copy_of_point(point, timestamp, tracker_id=None):
    """A point from get_points as a location for create_raw_points, at another time or tracker id."""
    def number(key):
        return float(point[key]) if point.get(key) not in (None, "") else None

    properties = {
        "timestamp": timestamp,
        "device_id": point.get("tracker_id") if tracker_id is None else tracker_id,
        "horizontal_accuracy": number("accuracy"),
        "vertical_accuracy": number("vertical_accuracy"),
        "altitude": number("altitude"),
        "speed": number("velocity"),
        # Dawarich stores battery_level × 100 as a whole number; + 0.5 avoids 0.29 → 28.99 → 28.
        "battery_level": (point["battery"] + 0.5) / 100 if point.get("battery") else None,
        "wifi": point.get("ssid"),
    }
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [float(point["longitude"]), float(point["latitude"])]},
        "properties": {key: value for key, value in properties.items() if value is not None},
    }
