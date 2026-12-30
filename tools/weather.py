"""Trip weather forecast for the in-trip re-planner (disruption agent).

Two providers, no required key:

* **OpenWeatherMap** when ``OPENWEATHER_API_KEY`` is set (free tier, 5-day /
  3-hour forecast, aggregated into days).
* **Open-Meteo** otherwise (free, no key, daily forecast up to ~16 days).

Only days inside the trip date range are returned, with a rain alert when the
rain probability crosses ``WEATHER_RAIN_THRESHOLD`` (default 50%) or the
forecast shows rain / snow / a thunderstorm. When the network is off or the
trip is too far ahead for a forecast, ``available`` is False and the re-planner
stays hidden — nothing is invented.
"""

from __future__ import annotations

import logging
import urllib.parse
from datetime import date, timedelta

import config
from planning.parser import TripRequest
from tools import routes

logger = logging.getLogger("tripmate.weather")

_OPENWEATHER_URL = "https://api.openweathermap.org/data/2.5/forecast"
_OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
_FORECAST_DAYS = 16

# Open-Meteo WMO weather codes -> (condition, description)
_WMO = {
    0: ("clear", "Clear sky"),
    1: ("clear", "Mainly clear"),
    2: ("cloudy", "Partly cloudy"),
    3: ("cloudy", "Overcast"),
    45: ("fog", "Fog"),
    48: ("fog", "Rime fog"),
    51: ("drizzle", "Light drizzle"),
    53: ("drizzle", "Drizzle"),
    55: ("drizzle", "Dense drizzle"),
    56: ("drizzle", "Freezing drizzle"),
    57: ("drizzle", "Freezing drizzle"),
    61: ("rain", "Light rain"),
    63: ("rain", "Rain"),
    65: ("rain", "Heavy rain"),
    66: ("rain", "Freezing rain"),
    67: ("rain", "Freezing rain"),
    71: ("snow", "Light snow"),
    73: ("snow", "Snow"),
    75: ("snow", "Heavy snow"),
    77: ("snow", "Snow grains"),
    80: ("rain", "Light showers"),
    81: ("rain", "Rain showers"),
    82: ("rain", "Violent showers"),
    85: ("snow", "Snow showers"),
    86: ("snow", "Heavy snow showers"),
    95: ("thunderstorm", "Thunderstorm"),
    96: ("thunderstorm", "Thunderstorm with hail"),
    99: ("thunderstorm", "Thunderstorm with hail"),
}

_RAIN_CONDITIONS = {"rain", "drizzle", "thunderstorm", "snow"}


def _place_coords(trip: TripRequest) -> tuple[str, tuple[float, float] | None]:
    place = trip.destination_city or trip.destination_iata
    online = config.route_lookup_online()
    coords = routes._geocode(place, online)
    if coords is None:
        coords = routes._airport_coords(trip.destination_iata)
    return place, coords


def _forecast_window(trip: TripRequest, today: date) -> tuple[date | None, date | None]:
    """Part of the trip the provider can actually forecast."""
    start = max(date.fromisoformat(trip.start_date), today)
    end = min(date.fromisoformat(trip.end_date), today + timedelta(days=_FORECAST_DAYS - 1))
    if start > end:
        return None, None
    return start, end


def _day_entry(trip_start: date, day: date, condition: str, description: str,
               rain_probability: int, rain_mm: float, temp_max: float | None,
               temp_min: float | None) -> dict:
    alert = (
        rain_probability >= config.weather_rain_threshold()
        or condition in _RAIN_CONDITIONS
        or (rain_mm or 0) >= 2.0
    )
    reason = ""
    if alert:
        if condition in ("rain", "drizzle", "thunderstorm", "snow"):
            reason = description
        elif rain_probability:
            reason = f"Rain likely ({rain_probability}%)"
        else:
            reason = "Rain expected"
    return {
        "day_index": (day - trip_start).days,
        "date": day.isoformat(),
        "weekday": day.strftime("%a"),
        "condition": condition,
        "description": description,
        "rain_probability": int(max(0, min(100, rain_probability or 0))),
        "rain_mm": round(float(rain_mm or 0), 1),
        "temp_max": round(float(temp_max), 1) if temp_max is not None else None,
        "temp_min": round(float(temp_min), 1) if temp_min is not None else None,
        "alert": alert,
        "alert_reason": reason,
    }


def _open_meteo(lat: float, lon: float, trip: TripRequest, today: date) -> list[dict]:
    start, end = _forecast_window(trip, today)
    if start is None or end is None:
        return []
    query = urllib.parse.urlencode({
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "daily": "weather_code,precipitation_probability_max,precipitation_sum,"
                 "temperature_2m_max,temperature_2m_min",
        "timezone": "auto",
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
    })
    payload = routes._http_get_json(f"{_OPEN_METEO_URL}?{query}")
    daily = (payload or {}).get("daily") or {}
    times = daily.get("time") or []
    trip_start = date.fromisoformat(trip.start_date)

    def at(key: str, index: int):
        values = daily.get(key) or []
        return values[index] if index < len(values) else None

    days: list[dict] = []
    for index, day_text in enumerate(times):
        try:
            day = date.fromisoformat(str(day_text))
        except ValueError:
            continue
        code = at("weather_code", index)
        condition, description = _WMO.get(int(code) if code is not None else -1, ("cloudy", "Cloudy"))
        days.append(_day_entry(
            trip_start, day, condition, description,
            int(at("precipitation_probability_max", index) or 0),
            float(at("precipitation_sum", index) or 0),
            at("temperature_2m_max", index),
            at("temperature_2m_min", index),
        ))
    return days


def _openweathermap(lat: float, lon: float, trip: TripRequest, today: date) -> list[dict]:
    start, end = _forecast_window(trip, today)
    if start is None or end is None:
        return []
    query = urllib.parse.urlencode({
        "lat": f"{lat:.4f}", "lon": f"{lon:.4f}",
        "appid": config.openweather_api_key(), "units": "metric",
    })
    payload = routes._http_get_json(f"{_OPENWEATHER_URL}?{query}")
    slots = (payload or {}).get("list") or []
    buckets: dict[str, list[dict]] = {}
    for slot in slots:
        day_text = str(slot.get("dt_txt") or "")[:10]
        if not day_text:
            continue
        try:
            day = date.fromisoformat(day_text)
        except ValueError:
            continue
        if start <= day <= end:
            buckets.setdefault(day_text, []).append(slot)
    trip_start = date.fromisoformat(trip.start_date)
    days: list[dict] = []
    for day_text in sorted(buckets):
        entries = buckets[day_text]
        main = entries[len(entries) // 2].get("weather") or [{}]
        weather_main = str((main[0] or {}).get("main") or "Clouds").lower()
        condition = {
            "rain": "rain", "drizzle": "drizzle", "thunderstorm": "thunderstorm",
            "snow": "snow", "clear": "clear", "clouds": "cloudy",
            "mist": "fog", "fog": "fog", "haze": "fog",
        }.get(weather_main, "cloudy")
        description = str((main[0] or {}).get("description") or weather_main).capitalize()
        pop = max(float(slot.get("pop") or 0) for slot in entries) * 100.0
        rain_mm = sum(float((slot.get("rain") or {}).get("3h") or 0) for slot in entries)
        temps = [float((slot.get("main") or {}).get("temp")) for slot in entries
                 if (slot.get("main") or {}).get("temp") is not None]
        days.append(_day_entry(
            trip_start, date.fromisoformat(day_text), condition, description,
            round(pop), rain_mm,
            max(temps) if temps else None,
            min(temps) if temps else None,
        ))
    return days


def forecast_for_trip(trip: TripRequest, *, today: date | None = None) -> dict:
    """Day-wise forecast + rain alerts for the trip dates (never raises)."""
    base_day = today or date.today()
    provider = config.weather_provider()
    place, coords = _place_coords(trip)
    empty = {
        "available": False, "source": provider, "place": place,
        "days": [], "alerts": [],
        "message": "Weather forecasts are off (set WEATHER_LOOKUP_ONLINE=1 or ROUTE_LOOKUP_ONLINE=1).",
    }
    if provider is None:
        return empty
    if coords is None:
        empty["message"] = "Could not find coordinates for this destination."
        return empty
    try:
        if provider == "openweathermap":
            days = _openweathermap(coords[0], coords[1], trip, base_day)
        else:
            days = _open_meteo(coords[0], coords[1], trip, base_day)
    except Exception as exc:  # noqa: BLE001 - weather is optional
        logger.warning("weather lookup failed for %s: %s", place, exc)
        empty["message"] = "Weather service is not reachable right now."
        return empty
    alerts = [
        {
            "day_index": day["day_index"],
            "date": day["date"],
            "weekday": day["weekday"],
            "condition": day["condition"],
            "description": day["description"],
            "rain_probability": day["rain_probability"],
            "rain_mm": day["rain_mm"],
            "reason": day["alert_reason"],
        }
        for day in days if day.get("alert")
    ]
    if not days:
        empty["message"] = (
            "Forecast is not available for these dates yet. Forecasts cover about "
            "two weeks ahead, so check again closer to the trip."
        )
        return empty
    return {
        "available": True,
        "source": provider,
        "place": place,
        "lat": round(coords[0], 4),
        "lon": round(coords[1], 4),
        "days": days,
        "alerts": alerts,
        "message": (
            f"{len(alerts)} rain risk day(s) in the forecast." if alerts
            else "No rain risk in the forecast for these dates."
        ),
    }
