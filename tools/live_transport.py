"""Live train and bus fares + seat availability (optional, key-based).

Two read-only providers are used, each with its own key:

* **RailCore** (Indian Railways) — ``RAILCORE_KEY``
  - ``GET /v1/stations/search`` resolves a city / railhead to a station code.
  - ``GET /v1/fares/search`` returns real reserved fares for all trains on a
    route and date, by class.
  - ``GET /v1/availability/seats`` returns live seat availability for one
    train, class and date (Starter plan and above).
* **UpScrape** (MakeMyTrip buses) — ``UPSCRAPE_API_KEY``
  - ``POST /execute`` with capability ``mmt.buses.search`` returns the buses
    running a route on a date, with fare, seats left, times and operator.

Every failure raises a small provider error and the caller falls back to the
estimate already built by :mod:`tools.routes`. Nothing here needs to be
configured for the app to work.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

import config
from tools import serpapi

logger = logging.getLogger("tripmate.live_transport")

_RAILCORE_BASE = "https://ir.railcore.tech/v1"
_UPSCRAPE_ENDPOINT = "https://data.upscrape.com/execute"
_UPSCRAPE_CAPABILITY = "mmt.buses.search"
_USER_AGENT = "TripMatePro/2.0 (local travel planner demo)"

CLASS_NAMES = {
    "SL": "Sleeper",
    "3A": "AC 3-tier",
    "2A": "AC 2-tier",
    "1A": "AC First",
    "CC": "AC Chair Car",
    "EC": "Executive Chair",
    "2S": "Second Sitting",
    "3E": "AC 3-tier Economy",
}


class LiveTransportError(RuntimeError):
    """Raised when a live train/bus provider is missing a key or fails."""


def _ssl_context():
    return serpapi._ssl_context()  # certifi CA bundle


def _open_json(request: urllib.request.Request, timeout: int) -> dict:
    context = _ssl_context()
    if context is not None:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            return json.loads(response.read().decode() or "{}")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode() or "{}")


def _as_int(value) -> int | None:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# RailCore: stations, fares, seat availability
# --------------------------------------------------------------------------- #

def railcore_configured() -> bool:
    return bool(config.railcore_key())


def _railcore_error_detail(error: urllib.error.HTTPError) -> str:
    raw = error.read().decode(errors="replace")[:300]
    try:
        payload = json.loads(raw)
    except ValueError:
        return raw
    problem = payload.get("error") or {}
    if isinstance(problem, dict):
        code = problem.get("code") or ""
        message = problem.get("message") or raw
        return f"{code}: {message}".strip(": ")
    return raw


def _railcore_get(path: str, params: dict | None = None) -> dict:
    key = config.railcore_key()
    if not key:
        raise LiveTransportError("RAILCORE_KEY is not set.")
    url = _RAILCORE_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        url, headers={"X-RailCore-Key": key, "Accept": "application/json",
                      "User-Agent": _USER_AGENT},
    )
    try:
        payload = _open_json(request, timeout=20)
    except urllib.error.HTTPError as error:
        raise LiveTransportError(
            f"RailCore {error.code}: {_railcore_error_detail(error)}"
        ) from error
    except urllib.error.URLError as error:
        raise LiveTransportError(f"RailCore network error: {error.reason}") from error
    except (ValueError, TimeoutError) as error:
        raise LiveTransportError(f"RailCore response error: {error}") from error
    if not isinstance(payload, dict) or payload.get("success") is False:
        problem = (payload or {}).get("error") or {}
        raise LiveTransportError(
            f"RailCore error: {problem.get('code') or 'unknown'} "
            f"{problem.get('message') or ''}".strip()
        )
    return payload


def search_stations(query: str, *, limit: int = 5) -> list[dict]:
    payload = _railcore_get("/stations/search", {"q": query, "limit": limit})
    return list((payload.get("data") or {}).get("results") or [])


_STATION_CACHE: dict[str, tuple[str, str] | None] = {}


def resolve_station(name: str) -> tuple[str, str] | None:
    """Resolve a city or railhead name to ``(station_code, station_name)``."""
    key = (name or "").strip().lower()
    if not key:
        return None
    if key in _STATION_CACHE:
        return _STATION_CACHE[key]
    result: tuple[str, str] | None = None
    try:
        results = search_stations(name)
    except LiveTransportError:
        results = []
    if results:
        best = max(
            results,
            key=lambda station: (
                float(station.get("confidence") or 0),
                bool(station.get("is_major")),
            ),
        )
        code = str(best.get("station_code") or "").strip().upper()
        if code:
            label = best.get("station_name") or best.get("display_name") or code
            result = (code, str(label))
    if result is not None:
        _STATION_CACHE[key] = result
    return result


def fares_between(from_code: str, to_code: str, journey_date: str,
                  *, quota: str = "GN") -> list[dict]:
    """Class-level live fares for every train on the route.

    Returns items like ``{"train_number", "fares": [{"class_code", "fare"}]}``.
    """
    payload = _railcore_get(
        "/fares/search",
        {"from": from_code, "to": to_code, "date": journey_date, "quota": quota},
    )
    trains: list[dict] = []
    for train in (payload.get("data") or {}).get("trains") or []:
        fares = []
        for fare in train.get("fares") or []:
            amount = _as_int(fare.get("fare"))
            if amount is None or amount <= 0:
                continue
            fares.append({
                "class_code": str(fare.get("class_code") or "").upper(),
                "fare": amount,
                "currency": fare.get("currency") or "INR",
            })
        if fares:
            trains.append({
                "train_number": str(train.get("train_number") or ""),
                "fares": fares,
            })
    return trains


def seat_availability(train_number: str, from_code: str, to_code: str,
                      journey_date: str, class_code: str,
                      *, quota: str = "GN") -> dict | None:
    """Live seat availability for one train and class; None when it fails."""
    try:
        payload = _railcore_get(
            "/availability/seats",
            {
                "train_number": train_number,
                "from": from_code,
                "to": to_code,
                "date": journey_date,
                "class": class_code,
                "quota": quota,
            },
        )
    except LiveTransportError as exc:
        # Availability needs the Starter plan; fare still works without it.
        logger.info("train availability unavailable (%s): %s", train_number, exc)
        return None
    classes = (payload.get("data") or {}).get("classes") or []
    entry = next(
        (item for item in classes
         if str(item.get("class_code") or "").upper() == class_code.upper()),
        classes[0] if classes else None,
    )
    if not entry:
        return None
    status = str(entry.get("status") or "").upper()
    text = entry.get("availability_text") or status or "UNKNOWN"
    probability = entry.get("confirmation_probability") or {}
    return {
        "status": status or "UNKNOWN",
        "availability_text": str(text),
        "available_count": _as_int(entry.get("available_count")),
        "waitlist_count": _as_int(entry.get("waitlist_count")),
        "rac_count": _as_int(entry.get("rac_count")),
        "total_fare": _as_int(entry.get("total_fare")) or _as_int(entry.get("fare")),
        "confirmation": probability.get("text") or "",
    }


def train_lookup(origin: str, railhead: str, journey_date: str,
                 *, quota: str = "GN") -> dict | None:
    """Cheapest live train fare + seat availability from origin to railhead.

    Returns ``{"train_number", "class_code", "class_name", "fare" (one way, INR),
    "availability" (dict | None), "journey_date", "from_station",
    "to_station", "trains_found"}`` or None when no train fare is found.
    """
    if not railcore_configured():
        return None
    try:
        from_station = resolve_station(origin)
        to_station = resolve_station(railhead)
        if not from_station or not to_station:
            logger.info("train lookup: no station code for %s / %s", origin, railhead)
            return None
        if from_station[0] == to_station[0]:
            return None
        trains = fares_between(from_station[0], to_station[0], journey_date, quota=quota)
    except LiveTransportError as exc:
        logger.warning("train lookup failed (%s -> %s): %s", origin, railhead, exc)
        return None
    if not trains:
        return None
    best: dict | None = None
    for train in trains:
        cheapest = min(train["fares"], key=lambda item: item["fare"])
        if best is None or cheapest["fare"] < best["fare"]:
            best = {
                "train_number": train["train_number"],
                "class_code": cheapest["class_code"],
                "fare": cheapest["fare"],
            }
    if not best:
        return None
    availability = seat_availability(
        best["train_number"], from_station[0], to_station[0],
        journey_date, best["class_code"], quota=quota,
    )
    return {
        "train_number": best["train_number"],
        "class_code": best["class_code"],
        "class_name": CLASS_NAMES.get(best["class_code"], best["class_code"]),
        "fare": best["fare"],
        "availability": availability,
        "journey_date": journey_date,
        "from_station": from_station[1],
        "to_station": to_station[1],
        "trains_found": len(trains),
        "source": "railcore",
    }


# --------------------------------------------------------------------------- #
# UpScrape: live buses (MakeMyTrip inventory)
# --------------------------------------------------------------------------- #

def upscrape_configured() -> bool:
    return bool(config.upscrape_key())


def _unwrap_bus_body(body: dict) -> dict:
    """Find the object that holds ``trips``; wrappers differ by deployment."""
    if isinstance(body, dict) and "trips" in body:
        return body
    if isinstance(body, dict):
        results = body.get("results")
        if isinstance(results, list) and results:
            first = results[0]
            if isinstance(first, dict):
                data = first.get("data")
                if isinstance(data, dict) and "trips" in data:
                    return data
        for key in ("data", "result", "output"):
            inner = body.get(key)
            if isinstance(inner, dict):
                if "trips" in inner:
                    return inner
                nested = _unwrap_bus_body(inner)
                if nested:
                    return nested
    return {}


def search_buses(origin: str, destination: str, travel_date: str,
                 *, max_results: int = 10) -> list[dict]:
    """Buses listed between two Indian cities on a date, cheapest ready."""
    key = config.upscrape_key()
    if not key:
        raise LiveTransportError("UPSCRAPE_API_KEY is not set.")
    payload = {
        "capability": _UPSCRAPE_CAPABILITY,
        "input": {
            "source": origin,
            "destination": destination,
            "date": travel_date,
            "mode": "bus",
            "max_results": max(1, min(max_results, 20)),
        },
    }
    request = urllib.request.Request(
        _UPSCRAPE_ENDPOINT,
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
            "Prefer": "wait=30",
        },
        method="POST",
    )
    try:
        body = _open_json(request, timeout=60)
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")[:300]
        raise LiveTransportError(f"Bus search {error.code}: {detail}") from error
    except urllib.error.URLError as error:
        raise LiveTransportError(f"Bus search network error: {error.reason}") from error
    except (ValueError, TimeoutError) as error:
        raise LiveTransportError(f"Bus search response error: {error}") from error
    if not isinstance(body, dict):
        raise LiveTransportError("Bus search returned an unexpected payload.")
    if body.get("error"):
        raise LiveTransportError(f"Bus search error: {body['error']}")
    data = _unwrap_bus_body(body)
    trips: list[dict] = []
    for trip in data.get("trips") or []:
        price = _as_int(trip.get("price"))
        if price is None or price <= 0:
            continue
        trips.append({
            "operator": trip.get("operator") or "Bus operator",
            "vehicle_type": trip.get("vehicle_type") or "Bus",
            "price": price,
            "price_max": _as_int(trip.get("price_max")) or price,
            "currency": trip.get("currency") or "INR",
            "duration_minutes": parse_hms_duration(trip.get("duration")),
            "departure": _clock(trip.get("departure")),
            "arrival": _clock(trip.get("arrival")),
            "seats_left": _as_int(trip.get("seats_left")),
            "review_score": trip.get("review_score"),
        })
    return trips


def _clock(value) -> str:
    """'2026-11-16T23:00:00+05:30' -> '23:00' (empty when unknown)."""
    text = str(value or "")
    if "T" in text and len(text.split("T", 1)[1]) >= 5:
        return text.split("T", 1)[1][:5]
    return text[:5]


def parse_hms_duration(value) -> int:
    """'4h40m0s' -> 280 minutes; 0 when it cannot be parsed."""
    import re

    match = re.search(r"(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?", str(value or ""))
    if not match or (not match.group(1) and not match.group(2)):
        return 0
    return int(match.group(1) or 0) * 60 + int(match.group(2) or 0)


def bus_city(name: str) -> str:
    """MakeMyTrip city name: 'New Delhi' -> 'Delhi' (the search rejects 'New Delhi')."""
    text = " ".join(str(name or "").split())
    if text.lower().startswith("new ") and len(text) > 4:
        return text[4:]
    return text


def bus_lookup(origin: str, destination: str, travel_date: str,
               *, max_results: int = 10) -> dict | None:
    """Cheapest live bus (with seats left) on the route and date."""
    if not upscrape_configured():
        return None
    origin_city, destination_city = bus_city(origin), bus_city(destination)
    try:
        trips = search_buses(
            origin_city, destination_city, travel_date, max_results=max_results
        )
    except LiveTransportError as exc:
        logger.warning("bus lookup failed (%s -> %s): %s", origin, destination, exc)
        return None
    if not trips:
        return None
    available = [trip for trip in trips if (trip.get("seats_left") or 0) > 0]
    pool = available or trips
    best = min(pool, key=lambda trip: trip["price"])
    return {
        **best,
        "journey_date": travel_date,
        "trips_found": len(trips),
        "source": "upscrape",
    }
