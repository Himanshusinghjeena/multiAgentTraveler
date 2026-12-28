"""SerpApi live-price provider tests (no network: the client is stubbed)."""

from __future__ import annotations

import io
import urllib.error
import urllib.parse

import pytest

from planning.parser import TripRequest
from tools import serpapi
from tools.flights import search_flights
from tools.hotels import search_hotels

TRIP = TripRequest(
    origin_iata="DEL",
    origin_city="Delhi",
    destination_iata="NRT",
    destination_city="Tokyo",
    destination_country="JP",
    days=5,
    nights=4,
    budget=120_000,
    currency="INR",
    start_date="2027-01-26",
    end_date="2027-01-30",
)

FLIGHTS_PAYLOAD = {
    "best_flights": [
        {
            "flights": [
                {
                    "departure_airport": {"id": "DEL", "time": "2027-01-26 09:40"},
                    "arrival_airport": {"id": "NRT", "time": "2027-01-26 20:10"},
                    "airline": "Air India",
                    "flight_number": "AI 306",
                }
            ],
            "total_duration": 570,
            "price": 78_500,
            "type": "Round trip",
        }
    ],
    "other_flights": [
        {
            "flights": [
                {
                    "departure_airport": {"id": "DEL", "time": "2027-01-26 02:00"},
                    "arrival_airport": {"id": "HKG", "time": "2027-01-26 09:30"},
                    "airline": "Cathay Pacific",
                    "flight_number": "CX 698",
                },
                {
                    "departure_airport": {"id": "HKG", "time": "2027-01-26 11:00"},
                    "arrival_airport": {"id": "NRT", "time": "2027-01-26 16:05"},
                    "airline": "Cathay Pacific",
                    "flight_number": "CX 520",
                },
            ],
            "total_duration": 785,
            "price": 61_200,
            "type": "Round trip",
        },
        {"flights": [], "price": 50_000},  # ignored: no segments
    ],
}

HOTELS_PAYLOAD = {
    "properties": [
        {
            "name": "Tokyo Grand Plaza",
            "hotel_class": 4,
            "overall_rating": 4.4,
            "rate_per_night": {"lowest": "₹11,000", "extracted_lowest": 11_000},
            "total_rate": {"lowest": "₹44,000", "extracted_lowest": 44_000},
        },
        {
            "name": "Shinjuku Pod Inn",
            "hotel_class": "3-star hotel",
            "overall_rating": 4.06,
            "rate_per_night": {"lowest": "₹5,000", "extracted_lowest": 5_000},
        },
        {"name": "No Price Hotel"},
    ]
}


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #

def test_client_requires_key(monkeypatch):
    monkeypatch.delenv("SERPAPI_KEY", raising=False)
    assert serpapi.is_configured() is False
    with pytest.raises(serpapi.SerpApiError, match="not set"):
        serpapi.search({"engine": "google_hotels"})


def test_client_sends_key_and_params(monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", "test-key")
    captured: dict = {}

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=0, **kwargs):
        captured["url"] = request.full_url
        return FakeResponse(b'{"properties": [{"name": "A"}]}')

    monkeypatch.setattr(serpapi.urllib.request, "urlopen", fake_urlopen)
    payload = serpapi.search({"engine": "google_hotels", "q": "Tokyo hotels"})
    assert payload["properties"][0]["name"] == "A"
    parsed = urllib.parse.urlparse(captured["url"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == "https://serpapi.com/search.json"
    query = urllib.parse.parse_qs(parsed.query)
    assert query["api_key"] == ["test-key"]
    assert query["engine"] == ["google_hotels"]
    assert query["q"] == ["Tokyo hotels"]


def test_client_raises_on_http_and_api_errors(monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", "test-key")

    def fail_urlopen(request, timeout=0, **kwargs):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error": "Invalid API key"}'))

    monkeypatch.setattr(serpapi.urllib.request, "urlopen", fail_urlopen)
    with pytest.raises(serpapi.SerpApiError, match="401"):
        serpapi.search({"engine": "google_flights"})

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(
        serpapi.urllib.request,
        "urlopen",
        lambda request, timeout=0, **kwargs: FakeResponse(b'{"error": "Your account has run out of searches"}'),
    )
    with pytest.raises(serpapi.SerpApiError, match="run out of searches"):
        serpapi.search({"engine": "google_flights"})


# --------------------------------------------------------------------------- #
# Providers
# --------------------------------------------------------------------------- #

def test_flights_use_live_google_flights_when_configured(monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", "test-key")
    calls: list[dict] = []

    def fake_search(params):
        calls.append(params)
        return FLIGHTS_PAYLOAD

    monkeypatch.setattr(serpapi, "search", fake_search)
    options = search_flights(TRIP, limit=4)

    assert [o["price"] for o in options] == [61_200, 78_500]
    cheapest = options[0]
    assert cheapest["source"] == "serpapi"
    assert cheapest["airline"] == "Cathay Pacific"
    assert cheapest["flight_number"] == "CX 698 / CX 520"
    assert cheapest["stops"] == 1
    assert cheapest["duration"] == "13h 05m"
    assert cheapest["depart_time"] == "02:00"
    assert cheapest["arrive_time"] == "16:05"
    direct = options[1]
    assert direct["airline"] == "Air India"
    assert direct["stops"] == 0
    assert direct["duration"] == "9h 30m"

    params = calls[0]
    assert params["engine"] == "google_flights"
    assert params["departure_id"] == "DEL"
    assert params["arrival_id"] == "NRT"
    assert params["outbound_date"] == "2027-01-26"
    assert params["return_date"] == "2027-01-30"
    assert params["type"] == "1"
    assert params["currency"] == "INR"


def test_flight_cap_applies_to_live_options(monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", "test-key")
    monkeypatch.setattr(serpapi, "search", lambda params: FLIGHTS_PAYLOAD)
    options = search_flights(TRIP, max_price=70_000, limit=4)
    assert [o["price"] for o in options] == [61_200]


def test_hotels_use_live_google_hotels_when_configured(monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", "test-key")
    calls: list[dict] = []

    def fake_search(params):
        calls.append(params)
        return HOTELS_PAYLOAD

    monkeypatch.setattr(serpapi, "search", fake_search)
    options = search_hotels(TRIP, limit=4)

    assert [o["total_price"] for o in options] == [20_000, 44_000]  # 5,000 x 4 nights, then 44,000
    pod = options[0]
    assert pod["name"] == "Shinjuku Pod Inn"
    assert pod["source"] == "serpapi"
    assert pod["stars"] == 3
    assert pod["rating"] == 4.1
    assert pod["price_per_night"] == 5_000
    assert pod["nights"] == 4
    plaza = options[1]
    assert plaza["name"] == "Tokyo Grand Plaza"
    assert plaza["stars"] == 4
    assert plaza["rating"] == 4.4
    assert plaza["price_per_night"] == 11_000

    params = calls[0]
    assert params["engine"] == "google_hotels"
    assert params["q"] == "Tokyo hotels"
    assert params["check_in_date"] == "2027-01-26"
    assert params["check_out_date"] == "2027-01-30"
    assert params["currency"] == "INR"


def test_provider_failure_falls_back_to_estimates(monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", "test-key")

    def boom(params):
        raise serpapi.SerpApiError("SerpApi 429: quota exceeded")

    monkeypatch.setattr(serpapi, "search", boom)
    flights = search_flights(TRIP, limit=4)
    hotels = search_hotels(TRIP, limit=4)
    assert flights and all(o["source"] == "estimate" for o in flights)
    assert hotels and all(o["source"] == "estimate" for o in hotels)


def test_health_flag_follows_serpapi_key(monkeypatch):
    from fastapi.testclient import TestClient

    import app as app_module

    client = TestClient(app_module.app)
    monkeypatch.delenv("SERPAPI_KEY", raising=False)
    assert client.get("/health").json()["live_prices"] is False
    monkeypatch.setenv("SERPAPI_KEY", "test-key")
    assert client.get("/health").json()["live_prices"] is True
