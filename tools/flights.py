"""Flight search provider.

Order of preference:
1. SerpApi Google Flights (live fares) when ``SERPAPI_KEY`` is set.
2. Deterministic offline estimate, so the graph always has options to reason
   about (clearly marked ``source="estimate"``).

Contract: the returned list is ordered so that ``options[0]`` is the agent's
recommended pick. Without a price cap that is the "Comfort" tier; with a cap
it is the best option that fits under the cap. If nothing fits under the cap,
the cheapest available option is returned so the pipeline never dead-ends.
"""

from __future__ import annotations

import hashlib
import logging
import math
import time
from datetime import datetime

import config
from planning.parser import TripRequest
from tools import airports, serpapi

logger = logging.getLogger("tripmate.flights")

CURRENCY_PER_USD = {
    "USD": 1.0, "INR": 85.0, "EUR": 0.92, "GBP": 0.79,
    "AED": 3.67, "JPY": 150.0, "SGD": 1.34,
}

_SYNTHETIC_AIRLINES = [
    ("IndiGo", "6E"), ("Air India", "AI"), ("Emirates", "EK"),
    ("Singapore Airlines", "SQ"), ("Qatar Airways", "QR"), ("Thai Airways", "TG"),
    ("Japan Airlines", "JL"), ("British Airways", "BA"), ("Turkish Airlines", "TK"),
    ("Etihad Airways", "EY"), ("AirAsia", "AK"), ("Lufthansa", "LH"),
]

# key, label, price multiplier, stops, duration multiplier, refundable
_FLIGHT_TIERS = [
    ("ultra", "Ultra Saver", 0.60, 2, 1.55, False),
    ("saver", "Saver", 0.80, 1, 1.20, False),
    ("comfort", "Comfort", 1.00, 0, 1.00, False),
    ("flex", "Flex", 1.28, 0, 1.00, True),
]

_DEFAULT_TIER_ORDER = ["comfort", "flex", "saver", "ultra"]


def _seed(*parts) -> int:
    raw = "|".join(str(p) for p in parts).encode()
    return int(hashlib.sha256(raw).hexdigest()[:12], 16)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def _rate(currency: str) -> float:
    return CURRENCY_PER_USD.get((currency or "USD").upper(), 1.0)


def _option_id(airline: str, number: str, price: float) -> str:
    digest = hashlib.sha1(f"{airline}|{number}|{price}".encode()).hexdigest()[:8]
    return f"fl-{digest}"


def _iso_time(value: str) -> str:
    """'2027-01-26T09:40:00' -> '09:40'."""
    try:
        return datetime.fromisoformat(value).strftime("%H:%M")
    except (TypeError, ValueError):
        return value or ""


def _minutes_duration(value) -> str:
    try:
        total = int(value)
    except (TypeError, ValueError):
        return ""
    hours, minutes = divmod(max(total, 0), 60)
    if hours and minutes:
        return f"{hours}h {minutes:02d}m"
    if hours:
        return f"{hours}h"
    return f"{minutes}m"


def _serpapi_flights(trip: TripRequest, limit: int) -> list[dict]:
    payload = serpapi.search({
        "engine": "google_flights",
        "departure_id": trip.origin_iata,
        "arrival_id": trip.destination_iata,
        "outbound_date": trip.start_date,
        "return_date": trip.end_date,
        "type": "1",              # round trip
        "adults": 1,
        "currency": trip.currency,
        "hl": "en",
    })
    offers = list(payload.get("best_flights") or []) + list(payload.get("other_flights") or [])
    travelers = max(1, int(getattr(trip, "travelers", 1) or 1))
    options: list[dict] = []
    seen: set[str] = set()
    for offer in offers:
        try:
            price = float(offer.get("price"))
        except (TypeError, ValueError):
            continue
        per_person = round(price)
        group_price = per_person * travelers
        segments = offer.get("flights") or []
        if not segments:
            continue
        first, last = segments[0], segments[-1]
        dep = first.get("departure_airport") or {}
        arr = last.get("arrival_airport") or {}
        airline = first.get("airline") or "Airline"
        number = " / ".join(
            str(seg.get("flight_number") or "").strip()
            for seg in segments
            if seg.get("flight_number")
        )
        option_id = _option_id(airline, number, round(price))
        if option_id in seen:
            continue
        seen.add(option_id)
        options.append({
            "id": option_id,
            "airline": airline,
            "flight_number": number,
            "origin": dep.get("id") or trip.origin_iata,
            "destination": arr.get("id") or trip.destination_iata,
            "depart_time": _iso_time(dep.get("time", "")),
            "arrive_time": _iso_time(arr.get("time", "")),
            "duration": _minutes_duration(offer.get("total_duration")),
            "stops": max(len(segments) - 1, 0),
            "price": group_price,
            "price_per_person": per_person,
            "travelers": travelers,
            "currency": trip.currency,
            "source": "serpapi",
            "refundable": False,
            "note": (
                f"Round trip, {travelers} traveller(s) (live fare per adult). "
                "Live Google Flights offer (via SerpApi); verify at booking."
            ),
        })
    options.sort(key=lambda o: o["price"])
    return options


def _synthetic_flights(trip: TripRequest, max_price: float | None, limit: int) -> list[dict]:
    if config.mock_latency_ms():
        time.sleep(config.mock_latency_ms() / 1000.0)

    origin = airports.airport_info(trip.origin_iata) or {}
    dest = airports.airport_info(trip.destination_iata) or {}
    distance = _haversine_km(
        float(origin.get("lat", 0) or 0), float(origin.get("lon", 0) or 0),
        float(dest.get("lat", 0) or 0), float(dest.get("lon", 0) or 0),
    )
    distance = max(distance, 400.0)
    seed = _seed("flight", trip.origin_iata, trip.destination_iata, trip.start_date)
    jitter = 0.94 + (seed % 13) / 100.0  # 0.94 .. 1.06
    base_usd = max(150.0, 70.0 + distance * 0.11) * jitter
    rate = _rate(trip.currency)
    travelers = max(1, int(getattr(trip, "travelers", 1) or 1))

    flight_hours = max(1.5, distance / 800.0 + 0.7)
    by_key: dict[str, dict] = {}
    for index, (key, label, mult, stops, dur_mult, refundable) in enumerate(_FLIGHT_TIERS):
        airline, code = _SYNTHETIC_AIRLINES[(seed + index * 3) % len(_SYNTHETIC_AIRLINES)]
        tier_seed = _seed(seed, key)
        per_person = round(base_usd * mult * rate)
        floor = max(int(round(40 * rate)), 1)  # ~40 USD minimum round-trip fare
        per_person = max(int(round(per_person / 10.0) * 10), floor)
        price = per_person * travelers
        number = f"{code} {100 + (tier_seed % 800) + index * 37}"
        depart_hour = 5 + (tier_seed % 15)
        depart_minutes = (tier_seed % 4) * 15
        total_minutes = int(round(flight_hours * dur_mult * 60)) + depart_minutes
        arrive_minutes = (depart_hour * 60 + total_minutes) % (24 * 60)
        duration_minutes = int(round(flight_hours * dur_mult * 60))
        duration = f"{duration_minutes // 60}h {duration_minutes % 60:02d}m"
        by_key[key] = {
            "id": _option_id(airline, number, per_person),
            "airline": airline,
            "flight_number": number,
            "origin": trip.origin_iata,
            "destination": trip.destination_iata,
            "depart_time": f"{depart_hour:02d}:{depart_minutes:02d}",
            "arrive_time": f"{arrive_minutes // 60:02d}:{arrive_minutes % 60:02d}",
            "duration": duration,
            "stops": stops,
            "price": price,
            "price_per_person": per_person,
            "travelers": travelers,
            "currency": trip.currency,
            "source": "estimate",
            "tier": label,
            "refundable": refundable,
            "note": (
                f"Round trip, {travelers} traveller(s), estimated fare per adult. "
                "Estimated fare (no live flight key configured)."
            ),
        }

    if max_price is not None:
        within = [opt for opt in by_key.values() if opt["price"] <= max_price]
        if within:
            within.sort(key=lambda o: o["price"], reverse=True)  # best under cap first
            return within[:limit]
        cheapest = min(by_key.values(), key=lambda o: o["price"])
        return [cheapest]

    ordered = [by_key[key] for key in _DEFAULT_TIER_ORDER if key in by_key]
    return ordered[:limit]


def _apply_cap(options: list[dict], max_price: float | None) -> list[dict]:
    if max_price is None or not options:
        return options
    within = [opt for opt in options if opt["price"] <= max_price]
    if within:
        return within
    return [min(options, key=lambda o: o["price"])]


def search_flights(trip: TripRequest, *, max_price: float | None = None,
                   limit: int = 4) -> list[dict]:
    """Return flight options for the trip; never raises on provider failure."""
    options: list[dict] = []
    if serpapi.is_configured():
        try:
            options = _serpapi_flights(trip, limit)
        except Exception as exc:  # noqa: BLE001 - degrade to offline estimates
            logger.warning("SerpApi flight search failed, using estimates: %s", exc)
            options = []
    if not options:
        options = _synthetic_flights(trip, max_price, limit)
        return options
    options = _apply_cap(options, max_price)
    # With a cap, prefer the best option that fits (closest to the cap).
    if max_price is not None:
        options.sort(key=lambda o: o["price"], reverse=True)
    return options[:limit]
