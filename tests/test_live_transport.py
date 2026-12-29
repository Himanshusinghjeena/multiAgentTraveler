"""Live train/bus fare and availability tests (providers mocked, no network)."""

from __future__ import annotations

from planning.parser import parse_request
from tools import live_transport, routes


def _munsiyari_trip():
    return parse_request("4-day trip from Delhi to Munsiyari under ₹18,000")


def test_train_lookup_uses_live_fare_and_availability(monkeypatch):
    monkeypatch.setenv("RAILCORE_KEY", "test-key")
    live_transport._STATION_CACHE.clear()
    calls: list[str] = []

    def fake_get(path, params=None):
        calls.append(path)
        if path == "/stations/search":
            code = "NDLS" if "delhi" in (params or {}).get("q", "").lower() else "KGM"
            return {"success": True, "data": {"results": [
                {"station_code": code, "station_name": code, "confidence": 0.9,
                 "is_major": True},
            ]}}
        if path == "/fares/search":
            return {"success": True, "data": {"trains": [
                {"train_number": "12040", "fares": [
                    {"class_code": "CC", "fare": 1200},
                    {"class_code": "SL", "fare": 450},
                ]},
                {"train_number": "13005", "fares": [
                    {"class_code": "SL", "fare": 520},
                ]},
            ]}}
        if path == "/availability/seats":
            assert (params or {}).get("train_number") == "12040"
            assert (params or {}).get("class") == "SL"
            return {"success": True, "data": {"classes": [{
                "class_code": "SL", "status": "AVAILABLE",
                "availability_text": "AVAILABLE-4", "available_count": 4,
                "total_fare": 450,
                "confirmation_probability": {"text": "Available", "percentage": 100},
            }]}}
        raise AssertionError(f"unexpected path {path}")

    monkeypatch.setattr(live_transport, "_railcore_get", fake_get)
    result = live_transport.train_lookup("Delhi", "Kathgodam", "2027-01-27")
    assert result["train_number"] == "12040"
    assert result["class_code"] == "SL"
    assert result["class_name"] == "Sleeper"
    assert result["fare"] == 450
    assert result["availability"]["availability_text"] == "AVAILABLE-4"
    assert result["source"] == "railcore"
    assert calls[:2] == ["/stations/search", "/stations/search"]


def test_train_lookup_keeps_live_fare_when_availability_fails(monkeypatch):
    monkeypatch.setenv("RAILCORE_KEY", "test-key")
    live_transport._STATION_CACHE.clear()

    def fake_get(path, params=None):
        if path == "/stations/search":
            code = "NDLS" if "delhi" in (params or {}).get("q", "").lower() else "KGM"
            return {"success": True, "data": {"results": [
                {"station_code": code, "station_name": code, "confidence": 0.9},
            ]}}
        if path == "/fares/search":
            return {"success": True, "data": {"trains": [
                {"train_number": "12040", "fares": [{"class_code": "SL", "fare": 450}]},
            ]}}
        raise live_transport.LiveTransportError("RailCore 403: PLAN_ENDPOINT_DISABLED")

    monkeypatch.setattr(live_transport, "_railcore_get", fake_get)
    result = live_transport.train_lookup("Delhi", "Kathgodam", "2027-01-27")
    assert result["fare"] == 450
    assert result["availability"] is None


def test_bus_lookup_parses_trips_and_picks_cheapest_available(monkeypatch):
    monkeypatch.setenv("UPSCRAPE_API_KEY", "test-key")

    def fake_open(request, timeout):
        return {"results": [{"data": {"trips": [
            {"operator": "E Bus", "vehicle_type": "A/C Sleeper", "price": 1799,
             "price_max": 3099, "seats_left": 0, "duration": "4h40m0s",
             "departure": "2026-11-16T10:15:00+05:30",
             "arrival": "2026-11-16T14:55:00+05:30"},
            {"operator": "Tushar Travels", "vehicle_type": "A/C Seater", "price": 1199,
             "price_max": 1899, "seats_left": 12, "duration": "4h15m0s",
             "departure": "2026-11-16T23:00:00+05:30",
             "arrival": "2026-11-17T03:15:00+05:30"},
        ]}}]}

    monkeypatch.setattr(live_transport, "_open_json", fake_open)
    result = live_transport.bus_lookup("Delhi", "Agra", "2026-11-16")
    assert result["operator"] == "Tushar Travels"
    assert result["price"] == 1199
    assert result["seats_left"] == 12
    assert result["duration_minutes"] == 255
    assert result["departure"] == "23:00"
    assert result["arrival"] == "03:15"
    assert result["trips_found"] == 2
    assert result["source"] == "upscrape"


def test_bus_lookup_normalizes_new_delhi(monkeypatch):
    monkeypatch.setenv("UPSCRAPE_API_KEY", "test-key")
    captured: dict = {}

    def fake_open(request, timeout):
        import json

        captured.update(json.loads(request.data.decode()))
        return {"results": [{"data": {"trips": [
            {"operator": "Bus Co", "vehicle_type": "A/C Seater", "price": 500,
             "seats_left": 5, "duration": "3h0m0s",
             "departure": "2027-01-27T08:00:00+05:30",
             "arrival": "2027-01-27T11:00:00+05:30"},
        ]}}]}

    monkeypatch.setattr(live_transport, "_open_json", fake_open)
    result = live_transport.bus_lookup("New Delhi", "Agra", "2027-01-27")
    assert result["price"] == 500
    assert captured["input"]["source"] == "Delhi"
    assert captured["input"]["destination"] == "Agra"
    assert live_transport.bus_city("New Delhi") == "Delhi"
    assert live_transport.bus_city("  Agra ") == "Agra"


def test_transport_options_get_live_train_and_bus_data(monkeypatch):
    monkeypatch.setenv("RAILCORE_KEY", "test-key")
    monkeypatch.setenv("UPSCRAPE_API_KEY", "test-key")
    monkeypatch.setenv("LIVE_BUS_SCRAPER", "1")
    monkeypatch.setattr(
        routes, "_road_route",
        lambda a, b, origin, dest, online: routes._haversine_route(a, b, origin, dest),
    )
    monkeypatch.setattr(live_transport, "train_lookup", lambda origin, railhead, date: {
        "train_number": "12040", "class_code": "SL", "class_name": "Sleeper",
        "fare": 450, "journey_date": date,
        "availability": {"availability_text": "AVAILABLE-4", "confirmation": "Available"},
        "source": "railcore",
    })
    monkeypatch.setattr(live_transport, "bus_lookup", lambda origin, dest, date: {
        "operator": "Tushar Travels", "vehicle_type": "A/C Seater", "price": 1199,
        "price_max": 1899, "currency": "INR", "seats_left": 12,
        "duration_minutes": 255, "departure": "23:00", "arrival": "03:15",
        "journey_date": date, "trips_found": 3, "source": "upscrape",
    })

    trip = _munsiyari_trip()
    options = routes.search_transport(trip, online=True)
    train = next(o for o in options if o["mode"] == "train")
    train_leg = train["legs"][0]
    assert train_leg["live"] is True
    assert train_leg["return_estimated"] is True
    assert "return estimated" in train_leg["cost_basis"]
    assert train_leg["cost"] == 900  # 2 x 450 one way
    assert train_leg["availability"] == "AVAILABLE-4"
    assert "Train 12040 (Sleeper)" in train_leg["detail"]
    assert "AVAILABLE-4" in train_leg["detail"]
    assert train["source"] == "live train + OSM roads"
    assert "return leg is estimated" in train["note"]
    assert train["total_cost"] == 900 + sum(leg["cost"] for leg in train["legs"][1:])

    bus = next(o for o in options if o["mode"] == "bus")
    bus_leg = bus["legs"][0]
    assert bus_leg["live"] is True
    assert bus_leg["return_estimated"] is True
    assert "return estimated" in bus_leg["cost_basis"]
    assert bus_leg["cost"] == 2398  # 2 x 1199 one way
    assert bus_leg["availability"] == "12 seats left"
    assert bus_leg["duration_minutes"] == 255
    assert "Tushar Travels" in bus_leg["detail"]
    assert "23:00" in bus_leg["detail"]
    assert bus["source"] == "live bus + OSM roads"
    assert "return leg is estimated" in bus["note"]

    text = routes.transport_markdown(options, trip.currency)
    assert "Train 12040 (Sleeper)" in text
    assert "AVAILABLE-4" in text
    assert "Tushar Travels" in text
    assert "12 seats left" in text
    assert "RailCore (train)" in text
    assert "Return legs are estimated from the outbound fare" in text

    summary = "\n".join(routes.transport_summary_lines(options, trip.currency))
    assert "AVAILABLE-4" in summary
    assert "12 seats left" in summary


def test_bus_scraper_is_experimental_and_off_by_default(monkeypatch):
    monkeypatch.setenv("UPSCRAPE_API_KEY", "test-key")
    monkeypatch.delenv("LIVE_BUS_SCRAPER", raising=False)
    monkeypatch.setattr(
        routes, "_road_route",
        lambda a, b, origin, dest, online: routes._haversine_route(a, b, origin, dest),
    )

    def fail_bus_lookup(*args, **kwargs):
        raise AssertionError("UpScrape bus scraper must be off by default")

    monkeypatch.setattr(live_transport, "bus_lookup", fail_bus_lookup)
    options = routes.search_transport(_munsiyari_trip(), online=True)
    bus = next(o for o in options if o["mode"] == "bus")
    assert bus["source"] == "estimate"
    assert not any(leg.get("live") for leg in bus["legs"])


def test_estimate_mode_still_reports_estimates(monkeypatch):
    trip = _munsiyari_trip()
    options = routes.search_transport(trip, online=False)
    train = next(o for o in options if o["mode"] == "train")
    assert not any(leg.get("live") for leg in train["legs"])
    assert train["source"] == "estimate"
    text = routes.transport_markdown(options, trip.currency)
    assert "All costs are estimates" in text
    assert "Check IRCTC for exact trains" in text
