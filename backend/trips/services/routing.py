"""Truck routing via OpenRouteService driving-hgv. Touches the network."""
from dataclasses import dataclass

from . import http
from .errors import NotFoundError, RouteTooLongError, UpstreamError

DIRECTIONS_URL = f"{http.ORS_BASE_URL}/openrouteservice/v2/directions/driving-hgv/geojson"
PLACEHOLDER_STEP_NAMES = frozenset({"", "-"})
ORS_NOT_FOUND_STATUS = 404
ORS_BAD_REQUEST_STATUS = 400
# 2004 route longer than the ORS limit, 2009 no route found, 2010 point not routable: bad input, not a server fault
ORS_NOT_FOUND_CODES = frozenset({2004, 2009, 2010})
ORS_ROUTE_TOO_LONG_CODE = 2004
NO_ROUTE_MESSAGE = "no drivable truck route between these locations"
ROUTE_TOO_LONG_MESSAGE = "This trip is longer than the routing service can plan in one route. Try a shorter trip."
# Live driving-hgv answers take 1 to 2 s, but about 7.5 s once border avoidance is on, and a cold request took 5 s.
# The shared 8 s read timeout would fail those, so routing waits longer; http does not retry read timeouts.
ROUTE_READ_TIMEOUT_S = 30
# Hours-of-service logs here follow 49 CFR 395, which stops at the border: without this, a Los Angeles to Boston truck
# route runs through Ontario and its rests are named after Canadian towns.
ROUTE_OPTIONS = {"avoid_borders": "controlled"}


@dataclass(frozen=True)
class Route:
    geometry: list[tuple[float, float]]  # (lat, lng)
    total_miles: float  # road distance, as ORS reports it
    leg_miles: list[float]  # road distance of each leg between consecutive input coordinates
    named_points: list[tuple[float, str | None]]  # (mile at step start, road name or None when unnamed), sorted by mile
    bbox: tuple[tuple[float, float], tuple[float, float]]  # ((south, west), (north, east)), Leaflet's bounds order


def route(coordinates):
    """Driving-hgv route through (lat, lng) coordinates in order. NotFoundError when no route exists."""
    if len(coordinates) < 2:
        raise ValueError("a route needs at least two coordinates")
    body = {"coordinates": [[lng, lat] for lat, lng in coordinates], "units": "mi", "options": ROUTE_OPTIONS}
    try:
        payload = http.request_json(
            "POST", DIRECTIONS_URL, json=body, headers=http.ors_headers(),
            timeout=(http.CONNECT_TIMEOUT_S, ROUTE_READ_TIMEOUT_S),
        )
    except UpstreamError as error:
        not_found = _as_not_found(error)
        if not_found:
            raise not_found from error
        raise

    try:
        features = payload["features"]
        if not features:
            raise NotFoundError(NO_ROUTE_MESSAGE)
        return _parse(features[0])
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as error:
        raise UpstreamError("malformed routing response") from error


def _as_not_found(error):
    """NotFoundError carrying ORS's own message when the failure means "no such route", else None."""
    details = error.body.get("error") if isinstance(error.body, dict) else None
    code = details.get("code") if isinstance(details, dict) else None
    message = details.get("message") if isinstance(details, dict) else None
    if error.status == ORS_BAD_REQUEST_STATUS and code == ORS_ROUTE_TOO_LONG_CODE:
        return RouteTooLongError(ROUTE_TOO_LONG_MESSAGE)
    if error.status == ORS_NOT_FOUND_STATUS or (error.status == ORS_BAD_REQUEST_STATUS and code in ORS_NOT_FOUND_CODES):
        return NotFoundError(message or NO_ROUTE_MESSAGE)
    return None


def _parse(feature):
    """Swap ORS's [lng, lat] at this boundary and pair each step with its starting road mile.

    Unnamed steps ("-" or "") are kept with a None name. Dropping them let the previous named step appear to run on:
    live, a 14.6-mile "New York State Thruway" step followed by an unnamed 159.5-mile one named a Massachusetts stop."""
    geometry = [(float(lat), float(lng)) for lng, lat, *_ in feature["geometry"]["coordinates"]]
    properties = feature["properties"]

    named_points = []
    mile = 0.0
    for segment in properties["segments"]:
        for step in segment["steps"]:
            name = step.get("name", "").strip()
            distance = float(step["distance"])
            if name not in PLACEHOLDER_STEP_NAMES:
                named_points.append((mile, name))
            elif distance > 0:  # a zero-length arrival marker bounds nothing
                named_points.append((mile, None))
            mile += distance

    west, south, east, north = feature["bbox"]
    return Route(
        geometry=geometry,
        total_miles=float(properties["summary"]["distance"]),
        leg_miles=[float(segment.get("distance", 0.0)) for segment in properties["segments"]],
        named_points=named_points,
        bbox=((float(south), float(west)), (float(north), float(east))),
    )
