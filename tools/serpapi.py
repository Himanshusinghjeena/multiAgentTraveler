"""Small SerpApi client (stdlib only: urllib + json).

One free API key covers live Google Flights and Google Hotels search:

    SERPAPI_KEY=...

Every failure raises :class:`SerpApiError`; callers (flights.py / hotels.py)
catch it and fall back to the offline estimate provider.
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request

import config

_ENDPOINT = "https://serpapi.com/search.json"


class SerpApiError(RuntimeError):
    """Raised when SerpApi is not configured, unreachable, or returns an error."""


def is_configured() -> bool:
    return bool(config.serpapi_key())


def _ssl_context() -> ssl.SSLContext | None:
    """Use the certifi CA bundle when the system store is incomplete."""
    try:
        import certifi
    except ImportError:
        return None
    return ssl.create_default_context(cafile=certifi.where())


def search(params: dict) -> dict:
    """Run one SerpApi search (``engine=google_flights`` or ``google_hotels``)."""
    key = config.serpapi_key()
    if not key:
        raise SerpApiError("SERPAPI_KEY is not set.")
    query = dict(params, api_key=key, output="json")
    url = _ENDPOINT + "?" + urllib.parse.urlencode(query)
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    context = _ssl_context()
    try:
        if context is not None:
            with urllib.request.urlopen(request, timeout=25, context=context) as response:
                payload = json.loads(response.read().decode())
        else:
            with urllib.request.urlopen(request, timeout=25) as response:
                payload = json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")[:240]
        raise SerpApiError(f"SerpApi {error.code}: {detail}") from error
    except urllib.error.URLError as error:
        raise SerpApiError(f"SerpApi network error: {error.reason}") from error
    except (ValueError, TimeoutError) as error:
        raise SerpApiError(f"SerpApi response error: {error}") from error
    if not isinstance(payload, dict):
        raise SerpApiError("SerpApi returned an unexpected payload.")
    if payload.get("error"):
        raise SerpApiError(f"SerpApi error: {payload['error']}")
    return payload
