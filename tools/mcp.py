"""MCP-style tool registry (Model Context Protocol compatible JSON-RPC).

Every external capability the agents use is a registered tool with a name,
description, JSON input schema and handler:

    flights.search     flight search provider (SerpApi or estimate)
    hotels.search      hotel search provider (SerpApi or estimate)
    transport.search   road/rail/bus/cab modes with a flight fare applied
    weather.forecast   trip forecast + rain alerts (OpenWeatherMap/Open-Meteo)
    itinerary.geo_plan geographic clustering + pacing plan
    places.attractions attractions for a place (Google Places or curated)
    events.search      live events for the trip dates (Ticketmaster or offline)

The registry speaks the MCP JSON-RPC methods (``initialize``, ``tools/list``,
``tools/call``, ``ping``) at ``POST /api/mcp`` and ``GET /api/tools``. A new
provider or an external MCP server can be plugged in by registering a
:class:`ToolSpec` without touching the LangGraph nodes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

from planning.parser import TripRequest
from tools import clustering, destination as destination_tools, events, weather
from tools.flights import search_flights
from tools.hotels import search_hotels
from tools.routes import search_transport

logger = logging.getLogger("tripmate.mcp")

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "tripmate-pro-tools", "version": "2.0.0"}


class ToolError(ValueError):
    """Bad tool name or bad arguments."""


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


def _trip_from_args(arguments: dict[str, Any]) -> TripRequest:
    trip = arguments.get("trip")
    if not isinstance(trip, dict):
        raise ToolError("'trip' must be an object with the TripRequest fields.")
    try:
        return TripRequest(**trip)
    except Exception as exc:  # noqa: BLE001 - pydantic validation error
        raise ToolError(f"Invalid trip: {exc}") from exc


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def list_tools(self) -> list[dict[str, Any]]:
        return [spec.describe() for spec in self._tools.values()]

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        spec = self._tools.get(name)
        if spec is None:
            raise ToolError(f"Unknown tool: {name}")
        try:
            return spec.handler(arguments or {})
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - report tool failure to the caller
            logger.exception("tool %s failed", name)
            raise ToolError(f"Tool {name} failed: {exc}") from exc

    def handle_jsonrpc(self, request: dict[str, Any]) -> dict[str, Any]:
        """Handle one JSON-RPC 2.0 request using MCP tool methods."""
        request_id = request.get("id")
        method = str(request.get("method") or "")
        params = request.get("params") or {}
        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.list_tools()}
            elif method == "tools/call":
                name = str(params.get("name") or "")
                arguments = params.get("arguments") or {}
                try:
                    output = self.call(name, arguments)
                    text = output if isinstance(output, str) else _json_text(output)
                    result = {
                        "content": [{"type": "text", "text": text}],
                        "structuredContent": output,
                        "isError": False,
                    }
                except ToolError as exc:
                    result = {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    }
            elif method == "notifications/initialized":
                return {}
            else:
                return {
                    "jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
        except Exception as exc:  # noqa: BLE001
            logger.exception("MCP request failed")
            return {
                "jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32603, "message": str(exc)},
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _json_text(value: Any) -> str:
    import json

    return json.dumps(value, default=str)


_TRIP_SCHEMA = {
    "type": "object",
    "description": "Parsed TripRequest object (from /api/travel state or planning.parser.parse_request).",
}


def default_registry() -> ToolRegistry:
    """Build the registry with the app's built-in travel tools."""
    registry = ToolRegistry()

    def flights(arguments: dict[str, Any]) -> Any:
        trip = _trip_from_args(arguments)
        return search_flights(
            trip,
            max_price=arguments.get("max_price"),
            limit=int(arguments.get("limit") or 4),
        )

    def hotels(arguments: dict[str, Any]) -> Any:
        trip = _trip_from_args(arguments)
        return search_hotels(
            trip,
            max_price=arguments.get("max_price"),
            limit=int(arguments.get("limit") or 4),
        )

    def transport(arguments: dict[str, Any]) -> Any:
        trip = _trip_from_args(arguments)
        online = arguments.get("online")
        return search_transport(trip, online=None if online is None else bool(online))

    def forecast(arguments: dict[str, Any]) -> Any:
        trip = _trip_from_args(arguments)
        return weather.forecast_for_trip(trip)

    def geo_plan(arguments: dict[str, Any]) -> Any:
        trip = _trip_from_args(arguments)
        return clustering.plan_geo_days(trip)

    registry.register(ToolSpec(
        name="flights.search",
        description="Search flight options (SerpApi live fares or deterministic estimates). options[0] is the recommended pick.",
        input_schema={
            "type": "object", "properties": {
                "trip": _TRIP_SCHEMA,
                "max_price": {"type": ["number", "null"]},
                "limit": {"type": "integer", "default": 4},
            }, "required": ["trip"],
        },
        handler=flights,
    ))
    registry.register(ToolSpec(
        name="hotels.search",
        description="Search hotel options with rooms × nights totals (SerpApi or deterministic estimates).",
        input_schema={
            "type": "object", "properties": {
                "trip": _TRIP_SCHEMA,
                "max_price": {"type": ["number", "null"]},
                "limit": {"type": "integer", "default": 4},
            }, "required": ["trip"],
        },
        handler=hotels,
    ))
    registry.register(ToolSpec(
        name="transport.search",
        description="All transport modes (flight, train, bus, cab) with group pricing, map data, cheapest/fastest/best-value flags.",
        input_schema={
            "type": "object", "properties": {
                "trip": _TRIP_SCHEMA,
                "online": {"type": ["boolean", "null"]},
            }, "required": ["trip"],
        },
        handler=transport,
    ))
    registry.register(ToolSpec(
        name="weather.forecast",
        description="Day-wise trip forecast with rain alerts (OpenWeatherMap when a key is set, else Open-Meteo).",
        input_schema={
            "type": "object", "properties": {"trip": _TRIP_SCHEMA}, "required": ["trip"],
        },
        handler=forecast,
    ))
    registry.register(ToolSpec(
        name="itinerary.geo_plan",
        description="Geographic clustering + pacing plan: compact day zones with indoor flags for rain days.",
        input_schema={
            "type": "object", "properties": {"trip": _TRIP_SCHEMA}, "required": ["trip"],
        },
        handler=geo_plan,
    ))

    def attractions(arguments: dict[str, Any]) -> Any:
        place = str(arguments.get("place") or "").strip()
        if not place:
            trip = _trip_from_args(arguments)
            place = trip.destination_city
        return destination_tools.places_for_place(place, limit=int(arguments.get("limit") or 8))

    def events_search(arguments: dict[str, Any]) -> Any:
        place = str(arguments.get("place") or "").strip()
        if place:
            return events.events_for_place(
                place,
                start_date=arguments.get("start_date"),
                end_date=arguments.get("end_date"),
            )
        trip = _trip_from_args(arguments)
        return events.events_for_trip(trip)

    registry.register(ToolSpec(
        name="places.attractions",
        description="Attractions for a place (Google Places when GOOGLE_PLACES_API_KEY is set, else curated coordinates).",
        input_schema={
            "type": "object", "properties": {
                "trip": _TRIP_SCHEMA,
                "place": {"type": "string"},
                "limit": {"type": "integer", "default": 8},
            },
        },
        handler=attractions,
    ))
    registry.register(ToolSpec(
        name="events.search",
        description="Live events and festivals for the destination and trip dates (Ticketmaster when a key is set).",
        input_schema={
            "type": "object", "properties": {
                "trip": _TRIP_SCHEMA,
                "place": {"type": "string"},
                "start_date": {"type": "string"},
                "end_date": {"type": "string"},
            },
        },
        handler=events_search,
    ))
    return registry


_registry: ToolRegistry | None = None


def get_registry() -> ToolRegistry:
    global _registry
    if _registry is None:
        _registry = default_registry()
    return _registry
