"""Deterministic budget rules for the Budget Critic agent.

No LLM is involved here: the total is recomputed from the selected (or
recommended) flight and hotel prices and compared with the user's budget.
Same inputs always give the same verdict.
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
    total: float = 0.0
    remaining: float = 0.0
    used_pct: float = 0.0
    verdict: str = "over"  # comfortable | tight | over | unavailable
    within_budget: bool = False
    message: str = ""
    suggestions: list[str] = field(default_factory=list)
    iteration: int = 0
    missing: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate(
    flight: dict | None,
    hotel: dict | None,
    budget: float,
    currency: str,
    *,
    iteration: int = 0,
) -> BudgetReport:
    """Grade one flight + one hotel combination against the budget."""
    budget = float(budget)
    flight_cost = float(flight["price"]) if flight else 0.0
    hotel_cost = float(hotel["total_price"]) if hotel else 0.0
    missing: list[str] = []
    if flight is None:
        missing.append("flight")
    if hotel is None:
        missing.append("hotel")

    total = flight_cost + hotel_cost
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

    return BudgetReport(
        budget=budget,
        currency=currency,
        flight_cost=flight_cost,
        hotel_cost=hotel_cost,
        total=total,
        remaining=remaining,
        used_pct=round(used_pct, 1),
        verdict=verdict,
        within_budget=within_budget,
        message=message,
        suggestions=suggestions,
        iteration=iteration,
        missing=missing,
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
