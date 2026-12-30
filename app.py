"""FastAPI entry point for TripMate Pro.

Endpoints
---------
GET  /                           Web UI
POST /api/travel                 Start a trip (pauses at approval when ready)
GET  /api/travel/{thread_id}     Current state of a trip thread
POST /api/travel/{thread_id}/resume  Approve / ask for cheaper / change budget
GET  /api/trips                  Saved trip history
GET  /api/trips/{trip_id}        One saved trip
GET  /health                     Health + mode check
"""

from __future__ import annotations

import json
import logging
import traceback
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

import backend
import config
import storage
from tools import mcp, serpapi

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("tripmate.api")

_OBSERVABILITY = config.configure_observability()
if _OBSERVABILITY.get("enabled"):
    logger.info("LangSmith tracing is on (project: %s).", _OBSERVABILITY.get("project"))

BASE_DIR = Path(__file__).resolve().parent
(BASE_DIR / "static").mkdir(exist_ok=True)
(BASE_DIR / "templates").mkdir(exist_ok=True)

app = FastAPI(
    title="TripMate Pro",
    description="Multi-agent travel planner with parallel search, a cyclic budget critic and human approval.",
    version="2.0.0",
)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


class TravelRequest(BaseModel):
    message: str = Field(min_length=3, max_length=2000)
    thread_id: str | None = Field(default=None, max_length=80)


class ResumeRequest(BaseModel):
    action: Literal["approve", "cheaper", "modify", "recheck"] = "approve"
    flight_id: str | None = Field(default=None, max_length=80)
    hotel_id: str | None = Field(default=None, max_length=80)
    transport_id: str | None = Field(default=None, max_length=40)
    budget: float | None = Field(default=None, gt=0, le=100_000_000)


class ReplanRequest(BaseModel):
    day: int | None = Field(default=None, ge=0, le=30)
    reason: str = Field(default="rain", max_length=40)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError):
    errors = exc.errors()
    first = errors[0] if errors else {}
    field = ".".join(str(part) for part in first.get("loc", []) if part != "body") or "request"
    return JSONResponse(
        status_code=422,
        content={"success": False, "error": f"Invalid {field}: {first.get('msg', 'bad request')}"},
    )


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context={})


@app.post("/api/travel")
def start_travel(request_data: TravelRequest):
    message = request_data.message.strip()
    if len(message) < 3:
        return JSONResponse(
            status_code=422,
            content={"success": False, "error": "Please describe your trip in a few words."},
        )
    try:
        result = backend.run_travel_agent(message, request_data.thread_id)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": "Something went wrong while planning the trip. Please try again."},
        )
    if result.get("status") == "error":
        return JSONResponse(status_code=422, content=result)
    return JSONResponse(content=result)


def _sse(stream):
    """Wrap a backend event generator as Server-Sent Events."""
    def generate():
        try:
            for item in stream:
                yield f"data: {json.dumps(item, default=str)}\n\n"
        except Exception as exc:  # noqa: BLE001 - report the failure in-band
            logger.exception("streaming trip failed")
            payload = {"type": "error", "error": "Something went wrong while planning the trip. Please try again."}
            yield f"data: {json.dumps(payload)}\n\n"
    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/travel/stream")
async def start_travel_stream(request_data: TravelRequest):
    message = request_data.message.strip()
    if len(message) < 3:
        return JSONResponse(
            status_code=422,
            content={"success": False, "error": "Please describe your trip in a few words."},
        )
    return _sse(backend.stream_travel_agent(message, request_data.thread_id))


@app.post("/api/travel/{thread_id}/resume/stream")
async def resume_travel_stream(thread_id: str, request_data: ResumeRequest):
    try:
        state = backend.get_thread_state(thread_id)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"success": False, "error": "Could not read this trip session."})
    if state is None:
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": "Trip session not found. Start a new trip."},
        )
    if state.get("status") != "awaiting_approval":
        return JSONResponse(
            status_code=409,
            content={
                "success": False,
                "error": f"This trip is not waiting for approval (status: {state.get('status')}).",
            },
        )
    decision = {
        "action": request_data.action,
        "flight_id": request_data.flight_id,
        "hotel_id": request_data.hotel_id,
        "transport_id": request_data.transport_id,
        "budget": request_data.budget,
    }
    return _sse(backend.stream_travel_agent(thread_id=thread_id, decision=decision))


@app.get("/api/travel/{thread_id}")
def travel_state(thread_id: str):
    try:
        state = backend.get_thread_state(thread_id)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": "Could not read this trip session."},
        )
    if state is None:
        return JSONResponse(status_code=404, content={"success": False, "error": "Trip session not found."})
    return JSONResponse(content=state)


@app.post("/api/travel/{thread_id}/resume")
def resume_travel(thread_id: str, request_data: ResumeRequest):
    try:
        state = backend.get_thread_state(thread_id)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"success": False, "error": "Could not read this trip session."})
    if state is None:
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": "Trip session not found. Start a new trip."},
        )
    if state.get("status") != "awaiting_approval":
        return JSONResponse(
            status_code=409,
            content={
                "success": False,
                "error": f"This trip is not waiting for approval (status: {state.get('status')}).",
            },
        )
    decision = {
        "action": request_data.action,
        "flight_id": request_data.flight_id,
        "hotel_id": request_data.hotel_id,
        "transport_id": request_data.transport_id,
        "budget": request_data.budget,
    }
    try:
        result = backend.resume_travel_agent(thread_id, decision)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": "Something went wrong while resuming the trip. Please try again."},
        )
    if result.get("status") == "error":
        return JSONResponse(status_code=422, content=result)
    return JSONResponse(content=result)


@app.get("/api/travel/{thread_id}/weather")
def travel_weather(thread_id: str):
    try:
        state = backend.get_thread_state(thread_id)
        if state is None:
            return JSONResponse(status_code=404, content={"success": False, "error": "Trip session not found."})
        forecast = backend.weather_for_thread(thread_id)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": "Could not read the weather forecast."},
        )
    if forecast is None:
        return JSONResponse(status_code=404, content={"success": False, "error": "Trip session not found."})
    return JSONResponse(content={"success": True, **forecast})


@app.post("/api/travel/{thread_id}/replan")
def replan_travel(thread_id: str, request_data: ReplanRequest):
    try:
        state = backend.get_thread_state(thread_id)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"success": False, "error": "Could not read this trip session."})
    if state is None:
        return JSONResponse(
            status_code=404,
            content={"success": False, "error": "Trip session not found. Start a new trip."},
        )
    if state.get("status") != "completed":
        return JSONResponse(
            status_code=409,
            content={
                "success": False,
                "error": "Approve the plan first. The re-planner updates an approved itinerary.",
            },
        )
    try:
        result = backend.replan_for_weather(
            thread_id, day=request_data.day, reason=request_data.reason
        )
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": "Something went wrong while updating the plan. Please try again."},
        )
    if result.get("status") == "error" or result.get("success") is False:
        return JSONResponse(status_code=422, content=result)
    return JSONResponse(content=result)


@app.get("/api/tools")
def tools_list():
    registry = mcp.get_registry()
    return {
        "success": True,
        "protocol": mcp.PROTOCOL_VERSION,
        "server": mcp.SERVER_INFO,
        "tools": registry.list_tools(),
    }


@app.post("/api/mcp")
async def mcp_endpoint(request: Request):
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
        )
    if isinstance(payload, list):
        return JSONResponse(content=[mcp.get_registry().handle_jsonrpc(item) for item in payload if isinstance(item, dict)])
    if not isinstance(payload, dict):
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
        )
    return JSONResponse(content=mcp.get_registry().handle_jsonrpc(payload))


@app.get("/api/trips")
def trip_history(limit: int = 20):
    limit = max(1, min(limit, 100))
    return {"success": True, "trips": storage.list_trips(limit)}


@app.get("/api/trips/{trip_id}")
def trip_detail(trip_id: str):
    trip = storage.get_trip(trip_id)
    if trip is None:
        return JSONResponse(status_code=404, content={"success": False, "error": "Trip not found."})
    return JSONResponse(content=trip)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "llm_configured": bool(config.groq_api_key()),
        "live_prices": serpapi.is_configured(),
        "mode": "live" if config.groq_api_key() else "demo (template writer, estimated prices)",
    }


@app.get("/favicon.ico")
async def favicon():
    return JSONResponse(content={})


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)
