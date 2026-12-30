"""Multi-mode transport planner: how to reach the destination and at what cost.

Builds Google-Maps-like options for one trip:

* **Flight** — fly to the nearest airport, then road transfer to the spot.
* **Train** — train to the nearest railhead, then road transfer to the spot.
* **Bus** — direct road route with the towns you pass through.
* **Cab** — private taxi/cab for the whole round trip.

Road distance, drive time and the towns along the way come from the public
OSRM router (OpenStreetMap). Place coordinates come from OSM Nominatim.
When the network is off or fails, the module falls back to deterministic
straight-line estimates, so the graph always has options to show.
All costs are estimates; the flight cost is replaced by the live/selected
flight fare in :func:`finalize_transport_options`.
"""

from __future__ import annotations

import json
import logging
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import config
from planning.parser import TripRequest
from tools import airports, live_transport, serpapi

logger = logging.getLogger("tripmate.routes")

_OSRM_URL = "https://router.project-osrm.org/route/v1/driving/"
_NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
_USER_AGENT = "TripMatePro/2.0 (local travel planner demo)"
_HTTP_TIMEOUT = 8

# --------------------------------------------------------------------------- #
# Coordinates of Indian towns, hill spots and railheads (lat, lon).
# Airport cities are added at runtime from ``airportsdata``.
# --------------------------------------------------------------------------- #
TOWNS: dict[str, tuple[float, float]] = {
    # Uttarakhand
    "moradabad": (28.8386, 78.7733), "rampur": (28.8154, 79.0250),
    "bareilly": (28.3670, 79.4304), "haldwani": (29.2183, 79.5130),
    "kathgodam": (29.2720, 79.5470), "almora": (29.5971, 79.6591),
    "pithoragarh": (29.5828, 80.2181), "rudrapur": (28.9845, 79.4067),
    "haridwar": (29.9457, 78.1642), "rishikesh": (30.0869, 78.2676),
    "dehradun": (30.3165, 78.0322), "mussoorie": (30.4598, 78.0644),
    "nainital": (29.3803, 79.4636), "ranikhet": (29.6418, 79.4322),
    "kausani": (29.8430, 79.6040), "kotdwar": (29.7460, 78.5220),
    "joshimath": (30.5556, 79.5644), "auli": (30.5300, 79.5700),
    "munsiyari": (30.0670, 80.2370),
    # Himachal, Ladakh & J&K
    "shimla": (31.1048, 77.1734), "kalka": (30.8398, 76.9447),
    "solan": (30.9045, 77.0967), "mandi": (31.7080, 76.9319),
    "kullu": (31.9578, 77.1095), "manali": (32.2432, 77.1892),
    "dharamshala": (32.2190, 76.3234), "joginder nagar": (31.9840, 76.7900),
    "dalhousie": (32.5387, 75.9722), "pathankot": (32.2643, 75.6421),
    "jammu tawi": (32.6917, 74.8637), "udhampur": (32.9160, 75.1320),
    "srinagar": (34.0837, 74.7973), "leh": (34.1526, 77.5771),
    # Punjab, Rajasthan, Delhi & UP
    "ambala": (30.3782, 76.7767), "ludhiana": (30.9010, 75.8573),
    "jalandhar": (31.3260, 75.5762), "amritsar": (31.6340, 74.8723),
    "mathura": (27.4924, 77.6737), "agra": (27.1767, 78.0081),
    "alwar": (27.5530, 76.6346), "bharatpur": (27.2152, 77.4977),
    "jaipur": (26.9124, 75.7873), "ajmer": (26.4499, 74.6399),
    "pushkar": (26.4899, 74.5511), "sawai madhopur": (26.0230, 76.3440),
    "kota": (25.2138, 75.8648), "chittorgarh": (24.8887, 74.6269),
    "udaipur": (24.5854, 73.7125), "abu road": (24.4807, 72.7817),
    "mount abu": (24.5926, 72.7156), "jodhpur": (26.2389, 73.0243),
    "bikaner": (28.0229, 73.3119), "jaisalmer": (26.9157, 70.9083),
    "lucknow": (26.8467, 80.9462), "kanpur": (26.4499, 80.3319),
    "prayagraj": (25.4358, 81.8463), "varanasi": (25.3176, 82.9739),
    "mirzapur": (25.1460, 82.5710), "ayodhya": (26.7922, 82.1998),
    # MP, Maharashtra & Gujarat
    "gwalior": (26.2183, 78.1828), "jhansi": (25.4484, 78.5685),
    "bhopal": (23.2599, 77.4126), "ujjain": (23.1793, 75.7849),
    "indore": (22.7196, 75.8577), "ratlam": (23.3315, 75.0367),
    "sagar": (23.8388, 78.7378), "jabalpur": (23.1815, 79.9864),
    "satna": (24.6005, 80.8322), "rewa": (24.5362, 81.3037),
    "nagpur": (21.1458, 79.0882), "nashik": (19.9975, 73.7898),
    "dhule": (20.9042, 74.7749), "jalgaon": (21.0077, 75.5626),
    "malegaon": (20.5579, 74.5280), "aurangabad": (19.8762, 75.3433),
    "panvel": (18.9894, 73.1175), "pune": (18.5204, 73.8567),
    "satara": (17.6805, 74.0183), "kolhapur": (16.7050, 74.2433),
    "solapur": (17.6599, 75.9064), "ratnagiri": (16.9902, 73.3120),
    "surat": (21.1702, 72.8311), "vadodara": (22.3072, 73.1812),
    "ahmedabad": (23.0225, 72.5714), "rajkot": (22.3039, 70.8022),
    "bhuj": (23.2420, 69.6669), "veraval": (20.9159, 70.3623),
    # South India
    "belagavi": (15.8497, 74.4977), "hubballi": (15.3647, 75.1240),
    "hosapete": (15.2688, 76.3872), "chikmagalur": (13.3161, 75.7720),
    "kadur": (13.5528, 76.0116), "hassan": (13.0068, 76.0996),
    "mysuru": (12.2958, 76.6394), "bengaluru": (12.9716, 77.5946),
    "tumakuru": (13.3379, 77.1173), "mangaluru": (12.9141, 74.8560),
    "gokarna": (14.5479, 74.3188), "panaji": (15.4909, 73.8278),
    "thivim": (15.6056, 73.8310), "madgaon": (15.2740, 73.9580),
    "aluva": (10.1076, 76.3516), "kochi": (9.9312, 76.2673),
    "kottayam": (9.5916, 76.5222), "alappuzha": (9.4981, 76.3388),
    "thrissur": (10.5276, 76.2144), "palakkad": (10.7867, 76.6548),
    "kozhikode": (11.2588, 75.7804), "kannur": (11.8745, 75.3704),
    "munnar": (10.0889, 77.0595), "trivandrum": (8.5241, 76.9366),
    "kanyakumari": (8.0883, 77.5385), "coimbatore": (11.0168, 76.9558),
    "mettupalayam": (11.2990, 76.9440), "ooty": (11.4102, 76.6950),
    "salem": (11.6643, 78.1460), "erode": (11.3410, 77.7172),
    "vellore": (12.9165, 79.1325), "chennai": (13.0827, 80.2707),
    "madurai": (9.9252, 78.1198), "tiruchirappalli": (10.7905, 78.7047),
    "thanjavur": (10.7870, 79.1378), "kodaikanal": (10.2381, 77.4892),
    "tirupati": (13.6288, 79.4192), "nellore": (14.4426, 79.9865),
    "vijayawada": (16.5062, 80.6480), "rajahmundry": (17.0005, 81.8040),
    "visakhapatnam": (17.6868, 83.2185), "hyderabad": (17.3850, 78.4867),
    # East & North East
    "raipur": (21.2514, 81.6296), "bhilai": (21.1938, 81.3509),
    "bilaspur": (22.0797, 82.1391), "rourkela": (22.2604, 84.8536),
    "sambalpur": (21.4669, 83.9812), "cuttack": (20.4625, 85.8830),
    "bhubaneswar": (20.2961, 85.8245), "puri": (19.8135, 85.8312),
    "berhampur": (19.3150, 84.7941), "sasaram": (24.9547, 84.0304),
    "gaya": (24.7914, 85.0002), "patna": (25.5941, 85.1376),
    "muzaffarpur": (26.1225, 85.3906), "darbhanga": (26.1547, 85.8918),
    "asansol": (23.6839, 86.9750), "dhanbad": (23.7957, 86.4304),
    "ranchi": (23.3441, 85.3096), "jamshedpur": (22.8046, 86.2029),
    "kharagpur": (22.3460, 87.2320), "kolkata": (22.5726, 88.3639),
    "siliguri": (26.7271, 88.3953), "jalpaiguri": (26.5448, 88.7195),
    "new jalpaiguri": (26.6890, 88.4310), "darjeeling": (27.0360, 88.2627),
    "gangtok": (27.3389, 88.6065), "guwahati": (26.1445, 91.7362),
    "shillong": (25.5788, 91.8933), "jorhat": (26.7509, 94.2037),
    "furkating": (26.6460, 93.8500), "silchar": (24.8333, 92.7789),
    "imphal": (24.8170, 93.9368), "aizawl": (23.7271, 92.7176),
    "tawang": (27.5861, 91.8594), "kaziranga": (26.5775, 93.1711),
}

# Nearest useful railway station for popular Indian tourist spots.
# ``None`` means the place has no train route (islands).
RAILHEADS: dict[str, str | None] = {
    # Uttarakhand
    "munsiyari": "Kathgodam", "pithoragarh": "Kathgodam", "nainital": "Kathgodam",
    "ranikhet": "Kathgodam", "almora": "Kathgodam", "kausani": "Kathgodam",
    "binsar": "Kathgodam", "mukteshwar": "Kathgodam", "chaukori": "Kathgodam",
    "jageshwar": "Kathgodam", "mussoorie": "Dehradun", "dehradun": "Dehradun",
    "rishikesh": "Rishikesh", "haridwar": "Haridwar", "auli": "Haridwar",
    "joshimath": "Haridwar", "chopta": "Haridwar", "tungnath": "Haridwar",
    "valley flowers": "Haridwar", "hemkund sahib": "Haridwar", "kanatal": "Dehradun",
    "dhanaulti": "Dehradun", "lansdowne": "Kotdwar", "pauri": "Kotdwar",
    # Himachal, Ladakh & J&K
    "manali": "Joginder Nagar", "kullu": "Joginder Nagar", "bhuntar": "Joginder Nagar",
    "kasol": "Joginder Nagar", "manikaran": "Joginder Nagar", "tosh": "Joginder Nagar",
    "spiti": "Joginder Nagar", "kaza": "Joginder Nagar", "bir": "Joginder Nagar",
    "bir billing": "Joginder Nagar", "shimla": "Shimla", "kufri": "Shimla",
    "chail": "Shimla", "kasauli": "Kalka", "kalpa": "Kalka", "sangla": "Kalka",
    "dharamshala": "Pathankot", "mcleodganj": "Pathankot", "kangra": "Pathankot",
    "palampur": "Pathankot", "dalhousie": "Pathankot", "khajjiar": "Pathankot",
    "leh": "Jammu Tawi", "ladakh": "Jammu Tawi", "nubra valley": "Jammu Tawi",
    "pangong": "Jammu Tawi", "srinagar": "Jammu Tawi", "gulmarg": "Jammu Tawi",
    "pahalgam": "Jammu Tawi", "sonmarg": "Jammu Tawi", "jammu": "Jammu Tawi",
    "katra": "Jammu Tawi", "vaishno devi": "Jammu Tawi", "patnitop": "Jammu Tawi",
    # Maharashtra & Goa
    "goa": "Thivim", "north goa": "Thivim", "south goa": "Madgaon",
    "lonavala": "Pune", "mahabaleshwar": "Pune", "panchgani": "Pune",
    "alibaug": "Panvel", "ajanta": "Aurangabad", "ellora": "Aurangabad",
    "shirdi": "Sainagar Shirdi",
    # Karnataka & Kerala
    "coorg": "Mysuru", "madikeri": "Mysuru", "chikmagalur": "Kadur",
    "hampi": "Hosapete", "badami": "Badami", "gokarna": "Gokarna Road",
    "munnar": "Aluva", "alleppey": "Alappuzha", "alappuzha": "Alappuzha",
    "kumarakom": "Kottayam", "thekkady": "Kottayam", "vagamon": "Kottayam",
    "athirappilly": "Thrissur", "wayanad": "Kozhikode",
    # Tamil Nadu
    "ooty": "Mettupalayam", "coonoor": "Mettupalayam", "valparai": "Coimbatore",
    "kodaikanal": "Kodai Road", "yercaud": "Salem",
    # East & North East
    "darjeeling": "New Jalpaiguri", "kalimpong": "New Jalpaiguri",
    "gangtok": "New Jalpaiguri", "pelling": "New Jalpaiguri",
    "lachung": "New Jalpaiguri", "shillong": "Guwahati", "cherrapunji": "Guwahati",
    "dawki": "Guwahati", "tawang": "Guwahati", "aizawl": "Silchar",
    "kaziranga": "Furkating", "majuli": "Jorhat",
    # Gujarat, Odisha & islands
    "gir": "Veraval", "somnath": "Veraval", "rann kutch": "Bhuj",
    "statue unity": "Vadodara", "puri": "Puri", "konark": "Puri",
    "andaman": None, "port blair": None, "havelock": None, "neil island": None,
    "lakshadweep": None, "agatti": None,
}

# Hill towns and hill stations: road legs touching these places use hill rates.
HILL_PLACES: frozenset[str] = frozenset({
    # Uttarakhand
    "munsiyari", "munsyari", "pithoragarh", "nainital", "ranikhet", "almora",
    "kausani", "binsar", "mukteshwar", "chaukori", "jageshwar", "mussoorie",
    "auli", "joshimath", "chopta", "tungnath", "valley flowers", "hemkund sahib",
    "kanatal", "dhanaulti", "lansdowne", "pauri",
    # Himachal, Ladakh & J&K
    "manali", "kullu", "bhuntar", "kasol", "manikaran", "tosh", "spiti",
    "kaza", "bir", "bir billing", "shimla", "kufri", "chail", "kasauli",
    "kalpa", "sangla", "solan", "dharamshala", "mcleodganj", "kangra",
    "palampur", "dalhousie", "khajjiar", "leh", "ladakh", "nubra valley",
    "pangong", "srinagar", "gulmarg", "pahalgam", "sonmarg", "katra",
    "vaishno devi", "patnitop",
    # Rajasthan, MP, Maharashtra & South India
    "mount abu", "pachmarhi", "lonavala", "mahabaleshwar", "panchgani",
    "coorg", "madikeri", "chikmagalur", "munnar", "thekkady", "vagamon",
    "wayanad", "ooty", "coonoor", "valparai", "kodaikanal", "yercaud", "araku",
    # East & North East
    "darjeeling", "kalimpong", "gangtok", "pelling", "lachung", "shillong",
    "cherrapunji", "dawki", "tawang", "aizawl",
})

# Estimate rates (INR per km, round trip unless noted) and speeds.
# Published 2025-26 fares used for the averages:
#   Plains bus: ~1.3-1.9/km one way (UPSRTC ordinary 1.30, MSRTC ordinary
#     ~1.90; private AC 2.0-2.9) -> ~1.70/km one way, 3.40 round trip.
#   Hill bus: ~2.5-3.2/km one way (HP hill ordinary max 2.50, deluxe 3.10,
#     May 2025) -> ~2.70/km one way, 5.40 round trip.
#   Shared jeep/bus: plains ~2/km one way; hills ~4.5/km one way
#     (NJP-Darjeeling Rs 450 for 72 km, Dehradun-Mussoorie Rs 100-250).
#   Private sedan cab, whole vehicle: plains ~10-15/km one way (~12.5/km both
#     ways -> 25/km of one-way distance); hills 14-18/km one way (Uttarakhand
#     14-16, Himachal 15-18 -> ~17/km both ways -> 34/km of one-way distance).
#     Hill taxis often add a 250 km/day minimum, driver allowance and permits;
#     those extras are not in the estimate.
_INR_PER_USD = 85.0
CURRENCY_PER_USD = {
    "USD": 1.0, "INR": 85.0, "EUR": 0.92, "GBP": 0.79,
    "AED": 3.67, "JPY": 150.0, "SGD": 1.34,
}
TRAIN_PER_KM_ROUND = 1.10      # sleeper class, both ways
BUS_PER_KM_ROUND_PLAINS = 3.4
BUS_PER_KM_ROUND_HILLS = 5.4
SHARED_TRANSFER_PER_KM_ROUND_PLAINS = 4.0
SHARED_TRANSFER_PER_KM_ROUND_HILLS = 9.0
CAB_PER_KM_ROUND_PLAINS = 25.0   # private cab, whole vehicle
CAB_PER_KM_ROUND_HILLS = 34.0
TRAIN_SPEED_KMH = 55.0
ROAD_TRAFFIC_FACTOR = 1.12     # breaks, traffic, hill slowdown

_MODE_ICONS = {"flight": "✈️", "train": "🚆", "bus": "🚌", "cab": "🚗", "transfer": "🚕"}

_GEO_CACHE: dict[str, tuple[float, float] | None] = {}
_ROAD_CACHE: dict[tuple, dict | None] = {}


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def _rate(currency: str) -> float:
    """Multiplier that turns an INR amount into ``currency``."""
    return CURRENCY_PER_USD.get((currency or "INR").upper(), _INR_PER_USD) / _INR_PER_USD


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def format_duration(minutes: float) -> str:
    total = int(round(max(minutes or 0, 0)))
    days, rest = divmod(total, 24 * 60)
    hours, mins = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if mins and not days:
        parts.append(f"{mins:02d}m" if hours else f"{mins}m")
    return " ".join(parts) or "0m"


def parse_duration(text: str | None) -> int:
    """'9h 30m' / '45m' -> minutes (0 when unknown)."""
    if not text:
        return 0
    hours = re.search(r"(\d+)\s*h", text)
    mins = re.search(r"(\d+)\s*m", text)
    return (int(hours.group(1)) * 60 if hours else 0) + (int(mins.group(1)) if mins else 0)


def _clean_place(name: str) -> str:
    return re.sub(r"[^a-z0-9\s]", " ", (name or "").lower()).strip()


def _place_key(name: str | None) -> str:
    """Town name without labels: 'Kullu (KUU)' -> 'kullu', railhead suffix removed."""
    text = re.sub(r"\([^)]*\)", " ", str(name or ""))
    key = _clean_place(text)
    for suffix in (" railway station", " airport", " junction"):
        if key.endswith(suffix):
            key = key[: -len(suffix)].strip()
    return key


def _is_hill_place(name: str | None) -> bool:
    """True for hill towns and hill stations (hill bus/taxi rates apply)."""
    return _place_key(name) in HILL_PLACES


def _road_rates(origin: str | None, dest: str | None) -> dict:
    """Per-km estimate rates for a road leg; hills when either end is a hill place."""
    if _is_hill_place(origin) or _is_hill_place(dest):
        return {
            "region": "hills", "bus": BUS_PER_KM_ROUND_HILLS,
            "transfer": SHARED_TRANSFER_PER_KM_ROUND_HILLS,
            "cab": CAB_PER_KM_ROUND_HILLS,
        }
    return {
        "region": "plains", "bus": BUS_PER_KM_ROUND_PLAINS,
        "transfer": SHARED_TRANSFER_PER_KM_ROUND_PLAINS,
        "cab": CAB_PER_KM_ROUND_PLAINS,
    }


def _http_get_json(url: str) -> object:
    request = urllib.request.Request(url, headers={
        "User-Agent": _USER_AGENT,
        "Accept": "application/json",
    })
    context = serpapi._ssl_context()  # certifi CA bundle
    if context is not None:
        with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT, context=context) as response:
            return json.loads(response.read().decode())
    with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT) as response:
        return json.loads(response.read().decode())


@lru_cache(maxsize=1)
def _airport_towns() -> dict[str, tuple[float, float]]:
    """Indian airport cities as approximate town coordinates."""
    towns: dict[str, tuple[float, float]] = {}
    for iata, info in airports._airports().items():
        if str(info.get("country", "")).upper() != "IN":
            continue
        city = str(info.get("city") or "").strip()
        lat, lon = info.get("lat"), info.get("lon")
        if not city or lat is None or lon is None:
            continue
        key = _clean_place(city)
        key = key.replace("new delhi", "delhi")
        if key and key not in towns:
            towns[key] = (float(lat), float(lon))
    return towns


@lru_cache(maxsize=1)
def _all_towns() -> dict[str, tuple[float, float]]:
    merged = dict(_airport_towns())
    for name, coords in TOWNS.items():
        merged[_clean_place(name)] = coords
    return merged


def _town_coords(name: str) -> tuple[float, float] | None:
    key = _clean_place(name)
    if not key:
        return None
    towns = _all_towns()
    if key in towns:
        return towns[key]
    if key.startswith("new "):
        return towns.get(key[4:])
    return None


def _airport_coords(iata: str) -> tuple[float, float] | None:
    info = airports.airport_info(iata)
    if not info or info.get("lat") is None or info.get("lon") is None:
        return None
    return float(info["lat"]), float(info["lon"])


def _geocode(place: str, online: bool) -> tuple[float, float] | None:
    """Coordinates for a place: local table first, then OSM Nominatim."""
    coords = _town_coords(place)
    if coords:
        return coords
    if not online or not place:
        return None
    key = _clean_place(place)
    if key in _GEO_CACHE:
        return _GEO_CACHE[key]
    result: tuple[float, float] | None = None
    try:
        query = urllib.parse.urlencode({
            "q": f"{place}, India", "format": "jsonv2", "limit": 3,
            "countrycodes": "in", "accept-language": "en",
        })
        payload = _http_get_json(f"{_NOMINATIM_URL}?{query}")
        if isinstance(payload, list) and payload:
            # Prefer a town/village/city result over roads or trails.
            payload.sort(key=lambda item: 0 if item.get("category") == "place" else 1)
            for item in payload:
                try:
                    result = (float(item["lat"]), float(item["lon"]))
                    break
                except (KeyError, TypeError, ValueError):
                    continue
    except Exception as exc:  # noqa: BLE001 - offline fallback
        logger.warning("geocode failed for %s: %s", place, exc)
    _GEO_CACHE[key] = result
    return result


# --------------------------------------------------------------------------- #
# Road routes (OSRM) and towns along the way
# --------------------------------------------------------------------------- #

def _point_segment_km(lat: float, lon: float, a: tuple[float, float], b: tuple[float, float]):
    """Distance (km) from a point to segment a-b (lat, lon) and progress 0..1."""
    lat0 = math.radians(lat)
    kx = math.cos(lat0) * 111.32
    ky = 110.57
    ax, ay = (a[1] - lon) * kx, (a[0] - lat) * ky
    bx, by = (b[1] - lon) * kx, (b[0] - lat) * ky
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / length2))
    px, py = ax + t * dx, ay + t * dy
    return math.hypot(px, py), t


def _towns_along(points: list[tuple[float, float]], origin: str, dest: str,
                 tolerance_km: float = 22.0, limit: int = 6) -> list[str]:
    """Town names close to a route polyline, in travel order."""
    if len(points) < 2:
        return []
    skip = {_clean_place(origin), _clean_place(dest)}
    origin_key = _clean_place(origin)
    dest_key = _clean_place(dest)
    skip.add(origin_key.replace("new ", ""))
    skip.add(dest_key.replace("new ", ""))
    found: list[tuple[float, str]] = []
    for name, (lat, lon) in _all_towns().items():
        if name in skip or len(name) < 4:
            continue
        best: tuple[float, float] | None = None
        for index in range(len(points) - 1):
            dist, t = _point_segment_km(lat, lon, points[index], points[index + 1])
            if dist > tolerance_km:
                continue
            progress = (index + t) / (len(points) - 1)
            if best is None or progress < best[0]:
                best = (progress, dist)
        if best is not None and 0.07 <= best[0] <= 0.93:
            label = " ".join(word.capitalize() for word in name.split())
            found.append((best[0], label))
    found.sort()
    names: list[str] = []
    for _progress, label in found:
        if label not in names:
            names.append(label)
        if len(names) >= limit:
            break
    return names


def _simplify_points(points, limit: int = 120) -> list[list[float]]:
    """Normalize map points to ``[lat, lon]`` and cap the count for the UI."""
    cleaned = [
        [round(float(point[0]), 5), round(float(point[1]), 5)]
        for point in points or []
        if len(point) >= 2
    ]
    if len(cleaned) <= limit:
        return cleaned
    step = (len(cleaned) - 1) / (limit - 1)
    picked = [cleaned[round(index * step)] for index in range(limit)]
    picked[-1] = cleaned[-1]
    return picked


def _map_marker(name: str, coords: tuple[float, float] | None, kind: str) -> dict | None:
    if not coords:
        return None
    return {
        "name": name,
        "lat": round(float(coords[0]), 5),
        "lon": round(float(coords[1]), 5),
        "kind": kind,
    }


def _via_markers(via: list[str] | None, skip: set[str] | None = None) -> list[dict]:
    markers: list[dict] = []
    seen = {name.lower() for name in (skip or set())}
    for name in via or []:
        key = name.lower()
        if key in seen:
            continue
        marker = _map_marker(name, _town_coords(name), "town")
        if marker:
            markers.append(marker)
            seen.add(key)
    return markers


def _map_payload(points, markers: list[dict | None]) -> dict | None:
    """Leaflet-ready route data for one transport option (no API key needed)."""
    clean_points = _simplify_points(points or [])
    clean_markers = [marker for marker in markers if marker]
    if not clean_points and not clean_markers:
        return None
    return {"points": clean_points, "markers": clean_markers}


def _haversine_route(a: tuple[float, float], b: tuple[float, float],
                     origin: str, dest: str) -> dict:
    distance = max(_haversine_km(a[0], a[1], b[0], b[1]) * 1.25, 5.0)
    # Sample the straight line so offline mode still lists towns on the way.
    steps = max(int(distance / 15), 12)
    points = [
        (a[0] + (b[0] - a[0]) * i / steps, a[1] + (b[1] - a[1]) * i / steps)
        for i in range(steps + 1)
    ]
    return {
        "distance_km": round(distance),
        "duration_minutes": round(distance / 45.0 * 60.0),
        "via": _towns_along(points, origin, dest, tolerance_km=28.0),
        "points": _simplify_points(points),
        "source": "estimate",
    }


def _road_route(a: tuple[float, float], b: tuple[float, float],
                origin: str, dest: str, online: bool) -> dict:
    key = (round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), online)
    if key in _ROAD_CACHE and _ROAD_CACHE[key] is not None:
        return dict(_ROAD_CACHE[key])
    route: dict | None = None
    if online:
        try:
            url = (
                f"{_OSRM_URL}{a[1]:.5f},{a[0]:.5f};{b[1]:.5f},{b[0]:.5f}"
                "?overview=simplified&geometries=geojson&steps=false&alternatives=false"
            )
            payload = _http_get_json(url)
            raw = (payload or {}).get("routes") or []
            if raw:
                data = raw[0]
                coords = (data.get("geometry") or {}).get("coordinates") or []
                points = [(float(p[1]), float(p[0])) for p in coords if len(p) >= 2]
                route = {
                    "distance_km": round(float(data["distance"]) / 1000.0),
                    "duration_minutes": round(float(data["duration"]) / 60.0 * ROAD_TRAFFIC_FACTOR),
                    "via": _towns_along(points, origin, dest),
                    "points": _simplify_points(points),
                    "source": "osrm",
                }
        except Exception as exc:  # noqa: BLE001 - offline fallback
            logger.warning("OSRM route failed (%s -> %s): %s", origin, dest, exc)
    if route is None:
        route = _haversine_route(a, b, origin, dest)
    _ROAD_CACHE[key] = route
    return dict(route)


def _road_chain(names_coords: list[tuple[str, tuple[float, float]]], online: bool) -> dict:
    """Combine road legs through stopovers into one distance/time/route."""
    if len(names_coords) < 2:
        return {
            "distance_km": 0, "duration_minutes": 0, "via": [],
            "points": [], "source": "estimate",
        }
    distance = minutes = 0
    via: list[str] = []
    points: list[tuple[float, float]] = []
    source = "estimate"
    for (name_a, a), (name_b, b) in zip(names_coords, names_coords[1:]):
        road = _road_route(a, b, name_a, name_b, online)
        distance += int(road.get("distance_km") or 0)
        minutes += int(road.get("duration_minutes") or 0)
        for town in road.get("via") or []:
            if town not in via:
                via.append(town)
        for point in road.get("points") or []:
            coords = (float(point[0]), float(point[1]))
            if not points or coords != points[-1]:
                points.append(coords)
        if road.get("source") == "osrm":
            source = "osrm"
    return {
        "distance_km": round(distance),
        "duration_minutes": round(minutes),
        "via": via,
        "points": points,
        "source": source,
    }


# --------------------------------------------------------------------------- #
# Option builders
# --------------------------------------------------------------------------- #

def _leg(mode: str, origin: str, dest: str, *, duration_minutes: int,
         distance_km: int | None, cost: float, cost_basis: str,
         via: list[str] | None = None, detail: str = "") -> dict:
    icon = _MODE_ICONS.get(mode, "•")
    return {
        "mode": mode,
        "icon": icon,
        "from": origin,
        "to": dest,
        "via": via or [],
        "distance_km": distance_km,
        "duration_minutes": int(duration_minutes),
        "duration": format_duration(duration_minutes),
        "cost": round(cost),
        "cost_basis": cost_basis,
        "detail": detail,
    }


def _estimated_flight(trip: TripRequest) -> dict:
    a = _airport_coords(trip.origin_iata)
    b = _airport_coords(trip.destination_iata)
    if a and b:
        distance = max(_haversine_km(a[0], a[1], b[0], b[1]), 150.0)
    else:
        distance = 800.0
    base_usd = max(70.0, 70.0 + distance * 0.11)
    minutes = max(90, round((distance / 800.0 + 0.7) * 60))
    return {
        "price": round(base_usd * _INR_PER_USD * _rate(trip.currency)),
        "minutes": minutes,
        "distance_km": round(distance),
    }


def _route_leg(a: tuple[float, float], b: tuple[float, float], origin: str, dest: str,
               *, mode: str, online: bool, per_km_round: float, rate: float,
               duration_factor: float = 1.0, detail: str = "") -> tuple[dict, dict]:
    road = _road_route(a, b, origin, dest, online)
    minutes = road["duration_minutes"] * duration_factor
    cost = road["distance_km"] * per_km_round * rate
    leg = _leg(
        mode, origin, dest, duration_minutes=round(minutes),
        distance_km=road["distance_km"], cost=cost,
        cost_basis="round trip per person", via=road["via"], detail=detail,
    )
    return leg, road


def _route_leg_chain(pairs: list[tuple[str, tuple[float, float]]],
                     stopovers: list[str] | None, *, from_label: str, to_label: str,
                     mode: str, online: bool, per_km_round: float, rate: float,
                     duration_factor: float = 1.0, detail: str = "") -> tuple[dict, dict]:
    if len(pairs) == 2:
        road = _road_route(pairs[0][1], pairs[1][1], pairs[0][0], pairs[1][0], online)
    else:
        road = _road_chain(pairs, online)
    minutes = road["duration_minutes"] * duration_factor
    cost = road["distance_km"] * per_km_round * rate
    via: list[str] = []
    for name in [*(stopovers or []), *(road.get("via") or [])]:
        if name not in via:
            via.append(name)
    leg = _leg(
        mode, from_label, to_label, duration_minutes=round(minutes),
        distance_km=road["distance_km"], cost=cost,
        cost_basis="round trip per person", via=via, detail=detail,
    )
    return leg, road


def _maps_url(trip: TripRequest, travelmode: str) -> str:
    params = urllib.parse.urlencode({
        "api": 1,
        "origin": f"{trip.origin_city}, India" if trip.destination_country == "India" else trip.origin_city,
        "destination": f"{trip.destination_city}, India" if trip.destination_country == "India" else trip.destination_city,
        "travelmode": travelmode,
    })
    return f"https://www.google.com/maps/dir/?{params}"


def _overland_allowed(trip: TripRequest) -> bool:
    """Train/bus/cab options only make sense inside India."""
    origin = airports.airport_info(trip.origin_iata) or {}
    dest = airports.airport_info(trip.destination_iata) or {}
    return (
        str(dest.get("country", "")).upper() == "IN"
        and str(origin.get("country", "")).upper() == "IN"
    )


def _build_option(mode_id: str, label: str, summary: str, legs: list[dict],
                  *, per_person: bool, cost_basis: str, maps_url: str,
                  note: str, source: str, icon: str,
                  map_data: dict | None = None) -> dict:
    total_minutes = sum(int(leg["duration_minutes"]) for leg in legs)
    return {
        "id": mode_id,
        "mode": mode_id,
        "label": label,
        "summary": summary,
        "icon": icon,
        "legs": legs,
        "total_duration_minutes": total_minutes,
        "total_duration": format_duration(total_minutes),
        "total_cost": round(sum(float(leg["cost"]) for leg in legs)),
        "cost_basis": cost_basis,
        "per_person": per_person,
        "cheapest": False,
        "fastest": False,
        "maps_url": maps_url,
        "note": note,
        "source": source,
        "map": map_data,
    }


def _build_transport_options(trip: TripRequest, online: bool) -> list[dict]:
    currency = trip.currency
    rate = _rate(currency)
    origin_name = trip.origin_city
    dest_name = trip.destination_city
    origin_coords = _airport_coords(trip.origin_iata) or _geocode(origin_name, online)
    dest_coords = _geocode(dest_name, online) or _airport_coords(trip.destination_iata)
    dest_airport_coords = _airport_coords(trip.destination_iata)
    airport_label = airports.airport_label(trip.destination_iata)
    indian_trip = _overland_allowed(trip)
    has_road_data = bool(origin_coords and dest_coords)

    stopover_places: list[str] = []
    stopover_pairs: list[tuple[str, tuple[float, float]]] = []
    for name in trip.stopovers or []:
        coords = _geocode(name, online)
        if coords:
            stopover_places.append(name)
            stopover_pairs.append((name, coords))
    stopover_note = ", ".join(stopover_places)
    road_chain_pairs: list[tuple[str, tuple[float, float]]] = []
    if has_road_data:
        road_chain_pairs = (
            [(origin_name, origin_coords)] + stopover_pairs + [(dest_name, dest_coords)]
        )

    options: list[dict] = []

    # Work out the railhead first so every road lookup can run in parallel.
    spot_key = _clean_place(dest_name)
    railhead: str | None = None
    railhead_coords: tuple[float, float] | None = None
    if indian_trip and has_road_data:
        railhead = RAILHEADS.get(spot_key)
        if railhead is None and spot_key not in RAILHEADS:
            railhead = dest_name  # unknown spot: assume the town has a station
        if railhead:
            railhead_coords = _geocode(railhead, online)
            if not railhead_coords:
                railhead = None

    transfer_pairs: list[tuple[str, tuple[float, float]]] = []
    if (indian_trip and dest_airport_coords and has_road_data
            and airport_label.lower() != dest_name.lower()):
        transfer_pairs = (
            [(airport_label, dest_airport_coords)] + stopover_pairs + [(dest_name, dest_coords)]
        )
    train_transfer_pairs: list[tuple[str, tuple[float, float]]] = []
    if (indian_trip and railhead and railhead_coords and has_road_data
            and _clean_place(railhead) != _clean_place(dest_name)
            and _clean_place(railhead) != _clean_place(origin_name)):
        train_transfer_pairs = (
            [(railhead, railhead_coords)] + stopover_pairs + [(dest_name, dest_coords)]
        )

    def _segments(pairs):
        return [(a, b, name_a, name_b) for (name_a, a), (name_b, b) in zip(pairs, pairs[1:])]

    prefetch: list[tuple] = []
    seen_segments: set[tuple] = set()
    candidate_segments = (
        _segments(road_chain_pairs) + _segments(transfer_pairs) + _segments(train_transfer_pairs)
    )
    if (indian_trip and railhead and railhead_coords and origin_coords
            and _clean_place(railhead) != _clean_place(origin_name)):
        candidate_segments.append((origin_coords, railhead_coords, origin_name, railhead))
    for a, b, name_a, name_b in candidate_segments:
        key = (round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3), online)
        if key in seen_segments:
            continue
        seen_segments.add(key)
        prefetch.append((a, b, name_a, name_b))

    # Live train/bus lookups run alongside the road prefetch (only with keys).
    live_jobs: dict[str, object] = {}
    if online and indian_trip:
        if railhead and live_transport.railcore_configured():
            live_jobs["train"] = lambda: live_transport.train_lookup(
                origin_name, railhead, trip.start_date
            )
        if config.live_bus_scraper() and live_transport.upscrape_configured():
            live_jobs["bus"] = lambda: live_transport.bus_lookup(
                origin_name, dest_name, trip.start_date
            )
    live: dict = {}
    if prefetch or live_jobs:
        with ThreadPoolExecutor(max_workers=min(8, len(prefetch) + len(live_jobs))) as pool:
            road_futures = [pool.submit(_road_route, *args, online) for args in prefetch]
            live_futures = {key: pool.submit(job) for key, job in live_jobs.items()}
            for future in road_futures:
                try:
                    future.result()
                except Exception:  # noqa: BLE001 - keep the estimate route
                    logger.exception("road route prefetch failed")
            for key, future in live_futures.items():
                try:
                    live[key] = future.result()
                except Exception:  # noqa: BLE001 - keep the estimate option
                    logger.exception("%s live lookup failed", key)

    # ---- Flight + road transfer from the nearest airport ------------------ #
    flight_est = _estimated_flight(trip)
    flight_leg = _leg(
        "flight", f"{origin_name} ({trip.origin_iata})",
        f"{airport_label} ({trip.destination_iata})",
        duration_minutes=flight_est["minutes"], distance_km=flight_est["distance_km"],
        cost=flight_est["price"], cost_basis="round trip per person",
        detail="Fare estimate; live fare is used when available.",
    )
    flight_leg["flight_estimate"] = True
    origin_airport_coords = _airport_coords(trip.origin_iata)
    transfer_legs: list[dict] = []
    transfer_road: dict | None = None
    if transfer_pairs:
        transfer_from = f"{airport_label} ({trip.destination_iata})"
        transfer_rates = _road_rates(transfer_from, dest_name)
        leg, transfer_road = _route_leg_chain(
            transfer_pairs, stopover_places, from_label=transfer_from, to_label=dest_name,
            mode="transfer", online=online, per_km_round=transfer_rates["transfer"],
            rate=rate, duration_factor=1.15,
            detail=("Shared taxi or local bus on the hill road (hill shared-jeep estimate)."
                    if transfer_rates["region"] == "hills"
                    else "Shared taxi or local bus (plain-area shared-transfer estimate)."),
        )
        leg["cost_basis"] = "round trip, shared taxi/bus"
        leg["mode"] = "bus"
        leg["icon"] = _MODE_ICONS["bus"]
        transfer_legs = [leg]
    flight_note = (
        "Flight fare is round trip for 1 adult. Road transfer is a shared-taxi/bus estimate; "
        "a private taxi costs more. Verify fares before booking."
    )
    flight_map_points: list[tuple[float, float]] = []
    if origin_airport_coords and dest_airport_coords:
        flight_map_points = [origin_airport_coords, dest_airport_coords]
    if transfer_road:
        flight_map_points.extend(
            (float(point[0]), float(point[1])) for point in transfer_road.get("points") or []
        )
    flight_map = _map_payload(flight_map_points, [
        _map_marker(f"{origin_name} ({trip.origin_iata})", origin_airport_coords, "origin"),
        _map_marker(f"{airport_label} ({trip.destination_iata})", dest_airport_coords, "airport"),
        *[_map_marker(name, coords, "stop") for name, coords in stopover_pairs],
        _map_marker(dest_name, dest_coords, "destination"),
    ])
    options.append(_build_option(
        "flight", "Flight + road transfer",
        f"Fly {origin_name} → {airport_label}" + (
            f", then road transfer{' via ' + stopover_note if stopover_note else ''} to {dest_name}"
            if transfer_legs else ""
        ),
        [flight_leg, *transfer_legs], per_person=True,
        cost_basis="round trip per person",
        maps_url=_maps_url(trip, "driving"), note=flight_note,
        source="estimate", icon=_MODE_ICONS["flight"], map_data=flight_map,
    ))

    if not indian_trip:
        return options

    # ---- Train to nearest railhead + road transfer ------------------------ #
    if has_road_data:
        if railhead and railhead_coords:
            if _clean_place(railhead) == _clean_place(origin_name):
                railhead_road = {
                    "distance_km": 0, "duration_minutes": 0, "via": [],
                    "points": [], "source": "estimate",
                }
            else:
                _tmp, railhead_road = _route_leg(
                    origin_coords, railhead_coords, origin_name, railhead,
                    mode="train", online=online, per_km_round=0.0, rate=rate,
                )
            train_km = max(railhead_road["distance_km"], 1)
            train_minutes = round(train_km / TRAIN_SPEED_KMH * 60 + 30)
            train_leg = _leg(
                "train", f"{origin_name} railway station", f"{railhead} railway station",
                duration_minutes=train_minutes, distance_km=train_km,
                cost=train_km * TRAIN_PER_KM_ROUND * rate,
                cost_basis="round trip per person",
                via=railhead_road.get("via") or [],
                detail="Sleeper class; AC 3-tier costs about 2.5x.",
            )
            legs = [train_leg]
            train_transfer_road: dict | None = None
            if train_transfer_pairs:
                transfer_rates = _road_rates(railhead, dest_name)
                leg, train_transfer_road = _route_leg_chain(
                    train_transfer_pairs, stopover_places, from_label=railhead, to_label=dest_name,
                    mode="bus", online=online,
                    per_km_round=transfer_rates["transfer"], rate=rate,
                    duration_factor=1.15,
                    detail=("Shared taxi or local bus from the railhead on the hill road "
                            "(hill shared-jeep estimate)."
                            if transfer_rates["region"] == "hills"
                            else "Shared taxi or local bus from the railhead "
                                 "(plain-area shared-transfer estimate)."),
                )
                leg["cost_basis"] = "round trip, shared taxi/bus"
                legs.append(leg)
            train_map_points = [
                (float(point[0]), float(point[1])) for point in railhead_road.get("points") or []
            ]
            if train_transfer_road:
                train_map_points.extend(
                    (float(point[0]), float(point[1]))
                    for point in train_transfer_road.get("points") or []
                )
            train_map = _map_payload(train_map_points, [
                _map_marker(origin_name, origin_coords, "origin"),
                _map_marker(f"{railhead} railway station", railhead_coords, "railhead"),
                *[_map_marker(name, coords, "stop") for name, coords in stopover_pairs],
                _map_marker(dest_name, dest_coords, "destination"),
                *_via_markers(
                    railhead_road.get("via"),
                    {origin_name, dest_name, railhead, *stopover_places},
                ),
                *_via_markers(
                    (train_transfer_road or {}).get("via"),
                    {origin_name, dest_name, railhead, *stopover_places},
                ),
            ])
            options.append(_build_option(
                "train", "Train + road transfer",
                f"Train {origin_name} → {railhead}" + (
                    f", then road transfer{' via ' + stopover_note if stopover_note else ''} to {dest_name}"
                    if _clean_place(railhead) != _clean_place(dest_name) else ""
                ),
                legs, per_person=True, cost_basis="round trip per person",
                maps_url=_maps_url(trip, "transit"),
                note=(
                    "Nearest useful railhead is used. Rail distance and train time are estimates; "
                    "check IRCTC for exact trains and fares."
                ),
                source="estimate", icon=_MODE_ICONS["train"], map_data=train_map,
            ))

        # ---- Bus (direct road route) ------------------------------------- #
        bus_rates = _road_rates(origin_name, dest_name)
        is_hill = bus_rates["region"] == "hills"
        bus_leg, bus_road = _route_leg_chain(
            road_chain_pairs, stopover_places, from_label=origin_name, to_label=dest_name,
            mode="bus", online=online, per_km_round=bus_rates["bus"], rate=rate,
            duration_factor=1.20,
            detail=(
                "Hill bus estimate (about ₹2.70/km one way; HRTC/state hill ordinary to "
                "deluxe range); buses are slower on hairpin roads."
                if is_hill else
                "Plain-area bus estimate (about ₹1.70/km one way; state ordinary to private "
                "AC range); overnight services on long routes."
            ),
        )
        bus_map = _map_payload(bus_road.get("points"), [
            _map_marker(origin_name, origin_coords, "origin"),
            *[_map_marker(name, coords, "stop") for name, coords in stopover_pairs],
            _map_marker(dest_name, dest_coords, "destination"),
            *_via_markers(bus_road.get("via"), {origin_name, dest_name, *stopover_places}),
        ])
        options.append(_build_option(
            "bus", "Bus (road)",
            f"Bus {origin_name} → {dest_name}" + (
                f" via {stopover_note}" if stopover_note else ""
            ),
            [bus_leg], per_person=True, cost_basis="round trip per person",
            maps_url=_maps_url(trip, "driving"),
            note=(
                "Road distance and drive time come from OSM routing; bus times can be longer "
                "with stops. "
                + ("Hill-area bus estimate used when no live bus is found." if is_hill
                   else "Plain-area bus estimate used when no live bus is found.")
            ),
            source="estimate", icon=_MODE_ICONS["bus"], map_data=bus_map,
        ))

        # ---- Private cab (whole vehicle) --------------------------------- #
        cab_leg, cab_road = _route_leg_chain(
            road_chain_pairs, stopover_places, from_label=origin_name, to_label=dest_name,
            mode="cab", online=online, per_km_round=bus_rates["cab"], rate=rate,
            duration_factor=1.05,
            detail=(
                "Hill private taxi, whole cab: estimate at about ₹17/km for the round-trip "
                "distance; hill taxis may add a 250 km/day minimum, driver allowance and "
                "permits."
                if is_hill else
                "Plain-area private taxi, whole cab: estimate at about ₹12.50/km for the "
                "round-trip distance; tolls and driver night allowance are extra."
            ),
        )
        cab_leg["cost_basis"] = "whole cab, round trip (up to 4 people)"
        cab_map = _map_payload(cab_road.get("points"), [
            _map_marker(origin_name, origin_coords, "origin"),
            *[_map_marker(name, coords, "stop") for name, coords in stopover_pairs],
            _map_marker(dest_name, dest_coords, "destination"),
            *_via_markers(cab_road.get("via"), {origin_name, dest_name, *stopover_places}),
        ])
        options.append(_build_option(
            "cab", "Private cab / taxi",
            f"Taxi {origin_name} → {dest_name}" + (
                f" via {stopover_note}" if stopover_note else ""
            ) + " (door to door)",
            [cab_leg], per_person=False, cost_basis="whole cab, round trip (up to 4 people)",
            maps_url=_maps_url(trip, "driving"),
            note=(
                "Price is for the whole cab (up to 4 people), not per person. "
                + ("Hill-area taxi estimate used when no live taxi fare is available." if is_hill
                   else "Plain-area taxi estimate used when no live taxi fare is available.")
            ),
            source="estimate", icon=_MODE_ICONS["cab"], map_data=cab_map,
        ))

    if indian_trip:
        _apply_live_to_options(options, live, rate)
    return options


def _refresh_totals(option: dict) -> None:
    legs = option.get("legs") or []
    option["total_cost"] = round(sum(float(leg.get("cost") or 0) for leg in legs))
    total = sum(int(leg.get("duration_minutes") or 0) for leg in legs)
    option["total_duration_minutes"] = total
    option["total_duration"] = format_duration(total)


def _apply_live_train(option: dict, live: dict, rate: float) -> dict:
    """Put a live RailCore fare + seat availability on the train option."""
    from planning.budget import format_money

    option = dict(option)
    option["legs"] = [dict(leg) for leg in option.get("legs") or []]
    availability = live.get("availability") or {}
    avail_text = str(availability.get("availability_text") or "").strip()
    one_way = int(live.get("fare") or 0)
    for leg in option["legs"]:
        if leg.get("mode") != "train":
            continue
        if one_way > 0:
            leg["cost"] = round(one_way * 2 * rate)
            leg["cost_basis"] = "round trip per person (2 × outbound one-way; return estimated)"
        leg["live"] = True
        leg["return_estimated"] = True
        leg["train_number"] = live.get("train_number")
        leg["class_code"] = live.get("class_code")
        if avail_text:
            leg["availability"] = avail_text
        bits = [f"Train {live.get('train_number')} ({live.get('class_name')})"]
        if one_way > 0:
            bits.append(f"live fare {format_money(one_way, 'INR')} one way")
        if avail_text:
            confirmation = availability.get("confirmation") or ""
            text = f"seat availability: {avail_text}"
            if confirmation:
                text += f" ({confirmation})"
            bits.append(text)
        bits.append(f"{live.get('journey_date')} · general quota")
        leg["detail"] = " · ".join(bits)
    _refresh_totals(option)
    option["source"] = "live train + OSM roads"
    if avail_text:
        option["note"] = (
            "Live fare and seat availability from RailCore are for the outbound journey date only. "
            "The return leg is estimated from the outbound fare (2 × one-way) and is not checked. "
            "Verify on IRCTC before booking."
        )
    else:
        option["note"] = (
            "Live fare from RailCore is for the outbound journey date; seat availability needs "
            "the RailCore Starter plan. The return leg is estimated from the outbound fare "
            "(2 × one-way) and is not checked. Verify on IRCTC before booking."
        )
    return option


def _apply_live_bus(option: dict, live: dict, rate: float) -> dict:
    """Put a live UpScrape/MakeMyTrip bus fare + seats left on the bus option."""
    option = dict(option)
    option["legs"] = [dict(leg) for leg in option.get("legs") or []]
    price = int(live.get("price") or 0)
    seats = live.get("seats_left")
    for leg in option["legs"]:
        if leg.get("mode") != "bus":
            continue
        if price > 0:
            leg["cost"] = round(price * 2 * rate)
            leg["cost_basis"] = "round trip per person (2 × outbound one-way; return estimated)"
        leg["live"] = True
        leg["return_estimated"] = True
        minutes = int(live.get("duration_minutes") or 0)
        if minutes > 0:
            leg["duration_minutes"] = minutes
            leg["duration"] = format_duration(minutes)
        if seats is not None:
            leg["availability"] = (
                f"{seats} seat{'s' if int(seats) != 1 else ''} left"
                if int(seats) > 0 else "sold out"
            )
        bits = [str(live.get("operator") or "Bus"), str(live.get("vehicle_type") or "")]
        if live.get("departure") or live.get("arrival"):
            bits.append(f"{live.get('departure') or '?'} → {live.get('arrival') or '?'}")
        if leg.get("availability"):
            bits.append(str(leg["availability"]))
        leg["detail"] = " · ".join(bit for bit in bits if bit)
    _refresh_totals(option)
    option["source"] = "live bus + OSM roads"
    option["note"] = (
        f"Cheapest of {live.get('trips_found', 1)} MakeMyTrip buses found for the outbound date "
        "(via UpScrape). Live one-way fare per seat; the return leg is estimated from the "
        "outbound fare (2 × one-way) and seats are shown for the outbound bus only. "
        "Seats change fast; verify on redBus before booking."
    )
    return option


def _apply_live_to_options(options: list[dict], live: dict, rate: float) -> None:
    for index, option in enumerate(options):
        mode = option.get("mode")
        if mode == "train" and live.get("train"):
            options[index] = _apply_live_train(option, live["train"], rate)
        elif mode == "bus" and live.get("bus"):
            options[index] = _apply_live_bus(option, live["bus"], rate)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #

def best_value_id(options: list[dict] | None) -> str | None:
    """Normalized cost + duration score; lowest wins, None with < 2 options."""
    options = [o for o in (options or []) if float(o.get("total_cost") or 0) > 0]
    if len(options) < 2:
        return None
    min_cost = min(float(o["total_cost"]) for o in options)
    durations = [float(o.get("total_duration_minutes") or 0) for o in options]
    durations = [d for d in durations if d > 0]
    min_duration = min(durations) if durations else 0.0
    best_id, best_score = None, float("inf")
    for option in options:
        minutes = float(option.get("total_duration_minutes") or 0)
        score = float(option["total_cost"]) / min_cost
        if min_duration > 0 and minutes > 0:
            score += 0.8 * (minutes / min_duration)
        if score < best_score:
            best_score, best_id = score, option.get("id")
    return best_id


def _flags(options: list[dict]) -> list[dict]:
    if not options:
        return options
    cheapest = min(options, key=lambda o: o["total_cost"])
    fastest = min(options, key=lambda o: o["total_duration_minutes"])
    value_id = best_value_id(options)
    for option in options:
        option["cheapest"] = option["id"] == cheapest["id"]
        option["fastest"] = option["id"] == fastest["id"]
        option["best_value"] = value_id is not None and option["id"] == value_id
    return options


def _apply_group_pricing(options: list[dict], trip: TripRequest) -> list[dict]:
    """Scale per-person modes by travellers and cabs by whole vehicles needed.

    Cab fares are for the whole vehicle (up to 4 people), so a bigger group
    needs several cabs. Flight/train/bus fares are per person. Every option
    gets ``travelers`` and ``per_person_cost`` so the group split is visible.
    """
    travelers = max(1, int(getattr(trip, "travelers", 1) or 1))
    cabs = max(1, math.ceil(travelers / 4))
    for option in options:
        legs = [dict(leg) for leg in option.get("legs") or []]
        for leg in legs:
            mode = leg.get("mode")
            cost = float(leg.get("cost") or 0)
            if travelers == 1:
                continue
            if mode == "cab":
                leg["cost"] = round(cost * cabs)
                leg["cost_basis"] = (
                    f"whole cab, round trip × {cabs} cabs (up to 4 people each)"
                    if cabs > 1 else "whole cab, round trip (up to 4 people)"
                )
            else:
                leg["cost"] = round(cost * travelers)
                leg["cost_basis"] = f"round trip per person × {travelers} travellers"
        option["legs"] = legs
        _refresh_totals(option)
        option["travelers"] = travelers
        option["per_person_cost"] = round(option["total_cost"] / travelers)
        if travelers > 1:
            if option.get("mode") == "cab":
                option["cost_basis"] = (
                    f"whole cab × {cabs} (up to 4 people per cab), round trip"
                )
                option["note"] = (
                    f"Price is for {cabs} whole cab(s) for {travelers} travellers "
                    f"(about {option['per_person_cost']} per person). "
                    + str(option.get("note") or "")
                )
            else:
                option["cost_basis"] = f"round trip per person × {travelers} travellers"
    return options


def finalize_transport_options(options: list[dict] | None, flight: dict | None) -> list[dict]:
    """Replace the flight-onward estimate with the real/live flight fare and
    recompute the cheapest/fastest flags. Returns a sorted copy (cheapest first)."""
    result: list[dict] = []
    for option in options or []:
        item = dict(option)
        item["legs"] = [dict(leg) for leg in option.get("legs") or []]
        if item.get("mode") == "flight" and flight:
            for leg in item["legs"]:
                if leg.get("mode") == "flight":
                    leg["cost"] = round(float(flight.get("price") or leg.get("cost") or 0))
                    leg["cost_basis"] = "round trip per person"
                    leg.pop("flight_estimate", None)
                    minutes = parse_duration(flight.get("duration"))
                    if minutes:
                        leg["duration_minutes"] = minutes
                        leg["duration"] = format_duration(minutes)
                    if flight.get("airline") and flight.get("flight_number"):
                        leg["detail"] = (
                            f"{flight.get('airline')} {flight.get('flight_number')} · "
                            f"{_source_text(flight)}"
                        )
                    else:
                        leg["detail"] = _source_text(flight)
                    break
            if item["legs"]:
                item["total_cost"] = round(sum(float(leg["cost"]) for leg in item["legs"]))
                total_minutes = sum(int(leg["duration_minutes"]) for leg in item["legs"])
                item["total_duration_minutes"] = total_minutes
                item["total_duration"] = format_duration(total_minutes)
                item["source"] = (
                    "live flight + OSM roads"
                    if flight.get("source") != "estimate"
                    else "estimate"
                )
        result.append(item)
    result = _flags(result)
    result.sort(key=lambda o: (o["total_cost"], o["total_duration_minutes"]))
    return result


def _source_text(option: dict) -> str:
    return "estimated fare" if option.get("source") == "estimate" else "live fare"


def search_transport(trip: TripRequest, *, online: bool | None = None) -> list[dict]:
    """Return transport options for one trip (flight, train, bus, cab)."""
    if online is None:
        online = config.route_lookup_online()
    try:
        options = _build_transport_options(trip, bool(online))
    except Exception:  # noqa: BLE001 - a route error must not stop the trip
        logger.exception("transport planning failed; returning flight estimate")
        options = []
    if not options:
        flight_est = _estimated_flight(trip)
        options = [_build_option(
            "flight", "Flight",
            f"Fly {trip.origin_city} → {trip.destination_city}",
            [_leg(
                "flight", trip.origin_city, trip.destination_city,
                duration_minutes=flight_est["minutes"], distance_km=flight_est["distance_km"],
                cost=flight_est["price"], cost_basis="round trip per person",
                detail="Fare estimate.",
            )],
            per_person=True, cost_basis="round trip per person",
            maps_url=_maps_url(trip, "driving"), note="Estimated fare.",
            source="estimate", icon=_MODE_ICONS["flight"],
        )]
    options = _apply_group_pricing(options, trip)
    return finalize_transport_options(options, None)


def transport_summary_lines(options: list[dict] | None, currency: str) -> list[str]:
    """Compact text lines for the LLM prompt and the final answer."""
    from planning.budget import format_money

    options = options or []
    if not options:
        return []
    lines: list[str] = []
    for option in options:
        bits = [
            f"{option.get('icon', '')} {option.get('label', option.get('mode'))}".strip(),
            f"about {option.get('total_duration', '-')}",
            f"{format_money(option.get('total_cost', 0), currency)} ({option.get('cost_basis', '')})",
        ]
        tag = "cheapest" if option.get("cheapest") else ""
        if option.get("fastest"):
            tag = (tag + ", fastest").strip(", ")
        if tag:
            bits.append(f"[{tag}]")
        route = _route_text(option.get("legs") or [])
        if route:
            bits.append(f"route: {route}")
        for leg in option.get("legs") or []:
            if leg.get("live") and leg.get("detail"):
                bits.append(f"live: {leg['detail']}")
        lines.append("- " + " · ".join(bits))
    return lines


def _route_text(legs: list[dict]) -> str:
    parts: list[str] = []
    for leg in legs:
        via = leg.get("via") or []
        segment = f"{leg.get('from')} → {leg.get('to')}"
        if via:
            segment += f" (via {', '.join(via)})"
        parts.append(f"{leg.get('icon', '')} {segment}")
    return " → ".join(parts)


def transport_markdown(options: list[dict] | None, currency: str) -> str:
    """Markdown section: all transport modes with steps, time and cost."""
    from planning.budget import format_money

    options = options or []
    if not options:
        return "No transport options were found for this trip."
    lines: list[str] = [
        "| Mode | Time | Cost | Route (via places) |",
        "| --- | --- | --- | --- |",
    ]
    for option in options:
        tags = []
        if option.get("cheapest"):
            tags.append("**cheapest**")
        if option.get("fastest"):
            tags.append("**fastest**")
        label = option.get("label", option.get("mode", ""))
        if tags:
            label += f" ({', '.join(tags)})"
        route = _route_text(option.get("legs") or []).replace("|", "/")
        lines.append(
            f"| {option.get('icon', '')} {label} | {option.get('total_duration', '-')} | "
            f"{format_money(option.get('total_cost', 0), currency)} "
            f"{option.get('cost_basis', '')} | {route} |"
        )
    lines.append("")
    for option in options:
        if option.get("mode") == "flight":
            leg = next((leg for leg in option.get("legs") or [] if leg.get("mode") == "flight"), {})
            if leg.get("detail"):
                lines.append(
                    f"- **Flight:** {leg.get('from')} → {leg.get('to')} — {leg.get('detail')}."
                )
        if option.get("mode") == "train":
            train_leg = next((leg for leg in option.get("legs") or [] if leg.get("mode") == "train"), {})
            if train_leg and train_leg.get("live"):
                lines.append(
                    f"- **Train:** {train_leg.get('from')} → {train_leg.get('to')} — "
                    f"{train_leg.get('detail')}."
                )
            elif train_leg:
                lines.append(
                    f"- **Train:** sleeper class to {train_leg.get('to')} "
                    f"(AC 3-tier costs about 2.5x). Check IRCTC for exact trains."
                )
        if option.get("mode") == "bus":
            bus_leg = next((leg for leg in option.get("legs") or [] if leg.get("mode") == "bus"), {})
            if bus_leg and bus_leg.get("live") and bus_leg.get("detail"):
                lines.append(
                    f"- **Bus:** {bus_leg.get('from')} → {bus_leg.get('to')} — "
                    f"{bus_leg.get('detail')}."
                )
    cheapest = next((o for o in options if o.get("cheapest")), options[0])
    fastest = next((o for o in options if o.get("fastest")), options[0])
    lines.append(
        f"- **Cheapest mode:** {cheapest.get('label')} — "
        f"{format_money(cheapest.get('total_cost', 0), currency)}, "
        f"about {cheapest.get('total_duration', '-')}."
    )
    lines.append(
        f"- **Fastest mode:** {fastest.get('label')} — about {fastest.get('total_duration', '-')}, "
        f"{format_money(fastest.get('total_cost', 0), currency)}."
    )
    live_modes = [
        option.get("mode") for option in options
        if any(leg.get("live") for leg in option.get("legs") or [])
    ]
    if live_modes:
        lines.append(
            "- Road distance, drive time and towns on the way come from OpenStreetMap routing; "
            "live fares/availability come from RailCore (train) and MakeMyTrip via UpScrape (bus) "
            "for the outbound date only. Return legs are estimated from the outbound fare "
            "(2 × one-way) and are not checked. Other costs are estimates; verify before booking."
        )
    else:
        lines.append(
            "- Road distance, drive time and towns on the way come from OpenStreetMap routing (estimates). "
            "All costs are estimates; verify fares before booking."
        )
    links = []
    for option in options:
        if option.get("mode") in ("train", "bus", "cab") and option.get("maps_url"):
            links.append(f"[{option.get('label')} on Google Maps]({option['maps_url']})")
            if option.get("mode") == "cab":
                break
    if links:
        lines.append("- Open in Google Maps: " + " · ".join(dict.fromkeys(links)))
    return "\n".join(lines).strip()
