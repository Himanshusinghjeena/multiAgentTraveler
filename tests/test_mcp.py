"""MCP-style tool registry + JSON-RPC endpoint tests (offline)."""

from __future__ import annotations

from fastapi.testclient import TestClient

import app as app_module
from planning.parser import parse_request

client = TestClient(app_module.app)


def test_tools_endpoint_lists_builtin_tools():
    body = client.get("/api/tools").json()
    assert body["success"] is True
    names = {tool["name"] for tool in body["tools"]}
    assert names == {
        "flights.search", "hotels.search", "transport.search",
        "weather.forecast", "itinerary.geo_plan",
        "places.attractions", "events.search",
    }
    for tool in body["tools"]:
        assert tool["description"]
        assert tool["inputSchema"]["type"] == "object"


def test_mcp_initialize_and_tools_list():
    init = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init.status_code == 200
    result = init.json()["result"]
    assert result["protocolVersion"]
    assert result["serverInfo"]["name"] == "tripmate-pro-tools"
    assert "tools" in result["capabilities"]

    listed = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = listed.json()["result"]["tools"]
    assert len(tools) == 7


def test_mcp_tools_call_runs_transport_and_geo_tools():
    trip = parse_request("Plan a 4-day trip from Delhi to Manali for 4 friends under ₹50,000")
    call = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "transport.search", "arguments": {"trip": trip.model_dump(), "online": False}},
    })
    result = call.json()["result"]
    assert result["isError"] is False
    modes = {option["mode"] for option in result["structuredContent"]}
    assert {"flight", "train", "bus", "cab"} <= modes
    assert all(option["travelers"] == 4 for option in result["structuredContent"])

    geo = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "itinerary.geo_plan", "arguments": {"trip": trip.model_dump()}},
    }).json()["result"]
    assert geo["isError"] is False
    assert len(geo["structuredContent"]["days"]) == 4


def test_mcp_errors_are_reported_in_band():
    unknown_tool = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "nope.tool", "arguments": {}},
    }).json()["result"]
    assert unknown_tool["isError"] is True
    assert "Unknown tool" in unknown_tool["content"][0]["text"]

    bad_args = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
        "params": {"name": "flights.search", "arguments": {"trip": {"bad": 1}}},
    }).json()["result"]
    assert bad_args["isError"] is True

    unknown_method = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 7, "method": "does/not/exist",
    }).json()
    assert unknown_method["error"]["code"] == -32601

    bad_body = client.post("/api/mcp", content="not json", headers={"Content-Type": "application/json"})
    assert bad_body.status_code == 400
