"""
MQTT Discovery publisher (ROADMAP.md section 4).

Split deliberately into pure payload/topic builders (fully unit-testable
without a broker) and MqttPublisher, which owns one long-lived connection
for the add-on's lifetime and reconnects with backoff on failure.

Availability is a single shared topic with a Last Will, so entities go
`unavailable` rather than silently stale if the add-on dies uncleanly.
Only the `duration` sensor carries the shared route attributes
(route_name/origin/destination/avoid_tolls/last_updated/stale/
in_active_window) -- the other metrics on the same device would just be
duplicating them.

Discovery configs and state are published per-route rather than all at
once, since M3 adds/removes routes dynamically at runtime (see
manager.py) -- routes.json isn't a fixed set decided at startup anymore.

Beyond the read-only sensors, each route also gets entities meant for
automations: `binary_sensor`s for stale / in-active-window (attributes are
awkward to trigger on), a `button` to force an immediate refresh, and a
`switch` to enable/disable polling. Those last two are *commands*, so the
publisher also subscribes to their command topics and hands each message
to an `on_command` callback (RouteManager.on_mqtt_command). An add-on-wide
"hub" device carries the API budget diagnostics; every route device links
to it with `via_device`.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable

import aiomqtt

from app.models import Route, RouteAlternative

logger = logging.getLogger("traffic_monitor.mqtt")

DISCOVERY_PREFIX = "homeassistant"
HA_STATUS_TOPIC = f"{DISCOVERY_PREFIX}/status"
HUB_ID = "traffic_monitor_hub"

# Commands accepted on traffic_monitor/<route_id>/<command>/set
COMMAND_REFRESH = "refresh"
COMMAND_POLLING = "polling"

_DISTANCE_UNITS = {"metric": "km", "imperial": "mi"}

# metric -> discovery config fields
_METRICS: dict[str, dict] = {
    "duration": {
        "name": "Duration",
        "device_class": "duration",
        "unit_of_measurement": "min",
        "state_class": "measurement",
        "icon": "mdi:car-clock",
    },
    "duration_typical": {
        "name": "Typical Duration",
        "device_class": "duration",
        "unit_of_measurement": "min",
        "state_class": "measurement",
        "icon": "mdi:car-clock",
    },
    "delay": {
        "name": "Delay",
        "device_class": "duration",
        "unit_of_measurement": "min",
        "state_class": "measurement",
        "icon": "mdi:traffic-cone",
    },
    "incident_delay": {
        "name": "Incident Delay",
        "device_class": "duration",
        "unit_of_measurement": "min",
        "state_class": "measurement",
        "icon": "mdi:alert-octagon-outline",
    },
    "distance": {
        "name": "Distance",
        "device_class": "distance",
        "state_class": "measurement",
        "icon": "mdi:map-marker-distance",
    },
    "eta": {
        "name": "ETA",
        "device_class": "timestamp",
        "icon": "mdi:clock-check-outline",
    },
    "traffic_level": {
        "name": "Traffic Level",
        "device_class": "enum",
        "options": ["free_flow", "light", "moderate", "heavy"],
        "icon": "mdi:car-traffic-light",
    },
}

_VALUE_KEYS = {
    "duration": "duration_minutes",
    "duration_typical": "duration_typical_minutes",
    "delay": "delay_minutes",
    "incident_delay": "incident_delay_minutes",
    "distance": "distance",
    "eta": "eta",
    "traffic_level": "traffic_level",
}

# Per-route entities that aren't plain sensors: object_id -> (component, spec).
# `stale`/`in_active_window` duplicate attributes of the Duration sensor on
# purpose -- HA automations can trigger on an entity's state far more
# cleanly than on an attribute.
_ROUTE_EXTRAS: dict[str, tuple[str, dict]] = {
    "stale": (
        "binary_sensor",
        {
            "name": "Stale",
            "device_class": "problem",
            "entity_category": "diagnostic",
            "value_template": "{{ 'ON' if value_json.stale else 'OFF' }}",
        },
    ),
    "in_active_window": (
        "binary_sensor",
        {
            "name": "In Active Window",
            "icon": "mdi:calendar-clock",
            "value_template": "{{ 'ON' if value_json.in_active_window else 'OFF' }}",
        },
    ),
    "refresh": (
        "button",
        {
            "name": "Refresh",
            "icon": "mdi:refresh",
            "payload_press": "PRESS",
        },
    ),
    "polling": (
        "switch",
        {
            "name": "Polling",
            "icon": "mdi:car-connected",
            "entity_category": "config",
            "payload_on": "ON",
            "payload_off": "OFF",
        },
    ),
}

# Add-on-wide diagnostics on the hub device: object_id -> (component, spec)
_HUB_ENTITIES: dict[str, tuple[str, dict]] = {
    "api_requests_used": (
        "sensor",
        {
            "name": "API Requests Used (30d)",
            "icon": "mdi:counter",
            "state_class": "measurement",
            "unit_of_measurement": "requests",
            "entity_category": "diagnostic",
            "value_template": "{{ value_json.used }}",
        },
    ),
    "api_requests_remaining": (
        "sensor",
        {
            "name": "API Requests Remaining",
            "icon": "mdi:api",
            "state_class": "measurement",
            "unit_of_measurement": "requests",
            "entity_category": "diagnostic",
            "value_template": "{{ value_json.remaining }}",
        },
    ),
    "api_budget_warning": (
        "binary_sensor",
        {
            "name": "API Budget Warning",
            "device_class": "problem",
            "entity_category": "diagnostic",
            "value_template": "{{ 'ON' if value_json.warning else 'OFF' }}",
        },
    ),
}


# -- topics ------------------------------------------------------------------


def availability_topic() -> str:
    return "traffic_monitor/status"


def state_topic(route_id: str) -> str:
    return f"traffic_monitor/{route_id}/state"


def discovery_topic(route_id: str, metric: str, component: str = "sensor") -> str:
    return f"{DISCOVERY_PREFIX}/{component}/traffic_monitor_{route_id}/{metric}/config"


def command_topic(route_id: str, command: str) -> str:
    return f"traffic_monitor/{route_id}/{command}/set"


def polling_state_topic(route_id: str) -> str:
    return f"traffic_monitor/{route_id}/polling"


def usage_state_topic() -> str:
    return "traffic_monitor/usage"


def hub_discovery_topic(object_id: str, component: str) -> str:
    return f"{DISCOVERY_PREFIX}/{component}/{HUB_ID}/{object_id}/config"


def route_discovery_topics(route_id: str) -> list[str]:
    """Every discovery topic a route owns -- used to publish and to retract."""
    return [discovery_topic(route_id, m) for m in _METRICS] + [
        discovery_topic(route_id, obj, component) for obj, (component, _) in _ROUTE_EXTRAS.items()
    ]


def parse_command_topic(topic: str) -> tuple[str, str] | None:
    """traffic_monitor/<route_id>/<command>/set -> (route_id, command)."""
    parts = topic.split("/")
    if len(parts) == 4 and parts[0] == "traffic_monitor" and parts[3] == "set":
        return parts[1], parts[2]
    return None


# -- payload builders (pure) --------------------------------------------------


def device_info(route: Route) -> dict:
    return {
        "identifiers": [f"traffic_monitor_{route.id}"],
        "name": route.name,
        "manufacturer": "Traffic Monitor",
        "model": "Route",
        "via_device": HUB_ID,
    }


def hub_device_info() -> dict:
    return {
        "identifiers": [HUB_ID],
        "name": "Traffic Monitor",
        "manufacturer": "Traffic Monitor",
        "model": "Add-on",
    }


def build_hub_discovery_config(object_id: str) -> dict:
    _, spec = _HUB_ENTITIES[object_id]
    return {
        "unique_id": f"{HUB_ID}_{object_id}",
        "state_topic": usage_state_topic(),
        "availability_topic": availability_topic(),
        "device": hub_device_info(),
        **spec,
    }


def build_usage_payload(budget: Any) -> dict:
    return {
        "used": budget.used(),
        "remaining": budget.remaining(),
        "monthly_limit": budget.monthly_limit,
        "warning": budget.is_warning(),
        "exhausted": budget.is_exhausted(),
    }


def build_extra_discovery_config(route: Route, object_id: str) -> dict:
    component, spec = _ROUTE_EXTRAS[object_id]
    config: dict = {
        "unique_id": f"traffic_monitor_{route.id}_{object_id}",
        "availability_topic": availability_topic(),
        "device": device_info(route),
        **spec,
    }
    if component == "binary_sensor":
        config["state_topic"] = state_topic(route.id)
    elif component == "button":
        config["command_topic"] = command_topic(route.id, COMMAND_REFRESH)
    elif component == "switch":
        config["command_topic"] = command_topic(route.id, COMMAND_POLLING)
        config["state_topic"] = polling_state_topic(route.id)
    return config


def build_discovery_config(route: Route, metric: str, unit_system: str) -> dict:
    spec = dict(_METRICS[metric])
    name = spec.pop("name")
    config = {
        "name": name,
        "unique_id": f"traffic_monitor_{route.id}_{metric}",
        "state_topic": state_topic(route.id),
        "value_template": f"{{{{ value_json.{_VALUE_KEYS[metric]} }}}}",
        "availability_topic": availability_topic(),
        "device": device_info(route),
        **spec,
    }
    if metric == "distance":
        config["unit_of_measurement"] = _DISTANCE_UNITS.get(unit_system, "km")
    if metric == "duration":
        config["json_attributes_topic"] = state_topic(route.id)
        config["json_attributes_template"] = (
            "{{ {'route_name': value_json.route_name, 'origin': value_json.origin, "
            "'destination': value_json.destination, 'avoid_tolls': value_json.avoid_tolls, "
            "'last_updated': value_json.last_updated, 'stale': value_json.stale, "
            "'in_active_window': value_json.in_active_window} | tojson }}"
        )
    return config


def build_state_payload(
    route: Route,
    alternative: RouteAlternative,
    unit_system: str,
    *,
    stale: bool = False,
    in_active_window: bool = True,
) -> dict:
    s = alternative.summary
    distance = s.length_meters / 1609.34 if unit_system == "imperial" else s.length_meters / 1000.0
    eta = s.arrival_time.isoformat() if s.arrival_time else None
    return {
        "duration_minutes": round(s.duration_seconds / 60, 1),
        "duration_typical_minutes": round(s.duration_typical_seconds / 60, 1),
        "delay_minutes": round(s.delay_seconds / 60, 1),
        "incident_delay_minutes": round(s.incident_delay_seconds / 60, 1),
        "distance": round(distance, 1),
        "eta": eta,
        "traffic_level": s.traffic_level.value,
        "last_updated": datetime.now().astimezone().isoformat(),
        "route_name": route.name,
        "origin": route.origin_address,
        "destination": route.destination_address,
        "avoid_tolls": route.avoid_tolls,
        "stale": stale,
        "in_active_window": in_active_window,
    }


# -- connection ----------------------------------------------------------


@dataclass
class MqttConfig:
    host: str
    port: int = 1883
    username: str | None = None
    password: str | None = None
    client_id: str = "traffic_monitor"


class MqttPublisher:
    def __init__(
        self,
        config: MqttConfig,
        unit_system: str = "metric",
        client_factory: Callable[[], aiomqtt.Client] | None = None,
        on_command: Callable[[str, str, str], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        # (route_id, command, payload) -> None. Set after construction by
        # main.py, since RouteManager needs the publisher to exist first.
        self.on_command = on_command
        self._unit_system = unit_system
        self._client_factory = client_factory or self._default_client_factory
        self._client: aiomqtt.Client | None = None
        # Mirrors the last payload published per route, so the ingress UI
        # (M4) can show "live" status over plain HTTP without needing an
        # MQTT client in the browser -- see api.py's /api/routes/status.
        self._last_state: dict[str, dict] = {}

    def _default_client_factory(self) -> aiomqtt.Client:
        will = aiomqtt.Will(topic=availability_topic(), payload="offline", qos=1, retain=True)
        return aiomqtt.Client(
            hostname=self._config.host,
            port=self._config.port,
            username=self._config.username,
            password=self._config.password,
            identifier=self._config.client_id,
            will=will,
        )

    @property
    def connected(self) -> bool:
        return self._client is not None

    async def run(
        self,
        stop_event: asyncio.Event,
        on_connect: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Owns the MQTT connection for as long as stop_event isn't set:
        connects, publishes availability, then calls `on_connect` (which
        RouteManager uses to (re)publish discovery configs for every
        currently-known route -- both on first connect and after any
        reconnect, since a broker that lost its retained-message store
        needs them republished) before holding the connection open for
        publish_state()/publish_discovery()/clear_route() to use from
        other tasks. Reconnects with exponential backoff on MqttError."""
        backoff = 1.0
        while not stop_event.is_set():
            try:
                async with self._client_factory() as client:
                    self._client = client
                    backoff = 1.0
                    logger.info("Connected to MQTT broker at %s:%d", self._config.host, self._config.port)
                    await client.publish(availability_topic(), "online", retain=True)
                    await client.subscribe(f"traffic_monitor/+/{COMMAND_REFRESH}/set")
                    await client.subscribe(f"traffic_monitor/+/{COMMAND_POLLING}/set")
                    await client.subscribe(HA_STATUS_TOPIC)
                    if on_connect:
                        await on_connect()
                    await self._serve(client, stop_event, on_connect)
                    await client.publish(availability_topic(), "offline", retain=True)
                    return
            except aiomqtt.MqttError as exc:
                logger.warning("MQTT connection lost (%s) -- reconnecting in %.0fs", exc, backoff)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 60.0)
            finally:
                self._client = None

    async def _serve(
        self,
        client: aiomqtt.Client,
        stop_event: asyncio.Event,
        on_connect: Callable[[], Awaitable[None]] | None,
    ) -> None:
        """Dispatches incoming messages until stop_event is set. A broken
        connection surfaces as MqttError from the listener, which run()'s
        reconnect loop handles."""
        listener = asyncio.create_task(self._listen(client, on_connect))
        stopper = asyncio.create_task(stop_event.wait())
        try:
            done, _ = await asyncio.wait({listener, stopper}, return_when=asyncio.FIRST_COMPLETED)
            if listener in done:
                listener.result()  # re-raise MqttError; a clean return is unexpected
                raise aiomqtt.MqttError("message stream ended")
        finally:
            for t in (listener, stopper):
                t.cancel()
            await asyncio.gather(listener, stopper, return_exceptions=True)

    async def _listen(self, client: aiomqtt.Client, on_connect: Callable[[], Awaitable[None]] | None) -> None:
        async for message in client.messages:
            topic = str(message.topic)
            payload = message.payload
            if isinstance(payload, (bytes, bytearray)):
                payload = payload.decode("utf-8", errors="replace")
            payload = str(payload or "").strip()
            try:
                await self._dispatch(topic, payload, on_connect)
            except Exception:  # noqa: BLE001 -- one bad command must never kill the listener
                logger.exception("Error handling MQTT message on %s", topic)

    async def _dispatch(
        self, topic: str, payload: str, on_connect: Callable[[], Awaitable[None]] | None
    ) -> None:
        if topic == HA_STATUS_TOPIC:
            # HA's birth message: it restarted, so re-announce everything.
            if payload == "online" and on_connect:
                logger.info("Home Assistant came online -- republishing discovery")
                await on_connect()
            return
        parsed = parse_command_topic(topic)
        if parsed is None:
            return
        route_id, command = parsed
        if self.on_command is None:
            logger.debug("No command handler -- ignoring %s", topic)
            return
        await self.on_command(route_id, command, payload)

    async def publish_hub(self, budget: Any) -> None:
        """Publishes the add-on-wide hub device's discovery configs and
        its current usage state. Called on (re)connect -- before route
        discovery, so route devices' `via_device` has a parent to link
        to -- and periodically by RouteManager."""
        if self._client is None:
            return
        for object_id, (component, _) in _HUB_ENTITIES.items():
            await self._client.publish(
                hub_discovery_topic(object_id, component),
                json.dumps(build_hub_discovery_config(object_id)),
                retain=True,
            )
        await self.publish_usage(budget)

    async def publish_usage(self, budget: Any) -> None:
        if self._client is None:
            return
        await self._client.publish(usage_state_topic(), json.dumps(build_usage_payload(budget)), retain=True)

    async def publish_discovery(self, routes: list[Route]) -> None:
        """Publishes (or re-publishes) retained discovery configs for the
        given routes. Called for all routes on every (re)connect, and for
        a single route right after it's created or updated through the
        API (manager.py)."""
        if self._client is None:
            logger.warning("MQTT not connected -- cannot publish discovery configs")
            return
        for route in routes:
            for metric in _METRICS:
                cfg = build_discovery_config(route, metric, self._unit_system)
                await self._client.publish(discovery_topic(route.id, metric), json.dumps(cfg), retain=True)
            for object_id, (component, _) in _ROUTE_EXTRAS.items():
                cfg = build_extra_discovery_config(route, object_id)
                await self._client.publish(
                    discovery_topic(route.id, object_id, component), json.dumps(cfg), retain=True
                )
            await self._client.publish(
                polling_state_topic(route.id), "ON" if route.enabled else "OFF", retain=True
            )

    async def clear_route(self, route: Route) -> None:
        """Removes a deleted route's entities from HA by publishing empty
        retained payloads to its discovery and state topics -- the
        standard MQTT Discovery convention for retracting a device."""
        if self._client is None:
            logger.warning("MQTT not connected -- cannot clear entities for %r", route.name)
            return
        for topic in route_discovery_topics(route.id):
            await self._client.publish(topic, "", retain=True)
        await self._client.publish(state_topic(route.id), "", retain=True)
        await self._client.publish(polling_state_topic(route.id), "", retain=True)
        self._last_state.pop(route.id, None)

    async def publish_state(
        self,
        route: Route,
        alternative: RouteAlternative,
        *,
        stale: bool = False,
        in_active_window: bool = True,
    ) -> None:
        if self._client is None:
            logger.warning("MQTT not connected -- dropping state update for %r", route.name)
            return
        payload = build_state_payload(
            route, alternative, self._unit_system, stale=stale, in_active_window=in_active_window
        )
        self._last_state[route.id] = payload
        # Retained so a sensor shows its last known value immediately after
        # an HA restart, rather than "unknown" until the next poll.
        await self._client.publish(state_topic(route.id), json.dumps(payload), retain=True)

    async def mark_stale(self, route_id: str) -> None:
        """Republishes a route's last payload with stale=True -- used when
        polling is switched off, so its sensors don't keep claiming to be
        fresh."""
        cached = self._last_state.get(route_id)
        if cached is None or self._client is None or cached.get("stale"):
            return
        cached = {**cached, "stale": True}
        self._last_state[route_id] = cached
        await self._client.publish(state_topic(route_id), json.dumps(cached), retain=True)

    def last_state(self, route_id: str) -> dict | None:
        return self._last_state.get(route_id)

    def all_last_state(self) -> dict[str, dict]:
        return dict(self._last_state)
