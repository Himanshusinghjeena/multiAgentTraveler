"""LangGraph workflow for TripMate Pro.

Upgrades over a linear pipeline:

1. **Parallel search** — ``flight_agent`` and ``hotel_agent`` fan out together
   from ``parse_request`` and join at ``budget_critic``.
2. **Cyclic budget critic** — when the recommended flight + hotel is over the
   budget, ``budget_critic`` routes to ``tighten`` which lowers price caps and
   loops back to both search agents. Bounded by ``MAX_BUDGET_RETRIES`` and
   ``MAX_TOTAL_LOOPS`` so it can never spin forever.
3. **Human in the loop** — before the itinerary is written, ``human_review``
   calls ``interrupt()`` and pauses. The API resumes the same thread with
   ``Command(resume=decision)``; the user can approve selected options, ask for
   cheaper ones, or change the budget.
"""

from __future__ import annotations

import logging
import operator
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any, Callable, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

import config
import storage
from planning import budget as budget_rules
from planning import writing
from planning.parser import ParseError, TripRequest, parse_request
from tools import clustering, destination as destination_tools, weather
from tools.flights import search_flights
from tools.hotels import search_hotels
from tools.llm import generate, get_llm
from tools.routes import finalize_transport_options, search_transport

logger = logging.getLogger("tripmate.backend")


class TravelState(TypedDict, total=False):
    thread_id: str
    user_query: str
    trip: dict[str, Any]
    flight_options: list[dict[str, Any]]
    hotel_options: list[dict[str, Any]]
    transport_options: list[dict[str, Any]]
    selected_flight: dict[str, Any] | None
    selected_hotel: dict[str, Any] | None
    selected_transport: dict[str, Any] | None
    max_flight_price: float | None
    max_hotel_price: float | None
    budget_iterations: int
    total_loops: int
    budget_report: dict[str, Any] | None
    approved: bool
    approval_decision: dict[str, Any] | None
    itinerary: str
    final_answer: str
    writer: str
    weather: dict[str, Any] | None
    replan: dict[str, Any] | None
    geo_plan: dict[str, Any] | None
    supervisor_plan: dict[str, Any] | None
    destination_info: dict[str, Any] | None
    events: Annotated[list[dict[str, Any]], operator.add]
    llm_calls: int
    status: str
    error: str | None


def _event(agent: str, status: str, detail: str, *, started_at: float | None = None,
           finished_at: float | None = None, **extra: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "agent": agent,
        "status": status,
        "detail": detail,
        "iteration": extra.pop("iteration", 0),
    }
    if started_at is not None and finished_at is not None:
        event["started_at"] = started_at
        event["finished_at"] = finished_at
        event["duration_ms"] = int(round((finished_at - started_at) * 1000))
    event.update(extra)
    return event


def _money(amount: float, currency: str) -> str:
    return budget_rules.format_money(amount, currency)


def _choose_transport(
    transports: list[dict[str, Any]] | None,
    flight: dict[str, Any] | None,
    hotel: dict[str, Any] | None,
    budget: float,
    *,
    preferred_id: str | None = None,
) -> dict[str, Any] | None:
    """Pick the transport mode used by the budget critic.

    An explicit user choice wins. Otherwise the flight is used when flight +
    hotel fits the budget; when it does not, the cheapest mode that fits with
    the hotel is chosen (for example a bus or train), falling back to the
    cheapest transport option.
    """
    if not transports:
        return None
    options = finalize_transport_options(transports, flight)
    if not options:
        return None
    if preferred_id:
        for option in options:
            if option.get("id") == preferred_id or option.get("mode") == preferred_id:
                return option
    hotel_cost = float(hotel["total_price"]) if hotel else 0.0
    flight_cost = float(flight["price"]) if flight else 0.0
    flight_option = next((o for o in options if o.get("mode") == "flight"), None)
    if flight is not None and flight_option is not None and flight_cost + hotel_cost <= float(budget):
        return flight_option
    if flight is None and hotel is not None and hotel_cost <= float(budget):
        return options[0]
    viable = [
        option for option in options
        if float(option.get("total_cost") or 0) + hotel_cost <= float(budget)
    ]
    if viable:
        return min(viable, key=lambda option: float(option.get("total_cost") or 0))
    return options[0]


def _write_itinerary(state: dict[str, Any], llm_factory: Callable) -> tuple[str, str]:
    """Write the day-by-day itinerary: LLM when available, template otherwise."""
    writer = "template"
    itinerary = ""
    llm = None
    try:
        llm = llm_factory()
    except Exception:  # noqa: BLE001
        logger.exception("LLM factory failed; using template writer")
    if llm is not None:
        system, user = writing.build_itinerary_prompt(state)
        try:
            itinerary = generate(llm, system, user).strip()
            writer = "llm"
        except Exception:  # noqa: BLE001 - fall back to the template writer
            logger.exception("itinerary LLM call failed; using template writer")
    if not itinerary:
        itinerary = writing.fallback_itinerary(state)
    return itinerary, writer


def _write_final(state: dict[str, Any], llm_factory: Callable) -> tuple[str, str]:
    """Write the final Markdown answer: LLM when available, template otherwise."""
    writer = "template"
    answer = ""
    llm = None
    try:
        llm = llm_factory()
    except Exception:  # noqa: BLE001
        logger.exception("LLM factory failed; using template writer")
    if llm is not None:
        system, user = writing.build_final_prompt(state)
        try:
            answer = generate(llm, system, user).strip()
            writer = "llm"
        except Exception:  # noqa: BLE001
            logger.exception("final LLM call failed; using template writer")
    if not answer:
        answer = writing.fallback_final(state)
    return answer, writer


# --------------------------------------------------------------------------- #
# Node factories (providers are injected so tests can swap them)
# --------------------------------------------------------------------------- #

def _make_nodes(flight_search: Callable, hotel_search: Callable, llm_factory: Callable,
                transport_search: Callable = search_transport):
    def parse_request_node(state: TravelState) -> dict[str, Any]:
        t0 = time.time()
        try:
            trip = parse_request(state.get("user_query", ""))
        except ParseError as exc:
            message = str(exc)
            return {
                "status": "error",
                "error": message,
                "events": [_event("parse_request", "error", message, started_at=t0, finished_at=time.time())],
            }
        detail = (
            f"{trip.days}-day trip {trip.origin_iata} → {trip.destination_iata}, "
            f"budget {_money(trip.budget, trip.currency)} ({trip.currency})"
        )
        return {
            "trip": trip.model_dump(),
            "status": "planning",
            "error": None,
            "events": [_event("parse_request", "done", detail, started_at=t0, finished_at=time.time())],
        }

    def supervisor(state: TravelState) -> dict[str, Any]:
        """Orchestrator: reads the parsed request and picks the worker agents.

        Deterministic on purpose (no LLM call): the same request always routes
        the same way, and the workers run in parallel.
        """
        t0 = time.time()
        trip = TripRequest(**state["trip"])
        workers = ["flight_agent", "hotel_agent", "transport_agent", "destination_agent"]
        notes: list[str] = []
        if not trip.origin_iata or trip.origin_iata == trip.destination_iata:
            workers = [w for w in workers if w != "flight_agent"]
            notes.append("no flight leg needed")
        if trip.stopovers:
            notes.append(f"multi-stop: {trip.origin_city} -> " + " -> ".join(trip.stopovers) + f" -> {trip.destination_city}")
        plan = {
            "workers": workers,
            "mode": "parallel",
            "notes": notes,
            "needs_flight": "flight_agent" in workers,
            "needs_hotel": True,
            "needs_transport": True,
            "needs_destination": True,
        }
        detail = f"Routing to {len(workers)} worker(s) in parallel: " + ", ".join(w.removeprefix("_agent") for w in workers)
        if notes:
            detail += " · " + "; ".join(notes)
        return {
            "supervisor_plan": plan,
            "events": [_event("supervisor", "done", detail, started_at=t0, finished_at=time.time(), workers=workers)],
        }

    def destination_agent(state: TravelState) -> dict[str, Any]:
        t0 = time.time()
        trip = TripRequest(**state["trip"])
        try:
            info = destination_tools.research_destination(trip)
        except Exception:  # noqa: BLE001 - research must not crash the graph
            logger.exception("destination_agent failed")
            info = None
        if info:
            places_source = info["sources"].get("places", "none")
            events_count = len((info.get("events") or {}).get("events") or [])
            weather_msg = (info.get("weather") or {}).get("message") or "weather off"
            detail = (
                f"{len(info.get('attractions') or [])} place(s) [{places_source}], "
                f"{events_count} event(s) [{(info.get('events') or {}).get('source', 'none')}], {weather_msg}"
            )
            status = "done"
        else:
            detail = "Destination research unavailable"
            status = "error"
        return {
            "destination_info": info,
            "events": [_event("destination_agent", status, detail, started_at=t0, finished_at=time.time())],
        }

    def flight_agent(state: TravelState) -> dict[str, Any]:
        t0 = time.time()
        iteration = state.get("budget_iterations", 0)
        trip = TripRequest(**state["trip"])
        cap = state.get("max_flight_price")
        try:
            options = flight_search(trip, max_price=cap, limit=4)
        except Exception:  # noqa: BLE001 - an agent failure must not crash the graph
            logger.exception("flight_agent failed")
            options = []
        source = options[0].get("source", "none") if options else "none"
        detail = f"{len(options)} option(s) {trip.origin_iata}→{trip.destination_iata}"
        if cap is not None:
            detail += f", cap {_money(cap, trip.currency)}"
        detail += f" [{source}]"
        status = "done" if options else "error"
        if not options:
            detail = "No flight options found"
        return {
            "flight_options": options,
            "events": [_event(
                "flight_agent", status, detail,
                started_at=t0, finished_at=time.time(), iteration=iteration,
                count=len(options), source=source,
            )],
        }

    def hotel_agent(state: TravelState) -> dict[str, Any]:
        t0 = time.time()
        iteration = state.get("budget_iterations", 0)
        trip = TripRequest(**state["trip"])
        cap = state.get("max_hotel_price")
        try:
            options = hotel_search(trip, max_price=cap, limit=4)
        except Exception:  # noqa: BLE001
            logger.exception("hotel_agent failed")
            options = []
        source = options[0].get("source", "none") if options else "none"
        detail = f"{len(options)} option(s) in {trip.destination_city}, {trip.nights} night(s)"
        if cap is not None:
            detail += f", cap {_money(cap, trip.currency)}"
        detail += f" [{source}]"
        status = "done" if options else "error"
        if not options:
            detail = "No hotel options found"
        return {
            "hotel_options": options,
            "events": [_event(
                "hotel_agent", status, detail,
                started_at=t0, finished_at=time.time(), iteration=iteration,
                count=len(options), source=source,
            )],
        }

    def transport_agent(state: TravelState) -> dict[str, Any]:
        t0 = time.time()
        trip = TripRequest(**state["trip"])
        try:
            options = transport_search(trip)
        except Exception:  # noqa: BLE001 - a route failure must not crash the graph
            logger.exception("transport_agent failed")
            options = []
        cheapest = next((o for o in options if o.get("cheapest")), None)
        fastest = next((o for o in options if o.get("fastest")), None)
        modes = ", ".join(o.get("mode", "?") for o in options)
        detail = f"{len(options)} mode(s): {modes}" if options else "No transport options found"
        if cheapest and fastest:
            detail += (
                f"; cheapest {cheapest.get('label')} ({_money(cheapest.get('total_cost', 0), trip.currency)}), "
                f"fastest {fastest.get('label')} ({fastest.get('total_duration')})"
            )
        source = options[0].get("source", "estimate") if options else "none"
        return {
            "transport_options": options,
            "events": [_event(
                "transport_agent", "done" if options else "error", detail,
                started_at=t0, finished_at=time.time(), count=len(options), source=source,
            )],
        }

    def budget_critic(state: TravelState) -> dict[str, Any]:
        t0 = time.time()
        iteration = state.get("budget_iterations", 0)
        trip = TripRequest(**state["trip"])
        flights = state.get("flight_options") or []
        hotels = state.get("hotel_options") or []
        transports = state.get("transport_options") or []
        approved = bool(state.get("approved"))

        if approved and (state.get("selected_flight") or state.get("selected_hotel")):
            flight, hotel = state.get("selected_flight"), state.get("selected_hotel")
            picked_from = "selected"
        else:
            flight, hotel = budget_rules.recommended_pair(flights, hotels)
            picked_from = "recommended"

        selected_transport = state.get("selected_transport") if approved else None
        preferred_transport_id = (selected_transport or {}).get("id") if selected_transport else None
        transport = _choose_transport(
            transports, flight, hotel, trip.budget, preferred_id=preferred_transport_id
        )
        report = budget_rules.evaluate(
            flight, hotel, trip.budget, trip.currency,
            transport=transport, iteration=iteration,
            travelers=trip.travelers, rooms=trip.rooms,
        )
        event = _event(
            "budget_critic", report.verdict, report.message,
            started_at=t0, finished_at=time.time(), iteration=iteration,
            verdict=report.verdict, total=report.total, budget=report.budget,
            picked_from=picked_from, transport_mode=report.transport_mode,
            travelers=trip.travelers,
        )
        return {"budget_report": report.to_dict(), "events": [event]}

    def tighten(state: TravelState) -> dict[str, Any]:
        t0 = time.time()
        report = state.get("budget_report") or {}
        trip = TripRequest(**state["trip"])
        iteration = state.get("budget_iterations", 0) + 1
        flight_cost = float(report.get("flight_cost") or 0.0)
        hotel_cost = float(report.get("hotel_cost") or 0.0)
        transport_mode = str(report.get("transport_mode") or "")
        prev_flight = state.get("max_flight_price")
        prev_hotel = state.get("max_hotel_price")
        flight_in_use = transport_mode in ("", "flight")
        new_flight = round(flight_cost * 0.75) if flight_in_use and flight_cost > 0 else prev_flight
        new_hotel = round(hotel_cost * 0.75) if hotel_cost > 0 else prev_hotel
        if new_flight is not None:
            new_flight = max(new_flight, 1)
        if new_hotel is not None:
            new_hotel = max(new_hotel, 1)
        detail = (
            f"Round {iteration + 1}: asking agents for cheaper options"
            f" (flight ≤ {_money(new_flight, trip.currency) if new_flight else '-'}, "
            f"hotel ≤ {_money(new_hotel, trip.currency) if new_hotel else '-'})"
        )
        return {
            "budget_iterations": iteration,
            "total_loops": state.get("total_loops", 0) + 1,
            "max_flight_price": new_flight,
            "max_hotel_price": new_hotel,
            "approved": False,
            "selected_flight": None,
            "selected_hotel": None,
            "selected_transport": None,
            "approval_decision": None,
            "events": [_event(
                "tighten", "retry", detail, started_at=t0, finished_at=time.time(),
                iteration=iteration, flight_cap=new_flight, hotel_cap=new_hotel,
            )],
        }

    def human_review(state: TravelState) -> dict[str, Any]:
        trip = state["trip"]
        currency = trip.get("currency", "")
        report = state.get("budget_report") or {}
        flights = state.get("flight_options") or []
        hotels = state.get("hotel_options") or []
        verdict = report.get("verdict", "over")
        iterations = state.get("budget_iterations", 0)
        loops = state.get("total_loops", 0)
        cap_reached = verdict == "over" and (
            iterations >= config.max_budget_retries() or loops >= config.max_total_loops()
        )
        if verdict == "comfortable":
            message = "These options fit your budget. Pick a transport mode, flight and hotel, then approve to build the itinerary."
        elif verdict == "tight":
            message = "These options are close to your budget limit. Review them before approving."
        elif verdict == "unavailable":
            message = "No flight or hotel options were found. Raise the budget or try another destination."
        elif cap_reached:
            message = (
                "These are the cheapest options found and they still exceed your budget. "
                "Approve anyway, raise the budget, or shorten the trip."
            )
        else:
            message = "The recommended options exceed your budget. Approve anyway or ask for cheaper options."

        recommended_flight = flights[0] if flights else None
        recommended_hotel = hotels[0] if hotels else None
        transports = finalize_transport_options(state.get("transport_options") or [], recommended_flight)
        report_mode = str(report.get("transport_mode") or "")
        recommended_transport = next(
            (o for o in transports if o.get("mode") == report_mode), None
        ) if report_mode else None
        if recommended_transport is None:
            recommended_transport = _choose_transport(
                state.get("transport_options") or [],
                recommended_flight, recommended_hotel, float(trip.get("budget") or 0),
            )
        if recommended_transport is None and transports:
            recommended_transport = transports[0]
        travelers = max(1, int(trip.get("travelers") or 1))
        persona = str(trip.get("persona") or "solo")
        rooms = max(1, int(trip.get("rooms") or 1))
        budget_value = float(trip.get("budget") or 0)
        if travelers == 1 and persona == "solo":
            group_name = "1 solo traveller"
        elif persona == "couple":
            group_name = "couple (2)"
        elif persona == "family":
            group_name = f"family of {travelers}"
        elif persona == "friends":
            group_name = f"{travelers} friends"
        else:
            group_name = f"{travelers} travellers"
        group = {
            "travelers": travelers,
            "persona": persona,
            "rooms": rooms,
            "per_person_budget": round(budget_value / travelers, 2),
            "summary": f"{group_name} · {rooms} room(s)",
        }
        best_value = next((o for o in transports if o.get("best_value")), None)
        if best_value and travelers >= 2:
            message += (
                f" Best value for {travelers} travellers: {best_value.get('label') or best_value.get('mode')} — "
                f"{_money(float(best_value.get('total_cost') or 0), currency)} total "
                f"({_money(float(best_value.get('per_person_cost') or 0), currency)} per person)."
            )
        payload = {
            "type": "approval_request",
            "message": message,
            "trip": trip,
            "group": group,
            "budget_report": report,
            "flights": flights,
            "hotels": hotels,
            "transports": transports,
            "recommended": {
                "flight_id": recommended_flight["id"] if recommended_flight else None,
                "hotel_id": recommended_hotel["id"] if recommended_hotel else None,
                "transport_id": recommended_transport["id"] if recommended_transport else None,
            },
            "best_value_transport_id": best_value.get("id") if best_value else None,
            "destination": state.get("destination_info"),
            "iteration": iterations,
            "cap_reached": cap_reached,
        }
        # Pauses the graph. On resume, execution restarts this node from the top
        # and the interrupt() call returns the resume value.
        raw = interrupt(payload)
        t0 = time.time()
        decision = raw if isinstance(raw, dict) else {}
        action = str(decision.get("action") or "approve").strip().lower()
        if action == "modify":
            action = "cheaper"
        if action not in ("approve", "cheaper", "recheck"):
            action = "approve"

        new_trip = dict(trip)
        changed_budget = False
        budget_value = decision.get("budget")
        if budget_value is not None:
            try:
                candidate = float(budget_value)
            except (TypeError, ValueError):
                candidate = None
            if candidate is not None and candidate > 0 and abs(candidate - float(new_trip["budget"])) > 0.5:
                new_trip["budget"] = round(candidate, 2)
                changed_budget = True

        def _pick(options: list[dict], wanted: Any) -> dict | None:
            for option in options:
                if option.get("id") == wanted:
                    return option
            return options[0] if options else None

        def _pick_transport(options: list[dict], wanted: Any) -> dict | None:
            for option in options:
                if option.get("id") == wanted or option.get("mode") == wanted:
                    return option
            return options[0] if options else None

        if action == "approve":
            flight = _pick(flights, decision.get("flight_id"))
            hotel = _pick(hotels, decision.get("hotel_id"))
            final_transports = finalize_transport_options(
                state.get("transport_options") or [], flight
            )
            transport = _pick_transport(final_transports, decision.get("transport_id"))
            detail = (
                f"Approved {flight.get('airline') if flight else 'no flight'} + "
                f"{hotel.get('name') if hotel else 'no hotel'}"
            )
            if transport:
                detail += f" · transport {transport.get('label') or transport.get('mode')}"
            updates: dict[str, Any] = {
                "selected_flight": flight,
                "selected_hotel": hotel,
                "selected_transport": transport,
                "approved": True,
                "approval_decision": {
                    "action": "approve",
                    "flight_id": flight["id"] if flight else None,
                    "hotel_id": hotel["id"] if hotel else None,
                    "transport_id": transport["id"] if transport else None,
                },
                "events": [_event(
                    "human_review", "approved", detail,
                    started_at=t0, finished_at=time.time(), iteration=iterations,
                )],
            }
            if changed_budget:
                updates["trip"] = new_trip
            return updates

        if action == "recheck" and changed_budget:
            detail = f"Budget changed to {_money(new_trip['budget'], currency)}; re-checking options"
            return {
                "trip": new_trip,
                "approved": False,
                "selected_transport": None,
                "budget_iterations": 0,
                "max_flight_price": None,
                "max_hotel_price": None,
                "approval_decision": {"action": "recheck"},
                "events": [_event(
                    "human_review", "modify", detail,
                    started_at=t0, finished_at=time.time(), iteration=iterations,
                )],
            }

        # "cheaper" (or recheck without a real budget change)
        detail = "User asked for cheaper options"
        if changed_budget:
            detail += f" (new budget {_money(new_trip['budget'], currency)})"
        updates = {
            "approved": False,
            "selected_transport": None,
            "approval_decision": {"action": "cheaper"},
            "events": [_event(
                "human_review", "modify", detail,
                started_at=t0, finished_at=time.time(), iteration=iterations,
            )],
        }
        if changed_budget:
            updates["trip"] = new_trip
        return updates

    def itinerary_agent(state: TravelState) -> dict[str, Any]:
        t0 = time.time()
        trip = TripRequest(**state["trip"])
        geo_plan = state.get("geo_plan") or clustering.plan_geo_days(trip)
        working = dict(state)
        working["geo_plan"] = geo_plan
        itinerary, writer = _write_itinerary(working, llm_factory)
        geo_note = ""
        if geo_plan:
            report = clustering.validate_pacing(itinerary, geo_plan)
            if writer == "llm" and report["cross_zone_jumps"] > 0:
                # Pacing guardrail: swap in the geo-clustered template plan.
                itinerary = writing.fallback_itinerary(working)
                writer = "template-geo"
                geo_note = (
                    f"Geo guardrail moved {report['cross_zone_jumps']} cross-zone stop(s); "
                    "used the clustered plan"
                )
            else:
                geo_note = (
                    f"{len(geo_plan.get('days') or [])} clustered day(s), "
                    f"max radius {geo_plan.get('max_radius_km', 0):g} km"
                )
        detail = f"Day-by-day itinerary written ({writer})"
        if geo_note:
            detail += f" · {geo_note}"
        return {
            "itinerary": itinerary,
            "writer": writer,
            "geo_plan": geo_plan,
            "llm_calls": state.get("llm_calls", 0) + (1 if writer == "llm" else 0),
            "events": [_event(
                "itinerary_agent", "done", detail,
                started_at=t0, finished_at=time.time(), writer=writer,
                geo_clustered=bool(geo_plan),
            )],
        }

    def final_agent(state: TravelState) -> dict[str, Any]:
        t0 = time.time()
        answer, writer = _write_final(state, llm_factory)
        return {
            "final_answer": answer,
            "writer": writer,
            "status": "completed",
            "llm_calls": state.get("llm_calls", 0) + (1 if writer == "llm" else 0),
            "events": [_event(
                "final_agent", "done", f"Final answer assembled ({writer})",
                started_at=t0, finished_at=time.time(), writer=writer,
            )],
        }

    return {
        "parse_request": parse_request_node,
        "supervisor": supervisor,
        "destination_agent": destination_agent,
        "flight_agent": flight_agent,
        "hotel_agent": hotel_agent,
        "transport_agent": transport_agent,
        "budget_critic": budget_critic,
        "tighten": tighten,
        "human_review": human_review,
        "itinerary_agent": itinerary_agent,
        "final_agent": final_agent,
    }


# --------------------------------------------------------------------------- #
# Conditional edges
# --------------------------------------------------------------------------- #

def route_after_parse(state: TravelState):
    if state.get("status") == "error":
        return END
    return "supervisor"


def route_after_supervisor(state: TravelState):
    """Fan out to the worker agents chosen by the supervisor."""
    plan = state.get("supervisor_plan") or {}
    workers = plan.get("workers") or [
        "flight_agent", "hotel_agent", "transport_agent", "destination_agent",
    ]
    return list(workers)


def route_after_budget(state: TravelState):
    if state.get("approved"):
        return "itinerary_agent"
    report = state.get("budget_report") or {}
    can_retry = (
        state.get("budget_iterations", 0) < config.max_budget_retries()
        and state.get("total_loops", 0) < config.max_total_loops()
    )
    if report.get("verdict") == "over" and can_retry:
        return "tighten"
    return "human_review"


def route_after_review(state: TravelState):
    if state.get("approved"):
        return "budget_critic"
    decision = state.get("approval_decision") or {}
    action = decision.get("action")
    if action == "recheck":
        return "budget_critic"
    if action == "cheaper" and state.get("total_loops", 0) < config.max_total_loops():
        return "tighten"
    return "human_review"


def build_graph(*, flight_search: Callable = search_flights,
                hotel_search: Callable = search_hotels,
                transport_search: Callable = search_transport,
                llm_factory: Callable = get_llm,
                checkpointer=None):
    """Compile the travel workflow. Providers and checkpointer are injectable."""
    nodes = _make_nodes(flight_search, hotel_search, llm_factory, transport_search)

    builder = StateGraph(TravelState)
    for name, fn in nodes.items():
        builder.add_node(name, fn)

    builder.add_edge(START, "parse_request")
    builder.add_conditional_edges(
        "parse_request", route_after_parse,
        {"supervisor": "supervisor", END: END},
    )
    builder.add_conditional_edges(
        "supervisor", route_after_supervisor,
        {"flight_agent": "flight_agent", "hotel_agent": "hotel_agent",
         "transport_agent": "transport_agent", "destination_agent": "destination_agent"},
    )
    builder.add_edge("flight_agent", "budget_critic")
    builder.add_edge("hotel_agent", "budget_critic")
    builder.add_edge("transport_agent", "budget_critic")
    builder.add_edge("destination_agent", "budget_critic")
    builder.add_conditional_edges(
        "budget_critic", route_after_budget,
        {"tighten": "tighten", "human_review": "human_review", "itinerary_agent": "itinerary_agent"},
    )
    builder.add_edge("tighten", "flight_agent")
    builder.add_edge("tighten", "hotel_agent")
    builder.add_conditional_edges(
        "human_review", route_after_review,
        {"budget_critic": "budget_critic", "tighten": "tighten", "human_review": "human_review"},
    )
    builder.add_edge("itinerary_agent", "final_agent")
    builder.add_edge("final_agent", END)
    return builder.compile(checkpointer=checkpointer)


# --------------------------------------------------------------------------- #
# Runtime graph (SQLite checkpointer so approval survives restarts)
# --------------------------------------------------------------------------- #

_graph = None
_graph_lock = threading.Lock()
_checkpointer = None


def get_checkpointer():
    global _checkpointer
    if _checkpointer is None:
        config.data_dir()
        conn = sqlite3.connect(str(config.checkpoint_db_path()), check_same_thread=False)
        saver = SqliteSaver(conn)
        saver.setup()
        _checkpointer = saver
    return _checkpointer


def reset_graph() -> None:
    """Drop the cached graph/checkpointer (used by tests)."""
    global _graph, _checkpointer
    with _graph_lock:
        _graph = None
        _checkpointer = None


def get_graph():
    global _graph
    if _graph is None:
        with _graph_lock:
            if _graph is None:
                _graph = build_graph(checkpointer=get_checkpointer())
    return _graph


def _config(thread_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}}


# --------------------------------------------------------------------------- #
# Result shaping and public helpers
# --------------------------------------------------------------------------- #

def _metrics(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare parallel flight+hotel time with a serial sum, from event timings."""
    rounds: dict[int, dict[str, float]] = {}
    for event in events:
        if event.get("agent") in ("flight_agent", "hotel_agent") and "duration_ms" in event:
            slot = rounds.setdefault(int(event.get("iteration", 0)), {"flight": 0.0, "hotel": 0.0})
            key = "flight" if event["agent"] == "flight_agent" else "hotel"
            slot[key] += float(event["duration_ms"])
    serial = sum(slot["flight"] + slot["hotel"] for slot in rounds.values())
    parallel = sum(max(slot["flight"], slot["hotel"]) for slot in rounds.values())
    saved = round((1 - parallel / serial) * 100, 1) if serial > 0 else 0.0
    return {
        "search_rounds": len(rounds),
        "flight_hotel_serial_ms": int(serial),
        "flight_hotel_parallel_ms": int(parallel),
        "parallel_saving_pct": saved,
    }


def _result_payload(values: dict[str, Any], thread_id: str) -> dict[str, Any]:
    events = list(values.get("events") or [])
    flights = values.get("flight_options") or []
    flight_hint = values.get("selected_flight") or (flights[0] if flights else None)
    transport_payload = finalize_transport_options(
        values.get("transport_options") or [], flight_hint
    )
    return {
        "success": True,
        "thread_id": thread_id,
        "status": values.get("status") or "planning",
        "error": values.get("error"),
        "answer": values.get("final_answer") or "",
        "itinerary": values.get("itinerary") or "",
        "trip": values.get("trip"),
        "budget_report": values.get("budget_report"),
        "selected_flight": values.get("selected_flight"),
        "selected_hotel": values.get("selected_hotel"),
        "selected_transport": values.get("selected_transport"),
        "flight_options": values.get("flight_options") or [],
        "hotel_options": values.get("hotel_options") or [],
        "transport_options": transport_payload,
        "events": events,
        "metrics": _metrics(events),
        "llm_calls": values.get("llm_calls", 0),
        "writer": values.get("writer"),
        "weather": values.get("weather"),
        "replan": values.get("replan"),
        "geo_plan": values.get("geo_plan"),
        "supervisor_plan": values.get("supervisor_plan"),
        "destination": values.get("destination_info"),
        "created_at": values.get("created_at"),
    }


def _finalize(graph, thread_id: str) -> dict[str, Any]:
    config_ = _config(thread_id)
    snapshot = graph.get_state(config_)
    values = snapshot.values or {}
    payload = _result_payload(values, thread_id)
    interrupts = snapshot.interrupts or ()
    if interrupts:
        payload["status"] = "awaiting_approval"
        payload["approval"] = interrupts[0].value
        payload["interrupt_id"] = interrupts[0].id
        payload["answer"] = ""
    elif payload["status"] != "error" and values.get("final_answer"):
        payload["status"] = "completed"
    if payload["status"] == "error":
        payload["success"] = False

    if payload["status"] == "completed":
        payload["created_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            storage.save_trip(payload)
        except Exception:  # noqa: BLE001 - history is best effort
            logger.exception("could not save trip history")
    return payload


def _initial_state(user_input: str, thread_id: str) -> TravelState:
    return {
        "thread_id": thread_id,
        "user_query": (user_input or "").strip(),
        "events": [],
        "llm_calls": 0,
        "budget_iterations": 0,
        "total_loops": 0,
        "approved": False,
        "selected_transport": None,
        "status": "planning",
        "max_flight_price": None,
        "max_hotel_price": None,
    }


def run_travel_agent(user_input: str, thread_id: str | None = None, *, graph=None) -> dict[str, Any]:
    """Start a new trip thread. Returns the state, paused at approval or completed."""
    graph = graph or get_graph()
    thread_id = thread_id or f"trip_{uuid.uuid4().hex[:12]}"
    graph.invoke(_initial_state(user_input, thread_id), config=_config(thread_id))
    return _finalize(graph, thread_id)


def resume_travel_agent(thread_id: str, decision: dict[str, Any], *, graph=None) -> dict[str, Any]:
    """Resume a paused thread with the user's approval decision."""
    graph = graph or get_graph()
    graph.invoke(Command(resume=decision), config=_config(thread_id))
    return _finalize(graph, thread_id)


def stream_travel_agent(
    user_input: str | None = None,
    thread_id: str | None = None,
    *,
    decision: dict[str, Any] | None = None,
    graph=None,
):
    """Yield live node events while the graph runs, then the final result.

    Starts a new thread when ``decision`` is None, otherwise resumes an
    existing paused thread. Each yield is one dict:

    * ``{"type": "start", "thread_id": ...}``
    * ``{"type": "node", "thread_id": ..., "node": name, "event": {...}}``
    * ``{"type": "done", "thread_id": ..., "result": {...}}``
    """
    graph = graph or get_graph()
    if decision is None:
        thread_id = thread_id or f"trip_{uuid.uuid4().hex[:12]}"
        stream_input: Any = _initial_state(user_input or "", thread_id)
    else:
        if not thread_id:
            raise ValueError("thread_id is required to resume a trip.")
        stream_input = Command(resume=decision)
    yield {"type": "start", "thread_id": thread_id}
    for chunk in graph.stream(stream_input, config=_config(thread_id), stream_mode="updates"):
        if not isinstance(chunk, dict):
            continue
        if "__interrupt__" in chunk:
            # human_review paused: emit the review step as a live event too.
            interrupts = chunk.get("__interrupt__") or ()
            payload = getattr(interrupts[0], "value", {}) if interrupts else {}
            payload = payload if isinstance(payload, dict) else {}
            detail = str(payload.get("message") or "Waiting for your approval")
            yield {
                "type": "node",
                "thread_id": thread_id,
                "node": "human_review",
                "event": _event(
                    "human_review", "awaiting", detail,
                    iteration=int(payload.get("iteration") or 0),
                ),
            }
            continue
        for node, update in chunk.items():
            if node == "__interrupt__":
                continue
            update = update if isinstance(update, dict) else {}
            events = update.get("events") or []
            if not events:
                yield {"type": "node", "thread_id": thread_id, "node": node, "event": None}
                continue
            for event in events:
                yield {
                    "type": "node",
                    "thread_id": thread_id,
                    "node": node,
                    "event": event,
                }
    yield {"type": "done", "thread_id": thread_id, "result": _finalize(graph, thread_id)}


def weather_for_thread(thread_id: str, *, graph=None, weather_provider=None) -> dict[str, Any] | None:
    """Day-wise weather forecast + rain alerts for a trip thread (None if unknown)."""
    graph = graph or get_graph()
    snapshot = graph.get_state(_config(thread_id))
    values = snapshot.values or {}
    if not values or not values.get("trip"):
        return None
    trip = TripRequest(**values["trip"])
    if weather_provider is not None:
        return weather_provider(trip)
    return weather.forecast_for_trip(trip)


def replan_for_weather(
    thread_id: str,
    *,
    day: int | None = None,
    reason: str = "rain",
    graph=None,
    llm_factory: Callable = get_llm,
    weather_provider: Callable | None = None,
) -> dict[str, Any]:
    """In-trip re-planner: rewrite an approved plan for rain on the alert days.

    Keeps the approved flights, hotel, transport and budget. Only the
    itinerary and final answer change: outdoor activities on the rainy day(s)
    are moved indoors. The updated plan is saved over the same trip id.
    """
    graph = graph or get_graph()
    snapshot = graph.get_state(_config(thread_id))
    values = snapshot.values or {}
    if not values or not values.get("trip"):
        return {"success": False, "status": "error", "error": "Trip session not found. Start a new trip."}
    if not values.get("final_answer"):
        return {
            "success": False, "status": "error",
            "error": "Approve the plan first. The re-planner updates an approved itinerary.",
        }
    trip = TripRequest(**values["trip"])
    forecast = weather_provider(trip) if weather_provider is not None else weather.forecast_for_trip(trip)
    if not forecast.get("available"):
        return {
            "success": False, "status": "error",
            "error": forecast.get("message") or "Weather forecast is not available right now.",
        }
    days = forecast.get("days") or []
    alerts = forecast.get("alerts") or []
    valid = {int(item["day_index"]) for item in days}
    if day is not None:
        targets = [int(day)] if int(day) in valid else []
    else:
        targets = [int(item["day_index"]) for item in alerts]
    targets = sorted(set(targets))
    if not targets:
        message = (
            f"Day {int(day) + 1 if day is not None else '?'} is not inside the forecast window for this trip."
            if day is not None else
            "No rain alert in the forecast for your trip dates, so the plan stays as it is."
        )
        return {"success": False, "status": "error", "error": message}

    day_bits: list[str] = []
    for index in targets:
        info = next((item for item in days if int(item["day_index"]) == index), {})
        condition = info.get("description") or info.get("condition") or "rain"
        day_bits.append(
            f"Day {index + 1} ({info.get('weekday', '')} {info.get('date', '')}: "
            f"{condition}, rain {info.get('rain_probability', 0)}%)"
        )
    summary = (
        "Rain risk on " + "; ".join(day_bits)
        + ". Outdoor activities moved indoors (cafés, museums, markets)."
    )
    replan = {
        "reason": reason or "rain",
        "days": targets,
        "summary": summary,
        "source": forecast.get("source"),
        "place": forecast.get("place"),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    new_values = dict(values)
    new_values["weather"] = forecast
    new_values["replan"] = replan
    t0 = time.time()
    itinerary, itinerary_writer = _write_itinerary(new_values, llm_factory)
    new_values["itinerary"] = itinerary
    answer, final_writer = _write_final(new_values, llm_factory)
    new_values["final_answer"] = answer
    new_values["writer"] = final_writer
    new_values["status"] = "completed"
    new_values["llm_calls"] = values.get("llm_calls", 0) + (
        (1 if itinerary_writer == "llm" else 0) + (1 if final_writer == "llm" else 0)
    )
    event = _event(
        "weather_replan", "done", summary,
        started_at=t0, finished_at=time.time(),
        days=targets, weather_source=forecast.get("source"),
    )
    new_values["events"] = list(values.get("events") or []) + [event]
    payload = _result_payload(new_values, thread_id)
    payload["weather"] = forecast
    payload["replan"] = replan
    payload["status"] = "completed"
    payload["success"] = True
    payload["created_at"] = values.get("created_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        storage.save_trip(payload)
    except Exception:  # noqa: BLE001 - history is best effort
        logger.exception("could not save re-planned trip")
    return payload


def get_thread_state(thread_id: str, *, graph=None) -> dict[str, Any] | None:
    """Return the current state of a thread, or None when the thread is unknown."""
    graph = graph or get_graph()
    snapshot = graph.get_state(_config(thread_id))
    if not snapshot.values:
        return None
    payload = _result_payload(snapshot.values, thread_id)
    interrupts = snapshot.interrupts or ()
    if interrupts:
        payload["status"] = "awaiting_approval"
        payload["approval"] = interrupts[0].value
        payload["interrupt_id"] = interrupts[0].id
        payload["answer"] = ""
    elif payload["status"] != "error" and snapshot.values.get("final_answer"):
        payload["status"] = "completed"
    return payload
