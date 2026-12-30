"""Geographic clustering + pacing guardrail tests."""

from __future__ import annotations

from langgraph.checkpoint.memory import MemorySaver

import backend
from planning.parser import parse_request
from tools import clustering


def test_geo_plan_groups_attractions_into_compact_day_zones():
    trip = parse_request("Plan a 3-day trip from Delhi to Tokyo under ₹1,50,000")
    plan = clustering.plan_geo_days(trip)
    assert plan is not None
    assert len(plan["days"]) == 3
    for day in plan["days"]:
        assert 1 <= len(day["attractions"]) <= 3
        assert day["zone"]
        assert day["radius_km"] <= 5.0
    names = [entry["name"] for day in plan["days"] for entry in day["attractions"]]
    assert "Senso-ji & Asakusa" in names
    assert plan["max_radius_km"] <= 5.0
    assert len(plan["zones"]) >= 2


def test_geo_plan_for_multi_stop_follows_route_order():
    trip = parse_request(
        "Plan a 5-day trip from Delhi to Rishikesh and Mussoorie under ₹40,000"
    )
    plan = clustering.plan_geo_days(trip)
    assert plan is not None
    stops = [day["stop"] for day in plan["days"]]
    assert stops == ["Rishikesh", "Rishikesh", "Rishikesh", "Mussoorie", "Mussoorie"]
    assert all(day["attractions"] for day in plan["days"])


def test_geo_plan_is_none_for_destinations_without_data():
    trip = parse_request("Plan a 4-day trip from Delhi to Paris under ₹2,00,000")
    assert clustering.plan_geo_days(trip) is None


def test_validate_pacing_detects_cross_zone_jumps():
    trip = parse_request("Plan a 3-day trip from Delhi to Tokyo under ₹1,50,000")
    plan = clustering.plan_geo_days(trip)
    day3_spots = [entry["name"] for entry in plan["days"][2]["attractions"]]
    bad = (
        "### Day 1 — Mon · Arrival\n"
        f"- **Morning:** Visit {day3_spots[0]}.\n"
        "### Day 2 — Tue · City\n"
        "- **Morning:** Visit Ueno Park & Museums.\n"
        "### Day 3 — Wed · Departure\n"
        "- **Morning:** Walk around Ginza.\n"
    )
    report = clustering.validate_pacing(bad, plan)
    assert report["ok"] is False
    assert report["cross_zone_jumps"] >= 1
    assert report["violations"][0]["day"] == 1

    good = "\n".join(
        f"### Day {day['day']} — Day\n"
        + "\n".join(f"- **Morning:** Visit {entry['name']}." for entry in day["attractions"])
        for day in plan["days"]
    )
    clean = clustering.validate_pacing(good, plan)
    assert clean["ok"] is True
    assert clean["cross_zone_jumps"] == 0


class _ViolatingLLM:
    """LLM that puts a day-3 spot on day 1 (a cross-zone jump)."""

    def invoke(self, messages):
        from types import SimpleNamespace

        return SimpleNamespace(content=(
            "### Day 1 — Mon · Arrival\n"
            "- **Morning:** Visit Ginza.\n"
            "- **Afternoon:** Visit Senso-ji & Asakusa.\n"
            "- **Evening:** Dinner.\n"
            "### Day 2 — Tue · City\n"
            "- **Morning:** Visit Ueno Park & Museums.\n"
            "- **Afternoon:** Visit Akihabara.\n"
            "- **Evening:** Dinner.\n"
            "### Day 3 — Wed · Departure\n"
            "- **Morning:** Visit Tokyo Skytree.\n"
        ))


def test_itinerary_agent_uses_geo_plan_and_guardrail_swaps_violating_llm_text():
    graph = backend.build_graph(llm_factory=lambda: _ViolatingLLM(), checkpointer=MemorySaver())
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Tokyo under ₹1,50,000", graph=graph
    )
    final = backend.resume_travel_agent(result["thread_id"], {"action": "approve"}, graph=graph)
    assert final["status"] == "completed"
    assert final["geo_plan"] is not None
    # The LLM text broke the zone rule, so the guardrail used the clustered plan.
    assert "Senso-ji & Asakusa" in final["itinerary"]
    day1 = final["itinerary"].split("### Day 1")[1].split("### Day 2")[0]
    assert "Ginza" not in day1
    geo_event = next(e for e in final["events"] if e["agent"] == "itinerary_agent")
    assert geo_event["geo_clustered"] is True
    assert "Geo guardrail" in geo_event["detail"]


def test_template_itinerary_uses_real_clustered_attractions():
    graph = backend.build_graph(llm_factory=lambda: None, checkpointer=MemorySaver())
    result = backend.run_travel_agent(
        "Plan a 4-day trip from Delhi to Manali under ₹40,000", graph=graph
    )
    final = backend.resume_travel_agent(result["thread_id"], {"action": "approve"}, graph=graph)
    plan = final["geo_plan"]
    assert plan is not None
    itinerary = final["itinerary"]
    for day in plan["days"]:
        assert day["attractions"][0]["name"] in itinerary
    assert "Day 4" in itinerary
