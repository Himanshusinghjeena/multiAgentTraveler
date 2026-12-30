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

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_MONTH_PATTERN = (
    r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_WEEKDAY_PATTERN = (
    r"(mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|"
    r"fri(?:day)?|sat(?:urday)?|sun(?:day)?)"
)
_DATE_PREFIX = (
    r"(?:(?:on|from|by|around|for|during|starting(?:\s+(?:on|from))?|"
    r"start(?:ing)?(?:\s+(?:on|from))?|beginning(?:\s+on)?|"
    r"departing(?:\s+on)?|leaving(?:\s+on)?)\s+)?"
)
_WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "a": 1, "an": 1,
}


def _add_months(day: date, months: int) -> date:
    month_index = day.month - 1 + months
    year = day.year + month_index // 12
    month = month_index % 12 + 1
    # Clamp the day to the last day of the target month (e.g. 31 Jan + 1 month).
    for candidate in (day.day, 30, 29, 28):
        try:
            return date(year, month, candidate)
        except ValueError:
            continue
    return date(year, month, 28)


def _remove_span(text: str, start: int, end: int) -> str:
    return re.sub(r"\s+", " ", f"{text[:start]} {text[end:]}").strip()


def _month_day(
    day_text: str, month_text: str, year_text: str | None, base_day: date
) -> date:
    month = _MONTHS[month_text[:3].lower()]
    day_num = int(day_text)
    explicit_year = int(year_text) if year_text else None
    if explicit_year is not None:
        try:
            result = date(explicit_year, month, day_num)
        except ValueError as exc:
            raise ParseError(
                "That start date is not valid. Please use a real date, like '15 May' or 'next Friday'."
            ) from exc
        if result < base_day:
            raise ParseError("That start date is in the past. Please choose a future date.")
        return result

    # No year given: use the next future occurrence. This also handles leap day
    # (29 February) by moving to the next year where the date exists.
    for year in range(base_day.year, base_day.year + 9):
        try:
            result = date(year, month, day_num)
        except ValueError:
            continue
        if result >= base_day:
            return result
    raise ParseError(
        "That start date is not valid. Please use a real date, like '15 May' or 'next Friday'."
    )


def parse_start_date(text: str, today: date | None = None) -> tuple[date | None, str]:
    """Find a natural-language start date and return it with the date phrase removed.

    Supports ``today``, ``tomorrow``, weekdays (``next Friday``), explicit dates
    (``15 May``, ``May 15, 2027``, ``2027-05-15``), month names (``in May``),
    weekends (``this weekend``) and offsets (``in 2 weeks``).
    """
    base_day = today or date.today()

    patterns: list[tuple[re.Pattern[str], str]] = [
        (
            re.compile(
                rf"\b{_DATE_PREFIX}(\d{{4}})[-/](\d{{1,2}})[-/](\d{{1,2}})\b", re.IGNORECASE
            ),
            "iso",
        ),
        (
            re.compile(
                rf"\b{_DATE_PREFIX}(\d{{1,2}})(?:st|nd|rd|th)?\s+{_MONTH_PATTERN}\b"
                rf"(?:\s*,?\s*(\d{{4}}))?",
                re.IGNORECASE,
            ),
            "day_month",
        ),
        (
            re.compile(
                rf"\b{_DATE_PREFIX}{_MONTH_PATTERN}\s+(\d{{1,2}})(?:st|nd|rd|th)?\b"
                rf"(?:\s*,?\s*(\d{{4}}))?",
                re.IGNORECASE,
            ),
            "month_day",
        ),
        (
            re.compile(
                r"\b(?:(?:on|from|starting|start|by)\s+)?"
                r"(day\s+after\s+tomorrow|tomorrow|today)\b",
                re.IGNORECASE,
            ),
            "relative_day",
        ),
        (
            re.compile(
                r"\b(?:(on|from|for|starting|start)\s+)?"
                r"(?:(this|next|coming)\s+)?weekend\b",
                re.IGNORECASE,
            ),
            "weekend",
        ),
        (
            re.compile(
                r"\b(?:(?:on|from|by|starting|start|beginning|departing|leaving)\s+)?"
                rf"(?:(next|this|coming)\s+)?{_WEEKDAY_PATTERN}\b",
                re.IGNORECASE,
            ),
            "weekday",
        ),
        (
            re.compile(
                r"\b(?:(?:starting|start)\s+)?(?:in|after)\s+"
                r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten|a|an)\s*"
                r"(days?|weeks?|months?)\b",
                re.IGNORECASE,
            ),
            "offset",
        ),
        (
            re.compile(
                rf"\b(?:in|during|next|by)\s+{_MONTH_PATTERN}\b(?:\s+(\d{{4}}))?",
                re.IGNORECASE,
            ),
            "month_only",
        ),
    ]

    for pattern, kind in patterns:
        match = pattern.search(text)
        if not match:
            continue
        if kind == "weekend" and not (match.group(1) or match.group(2)):
            # A bare "weekend" (for example "weekend getaway") is a trip style,
            # not an explicit start date.
            continue
        groups = match.groups()
        start: date
        if kind == "iso":
            year, month, day_num = int(groups[0]), int(groups[1]), int(groups[2])
            try:
                start = date(year, month, day_num)
            except ValueError as exc:
                raise ParseError(
                    "That start date is not valid. Please use a real date, like '15 May' or 'next Friday'."
                ) from exc
            if start < base_day:
                raise ParseError("That start date is in the past. Please choose a future date.")
        elif kind == "day_month":
            start = _month_day(groups[0], groups[1], groups[2], base_day)
        elif kind == "month_day":
            start = _month_day(groups[1], groups[0], groups[2], base_day)
        elif kind == "relative_day":
            phrase = " ".join(groups[-1].lower().split())
            offset_days = {"today": 0, "tomorrow": 1, "day after tomorrow": 2}[phrase]
            start = base_day + timedelta(days=offset_days)
        elif kind == "weekend":
            mode = (groups[1] or "").lower()
            days_ahead = (5 - base_day.weekday()) % 7  # Saturday
            if days_ahead == 0 and mode == "next":
                days_ahead = 7
            start = base_day + timedelta(days=days_ahead)
        elif kind == "weekday":
            mode = (groups[0] or "").lower()
            weekday_name = groups[1][:3].lower()
            target = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}[weekday_name]
            days_ahead = (target - base_day.weekday()) % 7
            if days_ahead == 0 and mode == "next":
                days_ahead = 7
            start = base_day + timedelta(days=days_ahead)
        elif kind == "offset":
            raw_count = groups[0].lower()
            count = _WORD_NUMBERS.get(raw_count) or int(raw_count)
            unit = groups[1].lower()
            if unit.startswith("day"):
                start = base_day + timedelta(days=count)
            elif unit.startswith("week"):
                start = base_day + timedelta(days=count * 7)
            else:
                start = _add_months(base_day, count)
        else:  # month_only
            start = _month_day("1", groups[0], groups[1], base_day)
        return start, _remove_span(text, match.start(), match.end())

    return None, text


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
    stopovers: list[str] = Field(default_factory=list)
    travelers: int = Field(default=1, ge=1, le=30)
    persona: str = "solo"
    rooms: int = Field(default=1, ge=1, le=15)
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


_GROUP_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "a": 1, "an": 1,
}
_GROUP_NUM = r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten|a|an)"
_GROUP_KIDS = r"(?:kids?|children|child)"


def _group_count(token: str) -> int:
    token = (token or "").lower()
    if token in _GROUP_WORDS:
        return _GROUP_WORDS[token]
    try:
        return int(token)
    except ValueError:
        return 1


def parse_group(text: str) -> tuple[int, str]:
    """Return ``(travelers, persona)`` from free text.

    Persona is one of ``solo``, ``couple``, ``family``, ``friends`` or
    ``group``. Defaults to one solo traveller.
    """
    lowered = " ".join((text or "").lower().split())

    match = re.search(
        rf"\b{_GROUP_NUM}\s+adults?\s*(?:and|&|\+)\s*{_GROUP_NUM}\s+{_GROUP_KIDS}\b", lowered
    )
    if match:
        travelers = _group_count(match.group(1)) + _group_count(match.group(2))
        return max(1, travelers), "family"

    match = re.search(rf"\bfamily\s+with\s+{_GROUP_NUM}\s+{_GROUP_KIDS}\b", lowered)
    if match:
        travelers = 2 + _group_count(match.group(1))
        return max(1, travelers), "family"

    persona_word = None
    count = None
    match = re.search(rf"\b(group|family|party|gang|bunch)\s+of\s+{_GROUP_NUM}\b", lowered)
    if match:
        persona_word = match.group(1)
        count = _group_count(match.group(2))
    if count is None:
        match = re.search(
            rf"\b{_GROUP_NUM}\s+(friends?|people|persons?|adults?|travell?ers?|travelers?|pax|guys|members)\b",
            lowered,
        )
        if match:
            count = _group_count(match.group(1))
            noun = match.group(2)
            persona_word = "friends" if noun.startswith("friend") else "family" if noun == "family" else "group"

    if count is not None:
        count = max(1, min(count, 30))
        if persona_word == "family":
            return count, "family"
        if persona_word in ("friends", "gang"):
            return count, "friends"
        if count == 2 and re.search(r"\b(couple|honeymoon|wife|husband|partner)\b", lowered):
            return count, "couple"
        return count, "group"

    if re.search(r"\b(couple|honeymoon)\b|\bwith\s+(?:my\s+)?(?:wife|husband|partner|girlfriend|boyfriend)\b", lowered):
        return 2, "couple"
    if re.search(r"\bsolo\b|\bby\s+myself\b|\bgoing\s+alone\b", lowered):
        return 1, "solo"
    if re.search(r"\bfamily\b", lowered):
        return 4, "family"
    if re.search(r"\bwith\s+(?:my\s+)?friends?\b|\bfriends\s+trip\b", lowered):
        return 4, "friends"
    return 1, "solo"


def _place_name(text: str | None) -> str | None:
    """Display name for an Indian tourist spot (or None for a plain city)."""
    if not text:
        return None
    _iata, place = airports.resolve_place(text)
    return place


def _resolve_stop_part(text: str) -> tuple[str, str] | None:
    part = " ".join(text.lower().split()).strip(" .,")
    if len(part) < 2:
        return None
    code = airports.resolve_location_to_iata(part)
    if not code:
        return None
    _iata, place = airports.resolve_place(part)
    return code, place or airports.airport_label(code)


_STOP_SEPARATOR_RE = re.compile(r"\s+(?:and|&|then|to)\s+|\s*,\s*", re.IGNORECASE)


def _parse_stop_chain(stops_text: str) -> list[str]:
    """Split a stop chain such as 'Rishikesh and Mussoorie' or 'Mussoorie via Rishikesh'."""
    text = " ".join((stops_text or "").lower().split())
    if not text:
        return []
    if re.search(r"\bvia\b", text):
        dest_text, via_text = re.split(r"\bvia\b", text, maxsplit=1)
        via_parts = [part for part in _STOP_SEPARATOR_RE.split(via_text.strip()) if part.strip()]
        dest_parts = [part for part in _STOP_SEPARATOR_RE.split(dest_text.strip()) if part.strip()]
        return [*via_parts, *dest_parts]
    return [part for part in _STOP_SEPARATOR_RE.split(text) if part.strip()]


def _resolve_multi_route(
    query: str,
) -> tuple[str | None, str | None, str | None, list[str]] | None:
    """Resolve a 2-stop route such as 'Delhi -> Rishikesh -> Mussoorie'.

    Returns ``(origin_iata, destination_iata, destination_place, stopovers)``
    where ``stopovers`` are the places visited before the final destination.
    """
    normalized = re.sub(r"\s*(?:->|→|=>|–>)\s*", " to ", query or "")
    normalized = " ".join(normalized.lower().split())
    end_words = (
        r"(?=\s+(?:on|for|under|below|within|budget|including|with|in|at|by|"
        r"starting|start|beginning|departing|leaving|during|next|this|coming|"
        r"tomorrow|today)\b|[.,!?]|$)"
    )
    origin_text = None
    stops_text = None
    match = re.search(
        rf"\bfrom\s+([a-z0-9 .]+?)\s+to\s+([a-z0-9 .&,]+?){end_words}",
        normalized,
    )
    if match:
        origin_text, stops_text = match.group(1), match.group(2)
    else:
        match = re.search(rf"\bto\s+([a-z0-9 .&,]+?){end_words}", normalized)
        if match:
            stops_text = match.group(1)
    if not stops_text:
        return None
    parts = _parse_stop_chain(stops_text)
    if len(parts) < 2:
        return None
    resolved: list[tuple[str, str, str]] = []
    for part in parts:
        item = _resolve_stop_part(part)
        if item is None:
            return None
        resolved.append((part, item[0], item[1]))

    origin_iata = airports.resolve_location_to_iata(origin_text) if origin_text else None
    if origin_iata is None:
        stop_codes = {item[1] for item in resolved}
        stop_parts = {item[0] for item in resolved}
        for _pos, alias in airports.find_location_mentions(normalized):
            if alias in stop_parts:
                continue
            code = airports.resolve_location_to_iata(alias)
            if code and code not in stop_codes:
                origin_iata = code
                break

    destination_iata, destination_place = resolved[-1][1], resolved[-1][2]
    stopovers = [item[2] for item in resolved[:-1]]
    stopovers = [name for name in stopovers if name.lower() != destination_place.lower()]
    if origin_iata and origin_iata == destination_iata and stopovers:
        # The final stop shares the origin airport; still a valid multi-stop request
        # only when an earlier stop is somewhere else. Otherwise treat as same place.
        pass
    return origin_iata, destination_iata, destination_place, stopovers


def _resolve_route(query: str) -> tuple[str | None, str | None, str | None]:
    """Return (origin_iata | None, destination_iata | None, destination_place | None)."""
    lowered = query.lower()

    # "from A to B"
    match = re.search(
        r"\bfrom\s+([a-z0-9 .]+?)\s+\bto\s+([a-z0-9 .]+?)"
        r"(?=\s+(?:on|for|under|below|within|budget|including|with|in|at|by|"
        r"starting|start|beginning|departing|leaving|during|next|this|coming|"
        r"tomorrow|today)\b|[.,!?]|$)",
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
        r"(?=\s+(?:on|for|under|below|within|budget|including|with|in|at|by|"
        r"starting|start|beginning|departing|leaving|during|next|this|coming|"
        r"tomorrow|today)\b|[.,!?]|$)",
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
        r"(?=\s+(?:to|for|under|below|within|budget|including|with|on|in|at|by|"
        r"starting|start|beginning|departing|leaving|during|next|this|coming|"
        r"tomorrow|today)\b|[.,!?]|$)",
        lowered,
    )
    if match:
        explicit_origin = airports.resolve_location_to_iata(match.group(1))

    explicit_dest = None
    explicit_dest_place = None
    match = re.search(
        r"\bto\s+([a-z0-9 .]+?)"
        r"(?=\s+(?:from|for|under|below|within|budget|including|with|on|in|at|by|"
        r"starting|start|beginning|departing|leaving|during|next|this|coming|"
        r"tomorrow|today)\b|[.,!?]|$)",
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

    base_day = today or date.today()
    explicit_start, content_query = parse_start_date(query, base_day)

    multi_route = _resolve_multi_route(content_query)
    if multi_route:
        origin_iata, destination_iata, destination_place, stopovers = multi_route
    else:
        origin_iata, destination_iata, destination_place = _resolve_route(content_query)
        stopovers = []
    if not destination_iata:
        raise ParseError(
            "I could not find a destination in your request. "
            "Use an Indian city, tourist spot or airport code, like: 'Plan a 4-day trip from Delhi to Manali under ₹20,000'."
        )
    if not origin_iata:
        origin_iata = config.default_origin_iata()
    if origin_iata == destination_iata:
        raise ParseError("Origin and destination are the same. Please name two different places.")

    budget_result = parse_budget(content_query, config.default_currency())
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

    days = parse_days(content_query, config.default_days())
    if days < 1 or days > MAX_DAYS:
        raise ParseError(f"Trip length must be between 1 and {MAX_DAYS} days.")
    nights = max(days - 1, 1)

    start = explicit_start or (base_day + timedelta(days=30))
    end = start + timedelta(days=nights)

    travelers, persona = parse_group(content_query)
    rooms = max(1, (travelers + 1) // 2)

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
        stopovers=stopovers,
        travelers=travelers,
        persona=persona,
        rooms=rooms,
        raw_query=query,
    )
