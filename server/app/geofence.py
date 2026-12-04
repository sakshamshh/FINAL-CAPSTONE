"""Geofence engine: decides, per ambulance and per light, whether the light
should give priority. Pure logic, no I/O, so it can be unit tested.

Rules
-----
* Bad GPS fixes are rejected (no fix, too few satellites, high HDOP, glitch jumps).
* Zone radius = max(light radius, speed * LEAD_S), capped at MAX_RADIUS_M.
* ENTER a zone only when inside the radius, moving, and heading toward the light.
* STAY active (hysteresis) until the ambulance leaves the wider exit radius or
  has clearly passed the light. A stopped ambulance already inside stays active.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional

EARTH_R = 6371000.0

LEAD_S = 14.0              # look-ahead time used to widen the zone at speed (14 s: simulation shows late greens ~0.2%, was 10 s / ~1.8%)
MAX_RADIUS_M = 300.0
EXIT_FACTOR = 1.25         # exit radius = radius * EXIT_FACTOR + EXIT_PAD_M
EXIT_PAD_M = 10.0
PASS_MARGIN_M = 15.0       # moved this much farther than the closest point = passed
PASS_MIN_DIST_M = 25.0
ENTER_MIN_SPEED_MS = 0.8   # ~3 km/h; below this we consider the unit stationary
COURSE_MIN_SPEED_MS = 1.0  # GPS course is noise below this speed
MIN_MOVE_M = 4.0           # movement needed before a derived course is trusted
MAX_SPEED_MS = 70.0        # ~250 km/h; faster implied jumps are GPS glitches
MIN_JUMP_DT_S = 0.5
NAV_MIN_SATS = 3         # navigation tolerates a weaker fix than a light trigger does
NAV_MAX_HDOP = 15.0
MAX_HDOP = 6.0
MIN_SATS = 4


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(min(1.0, math.sqrt(a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def angle_diff(a: float, b: float) -> float:
    d = abs(a - b) % 360.0
    return 360.0 - d if d > 180.0 else d


@dataclass
class Fix:
    lat: float
    lng: float
    ts: float                          # seconds (monotonic or epoch, just consistent)
    speed_ms: Optional[float] = None
    course: Optional[float] = None
    sats: Optional[int] = None
    hdop: Optional[float] = None
    valid: bool = True                 # device-reported "has a fix"


@dataclass
class LightRef:
    id: str
    lat: float
    lng: float
    radius_m: float = 50.0


@dataclass
class Eval:
    light_id: str
    dist_m: float
    radius_m: float
    active: bool
    approaching: Optional[bool]


@dataclass
class _Zone:
    min_dist: float


@dataclass
class Track:
    last: Optional[Fix] = None
    anchor: Optional[Fix] = None       # last point we derived a course from
    derived_course: Optional[float] = None
    speed_ms: float = 0.0
    course: Optional[float] = None
    zones: Dict[str, _Zone] = field(default_factory=dict)
    rejected: int = 0
    reject_reason: str = ""


def reject_reason(fix: Fix, last: Optional[Fix], min_sats: int = MIN_SATS, max_hdop: float = MAX_HDOP) -> str:
    if not fix.valid:
        return "no_fix"
    if not (-90 <= fix.lat <= 90 and -180 <= fix.lng <= 180):
        return "out_of_range"
    if abs(fix.lat) < 1e-6 and abs(fix.lng) < 1e-6:
        return "null_island"
    if fix.sats is not None and fix.sats < min_sats:
        return "few_sats"
    if fix.hdop is not None and fix.hdop > max_hdop:
        return "high_hdop"
    if last is not None:
        dt = fix.ts - last.ts
        if dt >= MIN_JUMP_DT_S:     # posts bunched by network delay say nothing about speed
            if haversine_m(last.lat, last.lng, fix.lat, fix.lng) / dt > MAX_SPEED_MS:
                return "jump"
    return ""


class Geofence:
    def __init__(self) -> None:
        self.tracks: Dict[str, Track] = {}

    def track(self, amb_id: str) -> Track:
        return self.tracks.setdefault(amb_id, Track())

    def forget(self, amb_id: str) -> None:
        self.tracks.pop(amb_id, None)

    def pin_update(self, amb_id: str, lat: float, lng: float, lights: List[LightRef]) -> List[Eval]:
        """HQ pinned the ambulance by hand: a light is in priority while the pin is inside its radius.
        A pin has no speed or direction, so the strict GPS rules (moving, approaching) do not apply."""
        t = self.track(amb_id)
        out: List[Eval] = []
        seen = set()
        for lt in lights:
            seen.add(lt.id)
            d = haversine_m(lat, lng, lt.lat, lt.lng)
            if d <= lt.radius_m:
                z = t.zones.get(lt.id)
                if z is None:
                    t.zones[lt.id] = _Zone(min_dist=d)
                else:
                    z.min_dist = min(z.min_dist, d)
            else:
                t.zones.pop(lt.id, None)
            out.append(Eval(lt.id, d, lt.radius_m, lt.id in t.zones, None))
        for gone in [k for k in t.zones if k not in seen]:
            del t.zones[gone]
        t.last = None                       # the next real fix must not be jump-checked against a hand-placed point
        t.anchor = None
        t.derived_course = None
        t.speed_ms = 0.0
        t.course = None
        return out

    def release_all(self, amb_id: str) -> None:
        t = self.tracks.get(amb_id)
        if t:
            t.zones.clear()

    def active_lights(self, amb_id: str) -> List[str]:
        t = self.tracks.get(amb_id)
        return list(t.zones) if t else []

    def update(self, amb_id: str, fix: Fix, lights: List[LightRef]) -> Optional[List[Eval]]:
        """Feed one fix. Returns per-light evaluations, or None if the fix was rejected."""
        t = self.track(amb_id)
        why = reject_reason(fix, t.last)
        if why:
            t.rejected += 1
            t.reject_reason = why
            return None
        t.reject_reason = ""

        # speed
        speed = fix.speed_ms
        if speed is None and t.last is not None:
            dt = fix.ts - t.last.ts
            if 0.2 < dt < 15.0:
                speed = haversine_m(t.last.lat, t.last.lng, fix.lat, fix.lng) / dt
        t.speed_ms = max(0.0, speed or 0.0)

        # course
        if t.anchor is None:
            t.anchor = fix
        else:
            moved = haversine_m(t.anchor.lat, t.anchor.lng, fix.lat, fix.lng)
            if moved >= MIN_MOVE_M:
                t.derived_course = bearing_deg(t.anchor.lat, t.anchor.lng, fix.lat, fix.lng)
                t.anchor = fix
        if fix.course is not None and t.speed_ms >= COURSE_MIN_SPEED_MS:
            t.course = fix.course % 360.0
        else:
            t.course = t.derived_course if t.speed_ms >= ENTER_MIN_SPEED_MS else None

        moving = t.speed_ms >= ENTER_MIN_SPEED_MS
        out: List[Eval] = []
        seen = set()
        for lt in lights:
            seen.add(lt.id)
            d = haversine_m(fix.lat, fix.lng, lt.lat, lt.lng)
            radius = min(MAX_RADIUS_M, max(lt.radius_m, t.speed_ms * LEAD_S))
            approaching: Optional[bool] = None
            if t.course is not None:
                approaching = angle_diff(t.course, bearing_deg(fix.lat, fix.lng, lt.lat, lt.lng)) <= 90.0

            zone = t.zones.get(lt.id)
            if zone is None:
                if d <= radius and moving and approaching is True:
                    t.zones[lt.id] = _Zone(min_dist=d)
            else:
                zone.min_dist = min(zone.min_dist, d)
                exit_r = radius * EXIT_FACTOR + EXIT_PAD_M
                passed = d > max(PASS_MIN_DIST_M, zone.min_dist + PASS_MARGIN_M)
                if d > exit_r or passed:
                    del t.zones[lt.id]
            out.append(Eval(lt.id, d, radius, lt.id in t.zones, approaching))

        for gone in [k for k in t.zones if k not in seen]:   # light was deleted
            del t.zones[gone]
        t.last = fix
        return out
