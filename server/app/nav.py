"""Navigation: missions (emergency -> patient -> hospital), route progress, turn instructions,
next traffic light on the route. Pure logic, no sockets and no network: routes and hospital lists
come in from providers.py (called by main.py), so everything here is testable offline."""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .geofence import bearing_deg, haversine_m

ARRIVE_BUTTON_M = 120.0       # the "patient on board" / "handed over" button appears this close
OFF_ROUTE_M = 70.0            # further than this from the route counts as off route
REROUTE_AFTER_S = 6.0         # off route this long -> ask for a new route
REROUTE_MIN_GAP_S = 12.0
ROUTE_RETRY_S = 8.0
LIGHT_ON_ROUTE_M = 45.0       # a light this close to the route line is "on the route"
HOSPITALS_SHOWN = 5

# turn codes shared with the ambulance firmware
T_STRAIGHT, T_LEFT, T_RIGHT, T_SLIGHT_L, T_SLIGHT_R, T_SHARP_L, T_SHARP_R, T_UTURN, T_ROUNDABOUT, T_ARRIVE = range(10)

_MOD = {"left": T_LEFT, "right": T_RIGHT, "slight left": T_SLIGHT_L, "slight right": T_SLIGHT_R,
        "sharp left": T_SHARP_L, "sharp right": T_SHARP_R, "uturn": T_UTURN, "straight": T_STRAIGHT}
_WORDS = {T_STRAIGHT: "Continue straight", T_LEFT: "Turn left", T_RIGHT: "Turn right",
          T_SLIGHT_L: "Bear left", T_SLIGHT_R: "Bear right", T_SHARP_L: "Sharp left",
          T_SHARP_R: "Sharp right", T_UTURN: "Make a U-turn", T_ROUNDABOUT: "Roundabout",
          T_ARRIVE: "Arrive"}
_HEAD = ["north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west"]


def ascii_text(s: Any, limit: int) -> str:
    """The ambulance screen font is ASCII only."""
    s = str(s or "")
    s = s.encode("ascii", "ignore").decode()
    s = re.sub(r"[^\x20-\x7e]", "", s).strip()
    return s[:limit]


# ---------------------------------------------------------------- routes
@dataclass
class Step:
    offset_m: float            # where along the route this manoeuvre happens
    turn: int
    text: str
    street: str


@dataclass
class Route:
    pts: List[Tuple[float, float]]            # (lat, lng)
    cum: List[float]                          # cumulative metres along pts
    dist_m: float
    dur_s: float
    steps: List[Step] = field(default_factory=list)
    approx: bool = False                      # straight line, routing service was unavailable
    lights: Dict[str, Tuple[float, float]] = field(default_factory=dict)   # light id -> (offset, off-route)
    lights_sig: Any = None

    @property
    def length(self) -> float:
        return self.cum[-1] if self.cum else 0.0


def _cumulative(pts: List[Tuple[float, float]]) -> List[float]:
    cum = [0.0]
    for i in range(1, len(pts)):
        cum.append(cum[-1] + haversine_m(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1]))
    return cum


def _step_from_osrm(st: Dict[str, Any]) -> Tuple[int, str]:
    man = st.get("maneuver") or {}
    typ = man.get("type", "")
    mod = man.get("modifier", "")
    if typ == "arrive":
        return T_ARRIVE, "Arrive at destination"
    if typ in ("roundabout", "rotary", "roundabout turn", "exit roundabout", "exit rotary"):
        ex = man.get("exit")
        return T_ROUNDABOUT, f"Roundabout, exit {ex}" if ex else "Roundabout"
    turn = _MOD.get(mod, T_STRAIGHT)
    if typ == "merge":
        return turn, "Merge" + (f" {mod}" if mod and mod != "straight" else "")
    if typ in ("on ramp", "off ramp"):
        return turn, "Take the ramp"
    if typ == "fork":
        return turn, "Keep " + (mod if mod else "straight")
    if typ == "end of road":
        return turn, _WORDS[turn] + " at end of road"
    return turn, _WORDS[turn]


def route_from_osrm(data: Dict[str, Any]) -> Optional[Route]:
    """OSRM /route/v1 response -> Route (None if it holds no usable route)."""
    try:
        r = data["routes"][0]
        pts = [(float(c[1]), float(c[0])) for c in r["geometry"]["coordinates"]]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if len(pts) < 2:
        return None
    cum = _cumulative(pts)
    route = Route(pts=pts, cum=cum, dist_m=float(r.get("distance") or cum[-1]), dur_s=float(r.get("duration") or 0))
    raw_steps = [s for leg in r.get("legs", []) for s in leg.get("steps", [])]
    total = sum(float(s.get("distance") or 0) for s in raw_steps) or cum[-1]
    scale = cum[-1] / total if total > 0 else 1.0
    off = 0.0
    for i, s in enumerate(raw_steps):
        if i > 0:
            turn, text = _step_from_osrm(s)
            insignificant = (s.get("maneuver") or {}).get("type") in ("new name", "notification", "continue", "depart") \
                and turn == T_STRAIGHT
            if not insignificant:
                route.steps.append(Step(off * scale, turn, text, ascii_text(s.get("name"), 24)))
        off += float(s.get("distance") or 0)
    if not route.steps or route.steps[-1].turn != T_ARRIVE:
        route.steps.append(Step(cum[-1], T_ARRIVE, "Arrive at destination", ""))
    return route


def straight_route(a: Tuple[float, float], b: Tuple[float, float]) -> Route:
    d = haversine_m(a[0], a[1], b[0], b[1])
    r = Route(pts=[a, b], cum=[0.0, d], dist_m=d, dur_s=d / 8.0, approx=True)
    r.steps = [Step(d, T_ARRIVE, "Arrive at destination", "")]
    return r


def _local(lat0: float):
    return 111320.0 * math.cos(math.radians(lat0)), 110540.0


def project(route: Route, lat: float, lng: float, hint: int = 0) -> Tuple[float, float, int]:
    """Nearest point on the route: (metres along the route, metres off it, segment index)."""
    kx, ky = _local(lat)
    pts, cum = route.pts, route.cum
    n = len(pts)

    def scan(lo: int, hi: int) -> Tuple[float, float, int]:
        best = (0.0, 1e12, lo)
        for i in range(lo, hi):
            ax, ay = (pts[i][1] - lng) * kx, (pts[i][0] - lat) * ky
            bx, by = (pts[i + 1][1] - lng) * kx, (pts[i + 1][0] - lat) * ky
            dx, dy = bx - ax, by - ay
            seg2 = dx * dx + dy * dy
            t = 0.0 if seg2 <= 1e-9 else max(0.0, min(1.0, -(ax * dx + ay * dy) / seg2))
            px, py = ax + t * dx, ay + t * dy
            d = math.hypot(px, py)
            if d < best[1]:
                best = (cum[i] + t * (cum[i + 1] - cum[i]), d, i)
        return best

    lo, hi = max(0, hint - 3), min(n - 1, hint + 80)
    best = scan(lo, hi) if hi > lo else (0.0, 1e12, 0)
    if best[1] > OFF_ROUTE_M and (lo > 0 or hi < n - 1):
        full = scan(0, n - 1)
        if full[1] < best[1]:
            best = full
    return best


def point_at(route: Route, offset: float) -> Tuple[float, float]:
    offset = max(0.0, min(route.length, offset))
    cum = route.cum
    lo, hi = 0, len(cum) - 1
    while lo < hi - 1:
        mid = (lo + hi) // 2
        if cum[mid] <= offset:
            lo = mid
        else:
            hi = mid
    seg = cum[hi] - cum[lo]
    t = 0.0 if seg <= 0 else (offset - cum[lo]) / seg
    return (route.pts[lo][0] + t * (route.pts[hi][0] - route.pts[lo][0]),
            route.pts[lo][1] + t * (route.pts[hi][1] - route.pts[lo][1]))


def next_manoeuvre(route: Route, progress: float) -> Step:
    for s in route.steps:
        if s.offset_m > progress + 3:
            return s
    return route.steps[-1]


def compute_lights_on_route(route: Route, lights: List[Tuple[str, float, float]]) -> None:
    route.lights = {}
    for lid, la, ln in lights:
        offset, off, _ = _full_project(route, la, ln)
        if off <= LIGHT_ON_ROUTE_M:
            route.lights[lid] = (offset, off)


def _full_project(route: Route, lat: float, lng: float) -> Tuple[float, float, int]:
    return project(route, lat, lng, hint=-100000)   # hint far below 0 => window is empty => full scan below


def downsample(pts: List[Tuple[float, float]], limit: int = 400) -> List[List[float]]:
    if len(pts) <= limit:
        return [[round(a, 6), round(b, 6)] for a, b in pts]
    step = (len(pts) - 1) / (limit - 1)
    idx = sorted({int(round(i * step)) for i in range(limit)} | {len(pts) - 1})
    return [[round(pts[i][0], 6), round(pts[i][1], 6)] for i in idx]


# ---------------------------------------------------------------- missions
@dataclass
class Hospital:
    name: str
    lat: float
    lng: float
    road_m: float
    dur_s: float
    emergency: bool = False


@dataclass
class Mission:
    id: str
    amb_id: str
    label: str
    patient: Tuple[float, float]
    phase: str = "to_patient"                  # to_patient | choose_hospital | to_hospital
    dest: Optional[Tuple[float, float]] = None
    dest_name: str = "Patient"
    route: Optional[Route] = None
    rev: int = 1                               # bumps whenever the route or phase changes (HQ refetches the line)
    hospitals: List[Hospital] = field(default_factory=list)
    hosp_state: str = "idle"                   # idle | loading | ready | error
    chosen: Optional[Hospital] = None
    created: float = field(default_factory=time.time)
    # progress along the route
    progress_m: float = 0.0
    off_m: float = 0.0
    seg: int = 0
    off_since: Optional[float] = None
    last_route_try: float = 0.0
    routing: bool = False
    route_fail: int = 0
    heading: float = 0.0


class Missions:
    """All active missions, one per ambulance."""
    def __init__(self, hub) -> None:
        self.hub = hub
        self.by_amb: Dict[str, Mission] = {}
        self.n = 0

    # ----- life cycle
    def create(self, amb_id: str, lat: float, lng: float, label: str) -> Mission:
        amb = self.hub.ambulances.get(amb_id)
        if amb is None:
            raise KeyError("unknown ambulance")
        if not amb.approved:
            raise PermissionError("ambulance is not approved")
        old = self.by_amb.get(amb_id)
        if old is not None:
            self.hub.log("mission", f"{old.label}: replaced by a new emergency for {self.hub._amb_label(amb_id)}")
        self.n += 1
        m = Mission(id=f"m{self.n}", amb_id=amb_id, label=ascii_text(label, 30) or "Emergency",
                    patient=(lat, lng), dest=(lat, lng), dest_name="Patient")
        self.by_amb[amb_id] = m
        self.hub.log("mission", f"Emergency \"{m.label}\" assigned to {self.hub._amb_label(amb_id)}")
        return m

    def cancel(self, amb_id: str) -> bool:
        m = self.by_amb.pop(amb_id, None)
        if m:
            self.hub.log("mission", f"Emergency \"{m.label}\" cancelled")
        return m is not None

    def pickup(self, amb_id: str) -> Optional[Mission]:
        m = self.by_amb.get(amb_id)
        if m is None or m.phase != "to_patient":
            return m
        m.phase = "choose_hospital"
        m.route = None
        m.dest = None
        m.hospitals = []
        m.hosp_state = "loading"
        m.rev += 1
        self.hub.log("mission", f"{self.hub._amb_label(amb_id)} has the patient, choosing a hospital")
        return m

    def set_hospitals(self, amb_id: str, hospitals: List[Hospital], error: bool = False) -> None:
        m = self.by_amb.get(amb_id)
        if m is None or m.phase != "choose_hospital":
            return
        m.hospitals = hospitals[:HOSPITALS_SHOWN]
        m.hosp_state = "error" if error or not hospitals else "ready"
        m.rev += 1

    def choose(self, amb_id: str, index: int) -> Optional[Mission]:
        m = self.by_amb.get(amb_id)
        if m is None or m.phase != "choose_hospital" or not (0 <= index < len(m.hospitals)):
            return None
        h = m.hospitals[index]
        m.chosen = h
        m.phase = "to_hospital"
        m.dest = (h.lat, h.lng)
        m.dest_name = ascii_text(h.name, 30) or "Hospital"
        m.route = None
        m.progress_m = 0.0
        m.seg = 0
        m.last_route_try = 0.0
        m.rev += 1
        self.hub.log("mission", f"{self.hub._amb_label(amb_id)} heading to {h.name}")
        return m

    def complete(self, amb_id: str) -> bool:
        m = self.by_amb.pop(amb_id, None)
        if m is None:
            return False
        if m.phase == "to_hospital":
            self.hub.log("mission", f"{self.hub._amb_label(amb_id)} handed the patient over at {m.dest_name}")
        else:
            self.hub.log("mission", f"Emergency \"{m.label}\" closed")
        return True

    def drop_ambulance(self, amb_id: str) -> None:
        self.by_amb.pop(amb_id, None)

    # ----- routing hooks (main.py does the network part)
    def needs_route(self, m: Mission, now: float) -> bool:
        amb = self.hub.ambulances.get(m.amb_id)
        if m.routing or m.dest is None or amb is None or amb.lat is None or amb.lng is None:
            return False
        if m.route is None:
            return now - m.last_route_try >= (ROUTE_RETRY_S if m.last_route_try else 0.0)
        if m.route.approx and now - m.last_route_try >= 20.0:      # try again for a real road route
            return True
        if m.off_since is not None and now - m.off_since >= REROUTE_AFTER_S \
                and now - m.last_route_try >= REROUTE_MIN_GAP_S:
            return True
        return False

    def apply_route(self, m: Mission, route: Optional[Route], now: float) -> None:
        m.routing = False
        m.last_route_try = now
        if route is None:
            m.route_fail += 1
            return                                          # an existing (approximate) route stays
        m.route = route
        m.route_fail = 0
        m.progress_m = 0.0
        m.seg = 0
        m.off_since = None
        m.rev += 1
        self._light_scan(m)

    # ----- progress, called after every accepted position
    def track(self, amb_id: str, now: float) -> None:
        m = self.by_amb.get(amb_id)
        amb = self.hub.ambulances.get(amb_id)
        if m is None or m.route is None or amb is None or amb.lat is None:
            return
        prog, off, seg = project(m.route, amb.lat, amb.lng, m.seg)
        m.progress_m, m.off_m, m.seg = prog, off, seg
        # a Wi-Fi or hand-placed position is too rough to decide the unit left the route
        if off > OFF_ROUTE_M and not m.route.approx and amb.pos_src in ("gps", ""):
            if m.off_since is None:
                m.off_since = now
        else:
            m.off_since = None
        ahead = point_at(m.route, prog + 60)
        here = point_at(m.route, prog)
        if haversine_m(here[0], here[1], ahead[0], ahead[1]) > 5:
            m.heading = bearing_deg(here[0], here[1], ahead[0], ahead[1])

    def _lights_signature(self) -> Tuple:
        return tuple(sorted((l.id, round(l.lat, 6), round(l.lng, 6)) for l in self.hub.lights.values() if l.placed))

    def _light_scan(self, m: Mission) -> None:
        if m.route is None:
            return
        sig = self._lights_signature()
        if m.route.lights_sig == sig:
            return
        compute_lights_on_route(m.route, [(l.id, l.lat, l.lng) for l in self.hub.lights.values() if l.placed])
        m.route.lights_sig = sig

    # ----- views
    def next_light(self, m: Mission) -> Optional[Dict[str, Any]]:
        if m.route is None:
            return None
        self._light_scan(m)
        best = None
        for lid, (offset, _off) in m.route.lights.items():
            d = offset - m.progress_m
            if d >= -15 and (best is None or d < best[0]):
                best = (d, lid)
        if best is not None:
            l = self.hub.lights.get(best[1])
            if l is not None:
                return {"id": l.id, "name": ascii_text(l.name or l.id, 22), "m": max(0, round(best[0])),
                        "on_route": True, "state": l.lamp or "off",
                        "mode": (self.hub.command_for(l)["mode"])}
        # nothing on the route: nearest light overall, straight line
        amb = self.hub.ambulances.get(m.amb_id)
        if amb is None or amb.lat is None:
            return None
        near = None
        for l in self.hub.lights.values():
            if not l.placed:
                continue
            d = haversine_m(amb.lat, amb.lng, l.lat, l.lng)
            if near is None or d < near[0]:
                near = (d, l)
        if near is None:
            return None
        l = near[1]
        return {"id": l.id, "name": ascii_text(l.name or l.id, 22), "m": round(near[0]), "on_route": False,
                "state": l.lamp or "off", "mode": self.hub.command_for(l)["mode"]}

    def remaining(self, m: Mission) -> Optional[Tuple[float, float]]:
        if m.route is None:
            return None
        rem = max(0.0, m.route.length - m.progress_m)
        frac = rem / m.route.length if m.route.length > 0 else 0.0
        return rem, m.route.dur_s * frac

    def map_rev(self, m: Mission) -> int:
        """Changes whenever the picture on the ambulance screen should be redrawn."""
        amb = self.hub.ambulances.get(m.amb_id)
        lamps = tuple(sorted((l.id, l.lamp or "") for l in self.hub.lights.values() if l.placed))
        pos = (round((amb.lat or 0) * 25000), round((amb.lng or 0) * 25000)) if amb else (0, 0)
        return hash((m.id, m.rev, m.phase, pos, int(m.heading // 12), lamps)) & 0x7FFFFFFF

    def free_map_rev(self, amb_id: str) -> int:
        """Same idea as map_rev, for an ambulance with no job (a pin on the map): changes when the picture should be redrawn."""
        amb = self.hub.ambulances.get(amb_id)
        if amb is None:
            return 0
        lamps = tuple(sorted((l.id, l.lamp or "", round(l.radius_m)) for l in self.hub.lights.values() if l.placed))
        pos = (round((amb.lat or 0) * 25000), round((amb.lng or 0) * 25000))
        return hash((amb_id, pos, lamps)) & 0x7FFFFFFF

    def device_view(self, amb_id: str, now: float) -> Optional[Dict[str, Any]]:
        m = self.by_amb.get(amb_id)
        if m is None:
            return None
        v: Dict[str, Any] = {"phase": m.phase, "label": m.label, "dest": m.dest_name,
                             "map_rev": self.map_rev(m), "rev": m.rev}
        if m.phase == "choose_hospital":
            v["hs"] = m.hosp_state
            v["hospitals"] = [{"i": i, "n": ascii_text(h.name, 28), "m": round(h.road_m), "s": round(h.dur_s)}
                              for i, h in enumerate(m.hospitals)]
            return v
        r = self.remaining(m)
        if r is None:
            v["wait"] = "route"                       # no route yet
            return v
        rem, eta = r
        step = next_manoeuvre(m.route, m.progress_m)
        v.update({"rem_m": round(rem), "eta_s": round(eta),
                  "turn": step.turn, "turn_m": max(0, round(step.offset_m - m.progress_m)),
                  "text": step.text, "street": step.street,
                  "arrive": rem <= ARRIVE_BUTTON_M, "approx": m.route.approx,
                  "off": m.off_since is not None, "light": self.next_light(m)})
        return v

    def hq_view(self, amb_id: str) -> Optional[Dict[str, Any]]:
        m = self.by_amb.get(amb_id)
        if m is None:
            return None
        r = self.remaining(m)
        return {"id": m.id, "label": m.label, "phase": m.phase, "rev": m.rev,
                "patient": {"lat": m.patient[0], "lng": m.patient[1]},
                "dest": m.dest_name, "dest_pos": None if m.dest is None else {"lat": m.dest[0], "lng": m.dest[1]},
                "rem_m": None if r is None else round(r[0]), "eta_s": None if r is None else round(r[1]),
                "off": m.off_since is not None, "approx": bool(m.route and m.route.approx),
                "hs": m.hosp_state,
                "hospitals": [{"i": i, "name": h.name, "m": round(h.road_m), "s": round(h.dur_s),
                               "lat": h.lat, "lng": h.lng} for i, h in enumerate(m.hospitals)],
                "light": self.next_light(m) if m.route else None}
