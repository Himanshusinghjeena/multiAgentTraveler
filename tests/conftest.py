"""Shared test setup: no network, no API keys, isolated SQLite data dir."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Providers/tests must never hit real APIs.
os.environ.pop("GROQ_API_KEY", None)
os.environ.pop("SERPAPI_KEY", None)
os.environ.pop("RAILCORE_KEY", None)
os.environ.pop("UPSCRAPE_API_KEY", None)
os.environ.pop("GOOGLE_PLACES_API_KEY", None)
os.environ.pop("TICKETMASTER_API_KEY", None)
os.environ["LIVE_BUS_SCRAPER"] = "0"
os.environ["MOCK_LATENCY_MS"] = "0"
os.environ["ROUTE_LOOKUP_ONLINE"] = "0"  # road routes: offline straight-line estimates

import backend  # noqa: E402  (path set above)
from tools import airports  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIPMATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MOCK_LATENCY_MS", "0")
    monkeypatch.setenv("ROUTE_LOOKUP_ONLINE", "0")
    monkeypatch.setenv("MAX_BUDGET_RETRIES", "3")
    monkeypatch.setenv("MAX_TOTAL_LOOPS", "6")
    monkeypatch.setenv("DEFAULT_ORIGIN_IATA", "DEL")
    monkeypatch.setenv("DEFAULT_CURRENCY", "INR")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("SERPAPI_KEY", raising=False)
    monkeypatch.delenv("RAILCORE_KEY", raising=False)
    monkeypatch.delenv("UPSCRAPE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_PLACES_API_KEY", raising=False)
    monkeypatch.delenv("TICKETMASTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENWEATHER_API_KEY", raising=False)
    monkeypatch.delenv("WEATHER_LOOKUP_ONLINE", raising=False)
    monkeypatch.setenv("LIVE_BUS_SCRAPER", "0")
    backend.reset_graph()
    airports.clear_dynamic_cache()
    yield
    backend.reset_graph()
    airports.clear_dynamic_cache()
