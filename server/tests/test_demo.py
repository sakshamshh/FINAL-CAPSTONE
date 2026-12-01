"""Demo drive: HQ moves an ambulance along its route, so the map and the lights can be shown without GPS."""
import os
os.environ["ADMIN_KEY"] = "adm"
os.environ["DEVICE_KEY"] = "dev"
import tempfile
os.environ["FIRMWARE_DIR"] = tempfile.mkdtemp()
os.environ.pop("SUPABASE_URL", None)
os.environ.pop("SUPABASE_KEY", None)

import pytest
from fastapi.testclient import TestClient

import app.main as m
from app.core import Hub
from app.geofence import haversine_m
from app.nav import straight_route

ADM = {"X-Admin-Key": "adm"}
DEV = {"X-Device-Key": "dev"}
A = (28.6139, 77.2090)
B = (28.6139, 77.2150)            # about 590 m east
MID = (28.6139, 77.2120)


def hub_with_route(light=True, approve=True):
    h = Hub()
    h.register_ambulance("amb1", "Amb 1")
    if approve:
        h.set_approved("amb1", True)
    if light:
        h.upsert_light("tl-1", "Light", MID[0], MID[1], 50.0)
    h.set_manual_position("amb1", A[0], A[1], now=0.0)
    mis = h.missions.create("amb1", B[0], B[1], "Test") if approve else None
    if mis:
        h.missions.apply_route(mis, straight_route(A, B), 0.0)
    return h


def drive(h, seconds, t0=1.0):
    seen_active = False
    t = t0
    for _ in range(seconds):
        h.sim_tick(t)
        seen_active = seen_active or bool(h.geo.active_lights("amb1"))
        t += 1.0
    return seen_active, t


def test_demo_needs_approval_and_a_route():
    h = hub_with_route(approve=False)
    with pytest.raises(PermissionError):
        h.start_demo("amb1")
    h.set_approved("amb1", True)
    with pytest.raises(LookupError):
        h.start_demo("amb1")                     # no emergency yet
    assert h.start_demo("nobody") is None


def test_demo_drive_triggers_the_light_like_real_gps():
    h = hub_with_route()
    h.start_demo("amb1", 40.0, now=0.5)
    amb = h.ambulances["amb1"]
    assert amb.pos_src == "demo" and amb.fix and amb.sats == 10
    seen, _ = drive(h, 70)
    assert seen, "the light never went into priority"
    cmd = h.command_for(h.lights["tl-1"])
    assert cmd["mode"] in ("priority", "normal")
    # it travelled the whole route and stopped at the destination
    assert haversine_m(amb.lat, amb.lng, B[0], B[1]) < 5
    assert amb.sim is not None                   # still on, waiting for the next leg
    assert h.geo.active_lights("amb1") == []     # passed the light, released


def test_demo_light_is_priority_while_inside_the_zone():
    h = hub_with_route()
    h.start_demo("amb1", 40.0, now=0.5)
    t = 1.0
    modes = []
    for _ in range(70):
        h.sim_tick(t)
        modes.append(h.command_for(h.lights["tl-1"])["mode"])
        t += 1.0
    assert "priority" in modes and modes[-1] == "normal"


def test_device_post_does_not_move_a_demo_drive():
    h = hub_with_route()
    h.start_demo("amb1", 40.0, now=0.5)
    h.sim_tick(2.0)
    lat, lng = h.ambulances["amb1"].lat, h.ambulances["amb1"].lng
    res = h.touch_device("amb1", "fw1", now=2.5)
    assert res["nav_ok"] and res["pos"]["src"] == "demo"
    assert (h.ambulances["amb1"].lat, h.ambulances["amb1"].lng) == (lat, lng)


def test_demo_stops_when_the_emergency_is_closed_and_releases_lights():
    h = hub_with_route()
    h.start_demo("amb1", 80.0, now=0.5)
    drive(h, 6)
    h.missions.complete("amb1")
    h.sim_tick(10.0)
    assert h.ambulances["amb1"].sim is None
    assert h.geo.active_lights("amb1") == []
    assert h.ambulances["amb1"].pos_src == "last"


def test_demo_restarts_on_the_next_leg():
    h = hub_with_route(light=False)
    h.start_demo("amb1", 120.0, now=0.5)
    drive(h, 20)                                 # reaches the patient
    mis = h.missions.by_amb["amb1"]
    far = (28.6139, 77.2210)
    mis.phase = "to_hospital"
    r2 = straight_route(B, far)
    h.missions.apply_route(mis, r2, 30.0)
    h.sim_tick(31.0)
    amb = h.ambulances["amb1"]
    assert haversine_m(amb.lat, amb.lng, B[0], B[1]) < 100      # began at the start of the new leg (one capped step in)
    drive(h, 25, t0=32.0)
    assert haversine_m(amb.lat, amb.lng, far[0], far[1]) < 5


def test_revoking_stops_the_demo():
    h = hub_with_route()
    h.start_demo("amb1", now=0.5)
    h.set_approved("amb1", False)
    assert h.ambulances["amb1"].sim is None


def test_api_demo_endpoints_and_device_post():
    c = TestClient(m.app)
    m.hub.__init__()                              # fresh state
    assert c.post("/api/ambulances/amb1/demo", headers=ADM).status_code == 404
    c.post("/api/ambulances/register", headers=DEV, json={"id": "amb1", "name": "Amb 1"})
    assert c.post("/api/ambulances/amb1/demo", headers=ADM).status_code == 409      # not approved
    c.post("/api/ambulances/amb1/approve", headers=ADM)
    assert c.post("/api/ambulances/amb1/demo", headers=ADM).status_code == 409      # no emergency
    m.hub.set_manual_position("amb1", A[0], A[1])
    mis = m.hub.missions.create("amb1", B[0], B[1], "Test")
    m.hub.missions.apply_route(mis, straight_route(A, B), 0.0)
    r = c.post("/api/ambulances/amb1/demo", headers=ADM, json={"speed_kmh": 60})
    assert r.status_code == 200
    snap = c.get("/api/snapshot", headers=ADM).json()
    a = snap["ambulances"][0]
    assert a["demo"] and a["demo_kmh"] == 60 and a["pos_src"] == "demo"
    # the device keeps posting "no GPS": it must not undo the demo position
    r = c.post("/api/location", headers=DEV, json={"id": "amb1", "lat": 0, "lng": 0, "fix": False})
    assert r.status_code == 200 and r.json()["pos"]["src"] == "demo" and r.json()["nav"] is not None
    assert c.delete("/api/ambulances/amb1/demo", headers=ADM).status_code == 200
    assert not c.get("/api/snapshot", headers=ADM).json()["ambulances"][0]["demo"]
