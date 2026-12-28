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
    """Simulated provider latency for the offline estimate providers."""
    try:
        return max(0, int(os.getenv("MOCK_LATENCY_MS", "600")))
    except ValueError:
        return 600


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


def route_lookup_online() -> bool:
    """Use OSRM/Nominatim (OpenStreetMap) for road routes and town lookups.

    Set ``ROUTE_LOOKUP_ONLINE=0`` to force the offline straight-line estimates.
    """
    return os.getenv("ROUTE_LOOKUP_ONLINE", "1").strip().lower() not in ("0", "false", "no", "off")
