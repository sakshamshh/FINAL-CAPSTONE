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
from typing import Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .core import Hub
from .firmware import KINDS, FirmwareStore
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
    for r in lights:
        hub.upsert_light(r["id"], r.get("name"), r.get("lat"), r.get("lng"), r.get("radius_m"))
    hub.events.clear()                       # loading saved units is not news
    task = asyncio.create_task(ticker())
    yield
    task.cancel()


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


class OverrideIn(BaseModel):
    mode: Literal["normal", "red", "yellow", "green", "off"]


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
    await push_changed()
    res["next_post_ms"] = 1000 if res["approved"] else 3000
    return res


# ---------- HQ endpoints ----------
@app.get("/api/snapshot", dependencies=[Depends(require_admin)])
def snapshot():
    return full_snapshot()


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
    if hub.set_override(light_id, body.mode) is None:
        raise HTTPException(404, "unknown light")
    await push_changed()
    return {"id": light_id, "mode": body.mode}


@app.put("/api/override", dependencies=[Depends(require_admin)])
async def override_all(body: OverrideIn):
    hub.set_override_all(body.mode)
    await push_changed()
    return {"mode": body.mode}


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
