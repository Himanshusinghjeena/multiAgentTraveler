"""Run the whole multi-agent graph in-process and print the flow.

Works without any API keys (demo mode: template writer + estimated prices).
Usage:
    python scripts/demo_flow.py "Plan a 5-day trip from Delhi to Tokyo under ₹80,000"
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import backend  # noqa: E402
from planning.budget import format_money  # noqa: E402


def print_events(result: dict, title: str) -> None:
    print(f"\n=== {title} ===")
    for event in result.get("events", []):
        round_tag = f" [round {event['iteration'] + 1}]" if event.get("iteration") else ""
        duration = f" ({event['duration_ms']} ms)" if "duration_ms" in event else ""
        print(f"  - {event['agent']:<16}{round_tag} {event['status']:<12} {event['detail']}{duration}")
    metrics = result.get("metrics") or {}
    if metrics.get("search_rounds"):
        print(
            f"  metrics: flight+hotel parallel {metrics['flight_hotel_parallel_ms']} ms vs "
            f"serial {metrics['flight_hotel_serial_ms']} ms "
            f"(~{metrics['parallel_saving_pct']}% faster across {metrics['search_rounds']} round(s))"
        )


def print_approval(approval: dict) -> None:
    print(f"\n--- Awaiting human approval ---\n{approval['message']}")
    report = approval["budget_report"]
    print(f"Budget report: {report['verdict']} | total {format_money(report['total'], report['currency'])} / budget {format_money(report['budget'], report['currency'])}")
    print("Flights:")
    for option in approval["flights"]:
        print(f"  {option['id']}  {option['airline']} {option['flight_number']}  {option['stops']} stop(s)  {format_money(option['price'], option['currency'])}  [{option['source']}]")
    print("Hotels:")
    for option in approval["hotels"]:
        print(f"  {option['id']}  {option['name']}  {option['nights']} night(s)  {format_money(option['total_price'], option['currency'])}  [{option['source']}]")


def main() -> None:
    query = sys.argv[1] if len(sys.argv) > 1 else "Plan a 5-day trip from Delhi to Tokyo under ₹80,000"
    print(f"Request: {query}")

    result = backend.run_travel_agent(query)
    print_events(result, "Graph run 1 (paused at human approval)")

    if result["status"] == "error":
        print(f"\nValidation error: {result['error']}")
        return
    if result["status"] != "awaiting_approval":
        print("\nFinished without approval step:", result["status"])
        return

    print_approval(result["approval"])
    thread_id = result["thread_id"]

    # If the critic stopped above budget, ask for cheaper options first.
    if result["approval"]["budget_report"]["verdict"] == "over" and not result["approval"]["cap_reached"]:
        print("\n>>> Human decision: ask for cheaper options")
        result = backend.resume_travel_agent(thread_id, {"action": "cheaper"})
        print_events(result, "Graph run 2 (budget loop re-ran)")
        if result["status"] == "awaiting_approval":
            print_approval(result["approval"])

    recommended = result["approval"]["recommended"]
    print(f"\n>>> Human decision: approve {recommended}")
    final = backend.resume_travel_agent(thread_id, {"action": "approve", **recommended})
    print_events(final, "Graph run 3 (itinerary + final answer)")
    print(f"\nThread: {final['thread_id']} | status: {final['status']} | writer: {final['writer']}")
    print("\n================ FINAL ANSWER ================\n")
    print(final["answer"])


if __name__ == "__main__":
    main()
