"""Group math tests: groups in the parser, per-person totals, rooms, cab split."""

from __future__ import annotations

from langgraph.checkpoint.memory import MemorySaver

import backend
from planning.budget import evaluate
from planning.parser import parse_request
from tools import routes
from tools.flights import search_flights
from tools.hotels import search_hotels


def test_parser_reads_group_size_persona_and_rooms():
    cases = {
        "Plan a 4-day trip from Delhi to Manali for 4 friends under ₹40,000": (4, "friends", 2),
        "Plan a 4-day trip from Delhi to Manali under ₹40,000": (1, "solo", 1),
        "Plan a 4-day trip from Delhi to Goa for a couple under ₹40,000": (2, "couple", 1),
        "Plan a 5-day trip from Delhi to Manali with family of 4 under ₹60,000": (4, "family", 2),
        "Plan a 5-day trip from Delhi to Manali family with 2 kids under ₹60,000": (4, "family", 2),
        "Plan a 4-day trip from Delhi to Goa for 2 adults and 1 child under ₹40,000": (3, "family", 2),
        "Plan a 4-day trip from Delhi to Manali group of 6 under ₹60,000": (6, "group", 3),
        "Plan a 3-day solo trip from Delhi to Rishikesh under ₹10,000": (1, "solo", 1),
    }
    for query, (travelers, persona, rooms) in cases.items():
        trip = parse_request(query)
        assert (trip.travelers, trip.persona, trip.rooms) == (travelers, persona, rooms), query


def test_flight_and_hotel_prices_scale_with_group_and_rooms():
    solo_trip = parse_request("Plan a 4-day trip from Delhi to Manali under ₹80,000")
    group_trip = parse_request("Plan a 4-day trip from Delhi to Manali for 4 friends under ₹80,000")

    solo_flight = search_flights(solo_trip)[0]
    group_flight = search_flights(group_trip)[0]
    assert solo_flight["price"] == solo_flight["price_per_person"]
    assert group_flight["price"] == group_flight["price_per_person"] * 4
    assert group_flight["travelers"] == 4

    solo_hotel = search_hotels(solo_trip)[0]
    group_hotel = search_hotels(group_trip)[0]
    assert solo_hotel["rooms"] == 1
    assert group_hotel["rooms"] == 2
    assert group_hotel["total_price"] == group_hotel["price_per_night"] * group_hotel["nights"] * 2
    assert group_trip.rooms == 2


def test_transport_scales_per_person_modes_and_whole_cab():
    solo = parse_request("Plan a 4-day trip from Delhi to Manali under ₹80,000")
    four = parse_request("Plan a 4-day trip from Delhi to Manali for 4 friends under ₹80,000")
    five = parse_request("Plan a 4-day trip from Delhi to Manali for 5 friends under ₹80,000")

    def by_mode(trip):
        return {option["mode"]: option for option in routes.search_transport(trip, online=False)}

    solo_options = by_mode(solo)
    four_options = by_mode(four)
    five_options = by_mode(five)

    # Bus is per person: 4 travellers pay 4x, 5 travellers pay 5x.
    assert four_options["bus"]["total_cost"] == solo_options["bus"]["total_cost"] * 4
    assert five_options["bus"]["total_cost"] == solo_options["bus"]["total_cost"] * 5
    assert four_options["bus"]["per_person_cost"] == solo_options["bus"]["total_cost"]

    # Cab is a whole vehicle (up to 4 people): 4 friends need 1 cab, 5 need 2.
    assert four_options["cab"]["total_cost"] == solo_options["cab"]["total_cost"]
    assert five_options["cab"]["total_cost"] == solo_options["cab"]["total_cost"] * 2
    assert four_options["cab"]["per_person_cost"] == round(solo_options["cab"]["total_cost"] / 4)


def test_transport_flags_best_value_mode():
    four = parse_request("Plan a 4-day trip from Delhi to Manali for 4 friends under ₹80,000")
    options = routes.search_transport(four, online=False)
    value = [option for option in options if option.get("best_value")]
    assert len(value) == 1
    assert value[0]["mode"] == routes.best_value_id(options)


def test_budget_report_shows_per_person_share():
    solo = evaluate({"price": 20_000}, {"total_price": 20_000}, 80_000, "INR")
    group = evaluate(
        {"price": 80_000}, {"total_price": 40_000}, 80_000, "INR",
        travelers=4, rooms=2,
    )
    assert solo.per_person_total == 40_000
    assert group.travelers == 4 and group.rooms == 2
    assert group.total == 120_000
    assert group.per_person_total == 30_000
    assert "per person" in group.message
    assert "4 travellers" in group.message


def test_group_graph_recommends_best_value_and_shows_rooms():
    graph = backend.build_graph(llm_factory=lambda: None, checkpointer=MemorySaver())
    result = backend.run_travel_agent(
        "Plan a 4-day trip from Delhi to Manali for 4 friends under ₹40,000", graph=graph
    )
    assert result["status"] == "awaiting_approval"
    approval = result["approval"]
    assert result["trip"]["travelers"] == 4
    assert result["trip"]["rooms"] == 2
    assert approval["group"]["travelers"] == 4
    assert approval["group"]["rooms"] == 2
    assert "4 friends" in approval["group"]["summary"]
    assert approval["budget_report"]["per_person_total"] > 0
    assert approval["best_value_transport_id"]
    assert "Best value for 4 travellers" in approval["message"]
    assert all(option["travelers"] == 4 for option in approval["transports"])
    assert all(option["per_person_cost"] > 0 for option in approval["transports"])
    assert approval["hotels"][0]["rooms"] == 2

    final = backend.resume_travel_agent(result["thread_id"], {"action": "approve"}, graph=graph)
    assert final["status"] == "completed"
    assert "Per person (4 travellers)" in final["answer"]
    assert "2 room(s)" in final["answer"]


def test_solo_trip_stays_unchanged():
    trip = parse_request("Plan a 4-day trip from Delhi to Manali under ₹40,000")
    assert (trip.travelers, trip.persona, trip.rooms) == (1, "solo", 1)
    # A 1-traveller transport option still exposes the split fields.
    options = routes.search_transport(trip, online=False)
    assert all(option["travelers"] == 1 for option in options)
    assert all(option["per_person_cost"] == option["total_cost"] for option in options)
