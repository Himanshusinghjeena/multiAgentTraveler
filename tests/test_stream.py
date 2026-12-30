"""SSE streaming tests: live node events from the graph + resume stream."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

import app as app_module

client = TestClient(app_module.app)

MESSAGE = "Plan a 3-day trip from Delhi to Tokyo under ₹80,000"


def _read_sse(response) -> list[dict]:
    payloads = []
    for line in response.iter_lines():
        if isinstance(line, bytes):
            line = line.decode()
        if line.startswith("data:"):
            payloads.append(json.loads(line[5:].strip()))
    return payloads


def test_stream_endpoint_emits_node_events_then_result():
    with client.stream("POST", "/api/travel/stream", json={"message": MESSAGE}) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        payloads = _read_sse(response)

    assert payloads[0]["type"] == "start"
    assert payloads[0]["thread_id"].startswith("trip_")
    assert payloads[-1]["type"] == "done"
    nodes = [item["node"] for item in payloads if item["type"] == "node"]
    assert nodes[0] == "parse_request"
    assert {"flight_agent", "hotel_agent", "transport_agent", "budget_critic"} <= set(nodes)
    assert "human_review" in nodes
    result = payloads[-1]["result"]
    assert result["status"] == "awaiting_approval"
    assert result["approval"]["flights"] and result["approval"]["hotels"]
    # Every node frame carries a live event with a detail line.
    for item in payloads:
        if item["type"] == "node":
            assert item["event"]["agent"]
            assert item["event"]["status"]


def test_resume_stream_emits_itinerary_and_final_agent_events():
    with client.stream("POST", "/api/travel/stream", json={"message": MESSAGE}) as response:
        payloads = _read_sse(response)
    result = payloads[-1]["result"]
    thread_id = result["thread_id"]

    with client.stream(
        "POST",
        f"/api/travel/{thread_id}/resume/stream",
        json={"action": "approve"},
    ) as response:
        assert response.status_code == 200
        resumed = _read_sse(response)
    nodes = [item["node"] for item in resumed if item["type"] == "node"]
    assert "itinerary_agent" in nodes and "final_agent" in nodes
    assert nodes[-1] == "final_agent"
    final = resumed[-1]["result"]
    assert final["status"] == "completed"
    assert "Day-by-Day Itinerary" in final["answer"]


def test_stream_endpoint_rejects_short_message_and_unknown_thread():
    short = client.post("/api/travel/stream", json={"message": " hi "})
    assert short.status_code == 422
    missing = client.post("/api/travel/nope/resume/stream", json={"action": "approve"})
    assert missing.status_code == 404
