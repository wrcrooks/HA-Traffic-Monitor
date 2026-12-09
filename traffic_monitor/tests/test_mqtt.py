from __future__ import annotations

import asyncio
import json

import pytest

from app.models import RouteAlternative, RouteSummary, Route
from app.mqtt import (
    MqttConfig,
    MqttPublisher,
    availability_topic,
    build_discovery_config,
    build_extra_discovery_config,
    build_hub_discovery_config,
    build_state_payload,
    build_usage_payload,
    command_topic,
    discovery_topic,
    hub_discovery_topic,
    parse_command_topic,
    polling_state_topic,
    state_topic,
    usage_state_topic,
)

ROUTE = Route(
    id="commute",
    name="My Commute",
    origin_address="Decker Farms, Magnolia, TX 77355",
    destination_address="22777 Springwoods Village Pkwy, Spring, TX 77389",
    avoid_tolls=False,
)

ROUTE_2 = Route(
    id="errand",
    name="Errand Run",
    origin_address="123 Main St",
    destination_address="456 Oak Ave",
)

ALTERNATIVE = RouteAlternative(
    index=0,
    summary=RouteSummary(
        duration_seconds=1702,
        duration_typical_seconds=1535,
        incident_delay_seconds=0,
        length_meters=33370,
    ),
)


# -- pure builders -----------------------------------------------------------


def test_build_state_payload_metric_units():
    payload = build_state_payload(ROUTE, ALTERNATIVE, "metric")
    assert payload["duration_minutes"] == pytest.approx(28.4, abs=0.05)
    assert payload["duration_typical_minutes"] == pytest.approx(25.6, abs=0.05)
    assert payload["delay_minutes"] == pytest.approx(2.8, abs=0.05)
    assert payload["distance"] == pytest.approx(33.4, abs=0.05)  # km, rounded to 1dp
    assert payload["traffic_level"] == "light"
    assert payload["route_name"] == "My Commute"
    assert payload["avoid_tolls"] is False
    assert payload["stale"] is False
    assert payload["in_active_window"] is True


def test_build_state_payload_imperial_units():
    payload = build_state_payload(ROUTE, ALTERNATIVE, "imperial")
    assert payload["distance"] == pytest.approx(20.7, abs=0.05)  # miles, rounded to 1dp


def test_build_state_payload_stale_and_window_flags():
    payload = build_state_payload(ROUTE, ALTERNATIVE, "metric", stale=True, in_active_window=False)
    assert payload["stale"] is True
    assert payload["in_active_window"] is False


def test_build_discovery_config_duration_carries_shared_attributes():
    config = build_discovery_config(ROUTE, "duration", "metric")
    assert config["unique_id"] == "traffic_monitor_commute_duration"
    assert config["state_topic"] == state_topic("commute")
    assert config["value_template"] == "{{ value_json.duration_minutes }}"
    assert config["device_class"] == "duration"
    assert config["unit_of_measurement"] == "min"
    assert config["availability_topic"] == availability_topic()
    assert config["device"]["identifiers"] == ["traffic_monitor_commute"]
    assert "json_attributes_topic" in config
    assert "stale" in config["json_attributes_template"]
    assert "in_active_window" in config["json_attributes_template"]


def test_build_discovery_config_other_metrics_skip_shared_attributes():
    config = build_discovery_config(ROUTE, "delay", "metric")
    assert "json_attributes_topic" not in config


def test_build_discovery_config_distance_unit_follows_unit_system():
    assert build_discovery_config(ROUTE, "distance", "metric")["unit_of_measurement"] == "km"
    assert build_discovery_config(ROUTE, "distance", "imperial")["unit_of_measurement"] == "mi"


def test_build_discovery_config_traffic_level_is_enum_with_options():
    config = build_discovery_config(ROUTE, "traffic_level", "metric")
    assert config["device_class"] == "enum"
    assert set(config["options"]) == {"free_flow", "light", "moderate", "heavy"}


def test_two_routes_get_distinct_topics_and_devices():
    a = build_discovery_config(ROUTE, "duration", "metric")
    b = build_discovery_config(ROUTE_2, "duration", "metric")
    assert a["unique_id"] != b["unique_id"]
    assert a["state_topic"] != b["state_topic"]
    assert a["device"]["identifiers"] != b["device"]["identifiers"]


# -- MqttPublisher, against a fake client (no real broker needed) ------------


class _Msg:
    def __init__(self, topic: str, payload: bytes) -> None:
        self.topic = topic
        self.payload = payload


class FakeMqttClient:
    def __init__(self) -> None:
        self.published: list[tuple[str, str, bool]] = []
        self.subscribed: list[str] = []
        self.inbox: asyncio.Queue[_Msg] = asyncio.Queue()

    async def subscribe(self, topic: str, **kwargs) -> None:
        self.subscribed.append(topic)

    @property
    def messages(self):
        async def gen():
            while True:
                yield await self.inbox.get()

        return gen()

    async def __aenter__(self) -> "FakeMqttClient":
        return self

    async def __aexit__(self, *exc_info) -> bool:
        return False

    async def publish(self, topic: str, payload=None, retain: bool = False, **kwargs) -> None:
        self.published.append((topic, payload, retain))


async def test_run_publishes_availability_then_calls_on_connect_then_offline_on_stop():
    fake_client = FakeMqttClient()
    publisher = MqttPublisher(MqttConfig(host="broker"), client_factory=lambda: fake_client)
    stop_event = asyncio.Event()
    on_connect_calls = []

    async def on_connect():
        on_connect_calls.append(True)
        await publisher.publish_discovery([ROUTE])

    task = asyncio.create_task(publisher.run(stop_event, on_connect=on_connect))
    await asyncio.sleep(0.01)  # let run() connect and call on_connect before we stop it
    stop_event.set()
    await asyncio.wait_for(task, timeout=1)

    assert on_connect_calls == [True]
    topics_in_order = [t for t, _, _ in fake_client.published]
    assert topics_in_order[0] == availability_topic()
    assert fake_client.published[0][1] == "online"
    assert fake_client.published[0][2] is True  # retained

    assert discovery_topic("commute", "duration") in topics_in_order
    assert discovery_topic("commute", "traffic_level") in topics_in_order
    for topic, payload, retain in fake_client.published[1:-1]:
        assert retain is True
        if topic == polling_state_topic("commute"):
            assert payload == "ON"  # switch state is a plain ON/OFF, not JSON
        else:
            json.loads(payload)  # must be valid JSON

    assert topics_in_order[-1] == availability_topic()
    assert fake_client.published[-1][1] == "offline"


async def test_publish_discovery_for_two_routes_is_independent():
    fake_client = FakeMqttClient()
    publisher = MqttPublisher(MqttConfig(host="broker"), client_factory=lambda: fake_client)
    publisher._client = fake_client

    await publisher.publish_discovery([ROUTE, ROUTE_2])

    topics = {t for t, _, _ in fake_client.published}
    assert discovery_topic("commute", "duration") in topics
    assert discovery_topic("errand", "duration") in topics
    # per route: 7 sensors + 2 binary_sensors + button + switch + switch state
    assert len(fake_client.published) == 24


async def test_clear_route_publishes_empty_retained_payloads():
    fake_client = FakeMqttClient()
    publisher = MqttPublisher(MqttConfig(host="broker"), client_factory=lambda: fake_client)
    publisher._client = fake_client

    await publisher.clear_route(ROUTE)

    assert len(fake_client.published) == 13  # 11 discovery configs + state + switch state
    for topic, payload, retain in fake_client.published:
        assert payload == ""
        assert retain is True
    topics = {t for t, _, _ in fake_client.published}
    assert state_topic("commute") in topics
    assert discovery_topic("commute", "eta") in topics
    assert discovery_topic("commute", "polling", "switch") in topics
    assert discovery_topic("commute", "refresh", "button") in topics
    assert polling_state_topic("commute") in topics


async def test_publish_state_sends_retained_json_to_state_topic():
    fake_client = FakeMqttClient()
    publisher = MqttPublisher(MqttConfig(host="broker"), client_factory=lambda: fake_client)
    publisher._client = fake_client  # simulate an already-connected publisher

    await publisher.publish_state(ROUTE, ALTERNATIVE)

    assert len(fake_client.published) == 1
    topic, payload, retain = fake_client.published[0]
    assert topic == state_topic("commute")
    assert retain is True
    body = json.loads(payload)
    assert body["duration_minutes"] == pytest.approx(28.4, abs=0.05)


async def test_publish_state_without_connection_does_not_raise():
    publisher = MqttPublisher(MqttConfig(host="broker"), client_factory=FakeMqttClient)
    # never connected -- publisher._client stays None
    await publisher.publish_state(ROUTE, ALTERNATIVE)  # should log and return, not raise


# -- last_state cache (backs the M4 ingress UI's /api/routes/status) --------


async def test_publish_state_caches_last_state(tmp_path):
    fake_client = FakeMqttClient()
    publisher = MqttPublisher(MqttConfig(host="broker"), client_factory=lambda: fake_client)
    publisher._client = fake_client

    assert publisher.last_state("commute") is None
    assert publisher.all_last_state() == {}

    await publisher.publish_state(ROUTE, ALTERNATIVE, stale=True, in_active_window=False)

    cached = publisher.last_state("commute")
    assert cached is not None
    assert cached["duration_minutes"] == pytest.approx(28.4, abs=0.05)
    assert cached["stale"] is True
    assert cached["in_active_window"] is False
    assert publisher.all_last_state() == {"commute": cached}


async def test_clear_route_removes_it_from_last_state():
    fake_client = FakeMqttClient()
    publisher = MqttPublisher(MqttConfig(host="broker"), client_factory=lambda: fake_client)
    publisher._client = fake_client
    await publisher.publish_state(ROUTE, ALTERNATIVE)
    assert publisher.last_state("commute") is not None

    await publisher.clear_route(ROUTE)

    assert publisher.last_state("commute") is None
    assert publisher.all_last_state() == {}


# -- automation entities ---------------------------------------------------


def test_route_device_links_to_hub():
    config = build_discovery_config(ROUTE, "duration", "metric")
    assert config["device"]["via_device"] == "traffic_monitor_hub"


def test_stale_and_window_binary_sensors_read_the_route_state_topic():
    stale = build_extra_discovery_config(ROUTE, "stale")
    window = build_extra_discovery_config(ROUTE, "in_active_window")
    assert stale["state_topic"] == state_topic("commute")
    assert stale["device_class"] == "problem"
    assert window["state_topic"] == state_topic("commute")
    assert stale["unique_id"] != window["unique_id"]


def test_refresh_button_and_polling_switch_have_command_topics():
    button = build_extra_discovery_config(ROUTE, "refresh")
    switch = build_extra_discovery_config(ROUTE, "polling")
    assert button["command_topic"] == command_topic("commute", "refresh")
    assert "state_topic" not in button
    assert switch["command_topic"] == command_topic("commute", "polling")
    assert switch["state_topic"] == polling_state_topic("commute")


def test_parse_command_topic():
    assert parse_command_topic("traffic_monitor/commute/refresh/set") == ("commute", "refresh")
    assert parse_command_topic("traffic_monitor/commute/state") is None
    assert parse_command_topic("homeassistant/status") is None


def test_hub_discovery_and_usage_payload(tmp_path):
    from app.budget import BudgetGuard

    cfg = build_hub_discovery_config("api_requests_remaining")
    assert cfg["state_topic"] == usage_state_topic()
    assert cfg["device"]["identifiers"] == ["traffic_monitor_hub"]
    assert cfg["entity_category"] == "diagnostic"

    budget = BudgetGuard(path=tmp_path / "usage.json", monthly_limit=10)
    budget.record(9)
    payload = build_usage_payload(budget)
    assert payload == {"used": 9, "remaining": 1, "monthly_limit": 10, "warning": True, "exhausted": False}


async def test_publish_hub_publishes_configs_and_usage(tmp_path):
    from app.budget import BudgetGuard

    fake_client = FakeMqttClient()
    publisher = MqttPublisher(MqttConfig(host="broker"), client_factory=lambda: fake_client)
    publisher._client = fake_client

    await publisher.publish_hub(BudgetGuard(path=tmp_path / "usage.json"))

    topics = [t for t, _, _ in fake_client.published]
    assert hub_discovery_topic("api_requests_remaining", "sensor") in topics
    assert hub_discovery_topic("api_budget_warning", "binary_sensor") in topics
    assert topics[-1] == usage_state_topic()


async def test_run_subscribes_and_dispatches_commands_and_ha_birth():
    fake_client = FakeMqttClient()
    commands = []
    connects = []

    async def on_command(route_id, command, payload):
        commands.append((route_id, command, payload))

    async def on_connect():
        connects.append(True)

    publisher = MqttPublisher(MqttConfig(host="broker"), client_factory=lambda: fake_client, on_command=on_command)
    stop_event = asyncio.Event()
    task = asyncio.create_task(publisher.run(stop_event, on_connect=on_connect))
    await asyncio.sleep(0.01)

    assert "traffic_monitor/+/refresh/set" in fake_client.subscribed
    assert "traffic_monitor/+/polling/set" in fake_client.subscribed
    assert "homeassistant/status" in fake_client.subscribed

    await fake_client.inbox.put(_Msg("traffic_monitor/commute/refresh/set", b"PRESS"))
    await fake_client.inbox.put(_Msg("traffic_monitor/commute/polling/set", b"OFF"))
    await fake_client.inbox.put(_Msg("homeassistant/status", b"online"))
    await asyncio.sleep(0.01)

    stop_event.set()
    await asyncio.wait_for(task, timeout=1)

    assert commands == [("commute", "refresh", "PRESS"), ("commute", "polling", "OFF")]
    assert len(connects) == 2  # initial connect + HA birth message


async def test_command_handler_error_does_not_kill_listener():
    fake_client = FakeMqttClient()
    seen = []

    async def on_command(route_id, command, payload):
        seen.append(command)
        if command == "refresh":
            raise RuntimeError("boom")

    publisher = MqttPublisher(MqttConfig(host="broker"), client_factory=lambda: fake_client, on_command=on_command)
    stop_event = asyncio.Event()
    task = asyncio.create_task(publisher.run(stop_event))
    await asyncio.sleep(0.01)
    await fake_client.inbox.put(_Msg("traffic_monitor/r/refresh/set", b"PRESS"))
    await fake_client.inbox.put(_Msg("traffic_monitor/r/polling/set", b"ON"))
    await asyncio.sleep(0.01)
    stop_event.set()
    await asyncio.wait_for(task, timeout=1)

    assert seen == ["refresh", "polling"]


async def test_mark_stale_republishes_cached_state_once():
    fake_client = FakeMqttClient()
    publisher = MqttPublisher(MqttConfig(host="broker"), client_factory=lambda: fake_client)
    publisher._client = fake_client
    await publisher.publish_state(ROUTE, ALTERNATIVE)

    await publisher.mark_stale("commute")
    await publisher.mark_stale("commute")  # already stale -- no second publish
    await publisher.mark_stale("unknown")  # nothing cached -- no-op

    assert len(fake_client.published) == 2
    assert json.loads(fake_client.published[-1][1])["stale"] is True
    assert publisher.last_state("commute")["stale"] is True
