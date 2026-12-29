"""Request parser tests: budget, days, currency, route, validation."""

from __future__ import annotations

from datetime import date

import pytest

from planning.parser import (
    ParseError,
    parse_budget,
    parse_days,
    parse_request,
    parse_start_date,
)


def test_budget_dollar_before_amount():
    assert parse_budget("a budget of $1200", "INR") == (1200, "USD")


def test_budget_lakh_indian():
    assert parse_budget("under 2 lakhs", "USD") == (200_000, "INR")


def test_budget_rupees_with_commas():
    assert parse_budget("under Rs 80,000", "USD") == (80_000, "INR")


def test_budget_symbol_and_k_suffix():
    assert parse_budget("budget ₹80,000", "USD") == (80_000, "INR")
    assert parse_budget("around 50k", "INR") == (50_000, "INR")


def test_budget_missing_returns_none():
    assert parse_budget("7 days in Japan", "INR") is None
    assert parse_budget("3-day trip to Tokyo", "INR") is None


def test_days_formats():
    assert parse_days("5 days in Dubai", 3) == 5
    assert parse_days("a 3-day trip", 3) == 3
    assert parse_days("two weeks in Europe", 3) == 14
    assert parse_days("one week trip", 3) == 7
    assert parse_days("weekend getaway", 3) == 2
    assert parse_days("trip to Tokyo", 4) == 4


def test_parse_full_request_usd():
    trip = parse_request("Plan a 3-day trip to Tokyo with a budget of $1200")
    assert trip.destination_iata == "NRT"
    assert trip.origin_iata == "DEL"  # default origin
    assert trip.days == 3
    assert trip.nights == 2
    assert trip.budget == 1200
    assert trip.currency == "USD"


def test_parse_full_request_lakh_and_from_country():
    trip = parse_request("Plan a complete 7 days Japan trip from Bangladesh under 2 lakhs.")
    assert trip.origin_iata == "DAC"
    assert trip.destination_iata == "NRT"
    assert trip.days == 7
    assert trip.budget == 200_000
    assert trip.currency == "INR"


def test_parse_full_request_from_city():
    trip = parse_request("Plan a 5-day trip from Mumbai to Singapore under ₹45,000")
    assert trip.origin_iata == "BOM"
    assert trip.destination_iata == "SIN"
    assert trip.budget == 45_000
    assert trip.currency == "INR"


def test_parse_country_as_destination():
    trip = parse_request("7 day Dubai trip from Delhi under Rs 80000")
    assert trip.origin_iata == "DEL"
    assert trip.destination_iata == "DXB"
    assert trip.days == 7
    assert trip.budget == 80_000


def test_missing_budget_is_a_parse_error():
    with pytest.raises(ParseError) as exc:
        parse_request("Plan a 5 day trip to Dubai from Delhi")
    assert "budget" in str(exc.value).lower()


def test_missing_destination_is_a_parse_error():
    with pytest.raises(ParseError):
        parse_request("Plan a 5 day trip under ₹50,000")


def test_same_origin_and_destination_is_rejected():
    with pytest.raises(ParseError):
        parse_request("5 day trip from Delhi to Delhi under ₹50,000")


def test_too_many_days_is_rejected():
    with pytest.raises(ParseError):
        parse_request("45 day trip from Delhi to Tokyo under ₹2,00,000")


def test_unknown_place_has_no_airport():
    from tools import airports

    assert airports.resolve_location_to_iata("some random place") is None


def test_unknown_place_is_a_parse_error():
    with pytest.raises(ParseError) as exc:
        parse_request("4 days plan from delhi to atlantis within budget 8000 per person")
    assert "destination" in str(exc.value).lower()


def test_india_hill_station_uses_nearest_airport():
    trip = parse_request("4 days plan from delhi to munsyari within budget 15000 per person")
    assert trip.origin_iata == "DEL"
    assert trip.destination_iata == "PGH"  # Pantnagar, nearest airport
    assert trip.destination_city == "Munsiyari"
    assert trip.destination_country == "India"
    assert trip.days == 4


def test_india_spots_resolve_to_nearest_airport_with_place_name():
    cases = {
        "Plan a 5-day trip from Delhi to Manali under ₹20,000": ("DEL", "KUU", "Manali"),
        "Plan a 3-day weekend getaway from Delhi to Rishikesh under ₹10,000": ("DEL", "DED", "Rishikesh"),
        "Plan a 5-day trip from Mumbai to Goa under ₹25,000": ("BOM", "GOI", "Goa"),
        "4 day trip to Munnar from Bengaluru under 30000": ("BLR", "COK", "Munnar"),
        "Plan a 6-day trip from Delhi to Leh under ₹40,000": ("DEL", "IXL", "Leh"),
        "I want to visit Rann of Kutch from Ahmedabad for 4 days under ₹25,000": ("AMD", "BHJ", "Rann of Kutch"),
    }
    for query, (origin, iata, city) in cases.items():
        trip = parse_request(query)
        assert (trip.origin_iata, trip.destination_iata, trip.destination_city) == (origin, iata, city), query
        assert trip.destination_country == "India", query


def test_typo_destination_resolves_to_varanasi():
    queries = [
        "5 day trip from lucknow to varansi under ₹20,000",
        "5 day lucknow se varansi budget 20000",
        "varansi trip from lucknow for 5 days under 20000",
    ]
    for query in queries:
        trip = parse_request(query)
        assert (trip.origin_iata, trip.destination_iata, trip.destination_city) == (
            "LKO", "VNS", "Varanasi"
        ), query


def _enable_dynamic_places(monkeypatch):
    monkeypatch.setenv("ROUTE_LOOKUP_ONLINE", "1")
    from tools import airports

    airports.clear_dynamic_cache()
    return airports


def test_dynamic_lookup_resolves_old_names_and_unlisted_spots(monkeypatch):
    airports = _enable_dynamic_places(monkeypatch)
    places = {
        "banaras": ("VNS", "Varanasi"),
        "kashi": ("VNS", "Varanasi"),
        "kumbhalgarh": ("UDR", "Kumbhalgarh"),
    }
    monkeypatch.setattr(airports, "_nominatim_place", lambda phrase: places.get(phrase))
    cases = {
        "5 day trip from lucknow to banaras under ₹20,000": ("VNS", "Varanasi"),
        "5 day trip from lucknow to kashi under ₹20,000": ("VNS", "Varanasi"),
        "5 day trip from delhi to kumbhalgarh under ₹30,000": ("UDR", "Kumbhalgarh"),
    }
    for query, (iata, city) in cases.items():
        trip = parse_request(query)
        assert (trip.destination_iata, trip.destination_city) == (iata, city), query


def test_misspelled_old_name_is_corrected_then_verified(monkeypatch):
    airports = _enable_dynamic_places(monkeypatch)
    monkeypatch.setattr(airports, "_nominatim_place", lambda phrase: None)
    monkeypatch.setattr(
        airports, "_llm_place_guess",
        lambda phrase: "Varanasi" if phrase == "bnaras" else None,
    )
    trip = parse_request("5 day trip from lucknow to bnaras under ₹20,000")
    assert (trip.origin_iata, trip.destination_iata, trip.destination_city) == (
        "LKO", "VNS", "Varanasi"
    )
    with pytest.raises(ParseError):
        parse_request("4 day trip from delhi to atlantis under ₹20,000")


def test_nominatim_lookup_ignores_non_settlement_matches(monkeypatch):
    airports = _enable_dynamic_places(monkeypatch)
    payload = [
        {"category": "landuse", "type": "residential", "name": "Atlantis",
         "lat": "19.1185", "lon": "72.9089", "address": {"country_code": "in"}},
        {"category": "place", "type": "neighbourhood", "name": "Atlantis",
         "lat": "9.9555", "lon": "76.2930", "address": {"country_code": "in"}},
    ]
    monkeypatch.setattr(airports, "_http_get_json", lambda url: payload)
    assert airports._nominatim_place("atlantis") is None

    payload.append({
        "category": "place", "type": "village", "name": "Kumbhalgarh",
        "lat": "25.1481", "lon": "73.5827", "address": {"country_code": "in"},
    })
    assert airports._nominatim_place("kumbhalgarh") == ("UDR", "Kumbhalgarh")


def test_dynamic_lookup_is_not_used_for_known_world_cities(monkeypatch):
    airports = _enable_dynamic_places(monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(airports, "_nominatim_place", lambda phrase: calls.append(phrase))
    assert airports.resolve_location_to_iata("Tokyo") == "NRT"
    assert airports.resolve_location_to_iata("orlando") == "MCO"
    assert calls == []


def test_typos_in_other_places_are_understood():
    cases = {
        "4 day trip from delhi to manli under ₹20,000": ("DEL", "KUU", "Manali"),
        "4 days plan from delhi to munsyari within budget 15000 per person": ("DEL", "PGH", "Munsiyari"),
        "5 day trip from mubai to singapre under ₹80,000": ("BOM", "SIN", "Singapore"),
    }
    for query, (origin, iata, city) in cases.items():
        trip = parse_request(query)
        assert (trip.origin_iata, trip.destination_iata, trip.destination_city) == (origin, iata, city), query


def test_unknown_place_is_not_fuzzy_matched_to_a_city():
    from tools import airports

    assert airports.resolve_location_to_iata("atlantiss") is None
    assert airports.resolve_location_to_iata("atlantis") is None


def test_india_spot_airports_are_valid_indian_airports():
    from tools import airports

    for alias, (code, name) in airports.INDIA_DESTINATIONS.items():
        info = airports.airport_info(code)
        assert info and info.get("country") == "IN", f"{alias} -> {code}"
        assert name and airports._clean(alias) == alias, alias
        assert airports.resolve_place(alias) == (code, name)


def test_natural_language_start_dates():
    base = date(2026, 12, 28)  # Monday
    cases = {
        "Plan a 5-day trip from Delhi to Manali on 15 May under ₹20,000": ("2027-05-15", "2027-05-19", "KUU"),
        "Plan a 5-day trip from Delhi to Manali starting next Friday under ₹20,000": ("2027-01-01", "2027-01-05", "KUU"),
        "Plan a 4-day trip from Delhi to Goa on May 15, 2027 under ₹30,000": ("2027-05-15", "2027-05-18", "GOI"),
        "Plan a 4-day trip from Delhi to Goa on 2027-05-15 under ₹30,000": ("2027-05-15", "2027-05-18", "GOI"),
        "Plan a 4-day trip from Delhi to Goa tomorrow under ₹30,000": ("2026-12-29", "2027-01-01", "GOI"),
        "Plan a 4-day trip from Delhi to Goa in 2 weeks under ₹30,000": ("2027-01-11", "2027-01-14", "GOI"),
        "Plan a 4-day trip from Delhi to Goa next month under ₹30,000": ("2027-01-27", "2027-01-30", "GOI"),
        "Plan a 4-day trip from Delhi to Goa this weekend under ₹30,000": ("2027-01-02", "2027-01-05", "GOI"),
    }
    for query, (start, end, iata) in cases.items():
        trip = parse_request(query, today=base)
        assert (trip.start_date, trip.end_date, trip.destination_iata) == (start, end, iata), query
        assert trip.raw_query == query


def test_default_start_date_is_today_plus_30_days():
    trip = parse_request(
        "Plan a 5-day trip from Delhi to Manali under ₹20,000",
        today=date(2026, 12, 28),
    )
    assert trip.start_date == "2027-01-27"
    assert trip.end_date == "2027-01-31"


def test_weekday_and_leap_day_rules():
    friday = date(2027, 1, 1)
    assert parse_start_date("trip next Friday under ₹20,000", friday)[0] == date(2027, 1, 8)
    assert parse_start_date("trip this Friday under ₹20,000", friday)[0] == date(2027, 1, 1)
    assert parse_start_date("trip on 29 February under ₹20,000", date(2026, 3, 1))[0] == date(2028, 2, 29)


def test_past_or_invalid_explicit_date_is_rejected():
    base = date(2026, 12, 28)
    with pytest.raises(ParseError) as exc:
        parse_request("4-day trip from Delhi to Goa on 15 May 2026 under ₹30,000", today=base)
    assert "past" in str(exc.value).lower()
    with pytest.raises(ParseError) as exc:
        parse_request("4-day trip from Delhi to Goa on 31 February 2027 under ₹30,000", today=base)
    assert "not valid" in str(exc.value).lower()


def test_date_phrase_is_removed_before_route_lookup():
    start, cleaned = parse_start_date("trip to manali starting next Friday under 20000", date(2026, 12, 28))
    assert start == date(2027, 1, 1)
    assert cleaned == "trip to manali under 20000"


def test_multi_stop_routes_parse_in_visit_order():
    cases = {
        "Plan a 5-day trip from Delhi to Rishikesh and Mussoorie under ₹20,000":
            ("DEL", "DED", "Mussoorie", ["Rishikesh"]),
        "5 day Delhi -> Rishikesh -> Mussoorie trip under ₹20,000":
            ("DEL", "DED", "Mussoorie", ["Rishikesh"]),
        "Plan a 5-day trip from Delhi to Mussoorie via Rishikesh under ₹20,000":
            ("DEL", "DED", "Mussoorie", ["Rishikesh"]),
        "4 day trip from Delhi to Rishikesh & Mussoorie under ₹20,000":
            ("DEL", "DED", "Mussoorie", ["Rishikesh"]),
    }
    for query, (origin, iata, city, stopovers) in cases.items():
        trip = parse_request(query)
        assert (trip.origin_iata, trip.destination_iata, trip.destination_city, trip.stopovers) == (
            origin, iata, city, stopovers
        ), query


def test_single_stop_requests_have_no_stopovers():
    trip = parse_request("Plan a 5-day trip from Delhi to Manali under ₹20,000")
    assert trip.stopovers == []
    assert trip.destination_city == "Manali"
