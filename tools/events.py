"""News & Events tool (optional Ticketmaster Discovery API).

The diagram lists a News / Events API as optional. With
``TICKETMASTER_API_KEY`` set, live concerts, festivals and shows for the
destination city are fetched for the trip dates. Without a key the tool
returns an empty result with a note, so agents still run offline.
"""

from __future__ import annotations

import json
import logging
import urllib.parse
import urllib.request
from typing import Any

import config
from planning.parser import TripRequest

logger = logging.getLogger("tripmate.events")

_EVENTS_URL = "https://app.ticketmaster.com/discovery/v2/events.json"


def events_for_place(
    place: str,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """Live events for a city (Ticketmaster) or an empty offline result."""
    key = config.ticketmaster_api_key()
    empty: dict[str, Any] = {
        "available": False,
        "source": "none",
        "place": place,
        "events": [],
        "note": "Set TICKETMASTER_API_KEY for live events and festivals.",
    }
    if not key:
        return empty
    params: dict[str, str] = {
        "apikey": key,
        "city": place,
        "size": str(max(1, min(limit, 20))),
        "sort": "date,asc",
    }
    if start_date:
        params["startDateTime"] = f"{start_date}T00:00:00Z"
    if end_date:
        params["endDateTime"] = f"{end_date}T23:59:59Z"
    url = _EVENTS_URL + "?" + urllib.parse.urlencode(params)
    try:
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=6) as response:  # noqa: S310
            data = json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - events are optional
        logger.warning("events lookup failed for %s: %s", place, exc)
        empty["note"] = "Events service is not reachable right now."
        return empty
    events: list[dict[str, Any]] = []
    for item in (data.get("_embedded") or {}).get("events") or []:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        dates = ((item.get("dates") or {}).get("start") or {})
        venues = ((item.get("_embedded") or {}).get("venues") or [{}])
        venue = str((venues[0] or {}).get("name") or "").strip()
        events.append({
            "name": name,
            "date": dates.get("localDate") or "",
            "time": dates.get("localTime") or "",
            "venue": venue,
            "url": item.get("url") or "",
        })
        if len(events) >= limit:
            break
    if not events:
        empty["note"] = "No live events listed for these dates."
        return empty
    return {
        "available": True,
        "source": "ticketmaster",
        "place": place,
        "events": events,
        "note": f"{len(events)} live event(s) found for the trip dates.",
    }


def events_for_trip(trip: TripRequest) -> dict[str, Any]:
    """Events in the main destination city for the trip dates."""
    return events_for_place(
        trip.destination_city,
        start_date=trip.start_date,
        end_date=trip.end_date,
    )
