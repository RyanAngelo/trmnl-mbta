"""Tests for the commute display."""

import json
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

import cli
from src.mbta import commute
from src.mbta.api import MBTAAPIError, service_date
from src.mbta.models import CommuteView, RouteConfig

NOW = datetime(2026, 3, 10, 8, 0).astimezone()
STOPS = ["Oak Grove", "Malden Center", "State", "Forest Hills"]
MORNING = CommuteView(station="Oak Grove", toward="Forest Hills", walk_minutes=15)
EVENING = CommuteView(station="State", toward="Oak Grove", start=time(15))


def item(minutes, direction=0, trip=None, vehicle=None, now=NOW, **attributes):
    when = None if minutes is None else (now + timedelta(minutes=minutes)).isoformat()
    related = {"trip": trip, "vehicle": vehicle}
    return {
        "attributes": {"departure_time": when, "direction_id": direction, **attributes},
        "relationships": {k: {"data": {"id": v} if v else None} for k, v in related.items()},
    }


def vehicle(id, stop, status="STOPPED_AT", direction=0, trip=None, cars=(), age=0, now=NOW):
    return {
        "id": id,
        "attributes": {
            "current_status": status,
            "direction_id": direction,
            "updated_at": (now - timedelta(minutes=age)).isoformat(),
            "carriages": [{"occupancy_status": c} for c in cars],
        },
        "relationships": {
            "stop": {"data": {"id": f"platform-{stop}"}},
            "trip": {"data": {"id": trip} if trip else None},
        },
    }


def alert(effect, severity=3, header="Header", **entity):
    return {
        "attributes": {
            "effect": effect,
            "severity": severity,
            "header": header,
            "informed_entity": [{"route": "Orange", **entity}],
        }
    }


@pytest.fixture
def api(monkeypatch):
    """Fake MBTA API. Values may be exceptions; schedules are keyed by date."""
    data = {"predictions": [], "vehicles": [], "alerts": [], "schedules": {}}

    async def fetch(path, params):
        if path == "stops":
            return {"data": [{"id": f"place-{s}", "attributes": {"name": s}} for s in STOPS]}
        value = data[path]
        if isinstance(value, Exception):
            raise value
        if path == "schedules":
            value = value.get(params["filter[date]"], [])
        included = [
            {"type": "stop", "id": f"platform-{s}", "attributes": {"name": s}} for s in STOPS
        ]
        return {"data": value, "included": included}

    monkeypatch.setattr(commute, "fetch_json", fetch)
    return data


async def build(view=MORNING, now=NOW, views=None):
    return await commute.build_commute(RouteConfig(route_id="Orange", views=views or [view]), now)


async def test_shows_first_train_you_can_walk_to(api):
    api["predictions"] = [item(m) for m in (5, 16, 17, 25, 30, 36, 44)]
    result = await build()
    assert (result["h"]["t"], result["h"]["by"], result["h"]["live"]) == ("8:17", "8:02", True)
    assert [t["t"] for t in result["n"]] == ["8:25", "8:30", "8:36"]
    assert result["n"][0]["by"] == "8:10"


async def test_cancelled_and_terminating_trains_are_skipped(api):
    api["predictions"] = [
        item(20, schedule_relationship="CANCELLED"),
        item(None),
        item(21, direction=1),
        item(30),
    ]
    assert (await build())["h"]["t"] == "8:30"


async def test_timetable_fills_in_after_live_trains_without_repeats(api):
    api["predictions"] = [item(20, trip="a"), item(28, trip="b")]
    api["schedules"]["2026-03-10"] = [
        item(24, trip="x"), item(30, trip="b"), item(40, trip="c"),
    ]
    result = await build()
    assert result["n"] == [
        {"t": "8:28", "live": True, "by": "8:13"},
        {"t": "8:40", "live": False, "by": "8:25"},
    ]


@pytest.mark.parametrize(
    "hour, minute, station",
    [(3, 0, "Oak Grove"), (14, 59, "Oak Grove"), (15, 0, "State"), (0, 30, "State"), (2, 59, "State")],
)
def test_view_depends_on_time_of_day(hour, minute, station):
    now = NOW.replace(hour=hour, minute=minute)
    assert commute.pick_view([EVENING, MORNING], now).station == station


async def test_after_last_train_shows_tomorrow_morning(api):
    now = NOW.replace(hour=23, minute=50)
    first = NOW.replace(hour=5, minute=15) + timedelta(days=1)
    api["schedules"]["2026-03-11"] = [item((first - now).total_seconds() / 60, now=now)]
    result = await build(now=now, views=[MORNING, EVENING])
    assert (result["s"], result["h"]["k"], result["h"]["t"]) == ("Oak Grove", "first", "5:15")
    assert result["h"]["by"] == "5:00"


async def test_last_train_is_announced_late_only(api):
    late = NOW.replace(hour=23)
    api["schedules"]["2026-03-10"] = [item(30, now=late), item(90, now=late)]
    assert (await build(now=late))["e"] == "Last train 12:30 AM"
    assert "e" not in await build(now=NOW)


def test_service_date_runs_past_midnight():
    assert service_date(datetime(2026, 3, 11, 2, 59)).isoformat() == "2026-03-10"
    assert service_date(datetime(2026, 3, 11, 3, 0)).isoformat() == "2026-03-11"


@pytest.mark.parametrize(
    "minutes, expected",
    [
        ([20, 26, 32, 38], {"t": "About every 6 min", "warn": False}),
        ([20, 26, 42, 48, 54], {"t": "16 min gap after the 8:26", "warn": True}),
        ([20, 25, 31, 34, 35, 36], {"t": "About every 3 min", "warn": False}),  # bunched
        ([20, 26], {}),
    ],
)
async def test_frequency(api, minutes, expected):
    api["predictions"] = [item(m) for m in minutes]
    assert (await build())["g"] == expected


async def test_map_and_train_turning_around(api):
    api["predictions"] = [item(20, trip="next", vehicle="v1")]
    api["vehicles"] = [
        vehicle("v1", "Malden Center", direction=1, trip="previous", cars=["FULL"]),
        vehicle("v2", "State", "IN_TRANSIT_TO"),
        vehicle("v3", "State", direction=1),
        vehicle("old", "State", age=11),
    ]
    result = await build()
    assert result["h"]["w"] == "Train is at Malden Center, 1 stop away"
    assert result["m"] == {
        "from": "Oak Grove", "end": "Forest Hills", "n": 4, "me": 0.0,
        "f": [50.0], "b": [66.7], "mine": 33.3, "back": True,
    }
    assert "c" not in result  # that crowding is about the previous trip


async def test_evening_map_is_flipped_and_shows_crowding(api):
    api["predictions"] = [item(9, 1, "t", "v"), item(12, 0)]
    full, seats = "STANDING_ROOM_ONLY", "MANY_SEATS_AVAILABLE"
    api["vehicles"] = [
        vehicle("v", "Forest Hills", direction=1, trip="t", cars=[full] * 4 + [seats] * 2)
    ]
    result = await build(EVENING)
    assert "by" not in result["h"]
    assert (result["m"]["from"], result["m"]["mine"], result["m"]["me"]) == ("Forest Hills", 0, 33.3)
    assert result["c"] == {"l": [3, 3, 3, 3, 1, 1], "tip": "Most room at the back"}
    assert result["o"] == {"to": "Forest Hills", "t": ["8:12"]}


@pytest.mark.parametrize(
    "alerts, kind, text",
    [
        ([], "ok", "Normal service"),
        ([alert("NOTICE"), alert("STATION_ISSUE")], "ok", "Normal service"),
        ([alert("DELAY", direction_id=1)], "ok", "Normal service"),
        ([alert("DELAY", header="Slow")], "minor", "Slow"),
        ([alert("DELAY", 9, "Very slow")], "major", "Very slow"),
        ([alert("DELAY", 5), alert("SHUTTLE", 4, "Buses")], "major", "Buses"),
        ([alert("STATION_CLOSURE", 7, "Shut", stop="place-State")], "minor", "Shut"),
        ([alert("STATION_CLOSURE", 7, "Shut", stop="place-Oak Grove")], "major", "Shut"),
    ],
)
async def test_alerts(api, alerts, kind, text):
    api["alerts"] = alerts
    result = (await build())["a"]
    assert (result["k"], result["t"]) == (kind, text)


async def test_extras_can_fail_without_claiming_normal_service(api):
    api["predictions"] = [item(20, vehicle="v")]
    api["alerts"] = api["vehicles"] = api["schedules"] = MBTAAPIError("down")
    result = await build()
    assert result["h"]["t"] == "8:20"
    assert result["a"]["k"] == "unknown"
    assert "m" not in result


async def test_failed_predictions_raise(api):
    api["predictions"] = MBTAAPIError("down")
    with pytest.raises(MBTAAPIError):
        await build()


async def test_unknown_station_lists_the_choices(api):
    with pytest.raises(ValueError, match="Malden Center"):
        await build(CommuteView(station="Nowhere", toward="State"))


async def test_payload_fits_trmnl_limit(api):
    api["predictions"] = [item(20 + 5 * i, i % 2, f"t{i}", f"v{i}") for i in range(30)]
    api["vehicles"] = [vehicle(f"v{i}", "State", direction=i % 2) for i in range(40)]
    api["alerts"] = [alert("SHUTTLE", 9, "x" * 2000)]
    assert len(json.dumps({"merge_variables": await build()})) < 5000


@pytest.mark.parametrize("route", ["Red", "66"])
def test_views_reject_branching_and_bus_routes(route):
    with pytest.raises(ValidationError):
        RouteConfig(route_id=route, views=[MORNING])


async def test_cli_sends_commute_only_when_changed(monkeypatch):
    config = RouteConfig(route_id="Orange", views=[MORNING])
    monkeypatch.setattr(cli, "_last_commute", None)
    monkeypatch.setattr(cli, "safe_load_config", lambda: config)
    base = {"s": "Oak Grove", "to": "Forest Hills"}
    monkeypatch.setattr(
        cli, "build_commute", AsyncMock(side_effect=[{**base, "u": str(i)} for i in range(3)])
    )
    send = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(cli, "send_to_trmnl", send)
    assert [await cli.run_once() for _ in range(3)] == [False, True, True]
    assert send.await_count == 2


def test_config_with_views_survives_saving():
    from mbta import config

    config.safe_save_config(config.RouteConfig(route_id="Orange", views=[EVENING.model_dump()]))
    assert config.safe_load_config().views[0].start == time(15)
