"""Turn a free-text travel request into a validated :class:`TripRequest`.

Works without an LLM so the graph input is always valid and testable:

* "Plan a 4-day trip from Delhi to Munsiyari under ₹18,000"
* "Plan a 5-day trip from Delhi to Manali under ₹20,000"
* "5 day Munnar trip from Bengaluru under Rs 30,000"
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from pydantic import BaseModel, Field

import config
from tools import airports


class ParseError(ValueError):
    """The request is missing something required (budget, destination, ...)."""


CURRENCY_BY_TOKEN = {
    "₹": "INR", "rs": "INR", "rs.": "INR", "inr": "INR", "rupee": "INR",
    "rupees": "INR", "$": "USD", "usd": "USD", "dollar": "USD", "dollars": "USD",
    "€": "EUR", "eur": "EUR", "euro": "EUR", "euros": "EUR",
    "£": "GBP", "gbp": "GBP", "pound": "GBP", "pounds": "GBP",
    "aed": "AED", "dirham": "AED", "dirhams": "AED",
    "jpy": "JPY", "yen": "JPY", "sgd": "SGD",
}

_MONEY_RE = re.compile(
    r"(?:(?P<pre>₹|rs\.?|inr|\$|usd|€|eur|£|gbp|aed|jpy|sgd)\s*)?"
    r"(?P<amount>\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"\s*(?P<mult>lakhs?|lacs?|lakh|crores?|cr|thousand|k)?"
    r"(?:\s*(?P<post>rupees|rs\.?|inr|dollars?|usd|euros?|eur|pounds?|gbp|aed|jpy|sgd|yen|dirhams?)\b)?",
    re.IGNORECASE,
)

_BUDGET_HINT_RE = re.compile(
    r"(under|below|within|budget|max(?:imum)?|up\s?to|around|about|less\s+than|"
    r"won'?t\s+exceed|not\s+more\s+than|cap(?:ped)?\s+at)\s*$",
    re.IGNORECASE,
)

_MULTIPLIERS = {
    "lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "lacs": 100_000,
    "crore": 10_000_000, "crores": 10_000_000, "cr": 10_000_000,
    "thousand": 1_000, "k": 1_000,
}

_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}

MIN_BUDGET = 1_000
MAX_BUDGET = 100_000_000
MAX_DAYS = 30


class TripRequest(BaseModel):
    origin_iata: str = Field(min_length=3, max_length=3)
    origin_city: str
    destination_iata: str = Field(min_length=3, max_length=3)
    destination_city: str
    destination_country: str = ""
    days: int = Field(ge=1, le=MAX_DAYS)
    nights: int = Field(ge=1)
    budget: float = Field(gt=0)
    currency: str = Field(min_length=3, max_length=3)
    start_date: str
    end_date: str
    raw_query: str = ""


def _to_amount(number_text: str, mult: str | None) -> float:
    value = float(number_text.replace(",", ""))
    if mult:
        value *= _MULTIPLIERS.get(mult.lower(), 1)
    return value


def parse_budget(text: str, default_currency: str) -> tuple[float, str] | None:
    """Find the budget amount and currency. Returns None when no budget exists."""
    best: tuple[int, float, str] | None = None
    for match in _MONEY_RE.finditer(text):
        pre = (match.group("pre") or "").strip().lower()
        post = (match.group("post") or "").strip().lower()
        mult = (match.group("mult") or "").strip().lower() or None
        if pre and pre not in CURRENCY_BY_TOKEN:
            continue
        if post and post not in CURRENCY_BY_TOKEN:
            continue

        try:
            amount = _to_amount(match.group("amount"), mult)
        except ValueError:
            continue

        score = 0
        currency = None
        if pre in CURRENCY_BY_TOKEN:
            currency = CURRENCY_BY_TOKEN[pre]
            score += 2
        if post in CURRENCY_BY_TOKEN:
            currency = currency or CURRENCY_BY_TOKEN[post]
            score += 2
        before = text[max(0, match.start() - 30):match.start()]
        if _BUDGET_HINT_RE.search(before):
            score += 2
        if mult in ("lakh", "lakhs", "lac", "lacs", "crore", "crores", "cr"):
            currency = currency or "INR"
            score += 1
        if score == 0:
            continue
        if amount < 100:  # "under 5" is not a useful budget
            continue
        currency = currency or default_currency
        if best is None or score > best[0]:
            best = (score, amount, currency)
    if best is None:
        return None
    return best[1], best[2]


def parse_days(text: str, default_days: int) -> int:
    lowered = text.lower()
    match = re.search(r"(\d+)\s*[- ]?\s*(?:days?|nights?)\b", lowered)
    if match:
        return int(match.group(1))
    match = re.search(
        r"\b(one|two|three|four|five|six|seven|eight|nine|ten)\s*(?:days?|nights?)\b",
        lowered,
    )
    if match:
        return _NUMBER_WORDS[match.group(1)]
    match = re.search(r"(\d+)\s*[- ]?\s*weeks?\b", lowered)
    if match:
        return int(match.group(1)) * 7
    match = re.search(
        r"\b(one|two|three|four|five|six|seven|eight|nine|ten)\s*weeks?\b",
        lowered,
    )
    if match:
        return _NUMBER_WORDS[match.group(1)] * 7
    if re.search(r"\b(a|an|one|1)\s+week\b", lowered):
        return 7
    if re.search(r"\bweekend\b", lowered):
        return 2
    return default_days


def _place_name(text: str | None) -> str | None:
    """Display name for an Indian tourist spot (or None for a plain city)."""
    if not text:
        return None
    _iata, place = airports.resolve_place(text)
    return place


def _resolve_route(query: str) -> tuple[str | None, str | None, str | None]:
    """Return (origin_iata | None, destination_iata | None, destination_place | None)."""
    lowered = query.lower()

    # "from A to B"
    match = re.search(
        r"\bfrom\s+([a-z0-9 .]+?)\s+\bto\s+([a-z0-9 .]+?)"
        r"(?=\s+(?:on|for|under|below|within|budget|including|with|in|at|by)\b|[.,!?]|$)",
        lowered,
    )
    if match:
        origin = airports.resolve_location_to_iata(match.group(1))
        dest = airports.resolve_location_to_iata(match.group(2))
        if origin and dest:
            return origin, dest, _place_name(match.group(2))

    # "to B from A"
    match = re.search(
        r"\bto\s+([a-z0-9 .]+?)\s+\bfrom\s+([a-z0-9 .]+?)"
        r"(?=\s+(?:on|for|under|below|within|budget|including|with|in|at|by)\b|[.,!?]|$)",
        lowered,
    )
    if match:
        dest = airports.resolve_location_to_iata(match.group(1))
        origin = airports.resolve_location_to_iata(match.group(2))
        if origin and dest:
            return origin, dest, _place_name(match.group(1))

    explicit_origin = None
    match = re.search(
        r"\bfrom\s+([a-z0-9 .]+?)"
        r"(?=\s+(?:to|for|under|below|within|budget|including|with|on|in|at|by)\b|[.,!?]|$)",
        lowered,
    )
    if match:
        explicit_origin = airports.resolve_location_to_iata(match.group(1))

    explicit_dest = None
    explicit_dest_place = None
    match = re.search(
        r"\bto\s+([a-z0-9 .]+?)"
        r"(?=\s+(?:from|for|under|below|within|budget|including|with|on|in|at|by)\b|[.,!?]|$)",
        lowered,
    )
    if match:
        explicit_dest = airports.resolve_location_to_iata(match.group(1))
        explicit_dest_place = _place_name(match.group(1))

    mentions = airports.find_location_mentions(query)
    resolved = []
    for pos, alias in mentions:
        code = airports.resolve_location_to_iata(alias)
        if code:
            resolved.append((pos, alias, code, _place_name(alias)))

    if explicit_origin and explicit_dest:
        return explicit_origin, explicit_dest, explicit_dest_place
    if explicit_origin:
        others = [item for item in resolved if item[2] != explicit_origin]
        if others:
            return explicit_origin, others[-1][2], others[-1][3]
        return explicit_origin, None, None
    if explicit_dest:
        others = [item for item in resolved if item[2] != explicit_dest]
        return (others[0][2] if others else None), explicit_dest, explicit_dest_place
    if len(resolved) >= 2:
        return resolved[0][2], resolved[1][2], resolved[1][3]
    if len(resolved) == 1:
        return None, resolved[0][2], resolved[0][3]
    return None, None, None


def parse_request(message: str, *, today: date | None = None) -> TripRequest:
    """Parse and validate a natural-language travel request."""
    query = (message or "").strip()
    if len(query) < 3:
        raise ParseError("Please describe your trip. Example: '4-day trip from Delhi to Manali under ₹20,000'.")

    origin_iata, destination_iata, destination_place = _resolve_route(query)
    if not destination_iata:
        raise ParseError(
            "I could not find a destination in your request. "
            "Use an Indian city, tourist spot or airport code, like: 'Plan a 4-day trip from Delhi to Manali under ₹20,000'."
        )
    if not origin_iata:
        origin_iata = config.default_origin_iata()
    if origin_iata == destination_iata:
        raise ParseError("Origin and destination are the same. Please name two different places.")

    budget_result = parse_budget(query, config.default_currency())
    if budget_result is None:
        raise ParseError(
            "I could not find a budget in your request. "
            "Add one like 'under ₹80,000', 'budget of $1200', or 'under 2 lakhs'."
        )
    budget, currency = budget_result
    if budget < MIN_BUDGET:
        raise ParseError("The budget looks too low. Please give a realistic trip budget.")
    if budget > MAX_BUDGET:
        raise ParseError("The budget looks too high. Please give a smaller amount.")

    days = parse_days(query, config.default_days())
    if days < 1 or days > MAX_DAYS:
        raise ParseError(f"Trip length must be between 1 and {MAX_DAYS} days.")
    nights = max(days - 1, 1)

    base_day = today or date.today()
    start = base_day + timedelta(days=30)
    end = start + timedelta(days=nights)

    return TripRequest(
        origin_iata=origin_iata,
        origin_city=airports.airport_label(origin_iata),
        destination_iata=destination_iata,
        destination_city=destination_place or airports.airport_label(destination_iata),
        destination_country=airports.airport_country_name(destination_iata),
        days=days,
        nights=nights,
        budget=round(float(budget), 2),
        currency=currency,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        raw_query=query,
    )
