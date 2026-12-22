"""The commute display: when to leave for the next train you can catch, and what's wrong.

build_commute() gathers live data for the configured view and returns TRMNL merge variables.
Times are clock times, not countdowns, because the screen can be several minutes old.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import mean, median
from typing import Any, Dict, List, Optional

import aiohttp

from src.mbta.api import MBTAAPIError, fetch_json, service_date
from src.mbta.models import CommuteView, RouteConfig

logger = logging.getLogger(__name__)

LATER_TRAINS = 3
# Skip trains that need you to leave sooner than this; the screen may already be that old
MIN_NOTICE = timedelta(minutes=2)
VEHICLE_MAX_AGE = timedelta(minutes=10)
LAST_TRAIN_NOTICE = timedelta(hours=3)
MAX_ALERT_LENGTH = 140  # Three lines on the display

# Alert effects that change your trip. The rest is parking, elevators, construction notices, etc.
STOPPED_EFFECTS = {"SUSPENSION", "SHUTTLE", "NO_SERVICE"}
CLOSURE_EFFECTS = {"STATION_CLOSURE", "STOP_CLOSURE", "DOCK_CLOSURE"}
OTHER_EFFECTS = {
    "DELAY", "DETOUR", "CANCELLATION", "SERVICE_CHANGE", "SCHEDULE_CHANGE", "ADDITIONAL_SERVICE",
}
SEVERE = 7

CAR_LEVELS = {
    "EMPTY": 1,
    "MANY_SEATS_AVAILABLE": 1,
    "FEW_SEATS_AVAILABLE": 2,
    "STANDING_ROOM_ONLY": 3,
    "CRUSHED_STANDING_ROOM_ONLY": 3,
    "FULL": 3,
}


@dataclass
class Departure:
    time: datetime
    live: bool
    trip: Optional[str] = None
    vehicle: Optional[str] = None


@dataclass
class Vehicle:
    trip: Optional[str]
    direction: int
    position: float  # in stops along the route, in MBTA direction 0
    stop: str
    stopped: bool
    cars: List[int]


def clock(time: datetime, suffix: bool = False) -> str:
    return time.astimezone().strftime("%-I:%M %p" if suffix else "%-I:%M")


def pick_view(views: List[CommuteView], now: datetime) -> CommuteView:
    """The view that started most recently in this service day, which runs from 3 AM to 3 AM."""

    def minutes(hour: int, minute: int) -> int:
        return (hour * 60 + minute - 180) % 1440

    current = minutes(now.hour, now.minute)
    by_start = sorted(views, key=lambda v: minutes(v.start.hour, v.start.minute))
    started = [v for v in by_start if minutes(v.start.hour, v.start.minute) <= current]
    return (started or by_start)[-1]


def _related_id(item: Dict[str, Any], name: str) -> Optional[str]:
    data = ((item.get("relationships") or {}).get(name) or {}).get("data")
    return data["id"] if data else None


def _time(value: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(value) if value else None


def parse_departures(items: List[Dict[str, Any]], direction: int, live: bool) -> List[Departure]:
    """Departures in one direction. Trains ending here have no departure time and are left out."""
    departures = []
    for item in items:
        attributes = item["attributes"]
        time = _time(attributes.get("departure_time"))
        if (
            time is None
            or attributes.get("direction_id") != direction
            or attributes.get("schedule_relationship") in ("CANCELLED", "SKIPPED")
        ):
            continue
        departures.append(
            Departure(time, live, _related_id(item, "trip"), _related_id(item, "vehicle"))
        )
    return sorted(departures, key=lambda d: d.time)


def combine(live: List[Departure], scheduled: List[Departure], now: datetime) -> List[Departure]:
    """Upcoming live departures, then scheduled ones beyond the last live one."""
    trips = {d.trip for d in live}
    latest = max([now] + [d.time for d in live])
    later = [d for d in scheduled if d.time > latest and d.trip not in trips]
    return sorted([d for d in live if d.time > now] + later, key=lambda d: d.time)


def parse_vehicles(data: Dict[str, Any], stops: List[str], now: datetime) -> Dict[str, Vehicle]:
    names = {s["id"]: s["attributes"]["name"] for s in data.get("included", []) if s["type"] == "stop"}
    vehicles = {}
    for item in data["data"]:
        attributes = item["attributes"]
        stop = names.get(_related_id(item, "stop"))
        updated = _time(attributes.get("updated_at"))
        if stop not in stops or updated is None or now - updated > VEHICLE_MAX_AGE:
            continue
        status = attributes.get("current_status")
        behind = {"STOPPED_AT": 0.0, "INCOMING_AT": 0.25}.get(status, 0.5)
        direction = attributes["direction_id"]
        position = stops.index(stop) + (behind if direction == 1 else -behind)
        vehicles[item["id"]] = Vehicle(
            trip=_related_id(item, "trip"),
            direction=direction,
            position=min(max(position, 0), len(stops) - 1),
            stop=stop,
            stopped=status == "STOPPED_AT",
            cars=[
                CAR_LEVELS.get(c.get("occupancy_status"), 0)
                for c in attributes.get("carriages") or []
            ],
        )
    return vehicles


def describe_frequency(departures: List[Departure]) -> Dict[str, Any]:
    """Typical wait between trains, or a warning if a long gap is coming up."""
    times = [d.time for d in departures[:6]]
    gaps = [(b - a).total_seconds() / 60 for a, b in zip(times, times[1:])]
    if len(gaps) < 2:
        return {}
    typical = median(gaps)
    for start, gap in zip(times, gaps[:LATER_TRAINS]):
        if gap >= 10 and gap >= 1.8 * typical:
            return {"t": f"{round(gap)} min gap after the {clock(start)}", "warn": True}
    return {"t": f"About every {max(1, round(mean(gaps)))} min", "warn": False}


def describe_cars(cars: List[int]) -> Optional[Dict[str, Any]]:
    """Crowding per car, front first, with where to stand if one part is clearly emptier."""
    if not any(cars):
        return None
    third = max(1, len(cars) // 3)
    parts = {"front": cars[:third], "middle": cars[third:-third], "back": cars[-third:]}
    levels = {}
    for name, part in parts.items():
        known = [level for level in part if level]
        if known:
            levels[name] = sum(known) / len(known)
    tip = ""
    if len(levels) == 3 and max(levels.values()) - min(levels.values()) >= 0.5:
        best = min(levels, key=levels.__getitem__)
        tip = f"Most room {'in' if best == 'middle' else 'at'} the {best}"
    return {"l": cars, "tip": tip}


def describe_train(
    departure: Departure, vehicles: Dict[str, Vehicle], stops: List[str], station: str, direction: int
) -> str:
    if not departure.live:
        return "From the timetable, not tracked yet"
    vehicle = vehicles.get(departure.vehicle or "")
    if vehicle is None:
        return ""
    if vehicle.stop == station and vehicle.stopped:
        return "Train is at the platform"
    where = f"Train is {'at' if vehicle.stopped else 'near'} {vehicle.stop}"
    origin = station == stops[0 if direction == 0 else -1]
    if vehicle.direction == direction or origin:
        away = abs(stops.index(station) - stops.index(vehicle.stop))
        if away:
            where += f", {away} stop{'s' if away > 1 else ''} away"
    return where


def pick_alert(
    alerts: List[Dict[str, Any]], route_id: str, station_id: str, direction: int
) -> Dict[str, Any]:
    """The most serious alert that affects this trip."""
    found = []
    for alert in alerts:
        attributes = alert["attributes"]
        effect, severity = attributes.get("effect"), attributes.get("severity") or 0
        if effect not in STOPPED_EFFECTS | CLOSURE_EFFECTS | OTHER_EFFECTS:
            continue
        entities = [
            e for e in attributes.get("informed_entity", [])
            if e.get("route") in (None, route_id) and e.get("direction_id") in (None, direction)
        ]
        if not entities:
            continue
        if effect in CLOSURE_EFFECTS:
            major = any(e.get("stop") == station_id for e in entities)
        else:
            major = effect in STOPPED_EFFECTS or severity >= SEVERE
        found.append((major, severity, attributes.get("header") or effect.replace("_", " ").title()))
    if not found:
        return {"k": "ok", "t": "Normal service"}
    major, _, text = max(found, key=lambda f: f[:2])
    if len(text) > MAX_ALERT_LENGTH:
        text = text[: MAX_ALERT_LENGTH - 1].rstrip() + "…"
    return {"k": "major" if major else "minor", "t": text, "more": len(found) - 1}


async def _optional(request, what: str):
    """Extras must not stop the departures from being shown."""
    try:
        return await request
    except (aiohttp.ClientError, asyncio.TimeoutError, MBTAAPIError) as e:
        logger.warning(f"Could not fetch {what}: {e!r}")
        return None


async def build_commute(config: RouteConfig, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Merge variables for the current view. Raises if stops or predictions can't be fetched."""
    now = now or datetime.now().astimezone()
    stop_data = (
        await fetch_json("stops", {"filter[route]": config.route_id, "filter[direction_id]": "0"})
    )["data"]
    view = pick_view(config.views, now)
    result, more_today = await _build_view(config.route_id, view, stop_data, now)
    first_view = pick_view(config.views, now.replace(hour=3, minute=0))
    if not more_today and view is not first_view:
        # Service is over here, so the next trip is tomorrow morning's
        result, _ = await _build_view(config.route_id, first_view, stop_data, now)
    return result


async def _build_view(route_id: str, view: CommuteView, stop_data: list, now: datetime):
    ids = {s["attributes"]["name"]: s["id"] for s in stop_data}
    stops = list(ids)
    by_name = {name.casefold(): name for name in stops}
    try:
        station, toward = by_name[view.station.casefold()], by_name[view.toward.casefold()]
    except KeyError as e:
        raise ValueError(f"No stop called {e} on {route_id}. Stops: {', '.join(stops)}") from None
    direction = 0 if stops.index(toward) > stops.index(station) else 1

    at_station = {"filter[route]": route_id, "filter[stop]": ids[station]}
    today = service_date(now)

    def schedules(date):
        return _optional(
            fetch_json("schedules", {**at_station, "filter[date]": date.isoformat()}), "schedule"
        )

    predictions, schedule, vehicle_data, alerts = await asyncio.gather(
        fetch_json("predictions", at_station),
        schedules(today),
        _optional(
            fetch_json("vehicles", {"filter[route]": route_id, "include": "stop"}), "trains"
        ),
        _optional(
            fetch_json(
                "alerts",
                {
                    "filter[route]": route_id,
                    "filter[activity]": "BOARD,EXIT,RIDE",
                    "filter[datetime]": "NOW",
                },
            ),
            "alerts",
        ),
    )
    scheduled_items = (schedule or {"data": []})["data"]

    def upcoming(way: int) -> List[Departure]:
        return combine(
            parse_departures(predictions["data"], way, live=True),
            parse_departures(scheduled_items, way, live=False),
            now,
        )

    walk = timedelta(minutes=view.walk_minutes)
    trains = [d for d in upcoming(direction) if d.time - walk >= now + MIN_NOTICE]
    more_today = bool(trains)
    if not trains:
        tomorrow = await schedules(today + timedelta(days=1))
        trains = [
            d for d in parse_departures((tomorrow or {"data": []})["data"], direction, live=False)
            if d.time - walk >= now + MIN_NOTICE
        ]

    def train(departure: Departure) -> Dict[str, Any]:
        entry = {"t": clock(departure.time), "live": departure.live}
        if view.walk_minutes:
            entry["by"] = clock(departure.time - walk)
        return entry

    vehicles = parse_vehicles(vehicle_data, stops, now) if vehicle_data else {}
    result: Dict[str, Any] = {
        "v": "commute",
        "l": route_id,
        "u": clock(now, suffix=True),
        "s": station,
        "to": toward,
        "n": [train(d) for d in trains[1 : LATER_TRAINS + 1]],
        "g": describe_frequency(trains) if more_today else {},
        "a": (
            pick_alert(alerts["data"], route_id, ids[station], direction)
            if alerts
            else {"k": "unknown", "t": "Service status unavailable"}
        ),
    }

    if trains:
        first = trains[0]
        result["h"] = {
            **train(first),
            "ampm": first.time.astimezone().strftime("%p"),
            "k": "next" if more_today else "first",
            "w": describe_train(first, vehicles, stops, station, direction) if more_today else "",
        }
        vehicle = vehicles.get(first.vehicle or "")
        # Before it turns around, a train's crowding is about its previous trip
        if vehicle and vehicle.trip == first.trip and station != stops[0 if direction == 0 else -1]:
            result["c"] = describe_cars(vehicle.cars)

    # Last train tonight
    last = parse_departures(scheduled_items, direction, live=False)[-1:]
    if more_today and last and last[0].time - now <= LAST_TRAIN_NOTICE and last[0].time > now:
        result["e"] = f"Last train {clock(last[0].time, suffix=True)}"

    # The other direction, unless this is the end of the line
    other = upcoming(1 - direction)
    if other:
        end = stops[-1 if direction == 1 else 0]
        result["o"] = {"to": end, "t": [clock(d.time) for d in other[:3]]}

    # Map positions run left to right in the direction of travel, in percent
    if vehicles:
        def percent(position: float) -> float:
            fraction = position / (len(stops) - 1)
            return round(100 * (fraction if direction == 0 else 1 - fraction), 1)

        ours = trains[0].vehicle if trains and more_today else None
        result["m"] = {
            "from": stops[0 if direction == 0 else -1],
            "end": stops[-1 if direction == 0 else 0],
            "n": len(stops),
            "me": percent(stops.index(station)),
            "f": [percent(v.position) for i, v in vehicles.items()
                  if v.direction == direction and i != ours],
            "b": [percent(v.position) for i, v in vehicles.items()
                  if v.direction != direction and i != ours],
        }
        if ours in vehicles:
            mine = vehicles[ours]
            result["m"]["mine"] = percent(mine.position)
            result["m"]["back"] = mine.direction != direction
    return result, more_today
