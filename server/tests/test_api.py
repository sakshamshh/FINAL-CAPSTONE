import os
os.environ["ADMIN_KEY"] = "adm"
os.environ["DEVICE_KEY"] = "dev"
import tempfile
os.environ["FIRMWARE_DIR"] = tempfile.mkdtemp()
os.environ.pop("SUPABASE_URL", None)
os.environ.pop("SUPABASE_KEY", None)

import time
import pytest
from fastapi.testclient import TestClient

import app.main as m

ADM = {"X-Admin-Key": "adm"}
DEV = {"X-Device-Key": "dev"}
M = 111194.9


def pos(m_north):
    return {"lat": 30.0 + m_north / M, "lng": 76.0}


@pytest.fixture()
def client():
    m.hub.__init__()
    m.hq_clients.clear()
    with TestClient(m.app) as c:
        yield c


def post_loc(c, m_north, speed=10.0, course=0.0, **kw):
    body = {"id": "amb-1", **pos(m_north), "speed_kmh": speed, "course": course, "sats": 9, "hdop": 1.0, "fix": True, **kw}
    return c.post("/api/location", json=body, headers=DEV)


def setup_light_and_amb(c):
    assert c.post("/api/ambulances/register", json={"id": "amb-1", "name": "Unit 1"}, headers=DEV).status_code == 200
    assert c.post("/api/ambulances/amb-1/approve", headers=ADM).status_code == 200
    assert c.post("/api/lights", json={"id": "tl-1", "name": "Main Gate", **pos(0)}, headers=ADM).status_code == 200


def test_auth_required(client):
    assert client.post("/api/location", json={"id": "x", "lat": 1, "lng": 1}).status_code == 401
    assert client.get("/api/snapshot").status_code == 401
    assert client.get("/api/snapshot", headers=ADM).status_code == 200
    assert client.get("/health").json()["ok"] is True


def test_validation(client):
    r = client.post("/api/location", json={"id": "bad id!", "lat": 1, "lng": 1}, headers=DEV)
    assert r.status_code == 422
    r = client.post("/api/location", json={"id": "a", "lat": 99, "lng": 1}, headers=DEV)
    assert r.status_code == 422


def test_pending_unit_is_ignored_until_approved(client):
    client.post("/api/lights", json={"id": "tl-1", **pos(0)}, headers=ADM)
    r = post_loc(client, -20, speed=10)
    assert r.json()["approved"] is False and r.json()["reason"] == "pending_approval"
    snap = client.get("/api/snapshot", headers=ADM).json()
    assert snap["lights"][0]["mode"] == "normal"
    assert r.json()["next_post_ms"] == 3000


def test_end_to_end_priority_and_release(client):
    setup_light_and_amb(client)
    with client.websocket_connect("/ws/light/tl-1?key=dev") as ws:
        first = ws.receive_json()
        assert first["mode"] == "normal"
        for d in (-120, -90, -60):
            assert post_loc(client, d, speed=7.2).json()["accepted"] is True
        r = post_loc(client, -30, speed=7.2).json()
        assert r["nearest"]["active"] is True
        got = None
        for _ in range(6):
            msg = ws.receive_json()
            if msg["mode"] == "priority":
                got = msg
                break
        assert got and got["src"] == "geofence" and got["amb"] == "amb-1"
        ws.send_json({"type": "status", "lamp": "green", "mode": "priority", "rssi": -55})
        # stale release: ambulance stops reporting
        m.hub.sweep(now=time.monotonic() + 30)
        released = None
        for _ in range(8):
            msg = ws.receive_json()
            if msg["mode"] == "normal":
                released = msg
                break
        assert released is not None


def test_hq_override_beats_geofence_and_normal_returns_control(client):
    setup_light_and_amb(client)
    with client.websocket_connect("/ws/light/tl-1?key=dev") as ws:
        ws.receive_json()
        for d in (-90, -60, -30):
            post_loc(client, d, speed=7.2)
        assert client.put("/api/lights/tl-1/override", json={"mode": "red"}, headers=ADM).status_code == 200
        seen = []
        for _ in range(8):
            seen.append(ws.receive_json())
            if seen[-1]["mode"] == "red":
                break
        assert seen[-1]["mode"] == "red" and seen[-1]["src"] == "hq"
        client.put("/api/lights/tl-1/override", json={"mode": "normal"}, headers=ADM)
        for _ in range(8):
            msg = ws.receive_json()
            if msg["mode"] == "priority":
                break
        assert msg["mode"] == "priority"


def test_no_fix_does_not_hold_light(client):
    setup_light_and_amb(client)
    for d in (-90, -60, -30):
        post_loc(client, d, speed=7.2)
    snap = client.get("/api/snapshot", headers=ADM).json()
    assert snap["lights"][0]["mode"] == "priority"
    r = post_loc(client, -20, speed=7.2, fix=False).json()
    assert r["accepted"] is False and r["reason"] == "no_fix"
    m.hub.sweep(now=time.monotonic() + 30)       # no good fix for 30 s
    snap = client.get("/api/snapshot", headers=ADM).json()
    assert snap["lights"][0]["mode"] == "normal"


def test_unknown_unit_auto_registers_pending(client):
    r = client.post("/api/location", json={"id": "amb-new", "lat": 30.0, "lng": 76.0}, headers=DEV)
    assert r.status_code == 200 and r.json()["approved"] is False
    ids = [a["id"] for a in client.get("/api/snapshot", headers=ADM).json()["ambulances"]]
    assert "amb-new" in ids


def test_light_ws_rejects_bad_key(client):
    with pytest.raises(Exception):
        with client.websocket_connect("/ws/light/tl-1?key=wrong") as ws:
            ws.receive_json()


def test_hq_ws_snapshot(client):
    setup_light_and_amb(client)
    with client.websocket_connect("/ws/hq?key=adm") as ws:
        snap = ws.receive_json()
        assert snap["type"] == "snapshot" and snap["lights"][0]["id"] == "tl-1"


def test_light_crud_and_unplaced_light_ignored(client):
    with client.websocket_connect("/ws/light/tl-9?key=dev") as ws:      # unknown light self-registers
        ws.receive_json()
        snap = client.get("/api/snapshot", headers=ADM).json()
        assert snap["lights"][0]["placed"] is False
        assert client.patch("/api/lights/tl-9", json={"lat": 30.0}, headers=ADM).status_code == 422
        assert client.patch("/api/lights/tl-9", json={"lat": 30.0, "lng": 76.0, "radius_m": 80}, headers=ADM).status_code == 200
    assert client.delete("/api/lights/tl-9", headers=ADM).status_code == 200
    assert client.delete("/api/lights/tl-9", headers=ADM).status_code == 404


# ---------- firmware ----------
def fake_image(n=200_000, magic=0xE9):
    return bytes([magic]) + bytes((i * 7) % 256 for i in range(n - 1))


def test_firmware_upload_download_and_auth(client, tmp_path):
    img = fake_image()
    # upload needs the admin key
    assert client.post("/api/firmware/ambulance", content=img).status_code == 401
    assert client.post("/api/firmware/ambulance", content=img, headers=DEV).status_code == 401
    # nothing uploaded yet
    assert client.get("/api/firmware/ambulance/info", headers=DEV).status_code == 404
    # validation
    assert client.post("/api/firmware/ambulance", content=b"\xe9" * 50, headers=ADM).status_code == 400
    assert client.post("/api/firmware/ambulance", content=fake_image(magic=0x00), headers=ADM).status_code == 400
    assert client.post("/api/firmware/toaster", content=img, headers=ADM).status_code == 404
    # good upload
    r = client.post("/api/firmware/ambulance", content=img, headers={**ADM, "Content-Type": "application/octet-stream"})
    assert r.status_code == 200
    import hashlib
    md5 = hashlib.md5(img).hexdigest()
    assert r.json()["md5"] == md5 and r.json()["size"] == len(img)
    # device: header key or query key
    assert client.get("/api/firmware/ambulance/info", headers=DEV).json()["md5"] == md5
    assert client.get("/api/firmware/ambulance/info?key=dev").json()["md5"] == md5
    assert client.get("/api/firmware/ambulance/info?key=nope").status_code == 401
    assert client.get("/api/firmware/ambulance/info").status_code == 401
    b = client.get("/api/firmware/ambulance/bin?key=dev")
    assert b.status_code == 200 and b.content == img
    assert b.headers["x-md5"] == md5 and int(b.headers["content-length"]) == len(img)
    # a different kind is still empty; snapshot reports both
    assert client.get("/api/firmware/trafficlight/info?key=dev").status_code == 404
    snap = client.get("/api/snapshot", headers=ADM).json()
    assert snap["firmware"]["ambulance"]["md5"] == md5 and snap["firmware"]["trafficlight"] is None
    # replacing changes the md5
    img2 = fake_image(210_000)
    client.post("/api/firmware/ambulance", content=img2, headers=ADM)
    assert client.get("/api/firmware/ambulance/info?key=dev").json()["md5"] == hashlib.md5(img2).hexdigest()


def test_non_ascii_key_is_rejected_not_crashed(client):
    r = client.get("/api/firmware/ambulance/info", params={"key": "café"})
    assert r.status_code == 401


def test_device_fw_reported_in_snapshot(client):
    client.post("/api/location", json={"id": "amb-1", "lat": 30.0, "lng": 76.0, "fw": "abcd1234"}, headers=DEV)
    with client.websocket_connect("/ws/light/tl-1?key=dev") as ws:
        ws.receive_json()
        ws.send_json({"type": "status", "lamp": "red", "mode": "normal", "rssi": -50, "fw": "ef567890"})
        for _ in range(5):
            snap = client.get("/api/snapshot", headers=ADM).json()
            if snap["lights"][0]["fw"]:
                break
    assert snap["ambulances"][0]["fw"] == "abcd1234"
    assert snap["lights"][0]["fw"] == "ef567890"


# ---------- activity feed ----------
def test_events_and_nearest_in_snapshot(client):
    client.post("/api/lights", json={"id": "tl-1", "name": "Gate", "lat": 30.0, "lng": 76.0, "radius_m": 60}, headers=ADM)
    client.post("/api/ambulances/amb-1/approve", headers=ADM)  # unknown yet -> 404, fine
    client.post("/api/location", json={"id": "amb-1", "lat": 30.0005, "lng": 76.0, "speed_kmh": 30, "course": 180, "sats": 9, "hdop": 1.0}, headers=DEV)
    client.post("/api/ambulances/amb-1/approve", headers=ADM)
    client.put("/api/lights/tl-1/override", json={"mode": "green"}, headers=ADM)
    client.put("/api/lights/tl-1/override", json={"mode": "normal"}, headers=ADM)
    snap = client.get("/api/snapshot", headers=ADM).json()
    texts = [e["text"] for e in snap["events"]]
    assert any("added" in t for t in texts)
    assert any("waiting for approval" in t for t in texts)
    assert any("approved" in t for t in texts)
    assert any("to green" in t for t in texts) and any("to automatic" in t for t in texts)
    assert snap["events"][0]["t"] >= snap["events"][-1]["t"]       # newest first
    assert "server_time" in snap
    assert snap["ambulances"][0]["nearest"] is None                 # no accepted fix yet


def test_zone_events(client):
    client.post("/api/lights", json={"id": "tl-z", "name": "Zone", "lat": 30.0, "lng": 76.0, "radius_m": 80}, headers=ADM)
    client.post("/api/location", json={"id": "amb-z", "lat": 30.0006, "lng": 76.0, "sats": 9, "hdop": 1.0}, headers=DEV)
    client.post("/api/ambulances/amb-z/approve", headers=ADM)
    for i in range(4):   # moving south toward the light, then past it
        client.post("/api/location", json={"id": "amb-z", "lat": 30.0004 - i * 0.0002, "lng": 76.0, "speed_kmh": 36, "course": 180, "sats": 9, "hdop": 1.0}, headers=DEV)
    texts = [e["text"] for e in client.get("/api/snapshot", headers=ADM).json()["events"]]
    assert any("entered Zone" in t for t in texts)
