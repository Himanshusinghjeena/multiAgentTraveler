"""Budget critic rule tests: deterministic verdicts and money formatting."""

from __future__ import annotations

from planning.budget import evaluate, format_money, recommended_pair


def make_flight(price: int, fid: str = "fl-1") -> dict:
    return {"id": fid, "price": price, "currency": "INR"}


def make_hotel(total: int, hid: str = "ht-1") -> dict:
    return {"id": hid, "total_price": total, "nights": 2, "currency": "INR"}


def test_comfortable_when_well_under_budget():
    report = evaluate(make_flight(30_000), make_hotel(30_000), 100_000, "INR")
    assert report.verdict == "comfortable"
    assert report.within_budget is True
    assert report.total == 60_000
    assert report.remaining == 40_000
    assert report.used_pct == 60.0


def test_tight_between_85_and_100_percent():
    report = evaluate(make_flight(45_000), make_hotel(45_000), 100_000, "INR")
    assert report.verdict == "tight"
    assert report.within_budget is True
    assert report.remaining == 10_000


def test_exactly_on_budget_is_tight_not_over():
    report = evaluate(make_flight(50_000), make_hotel(50_000), 100_000, "INR")
    assert report.verdict == "tight"
    assert report.within_budget is True


def test_over_budget_reports_amount_and_suggestions():
    report = evaluate(make_flight(70_000), make_hotel(60_000), 100_000, "INR")
    assert report.verdict == "over"
    assert report.within_budget is False
    assert report.remaining == -30_000
    assert "30,000" in report.message
    assert report.suggestions


def test_missing_options_is_unavailable():
    report = evaluate(None, None, 100_000, "INR")
    assert report.verdict == "unavailable"
    assert report.within_budget is False
    assert set(report.missing) == {"flight", "hotel"}


def test_only_flight_missing_uses_hotel_price():
    report = evaluate(None, make_hotel(40_000), 100_000, "INR")
    assert report.total == 40_000
    assert report.missing == ["flight"]
    assert report.verdict == "comfortable"


def test_recommended_pair_takes_first_option():
    flights = [make_flight(50_000, "fl-rec"), make_flight(20_000, "fl-cheap")]
    hotels = [make_hotel(40_000, "ht-rec"), make_hotel(10_000, "ht-cheap")]
    flight, hotel = recommended_pair(flights, hotels)
    assert flight["id"] == "fl-rec"
    assert hotel["id"] == "ht-rec"


def test_recommended_pair_handles_empty_lists():
    assert recommended_pair([], []) == (None, None)


def test_format_money_indian_grouping():
    assert format_money(120_000, "INR") == "₹1,20,000"
    assert format_money(12_34_567, "INR") == "₹12,34,567"
    assert format_money(950, "INR") == "₹950"
    assert format_money(1200, "USD") == "$1,200"
    assert format_money(-5000, "INR") == "-₹5,000"
    assert format_money(800, "AED") == "AED 800"



def test_evaluation_is_deterministic():
    a = evaluate(make_flight(40_000), make_hotel(30_000), 100_000, "INR")
    b = evaluate(make_flight(40_000), make_hotel(30_000), 100_000, "INR")
    assert a.to_dict() == b.to_dict()


def test_non_flight_transport_replaces_flight_in_total():
    transport = {
        "mode": "bus", "label": "Bus (road)", "total_cost": 1_200,
        "legs": [{"mode": "bus", "cost": 1_200}],
    }
    report = evaluate(make_flight(9_000), make_hotel(5_000), 10_000, "INR", transport=transport)
    assert report.transport_mode == "bus"
    assert report.transport_cost == 1_200
    assert report.flight_cost == 0
    assert report.total == 6_200
    assert report.verdict == "comfortable"
    assert report.missing == []


def test_flight_transport_adds_only_road_transfer_on_top_of_flight():
    transport = {
        "mode": "flight", "label": "Flight + road transfer", "total_cost": 9_500,
        "legs": [{"mode": "flight", "cost": 9_000}, {"mode": "bus", "cost": 500}],
    }
    report = evaluate(make_flight(9_000), make_hotel(5_000), 20_000, "INR", transport=transport)
    assert report.transport_mode == "flight"
    assert report.flight_cost == 9_000
    assert report.transport_cost == 500
    assert report.total == 14_500
