"""Graph behaviour tests: parallel fan-out, budget cycle, human approval."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import MemorySaver

import backend
from tools.flights import search_flights
from tools.hotels import search_hotels

# --------------------------------------------------------------------------- #
# Deterministic fake providers (no network, no latency)
# --------------------------------------------------------------------------- #

FLIGHT_PRICES = {"comfort": 50_000, "flex": 60_000, "saver": 35_000, "ultra": 25_000}
HOTEL_PRICES = {"comfort": 50_000, "premium": 70_000, "economy": 28_000, "budget": 16_000}


def _flight(fid: str, airline: str, price: int, tier: str) -> dict:
    return {
        "id": f"fl-{fid}", "airline": airline, "flight_number": f"XX {fid}",
        "origin": "DEL", "destination": "NRT", "depart_time": "09:00",
        "arrive_time": "20:00", "duration": "9h", "stops": 0, "price": price,
        "currency": "INR", "source": "estimate", "tier": tier, "refundable": False,
        "note": "test fare",
    }


def _hotel(hid: str, name: str, total: int, tier: str) -> dict:
    return {
        "id": f"ht-{hid}", "name": name, "area": "City Centre", "stars": 4,
        "rating": 4.5, "tier": tier, "nights": 2, "price_per_night": total // 2,
        "total_price": total, "currency": "INR", "source": "estimate", "note": "test rate",
    }


FLIGHTS = [
    _flight("comfort", "Comfort Air", FLIGHT_PRICES["comfort"], "comfort"),
    _flight("flex", "Flex Air", FLIGHT_PRICES["flex"], "flex"),
    _flight("saver", "Saver Air", FLIGHT_PRICES["saver"], "saver"),
    _flight("ultra", "Ultra Air", FLIGHT_PRICES["ultra"], "ultra"),
]
HOTELS = [
    _hotel("comfort", "Tokyo Grand", HOTEL_PRICES["comfort"], "comfort"),
    _hotel("premium", "Tokyo Palace", HOTEL_PRICES["premium"], "premium"),
    _hotel("economy", "Tokyo Residency", HOTEL_PRICES["economy"], "economy"),
    _hotel("budget", "Tokyo Budget Inn", HOTEL_PRICES["budget"], "budget"),
]


class FakeProviders:
    def __init__(self):
        self.flight_calls: list[float | None] = []
        self.hotel_calls: list[float | None] = []

    def flights(self, trip, *, max_price=None, limit=4):
        self.flight_calls.append(max_price)
        options = [o for o in FLIGHTS if max_price is None or o["price"] <= max_price]
        if not options:
            return [min(FLIGHTS, key=lambda o: o["price"])]
        if max_price is not None:
            options.sort(key=lambda o: o["price"], reverse=True)
        return options[:limit]

    def hotels(self, trip, *, max_price=None, limit=4):
        self.hotel_calls.append(max_price)
        options = [o for o in HOTELS if max_price is None or o["total_price"] <= max_price]
        if not options:
            return [min(HOTELS, key=lambda o: o["total_price"])]
        if max_price is not None:
            options.sort(key=lambda o: o["total_price"], reverse=True)
        return options[:limit]


def make_graph(providers: FakeProviders | None = None, llm_factory=None):
    providers = providers or FakeProviders()
    graph = backend.build_graph(
        flight_search=providers.flights,
        hotel_search=providers.hotels,
        llm_factory=llm_factory or (lambda: None),
        checkpointer=MemorySaver(),
    )
    return graph, providers


def agents(events: list[dict]) -> list[str]:
    return [event["agent"] for event in events]


# --------------------------------------------------------------------------- #
# 1. Parallel fan-out
# --------------------------------------------------------------------------- #

def test_flight_and_hotel_agents_run_in_parallel_with_real_providers(monkeypatch):
    monkeypatch.setenv("MOCK_LATENCY_MS", "300")
    graph = backend.build_graph(llm_factory=lambda: None, checkpointer=MemorySaver())
    t0 = time.perf_counter()
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹5,00,000", graph=graph
    )
    elapsed = time.perf_counter() - t0

    assert result["status"] == "awaiting_approval"
    assert result["flight_options"] and result["hotel_options"]

    flight = next(e for e in result["events"] if e["agent"] == "flight_agent")
    hotel = next(e for e in result["events"] if e["agent"] == "hotel_agent")
    assert flight["duration_ms"] >= 280
    assert hotel["duration_ms"] >= 280
    # Intervals overlap: each starts before the other ends.
    assert flight["started_at"] < hotel["finished_at"]
    assert hotel["started_at"] < flight["finished_at"]
    # Serial execution would need >= 600ms; parallel needs ~300ms.
    assert elapsed < 0.55
    assert result["metrics"]["parallel_saving_pct"] > 25


def test_both_agents_produce_options_before_critic_runs():
    graph, _ = make_graph()
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹80,000", graph=graph
    )
    order = agents(result["events"])
    critic_index = order.index("budget_critic")
    assert order.index("flight_agent") < critic_index
    assert order.index("hotel_agent") < critic_index
    assert result["flight_options"] and result["hotel_options"]


# --------------------------------------------------------------------------- #
# 2. Budget critic cycle
# --------------------------------------------------------------------------- #

def test_over_budget_loops_back_for_cheaper_options():
    graph, providers = make_graph()
    # Recommended pair costs 1,00,000 -> over the 80,000 budget.
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹80,000", graph=graph
    )
    events = result["events"]
    counts = {name: agents(events).count(name) for name in ("flight_agent", "hotel_agent", "budget_critic", "tighten")}
    assert counts == {"flight_agent": 2, "hotel_agent": 2, "budget_critic": 2, "tighten": 1}
    assert providers.flight_calls == [None, 37_500]
    assert providers.hotel_calls == [None, 37_500]

    report = result["budget_report"]
    assert report["verdict"] == "comfortable"
    assert report["total"] == 35_000 + 28_000
    assert report["total"] <= 80_000
    assert result["status"] == "awaiting_approval"
    assert result["approval"]["recommended"]["flight_id"] == "fl-saver"
    assert result["approval"]["iteration"] == 1


def test_within_budget_goes_straight_to_human_review():
    graph, providers = make_graph()
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹1,50,000", graph=graph
    )
    assert result["status"] == "awaiting_approval"
    assert providers.flight_calls == [None]
    assert agents(result["events"]).count("tighten") == 0
    assert result["budget_report"]["verdict"] == "comfortable"


def test_retry_loop_is_bounded_and_asks_human(monkeypatch):
    monkeypatch.setenv("MAX_BUDGET_RETRIES", "2")
    graph, providers = make_graph()
    # Even the cheapest pair (25,000 + 16,000 = 41,000) is over this budget.
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹10,000", graph=graph
    )
    events = result["events"]
    assert agents(events).count("tighten") == 2
    assert agents(events).count("flight_agent") == 3
    assert len(providers.flight_calls) == 3
    assert result["status"] == "awaiting_approval"
    assert result["approval"]["cap_reached"] is True
    assert "cheapest" in result["approval"]["message"].lower()
    assert result["budget_report"]["verdict"] == "over"


# --------------------------------------------------------------------------- #
# 3. Human in the loop
# --------------------------------------------------------------------------- #

def test_approval_flow_completes_with_template_itinerary():
    graph, _ = make_graph()
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹80,000", graph=graph
    )
    assert result["status"] == "awaiting_approval"
    approval = result["approval"]
    assert approval["recommended"] == {
        "flight_id": "fl-saver", "hotel_id": "ht-economy", "transport_id": "flight"
    }
    assert {f["id"] for f in approval["flights"]} == {"fl-saver", "fl-ultra"}
    assert {h["id"] for h in approval["hotels"]} == {"ht-economy", "ht-budget"}

    final = backend.resume_travel_agent(
        result["thread_id"],
        {"action": "approve", "flight_id": "fl-saver", "hotel_id": "ht-economy"},
        graph=graph,
    )
    assert final["status"] == "completed"
    assert final["selected_flight"]["id"] == "fl-saver"
    assert final["selected_hotel"]["id"] == "ht-economy"
    assert final["writer"] == "template"
    assert final["llm_calls"] == 0
    answer = final["answer"]
    assert "Selected Flight" in answer and "Saver Air" in answer
    assert "Tokyo Residency" in answer
    assert "Budget Check" in answer and "comfortable" in answer
    assert agents(final["events"])[-2:] == ["itinerary_agent", "final_agent"]


def test_user_can_pick_a_different_option_than_recommended():
    graph, _ = make_graph()
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹1,50,000", graph=graph
    )
    # Recommended pair is 1,00,000 (comfortable); user picks flex + premium = 1,30,000.
    final = backend.resume_travel_agent(
        result["thread_id"],
        {"action": "approve", "flight_id": "fl-flex", "hotel_id": "ht-premium"},
        graph=graph,
    )
    assert final["status"] == "completed"
    assert final["selected_flight"]["id"] == "fl-flex"
    assert final["selected_hotel"]["id"] == "ht-premium"
    assert final["budget_report"]["total"] == 60_000 + 70_000
    assert final["budget_report"]["verdict"] == "tight"  # 86.7% of 1,50,000


def test_approve_with_unknown_id_falls_back_to_first_option():
    graph, _ = make_graph()
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹1,50,000", graph=graph
    )
    final = backend.resume_travel_agent(
        result["thread_id"], {"action": "approve", "flight_id": "nope", "hotel_id": "nope"}, graph=graph
    )
    assert final["selected_flight"]["id"] == "fl-comfort"
    assert final["selected_hotel"]["id"] == "ht-comfort"


def test_human_can_ask_for_cheaper_options_then_approve():
    graph, _ = make_graph()
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹1,00,000", graph=graph
    )
    # 1,00,000 vs 1,00,000 -> tight (100%), so first stop is human review.
    assert result["status"] == "awaiting_approval"
    assert result["approval"]["iteration"] == 0

    second = backend.resume_travel_agent(result["thread_id"], {"action": "cheaper"}, graph=graph)
    assert second["status"] == "awaiting_approval"
    assert second["approval"]["iteration"] == 1
    assert second["budget_report"]["total"] == 63_000
    assert second["budget_report"]["verdict"] == "comfortable"
    assert second["approval"]["recommended"] == {
        "flight_id": "fl-saver", "hotel_id": "ht-economy", "transport_id": "flight"
    }

    final = backend.resume_travel_agent(result["thread_id"], {"action": "approve"}, graph=graph)
    assert final["status"] == "completed"
    assert final["selected_flight"]["id"] == "fl-saver"


def test_human_can_change_budget_and_recheck():
    graph, providers = make_graph()
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹1,00,000", graph=graph
    )
    assert result["status"] == "awaiting_approval"

    # Lower the budget to 60,000: 1,00,000 is over -> critic cycles down to 41,000.
    after = backend.resume_travel_agent(
        result["thread_id"], {"action": "recheck", "budget": 60_000}, graph=graph
    )
    assert after["status"] == "awaiting_approval"
    assert after["trip"]["budget"] == 60_000
    assert after["budget_report"]["total"] == 41_000
    assert after["budget_report"]["verdict"] == "comfortable"
    assert after["approval"]["iteration"] == 2
    assert len(providers.flight_calls) == 3  # initial + 2 automatic retries


def test_cheaper_requests_stop_at_total_loop_cap(monkeypatch):
    monkeypatch.setenv("MAX_TOTAL_LOOPS", "2")
    graph, _ = make_graph()
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹1,00,000", graph=graph
    )
    thread_id = result["thread_id"]
    current = backend.resume_travel_agent(thread_id, {"action": "cheaper"}, graph=graph)
    current = backend.resume_travel_agent(thread_id, {"action": "cheaper"}, graph=graph)
    assert current["status"] == "awaiting_approval"
    # Hard cap reached: one more request re-asks the human instead of looping.
    capped = backend.resume_travel_agent(thread_id, {"action": "cheaper"}, graph=graph)
    assert capped["status"] == "awaiting_approval"
    assert agents(capped["events"]).count("tighten") == 2


# --------------------------------------------------------------------------- #
# Validation, LLM injection and fallback
# --------------------------------------------------------------------------- #

def test_invalid_request_stops_before_agents():
    graph, providers = make_graph()
    result = backend.run_travel_agent("Plan a 5-day trip to Tokyo", graph=graph)
    assert result["status"] == "error"
    assert "budget" in result["error"].lower()
    assert result["flight_options"] == []
    assert providers.flight_calls == []
    assert agents(result["events"]) == ["parse_request"]


class FakeLLM:
    def __init__(self, text: str):
        self.text = text
        self.calls = 0

    def invoke(self, messages):
        self.calls += 1
        return SimpleNamespace(content=self.text)


class FailingLLM:
    def invoke(self, messages):
        raise RuntimeError("LLM down")


def test_llm_writer_is_used_when_available():
    fake = FakeLLM("## 1. Trip Summary\n\nLLM written plan for Tokyo.")
    graph, _ = make_graph(llm_factory=lambda: fake)
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹1,50,000", graph=graph
    )
    final = backend.resume_travel_agent(result["thread_id"], {"action": "approve"}, graph=graph)
    assert final["status"] == "completed"
    assert final["writer"] == "llm"
    assert final["llm_calls"] == 2
    assert "LLM written plan" in final["answer"]
    assert fake.calls == 2


def test_llm_failure_falls_back_to_template_writer():
    graph, _ = make_graph(llm_factory=FailingLLM)
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹1,50,000", graph=graph
    )
    final = backend.resume_travel_agent(result["thread_id"], {"action": "approve"}, graph=graph)
    assert final["status"] == "completed"
    assert final["writer"] == "template"
    assert "Trip Summary" in final["answer"]


# --------------------------------------------------------------------------- #
# Transport mode in the budget critic
# --------------------------------------------------------------------------- #

def _transport_option(mode: str, label: str, total: int, legs: list[dict] | None = None) -> dict:
    return {
        "id": mode, "mode": mode, "label": label, "icon": "", "legs": legs or [],
        "total_duration_minutes": 60, "total_duration": "1h", "total_cost": total,
        "cost_basis": "round trip", "per_person": True, "cheapest": False,
        "fastest": False, "maps_url": "", "note": "", "source": "estimate",
    }


def _graph_with_choices():
    flights = [_flight("only", "Only Air", 9_000, "saver")]
    hotels = [_hotel("only", "Only Stay", 5_000, "budget")]
    calls: list[int] = []

    def flight_search(trip, *, max_price=None, limit=4):
        return flights

    def hotel_search(trip, *, max_price=None, limit=4):
        return hotels

    def transport_search(trip):
        calls.append(1)
        return [
            _transport_option(
                "flight", "Flight", 9_000,
                [{"mode": "flight", "cost": 9_000, "duration_minutes": 90}],
            ),
            _transport_option(
                "bus", "Bus (road)", 1_200,
                [{"mode": "bus", "cost": 1_200, "duration_minutes": 360}],
            ),
        ]

    graph = backend.build_graph(
        flight_search=flight_search,
        hotel_search=hotel_search,
        transport_search=transport_search,
        llm_factory=lambda: None,
        checkpointer=MemorySaver(),
    )
    return graph, calls


def test_budget_critic_uses_cheapest_viable_transport_when_flight_is_over():
    graph, _ = _graph_with_choices()
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Rishikesh under ₹10,000", graph=graph
    )
    report = result["budget_report"]
    # Flight + hotel = 14,000 > 10,000, but bus + hotel = 6,200 fits.
    assert report["transport_mode"] == "bus"
    assert report["transport_cost"] == 1_200
    assert report["flight_cost"] == 0
    assert report["total"] == 5_000 + 1_200
    assert report["verdict"] == "comfortable"
    assert result["approval"]["recommended"]["transport_id"] == "bus"


def test_user_selected_transport_mode_is_passed_to_budget_critic():
    graph, _ = _graph_with_choices()
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Rishikesh under ₹20,000", graph=graph
    )
    # Flight + hotel = 14,000 fits, so the default mode is flight.
    assert result["approval"]["recommended"]["transport_id"] == "flight"
    assert result["budget_report"]["total"] == 14_000

    final = backend.resume_travel_agent(
        result["thread_id"],
        {"action": "approve", "flight_id": "fl-only", "hotel_id": "ht-only", "transport_id": "bus"},
        graph=graph,
    )
    assert final["status"] == "completed"
    assert final["selected_transport"]["mode"] == "bus"
    assert final["budget_report"]["transport_mode"] == "bus"
    assert final["budget_report"]["flight_cost"] == 0
    assert final["budget_report"]["total"] == 5_000 + 1_200
    assert "Bus (road)" in final["answer"]
    assert "Flight | Not used" in final["answer"]


def test_transport_agent_runs_once_across_budget_retries_and_cheaper_request():
    providers = FakeProviders()
    calls: list[int] = []

    def transport_search(trip):
        calls.append(1)
        return [_transport_option(
            "flight", "Flight", 50_000,
            [{"mode": "flight", "cost": 50_000, "duration_minutes": 500}],
        )]

    graph = backend.build_graph(
        flight_search=providers.flights,
        hotel_search=providers.hotels,
        transport_search=transport_search,
        llm_factory=lambda: None,
        checkpointer=MemorySaver(),
    )
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹80,000", graph=graph
    )
    assert [e["agent"] for e in result["events"]].count("flight_agent") == 2
    assert [e["agent"] for e in result["events"]].count("transport_agent") == 1
    second = backend.resume_travel_agent(result["thread_id"], {"action": "cheaper"}, graph=graph)
    assert second["status"] == "awaiting_approval"
    assert [e["agent"] for e in second["events"]].count("transport_agent") == 1
    assert len(calls) == 1
