"""Outside services, all free and keyless: OSRM (routes), Overpass (hospitals from OpenStreetMap).
Each call has a short timeout and falls back, so a slow service never blocks the ambulance.
Tests replace `providers` in main.py with a fake that has the same three methods."""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .geofence import haversine_m
from .nav import Hospital, Route, route_from_osrm

log = logging.getLogger("providers")

UA = "AmbulancePriorityCapstone/1.0 (student project, github.com/sakshamshh/FINAL-CAPSTONE)"
OSRM = os.getenv("OSRM_URL", "https://router.project-osrm.org").rstrip("/")
OVERPASS = [u.strip() for u in os.getenv(
    "OVERPASS_URLS", "https://overpass-api.de/api/interpreter,https://overpass.kumi.systems/api/interpreter"
).split(",") if u.strip()]


class Providers:
    def __init__(self) -> None:
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0), headers={"User-Agent": UA})

    async def close(self) -> None:
        await self.client.aclose()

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
        for radius in (6000, 15000, 30000):
            found = await self._overpass(pos, radius)
            if len(found) >= 3:
                break
        if not found:
            return []
        found.sort(key=lambda h: haversine_m(pos[0], pos[1], h["lat"], h["lng"]))
        found = found[:8]
        table = await self.table(pos, [(h["lat"], h["lng"]) for h in found])
        out: List[Hospital] = []
        for i, h in enumerate(found):
            straight = haversine_m(pos[0], pos[1], h["lat"], h["lng"])
            if table and table[i][0] >= 0:
                road, dur = table[i]
            else:                                   # estimate: roads are ~1.35x longer, 35 km/h in town
                road, dur = straight * 1.35, straight * 1.35 / 9.7
            out.append(Hospital(h["name"], h["lat"], h["lng"], road, dur, h["emergency"]))
        out.sort(key=lambda h: h.dur_s)
        return out

    async def _overpass(self, pos: Tuple[float, float], radius: int) -> List[Dict[str, Any]]:
        q = ("[out:json][timeout:12];(" +
             "".join(f'{k}["amenity"="hospital"](around:{radius},{pos[0]:.6f},{pos[1]:.6f});' for k in ("node", "way", "relation")) +
             ");out center tags 60;")
        for url in OVERPASS:
            try:
                r = await self.client.post(url, data={"data": q})
                r.raise_for_status()
                return parse_overpass(r.json())
            except Exception as exc:  # noqa: BLE001
                log.warning("Overpass %s failed: %s", url, exc)
        return []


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
