"""Regression tests for bugs that put wrong or missing data on the display."""

import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

import cli
from src.mbta import display
from src.mbta.models import Prediction, RouteConfig

NOW = datetime(2026, 3, 10, 12, 0)


def at(hour, minute, days=0):
    """Timezone-aware ISO time relative to the day of NOW."""
    dt = NOW.replace(hour=hour, minute=minute) + timedelta(days=days)
    return dt.astimezone().isoformat()


def prediction(time, route_id="Red", direction_id=0):
    return Prediction(
        route_id=route_id,
        stop_id="stop",
        arrival_time=time,
        departure_time=time,
        direction_id=direction_id,
        status=None,
    )


def schedule(time, direction_id=0):
    return {
        "attributes": {"departure_time": time, "direction_id": direction_id},
        "relationships": {"stop": {"data": {"id": "stop"}}},
    }


@pytest.fixture
def set_now(monkeypatch):
    def _set(now):
        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now

        monkeypatch.setattr(display, "datetime", FixedDatetime)

    return _set


@pytest.fixture
def schedules(monkeypatch, set_now):
    """Isolate process_predictions from the network and clock; returns the schedules mock."""
    set_now(NOW)
    mock = AsyncMock(return_value=[])
    monkeypatch.setattr(display, "get_scheduled_times", mock)
    monkeypatch.setattr(display, "get_stop_info", AsyncMock(return_value="Test Stop"))
    monkeypatch.setattr(display, "get_bus_stop_order", AsyncMock(return_value=["Test Stop"]))
    monkeypatch.setattr(display, "_stop_info_cache", {"stop": "Test Stop"})
    monkeypatch.setattr(
        display, "STOP_ORDER", {"Red": ["Test Stop"], "Orange": ["Orange Stop"]}
    )
    return mock


# 1. Missing schedules must not break the update


async def test_empty_schedule_still_shows_predictions(schedules):
    stops, _ = await display.process_predictions([prediction(at(12, 5))], "Red")
    assert stops["stop_0"] == {"inbound": ["12:05 PM"], "outbound": []}


@pytest.mark.parametrize("error", [aiohttp.ClientError("down"), asyncio.TimeoutError()])
async def test_schedule_request_failure_still_shows_predictions(schedules, error):
    schedules.side_effect = error
    stops, _ = await display.process_predictions([prediction(at(12, 5))], "Red")
    assert stops["stop_0"]["inbound"] == ["12:05 PM"]


async def test_scheduled_stop_lookup_failure_does_not_crash(schedules, monkeypatch):
    schedules.return_value = [schedule(at(12, 20))]
    monkeypatch.setattr(display, "get_stop_info", AsyncMock(side_effect=asyncio.TimeoutError()))
    stops, _ = await display.process_predictions([prediction(at(12, 5))], "Red")
    assert stops["stop_0"]["inbound"] == ["12:05 PM", "12:20 PM*"]


async def test_trains_ending_here_are_not_departures(schedules):
    arriving = prediction(at(12, 5))
    arriving.departure_time = None
    stops, _ = await display.process_predictions([arriving], "Red")
    assert stops["stop_0"]["inbound"] == []


# 2. Undelivered updates must be retried


@pytest.fixture
def run_cli(monkeypatch):
    """Patch the CLI's inputs; returns the update_trmnl_display mock."""
    monkeypatch.setattr(cli, "_last_prediction_hash", None)
    monkeypatch.setattr(cli, "safe_load_config", lambda: RouteConfig(route_id="Red"))
    monkeypatch.setattr(cli, "fetch_predictions", AsyncMock(return_value=[prediction(at(12, 5))]))
    monkeypatch.setattr(cli, "process_predictions", AsyncMock(return_value=({}, {})))
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(cli, "update_trmnl_display", send)
    return send


async def test_undelivered_update_is_retried_until_sent(run_cli, capsys):
    run_cli.side_effect = [False, True]
    assert await cli.run_once() is False
    assert "Update complete" not in capsys.readouterr().out
    assert await cli.run_once() is True
    assert "Update complete" in capsys.readouterr().out
    assert await cli.run_once() is True  # unchanged, so nothing is sent
    assert run_cli.await_count == 2


async def test_update_is_retried_after_exception(run_cli):
    run_cli.side_effect = [RuntimeError("boom"), True]
    assert await cli.run_once() is False
    assert await cli.run_once() is True
    assert run_cli.await_count == 2


@pytest.mark.parametrize("delivered, exit_code", [(True, None), (False, 1)])
async def test_once_exit_code_reflects_delivery(run_cli, monkeypatch, delivered, exit_code):
    run_cli.return_value = delivered
    monkeypatch.setattr("sys.argv", ["cli.py", "--once"])
    if exit_code is None:
        await cli.main()
    else:
        with pytest.raises(SystemExit) as exc:
            await cli.main()
        assert exc.value.code == exit_code


@pytest.mark.parametrize("status, delivered", [(200, True), (429, False), (500, False)])
async def test_update_trmnl_display_reports_delivery(monkeypatch, status, delivered):
    monkeypatch.setattr(display, "TRMNL_WEBHOOK_URL", "https://trmnl.example/hook")
    monkeypatch.setattr(display, "DEBUG_MODE", False)
    monkeypatch.setattr(display, "_rate_limiter", display.TRMNLRateLimiter())
    response = AsyncMock(status=status, headers={})
    post = Mock()
    post.return_value.__aenter__ = AsyncMock(return_value=response)
    post.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr("aiohttp.ClientSession.post", post)

    assert await display.update_trmnl_display("Red", "12:00 PM", {}, {}) is delivered
    if delivered:
        # A second update straight away is held back by our own rate limiter
        assert await display.update_trmnl_display("Red", "12:00 PM", {}, {}) is False
        assert post.call_count == 1


# 3. The configured route is used when there are no predictions


async def test_no_predictions_uses_requested_route(schedules):
    _, names = await display.process_predictions([], "Red")
    assert names == {"stop_0": "Test Stop"}
    schedules.assert_awaited_once_with("Red")


async def test_no_predictions_falls_back_to_configured_route(schedules, monkeypatch):
    monkeypatch.setattr(display, "safe_load_config", lambda: RouteConfig(route_id="Red"))
    _, names = await display.process_predictions([])
    assert names == {"stop_0": "Test Stop"}


async def test_cli_passes_configured_route(run_cli):
    await cli.update_display([])
    cli.process_predictions.assert_awaited_once_with([], "Red", [])


async def test_prediction_outage_leaves_display_alone(run_cli, monkeypatch):
    monkeypatch.undo()
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(cli, "safe_load_config", lambda: RouteConfig(route_id="Red"))
    monkeypatch.setattr(cli, "update_trmnl_display", send)
    get = Mock()
    get.return_value.__aenter__ = AsyncMock(return_value=AsyncMock(status=503))
    get.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr("aiohttp.ClientSession.get", get)

    assert await cli.run_once() is False
    get.assert_called_once()
    send.assert_not_awaited()


# 4. Bus directions are 0 = outbound, 1 = inbound; subway columns are unchanged


@pytest.mark.parametrize(
    "route_id, zero, one", [("66", "outbound", "inbound"), ("Red", "inbound", "outbound")]
)
async def test_direction_mapping(schedules, route_id, zero, one):
    schedules.return_value = [schedule(at(12, 30), 0), schedule(at(12, 40), 1)]
    predictions = [prediction(at(12, 5), route_id, 0), prediction(at(12, 10), route_id, 1)]
    stops, _ = await display.process_predictions(predictions, route_id)
    assert stops["stop_0"][zero] == ["12:05 PM", "12:30 PM*"]
    assert stops["stop_0"][one] == ["12:10 PM", "12:40 PM*"]


# 5. Trips after midnight are kept, in order


async def test_predictions_after_midnight_are_shown(schedules, set_now):
    set_now(NOW.replace(hour=23, minute=50))
    schedules.return_value = [
        schedule(at(5, 0)),  # first trip of the service day, long gone
        schedule(at(0, 20, days=1)),
    ]
    predictions = [prediction(at(0, 5, days=1)), prediction(at(23, 55)), prediction(at(23, 45))]
    stops, _ = await display.process_predictions(predictions, "Red")
    assert stops["stop_0"]["inbound"] == ["11:55 PM", "12:05 AM", "12:20 AM*"]


# Chosen stops


ROUTE_STOPS = ["Oak Grove", "Haymarket", "State", "Chinatown", "Forest Hills"]


@pytest.mark.parametrize(
    "wanted, expected",
    [
        (["Forest Hills", "Oak Grove"], ["Forest Hills", "Oak Grove"]),
        (["state", " Chinatown ", "State"], ["State", "Chinatown"]),
        (["State", "Nowhere"], ["State"]),
        (["Nowhere"], ROUTE_STOPS),
    ],
)
def test_select_stops(wanted, expected):
    assert display.select_stops(ROUTE_STOPS, wanted) == expected


async def test_stop_beyond_the_first_twelve_can_be_shown(schedules, monkeypatch):
    route = [f"Stop {i}" for i in range(19)] + ["Test Stop"]
    monkeypatch.setattr(display, "STOP_ORDER", {"Red": route})
    stops, names = await display.process_predictions(
        [prediction(at(12, 5))], "Red", ["Stop 0", "Test Stop"]
    )
    assert names == {"stop_0": "Stop 0", "stop_1": "Test Stop"}
    assert stops["stop_1"]["inbound"] == ["12:05 PM"]


async def test_cli_passes_chosen_stops(run_cli, monkeypatch):
    config = RouteConfig(route_id="Red", stops=["Alewife"])
    monkeypatch.setattr(cli, "safe_load_config", lambda: config)
    await cli.update_display([])
    cli.process_predictions.assert_awaited_once_with([], "Red", ["Alewife"])


@pytest.mark.parametrize("route, stops", [("Blue", []), ("Orange", ["State"])])
async def test_route_override_clears_stops_only_when_route_changes(monkeypatch, route, stops):
    from mbta import config

    config.CONFIG_FILE.write_text(json.dumps({"route_id": "Orange", "stops": ["State"]}))
    monkeypatch.setattr(cli, "run_once", AsyncMock(return_value=True))
    monkeypatch.setattr("sys.argv", ["cli.py", "--once", "--route", route])
    await cli.main()
    assert json.loads(config.CONFIG_FILE.read_text()) == {
        "route_id": route, "stops": stops, "views": []
    }


async def test_predictions_request_is_not_truncated(monkeypatch):
    from src.mbta.api import fetch_predictions

    response = AsyncMock(status=200)
    response.json.return_value = {"data": []}
    get = Mock()
    get.return_value.__aenter__ = AsyncMock(return_value=response)
    get.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr("aiohttp.ClientSession.get", get)

    await fetch_predictions("Orange")
    assert "page[limit]" not in get.call_args.kwargs["params"]


# Rate limiting


@pytest.mark.parametrize("retry_after, wait", [(None, 300), ("30", 300), ("900", 900)])
def test_rejected_update_backs_off(set_now, retry_after, wait):
    set_now(NOW)
    limiter = display.TRMNLRateLimiter()
    limiter.back_off(retry_after)
    set_now(NOW + timedelta(seconds=wait - 1))
    assert not limiter.can_update()
    set_now(NOW + timedelta(seconds=wait))
    assert limiter.can_update()


def test_interval_is_kept_across_the_hour(set_now):
    set_now(NOW.replace(minute=59))
    limiter = display.TRMNLRateLimiter()
    limiter.record_update()
    set_now(NOW.replace(hour=13, minute=1))
    assert not limiter.can_update()
    set_now(NOW.replace(hour=13, minute=4))
    assert limiter.can_update()


async def test_cycle_is_skipped_while_waiting(run_cli, monkeypatch):
    monkeypatch.setattr(cli, "get_rate_limit_status", lambda: {"can_update": False})
    assert await cli.run_once() is False
    cli.fetch_predictions.assert_not_awaited()


@pytest.mark.parametrize("success", [True, False])
async def test_heartbeat_marks_only_successful_cycles(monkeypatch, tmp_path, success):
    heartbeat = tmp_path / "heartbeat"
    monkeypatch.setattr(cli, "HEARTBEAT_FILE", heartbeat)
    monkeypatch.setattr(cli, "run_once", AsyncMock(return_value=success))
    monkeypatch.setattr(cli.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await cli.update_loop()
    assert heartbeat.exists() is success
