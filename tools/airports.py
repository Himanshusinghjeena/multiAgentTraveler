"""Resolve free-text places ("Tokyo", "Japan", "DEL") to IATA airport codes.

Offline and deterministic: backed by the ``airportsdata`` package. Used by the
request parser and by the flight/hotel providers.
"""

from __future__ import annotations

import json
import logging
import math
import re
import ssl
import urllib.parse
import urllib.request
from difflib import SequenceMatcher
from functools import lru_cache

import airportsdata

import config
from tools import llm as llm_tool

logger = logging.getLogger("tripmate.airports")

_NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
_USER_AGENT = "TripMatePro/2.0 (local travel planner demo)"
_HTTP_TIMEOUT = 8
# Cleaned input -> (iata, canonical place name) | None. Dynamic lookups only.
_DYNAMIC_CACHE: dict[str, tuple[str, str] | None] = {}

# Preferred main airport for common cities. Values must exist in airportsdata.
CITY_MAIN_AIRPORT = {
    # India
    "delhi": "DEL", "new delhi": "DEL", "mumbai": "BOM", "bangalore": "BLR",
    "bengaluru": "BLR", "chennai": "MAA", "kolkata": "CCU", "hyderabad": "HYD",
    "pune": "PNQ", "ahmedabad": "AMD", "goa": "GOI", "kochi": "COK",
    "jaipur": "JAI", "lucknow": "LKO", "varanasi": "VNS", "amritsar": "ATQ",
    "srinagar": "SXR", "guwahati": "GAU", "trivandrum": "TRV", "coimbatore": "CJB",
    "chandigarh": "IXC", "bhopal": "BHO", "indore": "IDR", "nagpur": "NAG",
    # Asia
    "tokyo": "NRT", "osaka": "KIX", "kyoto": "KIX", "sapporo": "CTS",
    "fukuoka": "FUK", "seoul": "ICN", "beijing": "PEK", "shanghai": "PVG",
    "hong kong": "HKG", "taipei": "TPE", "singapore": "SIN", "kuala lumpur": "KUL",
    "bangkok": "BKK", "phuket": "HKT", "bali": "DPS", "jakarta": "CGK",
    "hanoi": "HAN", "ho chi minh": "SGN", "manila": "MNL", "kathmandu": "KTM",
    "colombo": "CMB", "dhaka": "DAC", "male": "MLE", "maldives": "MLE",
    "dubai": "DXB", "abu dhabi": "AUH", "doha": "DOH", "riyadh": "RUH",
    "jeddah": "JED", "muscat": "MCT", "istanbul": "IST", "tel aviv": "TLV",
    # Europe
    "london": "LHR", "paris": "CDG", "rome": "FCO", "milan": "MXP",
    "venice": "VCE", "madrid": "MAD", "barcelona": "BCN", "amsterdam": "AMS",
    "frankfurt": "FRA", "munich": "MUC", "berlin": "BER", "zurich": "ZRH",
    "prague": "PRG", "vienna": "VIE", "lisbon": "LIS", "athens": "ATH",
    "moscow": "SVO", "brussels": "BRU", "stockholm": "ARN", "oslo": "OSL",
    "copenhagen": "CPH", "dublin": "DUB", "edinburgh": "EDI",
    # Americas
    "new york": "JFK", "los angeles": "LAX", "san francisco": "SFO",
    "chicago": "ORD", "boston": "BOS", "miami": "MIA", "seattle": "SEA",
    "washington": "IAD", "las vegas": "LAS", "toronto": "YYZ",
    "vancouver": "YVR", "mexico city": "MEX", "sao paulo": "GRU",
    # Africa & Oceania
    "cairo": "CAI", "cape town": "CPT", "johannesburg": "JNB", "nairobi": "NBO",
    "mauritius": "MRU", "sydney": "SYD", "melbourne": "MEL", "brisbane": "BNE",
    "perth": "PER", "auckland": "AKL",
}

# Indian tourist places (hill stations, heritage towns, islands) mapped to the
# nearest airport with scheduled flights. Flights search the airport code;
# hotels and the itinerary use the place name.
INDIA_DESTINATIONS: dict[str, tuple[str, str]] = {
    # Uttarakhand
    "munsyari": ("PGH", "Munsiyari"), "munsiyari": ("PGH", "Munsiyari"),
    "pithoragarh": ("PGH", "Pithoragarh"),
    "nainital": ("PGH", "Nainital"), "ranikhet": ("PGH", "Ranikhet"),
    "almora": ("PGH", "Almora"), "kausani": ("PGH", "Kausani"),
    "binsar": ("PGH", "Binsar"), "mukteshwar": ("PGH", "Mukteshwar"),
    "chaukori": ("PGH", "Chaukori"), "jageshwar": ("PGH", "Jageshwar"),
    "dehradun": ("DED", "Dehradun"), "mussoorie": ("DED", "Mussoorie"),
    "rishikesh": ("DED", "Rishikesh"), "haridwar": ("DED", "Haridwar"),
    "auli": ("DED", "Auli"), "joshimath": ("DED", "Joshimath"),
    "chopta": ("DED", "Chopta"), "tungnath": ("DED", "Tungnath"),
    "valley flowers": ("DED", "Valley of Flowers"), "hemkund sahib": ("DED", "Hemkund Sahib"),
    "kanatal": ("DED", "Kanatal"), "dhanaulti": ("DED", "Dhanaulti"),
    "lansdowne": ("DED", "Lansdowne"), "pauri": ("DED", "Pauri"),
    # Himachal Pradesh & Ladakh
    "manali": ("KUU", "Manali"), "kullu": ("KUU", "Kullu"),
    "bhuntar": ("KUU", "Bhuntar"), "kasol": ("KUU", "Kasol"),
    "manikaran": ("KUU", "Manikaran"), "tosh": ("KUU", "Tosh"),
    "spiti": ("KUU", "Spiti"), "kaza": ("KUU", "Kaza"),
    "bir": ("KUU", "Bir"), "bir billing": ("KUU", "Bir Billing"),
    "shimla": ("IXC", "Shimla"), "kufri": ("IXC", "Kufri"),
    "chail": ("IXC", "Chail"), "kasauli": ("IXC", "Kasauli"),
    "kalpa": ("IXC", "Kalpa"), "sangla": ("IXC", "Sangla"),
    "dharamshala": ("DHM", "Dharamshala"), "mcleodganj": ("DHM", "McLeod Ganj"),
    "kangra": ("DHM", "Kangra"), "palampur": ("DHM", "Palampur"),
    "dalhousie": ("IXP", "Dalhousie"), "khajjiar": ("IXP", "Khajjiar"),
    "leh": ("IXL", "Leh"), "ladakh": ("IXL", "Ladakh"),
    "nubra valley": ("IXL", "Nubra Valley"), "pangong": ("IXL", "Pangong Lake"),
    # Jammu & Kashmir
    "srinagar": ("SXR", "Srinagar"), "gulmarg": ("SXR", "Gulmarg"),
    "pahalgam": ("SXR", "Pahalgam"), "sonmarg": ("SXR", "Sonmarg"),
    "jammu": ("IXJ", "Jammu"), "katra": ("IXJ", "Katra"),
    "vaishno devi": ("IXJ", "Vaishno Devi"), "patnitop": ("IXJ", "Patnitop"),
    # Punjab, Rajasthan, Delhi & Uttar Pradesh
    "amritsar": ("ATQ", "Amritsar"), "golden temple": ("ATQ", "Amritsar"),
    "wagah border": ("ATQ", "Wagah Border"),
    "jaipur": ("JAI", "Jaipur"), "pushkar": ("JAI", "Pushkar"),
    "ajmer": ("JAI", "Ajmer"), "ranthambore": ("JAI", "Ranthambore"),
    "sariska": ("JAI", "Sariska"),
    "udaipur": ("UDR", "Udaipur"), "mount abu": ("UDR", "Mount Abu"),
    "jodhpur": ("JDH", "Jodhpur"), "bikaner": ("JDH", "Bikaner"),
    "jaisalmer": ("JSA", "Jaisalmer"),
    "agra": ("AGR", "Agra"), "mathura": ("AGR", "Mathura"),
    "vrindavan": ("AGR", "Vrindavan"),
    "varanasi": ("VNS", "Varanasi"), "ayodhya": ("AYJ", "Ayodhya"),
    "lucknow": ("LKO", "Lucknow"), "prayagraj": ("IXD", "Prayagraj"),
    "allahabad": ("IXD", "Allahabad"),
    # Madhya Pradesh, Maharashtra & Gujarat
    "khajuraho": ("HJR", "Khajuraho"), "orchha": ("HJR", "Orchha"),
    "bandhavgarh": ("JLR", "Bandhavgarh"), "kanha": ("JLR", "Kanha"),
    "pachmarhi": ("BHO", "Pachmarhi"), "sanchi": ("BHO", "Sanchi"),
    "ujjain": ("IDR", "Ujjain"), "omkareshwar": ("IDR", "Omkareshwar"),
    "maheshwar": ("IDR", "Maheshwar"),
    "lonavala": ("PNQ", "Lonavala"), "mahabaleshwar": ("PNQ", "Mahabaleshwar"),
    "panchgani": ("PNQ", "Panchgani"), "alibaug": ("BOM", "Alibaug"),
    "nashik": ("BOM", "Nashik"), "aurangabad": ("IXU", "Aurangabad"),
    "ajanta": ("IXU", "Ajanta"), "ellora": ("IXU", "Ellora"),
    "shirdi": ("SAG", "Shirdi"), "kolhapur": ("KLH", "Kolhapur"),
    "ratnagiri": ("RTC", "Ratnagiri"),
    "gir": ("HSR", "Gir"), "somnath": ("DIU", "Somnath"),
    "dwarka": ("JGA", "Dwarka"), "rann kutch": ("BHJ", "Rann of Kutch"),
    "bhuj": ("BHJ", "Bhuj"), "rajkot": ("HSR", "Rajkot"),
    "statue unity": ("BDQ", "Statue of Unity"), "vadodara": ("BDQ", "Vadodara"),
    "surat": ("STV", "Surat"),
    # Goa & Karnataka
    "goa": ("GOI", "Goa"), "north goa": ("GOX", "North Goa"),
    "south goa": ("GOI", "South Goa"),
    "coorg": ("IXE", "Coorg"), "madikeri": ("IXE", "Madikeri"),
    "chikmagalur": ("IXE", "Chikmagalur"), "udupi": ("IXE", "Udupi"),
    "mangalore": ("IXE", "Mangalore"), "mysore": ("MYQ", "Mysore"),
    "mysuru": ("MYQ", "Mysuru"), "hampi": ("HBX", "Hampi"),
    "hubli": ("HBX", "Hubli"), "badami": ("HBX", "Badami"),
    "gokarna": ("GOI", "Gokarna"),
    # Kerala & Tamil Nadu
    "munnar": ("COK", "Munnar"), "alleppey": ("COK", "Alleppey"),
    "alappuzha": ("COK", "Alappuzha"), "kumarakom": ("COK", "Kumarakom"),
    "thekkady": ("COK", "Thekkady"), "kochi": ("COK", "Kochi"),
    "cochin": ("COK", "Kochi"), "fort kochi": ("COK", "Fort Kochi"),
    "athirappilly": ("COK", "Athirappilly"), "vagamon": ("COK", "Vagamon"),
    "varkala": ("TRV", "Varkala"), "kovalam": ("TRV", "Kovalam"),
    "trivandrum": ("TRV", "Thiruvananthapuram"),
    "thiruvananthapuram": ("TRV", "Thiruvananthapuram"),
    "wayanad": ("CCJ", "Wayanad"), "kannur": ("CNN", "Kannur"),
    "ooty": ("CJB", "Ooty"), "coonoor": ("CJB", "Coonoor"),
    "valparai": ("CJB", "Valparai"), "coimbatore": ("CJB", "Coimbatore"),
    "kodaikanal": ("IXM", "Kodaikanal"), "madurai": ("IXM", "Madurai"),
    "rameswaram": ("IXM", "Rameswaram"), "chennai": ("MAA", "Chennai"),
    "mahabalipuram": ("MAA", "Mahabalipuram"),
    "pondicherry": ("PNY", "Pondicherry"), "puducherry": ("PNY", "Puducherry"),
    "thanjavur": ("TRZ", "Thanjavur"), "kanyakumari": ("TRV", "Kanyakumari"),
    "yercaud": ("SXV", "Yercaud"),
    # Andhra, Telangana & Odisha
    "tirupati": ("TIR", "Tirupati"), "visakhapatnam": ("VTZ", "Visakhapatnam"),
    "vizag": ("VTZ", "Vizag"), "araku": ("VTZ", "Araku Valley"),
    "hyderabad": ("HYD", "Hyderabad"),
    "puri": ("BBI", "Puri"), "konark": ("BBI", "Konark"),
    "bhubaneswar": ("BBI", "Bhubaneswar"),
    # Darjeeling, Sikkim & North East
    "darjeeling": ("IXB", "Darjeeling"), "kalimpong": ("IXB", "Kalimpong"),
    "gangtok": ("PYG", "Gangtok"), "pelling": ("PYG", "Pelling"),
    "lachung": ("PYG", "Lachung"),
    "shillong": ("SHL", "Shillong"), "cherrapunji": ("SHL", "Cherrapunji"),
    "dawki": ("SHL", "Dawki"), "kaziranga": ("JRH", "Kaziranga"),
    "jorhat": ("JRH", "Jorhat"), "majuli": ("JRH", "Majuli"),
    "guwahati": ("GAU", "Guwahati"), "tawang": ("TEZ", "Tawang"),
    "imphal": ("IMF", "Imphal"), "aizawl": ("AJL", "Aizawl"),
    # Islands
    "andaman": ("IXZ", "Andaman"), "port blair": ("IXZ", "Port Blair"),
    "havelock": ("IXZ", "Havelock Island"), "neil island": ("IXZ", "Neil Island"),
    "lakshadweep": ("AGX", "Lakshadweep"), "agatti": ("AGX", "Agatti"),
}

COUNTRY_ALIASES = {
    "usa": "US", "u.s.a": "US", "u.s.": "US", "america": "US", "united states": "US",
    "uk": "GB", "u.k.": "GB", "britain": "GB", "england": "GB",
    "uae": "AE", "south korea": "KR", "korea": "KR", "russia": "RU",
    "vietnam": "VN", "bangladesh": "BD", "india": "IN", "japan": "JP",
    "china": "CN", "singapore": "SG", "malaysia": "MY", "thailand": "TH",
    "indonesia": "ID", "nepal": "NP", "qatar": "QA", "saudi arabia": "SA",
    "turkey": "TR", "canada": "CA", "australia": "AU", "germany": "DE",
    "france": "FR", "italy": "IT", "spain": "ES", "switzerland": "CH",
    "netherlands": "NL", "maldives": "MV", "sri lanka": "LK", "egypt": "EG",
    "south africa": "ZA", "mauritius": "MU", "new zealand": "NZ",
}

COUNTRY_MAIN_AIRPORT = {
    "BD": "DAC", "IN": "DEL", "JP": "NRT", "US": "JFK", "GB": "LHR",
    "AE": "DXB", "SG": "SIN", "MY": "KUL", "TH": "BKK", "ID": "CGK",
    "CN": "PEK", "KR": "ICN", "NP": "KTM", "LK": "CMB", "MV": "MLE",
    "QA": "DOH", "SA": "JED", "TR": "IST", "CA": "YYZ", "AU": "SYD",
    "DE": "FRA", "FR": "CDG", "IT": "FCO", "ES": "MAD", "CH": "ZRH",
    "NL": "AMS", "EG": "CAI", "ZA": "JNB", "MU": "MRU", "NZ": "AKL",
}

_FILLER_WORDS = {
    "the", "a", "an", "city", "airport", "trip", "travel", "visit", "go",
    "going", "fly", "flight", "flights", "to", "from", "in", "at", "of",
}


@lru_cache(maxsize=1)
def _airports() -> dict:
    return airportsdata.load("IATA")


def airport_info(iata: str) -> dict | None:
    return _airports().get((iata or "").upper())


def is_valid_iata(code: str) -> bool:
    return bool(code) and code.upper() in _airports()


def _clean(text: str) -> str:
    text = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower())
    words = [w for w in text.split() if w not in _FILLER_WORDS]
    return " ".join(words).strip()


def _airport_country_matches(airport: dict, country_code: str) -> bool:
    return str(airport.get("country", "")).upper().strip() == country_code


def _best_airport_for_country(country_code: str) -> str | None:
    preferred = COUNTRY_MAIN_AIRPORT.get(country_code)
    if preferred and is_valid_iata(preferred):
        return preferred
    best: tuple[int, str] | None = None
    for iata, airport in _airports().items():
        if not _airport_country_matches(airport, country_code):
            continue
        name = str(airport.get("name", "")).lower()
        score = 5
        if "international" in name:
            score += 50
        if "intl" in name:
            score += 40
        if airport.get("city"):
            score += 5
        if best is None or score > best[0]:
            best = (score, iata)
    return best[1] if best else None


def _country_code(text: str) -> str | None:
    cleaned = _clean(text)
    if not cleaned:
        return None
    if cleaned in COUNTRY_ALIASES:
        return COUNTRY_ALIASES[cleaned]
    try:
        import pycountry

        return pycountry.countries.lookup(cleaned).alpha_2
    except Exception:
        pass
    for alias, code in COUNTRY_ALIASES.items():
        if re.search(rf"\b{re.escape(alias)}\b", cleaned):
            return code
    try:
        import pycountry

        for country in pycountry.countries:
            name = country.name.lower()
            if len(name) >= 4 and re.search(rf"\b{re.escape(name)}\b", cleaned):
                return country.alpha_2
    except Exception:
        pass
    return None


def _similarity(text: str, alias: str) -> float:
    return SequenceMatcher(None, text, alias).ratio()


def _fuzzy_cutoff(text: str) -> float:
    """How close a spelling must be before we accept it as a typo."""
    if len(text) >= 8:
        return 0.76
    if len(text) >= 5:
        return 0.80
    if len(text) >= 4:
        return 0.75
    return 1.01


@lru_cache(maxsize=1)
def _spot_aliases() -> tuple[tuple[str, str, str], ...]:
    """``(alias, iata, canonical_place_name)`` for fuzzy typo matching."""
    items: list[tuple[str, str, str]] = []
    for alias, (code, name) in INDIA_DESTINATIONS.items():
        if len(alias) >= 4 and is_valid_iata(code):
            items.append((alias, code, name))
    for alias, code in CITY_MAIN_AIRPORT.items():
        if len(alias) >= 4 and is_valid_iata(code):
            items.append((alias, code, airport_label(code)))
    return tuple(items)


def _fuzzy_spot(cleaned: str) -> tuple[str, str, str] | None:
    """Return ``(iata, place_name, matched_alias)`` for a misspelled known place."""
    if len(cleaned) < 4:
        return None
    cutoff = _fuzzy_cutoff(cleaned)
    best: tuple[float, str, str, str] | None = None
    for alias, code, name in _spot_aliases():
        if abs(len(alias) - len(cleaned)) > max(2, len(cleaned) // 3):
            continue
        score = _similarity(cleaned, alias)
        if score < cutoff:
            continue
        if best is None or score > best[0]:
            best = (score, code, name, alias)
    if best is None:
        return None
    return best[1], best[2], best[3]


@lru_cache(maxsize=1)
def _generic_city_index() -> tuple[tuple[str, str], ...]:
    """World cities from ``airportsdata``, one best airport per city."""
    picked: dict[str, tuple[int, str]] = {}
    for iata, airport in _airports().items():
        city = str(airport.get("city", "")).lower().strip()
        if len(city) < 4:
            continue
        cleaned_city = _clean(city)
        if len(cleaned_city) < 4:
            continue
        name = str(airport.get("name", "")).lower()
        score = 5 + (10 if "international" in name else 0)
        current = picked.get(cleaned_city)
        if current is None or score > current[0]:
            picked[cleaned_city] = (score, iata)
    return tuple((city, iata) for city, (_score, iata) in picked.items())


def _fuzzy_generic_city(cleaned: str) -> str | None:
    if len(cleaned) < 5:
        return None
    cutoff = max(0.88, _fuzzy_cutoff(cleaned))
    best: tuple[float, str] | None = None
    for city, iata in _generic_city_index():
        if abs(len(city) - len(cleaned)) > max(2, len(cleaned) // 3):
            continue
        score = _similarity(cleaned, city)
        if score >= cutoff and (best is None or score > best[0]):
            best = (score, iata)
    return best[1] if best else None


# --------------------------------------------------------------------------- #
# Dynamic place lookup (OpenStreetMap Nominatim + optional LLM spelling fix)
#
# No hand-written alias table: any Indian town, village or tourist spot can be
# resolved at runtime. ``ROUTE_LOOKUP_ONLINE=0`` turns this off for offline use.
# --------------------------------------------------------------------------- #


def clear_dynamic_cache() -> None:
    """Drop cached dynamic lookups (used by tests)."""
    _DYNAMIC_CACHE.clear()


def _ssl_context() -> ssl.SSLContext | None:
    try:
        import certifi
    except ImportError:
        return None
    return ssl.create_default_context(cafile=certifi.where())


def _http_get_json(url: str) -> object:
    request = urllib.request.Request(url, headers={
        "User-Agent": _USER_AGENT,
        "Accept": "application/json",
    })
    context = _ssl_context()
    if context is not None:
        with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT, context=context) as response:
            return json.loads(response.read().decode())
    with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT) as response:
        return json.loads(response.read().decode())


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


@lru_cache(maxsize=1)
def _generic_city_names() -> frozenset[str]:
    return frozenset(city for city, _iata in _generic_city_index())


def _resolved_locally(cleaned: str) -> bool:
    """True when the offline tables already know this non-Indian place/country."""
    if cleaned in CITY_MAIN_AIRPORT or cleaned in INDIA_DESTINATIONS:
        return True
    return cleaned in _generic_city_names() or _country_code(cleaned) is not None


@lru_cache(maxsize=1)
def _india_airport_points() -> tuple[tuple[str, float, float], ...]:
    points: list[tuple[str, float, float]] = []
    for iata, info in _airports().items():
        if str(info.get("country", "")).upper() != "IN":
            continue
        lat, lon = info.get("lat"), info.get("lon")
        if lat is None or lon is None:
            continue
        points.append((iata, float(lat), float(lon)))
    return tuple(points)


def _nearest_india_airport(lat: float, lon: float) -> str | None:
    best: tuple[float, str] | None = None
    for iata, ap_lat, ap_lon in _india_airport_points():
        distance = _haversine_km(lat, lon, ap_lat, ap_lon)
        if best is None or distance < best[0]:
            best = (distance, iata)
    return best[1] if best else None


# Settlements only. Small things like neighbourhoods, buildings and landuse
# areas can share foreign names (for example a housing society called
# "Atlantis"), so they are not accepted as travel destinations.
_PLACE_TYPES = {"city", "town", "village", "hamlet", "municipality", "island", "islet"}


def _nominatim_rank(item: dict) -> tuple[int, float]:
    category = item.get("category")
    kind = item.get("type")
    if category == "place" and kind in _PLACE_TYPES:
        base = 0
    elif category == "boundary" and kind == "administrative":
        base = 1
    elif category == "place":
        base = 2
    else:
        base = 9
    try:
        importance = float(item.get("importance") or 0)
    except (TypeError, ValueError):
        importance = 0.0
    return base, -importance


def _nominatim_place(phrase: str) -> tuple[str, str] | None:
    """Find an Indian place on OSM Nominatim and map it to the nearest airport."""
    query = urllib.parse.urlencode({
        "q": f"{phrase}, India", "format": "jsonv2", "limit": 5,
        "countrycodes": "in", "accept-language": "en",
        "addressdetails": 1, "namedetails": 1,
    })
    try:
        payload = _http_get_json(f"{_NOMINATIM_URL}?{query}")
    except Exception as exc:  # noqa: BLE001 - offline fallback
        logger.warning("place lookup failed for %s: %s", phrase, exc)
        return None
    if not isinstance(payload, list) or not payload:
        return None
    candidates = [item for item in payload if isinstance(item, dict)]
    candidates.sort(key=_nominatim_rank)
    for item in candidates:
        if _nominatim_rank(item)[0] > 1:
            continue
        address = item.get("address") or {}
        country = str(address.get("country_code") or "").lower()
        if country and country != "in":
            continue
        try:
            lat, lon = float(item["lat"]), float(item["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        name = str(
            item.get("name")
            or address.get("city") or address.get("town")
            or address.get("village") or address.get("municipality") or ""
        ).strip()
        name = re.sub(r"\s+", " ", name)[:60].strip()
        if not name:
            continue
        iata = _nearest_india_airport(lat, lon)
        if iata:
            return iata, name
    return None


def _llm_place_guess(phrase: str) -> str | None:
    """Ask the LLM for the standard Indian place name behind a typo/nickname."""
    llm = llm_tool.get_llm(temperature=0)
    if llm is None:
        return None
    system = (
        "You fix Indian place names in travel requests. The user may misspell a "
        "place or use an old name or nickname. Reply with ONLY the standard Indian "
        "place name (city, town or tourist spot). If the text is not a place in "
        "India or you are not sure, reply NONE. No explanation."
    )
    try:
        text = llm_tool.generate(llm, system, f"Place: {phrase}")
    except Exception as exc:  # noqa: BLE001 - optional helper
        logger.warning("LLM place fix failed for %s: %s", phrase, exc)
        return None
    lines = [line.strip().strip("\"'. ") for line in str(text).splitlines() if line.strip()]
    guess = lines[0] if lines else ""
    if not guess or guess.upper() == "NONE" or len(guess) > 60 or len(guess.split()) > 5:
        return None
    if not re.fullmatch(r"[A-Za-z][A-Za-z .'-]*", guess):
        return None
    return guess


def _dynamic_place(cleaned: str) -> tuple[str, str] | None:
    """Resolve any Indian place online, without a static alias list."""
    if len(cleaned) < 3 or not config.route_lookup_online():
        return None
    if _resolved_locally(cleaned):
        return None
    if cleaned in _DYNAMIC_CACHE:
        return _DYNAMIC_CACHE[cleaned]
    result = _nominatim_place(cleaned)
    if result is None:
        guess = _llm_place_guess(cleaned)
        guess_clean = _clean(guess or "")
        if guess_clean and guess_clean != cleaned:
            entry = INDIA_DESTINATIONS.get(guess_clean)
            if entry and is_valid_iata(entry[0]):
                result = (entry[0], entry[1])
            elif guess_clean in CITY_MAIN_AIRPORT and is_valid_iata(CITY_MAIN_AIRPORT[guess_clean]):
                code = CITY_MAIN_AIRPORT[guess_clean]
                result = (code, airport_label(code))
            else:
                result = _nominatim_place(guess_clean)
    _DYNAMIC_CACHE[cleaned] = result
    return result


def resolve_place(location: str) -> tuple[str | None, str | None]:
    """Return ``(nearest_airport_iata, place_name)`` for a known or online spot."""
    cleaned = _clean(location or "")
    entry = INDIA_DESTINATIONS.get(cleaned)
    if entry and is_valid_iata(entry[0]):
        return entry[0], entry[1]
    fuzzy = _fuzzy_spot(cleaned)
    if fuzzy:
        return fuzzy[0], fuzzy[1]
    dynamic = _dynamic_place(cleaned)
    if dynamic:
        return dynamic
    return None, None


def resolve_location_to_iata(location: str) -> str | None:
    """Convert a city, country, airport name, or IATA code to an IATA code."""
    if not location:
        return None
    raw = location.strip()
    cleaned = _clean(raw)
    # Known place names win over 3-letter codes ("goa" is Genoa only as GOA,
    # "leh" is Le Havre only as LEH), so check the place maps first.
    if cleaned:
        spot_iata, _spot_name = resolve_place(cleaned)
        if spot_iata:
            return spot_iata
        if cleaned in CITY_MAIN_AIRPORT and is_valid_iata(CITY_MAIN_AIRPORT[cleaned]):
            return CITY_MAIN_AIRPORT[cleaned]
    if re.fullmatch(r"[A-Za-z]{3}", raw) and is_valid_iata(raw):
        return raw.upper()
    if not cleaned:
        return None

    country = _country_code(cleaned)
    if country:
        code = _best_airport_for_country(country)
        if code:
            return code

    best: tuple[int, str] | None = None
    for iata, airport in _airports().items():
        city = str(airport.get("city", "")).lower().strip()
        name = str(airport.get("name", "")).lower().strip()
        score = 0
        if city == cleaned:
            score += 100
        elif cleaned and cleaned in city:
            score += 70
        if cleaned and cleaned in name:
            score += 50
        if score:
            if "international" in name:
                score += 10
            if airport.get("city"):
                score += 5
        if score and (best is None or score > best[0]):
            best = (score, iata)
    if best:
        return best[1]
    fuzzy = _fuzzy_spot(cleaned)
    if fuzzy:
        return fuzzy[0]
    dynamic = _dynamic_place(cleaned)
    if dynamic:
        return dynamic[0]
    return _fuzzy_generic_city(cleaned)


@lru_cache(maxsize=1)
def _mention_index() -> list[tuple[str, str]]:
    """(alias, iata) pairs, longest aliases first, for mention scanning."""
    pairs: dict[str, str] = {}
    for alias, code in CITY_MAIN_AIRPORT.items():
        if is_valid_iata(code):
            pairs[alias] = code
    for alias, (code, _name) in INDIA_DESTINATIONS.items():
        if is_valid_iata(code):
            pairs.setdefault(alias, code)
    for alias, country in COUNTRY_ALIASES.items():
        code = _best_airport_for_country(country)
        if code:
            pairs.setdefault(alias, code)
    try:
        import pycountry

        for country in pycountry.countries:
            name = country.name.lower()
            if len(name) >= 4:
                code = _best_airport_for_country(country.alpha_2)
                if code:
                    pairs.setdefault(name, code)
    except Exception:
        pass
    return sorted(pairs.items(), key=lambda item: len(item[0]), reverse=True)


def find_location_mentions(query: str) -> list[tuple[int, str]]:
    """Return ``[(char_offset, alias), ...]`` for places mentioned in the text."""
    text = (query or "").lower()
    taken: list[tuple[int, int]] = []
    found: list[tuple[int, str]] = []
    for alias, _code in _mention_index():
        if len(alias) < 3:
            continue
        for match in re.finditer(rf"\b{re.escape(alias)}\b", text):
            start, end = match.span()
            if any(start < t_end and end > t_start for t_start, t_end in taken):
                continue
            taken.append((start, end))
            found.append((start, alias))
    # Fuzzy pass: catch typos in place names that exact matching missed.
    words = [(m.start(), m.end(), m.group(0)) for m in re.finditer(r"[a-z]+", text)]

    def _overlaps(start: int, end: int) -> bool:
        return any(start < t_end and end > t_start for t_start, t_end in taken)

    index = 0
    while index < len(words):
        start, end, word = words[index]
        if _overlaps(start, end) or not _clean(word):
            index += 1
            continue
        matched = None
        for size in (3, 2, 1):
            last = index + size - 1
            if last >= len(words):
                continue
            if any(_overlaps(words[k][0], words[k][1]) for k in range(index, last + 1)):
                continue
            phrase = _clean(text[words[index][0]:words[last][1]])
            if not phrase:
                continue
            exact_hit = any(alias == phrase for alias, _code in _mention_index())
            if exact_hit:
                continue
            matched = _fuzzy_spot(phrase)
            if matched:
                taken.append((words[index][0], words[last][1]))
                found.append((words[index][0], matched[2]))
                index = last + 1
                break
        if matched is None:
            index += 1
    found.sort(key=lambda item: item[0])
    return found


def airport_label(iata: str) -> str:
    info = airport_info(iata)
    if not info:
        return iata
    return info.get("city") or info.get("name") or iata


def airport_country_name(iata: str) -> str:
    info = airport_info(iata)
    if not info:
        return ""
    code = info.get("country", "")
    try:
        import pycountry

        country = pycountry.countries.get(alpha_2=code)
        return country.name if country else code
    except Exception:
        return code
