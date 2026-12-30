"""Hotel search provider.

Order of preference:
1. SerpApi Google Hotels (live prices) when ``SERPAPI_KEY`` is set.
2. Deterministic offline estimate catalog (``source="estimate"``).

Same ordering contract as flights: ``options[0]`` is the recommended pick for
the Budget Critic. Without a cap it is the "Comfort" tier; with a cap it is the
best option whose total stay price fits the cap. If nothing fits, the cheapest
option is returned so the graph never dead-ends.
"""

from __future__ import annotations

import hashlib
import logging
import time

import config
from planning.parser import TripRequest
from tools import airports, serpapi
from tools.flights import CURRENCY_PER_USD, _seed

logger = logging.getLogger("tripmate.hotels")

# destination country -> price factor (rough cost-of-stay adjustment)
_COUNTRY_FACTOR = {
    "IN": 0.55, "BD": 0.60, "NP": 0.60, "LK": 0.60, "TH": 0.75, "MY": 0.80,
    "ID": 0.75, "VN": 0.70, "TR": 0.85, "EG": 0.70, "ZA": 0.75, "JP": 1.15,
    "SG": 1.30, "AE": 1.15, "QA": 1.20, "SA": 1.10, "MV": 1.80, "MU": 1.10,
    "GB": 1.25, "FR": 1.20, "IT": 1.20, "ES": 1.10, "DE": 1.15, "CH": 1.40,
    "NL": 1.15, "US": 1.25, "CA": 1.15, "AU": 1.20, "NZ": 1.15,
}

# key, label, price multiplier, stars, name suffixes
_HOTEL_TIERS = [
    ("budget", "Budget", 0.42, 2, ["Backpackers Hostel", "Budget Inn", "Yatri Niwas"]),
    ("economy", "Economy", 0.64, 3, ["Residency", "Inn", "Comfort Stay"]),
    ("comfort", "Comfort", 1.00, 4, ["Grand", "Plaza", "Suites"]),
    ("premium", "Premium", 1.45, 5, ["Palace", "Luxury Resort", "Royale"]),
]

_DEFAULT_TIER_ORDER = ["comfort", "premium", "economy", "budget"]
_AREAS = ["City Centre", "Old Town", "Station Road", "Market Area", "Airport Road"]


def _option_id(name: str, total: float) -> str:
    digest = hashlib.sha1(f"{name}|{total}".encode()).hexdigest()[:8]
    return f"ht-{digest}"


def _parse_price(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        digits = "".join(ch for ch in value if ch.isdigit() or ch == ".")
        try:
            return float(digits) if digits else None
        except ValueError:
            return None
    return None


def _parse_stars(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) or None
    if isinstance(value, str):
        digits = "".join(ch for ch in value if ch.isdigit())
        if digits:
            return int(digits)
    return None


def _serpapi_hotels(trip: TripRequest, limit: int) -> list[dict]:
    query = f"{trip.destination_city or trip.destination_iata} hotels"
    rooms = max(1, int(getattr(trip, "rooms", 1) or 1))
    travelers = max(1, int(getattr(trip, "travelers", 1) or 1))
    payload = serpapi.search({
        "engine": "google_hotels",
        "q": query,
        "check_in_date": trip.start_date,
        "check_out_date": trip.end_date,
        "adults": 1,
        "currency": trip.currency,
        "hl": "en",
    })
    area = trip.destination_city or airports.airport_label(trip.destination_iata)
    options: list[dict] = []
    seen: set[str] = set()
    for item in payload.get("properties") or []:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        total_obj = item.get("total_rate") or {}
        night_obj = item.get("rate_per_night") or {}
        total = _parse_price(total_obj.get("extracted_lowest"))
        if total is None:
            total = _parse_price(total_obj.get("lowest"))
        per_night = _parse_price(night_obj.get("extracted_lowest"))
        if per_night is None:
            per_night = _parse_price(night_obj.get("lowest"))
        if total is None and per_night is None:
            continue
        if per_night is None:
            per_night = total / trip.nights
        if total is None:
            total = per_night * trip.nights
        # Google Hotels returns a one-room price; scale it to the rooms needed.
        total = total * rooms
        option_id = _option_id(name, round(total))
        if option_id in seen:
            continue
        seen.add(option_id)
        rating = item.get("overall_rating")
        if rating is None:
            rating = item.get("rating")
        options.append({
            "id": option_id,
            "name": name,
            "area": area,
            "stars": _parse_stars(item.get("hotel_class")),
            "rating": round(float(rating), 1) if isinstance(rating, (int, float)) and not isinstance(rating, bool) else None,
            "nights": trip.nights,
            "rooms": rooms,
            "travelers": travelers,
            "price_per_night": round(per_night),
            "total_price": round(total),
            "currency": trip.currency,
            "source": "serpapi",
            "note": (
                f"{trip.nights} night(s), {rooms} room(s) for {travelers} traveller(s). "
                "Live Google Hotels offer (via SerpApi); verify room occupancy at booking."
            ),
        })
    options.sort(key=lambda o: o["total_price"])
    return options


def _synthetic_hotels(trip: TripRequest, max_price: float | None, limit: int) -> list[dict]:
    if config.mock_latency_ms():
        time.sleep(config.mock_latency_ms() / 1000.0)

    seed = _seed("hotel", trip.destination_iata, trip.start_date, trip.nights)
    factor = _COUNTRY_FACTOR.get(trip.destination_country.upper(), 1.0)
    jitter = 0.93 + (seed % 15) / 100.0
    base_nightly_usd = (30.0 + (seed % 70)) * factor * jitter
    rate = CURRENCY_PER_USD.get((trip.currency or "USD").upper(), 1.0)

    city = trip.destination_city or trip.destination_iata
    rooms = max(1, int(getattr(trip, "rooms", 1) or 1))
    travelers = max(1, int(getattr(trip, "travelers", 1) or 1))
    local_budget_names = trip.destination_country.upper() == "IN"
    by_key: dict[str, dict] = {}
    for index, (key, label, mult, stars, suffixes) in enumerate(_HOTEL_TIERS):
        tier_seed = _seed(seed, key)
        if key == "budget" and not local_budget_names:
            suffixes = ["Backpackers Hostel", "Budget Stay", "City Hostel"]
        suffix = suffixes[tier_seed % len(suffixes)]
        name = f"{city} {suffix}"
        per_night = round(base_nightly_usd * mult * rate)
        floor = max(int(round(10 * rate)), 1)  # ~10 USD minimum nightly rate
        per_night = max(int(round(per_night / 10.0) * 10), floor)
        total = per_night * trip.nights * rooms
        rating_floor = {"budget": 3.1, "economy": 3.6, "comfort": 4.2, "premium": 4.6}[key]
        rating = round(min(rating_floor + (tier_seed % 4) / 10.0, 4.9), 1)
        by_key[key] = {
            "id": _option_id(name, total),
            "name": name,
            "area": _AREAS[(tier_seed + index) % len(_AREAS)],
            "stars": stars,
            "rating": rating,
            "tier": label,
            "nights": trip.nights,
            "rooms": rooms,
            "travelers": travelers,
            "price_per_night": per_night,
            "total_price": total,
            "currency": trip.currency,
            "source": "estimate",
            "note": (
                f"{trip.nights} night(s), {rooms} room(s) for {travelers} traveller(s). "
                "Estimated price (no live hotel key configured)."
            ),
        }

    if max_price is not None:
        within = [opt for opt in by_key.values() if opt["total_price"] <= max_price]
        if within:
            within.sort(key=lambda o: o["total_price"], reverse=True)  # best under cap first
            return within[:limit]
        cheapest = min(by_key.values(), key=lambda o: o["total_price"])
        return [cheapest]

    ordered = [by_key[key] for key in _DEFAULT_TIER_ORDER if key in by_key]
    return ordered[:limit]


def _apply_cap(options: list[dict], max_price: float | None) -> list[dict]:
    if max_price is None or not options:
        return options
    within = [opt for opt in options if opt["total_price"] <= max_price]
    if within:
        return within
    return [min(options, key=lambda o: o["total_price"])]


def search_hotels(trip: TripRequest, *, max_price: float | None = None,
                  limit: int = 4) -> list[dict]:
    """Return hotel options for the trip; never raises on provider failure."""
    options: list[dict] = []
    if serpapi.is_configured():
        try:
            options = _serpapi_hotels(trip, limit)
        except Exception as exc:  # noqa: BLE001 - degrade to offline estimates
            logger.warning("SerpApi hotel search failed, using estimates: %s", exc)
            options = []
    if not options:
        return _synthetic_hotels(trip, max_price, limit)
    options = _apply_cap(options, max_price)
    if max_price is not None:
        options.sort(key=lambda o: o["total_price"], reverse=True)
    return options[:limit]
