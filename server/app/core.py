"""In-memory system state and the decision logic. No FastAPI, no sockets:
main.py handles transport, this module decides what each light should do."""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .geofence import NAV_MAX_HDOP, NAV_MIN_SATS, Eval, Fix, Geofence, LightRef, reject_reason
from .geofence import bearing_deg, haversine_m
from .nav import Missions, point_at

STALE_S = 10.0            # ambulance with no post for this long is released
GPS_FRESH_S = 8.0         # a GPS position this young beats Wi-Fi and manual ones
WIFI_FRESH_S = 45.0       # a Wi-Fi position this young is still used
LIGHT_STALE_S = 20.0      # light with no status for this long is shown offline
YELLOW_CLEAR_S = 4.0      # manual green -> red always passes through yellow for this long
DEMO_SPEED_KMH = 40.0     # default speed of an HQ demo drive
OVERRIDE_MODES = {"normal", "red", "yellow", "green", "off"}


@dataclass
class Ambulance:
    id: str
    name: str = ""
    vehicle: str = ""
    approved: bool = False
    lat: Optional[float] = None
    lng: Optional[float] = None
    speed_ms: float = 0.0
    course: Optional[float] = None
    sats: Optional[int] = None
    hdop: Optional[float] = None
    fix: bool = False
    reject_reason: str = ""
    last_seen: Optional[float] = None       # monotonic, any post
    last_good: Optional[float] = None       # monotonic, last post with an accepted fix
    last_persist: float = 0.0
    fw: str = ""
    last_nav: Any = None                    # last Fix good enough for navigation (weaker than a light trigger)
    # where lat/lng came from: gps, wifi, manual (pinned by HQ), last (old, nothing newer). Only gps may move a light.
    pos_src: str = ""
    pos_acc: Optional[float] = None         # metres, when known
    pos_ts: float = 0.0                     # monotonic time lat/lng was last set
    wifi_fix: Any = None                    # (lat, lng, acc_m, ts)
    wifi_state: str = ""                    # "", off, no_aps, not_found, error, ok
    manual: Any = None                      # (lat, lng, ts), cleared when GPS takes over
    sim: Any = None                         # demo drive: dict(speed_ms, offset, sig, t), HQ moves the unit along its route


@dataclass
class Light:
    id: str
    name: str = ""
    lat: Optional[float] = None
    lng: Optional[float] = None
    radius_m: float = 50.0
    override: Optional[str] = None          # None = automatic
    ws: Any = None                          # live WebSocket, set by main.py
    lamp: Optional[str] = None              # last lamp reported by the device
    reported_mode: Optional[str] = None
    rssi: Optional[int] = None
    fw: str = ""
    last_status: Optional[float] = None     # monotonic
    last_cmd: Optional[Dict[str, Any]] = None
    hold_until: Optional[float] = None      # monotonic; the manual hold ends by itself at this time
    pending: Optional[tuple] = None         # (mode, monotonic time): the step after the yellow clearance

    @property
    def placed(self) -> bool:
        return self.lat is not None and self.lng is not None


class Hub:
    def __init__(self) -> None:
        self.ambulances: Dict[str, Ambulance] = {}
        self.lights: Dict[str, Light] = {}
        self.geo = Geofence()
        self.evals: Dict[str, Dict[str, Eval]] = {}   # amb_id -> light_id -> Eval
        self.seq = 0
        self.events: deque = deque(maxlen=80)          # activity feed shown on the HQ page
        self.missions = Missions(self)                 # emergencies being navigated to

    # ---------- activity feed ----------
    def log(self, kind: str, text: str) -> None:
        self.events.append({"t": round(time.time(), 1), "kind": kind, "text": text})

    def _amb_label(self, amb_id: str) -> str:
        a = self.ambulances.get(amb_id)
        return (a.name or a.id) if a else amb_id

    def _light_label(self, light_id: str) -> str:
        l = self.lights.get(light_id)
        return (l.name or l.id) if l else light_id

    # ---------- ambulances ----------
    def register_ambulance(self, amb_id: str, name: str = "", vehicle: str = "") -> Ambulance:
        amb = self.ambulances.get(amb_id)
        if amb is None:
            amb = Ambulance(id=amb_id, name=name or amb_id, vehicle=vehicle)
            self.ambulances[amb_id] = amb
            self.log("unit", f"{amb.name} connected, waiting for approval")
        else:
            if name:
                amb.name = name
            if vehicle:
                amb.vehicle = vehicle
        return amb

    def set_approved(self, amb_id: str, approved: bool) -> Optional[Ambulance]:
        amb = self.ambulances.get(amb_id)
        if amb is None:
            return None
        if amb.approved != approved:
            self.log("unit", f"{amb.name or amb.id} {'approved' if approved else 'revoked'}")
        amb.approved = approved
        if not approved:
            amb.sim = None
            self.geo.release_all(amb_id)
            self.evals.pop(amb_id, None)
            if self.missions.by_amb.get(amb_id):
                self.missions.cancel(amb_id)
        return amb

    def remove_ambulance(self, amb_id: str) -> bool:
        gone = self.ambulances.pop(amb_id, None)
        if gone is None:
            return False
        gone.sim = None
        self.log("unit", f"{gone.name or gone.id} removed")
        self.missions.drop_ambulance(amb_id)
        self.geo.forget(amb_id)
        self.evals.pop(amb_id, None)
        return True

    def post_location(self, amb_id: str, lat: float, lng: float, speed_kmh: Optional[float],
                      course: Optional[float], sats: Optional[int], hdop: Optional[float],
                      fix: bool, now: Optional[float] = None, fw: str = "") -> Dict[str, Any]:
        now = time.monotonic() if now is None else now
        amb = self.register_ambulance(amb_id)
        amb.last_seen = now
        amb.fix = bool(fix)
        amb.sats = sats
        amb.hdop = hdop
        amb.fw = fw

        accepted = False
        nav_ok = False                      # position usable for navigation and the map
        reason = ""
        if not amb.approved:
            reason = "pending_approval"
        else:
            f = Fix(lat=lat, lng=lng, ts=now,
                    speed_ms=None if speed_kmh is None else max(0.0, speed_kmh) / 3.6,
                    course=course, sats=sats, hdop=hdop, valid=bool(fix))
            refs = [LightRef(l.id, l.lat, l.lng, l.radius_m) for l in self.lights.values() if l.placed]
            before = set(self.geo.active_lights(amb_id))
            result = self.geo.update(amb_id, f, refs)
            tr = self.geo.track(amb_id)
            if result is None:
                reason = tr.reject_reason
                # a bad fix must not hold a light green forever; STALE_S will release it.
                # A weak one (3 satellites, poor HDOP) still moves the map dot and navigation, never a light.
                if reason in ("few_sats", "high_hdop") and not reject_reason(f, amb.last_nav, NAV_MIN_SATS, NAV_MAX_HDOP):
                    nav_ok = True
                    amb.last_nav = f
            else:
                accepted = True
                nav_ok = True
                amb.last_nav = f
                amb.last_good = now
                self.evals[amb_id] = {e.light_id: e for e in result}
                amb.speed_ms = tr.speed_ms
                amb.course = tr.course
                after = set(self.geo.active_lights(amb_id))
                for lid in sorted(after - before):
                    self.log("zone", f"{self._amb_label(amb_id)} entered {self._light_label(lid)}: priority on")
                for lid in sorted(before - after):
                    self.log("zone", f"{self._amb_label(amb_id)} passed {self._light_label(lid)}: back to normal")
        amb.reject_reason = reason
        # map position: pending units always, approved units only when the fix was accepted
        if fix and (nav_ok or not amb.approved) and not (abs(lat) < 1e-6 and abs(lng) < 1e-6):
            amb.lat, amb.lng = lat, lng
            amb.pos_src, amb.pos_acc, amb.pos_ts = "gps", (None if hdop is None else round(hdop * 5.0, 1)), now
            amb.manual = None                       # real GPS is back: a hand-placed pin is no longer needed
        else:
            self._fallback_position(amb, now)
        return {"approved": amb.approved, "accepted": accepted, "nav_ok": nav_ok, "reason": reason,
                "nearest": self.nearest(amb_id), "pos": self.pos_view(amb)}


    # ---------- demo drive ----------
    # HQ drives the ambulance along its mission route and feeds the positions through the normal
    # GPS path, so the geofence, the lights, the map and the ambulance screen all behave as on a real drive.
    # It is a demonstration aid: HQ and the ambulance screen label it as a demo drive.
    def start_demo(self, amb_id: str, speed_kmh: float = DEMO_SPEED_KMH,
                   now: Optional[float] = None) -> Optional[Ambulance]:
        now = time.monotonic() if now is None else now
        amb = self.ambulances.get(amb_id)
        if amb is None:
            return None
        if not amb.approved:
            raise PermissionError("approve the ambulance first")
        m = self.missions.by_amb.get(amb_id)
        if m is None or m.route is None:
            raise LookupError("send an emergency first, so there is a route to drive")
        self.geo.forget(amb_id)                          # no "jump" from wherever the unit was before
        amb.sim = {"speed_ms": max(1.0, speed_kmh / 3.6), "offset": float(m.progress_m),
                   "sig": (m.id, m.rev), "t": now}
        self.log("info", f"Demo drive started for {self._amb_label(amb_id)} at {round(speed_kmh)} km/h")
        self.sim_step(amb_id, 0.0, now)
        return amb

    def stop_demo(self, amb_id: str, note: str = "Demo drive stopped") -> bool:
        amb = self.ambulances.get(amb_id)
        if amb is None or amb.sim is None:
            return False
        amb.sim = None
        if amb.pos_src == "demo":
            amb.pos_src = "last"
        self.geo.release_all(amb_id)
        self.evals.pop(amb_id, None)
        self.log("info", f"{note}: {self._amb_label(amb_id)}")
        return True

    def sim_step(self, amb_id: str, dt: float, now: float) -> bool:
        amb = self.ambulances.get(amb_id)
        if amb is None or amb.sim is None:
            return False
        s = amb.sim
        m = self.missions.by_amb.get(amb_id)
        if m is None or not amb.approved:
            self.stop_demo(amb_id, "Demo drive ended")
            return True
        r = m.route
        if r is None:
            return False                                 # waiting for the next route
        if s["sig"] != (m.id, m.rev):                    # new route (next leg): start at its beginning
            s["sig"] = (m.id, m.rev)
            s["offset"] = 0.0
        s["offset"] = min(r.length, s["offset"] + s["speed_ms"] * max(0.0, dt))
        lat, lng = point_at(r, s["offset"])
        ahead = point_at(r, min(r.length, s["offset"] + 15.0))
        course = amb.course
        if haversine_m(lat, lng, ahead[0], ahead[1]) > 3.0:
            course = bearing_deg(lat, lng, ahead[0], ahead[1])
        moving = s["offset"] < r.length - 0.5
        self.post_location(amb_id, lat, lng, s["speed_ms"] * 3.6 if moving else 0.0, course, 10, 0.8, True, now=now)
        amb.pos_src, amb.pos_acc, amb.pos_ts = "demo", 5.0, now
        self.missions.track(amb_id, now)
        return True

    def sim_tick(self, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        moved = False
        for amb_id, amb in list(self.ambulances.items()):
            if amb.sim is None:
                continue
            dt = min(2.5, max(0.0, now - amb.sim["t"]))
            amb.sim["t"] = now
            moved = self.sim_step(amb_id, dt, now) or moved
        return moved

    def touch_device(self, amb_id: str, fw: str = "", now: Optional[float] = None) -> Dict[str, Any]:
        """A real device post while a demo drive is on: keep it online, ignore its own position."""
        now = time.monotonic() if now is None else now
        amb = self.register_ambulance(amb_id)
        amb.last_seen = now
        amb.fw = fw or amb.fw
        return {"approved": amb.approved, "accepted": True, "nav_ok": True, "reason": "",
                "nearest": self.nearest(amb_id), "pos": self.pos_view(amb)}

    # ---------- position when GPS cannot provide one ----------
    # Order: fresh GPS, then a pin placed by HQ, then Wi-Fi positioning, then the last known place.
    # Wi-Fi and manual positions only feed the map and navigation. They never reach the geofence,
    # so they cannot turn a light green.
    @staticmethod
    def _gps_fresh(amb: Ambulance, now: float) -> bool:
        return amb.pos_src == "gps" and now - amb.pos_ts <= GPS_FRESH_S

    def _fallback_position(self, amb: Ambulance, now: float) -> bool:
        if self._gps_fresh(amb, now):
            return False
        if amb.manual is not None:
            lat, lng, _ts = amb.manual
            return self._apply_pos(amb, lat, lng, 0.0, "manual", now)
        if amb.wifi_fix is not None and now - amb.wifi_fix[3] <= WIFI_FRESH_S:
            lat, lng, acc, _ts = amb.wifi_fix
            return self._apply_pos(amb, lat, lng, acc, "wifi", now)
        if amb.lat is not None and amb.pos_src != "last":
            amb.pos_src = "last"
            return True
        return False

    @staticmethod
    def _apply_pos(amb: Ambulance, lat: float, lng: float, acc: float, src: str, now: float) -> bool:
        changed = amb.pos_src != src or amb.lat != lat or amb.lng != lng
        amb.lat, amb.lng, amb.pos_src, amb.pos_acc, amb.pos_ts = lat, lng, src, acc, now
        return changed

    def set_wifi_position(self, amb_id: str, lat: float, lng: float, acc: float,
                          now: Optional[float] = None) -> bool:
        """A Wi-Fi lookup finished. True when it moved the ambulance (navigation should update)."""
        now = time.monotonic() if now is None else now
        amb = self.ambulances.get(amb_id)
        if amb is None:
            return False
        amb.wifi_fix = (lat, lng, acc, now)
        amb.wifi_state = "ok"
        if self._gps_fresh(amb, now) or amb.manual is not None:
            return False
        return self._apply_pos(amb, lat, lng, acc, "wifi", now)

    def set_manual_position(self, amb_id: str, lat: float, lng: float,
                            now: Optional[float] = None) -> Optional[Ambulance]:
        now = time.monotonic() if now is None else now
        amb = self.ambulances.get(amb_id)
        if amb is None:
            return None
        amb.manual = (lat, lng, now)
        if not self._gps_fresh(amb, now):
            self._apply_pos(amb, lat, lng, 0.0, "manual", now)
        self.log("info", f"{self._amb_label(amb_id)} position set by HQ")
        return amb

    def clear_manual_position(self, amb_id: str, now: Optional[float] = None) -> Optional[Ambulance]:
        now = time.monotonic() if now is None else now
        amb = self.ambulances.get(amb_id)
        if amb is None:
            return None
        amb.manual = None
        if amb.pos_src == "manual":
            amb.pos_src = ""
            self._fallback_position(amb, now)
        return amb

    @staticmethod
    def pos_view(amb: Ambulance) -> Dict[str, Any]:
        return {"src": amb.pos_src, "acc": None if amb.pos_acc is None else round(amb.pos_acc)}

    def nearest(self, amb_id: str) -> Optional[Dict[str, Any]]:
        ev = self.evals.get(amb_id)
        if not ev:
            return None
        e = min(ev.values(), key=lambda x: x.dist_m)
        light = self.lights.get(e.light_id)
        return {"id": e.light_id, "name": light.name if light else e.light_id,
                "dist_m": round(e.dist_m, 1), "radius_m": round(e.radius_m, 1), "active": e.active}

    # ---------- lights ----------
    def upsert_light(self, light_id: str, name: Optional[str] = None, lat: Optional[float] = None,
                     lng: Optional[float] = None, radius_m: Optional[float] = None) -> Light:
        light = self.lights.get(light_id)
        if light is None:
            light = Light(id=light_id, name=name or light_id)
            self.lights[light_id] = light
            self.log("light", f"{light.name} added")
        if name:
            light.name = name
        if lat is not None and lng is not None:
            light.lat, light.lng = lat, lng
        if radius_m is not None:
            light.radius_m = radius_m
        return light

    def remove_light(self, light_id: str) -> bool:
        gone = self.lights.pop(light_id, None)
        if gone is not None:
            self.log("light", f"{gone.name or gone.id} removed")
        return gone is not None

    def _apply_override(self, light: Light, mode: str, hold_s: Optional[int], now: float) -> None:
        light.pending = None
        if mode == "normal":
            light.override = None
            light.hold_until = None
            return
        light.hold_until = None if not hold_s else now + hold_s
        shown = light.lamp if light.ws is not None else None
        if mode == "red" and (shown == "green" or (light.override is None and self.command_for(light)["mode"] == "priority")):
            light.override = "yellow"                      # never drop straight from green to red
            light.pending = ("red", now + YELLOW_CLEAR_S)
        else:
            light.override = mode

    def set_override(self, light_id: str, mode: str, hold_s: Optional[int] = None,
                     now: Optional[float] = None) -> Optional[Light]:
        light = self.lights.get(light_id)
        if light is None:
            return None
        now = time.monotonic() if now is None else now
        self._apply_override(light, mode, hold_s, now)
        what = "automatic" if mode == "normal" else mode
        if mode != "normal" and hold_s:
            what += f" for {hold_s // 60} min" if hold_s % 60 == 0 else f" for {hold_s} s"
        self.log("override", f"HQ set {light.name or light.id} to {what}")
        return light

    def set_override_all(self, mode: str, hold_s: Optional[int] = None, now: Optional[float] = None) -> None:
        now = time.monotonic() if now is None else now
        for light in self.lights.values():
            self._apply_override(light, mode, hold_s, now)
        what = "automatic" if mode == "normal" else mode
        if mode != "normal" and hold_s:
            what += f" for {hold_s // 60} min" if hold_s % 60 == 0 else f" for {hold_s} s"
        self.log("override", f"HQ set all lights to {what}")

    # ---------- decisions ----------
    def active_ambulances(self, light_id: str) -> List[tuple]:
        out = []
        for amb_id, ev in self.evals.items():
            amb = self.ambulances.get(amb_id)
            e = ev.get(light_id)
            if amb and amb.approved and e and e.active and light_id in self.geo.active_lights(amb_id):
                out.append((e.dist_m, amb_id))
        return sorted(out)

    def command_for(self, light: Light) -> Dict[str, Any]:
        if light.override:
            return {"type": "cmd", "mode": light.override, "src": "hq"}
        act = self.active_ambulances(light.id)
        if act:
            dist, amb_id = act[0]
            return {"type": "cmd", "mode": "priority", "src": "geofence",
                    "amb": amb_id, "dist_m": round(dist, 1)}
        return {"type": "cmd", "mode": "normal", "src": "auto"}

    def changed_lights(self) -> List[Light]:
        """Lights whose command differs from what was last sent (updates the record)."""
        out = []
        for light in self.lights.values():
            cmd = self.command_for(light)
            sig = {k: v for k, v in cmd.items() if k != "dist_m"}
            old = None if light.last_cmd is None else {k: v for k, v in light.last_cmd.items() if k != "dist_m"}
            if sig != old:
                light.last_cmd = cmd
                out.append(light)
            else:
                light.last_cmd = cmd
        return out

    def stamped(self, light: Light) -> Dict[str, Any]:
        self.seq += 1
        cmd = dict(self.command_for(light))
        cmd["seq"] = self.seq
        return cmd

    # ---------- housekeeping ----------
    def sweep(self, now: Optional[float] = None) -> bool:
        """Release ambulances that stopped reporting. True if anything changed."""
        now = time.monotonic() if now is None else now
        changed = False
        for light in self.lights.values():
            if light.pending and now >= light.pending[1]:
                light.override = light.pending[0]
                light.pending = None
                changed = True
            if light.hold_until is not None and now >= light.hold_until:
                light.override = None
                light.pending = None
                light.hold_until = None
                self.log("override", f"Manual hold on {light.name or light.id} ended, back on automatic")
                changed = True
        for amb_id, amb in self.ambulances.items():
            # staleness is measured from the last ACCEPTED fix, so a unit that keeps
            # posting "no fix" cannot hold a light green
            if amb.last_good is not None and now - amb.last_good > STALE_S:
                if self.geo.active_lights(amb_id) or amb_id in self.evals:
                    if self.geo.active_lights(amb_id):
                        self.log("zone", f"{self._amb_label(amb_id)} stopped reporting: lights released")
                    self.geo.release_all(amb_id)
                    self.evals.pop(amb_id, None)
                    changed = True
        return changed

    # ---------- views ----------
    def snapshot(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = time.monotonic() if now is None else now
        ambs = []
        for a in self.ambulances.values():
            age = None if a.last_seen is None else round(now - a.last_seen, 1)
            ambs.append({
                "id": a.id, "name": a.name, "vehicle": a.vehicle, "approved": a.approved,
                "lat": a.lat, "lng": a.lng, "speed_kmh": round(a.speed_ms * 3.6, 1),
                "course": a.course, "sats": a.sats, "hdop": a.hdop, "fix": a.fix,
                "reason": a.reject_reason, "age_s": age, "fw": a.fw,
                "pos_src": a.pos_src, "pos_acc": None if a.pos_acc is None else round(a.pos_acc),
                "pos_age_s": None if not a.pos_ts else round(now - a.pos_ts, 1),
                "wifi_state": a.wifi_state, "manual": a.manual is not None,
                "demo": a.sim is not None, "demo_kmh": None if a.sim is None else round(a.sim["speed_ms"] * 3.6),
                "online": age is not None and age <= STALE_S,
                "zones": self.geo.active_lights(a.id),
                "nearest": self.nearest(a.id) if a.approved else None,
                "mission": self.missions.hq_view(a.id),
            })
        lights = []
        for l in self.lights.values():
            cmd = self.command_for(l)
            age = None if l.last_status is None else round(now - l.last_status, 1)
            lights.append({
                "id": l.id, "name": l.name, "lat": l.lat, "lng": l.lng, "radius_m": l.radius_m,
                "placed": l.placed, "online": l.ws is not None and age is not None and age <= LIGHT_STALE_S,
                "connected": l.ws is not None, "lamp": l.lamp, "reported_mode": l.reported_mode,
                "rssi": l.rssi, "fw": l.fw, "override": l.override, "mode": cmd["mode"], "src": cmd["src"],
                "hold_left_s": None if l.hold_until is None else max(0, int(l.hold_until - now + 0.999)),
                "switching_to": l.pending[0] if l.pending else None,
                "amb": cmd.get("amb"), "dist_m": cmd.get("dist_m"),
            })
        return {"ambulances": ambs, "lights": lights, "events": list(self.events)[::-1][:40],
                "server_time": round(time.time(), 1)}
