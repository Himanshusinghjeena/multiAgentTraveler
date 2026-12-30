"""Destination Research agent, events tool, supervisor and LangSmith config tests."""

from __future__ import annotations

import config
from langgraph.checkpoint.memory import MemorySaver

import backend
from planning.parser import parse_request
from tools import destination, events


class _FakeResponse:
    def __init__(self, payload: dict):
        self._body = payload

    def read(self):
        import json

        return json.dumps(self._body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_research_destination_offline_uses_curated_places_and_tips():
    trip = parse_request("Plan a 3-day trip from Delhi to Rishikesh under ₹20,000")
    info = destination.research_destination(trip)
    assert info["destination"] == "Rishikesh"
    assert info["sources"]["places"] == "curated"
    names = [item["name"] for item in info["attractions"]]
    assert "Laxman Jhula" in names
    assert info["events"]["available"] is False
    assert "TICKETMASTER_API_KEY" in info["events"]["note"]
    assert info["weather"]["available"] is False
    assert any("no visa needed" in tip.lower() for tip in info["tips"])


def test_google_places_key_is_used_when_available(monkeypatch):
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "test-key")
    monkeypatch.setattr(
        destination, "_google_places",
        lambda place, key, limit: [{"name": "Live Spot", "stop": place, "indoor": False}],
    )
    result = destination.places_for_place("Rishikesh")
    assert result["source"] == "google-places"
    assert result["items"][0]["name"] == "Live Spot"


def test_google_places_failure_falls_back_to_curated(monkeypatch):
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "test-key")

    def fail(*_args, **_kwargs):
        raise RuntimeError("places down")

    monkeypatch.setattr(destination, "_google_places", fail)
    result = destination.places_for_place("Rishikesh")
    assert result["source"] == "curated"
    assert result["items"]


def test_events_tool_live_and_offline(monkeypatch):
    trip = parse_request("Plan a 3-day trip from Delhi to Rishikesh under ₹20,000")
    assert events.events_for_trip(trip)["available"] is False

    monkeypatch.setenv("TICKETMASTER_API_KEY", "test-key")
    payload = {
        "_embedded": {
            "events": [
                {
                    "name": "Ganga Aarti Special",
                    "url": "https://example.com/e1",
                    "dates": {"start": {"localDate": "2027-01-08", "localTime": "18:00:00"}},
                    "_embedded": {"venues": [{"name": "Triveni Ghat"}]},
                }
            ]
        }
    }
    monkeypatch.setattr(events.urllib.request, "urlopen", lambda *a, **k: _FakeResponse(payload))
    live = events.events_for_trip(trip)
    assert live["available"] is True
    assert live["source"] == "ticketmaster"
    assert live["events"][0]["name"] == "Ganga Aarti Special"
    assert live["events"][0]["venue"] == "Triveni Ghat"


def test_graph_runs_supervisor_and_destination_agent():
    graph = backend.build_graph(llm_factory=lambda: None, checkpointer=MemorySaver())
    result = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Rishikesh under ₹20,000", graph=graph
    )
    assert result["status"] == "awaiting_approval"
    order = [event["agent"] for event in result["events"]]
    assert order[0] == "parse_request"
    assert order[1] == "supervisor"
    assert "destination_agent" in order
    assert order.index("destination_agent") < order.index("budget_critic")
    assert result["supervisor_plan"]["mode"] == "parallel"
    assert "destination_agent" in result["supervisor_plan"]["workers"]
    assert result["destination"] and result["destination"]["attractions"]
    assert result["approval"]["destination"]["attractions"]

    final = backend.resume_travel_agent(result["thread_id"], {"action": "approve"}, graph=graph)
    assert final["status"] == "completed"
    assert "Destination research" in final["answer"]
    assert "Places to see" in final["answer"]


def test_configure_observability_mirrors_langsmith_vars(monkeypatch):
    for name in ("LANGCHAIN_API_KEY", "LANGSMITH_API_KEY", "LANGCHAIN_TRACING_V2", "LANGCHAIN_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    off = config.configure_observability()
    assert off["enabled"] is False

    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    monkeypatch.setenv("LANGCHAIN_API_KEY", "ls-test-key")
    on = config.configure_observability()
    assert on["enabled"] is True
    assert on["project"] == "TripMate-Pro"
    assert __import__("os").environ["LANGSMITH_TRACING"] == "true"
    assert __import__("os").environ["LANGSMITH_PROJECT"] == "TripMate-Pro"
