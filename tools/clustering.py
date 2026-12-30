"""Geographic clustering + pacing guardrail for the day-by-day itinerary.

The itinerary agent uses this module BEFORE writing: known attractions of the
destination (curated coordinates) are grouped into compact geographic zones,
and each trip day gets one zone with at most three stops close together. That
keeps day-wise travel radius small (no back-and-forth across town).

The LLM prompt gets the clustered day plan. After the LLM writes, the pacing
guardrail (:func:`validate_pacing`) checks that no day names a spot assigned to
another day's zone. If it does, the agent swaps in the clustered template plan
so the final itinerary has zero cross-zone jumps.

Attractions carry an ``indoor`` flag so the rain re-planner can prefer cafés,
museums and markets on rainy days.
"""

from __future__ import annotations

import math
import re
from typing import Any

from planning.parser import TripRequest

# place -> [(name, lat, lon, indoor)]
ATTRACTIONS: dict[str, list[tuple[str, float, float, bool]]] = {
    "rishikesh": [
        ("Laxman Jhula", 30.1260, 78.3290, False),
        ("Ram Jhula", 30.1230, 78.3180, False),
        ("Parmarth Niketan", 30.1190, 78.3130, False),
        ("Trayambakeshwar Temple", 30.1280, 78.3340, False),
        ("Beatles Ashram", 30.1130, 78.3240, False),
        ("Rishikesh Market", 30.1080, 78.2950, True),
        ("Triveni Ghat", 30.1020, 78.2930, False),
        ("Neer Garh Waterfall", 30.1400, 78.3080, False),
        ("Café belt, Tapovan", 30.1300, 78.3200, True),
    ],
    "mussoorie": [
        ("Mall Road", 30.4590, 78.0640, True),
        ("Gun Hill", 30.4570, 78.0660, False),
        ("Kempty Falls", 30.4900, 78.0360, False),
        ("Camel's Back Road", 30.4680, 78.0570, False),
        ("Company Garden", 30.4630, 78.0720, False),
        ("Landour & Chaar Dukan", 30.4710, 78.0810, True),
        ("Mussoorie Lake", 30.4470, 78.0430, False),
        ("George Everest House", 30.4350, 78.0350, False),
        ("Tibetan Buddhist Temple, Happy Valley", 30.4700, 78.0850, False),
    ],
    "manali": [
        ("Old Manali", 32.2430, 77.1890, True),
        ("Hadimba Temple", 32.2430, 77.1770, False),
        ("Mall Road Manali", 32.2390, 77.1890, True),
        ("Vashisht Village & Hot Springs", 32.2610, 77.2050, False),
        ("Jogini Falls", 32.2570, 77.2130, False),
        ("Van Vihar", 32.2440, 77.1970, False),
        ("Manu Temple", 32.2460, 77.1830, False),
        ("Tibetan Monastery", 32.2380, 77.1920, True),
        ("Solang Valley", 32.3150, 77.1690, False),
        ("Atal Tunnel", 32.3700, 77.1900, False),
    ],
    "munnar": [
        ("Tea Museum", 10.0950, 77.0590, True),
        ("KDHP Tea Gardens", 10.0850, 77.0700, False),
        ("Munnar Town Market", 10.0890, 77.0600, True),
        ("Pothamedu Viewpoint", 10.0760, 77.0810, False),
        ("Attukal Waterfalls", 10.0800, 77.0790, False),
        ("Mattupetty Dam", 10.1000, 77.1200, False),
        ("Echo Point", 10.1040, 77.1420, False),
        ("Top Station", 10.0780, 77.2360, False),
        ("Eravikulam National Park", 10.1540, 77.0560, False),
    ],
    "tokyo": [
        ("Senso-ji & Asakusa", 35.7150, 139.7970, False),
        ("Tokyo Skytree", 35.7100, 139.8110, True),
        ("Ueno Park & Museums", 35.7140, 139.7740, True),
        ("Tokyo National Museum", 35.7190, 139.7760, True),
        ("Akihabara", 35.6990, 139.7710, True),
        ("Ginza", 35.6710, 139.7650, True),
        ("Tsukiji Outer Market", 35.6660, 139.7700, True),
        ("Tokyo Tower", 35.6590, 139.7460, True),
        ("Shinjuku & Meiji Shrine", 35.6690, 139.7000, False),
        ("Shibuya Crossing", 35.6590, 139.7000, False),
    ],
    "goa": [
        ("Baga Beach", 15.5560, 73.7520, False),
        ("Calangute Beach", 15.5440, 73.7560, False),
        ("Fort Aguada", 15.4930, 73.7730, False),
        ("Sinquerim Beach", 15.5000, 73.7700, False),
        ("Anjuna Flea Market", 15.5830, 73.7420, True),
        ("Chapora Fort", 15.6060, 73.7360, False),
        ("Old Goa Churches", 15.5040, 73.9120, False),
        ("Basilica of Bom Jesus", 15.5010, 73.9120, True),
        ("Panaji Market", 15.4940, 73.8270, True),
        ("Miramar Beach", 15.4840, 73.8080, False),
    ],
    "jaipur": [
        ("City Palace", 26.9250, 75.8230, True),
        ("Hawa Mahal", 26.9230, 75.8260, False),
        ("Jantar Mantar", 26.9240, 75.8240, False),
        ("Amber Fort", 26.9850, 75.8510, False),
        ("Jal Mahal", 26.9540, 75.8500, False),
        ("Panna Meena ka Kund", 26.9820, 75.8600, False),
        ("Albert Hall Museum", 26.9120, 75.8190, True),
        ("Bapu Bazaar", 26.9150, 75.8150, True),
        ("Nahargarh Fort", 26.9370, 75.8150, False),
    ],
    "nainital": [
        ("Naini Lake", 29.3800, 79.4560, False),
        ("Naina Devi Temple", 29.3820, 79.4580, False),
        ("Mall Road", 29.3810, 79.4550, True),
        ("Snow View Point", 29.3940, 79.4520, False),
        ("Tiffin Top", 29.3850, 79.4430, False),
        ("Naini Zoo", 29.3770, 79.4500, False),
        ("Nainital Boat House", 29.3790, 79.4550, False),
    ],
    "shimla": [
        ("Mall Road", 31.1040, 77.1730, True),
        ("The Ridge", 31.1040, 77.1750, False),
        ("Christ Church", 31.1040, 77.1770, False),
        ("Jakhoo Temple", 31.0990, 77.1840, False),
        ("Viceregal Lodge", 31.1030, 77.1430, True),
        ("State Museum", 31.0910, 77.1630, True),
        ("Green Valley", 31.1100, 77.2300, False),
        ("Kufri", 31.0980, 77.2680, False),
    ],
    "dharamshala": [
        ("McLeod Ganj", 32.2420, 76.3200, True),
        ("Dalai Lama Temple", 32.2270, 76.3230, False),
        ("Bhagsu Waterfall", 32.2420, 76.3220, False),
        ("Tibet Museum", 32.2310, 76.3210, True),
        ("St John in the Wilderness", 32.2160, 76.3050, False),
        ("War Memorial", 32.2200, 76.3160, False),
        ("Triund Trek", 32.2630, 76.3340, False),
        ("Kangra Fort", 32.0990, 76.2660, False),
    ],
    "udaipur": [
        ("City Palace", 24.5760, 73.6830, True),
        ("Lake Pichola", 24.5720, 73.6800, False),
        ("Jagdish Temple", 24.5790, 73.6840, False),
        ("Bagore Ki Haveli", 24.5780, 73.6820, True),
        ("Saheliyon Ki Bari", 24.5970, 73.6820, False),
        ("Fateh Sagar Lake", 24.6000, 73.6720, False),
        ("Sajjangarh Monsoon Palace", 24.5930, 73.6400, False),
        ("Vintage Car Museum", 24.5850, 73.6800, True),
    ],
    "varanasi": [
        ("Kashi Vishwanath Temple", 25.3110, 83.0110, False),
        ("Dashashwamedh Ghat", 25.3070, 83.0100, False),
        ("Manikarnika Ghat", 25.3130, 83.0130, False),
        ("Godowlia Market", 25.3090, 83.0080, True),
        ("Bharat Mata Mandir", 25.3110, 83.0040, True),
        ("Assi Ghat", 25.2890, 83.0060, False),
        ("Banaras Hindu University", 25.2680, 82.9910, False),
        ("Ramnagar Fort", 25.2690, 83.0260, False),
        ("Sarnath", 25.3760, 83.0240, False),
    ],
    "agra": [
        ("Taj Mahal", 27.1750, 78.0420, False),
        ("Agra Fort", 27.1790, 78.0210, False),
        ("Mehtab Bagh", 27.1810, 78.0300, False),
        ("Itmad-ud-Daulah", 27.1930, 78.0300, False),
        ("Jama Masjid", 27.1820, 78.0150, False),
        ("Sadar Bazaar", 27.1810, 78.0100, True),
        ("Fatehpur Sikri", 27.0940, 77.6650, False),
    ],
    "delhi": [
        ("India Gate", 28.6130, 77.2290, False),
        ("Humayun's Tomb", 28.5930, 77.2500, False),
        ("Lotus Temple", 28.5530, 77.2590, False),
        ("Qutub Minar", 28.5240, 77.1850, False),
        ("Red Fort", 28.6560, 77.2410, False),
        ("Chandni Chowk", 28.6500, 77.2330, True),
        ("Connaught Place", 28.6320, 77.2200, True),
        ("Akshardham", 28.6120, 77.2770, False),
    ],
    "singapore": [
        ("Marina Bay Sands", 1.2830, 103.8600, True),
        ("Gardens by the Bay", 1.2810, 103.8640, False),
        ("Merlion Park", 1.2860, 103.8540, False),
        ("Chinatown", 1.2830, 103.8440, True),
        ("Little India", 1.3060, 103.8490, True),
        ("Orchard Road", 1.3040, 103.8320, True),
        ("Singapore Botanic Gardens", 1.3140, 103.8160, False),
        ("Sentosa", 1.2490, 103.8300, False),
        ("Universal Studios Singapore", 1.2540, 103.8240, True),
    ],
    "dubai": [
        ("Burj Khalifa", 25.1970, 55.2740, True),
        ("Dubai Mall", 25.1980, 55.2790, True),
        ("Dubai Fountain", 25.1950, 55.2760, False),
        ("Old Dubai & Gold Souk", 25.2700, 55.2970, True),
        ("Dubai Creek", 25.2630, 55.2970, False),
        ("Jumeirah Beach", 25.2050, 55.2380, False),
        ("Burj Al Arab", 25.1410, 55.1850, False),
        ("Museum of the Future", 25.2220, 55.2820, True),
    ],
}

_ALIASES = {
    "mussoorie": "mussoorie", "mcleodganj": "dharamshala", "mcleod ganj": "dharamshala",
    "benaras": "varanasi", "banaras": "varanasi", "kashi": "varanasi",
    "new delhi": "delhi", "north goa": "goa", "south goa": "goa", "cochin": "kochi",
}

MAX_ATTRACTIONS_PER_DAY = 3


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def _key(place: str) -> str:
    text = re.sub(r"\([^)]*\)", " ", str(place or "")).lower()
    text = re.sub(r"[^a-z\s]", " ", text)
    return " ".join(text.split())


def attractions_for(place: str) -> list[dict]:
    """Curated attraction list for a place (empty when the place is unknown)."""
    key = _key(place)
    key = _ALIASES.get(key, key)
    items = ATTRACTIONS.get(key)
    if not items and key.startswith("new "):
        items = ATTRACTIONS.get(key[4:])
    if not items:
        return []
    return [
        {"name": name, "lat": lat, "lon": lon, "indoor": indoor, "zone": ""}
        for name, lat, lon, indoor in items
    ]


def cluster_attractions(items: list[dict], radius_km: float = 4.0) -> list[dict]:
    """Greedy geographic clustering: nearby attractions share one zone."""
    clusters: list[dict] = []
    for item in items:
        best = None
        best_dist = None
        for cluster in clusters:
            dist = _haversine_km(item["lat"], item["lon"], cluster["lat"], cluster["lon"])
            if dist <= radius_km and (best_dist is None or dist < best_dist):
                best, best_dist = cluster, dist
        if best is None:
            clusters.append({"lat": item["lat"], "lon": item["lon"], "items": [item]})
        else:
            best["items"].append(item)
            count = len(best["items"])
            best["lat"] = sum(entry["lat"] for entry in best["items"]) / count
            best["lon"] = sum(entry["lon"] for entry in best["items"]) / count
    for cluster in clusters:
        anchor = min(
            cluster["items"],
            key=lambda entry: _haversine_km(entry["lat"], entry["lon"], cluster["lat"], cluster["lon"]),
        )
        anchor_name = re.sub(r"\s*\([^)]*\)", "", anchor["name"]).split("&")[0].strip()
        zone = f"{anchor_name} area"
        radius = max(
            _haversine_km(entry["lat"], entry["lon"], cluster["lat"], cluster["lon"])
            for entry in cluster["items"]
        )
        cluster["zone"] = zone
        cluster["radius_km"] = round(radius, 1)
        for entry in cluster["items"]:
            entry["zone"] = zone
    clusters.sort(key=lambda cluster: (-len(cluster["items"]), cluster["zone"]))
    return clusters


def _trip_stops(trip: TripRequest) -> list[str]:
    stops = [name for name in (trip.stopovers or []) if name]
    if trip.destination_city and (not stops or stops[-1].lower() != trip.destination_city.lower()):
        stops.append(trip.destination_city)
    return stops or [trip.destination_city]


def _day_stops(days: int, stops: list[str]) -> list[str]:
    if not stops:
        return [""] * days
    if len(stops) == 1 or days <= 1:
        return [stops[0]] * days
    active = stops[:min(len(stops), days)]
    counts = [1] * len(active)
    for index in range(days - len(active)):
        counts[index % len(active)] += 1
    plan: list[str] = []
    for stop, count in zip(active, counts):
        plan.extend([stop] * count)
    return plan


def _ordered_attractions(items: list[dict]) -> list[dict]:
    """Cluster order, nearest-neighbour inside each cluster."""
    clusters = cluster_attractions(items)
    ordered: list[dict] = []
    for cluster in clusters:
        remaining = list(cluster["items"])
        current = remaining.pop(0)
        ordered.append(current)
        while remaining:
            nxt = min(
                remaining,
                key=lambda entry: _haversine_km(current["lat"], current["lon"], entry["lat"], entry["lon"]),
            )
            remaining.remove(nxt)
            ordered.append(nxt)
            current = nxt
    return ordered


def plan_geo_days(trip: TripRequest) -> dict[str, Any] | None:
    """Build the geo-clustered, paced day plan (None when no data exists)."""
    stops = _trip_stops(trip)
    day_stops = _day_stops(trip.days, stops)
    per_stop_days: dict[str, list[int]] = {}
    for index, stop in enumerate(day_stops):
        per_stop_days.setdefault(stop.lower(), []).append(index)

    attractions_by_stop: dict[str, list[dict]] = {}
    for stop in stops:
        items = attractions_for(stop)
        if items:
            attractions_by_stop[stop.lower()] = items
    if not attractions_by_stop:
        return None

    days: list[dict[str, Any]] = [{} for _ in range(trip.days)]
    for stop_lower, indices in per_stop_days.items():
        items = attractions_by_stop.get(stop_lower)
        if not items:
            continue
        ordered = _ordered_attractions(items)
        capacities: list[int] = []
        for index in indices:
            cap = MAX_ATTRACTIONS_PER_DAY
            if index == 0:
                cap = 2
            elif index == trip.days - 1:
                cap = 1
            capacities.append(max(1, cap))
        # Split each geographic cluster into compact day chunks: one zone per
        # day where possible, never more than 3 stops per day.
        grouped: dict[str, list[dict]] = {}
        for entry in ordered:
            grouped.setdefault(entry["zone"], []).append(entry)
        day_chunks: list[list[dict]] = []
        for group in grouped.values():
            cursor = 0
            while cursor < len(group) and len(day_chunks) < len(indices):
                cap = capacities[len(day_chunks)]
                day_chunks.append(group[cursor:cursor + cap])
                cursor += cap
        while len(day_chunks) < len(indices):
            largest = max(range(len(day_chunks)), key=lambda i: len(day_chunks[i]), default=None)
            if largest is None or len(day_chunks[largest]) <= 1:
                break
            chunk = day_chunks[largest]
            half = (len(chunk) + 1) // 2
            day_chunks[largest] = chunk[:half]
            day_chunks.insert(largest + 1, chunk[half:])
        for day_index, chunk in zip(indices, day_chunks):
            if not chunk:
                continue
            zone_counts: dict[str, int] = {}
            for entry in chunk:
                zone_counts[entry["zone"]] = zone_counts.get(entry["zone"], 0) + 1
            zone = max(zone_counts, key=zone_counts.get)
            centroid = (
                sum(entry["lat"] for entry in chunk) / len(chunk),
                sum(entry["lon"] for entry in chunk) / len(chunk),
            )
            radius = max(
                _haversine_km(entry["lat"], entry["lon"], centroid[0], centroid[1])
                for entry in chunk
            )
            days[day_index] = {
                "day": day_index + 1,
                "stop": day_stops[day_index],
                "zone": zone,
                "attractions": [
                    {"name": entry["name"], "indoor": bool(entry["indoor"])}
                    for entry in chunk
                ],
                "radius_km": round(radius, 1),
            }
    if not all(days):
        return None
    max_radius = max(float(day.get("radius_km") or 0) for day in days)
    return {
        "source": "curated-coordinates",
        "days": days,
        "zones": sorted({day["zone"] for day in days}),
        "max_radius_km": round(max_radius, 1),
    }


def _heading_day(text: str) -> int | None:
    match = re.search(r"^\s*(?:#+\s*)?Day\s+(\d+)\b", text or "", re.IGNORECASE)
    return int(match.group(1)) if match else None


def validate_pacing(itinerary: str, geo_plan: dict[str, Any]) -> dict[str, Any]:
    """Count attractions a day names that belong to another day's zone."""
    owner: dict[str, int] = {}
    for day in geo_plan.get("days") or []:
        for attraction in day.get("attractions") or []:
            name = attraction.get("name", "").lower().strip()
            if name:
                owner[name] = int(day["day"])
    violations: list[dict[str, Any]] = []
    current_day: int | None = None
    for raw_line in (itinerary or "").splitlines():
        line = raw_line.strip()
        heading_day = _heading_day(line)
        if heading_day is not None:
            current_day = heading_day
            continue
        if current_day is None or not line:
            continue
        lowered = line.lower()
        for name, expected_day in owner.items():
            if expected_day != current_day and name in lowered:
                violations.append({
                    "day": current_day,
                    "attraction": name,
                    "assigned_day": expected_day,
                })
    return {
        "ok": not violations,
        "cross_zone_jumps": len(violations),
        "violations": violations,
    }
