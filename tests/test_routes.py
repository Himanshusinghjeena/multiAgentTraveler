"""Transport planner tests: all modes, towns on the way, cheapest/fastest."""

from __future__ import annotations

from langgraph.checkpoint.memory import MemorySaver

import backend
from planning.parser import parse_request
from tools import routes


def _munsiyari_trip():
    return parse_request("4-day trip from Delhi to Munsiyari under ₹18,000")


def test_all_modes_are_built_for_an_indian_trip():
    options = routes.search_transport(_munsiyari_trip(), online=False)
    modes = {option["mode"] for option in options}
    assert modes == {"flight", "train", "bus", "cab"}
    for option in options:
        assert option["legs"], option["mode"]
        assert option["total_duration_minutes"] > 0
        assert option["total_cost"] > 0
        assert "google.com/maps" in option["maps_url"]
        for leg in option["legs"]:
            assert leg["from"] and leg["to"]
            assert leg["duration"]


def test_cheapest_and_fastest_flags_are_set():
    options = routes.search_transport(_munsiyari_trip(), online=False)
    cheapest = [o for o in options if o["cheapest"]]
    fastest = [o for o in options if o["fastest"]]
    assert len(cheapest) == 1 and len(fastest) == 1
    assert options[0]["cheapest"]  # sorted cheapest first
    assert cheapest[0]["total_cost"] == min(o["total_cost"] for o in options)
    assert fastest[0]["total_duration_minutes"] == min(o["total_duration_minutes"] for o in options)


def test_road_modes_list_towns_on_the_way():
    options = routes.search_transport(_munsiyari_trip(), online=False)
    bus = next(o for o in options if o["mode"] == "bus")
    assert bus["legs"][0]["via"]  # towns between Delhi and Munsiyari
    train = next(o for o in options if o["mode"] == "train")
    assert train["legs"][0]["to"] == "Kathgodam railway station"
    assert train["legs"][0]["via"]


def test_live_flight_fare_replaces_the_flight_estimate():
    trip = _munsiyari_trip()
    options = routes.search_transport(trip, online=False)
    flight = {"price": 9907, "duration": "1h 20m", "airline": "IndiGo",
              "flight_number": "6E 7415", "source": "serpapi"}
    merged = routes.finalize_transport_options(options, flight)
    flight_option = next(o for o in merged if o["mode"] == "flight")
    assert flight_option["legs"][0]["cost"] == 9907
    assert flight_option["legs"][0]["duration"] == "1h 20m"
    assert "IndiGo" in flight_option["legs"][0]["detail"]
    assert flight_option["source"] == "live flight + OSM roads"
    assert flight_option["total_cost"] == 9907 + flight_option["legs"][1]["cost"]


def test_hill_estimates_use_higher_rates_than_plains():
    agra = routes.search_transport(
        parse_request("3-day trip from Delhi to Agra under ₹50,000"), online=False
    )
    hills = routes.search_transport(_munsiyari_trip(), online=False)
    agra_bus = next(o for o in agra if o["mode"] == "bus")["legs"][0]
    hill_bus = next(o for o in hills if o["mode"] == "bus")["legs"][0]
    agra_cab = next(o for o in agra if o["mode"] == "cab")["legs"][0]
    hill_cab = next(o for o in hills if o["mode"] == "cab")["legs"][0]
    assert agra_bus["distance_km"] and hill_bus["distance_km"]
    assert round(agra_bus["cost"] / agra_bus["distance_km"], 1) == 3.4
    assert round(hill_bus["cost"] / hill_bus["distance_km"], 1) == 5.4
    assert round(agra_cab["cost"] / agra_cab["distance_km"], 1) == 25.0
    assert round(hill_cab["cost"] / hill_cab["distance_km"], 1) == 34.0
    assert "Plain-area bus estimate" in agra_bus["detail"]
    assert "Hill bus estimate" in hill_bus["detail"]
    assert "Plain-area private taxi" in agra_cab["detail"]
    assert "Hill private taxi" in hill_cab["detail"]
    assert "Plain-area taxi estimate" in next(o for o in agra if o["mode"] == "cab")["note"]
    assert "Hill-area taxi estimate" in next(o for o in hills if o["mode"] == "cab")["note"]


def test_shared_transfer_uses_hill_rate_for_hill_spots():
    options = routes.search_transport(_munsiyari_trip(), online=False)
    train = next(o for o in options if o["mode"] == "train")
    transfer = train["legs"][1]
    assert transfer["to"] == "Munsiyari"
    assert round(transfer["cost"] / transfer["distance_km"], 1) == 9.0
    assert "hill road" in transfer["detail"]
    flight = next(o for o in options if o["mode"] == "flight")
    flight_transfer = flight["legs"][1]
    assert "hill road" in flight_transfer["detail"]
    assert round(flight_transfer["cost"] / flight_transfer["distance_km"], 1) == 9.0


def test_hill_and_plain_place_classification():
    for place in ("Munsiyari", "Manali", "Nainital", "Darjeeling", "Leh",
                  "Munnar", "Ooty", "Kullu (KUU)", "Mussoorie"):
        assert routes._is_hill_place(place), place
    for place in ("Delhi", "Agra", "Jaipur", "Kathgodam railway station",
                  "Pantnagar (PGH)", ""):
        assert not routes._is_hill_place(place), place


def test_island_destination_has_no_train():
    trip = parse_request("5-day trip from Delhi to Andaman under ₹80,000")
    options = routes.search_transport(trip, online=False)
    assert "train" not in {o["mode"] for o in options}
    assert {"flight", "bus", "cab"} <= {o["mode"] for o in options}


def test_international_trip_is_flight_only():
    trip = parse_request("3-day trip from Delhi to Tokyo under ₹5,00,000")
    options = routes.search_transport(trip, online=False)
    assert [o["mode"] for o in options] == ["flight"]


def test_markdown_lists_every_mode_and_the_cheapest():
    options = routes.search_transport(_munsiyari_trip(), online=False)
    text = routes.transport_markdown(routes.finalize_transport_options(options, None), "INR")
    for label in ("Flight + road transfer", "Train + road transfer", "Bus (road)",
                  "Private cab / taxi"):
        assert label in text
    assert "Cheapest mode" in text and "Fastest mode" in text
    assert "via " in text
    assert "Open in Google Maps" in text


def test_graph_runs_transport_agent_and_answer_has_how_to_reach():
    graph = backend.build_graph(
        transport_search=lambda trip: routes.search_transport(trip, online=False),
        llm_factory=lambda: None,
        checkpointer=MemorySaver(),
    )
    result = backend.run_travel_agent(
        "4-day trip from Delhi to Munsiyari under ₹1,50,000", graph=graph
    )
    assert result["status"] == "awaiting_approval"
    events = result["events"]
    order = [e["agent"] for e in events]
    assert "transport_agent" in order
    assert order.index("transport_agent") < order.index("budget_critic")
    assert {o["mode"] for o in result["approval"]["transports"]} == {
        "flight", "train", "bus", "cab"
    }
    assert {o["mode"] for o in result["transport_options"]} == {
        "flight", "train", "bus", "cab"
    }

    final = backend.resume_travel_agent(result["thread_id"], {"action": "approve"}, graph=graph)
    assert final["status"] == "completed"
    answer = final["answer"]
    assert "How to Reach" in answer
    assert "Train + road transfer" in answer
    assert "Cheapest mode" in answer
    # The selected flight's live fare is used inside the flight option.
    flight_option = next(o for o in final["transport_options"] if o["mode"] == "flight")
    assert flight_option["legs"][0]["cost"] == final["selected_flight"]["price"]
