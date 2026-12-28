"""API tests with FastAPI TestClient (offline demo mode, no API keys)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import app as app_module
import storage

client = TestClient(app_module.app)

MESSAGE = "Plan a 3-day trip from Delhi to Tokyo under ₹80,000"


def start_trip(message: str = MESSAGE):
    return client.post("/api/travel", json={"message": message})


def test_health_reports_demo_mode():
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["llm_configured"] is False
    assert "demo" in body["mode"]


def test_full_flow_start_approve_complete_and_history():
    response = start_trip()
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "awaiting_approval"
    thread_id = data["thread_id"]
    approval = data["approval"]
    assert approval["flights"] and approval["hotels"]
    assert approval["budget_report"]["verdict"] in ("comfortable", "tight", "over")
    assert data["answer"] == ""

    # Approval is required before the itinerary exists.
    state = client.get(f"/api/travel/{thread_id}").json()
    assert state["status"] == "awaiting_approval"

    resume = client.post(
        f"/api/travel/{thread_id}/resume",
        json={
            "action": "approve",
            "flight_id": approval["recommended"]["flight_id"],
            "hotel_id": approval["recommended"]["hotel_id"],
        },
    )
    assert resume.status_code == 200
    final = resume.json()
    assert final["status"] == "completed"
    assert final["selected_flight"]["id"] == approval["recommended"]["flight_id"]
    assert "Trip Summary" in final["answer"]
    assert "Budget Check" in final["answer"]

    # History stores the completed trip once.
    trips = client.get("/api/trips").json()["trips"]
    assert [trip["id"] for trip in trips] == [thread_id]
    detail = client.get(f"/api/trips/{thread_id}").json()
    assert detail["answer"] == final["answer"]

    # A completed thread cannot be resumed again.
    again = client.post(f"/api/travel/{thread_id}/resume", json={"action": "approve"})
    assert again.status_code == 409


def test_resume_rejects_unknown_thread():
    response = client.post("/api/travel/does-not-exist/resume", json={"action": "approve"})
    assert response.status_code == 404
    assert client.get("/api/travel/does-not-exist").status_code == 404


def test_resume_validates_budget_value():
    response = start_trip("Plan a 3-day trip from Delhi to Japan under 2 lakhs")
    thread_id = response.json()["thread_id"]
    bad = client.post(f"/api/travel/{thread_id}/resume", json={"action": "recheck", "budget": -5})
    assert bad.status_code == 422
    body = bad.json()
    assert body["success"] is False
    assert "budget" in body["error"].lower()


def test_resume_supports_cheaper_action():
    response = start_trip()
    first = response.json()
    thread_id = first["thread_id"]
    assert first["status"] == "awaiting_approval"
    # Ask for cheaper options: bounded retry runs, then the graph pauses again.
    cheaper = client.post(f"/api/travel/{thread_id}/resume", json={"action": "cheaper"})
    assert cheaper.status_code == 200
    body = cheaper.json()
    assert body["status"] == "awaiting_approval"
    assert body["approval"]["iteration"] > first["approval"]["iteration"]
    assert body["budget_report"]["total"] <= first["budget_report"]["total"]


def test_missing_budget_returns_422_with_helpful_error():
    response = start_trip("Plan a 5-day trip to Tokyo")
    assert response.status_code == 422
    body = response.json()
    assert body["success"] is False
    assert "budget" in body["error"].lower()


def test_empty_and_short_messages_are_rejected():
    assert client.post("/api/travel", json={"message": "  "}).status_code == 422
    assert client.post("/api/travel", json={"message": "hi"}).status_code == 422
    assert client.post("/api/travel", json={}).status_code == 422


def test_history_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIPMATE_DATA_DIR", str(tmp_path / "isolated"))
    assert storage.list_trips() == []
    assert storage.get_trip("missing") is None


def test_unknown_trip_history_id_returns_404():
    assert client.get("/api/trips/nope").status_code == 404
