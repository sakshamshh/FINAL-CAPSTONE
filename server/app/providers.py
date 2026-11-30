"""Outside services, all free and keyless: OSRM (routes), Overpass (hospitals from OpenStreetMap).
Each call has a short timeout and falls back, so a slow service never blocks the ambulance.
Tests replace `providers` in main.py with a fake that has the same three methods."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .geofence import haversine_m
from .nav import Hospital, Route, route_from_osrm

log = logging.getLogger("providers")

UA = "AmbulancePriorityCapstone/1.0 (student project, github.com/sakshamshh/FINAL-CAPSTONE)"
OSRM = os.getenv("OSRM_URL", "https://router.project-osrm.org").rstrip("/")
OVERPASS = [u.strip() for u in os.getenv(
    "OVERPASS_URLS",
    "https://overpass-api.de/api/interpreter,https://overpass.private.coffee/api/interpreter,"
    "https://overpass.kumi.systems/api/interpreter,https://maps.mail.ru/osm/tools/overpass/api/interpreter",
).split(",") if u.strip()]
OVERPASS_TIMEOUT_S = 22.0
CACHE_TTL_S = 6 * 3600

# Wi-Fi positioning. Default is beaconDB (community database, no account, no key). Any service that speaks the
# same /v1/geolocate JSON works: set GEOLOCATION_URL (and GEOLOCATION_API_KEY if that service wants one).
# Set GEOLOCATION_URL=off to turn the feature off.
GEO_URL = os.getenv("GEOLOCATION_URL", "https://api.beacondb.net/v1/geolocate").strip()
GEO_KEY = os.getenv("GEOLOCATION_API_KEY", "").strip()
WIFI_CACHE_S = 120.0          # same set of networks: reuse the answer
WIFI_FAIL_CACHE_S = 12.0      # a failed lookup is retried after this long
WIFI_MAX_ACC_M = 3000.0       # an answer vaguer than this is useless for navigation
MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")

# Last resort when every Overpass mirror is down, so a demo never ends on "no hospitals".
# Approximate positions (good to a few hundred metres) of large emergency hospitals.
FALLBACK_HOSPITALS: List[Dict[str, Any]] = [
    {"name": "AIIMS New Delhi", "lat": 28.5672, "lng": 77.2100},
    {"name": "Safdarjung Hospital", "lat": 28.5680, "lng": 77.2070},
    {"name": "Dr RML Hospital", "lat": 28.6264, "lng": 77.2007},
    {"name": "Lok Nayak Hospital", "lat": 28.6377, "lng": 77.2381},
    {"name": "Sir Ganga Ram Hospital", "lat": 28.6384, "lng": 77.1892},
    {"name": "BLK-Max Hospital", "lat": 28.6437, "lng": 77.1795},
    {"name": "GTB Hospital", "lat": 28.6845, "lng": 77.3115},
    {"name": "Hindu Rao Hospital", "lat": 28.6760, "lng": 77.2150},
    {"name": "Max Super Speciality Saket", "lat": 28.5276, "lng": 77.2125},
    {"name": "Indraprastha Apollo Hospital", "lat": 28.5410, "lng": 77.2830},
    {"name": "Fortis Escorts Heart Institute", "lat": 28.5600, "lng": 77.2740},
    {"name": "Medanta The Medicity", "lat": 28.4395, "lng": 77.0420},
    {"name": "Rajindra Hospital Patiala", "lat": 30.3294, "lng": 76.4094},
    {"name": "Fortis Hospital Mohali", "lat": 30.6955, "lng": 76.7186},
]
FALLBACK_MAX_M = 80_000.0


class Providers:
    def __init__(self, client: Optional[httpx.AsyncClient] = None) -> None:
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0), headers={"User-Agent": UA})
        self._cache: Dict[Tuple[float, float, int], Tuple[float, List[Dict[str, Any]]]] = {}
        self._wifi_cache: Dict[str, Tuple[float, Optional[Tuple[float, float, float]], str]] = {}

    async def close(self) -> None:
        await self.client.aclose()

    # ---- where is this unit, from the Wi-Fi networks it can hear (used only when GPS has no fix)
    @property
    def wifi_enabled(self) -> bool:
        return bool(GEO_URL) and GEO_URL.lower() != "off"

    @staticmethod
    def clean_aps(aps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Normalise, drop phone hotspots and junk, keep the 12 strongest. Needs at least 2 to be useful."""
        seen: Dict[str, Dict[str, Any]] = {}
        for a in aps or []:
            mac = str(a.get("m", "")).strip().lower().replace("-", ":")
            if not MAC_RE.match(mac) or mac == "00:00:00:00:00:00" or mac.startswith("ff:ff"):
                continue
            if int(mac[:2], 16) & 0x02:                    # locally administered: phone hotspots and repeaters
                continue
            rssi = a.get("r")
            if not isinstance(rssi, int) or not (-100 <= rssi <= -10):
                continue
            if mac not in seen or rssi > seen[mac]["r"]:
                seen[mac] = {"m": mac, "r": rssi, "c": a.get("c")}
        out = sorted(seen.values(), key=lambda x: -x["r"])[:12]
        return out

    async def wifi_locate(self, aps: List[Dict[str, Any]]) -> Tuple[Optional[Tuple[float, float, float]], str]:
        """Returns ((lat, lng, accuracy_m) or None, state). state: ok, off, no_aps, not_found, error."""
        if not self.wifi_enabled:
            return None, "off"
        good = self.clean_aps(aps)
        if len(good) < 2:
            return None, "no_aps"
        sig = ",".join(sorted(a["m"] for a in good[:6]))
        now = time.monotonic()
        hit = self._wifi_cache.get(sig)
        if hit is not None and now - hit[0] < (WIFI_CACHE_S if hit[1] else WIFI_FAIL_CACHE_S):
            return hit[1], ("ok" if hit[1] else hit[2])
        body = {"considerIp": False,
                "wifiAccessPoints": [{"macAddress": a["m"], "signalStrength": a["r"],
                                      **({"channel": a["c"]} if isinstance(a.get("c"), int) and 1 <= a["c"] <= 196 else {})}
                                     for a in good]}
        try:
            r = await self.client.post(GEO_URL, params=({"key": GEO_KEY} if GEO_KEY else None), json=body, timeout=6.0)
            if r.status_code == 404:                      # the database does not know these networks
                self._wifi_cache[sig] = (now, None, "not_found")
                return None, "not_found"
            r.raise_for_status()
            d = r.json()
            loc = d.get("location") or {}
            if d.get("fallback"):                         # service guessed from the server's IP or a cell area: that is Render's location, not the ambulance's
                self._wifi_cache[sig] = (now, None, "not_found")
                return None, "not_found"
            lat, lng, acc = float(loc["lat"]), float(loc["lng"]), float(d.get("accuracy", 150.0))
            if not (-90 <= lat <= 90 and -180 <= lng <= 180) or acc > WIFI_MAX_ACC_M:
                self._wifi_cache[sig] = (now, None, "not_found")
                return None, "not_found"
            res = (lat, lng, acc)
            self._wifi_cache[sig] = (now, res, "ok")
            if len(self._wifi_cache) > 200:
                self._wifi_cache.clear()
            return res, "ok"
        except Exception as exc:  # noqa: BLE001
            log.warning("Wi-Fi lookup failed: %s", exc)
            self._wifi_cache[sig] = (now, None, "error")
            return None, "error"

    # ---- driving route
    async def route(self, a: Tuple[float, float], b: Tuple[float, float]) -> Optional[Route]:
        url = (f"{OSRM}/route/v1/driving/{a[1]:.6f},{a[0]:.6f};{b[1]:.6f},{b[0]:.6f}"
               "?overview=full&geometries=geojson&steps=true&alternatives=false")
        try:
            r = await self.client.get(url)
            r.raise_for_status()
            data = r.json()
            if data.get("code") != "Ok":
                log.warning("OSRM said %s", data.get("code"))
                return None
            return route_from_osrm(data)
        except Exception as exc:  # noqa: BLE001
            log.warning("OSRM route failed: %s", exc)
            return None

    # ---- road distance and time from one point to several
    async def table(self, src: Tuple[float, float], dsts: List[Tuple[float, float]]) -> Optional[List[Tuple[float, float]]]:
        coords = ";".join(f"{p[1]:.6f},{p[0]:.6f}" for p in [src] + dsts)
        dest_idx = ";".join(str(i) for i in range(1, len(dsts) + 1))
        url = f"{OSRM}/table/v1/driving/{coords}?sources=0&destinations={dest_idx}&annotations=distance,duration"
        try:
            r = await self.client.get(url)
            r.raise_for_status()
            data = r.json()
            if data.get("code") != "Ok":
                return None
            dist = data["distances"][0]
            dur = data["durations"][0]
            return [(float(d if d is not None else -1), float(t if t is not None else -1)) for d, t in zip(dist, dur)]
        except Exception as exc:  # noqa: BLE001
            log.warning("OSRM table failed: %s", exc)
            return None

    # ---- hospitals near a point
    async def hospitals(self, pos: Tuple[float, float]) -> List[Hospital]:
        found: List[Dict[str, Any]] = []
        failed = False
        for radius in (6000, 15000, 30000):
            res = await self._overpass_cached(pos, radius)
            if res is None:                         # every mirror failed: do not hammer them with bigger queries
                failed = True
                break
            found = res
            if len(found) >= 3:
                break
        if len(found) < 1:
            found = self._fallback(pos)
            if found:
                log.warning("hospital lookup %s, using the built-in list (%d near)", "failed" if failed else "found none", len(found))
        if not found:
            return []
        found.sort(key=lambda h: haversine_m(pos[0], pos[1], h["lat"], h["lng"]))
        found = found[:8]
        table = await self.table(pos, [(h["lat"], h["lng"]) for h in found])
        out: List[Hospital] = []
        for i, h in enumerate(found):
            straight = haversine_m(pos[0], pos[1], h["lat"], h["lng"])
            if table and i < len(table) and table[i][0] >= 0:
                road, dur = table[i]
            else:                                   # estimate: roads are ~1.35x longer, 35 km/h in town
                road, dur = straight * 1.35, straight * 1.35 / 9.7
            out.append(Hospital(h["name"], h["lat"], h["lng"], road, dur, h.get("emergency", True)))
        out.sort(key=lambda h: h.dur_s)
        return out

    @staticmethod
    def _fallback(pos: Tuple[float, float]) -> List[Dict[str, Any]]:
        return [dict(h, emergency=True) for h in FALLBACK_HOSPITALS
                if haversine_m(pos[0], pos[1], h["lat"], h["lng"]) <= FALLBACK_MAX_M]

    async def _overpass_cached(self, pos: Tuple[float, float], radius: int) -> Optional[List[Dict[str, Any]]]:
        key = (round(pos[0], 2), round(pos[1], 2), radius)
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_TTL_S:
            return hit[1]
        res = await self._overpass(pos, radius)
        if res is not None:
            self._cache[key] = (time.monotonic(), res)
        return res

    async def _overpass_one(self, url: str, q: str) -> List[Dict[str, Any]]:
        r = await self.client.post(url, data={"data": q}, timeout=httpx.Timeout(OVERPASS_TIMEOUT_S, connect=6.0))
        r.raise_for_status()
        return parse_overpass(r.json())

    async def _overpass(self, pos: Tuple[float, float], radius: int) -> Optional[List[Dict[str, Any]]]:
        """Asks every mirror at once and takes the first good answer. None = all of them failed."""
        q = (f"[out:json][timeout:20];nwr[\"amenity\"=\"hospital\"](around:{radius},{pos[0]:.6f},{pos[1]:.6f});"
             "out center tags 80;")
        tasks = [asyncio.ensure_future(self._overpass_one(u, q)) for u in OVERPASS]
        try:
            for fut in asyncio.as_completed(tasks):
                try:
                    return await fut
                except Exception as exc:  # noqa: BLE001
                    log.warning("Overpass mirror failed: %s %s", type(exc).__name__, exc)
            return None
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
                elif not t.cancelled():
                    t.exception()                    # mark as seen so Python does not log it again


def parse_overpass(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for e in data.get("elements", []):
        tags = e.get("tags") or {}
        name = (tags.get("name:en") or tags.get("name") or "").strip()
        if not name:
            continue
        lat = e.get("lat", (e.get("center") or {}).get("lat"))
        lng = e.get("lon", (e.get("center") or {}).get("lon"))
        if lat is None or lng is None:
            continue
        key = (name.lower(), round(lat, 3), round(lng, 3))
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": name, "lat": float(lat), "lng": float(lng),
                    "emergency": tags.get("emergency") == "yes"})
    return out
