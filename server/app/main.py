"""Ambulance priority traffic light server (v3).

Devices
  ambulance unit : POST /api/ambulances/register, POST /api/location   (X-Device-Key)
  traffic light  : WebSocket /ws/light/{id}?key=...                    (device key)
HQ (browser)     : REST /api/* with X-Admin-Key, WebSocket /ws/hq?key=...
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Dict, List, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .core import LIGHT_CFG_LIMITS, Hub
from .firmware import KINDS, FirmwareStore
from .mapimg import MapLight, MapReq, TileSource, fit_zoom, pick_zoom, render as render_map
from .nav import downsample, straight_route
from .providers import Providers
from .store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("server")

ADMIN_KEY = os.getenv("ADMIN_KEY", "")
DEVICE_KEY = os.getenv("DEVICE_KEY", "")
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
ID_PATTERN = r"^[A-Za-z0-9_-]{1,40}$"
PERSIST_EVERY_S = 15.0
HEARTBEAT_S = 4.0

if not ADMIN_KEY:
    log.warning("ADMIN_KEY not set: HQ endpoints are OPEN. Set it in the Render environment.")
if not DEVICE_KEY:
    log.warning("DEVICE_KEY not set: device endpoints are OPEN. Set it in the Render environment.")

hub = Hub()
store = Store()
firmware = FirmwareStore(os.getenv("FIRMWARE_DIR") or str(Path(__file__).resolve().parent.parent / "firmware"))
hq_clients: set = set()
providers = Providers()
tiles = TileSource()
bg_tasks: set = set()


# ---------- auth ----------
def _ok(expected: str, given: Optional[str]) -> bool:
    return (not expected) or (given is not None and hmac.compare_digest(expected.encode(), given.encode()))


def require_admin(x_admin_key: Optional[str] = Header(None)) -> None:
    if not _ok(ADMIN_KEY, x_admin_key):
        raise HTTPException(status_code=401, detail="bad admin key")


def require_device(x_device_key: Optional[str] = Header(None)) -> None:
    if not _ok(DEVICE_KEY, x_device_key):
        raise HTTPException(status_code=401, detail="bad device key")


def full_snapshot() -> dict:
    snap = hub.snapshot()
    snap["firmware"] = {k: firmware.info(k) for k in KINDS}
    snap["wifi_locate"] = bool(getattr(providers, "wifi_enabled", False))
    snap["light_cfg"] = hub.light_cfg_view()
    return snap


# ---------- push helpers ----------
async def push_light(light) -> None:
    ws = light.ws
    if ws is None:
        return
    try:
        await ws.send_json(hub.stamped(light))
    except Exception:  # noqa: BLE001
        if light.ws is ws:
            light.ws = None


async def push_changed() -> None:
    for light in hub.changed_lights():
        await push_light(light)
    await push_hq()


async def push_hq() -> None:
    if not hq_clients:
        return
    data = json.dumps({"type": "snapshot", **full_snapshot()})
    dead = []
    for ws in list(hq_clients):
        try:
            await ws.send_text(data)
        except Exception:  # noqa: BLE001
            dead.append(ws)
    for ws in dead:
        hq_clients.discard(ws)


def persist(fn, *args) -> None:
    """Run a blocking store call in a thread, fire-and-forget."""
    if store.enabled:
        asyncio.get_running_loop().run_in_executor(None, fn, *args)


def amb_row(a) -> dict:
    return {"id": a.id, "name": a.name, "vehicle": a.vehicle, "approved": a.approved,
            "lat": a.lat, "lng": a.lng}


def light_row(l) -> dict:
    return {"id": l.id, "name": l.name, "lat": l.lat, "lng": l.lng, "radius_m": l.radius_m}


def spawn(coro) -> None:
    t = asyncio.create_task(coro)
    bg_tasks.add(t)
    t.add_done_callback(bg_tasks.discard)


async def route_task(m) -> None:
    amb = hub.ambulances.get(m.amb_id)
    if amb is None or amb.lat is None or m.dest is None:
        return
    m.routing = True
    start, dest = (amb.lat, amb.lng), m.dest
    try:
        route = await providers.route(start, dest)
        if route is None and m.route is None and m.route_fail >= 1:
            route = straight_route(start, dest)         # service down: a straight line beats a blank screen
        if hub.missions.by_amb.get(m.amb_id) is m and m.dest == dest:
            hub.missions.apply_route(m, route, time.monotonic())
            if route is not None:
                hub.missions.track(m.amb_id, time.monotonic())
        else:
            m.routing = False
    except Exception as exc:  # noqa: BLE001
        m.routing = False
        log.warning("route task failed: %s", exc)
    await push_hq()


async def hospitals_task(m) -> None:
    amb = hub.ambulances.get(m.amb_id)
    pos = (amb.lat, amb.lng) if amb is not None and amb.lat is not None else m.patient
    try:
        found = await providers.hospitals(pos)
    except Exception as exc:  # noqa: BLE001
        log.warning("hospital lookup failed: %s", exc)
        found = []
    hub.missions.set_hospitals(m.amb_id, found, error=not found)
    await push_hq()


def kick_route(m) -> None:
    if hub.missions.needs_route(m, time.monotonic()):
        spawn(route_task(m))


WIFI_EVERY_S = 8.0
wifi_busy: set = set()
wifi_last: Dict[str, float] = {}


async def wifi_task(amb_id: str, aps: list) -> None:
    try:
        res, state = await providers.wifi_locate(aps)
        amb = hub.ambulances.get(amb_id)
        if amb is None:
            return
        if res is None:
            amb.wifi_state = state
        else:
            moved = hub.set_wifi_position(amb_id, res[0], res[1], res[2])
            mission = hub.missions.by_amb.get(amb_id)
            if moved and mission is not None:
                hub.missions.track(amb_id, time.monotonic())
                kick_route(mission)
        await push_changed()
    except Exception as exc:  # noqa: BLE001
        log.warning("wifi task failed: %s", exc)
    finally:
        wifi_busy.discard(amb_id)


def kick_wifi(amb_id: str, aps: list) -> None:
    now = time.monotonic()
    if amb_id in wifi_busy or now - wifi_last.get(amb_id, 0.0) < WIFI_EVERY_S:
        return
    wifi_last[amb_id] = now
    wifi_busy.add(amb_id)
    spawn(wifi_task(amb_id, aps))


def kick_hospitals(m) -> None:
    m.hosp_state = "loading"
    spawn(hospitals_task(m))


async def ticker() -> None:
    beat = 0.0
    while True:
        await asyncio.sleep(1.0)
        try:
            hub.sweep()
            await push_changed()
            beat += 1.0
            if beat >= HEARTBEAT_S:
                beat = 0.0
                for light in list(hub.lights.values()):
                    await push_light(light)      # heartbeat: the light fails safe if these stop
        except Exception as exc:  # noqa: BLE001
            log.exception("ticker error: %s", exc)


@asynccontextmanager
async def lifespan(_: FastAPI):
    ambs, lights = await asyncio.get_running_loop().run_in_executor(None, store.load)
    for r in ambs:
        a = hub.register_ambulance(r["id"], r.get("name") or "", r.get("vehicle") or "")
        a.approved = bool(r.get("approved"))
        a.lat, a.lng = r.get("lat"), r.get("lng")
        if a.lat is not None:
            a.pos_src = "last"
    for r in lights:
        hub.upsert_light(r["id"], r.get("name"), r.get("lat"), r.get("lng"), r.get("radius_m"))
    hub.events.clear()                       # loading saved units is not news
    task = asyncio.create_task(ticker())
    yield
    task.cancel()
    try:
        await providers.close()
    except Exception:  # noqa: BLE001
        pass


app = FastAPI(title="Ambulance Priority Server v3", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


class CachedStatic(StaticFiles):
    """Fonts and vendored libraries never change under the same URL, so let browsers keep them."""
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if resp.status_code == 200:
            resp.headers["Cache-Control"] = "public, max-age=604800"
        return resp


app.mount("/static", CachedStatic(directory=STATIC_DIR), name="static")


# ---------- models ----------
class RegisterIn(BaseModel):
    id: str = Field(pattern=ID_PATTERN)
    name: str = Field("", max_length=60)
    vehicle: str = Field("", max_length=60)


class WifiAp(BaseModel):
    m: str = Field(max_length=17)                       # MAC address
    r: int = Field(ge=-120, le=0)                       # signal, dBm
    c: Optional[int] = Field(None, ge=0, le=200)        # channel


class PositionIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class LocationIn(BaseModel):
    id: str = Field(pattern=ID_PATTERN)
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    speed_kmh: Optional[float] = Field(None, ge=0, le=400)
    course: Optional[float] = Field(None, ge=0, le=360)
    sats: Optional[int] = Field(None, ge=0, le=60)
    hdop: Optional[float] = Field(None, ge=0, le=100)
    fix: bool = True
    fw: str = Field("", max_length=16)
    aps: Optional[List[WifiAp]] = Field(None, max_length=24)    # Wi-Fi networks heard; only sent when GPS has no fix


class LightIn(BaseModel):
    id: str = Field(pattern=ID_PATTERN)
    name: str = Field("", max_length=60)
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lng: Optional[float] = Field(None, ge=-180, le=180)
    radius_m: Optional[float] = Field(None, ge=10, le=300)


class LightPatch(BaseModel):
    name: Optional[str] = Field(None, max_length=60)
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lng: Optional[float] = Field(None, ge=-180, le=180)
    radius_m: Optional[float] = Field(None, ge=10, le=300)


class MissionIn(BaseModel):
    amb_id: str = Field(pattern=ID_PATTERN)
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    label: str = Field("Emergency", max_length=40)


class PickIn(BaseModel):
    i: int = Field(ge=0, le=9)


class LightCfgIn(BaseModel):
    red_ms: Optional[int] = Field(None, ge=LIGHT_CFG_LIMITS["red_ms"][0], le=LIGHT_CFG_LIMITS["red_ms"][1])
    green_ms: Optional[int] = Field(None, ge=LIGHT_CFG_LIMITS["green_ms"][0], le=LIGHT_CFG_LIMITS["green_ms"][1])
    yellow_ms: Optional[int] = Field(None, ge=LIGHT_CFG_LIMITS["yellow_ms"][0], le=LIGHT_CFG_LIMITS["yellow_ms"][1])
    enter_blinks: Optional[int] = Field(None, ge=LIGHT_CFG_LIMITS["enter_blinks"][0], le=LIGHT_CFG_LIMITS["enter_blinks"][1])
    exit_blinks: Optional[int] = Field(None, ge=LIGHT_CFG_LIMITS["exit_blinks"][0], le=LIGHT_CFG_LIMITS["exit_blinks"][1])
    blink_on_ms: Optional[int] = Field(None, ge=LIGHT_CFG_LIMITS["blink_on_ms"][0], le=LIGHT_CFG_LIMITS["blink_on_ms"][1])
    blink_off_ms: Optional[int] = Field(None, ge=LIGHT_CFG_LIMITS["blink_off_ms"][0], le=LIGHT_CFG_LIMITS["blink_off_ms"][1])


class OverrideIn(BaseModel):
    mode: Literal["normal", "red", "yellow", "green", "off"]
    hold_s: Optional[int] = Field(None, ge=5, le=3600)      # manual hold ends by itself after this long


# ---------- public ----------
@app.get("/health")
def health():
    return {"ok": True, "persistence": store.enabled}


@app.get("/")
@app.get("/hq")
def hq_page():
    return FileResponse(STATIC_DIR / "hq.html", headers={"Cache-Control": "no-cache"})


# ---------- device endpoints ----------
@app.post("/api/ambulances/register", dependencies=[Depends(require_device)])
async def register(body: RegisterIn):
    amb = hub.register_ambulance(body.id, body.name, body.vehicle)
    persist(store.save_ambulance, amb_row(amb))
    await push_hq()
    return {"id": amb.id, "approved": amb.approved}


@app.post("/api/location", dependencies=[Depends(require_device)])
async def location(body: LocationIn):
    is_new = body.id not in hub.ambulances
    res = hub.post_location(body.id, body.lat, body.lng, body.speed_kmh, body.course,
                            body.sats, body.hdop, body.fix, fw=body.fw)
    amb = hub.ambulances[body.id]
    now = time.monotonic()
    if is_new or now - amb.last_persist > PERSIST_EVERY_S:
        amb.last_persist = now
        persist(store.save_ambulance, amb_row(amb))
    now_m = time.monotonic()
    mission = hub.missions.by_amb.get(body.id)
    if mission is not None and (res["nav_ok"] or amb.pos_src in ("manual", "wifi")):
        hub.missions.track(body.id, now_m)
        kick_route(mission)
        if amb.lat is not None and amb.lng is not None:
            tiles.warm(amb.lat, amb.lng, zooms=(17, 16), tag=body.id)    # on a job: keep the tiles around us ready
    wifi_on = bool(getattr(providers, "wifi_enabled", False))
    if body.aps and not res["nav_ok"] and wifi_on and not hub._gps_fresh(amb, now_m):
        kick_wifi(body.id, [a.model_dump() for a in body.aps])
    elif body.aps and not wifi_on:
        amb.wifi_state = "off"
    res["wifi_ok"] = wifi_on
    res["nav"] = hub.missions.device_view(body.id, now_m)
    res["map_rev"] = hub.missions.free_map_rev(body.id)      # for the map shown while pinned, with no job
    await push_changed()
    res["next_post_ms"] = 1000 if res["approved"] else 3000
    return res


# ---------- HQ endpoints ----------
@app.get("/api/snapshot", dependencies=[Depends(require_admin)])
def snapshot():
    return full_snapshot()


@app.put("/api/ambulances/{amb_id}/position", dependencies=[Depends(require_admin)])
async def set_position(amb_id: str, body: PositionIn):
    """HQ pins an ambulance on the map. Used until real GPS comes back; lights react to the pin like to GPS."""
    amb = hub.set_manual_position(amb_id, body.lat, body.lng)
    if amb is None:
        raise HTTPException(404, "unknown ambulance")
    persist(store.save_ambulance, amb_row(amb))
    tiles.warm(body.lat, body.lng, tag=amb_id)       # the map under the pin starts downloading now
    mission = hub.missions.by_amb.get(amb_id)
    if mission is not None:
        hub.missions.track(amb_id, time.monotonic())
        kick_route(mission)
    await push_changed()
    return {"ok": True, "pos": hub.pos_view(amb)}


@app.delete("/api/ambulances/{amb_id}/position", dependencies=[Depends(require_admin)])
async def clear_position(amb_id: str):
    amb = hub.clear_manual_position(amb_id)
    if amb is None:
        raise HTTPException(404, "unknown ambulance")
    await push_changed()
    return {"ok": True, "pos": hub.pos_view(amb)}


@app.get("/api/settings/lights", dependencies=[Depends(require_admin)])
def get_light_cfg():
    return hub.light_cfg_view()


async def push_all_lights() -> None:
    for light in list(hub.lights.values()):
        await push_light(light)
    await push_hq()


@app.put("/api/settings/lights", dependencies=[Depends(require_admin)])
async def put_light_cfg(body: LightCfgIn):
    """Traffic light timing for every light: normal cycle and the yellow blinks around a priority green."""
    try:
        hub.set_light_cfg(body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    await push_all_lights()
    return hub.light_cfg_view()


@app.post("/api/settings/lights/reset", dependencies=[Depends(require_admin)])
async def reset_light_cfg():
    hub.set_light_cfg(reset=True)
    await push_all_lights()
    return hub.light_cfg_view()


@app.post("/api/ambulances/{amb_id}/approve", dependencies=[Depends(require_admin)])
async def approve(amb_id: str):
    amb = hub.set_approved(amb_id, True)
    if amb is None:
        raise HTTPException(404, "unknown ambulance")
    persist(store.save_ambulance, amb_row(amb))
    await push_changed()
    return {"id": amb_id, "approved": True}


@app.post("/api/ambulances/{amb_id}/revoke", dependencies=[Depends(require_admin)])
async def revoke(amb_id: str):
    amb = hub.set_approved(amb_id, False)
    if amb is None:
        raise HTTPException(404, "unknown ambulance")
    persist(store.save_ambulance, amb_row(amb))
    await push_changed()
    return {"id": amb_id, "approved": False}


@app.delete("/api/ambulances/{amb_id}", dependencies=[Depends(require_admin)])
async def delete_ambulance(amb_id: str):
    if not hub.remove_ambulance(amb_id):
        raise HTTPException(404, "unknown ambulance")
    persist(store.delete_ambulance, amb_id)
    await push_changed()
    return {"deleted": amb_id}


@app.post("/api/lights", dependencies=[Depends(require_admin)])
async def upsert_light(body: LightIn):
    light = hub.upsert_light(body.id, body.name or None, body.lat, body.lng, body.radius_m)
    persist(store.save_light, light_row(light))
    await push_changed()
    return {"id": light.id}


@app.patch("/api/lights/{light_id}", dependencies=[Depends(require_admin)])
async def patch_light(light_id: str, body: LightPatch):
    if light_id not in hub.lights:
        raise HTTPException(404, "unknown light")
    if (body.lat is None) != (body.lng is None):
        raise HTTPException(422, "send lat and lng together")
    light = hub.upsert_light(light_id, body.name, body.lat, body.lng, body.radius_m)
    persist(store.save_light, light_row(light))
    await push_changed()
    return {"id": light.id}


@app.delete("/api/lights/{light_id}", dependencies=[Depends(require_admin)])
async def delete_light(light_id: str):
    light = hub.lights.get(light_id)
    if light is None:
        raise HTTPException(404, "unknown light")
    hub.remove_light(light_id)
    persist(store.delete_light, light_id)
    if light.ws is not None:
        try:
            await light.ws.close()
        except Exception:  # noqa: BLE001
            pass
    await push_changed()
    return {"deleted": light_id}


@app.put("/api/lights/{light_id}/override", dependencies=[Depends(require_admin)])
async def override_light(light_id: str, body: OverrideIn):
    if hub.set_override(light_id, body.mode, body.hold_s) is None:
        raise HTTPException(404, "unknown light")
    await push_changed()
    return {"id": light_id, "mode": body.mode}


@app.put("/api/override", dependencies=[Depends(require_admin)])
async def override_all(body: OverrideIn):
    hub.set_override_all(body.mode, body.hold_s)
    await push_changed()
    return {"mode": body.mode}


# ---------- navigation: HQ side ----------
def _mission(amb_id: str):
    m = hub.missions.by_amb.get(amb_id)
    if m is None:
        raise HTTPException(404, "no emergency for this ambulance")
    return m


@app.post("/api/missions", dependencies=[Depends(require_admin)])
async def create_mission(body: MissionIn):
    try:
        m = hub.missions.create(body.amb_id, body.lat, body.lng, body.label)
    except KeyError:
        raise HTTPException(404, "unknown ambulance")
    except PermissionError:
        raise HTTPException(409, "approve the ambulance first")
    kick_route(m)
    await push_hq()
    return {"id": m.id, "amb_id": m.amb_id}


@app.delete("/api/missions/{amb_id}", dependencies=[Depends(require_admin)])
async def cancel_mission(amb_id: str):
    if not hub.missions.cancel(amb_id):
        raise HTTPException(404, "no emergency for this ambulance")
    await push_hq()
    return {"cancelled": amb_id}


@app.post("/api/missions/{amb_id}/pickup", dependencies=[Depends(require_admin)])
async def hq_pickup(amb_id: str):
    return await do_pickup(amb_id)


@app.post("/api/missions/{amb_id}/hospital", dependencies=[Depends(require_admin)])
async def hq_hospital(amb_id: str, body: PickIn):
    return await do_choose(amb_id, body.i)


@app.post("/api/missions/{amb_id}/complete", dependencies=[Depends(require_admin)])
async def hq_complete(amb_id: str):
    return await do_complete(amb_id)


@app.get("/api/missions/{amb_id}/route", dependencies=[Depends(require_admin)])
def mission_route(amb_id: str):
    m = _mission(amb_id)
    pts = [] if m.route is None else downsample(m.route.pts, 400)
    return {"rev": m.rev, "route": pts}


# ---------- navigation: ambulance side ----------
async def do_pickup(amb_id: str) -> dict:
    m = _mission(amb_id)
    if m.phase == "to_patient":
        hub.missions.pickup(amb_id)
        kick_hospitals(m)
    elif m.phase == "choose_hospital" and m.hosp_state == "error":
        kick_hospitals(m)                                  # "try again"
    await push_hq()
    return {"phase": m.phase}


async def do_choose(amb_id: str, index: int) -> dict:
    m = _mission(amb_id)
    if hub.missions.choose(amb_id, index) is None:
        raise HTTPException(409, "pick one of the listed hospitals")
    kick_route(m)
    await push_hq()
    return {"phase": m.phase, "dest": m.dest_name}


async def do_complete(amb_id: str) -> dict:
    if not hub.missions.complete(amb_id):
        raise HTTPException(404, "no emergency for this ambulance")
    await push_hq()
    return {"phase": "done"}


@app.post("/api/nav/{amb_id}/pickup", dependencies=[Depends(require_device)])
async def nav_pickup(amb_id: str):
    return await do_pickup(amb_id)


@app.post("/api/nav/{amb_id}/hospital", dependencies=[Depends(require_device)])
async def nav_hospital(amb_id: str, body: PickIn):
    return await do_choose(amb_id, body.i)


@app.post("/api/nav/{amb_id}/complete", dependencies=[Depends(require_device)])
async def nav_complete(amb_id: str):
    return await do_complete(amb_id)


MAP_LOOKAHEAD_M = 2500.0


@app.get("/api/nav/{amb_id}/map.jpg", dependencies=[Depends(require_device)])
async def nav_map(amb_id: str, w: int = Query(240, ge=96, le=320), h: int = Query(208, ge=96, le=320),
                  dz: int = Query(0, ge=-4, le=3), px: int = Query(0, ge=-200, le=200),
                  py: int = Query(0, ge=-200, le=200), ov: int = Query(0, ge=0, le=1)):
    amb = hub.ambulances.get(amb_id)
    if amb is None or amb.lat is None or amb.lng is None:
        raise HTTPException(404, "no position yet")
    m = hub.missions.by_amb.get(amb_id)
    route_pts, heading, dest, kind = [], None, None, "patient"
    if m is not None:
        kind = "hospital" if m.phase == "to_hospital" else "patient"
        dest = m.dest
        if m.route is not None:
            r = m.route
            route_pts = [(amb.lat, amb.lng)]
            ahead = MAP_LOOKAHEAD_M * (2 ** max(0, -dz)) if not ov else 1e9    # zoomed out: show more of the road
            for i in range(min(m.seg + 1, len(r.pts) - 1), len(r.pts)):
                if r.cum[i] - m.progress_m > ahead:
                    break
                route_pts.append(r.pts[i])
            if len(route_pts) > 500:
                route_pts = downsample(route_pts, 500)
            if len(route_pts) < 2 and r.pts:
                route_pts.append(r.pts[-1])
            heading = m.heading
        if heading is None or (m.route is None and amb.course is not None):
            heading = amb.course
    elif amb.course is not None and amb.speed_ms > 1.5:
        heading = amb.course
    lights = []
    for l in hub.lights.values():
        if l.placed:
            lights.append(MapLight(l.lat, l.lng, l.lamp or "off", l.radius_m,
                                   hub.command_for(l)["mode"] == "priority"))
    zoom = max(12, min(18, pick_zoom(amb.speed_ms * 3.6) + dz))
    req = MapReq(amb.lat, amb.lng, heading, zoom, w, h, route_pts, lights, dest, kind, pan=(px, py))
    if ov:                                                 # whole trip: ambulance, route and destination, north up
        pts = [(amb.lat, amb.lng)] + route_pts + ([dest] if dest else [])
        if len(pts) < 2:
            pts.append((amb.lat + 0.0005, amb.lng + 0.0005))
        req.zoom, (req.lat, req.lng) = fit_zoom(pts, w, h)
        req.amb, req.overview = (amb.lat, amb.lng), True
    partial: list = []
    jpg = await asyncio.get_running_loop().run_in_executor(None, lambda: render_map(req, tiles, partial=partial))
    headers = {"Cache-Control": "no-store"}
    if partial:
        headers["X-Map-Partial"] = "1"          # some tiles were still downloading: the ambulance asks again soon
    return Response(jpg, media_type="image/jpeg", headers=headers)


# ---------- firmware (over-the-internet updates) ----------
def require_device_or_query(x_device_key: Optional[str] = Header(None), key: str = Query("")) -> None:
    # HTTPUpdate on the ESP32 is easiest with the key in the URL, so accept either.
    if not (_ok(DEVICE_KEY, x_device_key) or _ok(DEVICE_KEY, key or None)):
        raise HTTPException(status_code=401, detail="bad device key")


@app.get("/api/firmware/{kind}/info", dependencies=[Depends(require_device_or_query)])
def firmware_info(kind: str):
    info = firmware.info(kind)
    if info is None:
        raise HTTPException(404, "no firmware uploaded")
    return info


@app.get("/api/firmware/{kind}/bin", dependencies=[Depends(require_device_or_query)])
def firmware_bin(kind: str):
    info = firmware.info(kind)
    if info is None:
        raise HTTPException(404, "no firmware uploaded")
    return FileResponse(firmware.path(kind), media_type="application/octet-stream",
                        headers={"x-MD5": info["md5"]})


@app.post("/api/firmware/{kind}", dependencies=[Depends(require_admin)])
async def firmware_upload(kind: str, request: Request):
    if kind not in KINDS:
        raise HTTPException(404, "unknown firmware kind")
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > 3_000_000:
        raise HTTPException(413, "file too large")
    data = await request.body()
    try:
        info = firmware.save(kind, data)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    log.info("firmware %s uploaded: %s bytes md5 %s", kind, info["size"], info["md5"])
    await push_hq()
    return info


# ---------- websockets ----------
@app.websocket("/ws/light/{light_id}")
async def ws_light(ws: WebSocket, light_id: str, key: str = Query("")):
    import re
    if not _ok(DEVICE_KEY, key) or not re.match(ID_PATTERN, light_id):
        await ws.close(code=4401)
        return
    await ws.accept()
    light = hub.upsert_light(light_id)
    old = light.ws
    light.ws = ws
    light.last_status = time.monotonic()
    hub.log("light", f"{light.name or light.id} connected")
    if old is not None:
        try:
            await old.close()
        except Exception:  # noqa: BLE001
            pass
    persist(store.save_light, light_row(light))
    light.last_cmd = hub.command_for(light)
    await push_light(light)
    await push_hq()
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            light.last_status = time.monotonic()
            if msg.get("type") == "status":
                light.lamp = str(msg.get("lamp", ""))[:10] or None
                light.reported_mode = str(msg.get("mode", ""))[:12] or None
                rssi = msg.get("rssi")
                light.rssi = rssi if isinstance(rssi, int) else None
                light.fw = str(msg.get("fw", ""))[:16]
                if "cfg" in msg:
                    hub.adopt_light_cfg(light, msg.get("cfg"))
            await push_hq()
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        log.warning("light ws %s error: %s", light_id, exc)
    finally:
        if light.ws is ws:
            light.ws = None
            light.lamp = None
            if light.id in hub.lights:
                hub.log("light", f"{light.name or light.id} went offline")
        await push_hq()


@app.websocket("/ws/hq")
async def ws_hq(ws: WebSocket, key: str = Query("")):
    if not _ok(ADMIN_KEY, key):
        await ws.close(code=4401)
        return
    await ws.accept()
    hq_clients.add(ws)
    try:
        await ws.send_text(json.dumps({"type": "snapshot", **full_snapshot()}))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        hq_clients.discard(ws)
