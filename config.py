"""Runtime configuration, read from the environment on every call.

Keeping these as functions (not import-time constants) lets tests override env
vars with ``monkeypatch`` without reloading modules.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def data_dir() -> Path:
    path = Path(os.getenv("TRIPMATE_DATA_DIR", str(BASE_DIR / "data")))
    path.mkdir(parents=True, exist_ok=True)
    return path


def trips_db_path() -> Path:
    return data_dir() / "trips.db"


def checkpoint_db_path() -> Path:
    return data_dir() / "checkpoints.sqlite"


def default_origin_iata() -> str:
    return os.getenv("DEFAULT_ORIGIN_IATA", "DEL").strip().upper() or "DEL"


def default_currency() -> str:
    return os.getenv("DEFAULT_CURRENCY", "INR").strip().upper() or "INR"


def default_days() -> int:
    try:
        return max(1, int(os.getenv("DEFAULT_DAYS", "5")))
    except ValueError:
        return 5


def max_budget_retries() -> int:
    """How many automatic 'find cheaper' rounds the budget critic may trigger."""
    try:
        return max(0, int(os.getenv("MAX_BUDGET_RETRIES", "3")))
    except ValueError:
        return 3


def max_total_loops() -> int:
    """Hard cap on graph cycles, including human-requested cheaper rounds."""
    try:
        return max(1, int(os.getenv("MAX_TOTAL_LOOPS", "6")))
    except ValueError:
        return 6


def mock_latency_ms() -> int:
    """Simulated provider latency for the offline estimate providers.

    Off by default. Tests inject a delay to prove the parallel overlap.
    """
    try:
        return max(0, int(os.getenv("MOCK_LATENCY_MS", "0")))
    except ValueError:
        return 0


def groq_api_key() -> str:
    return os.getenv("GROQ_API_KEY", "").strip()


def groq_model() -> str:
    return os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b").strip() or "qwen/qwen3.8-27b"


def groq_max_tokens() -> int:
    """Cap on output tokens per call (Groq free tier limits output tokens/minute)."""
    try:
        return max(256, int(os.getenv("GROQ_MAX_TOKENS", "1000")))
    except ValueError:
        return 1000


def serpapi_key() -> str:
    """SerpApi key for live Google Flights + Google Hotels prices."""
    return os.getenv("SERPAPI_KEY", "").strip()


def railcore_key() -> str:
    """RailCore key for live Indian Railways fares and seat availability."""
    return os.getenv("RAILCORE_KEY", "").strip()


def upscrape_key() -> str:
    """UpScrape key for live MakeMyTrip bus fares and seat availability."""
    return os.getenv("UPSCRAPE_API_KEY", "").strip()


def live_bus_scraper() -> bool:
    """Enable the experimental UpScrape/MakeMyTrip bus scraper (off by default).

    The deterministic hill/plain per-km estimate is the primary bus engine.
    Set ``LIVE_BUS_SCRAPER=1`` to try the paid third-party scraper instead.
    """
    return os.getenv("LIVE_BUS_SCRAPER", "0").strip().lower() in ("1", "true", "yes", "on")


def openweather_api_key() -> str:
    """OpenWeatherMap key for the in-trip weather re-planner (free tier works)."""
    return os.getenv("OPENWEATHER_API_KEY", "").strip()


def weather_online() -> bool:
    """Allow online weather lookups.

    OpenWeatherMap is used when ``OPENWEATHER_API_KEY`` is set; otherwise the
    key-free Open-Meteo forecast API is used. Set ``WEATHER_LOOKUP_ONLINE=0``
    (or ``ROUTE_LOOKUP_ONLINE=0``) to turn forecasts and re-planning off.
    """
    if os.getenv("WEATHER_LOOKUP_ONLINE") is not None:
        enabled = os.getenv("WEATHER_LOOKUP_ONLINE", "1").strip().lower() not in ("0", "false", "no", "off")
    else:
        enabled = route_lookup_online()
    return enabled


def weather_provider() -> str | None:
    """Which weather source to use: openweathermap, open-meteo or None."""
    if not weather_online():
        return None
    if openweather_api_key():
        return "openweathermap"
    return "open-meteo"


def weather_rain_threshold() -> int:
    """Rain probability (%) from which a day gets an outdoor-plan alert."""
    try:
        return max(1, min(100, int(os.getenv("WEATHER_RAIN_THRESHOLD", "50"))))
    except ValueError:
        return 50


def route_lookup_online() -> bool:
    """Use OSRM/Nominatim (OpenStreetMap) for road routes and town lookups.

    Set ``ROUTE_LOOKUP_ONLINE=0`` to force the offline straight-line estimates.
    """
    return os.getenv("ROUTE_LOOKUP_ONLINE", "1").strip().lower() not in ("0", "false", "no", "off")


def google_places_api_key() -> str:
    """Google Places API key for live attraction search (optional)."""
    return os.getenv("GOOGLE_PLACES_API_KEY", "").strip()


def ticketmaster_api_key() -> str:
    """Ticketmaster Discovery API key for live events (optional)."""
    return os.getenv("TICKETMASTER_API_KEY", "").strip()


def configure_observability() -> dict[str, object]:
    """Enable LangSmith tracing when a key is set (no-op without a key).

    Reads the standard ``LANGCHAIN_*`` variables (and the newer ``LANGSMITH_*``
    aliases) and mirrors them so LangChain/LangGraph auto-trace every node.
    """
    key = (
        os.getenv("LANGCHAIN_API_KEY", "").strip()
        or os.getenv("LANGSMITH_API_KEY", "").strip()
    )
    tracing_flag = (
        os.getenv("LANGCHAIN_TRACING_V2")
        or os.getenv("LANGSMITH_TRACING")
        or ""
    ).strip().lower()
    project = (
        os.getenv("LANGCHAIN_PROJECT", "").strip()
        or os.getenv("LANGSMITH_PROJECT", "").strip()
        or "TripMate-Pro"
    )
    enabled = bool(key) and tracing_flag not in ("0", "false", "no", "off")
    if enabled:
        os.environ["LANGCHAIN_TRACING_V2"] = "true"
        os.environ["LANGSMITH_TRACING"] = "true"
        os.environ["LANGCHAIN_API_KEY"] = key
        os.environ["LANGSMITH_API_KEY"] = key
        os.environ["LANGCHAIN_PROJECT"] = project
        os.environ["LANGSMITH_PROJECT"] = project
    return {"enabled": enabled, "project": project if enabled else None}
