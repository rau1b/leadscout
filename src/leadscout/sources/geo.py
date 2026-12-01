"""Turn an area name like 'Kukatpally, Hyderabad' into a bounding box (free, via OpenStreetMap Nominatim)."""

import json
import threading
import time

import httpx

NOMINATIM = "https://nominatim.openstreetmap.org/search"
# Nominatim's usage policy asks for an identifying User-Agent and at most 1 request per second.
HEADERS = {"User-Agent": "LeadScout/0.1 (local lead research tool)"}

BBox = tuple[float, float, float, float]  # xmin (west), ymin (south), xmax (east), ymax (north)


def parse_bbox(text: str) -> BBox:
    xmin, ymin, xmax, ymax = (float(p) for p in text.split(","))
    return xmin, ymin, xmax, ymax


def area_bbox(area: str, max_span_deg: float = 0.12, min_span_deg: float | None = None) -> BBox:
    resp = httpx.get(
        NOMINATIM,
        params={"q": area, "format": "json", "limit": 1, "countrycodes": "in"},
        headers=HEADERS,
        timeout=20,
    )
    resp.raise_for_status()
    hits = resp.json()
    if not hits:
        raise ValueError(f"Couldn't find '{area.removesuffix(', India')}' on the map. Check the spelling, or try a nearby, better-known area.")
    south, north, west, east = (float(v) for v in hits[0]["boundingbox"])
    lat, lon = float(hits[0]["lat"]), float(hits[0]["lon"])
    # A whole city can be huge: clamp to a box around its centre so downloads stay quick.
    half = max_span_deg / 2
    west, south, east, north = max(west, lon - half), max(south, lat - half), min(east, lon + half), min(north, lat + half)
    # Some places are mapped as a single point: widen tiny boxes to a usable size.
    min_half = (min_span_deg if min_span_deg is not None else max_span_deg * 0.6) / 2
    return min(west, lon - min_half), min(south, lat - min_half), max(east, lon + min_half), max(north, lat + min_half)


def bbox_around(lat: float, lon: float, span_deg: float) -> BBox:
    half = span_deg / 2
    return lon - half, lat - half, lon + half, lat + half


def neighbourhood_bbox(name: str, city: str, lat: float, lon: float, span_deg: float = 0.06) -> BBox:
    """Find a neighbourhood only near the chosen city, so a same-named place elsewhere can never match."""
    view = f"{lon - 0.3},{lat + 0.3},{lon + 0.3},{lat - 0.3}"
    resp = httpx.get(
        NOMINATIM,
        params={"q": f"{name}, {city}", "format": "json", "limit": 1, "countrycodes": "in", "viewbox": view, "bounded": 1},
        headers=HEADERS,
        timeout=20,
    )
    resp.raise_for_status()
    hits = resp.json()
    if not hits:
        raise ValueError(f"Couldn't find '{name}' near {city}. Check the spelling, or leave the neighbourhood empty to search the city centre.")
    return bbox_around(float(hits[0]["lat"]), float(hits[0]["lon"]), span_deg)


_last_call = [0.0]
_lock = threading.Lock()


def geocode(con, query: str) -> tuple[float, float] | None:
    """(lat, lon) for an address or place in India, or None if Nominatim can't find it. Each query is looked up
    once and cached in the meta table; calls are spaced at least a second apart (Nominatim's usage policy)."""
    from leadscout.db import get_meta, set_meta

    key = "geocode:" + " ".join(query.lower().split())
    cached = get_meta(con, key)
    if cached is not None:
        hit = json.loads(cached)
        return tuple(hit) if hit else None
    with _lock:
        wait = 1.0 - (time.monotonic() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        try:
            resp = httpx.get(NOMINATIM, params={"q": query, "format": "json", "limit": 1, "countrycodes": "in"},
                             headers=HEADERS, timeout=20)
        finally:
            _last_call[0] = time.monotonic()
    resp.raise_for_status()
    hits = resp.json()
    hit = [float(hits[0]["lat"]), float(hits[0]["lon"])] if hits else None
    set_meta(con, key, json.dumps(hit))  # "not found" is cached too, so a typo isn't asked about again
    return tuple(hit) if hit else None
