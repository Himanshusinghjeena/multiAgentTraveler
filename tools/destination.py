"""Destination Research agent tools.

Covers the "Destination Research Agent" box in the architecture diagram:
places and attractions, weather, events and practical visa/safety notes.

- Attractions: Google Places API when ``GOOGLE_PLACES_API_KEY`` is set,
  otherwise the curated coordinates list in :mod:`tools.clustering`.
- Events: live Ticketmaster lookup when ``TICKETMASTER_API_KEY`` is set.
- Weather: OpenWeatherMap / Open-Meteo via :mod:`tools.weather`.
- Notes: deterministic visa/safety tips, so the agent never needs a key.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from typing import Any, Callable

import config
from planning.parser import TripRequest
from tools import clustering, events, weather

logger = logging.getLogger("tripmate.destination")

_PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
_DOMESTIC_COUNTRIES = {"india"}


def _stops(trip: TripRequest) -> list[str]:
    stops = [name for name in (trip.stopovers or []) if name]
    if trip.destination_city and (
        not stops or stops[-1].lower() != trip.destination_city.lower()
    ):
        stops.append(trip.destination_city)
    return stops or [trip.destination_city]


def _google_places(place: str, key: str, limit: int) -> list[dict[str, Any]]:
    payload = {"textQuery": f"top tourist attractions in {place}", "pageSize": max(1, min(limit, 20))}
    request = urllib.request.Request(
        _PLACES_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": key,
            "X-Goog-FieldMask": "places.displayName,places.formattedAddress,places.rating",
        },
    )
    with urllib.request.urlopen(request, timeout=6) as response:  # noqa: S310
        data = json.loads(response.read().decode("utf-8"))
    items: list[dict[str, Any]] = []
    for entry in data.get("places") or []:
        name = str((entry.get("displayName") or {}).get("text") or "").strip()
        if not name:
            continue
        items.append({
            "name": name,
            "stop": place,
            "address": entry.get("formattedAddress") or "",
            "rating": entry.get("rating"),
            "indoor": False,
        })
        if len(items) >= limit:
            break
    return items


def places_for_place(place: str, *, limit: int = 8) -> dict[str, Any]:
    """Attractions for one place: Google Places when keyed, else curated."""
    key = config.google_places_api_key()
    if key:
        try:
            items = _google_places(place, key, limit)
            if items:
                return {"source": "google-places", "items": items}
        except Exception as exc:  # noqa: BLE001 - fall back to curated data
            logger.warning("Google Places lookup failed for %s: %s", place, exc)
    curated = clustering.attractions_for(place)
    items = [
        {
            "name": entry["name"],
            "stop": place,
            "indoor": bool(entry.get("indoor")),
            "zone": entry.get("zone") or "",
        }
        for entry in curated[:limit]
    ]
    return {"source": "curated" if items else "none", "items": items}


def _practical_notes(trip: TripRequest) -> list[str]:
    country = (trip.destination_country or "").strip()
    notes: list[str] = []
    if country.lower() in _DOMESTIC_COUNTRIES:
        notes.append("Domestic trip: no visa needed. Carry a photo ID and check local road and weather advisories.")
    else:
        notes.append(
            f"Check visa and entry rules for {country or 'the destination'} before booking. "
            "Keep copies of IDs and travel insurance."
        )
    notes.append(
        f"Best time: check the forecast for {trip.start_date} to {trip.end_date} "
        "and keep one indoor backup for each outdoor day."
    )
    return notes


def research_destination(
    trip: TripRequest,
    *,
    weather_provider: Callable[[TripRequest], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Research the destination: places, events, weather and practical notes."""
    stops = _stops(trip)
    attractions: list[dict[str, Any]] = []
    place_sources: set[str] = set()
    for stop in stops:
        result = places_for_place(stop)
        place_sources.add(result["source"])
        attractions.extend(result["items"])
    if "google-places" in place_sources:
        places_source = "google-places"
    elif "curated" in place_sources:
        places_source = "curated"
    else:
        places_source = "none"

    try:
        event_info = events.events_for_trip(trip)
    except Exception as exc:  # noqa: BLE001 - events are optional
        logger.warning("events lookup failed: %s", exc)
        event_info = {
            "available": False, "source": "none", "place": trip.destination_city,
            "events": [], "note": "Events lookup failed.",
        }

    try:
        forecast = (
            weather_provider(trip) if weather_provider is not None
            else weather.forecast_for_trip(trip)
        )
    except Exception as exc:  # noqa: BLE001 - weather is optional
        logger.warning("weather lookup failed: %s", exc)
        forecast = {"available": False, "source": None, "days": [], "alerts": [], "message": "Weather lookup failed."}

    weather_summary = {
        "available": bool(forecast.get("available")),
        "source": forecast.get("source"),
        "message": forecast.get("message") or "",
        "alerts": len(forecast.get("alerts") or []),
    }
    return {
        "destination": trip.destination_city,
        "country": trip.destination_country,
        "stops": stops,
        "attractions": attractions,
        "events": event_info,
        "weather": weather_summary,
        "tips": _practical_notes(trip),
        "sources": {
            "places": places_source,
            "events": event_info.get("source", "none"),
            "weather": forecast.get("source") or "offline",
        },
    }
