"""Deterministic budget rules for the Budget Critic agent.

No LLM is involved here: the total is recomputed from the selected (or
recommended) flight, hotel and transport mode prices and compared with the
user's budget. Same inputs always give the same verdict.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

COMFORTABLE_PCT = 85.0

SYMBOLS = {
    "INR": "₹", "USD": "$", "EUR": "€", "GBP": "£",
    "AED": "AED ", "JPY": "¥", "SGD": "S$",
}


def format_money(amount: float, currency: str) -> str:
    cur = (currency or "").upper()
    amount = float(amount or 0)
    sign = "-" if amount < 0 else ""
    value = abs(amount)
    if cur == "INR":
        number = str(int(round(value)))
        if len(number) > 3:
            head, tail = number[:-3], number[-3:]
            groups = []
            while len(head) > 2:
                groups.insert(0, head[-2:])
                head = head[:-2]
            if head:
                groups.insert(0, head)
            number = ",".join(groups + [tail])
        return f"{sign}₹{number}"
    symbol = SYMBOLS.get(cur, f"{cur} ")
    return f"{sign}{symbol}{value:,.0f}"


@dataclass
class BudgetReport:
    budget: float
    currency: str
    flight_cost: float = 0.0
    hotel_cost: float = 0.0
    transport_cost: float = 0.0
    transport_mode: str = ""
    transport_label: str = ""
    total: float = 0.0
    remaining: float = 0.0
    used_pct: float = 0.0
    verdict: str = "over"  # comfortable | tight | over | unavailable
    within_budget: bool = False
    message: str = ""
    suggestions: list[str] = field(default_factory=list)
    iteration: int = 0
    missing: list[str] = field(default_factory=list)
    travelers: int = 1
    rooms: int = 1
    per_person_total: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate(
    flight: dict | None,
    hotel: dict | None,
    budget: float,
    currency: str,
    *,
    transport: dict | None = None,
    iteration: int = 0,
    travelers: int = 1,
    rooms: int = 1,
) -> BudgetReport:
    """Grade one flight + hotel + transport mode combination against the budget.

    The selected transport mode decides whether the flight fare is part of the
    total: ``flight`` adds the flight fare plus its road transfer, while
    ``train`` / ``bus`` / ``cab`` use that mode's full round-trip cost instead
    of a flight. Without a transport option the old flight + hotel rule applies.
    """
    budget = float(budget)
    flight_cost = float(flight["price"]) if flight else 0.0
    hotel_cost = float(hotel["total_price"]) if hotel else 0.0
    missing: list[str] = []
    transport_cost = 0.0
    transport_mode = ""
    transport_label = ""
    flight_used = True
    if transport:
        transport_mode = str(transport.get("mode") or "").lower()
        transport_label = str(transport.get("label") or transport_mode)
        option_total = float(transport.get("total_cost") or 0.0)
        if transport_mode == "flight":
            if flight is None:
                # No flight option: the transport estimate itself carries the fare.
                flight_used = False
                transport_cost = option_total
            else:
                flight_leg_cost = sum(
                    float(leg.get("cost") or 0)
                    for leg in transport.get("legs") or []
                    if leg.get("mode") == "flight"
                )
                # The finalized flight option already contains the flight fare;
                # only the road-transfer part is added on top of the flight row.
                transport_cost = max(option_total - flight_leg_cost, 0.0) if flight_leg_cost > 0 else 0.0
        else:
            flight_used = False
            transport_cost = option_total
    if flight is None and flight_used:
        missing.append("flight")
    if hotel is None:
        missing.append("hotel")

    travelers = max(1, int(travelers or 1))
    rooms = max(1, int(rooms or 1))
    total = (flight_cost if flight_used else 0.0) + hotel_cost + transport_cost
    remaining = budget - total
    used_pct = (total / budget * 100.0) if budget > 0 else 0.0

    if missing and total <= 0:
        verdict = "unavailable"
        within_budget = False
    elif total > budget:
        verdict = "over"
        within_budget = False
    elif used_pct > COMFORTABLE_PCT:
        verdict = "tight"
        within_budget = True
    else:
        verdict = "comfortable"
        within_budget = True

    money = lambda value: format_money(value, currency)  # noqa: E731
    suggestions: list[str] = []
    if verdict == "unavailable":
        message = "No flight or hotel options were found for this trip."
        suggestions.append("Try a different destination, or check the provider settings.")
    elif verdict == "over":
        message = f"Total {money(total)} is over your {money(budget)} budget by {money(-remaining)}."
        if transport_mode and transport_mode != "flight":
            suggestions.append("Pick a cheaper transport mode, flight or hotel option.")
        else:
            suggestions.append("Pick a cheaper flight or hotel option.")
        suggestions.append(f"Raise the budget by {money(-remaining)}, or shorten the trip.")
    elif verdict == "tight":
        message = (
            f"Total {money(total)} uses {used_pct:.0f}% of your {money(budget)} budget. "
            f"Only {money(remaining)} is left for food and local travel."
        )
        suggestions.append("Keep a small buffer for food, local transport and shopping.")
    else:
        message = (
            f"Total {money(total)} is {used_pct:.0f}% of your {money(budget)} budget "
            f"({money(remaining)} left for food and activities)."
        )

    group_note = ""
    if travelers > 1:
        group_note = (
            f" For {travelers} travellers ({rooms} room(s)): "
            f"{money(total / travelers)} per person."
        )
        message += group_note

    return BudgetReport(
        budget=budget,
        currency=currency,
        flight_cost=flight_cost if flight_used else 0.0,
        hotel_cost=hotel_cost,
        transport_cost=round(transport_cost, 2),
        transport_mode=transport_mode,
        transport_label=transport_label,
        total=round(total, 2),
        remaining=round(remaining, 2),
        used_pct=round(used_pct, 1),
        verdict=verdict,
        within_budget=within_budget,
        message=message,
        suggestions=suggestions,
        iteration=iteration,
        missing=missing,
        travelers=travelers,
        rooms=rooms,
        per_person_total=round(total / travelers, 2),
    )


def recommended_pair(
    flights: list[dict] | None, hotels: list[dict] | None
) -> tuple[dict | None, dict | None]:
    """The provider returns the recommended option first; fall back to cheapest."""
    flight = flights[0] if flights else None
    hotel = hotels[0] if hotels else None
    if flight is None and flights:
        flight = min(flights, key=lambda o: o["price"])
    if hotel is None and hotels:
        hotel = min(hotels, key=lambda o: o["total_price"])
    return flight, hotel
