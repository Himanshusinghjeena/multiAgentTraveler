"""Weather tool + in-trip rain re-planner tests (offline, injected forecast)."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver

import app as app_module
import backend
from planning.parser import parse_request
from tools import routes, weather

client = TestClient(app_module.app)


def _fake_forecast(trip, *, alert_day=1):
    start = date.fromisoformat(trip.start_date)
    days = []
    alerts = []
    for index in range(min(trip.days, 3)):
        day = start + timedelta(days=index)
        rainy = index == alert_day
        day_entry = {
            "day_index": index,
            "date": day.isoformat(),
            "weekday": day.strftime("%a"),
            "condition": "rain" if rainy else "clear",
            "description": "Heavy rain" if rainy else "Clear sky",
            "rain_probability": 85 if rainy else 5,
            "rain_mm": 12.0 if rainy else 0.0,
            "temp_max": 17.0 if rainy else 22.0,
            "temp_min": 9.0,
            "alert": rainy,
            "alert_reason": "Heavy rain" if rainy else "",
        }
        days.append(day_entry)
        if rainy:
            alerts.append({
                "day_index": index, "date": day.isoformat(), "weekday": day.strftime("%a"),
                "condition": "rain", "description": "Heavy rain",
                "rain_probability": 85, "rain_mm": 12.0, "reason": "Heavy rain",
            })
    return {
        "available": True,
        "source": "fake-weather",
        "place": trip.destination_city,
        "days": days,
        "alerts": alerts,
        "message": "1 rain risk day(s) in the forecast." if alerts else "No rain risk.",
    }


def _trip_starting_in(days_ahead: int = 2, destination: str = "Manali"):
    start = (date.today() + timedelta(days=days_ahead)).isoformat()
    return parse_request(f"Plan a 3-day trip from Delhi to {destination} starting {start} under ₹20,000")


def test_open_meteo_forecast_is_aggregated_with_rain_alerts(monkeypatch):
    trip = _trip_starting_in()
    start = date.fromisoformat(trip.start_date)
    monkeypatch.setenv("WEATHER_LOOKUP_ONLINE", "1")
    payload = {
        "daily": {
            "time": [(start + timedelta(days=i)).isoformat() for i in range(3)],
            "weather_code": [0, 63, 3],
            "precipitation_probability_max": [5, 80, 25],
            "precipitation_sum": [0.0, 14.5, 0.4],
            "temperature_2m_max": [20.5, 16.0, 18.0],
            "temperature_2m_min": [8.0, 9.5, 7.5],
        }
    }
    monkeypatch.setattr(routes, "_http_get_json", lambda url: payload)
    forecast = weather.forecast_for_trip(trip, today=start)
    assert forecast["available"] is True
    assert forecast["source"] == "open-meteo"
    assert len(forecast["days"]) == 3
    rainy = forecast["days"][1]
    assert rainy["condition"] == "rain"
    assert rainy["rain_probability"] == 80
    assert rainy["rain_mm"] == 14.5
    assert rainy["alert"] is True
    assert [alert["day_index"] for alert in forecast["alerts"]] == [1]
    assert forecast["days"][0]["alert"] is False


def test_openweathermap_provider_is_used_when_key_is_set(monkeypatch):
    trip = _trip_starting_in(1)
    start = date.fromisoformat(trip.start_date)
    monkeypatch.setenv("WEATHER_LOOKUP_ONLINE", "1")
    monkeypatch.setenv("OPENWEATHER_API_KEY", "test-key")
    slot_day = (start + timedelta(days=1)).isoformat()
    payload = {
        "list": [
            {
                "dt_txt": f"{slot_day} 12:00:00",
                "weather": [{"main": "Rain", "description": "moderate rain"}],
                "pop": 0.9, "rain": {"3h": 6.2},
                "main": {"temp": 15.0},
            },
            {
                "dt_txt": f"{slot_day} 15:00:00",
                "weather": [{"main": "Rain", "description": "moderate rain"}],
                "pop": 0.7, "rain": {"3h": 2.0},
                "main": {"temp": 13.0},
            },
        ]
    }
    seen_urls: list[str] = []

    def fake_get(url):
        seen_urls.append(url)
        return payload

    monkeypatch.setattr(routes, "_http_get_json", fake_get)
    forecast = weather.forecast_for_trip(trip, today=start)
    assert forecast["available"] is True
    assert forecast["source"] == "openweathermap"
    assert "appid=test-key" in seen_urls[0]
    day = forecast["days"][0]
    assert day["day_index"] == 1
    assert day["condition"] == "rain"
    assert day["rain_probability"] == 90
    assert day["rain_mm"] == 8.2
    assert day["alert"] is True


def test_weather_is_off_when_lookups_are_disabled(monkeypatch):
    monkeypatch.setenv("WEATHER_LOOKUP_ONLINE", "0")
    forecast = weather.forecast_for_trip(_trip_starting_in())
    assert forecast["available"] is False
    assert forecast["days"] == []
    assert "off" in forecast["message"].lower()


def _completed_group_graph():
    graph = backend.build_graph(llm_factory=lambda: None, checkpointer=MemorySaver())
    result = backend.run_travel_agent(
        "Plan a 5-day trip from Delhi to Rishikesh and Mussoorie starting next Friday under ₹15,000",
        graph=graph,
    )
    assert result["status"] == "awaiting_approval"
    final = backend.resume_travel_agent(result["thread_id"], {"action": "approve"}, graph=graph)
    assert final["status"] == "completed"
    return graph, final


def test_replan_rewrites_rainy_day_indoors_and_keeps_prices():
    graph, final = _completed_group_graph()
    result = backend.replan_for_weather(
        final["thread_id"],
        graph=graph,
        llm_factory=lambda: None,
        weather_provider=lambda trip: _fake_forecast(trip, alert_day=1),
    )
    assert result["success"] is True
    assert result["status"] == "completed"
    assert result["replan"]["days"] == [1]
    assert result["replan"]["reason"] == "rain"
    assert "Day 2" in result["replan"]["summary"]
    # Approved choices and budget are unchanged.
    assert result["selected_flight"]["id"] == final["selected_flight"]["id"]
    assert result["selected_hotel"]["id"] == final["selected_hotel"]["id"]
    assert result["budget_report"]["total"] == final["budget_report"]["total"]
    # Day 2 now uses indoor stops plus a weather line; day 3 is untouched.
    itinerary = result["itinerary"]
    assert "Rain plan" in itinerary
    assert "Weather:" in itinerary
    day2 = itinerary.split("### Day 2")[1].split("### Day 3")[0]
    assert any(word in day2.lower() for word in ("café", "market", "museum", "rain"))
    assert result["answer"].startswith("# 5-Day")
    assert "Live re-plan" in result["answer"]
    assert any(event["agent"] == "weather_replan" for event in result["events"])
    # Saved history now holds the updated plan under the same id.
    import storage

    saved = storage.get_trip(final["thread_id"])
    assert saved["replan"]["days"] == [1]
    assert saved["answer"] == result["answer"]


def test_replan_needs_approved_plan_alerts_and_forecast():
    graph = backend.build_graph(llm_factory=lambda: None, checkpointer=MemorySaver())
    waiting = backend.run_travel_agent(
        "Plan a 3-day trip from Delhi to Manali under ₹40,000", graph=graph
    )
    early = backend.replan_for_weather(
        waiting["thread_id"],
        graph=graph,
        llm_factory=lambda: None,
        weather_provider=lambda trip: _fake_forecast(trip, alert_day=1),
    )
    assert early["success"] is False
    assert "approve" in early["error"].lower()

    backend.resume_travel_agent(waiting["thread_id"], {"action": "approve"}, graph=graph)
    no_alert = backend.replan_for_weather(
        waiting["thread_id"],
        graph=graph,
        llm_factory=lambda: None,
        weather_provider=lambda trip: _fake_forecast(trip, alert_day=-1),
    )
    assert no_alert["success"] is False
    assert "no rain alert" in no_alert["error"].lower()

    unavailable = backend.replan_for_weather(
        waiting["thread_id"],
        graph=graph,
        llm_factory=lambda: None,
        weather_provider=lambda trip: {
            "available": False, "source": None, "place": "Manali",
            "days": [], "alerts": [], "message": "Forecast is not available.",
        },
    )
    assert unavailable["success"] is False
    assert "not available" in unavailable["error"].lower()

    missing = backend.replan_for_weather(
        "trip_missing",
        graph=graph,
        llm_factory=lambda: None,
        weather_provider=lambda trip: _fake_forecast(trip, alert_day=1),
    )
    assert missing["success"] is False


def test_weather_and_replan_api_endpoints(monkeypatch):
    start = client.post(
        "/api/travel",
        json={"message": "Plan a 3-day trip from Delhi to Rishikesh starting next Friday under ₹30,000"},
    ).json()
    thread_id = start["thread_id"]
    assert start["status"] == "awaiting_approval"
    monkeypatch.setattr(backend.weather, "forecast_for_trip", lambda trip: _fake_forecast(trip, alert_day=1))

    before = client.post(f"/api/travel/{thread_id}/replan", json={"day": 1})
    assert before.status_code == 409

    approved = client.post(f"/api/travel/{thread_id}/resume", json={"action": "approve"})
    assert approved.status_code == 200
    assert approved.json()["status"] == "completed"

    forecast = client.get(f"/api/travel/{thread_id}/weather")
    assert forecast.status_code == 200
    body = forecast.json()
    assert body["success"] is True
    assert body["available"] is True
    assert [alert["day_index"] for alert in body["alerts"]] == [1]

    replanned = client.post(f"/api/travel/{thread_id}/replan", json={"day": 1, "reason": "rain"})
    assert replanned.status_code == 200
    data = replanned.json()
    assert data["status"] == "completed"
    assert data["replan"]["days"] == [1]
    assert "Live re-plan" in data["answer"]
    assert client.post("/api/travel/nope/replan", json={}).status_code == 404
    assert client.get("/api/travel/nope/weather").status_code == 404
