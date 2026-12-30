"""Prompt builders and deterministic fallback writers for the itinerary and
final-response agents.

If ``GROQ_API_KEY`` is missing (or the LLM call fails), the fallback writers
build a readable Markdown plan from the same state, so the graph completes in
offline demo mode as well.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from planning.budget import format_money
from planning.parser import TripRequest
from tools import routes as route_tools


def _trip(state: dict[str, Any]) -> TripRequest:
    return TripRequest(**state["trip"])


def _trip_stops(trip: TripRequest) -> list[str]:
    """Ordered stops after the origin, ending with the main destination."""
    stops = [name for name in (trip.stopovers or []) if name]
    if trip.destination_city and (
        not stops or stops[-1].lower() != trip.destination_city.lower()
    ):
        stops.append(trip.destination_city)
    return stops or [trip.destination_city]


def _destination_label(trip: TripRequest) -> str:
    stops = _trip_stops(trip)
    return " & ".join(stops) if len(stops) > 1 else trip.destination_city


def _route_label(trip: TripRequest) -> str:
    return " → ".join(_trip_stops(trip))


def _day_stops(days: int, stops: list[str]) -> list[str]:
    """Spread the trip days across the stops, in visit order."""
    if not stops:
        return [""] * days
    if len(stops) == 1 or days <= 1:
        return [stops[0]] * days
    active = stops[:min(len(stops), days)]
    counts = [1] * len(active)
    remaining = days - len(active)
    for index in range(remaining):
        counts[index % len(active)] += 1
    plan: list[str] = []
    for stop, count in zip(active, counts):
        plan.extend([stop] * count)
    return plan

def _transports(state: dict[str, Any]) -> list[dict]:
    """Transport modes with the selected (or recommended) flight fare applied."""
    flight = state.get("selected_flight")
    if not flight:
        flights = state.get("flight_options") or []
        flight = flights[0] if flights else None
    return route_tools.finalize_transport_options(state.get("transport_options") or [], flight)


def _short_date(iso: str) -> str:
    try:
        return date.fromisoformat(iso).strftime("%a, %d %b %Y").replace(" 0", " ")
    except ValueError:
        return iso


def _source_label(option: dict | None) -> str:
    if not option:
        return "not available"
    return "estimated price" if option.get("source") == "estimate" else "live provider price"


def _rainy_days(state: dict[str, Any]) -> set[int]:
    replan = state.get("replan") or {}
    return {int(day) for day in (replan.get("days") or [])}


def _replan_block(state: dict[str, Any]) -> str:
    replan = state.get("replan") or {}
    if not replan:
        return ""
    return f"\nLive re-plan: {replan.get('summary') or 'bad weather on some days.'}\n"


def _replan_reason(replan: dict[str, Any]) -> str:
    days = replan.get("days") or []
    labels = ", ".join(f"Day {int(day) + 1}" for day in days)
    return str(replan.get("summary") or f"Rain risk on {labels}").strip()


def _stops_text(stops: int) -> str:
    if stops <= 0:
        return "non-stop"
    return f"{stops} stop" if stops == 1 else f"{stops} stops"


def _flight_line(flight: dict | None, currency: str) -> str:
    if not flight:
        return "No flight selected"
    travelers = max(1, int(flight.get("travelers") or 1))
    group = ""
    if travelers > 1:
        per_person = flight.get("price_per_person") or round(float(flight["price"]) / travelers)
        group = f" for {travelers} travellers ({format_money(per_person, currency)} per person)"
    return (
        f"{flight.get('airline')} {flight.get('flight_number')} "
        f"({flight.get('origin')} -> {flight.get('destination')}), "
        f"departs {flight.get('depart_time', '-')}, {_stops_text(int(flight.get('stops', 0)))}, "
        f"{flight.get('duration', '-')}, round trip{group} {format_money(flight['price'], currency)} "
        f"({_source_label(flight)})"
    )


def _hotel_line(hotel: dict | None, currency: str) -> str:
    if not hotel:
        return "No hotel selected"
    stars = f"{hotel.get('stars')}-star, " if hotel.get("stars") else ""
    rating = f"rating {hotel.get('rating')}/5, " if hotel.get("rating") else ""
    rooms = max(1, int(hotel.get("rooms") or 1))
    rooms_text = f", {rooms} room(s)" if rooms > 1 else ""
    return (
        f"{hotel.get('name')} ({stars}{rating}area: {hotel.get('area', '-')}), "
        f"{hotel.get('nights')} night(s){rooms_text} at {format_money(hotel.get('price_per_night', 0), currency)}"
        f"/night, total {format_money(hotel['total_price'], currency)} ({_source_label(hotel)})"
    )


def _group_line(trip: TripRequest, currency: str) -> str:
    if trip.travelers <= 1 and trip.persona == "solo":
        return ""
    return (
        f"- Group: {trip.travelers} traveller(s) ({trip.persona}), {trip.rooms} room(s), "
        f"about {format_money(trip.budget / max(trip.travelers, 1), currency)} budget per person\n"
    )


# --------------------------------------------------------------------------- #
# Itinerary agent
# --------------------------------------------------------------------------- #

def build_itinerary_prompt(state: dict[str, Any]) -> tuple[str, str]:
    trip = _trip(state)
    currency = trip.currency
    report = state.get("budget_report") or {}
    flight = state.get("selected_flight")
    hotel = state.get("selected_hotel")
    remaining = float(report.get("remaining") or 0)
    daily = max(remaining, 0) / max(trip.days, 1)

    system = (
        "You are an expert travel planner. You write practical, budget-aware "
        "day-by-day itineraries in clean Markdown. Use only the trip facts given "
        "to you. Never change prices, dates, flight numbers or hotel names."
    )
    stop_line = ""
    if trip.stopovers:
        stop_line = (
            f"- Route stops (in order): {_route_label(trip)} "
            f"(stopovers: {', '.join(trip.stopovers)})\n"
        )
    geo_block = ""
    geo_plan = state.get("geo_plan") or {}
    if geo_plan.get("days"):
        geo_lines = [
            "Geo-clustered day plan (keep each day inside its zone; never move a stop to another day):"
        ]
        for day in geo_plan["days"]:
            names = ", ".join(
                f"{entry['name']}{' (indoor)' if entry.get('indoor') else ''}"
                for entry in day.get("attractions") or []
            )
            geo_lines.append(
                f"- Day {day['day']} — {day['stop']} · zone: {day['zone']} "
                f"(radius {day['radius_km']} km): {names}"
            )
        geo_block = "\n".join(geo_lines) + "\n\n"
        system += (
            " Follow the geo-clustered day plan: each day stays in its own zone; "
            "do not put a spot from one day's zone on another day."
        )
    user = f"""Plan a {trip.days}-day trip from {trip.origin_city} to {_destination_label(trip)}, {trip.destination_country}.

Trip facts:
{stop_line}{_group_line(trip, currency)}- Dates: {trip.start_date} to {trip.end_date} ({trip.days} days, {trip.nights} nights)
- Budget: {format_money(trip.budget, currency)}
- Flight: {_flight_line(flight, currency)}
- Hotel: {_hotel_line(hotel, currency)}
- Budget check: {report.get('message', '')}
- Money left for food, local travel and activities: {format_money(remaining, currency)} (about {format_money(daily, currency)} per day)

{geo_block}Write the itinerary as Markdown:
- One section per day: "### Day N — <weekday, date> · <short theme>".
- Day 1: arrival, airport transfer, hotel check-in, light evening plan.
- Last day: check-out and airport transfer for the return flight.
- Each day has Morning, Afternoon and Evening bullets plus a "Daily spend" line. Keep every day compact: one short sentence per bullet.
- Keep the sum of all "Daily spend" amounts within the money left for food and activities when possible; if it is negative, say the plan is over budget and suggest free or low-cost activities.
- Do not repeat flight, hotel or budget tables; those are added separately.
- The flight arrives at airport {trip.destination_iata}. If {trip.destination_city} is a hill town or a different city, include the road transfer from that airport.
- Destination tips must be realistic for {trip.destination_city}. If a price is estimated, call it an estimate."""
    replan = state.get("replan") or {}
    if replan:
        day_labels = ", ".join(f"Day {int(day) + 1}" for day in replan.get("days") or [])
        user += (
            f"\n\nLIVE RE-PLAN — bad weather on {day_labels}: {replan.get('summary', '')}\n"
            "On those days, remove outdoor treks, day trips and long walks. Replace them with "
            "indoor ideas: cafés, museums, galleries, local markets, craft workshops, temples "
            "or a cooking class near the hotel. Keep the day compact with short travel. "
            "Add one short line at the end of those days that says the plan changed for the rain."
        )
    if trip.stopovers:
        system += (
            " This is a multi-stop trip. Split the days across the stops in visit order "
            f"({_route_label(trip)}). Show the road transfer on the day the stop changes."
        )
    return system, user


_FALLBACK_THEMES = [
    ("City highlights", "Explore the central landmarks and main market on foot or by local transit.",
     "Visit a well-rated museum or monument.", "Try a local restaurant near the hotel."),
    ("Old town & culture", "Walk through the historic quarter and its temples, churches or heritage streets.",
     "Join a short guided walking tour or a local cooking class.", "Watch a cultural show or stroll along the waterfront."),
    ("Nature & parks", "Spend the morning in a popular park, garden or viewpoint.",
     "Take a short day trip to a nearby natural attraction.", "Relax at a cafe and plan the next day."),
    ("Sights & shopping", "Cover the remaining top sights you care about.",
     "Shop for local crafts and souvenirs at a market.", "Have dinner at a street-food lane."),
    ("Slow day", "Sleep in and enjoy a relaxed breakfast.",
     "Pick one favourite spot to revisit.", "Pack and prepare for departure."),
]


def fallback_itinerary(state: dict[str, Any]) -> str:
    trip = _trip(state)
    currency = trip.currency
    report = state.get("budget_report") or {}
    flight = state.get("selected_flight")
    hotel = state.get("selected_hotel")
    remaining = float(report.get("remaining") or 0)
    daily_budget = remaining / max(trip.days, 1) if remaining > 0 else 0
    start = date.fromisoformat(trip.start_date)
    stops = _trip_stops(trip)
    multi = len(stops) > 1
    day_stops = _day_stops(trip.days, stops)
    rainy_days = _rainy_days(state)
    geo_plan = state.get("geo_plan") or {}
    geo_days = {int(day["day"]): day for day in geo_plan.get("days") or []}
    mode = str(report.get("transport_mode") or "")
    transport_label = report.get("transport_label") or mode

    lines: list[str] = []
    for index in range(trip.days):
        day_date = start + timedelta(days=index)
        header_date = day_date.strftime("%a, %d %b %Y").replace(" 0", " ")
        hotel_name = hotel.get("name") if hotel else "your hotel"
        area = (hotel.get("area") if hotel else "") or trip.destination_city
        stop = day_stops[index] if index < len(day_stops) else trip.destination_city
        prev_stop = day_stops[index - 1] if index > 0 and index - 1 < len(day_stops) else None
        at_main_dest = stop.lower() == trip.destination_city.lower()
        stay_name = hotel_name if at_main_dest else f"a hotel in {stop}"
        stay_area = area if at_main_dest else stop
        stop_changed = multi and prev_stop is not None and prev_stop.lower() != stop.lower()
        day_tag = f" · {stop}" if multi else ""
        is_rainy = index in rainy_days
        geo_day = geo_days.get(index + 1) or {}
        geo_attr = list(geo_day.get("attractions") or [])
        geo_zone = geo_day.get("zone") or ""
        if is_rainy:
            indoor = [entry for entry in geo_attr if entry.get("indoor")]
            if indoor:
                geo_attr = indoor
            elif geo_attr:
                geo_attr = []  # no indoor stop in the zone: use generic indoor ideas
        if index == 0:
            theme = "Arrival · rain plan" if is_rainy else "Arrival"
            airline = (
                f"{flight.get('airline')} {flight.get('flight_number')}"
                if flight else "your flight"
            )
            lines.append(f"### Day 1 — {header_date} · {theme}{day_tag}")
            if multi:
                lines.append(f"- **Afternoon:** Arrive at {stop} (nearest airport {trip.destination_iata}) on {airline}. Take the transfer to {stay_name} and check in.")
                evening_line = (
                    f"Coffee and dinner at an indoor café near {stay_area} while it rains."
                    if is_rainy else
                    (f"Easy walk around {stay_area} and visit {geo_attr[0]['name']}, then dinner nearby."
                     if geo_attr else f"Easy walk around {stay_area}, then dinner nearby.")
                )
                lines.append(f"- **Evening:** {evening_line}")
            else:
                lines.append(f"- **Afternoon:** Arrive at {trip.destination_city} ({trip.destination_iata}) on {airline}. Take the airport transfer to {hotel_name} in {area} and check in.")
                evening_line = (
                    f"Coffee and dinner at an indoor café near {area} while it rains."
                    if is_rainy else
                    (f"Easy walk around {area} and visit {geo_attr[0]['name']}, then dinner nearby."
                     if geo_attr else f"Easy walk around {area}, then dinner nearby.")
                )
                lines.append(f"- **Evening:** {evening_line}")
        elif index == trip.days - 1:
            lines.append(f"### Day {index + 1} — {header_date} · {'Departure · rain plan' if is_rainy else 'Departure'}{day_tag}")
            if is_rainy:
                morning_line = "Slow breakfast at the hotel café, then a nearby indoor market or gallery before check-out."
            elif geo_attr:
                morning_line = f"Visit {geo_attr[0]['name']} ({geo_zone or stay_area}), then breakfast near the hotel."
            else:
                morning_line = f"Breakfast, then explore a spot near {stay_area} that you missed earlier."
            lines.append(f"- **Morning:** {morning_line}")
            if multi:
                lines.append(f"- **Afternoon:** Check out of {stay_name} and leave for the airport ({trip.destination_iata}) in time for the return flight.")
            else:
                lines.append(f"- **Afternoon:** Check out of {hotel_name} and leave for the airport in time for the return flight.")
            lines.append("- **Evening:** Return flight home.")
        else:
            if geo_attr:
                names = [entry["name"] for entry in geo_attr]
                theme = f"{geo_zone or 'Local zone'} · {names[0]}"
                if is_rainy:
                    theme = f"Rain plan · {geo_zone or 'Local zone'} · {names[0]}"
                morning = f"Start in {geo_zone or stay_area}: visit {names[0]}."
                if stop_changed:
                    morning = f"Check out and travel from {prev_stop} to {stop}, check in at {stay_name}, then visit {names[0]}."
                afternoon = (
                    f"Stay in the same zone and visit {names[1]}." if len(names) > 1
                    else "Lunch at a café near the zone, then browse the local market."
                )
                evening = (
                    f"Visit {names[2]}, then dinner nearby in {geo_zone or stay_area}."
                    if len(names) > 2 else "Try a local café or cooking class, then dinner nearby."
                )
            elif is_rainy:
                theme = "Rain plan: indoor cafés, museums & markets"
                morning = f"Visit a museum, gallery or indoor workshop near {stay_area}."
                afternoon = "Lunch at a café, then browse a covered local market or craft shop."
                evening = "Try a cooking class or a cosy café, then dinner nearby."
            else:
                theme, morning, afternoon, evening = _FALLBACK_THEMES[(index - 1) % len(_FALLBACK_THEMES)]
            lines.append(f"### Day {index + 1} — {header_date} · {theme}{day_tag}")
            if stop_changed:
                lines.append(f"- **Morning:** {morning}")
                lines.append(f"- **Afternoon:** {afternoon}")
                lines.append(f"- **Evening:** {evening} (in {stop})")
            else:
                lines.append(f"- **Morning:** {morning}")
                lines.append(f"- **Afternoon:** {afternoon}")
                lines.append(f"- **Evening:** {evening}")
            if is_rainy:
                lines.append("- **Weather:** Rain risk this day — outdoor plans replaced with indoor stops.")
        if daily_budget > 0:
            lines.append(f"- **Daily spend:** about {format_money(daily_budget, currency)} for food, local travel and entry fees.")
        else:
            lines.append("- **Daily spend:** budget is already used by transport and hotel; choose free or low-cost activities.")
        lines.append("")
    if multi:
        lines.append(f"- **Route note:** Travel between stops by road; the selected mode is {transport_label or 'shown in How to Reach'}.")
    if state.get("replan"):
        lines.append(f"- **Re-plan note:** {_replan_reason(state['replan'])}")
    return "\n".join(lines).strip()


# --------------------------------------------------------------------------- #
# Final response agent
# --------------------------------------------------------------------------- #

def _destination_lines(state: dict[str, Any]) -> list[str]:
    """Compact markdown lines from the Destination Research agent."""
    info = state.get("destination_info") or {}
    if not info:
        return []
    lines: list[str] = []
    attractions = [a.get("name", "") for a in (info.get("attractions") or []) if a.get("name")]
    if attractions:
        lines.append(f"- **Places to see:** {', '.join(attractions[:8])}")
    event_info = info.get("events") or {}
    event_items = event_info.get("events") or []
    if event_items:
        labels = []
        for item in event_items[:4]:
            when = item.get("date") or ""
            venue = f" ({item['venue']})" if item.get("venue") else ""
            labels.append(f"{item.get('name', '')}{' — ' + when if when else ''}{venue}")
        lines.append(f"- **Events & news:** {'; '.join(labels)}")
    elif event_info.get("note"):
        lines.append(f"- **Events & news:** {event_info['note']}")
    weather_info = info.get("weather") or {}
    if weather_info.get("message"):
        lines.append(f"- **Weather:** {weather_info['message']}")
    for tip in info.get("tips") or []:
        lines.append(f"- **Tip:** {tip}")
    return lines


def build_final_prompt(state: dict[str, Any]) -> tuple[str, str]:
    trip = _trip(state)
    currency = trip.currency
    report = state.get("budget_report") or {}
    flight = state.get("selected_flight")
    hotel = state.get("selected_hotel")
    iteration = state.get("budget_iterations", 0)
    transport_lines = route_tools.transport_summary_lines(_transports(state), currency)
    transport_block = "\n".join(transport_lines) if transport_lines else "- not available"
    route_extra = ""
    if trip.stopovers:
        route_extra = f"\nRoute stops (in order): {_route_label(trip)}"
    group_text = ""
    if trip.travelers > 1 or trip.persona != "solo":
        group_text = (
            f"\nGroup: {trip.travelers} traveller(s) ({trip.persona}), {trip.rooms} room(s) — "
            "show the total for the group and the per-person share in the budget check."
        )
    mode_line = ""
    if report.get("transport_mode"):
        mode_line = (
            f"Selected transport mode: {report.get('transport_label') or report.get('transport_mode')} "
            f"(transport cost in budget: {format_money(float(report.get('transport_cost') or 0), currency)})\n"
        )

    system = (
        "You are a professional AI travel booking assistant. You format the final "
        "travel plan in clean Markdown. Never change any price, date, flight number "
        "or hotel name that you are given. Keep estimated prices labelled as estimates."
    )
    user = f"""Build the final travel response for the user.{_replan_block(state)}

User request: {trip.raw_query}
Trip: {trip.days} days, {trip.origin_city} to {_destination_label(trip)}, {trip.start_date} to {trip.end_date}{route_extra}{group_text}
Budget: {format_money(trip.budget, currency)}
Budget critic rounds: {iteration} automatic retry round(s). Final verdict: {report.get('verdict')}.
{mode_line}Selected flight: {_flight_line(flight, currency)}
Selected hotel: {_hotel_line(hotel, currency)}
Budget report: {report.get('message', '')}
Remaining: {format_money(float(report.get('remaining') or 0), currency)}

How to reach — all transport modes (time, round-trip cost, towns on the way):
{transport_block}

Destination research (places, events, weather, practical notes):
{chr(10).join(_destination_lines(state)) or '- not available'}

Day-by-day itinerary (already written):
{state.get('itinerary', '')}

Format the final answer in Markdown with these exact sections:
## 1. Trip Summary
## 2. Selected Flight
## 3. Hotel
## 4. How to Reach (all transport modes)
## 5. Day-by-Day Itinerary
## 6. Budget Check
## 7. Final Recommendations

Rules:
- Keep the itinerary content from above under section 5.
- Section 4 must list every mode given above with its time, cost, towns on the way, and name the cheapest and the fastest mode.
- Mention that the flight/hotel data is estimated when its source is estimate, and that live prices must be verified at booking.
- Section 6 must show budget, the selected transport mode cost, flight cost (when flying), hotel cost, total and remaining amount.
- End with 2-3 practical recommendations.
- Be concise: keep the whole answer short, with no filler and no repeated sentences."""
    return system, user


def fallback_final(state: dict[str, Any]) -> str:
    trip = _trip(state)
    currency = trip.currency
    report = state.get("budget_report") or {}
    flight = state.get("selected_flight")
    hotel = state.get("selected_hotel")
    iteration = state.get("budget_iterations", 0)
    verdict = report.get("verdict", "unknown")
    estimated = any(
        opt and opt.get("source") == "estimate" for opt in (flight, hotel)
    )

    lines: list[str] = []
    destination_label = _destination_label(trip)
    lines.append(f"# {trip.days}-Day {destination_label} Trip Plan")
    lines.append("")
    if trip.stopovers:
        route_text = (
            f"{trip.origin_city} ({trip.origin_iata}) → {_route_label(trip)} "
            f"({trip.destination_iata})"
        )
    else:
        route_text = (
            f"{trip.origin_city} ({trip.origin_iata}) → "
            f"{trip.destination_city} ({trip.destination_iata})"
        )
    lines.append(f"**Route:** {route_text}  ")
    lines.append(
        f"**Dates:** {_short_date(trip.start_date)} to {_short_date(trip.end_date)} "
        f"({trip.days} days, {trip.nights} nights)  "
    )
    lines.append(f"**Budget:** {format_money(trip.budget, currency)}")
    if trip.travelers > 1 or trip.persona != "solo":
        lines.append(
            f"  \n**Group:** {trip.travelers} traveller(s) ({trip.persona}) · {trip.rooms} room(s)"
        )
    replan = state.get("replan") or {}
    if replan:
        lines.append(f"  \n**Live re-plan:** {_replan_reason(replan)}")
    lines.append("")

    lines.append("## 1. Trip Summary")
    if trip.stopovers:
        summary_stops = (
            f" via {', '.join(trip.stopovers)} to {trip.destination_city}, "
            f"{trip.destination_country}"
        )
    else:
        summary_stops = f" to {trip.destination_city}, {trip.destination_country}"
    lines.append(
        f"A {trip.days}-day trip{summary_stops}, "
        f"with a total budget of {format_money(trip.budget, currency)}. "
        f"Budget verdict: **{verdict}** after {iteration} automatic retry round(s)."
    )
    destination_lines = _destination_lines(state)
    if destination_lines:
        lines.append("")
        lines.append("**Destination research:**")
        lines.extend(destination_lines)
    lines.append("")

    lines.append("## 2. Selected Flight")
    if flight:
        lines.append(f"- **Airline / flight:** {flight.get('airline')} {flight.get('flight_number')}")
        lines.append(f"- **Route:** {flight.get('origin')} → {flight.get('destination')}")
        lines.append(
            f"- **Timing:** departs {flight.get('depart_time', '-')}, arrives "
            f"{flight.get('arrive_time', '-')}, {_stops_text(int(flight.get('stops', 0)))}, "
            f"duration {flight.get('duration', '-')}"
        )
        if flight.get("refundable"):
            lines.append("- **Fare type:** refundable")
        lines.append(
            f"- **Price:** {format_money(flight['price'], currency)} (round trip, 1 adult, "
            f"{_source_label(flight)})"
        )
        lines.append(f"- _{flight.get('note', '')}_")
    else:
        lines.append("No flight option was available for this request.")
    lines.append("")

    lines.append("## 3. Hotel")
    if hotel:
        stars = f"{hotel.get('stars')}-star, " if hotel.get("stars") else ""
        rating = f"rating {hotel.get('rating')}/5, " if hotel.get("rating") else ""
        lines.append(f"- **Hotel:** {hotel.get('name')}")
        lines.append(f"- **Category / area:** {stars}{rating}{hotel.get('area', '-')}")
        lines.append(
            f"- **Stay:** {hotel.get('nights')} night(s) at "
            f"{format_money(hotel.get('price_per_night', 0), currency)}/night"
        )
        lines.append(
            f"- **Total stay price:** {format_money(hotel['total_price'], currency)} "
            f"({_source_label(hotel)})"
        )
        lines.append(f"- _{hotel.get('note', '')}_")
    else:
        lines.append("No hotel option was available for this request.")
    lines.append("")

    lines.append("## 4. How to Reach (all transport modes)")
    lines.append(route_tools.transport_markdown(_transports(state), currency))
    lines.append("")

    lines.append("## 5. Day-by-Day Itinerary")
    lines.append(state.get("itinerary", ""))
    lines.append("")

    lines.append("## 6. Budget Check")
    lines.append("| Item | Cost |")
    lines.append("| --- | --- |")
    lines.append(f"| Budget | {format_money(report.get('budget', trip.budget), currency)} |")
    transport_mode = str(report.get("transport_mode") or "")
    transport_cost = float(report.get("transport_cost") or 0)
    transport_label = report.get("transport_label") or transport_mode
    if transport_mode and transport_mode != "flight":
        lines.append(f"| Transport — {transport_label} | {format_money(transport_cost, currency)} |")
        lines.append(f"| Flight | Not used |")
    else:
        lines.append(f"| Flight (round trip) | {format_money(report.get('flight_cost', 0), currency)} |")
        if transport_cost > 0:
            lines.append(f"| Road transfer (shared) | {format_money(transport_cost, currency)} |")
    lines.append(f"| Hotel ({trip.nights} nights) | {format_money(report.get('hotel_cost', 0), currency)} |")
    lines.append(f"| **Total** | **{format_money(report.get('total', 0), currency)}** |")
    report_travelers = max(1, int(report.get("travelers") or trip.travelers or 1))
    if report_travelers > 1:
        per_person = report.get("per_person_total") or float(report.get("total", 0)) / report_travelers
        lines.append(
            f"| Per person ({report_travelers} travellers) | {format_money(per_person, currency)} |"
        )
    remaining = float(report.get("remaining") or 0)
    if remaining >= 0:
        lines.append(f"| Left for food & activities | {format_money(remaining, currency)} |")
    else:
        lines.append(f"| **Over budget by** | **{format_money(-remaining, currency)}** |")
    lines.append("")
    lines.append(f"- **Verdict:** {verdict} ({report.get('used_pct', 0)}% of budget used)")
    lines.append(f"- {report.get('message', '')}")
    for suggestion in report.get("suggestions") or []:
        lines.append(f"- {suggestion}")
    lines.append("")

    lines.append("## 7. Final Recommendations")
    if replan:
        lines.append(
            "- Weather update: the plan for the rainy day(s) now uses indoor cafés, museums and "
            "local markets. Check the forecast again on the morning of travel."
        )
    if verdict == "over":
        lines.append("- The selected options exceed the budget. Pick a cheaper option or raise the budget before booking.")
    elif verdict == "tight":
        lines.append("- The plan is close to the budget limit. Track daily spending and keep a small buffer.")
    else:
        lines.append("- The plan fits the budget with room for food and activities.")
    if estimated:
        lines.append("- Flight and hotel prices are estimates. Set SERPAPI_KEY for live Google Flights / Google Hotels prices, and verify all prices before booking.")
    else:
        lines.append("- Prices come from live Google Flights / Google Hotels offers (via SerpApi). They can change; verify before booking.")
    transports = _transports(state)
    has_live_rail = any(
        o.get("mode") in ("train", "bus")
        and any(leg.get("live") for leg in o.get("legs") or [])
        for o in transports
    )
    if not has_live_rail:
        lines.append(
            "- Train and bus fares/availability are estimates. Set RAILCORE_KEY (train) and "
            "UPSCRAPE_API_KEY (bus) for live fares and seats."
        )
    if transport_mode and transport_mode != "flight":
        lines.append(
            f"- The budget above includes the selected transport mode: {transport_label} "
            f"({format_money(transport_cost, currency)} round trip). Flight fare is not included."
        )
    if trip.stopovers:
        lines.append(
            f"- Multi-stop route: {_route_label(trip)}. Book a stay in each stop and keep "
            "buffer time for the road transfers between stops."
        )
    cheapest = next((o for o in transports if o.get("cheapest")), None)
    if cheapest and cheapest.get("mode") in ("train", "bus"):
        if transport_mode and transport_mode != "flight":
            tip_tail = "This is the selected transport mode in the budget above."
        else:
            tip_tail = "The budget above assumes the flight."
        lines.append(
            f"- Travel cost tip: {cheapest.get('label')} is cheaper than flying — about "
            f"{format_money(cheapest.get('total_cost', 0), currency)} round trip, "
            f"{cheapest.get('total_duration', '-')} each way. {tip_tail}"
        )
    lines.append("- Book flights and hotels early, and keep digital and printed copies of your itinerary.")
    return "\n".join(lines).strip() + "\n"
