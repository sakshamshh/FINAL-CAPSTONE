import os
os.environ["ADMIN_KEY"] = "adm"
os.environ["DEVICE_KEY"] = "dev"
import tempfile
os.environ["FIRMWARE_DIR"] = tempfile.mkdtemp()
os.environ.pop("SUPABASE_URL", None)
os.environ.pop("SUPABASE_KEY", None)

import io
import time
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import app.main as m
from app import nav
from app.geofence import haversine_m
from app.mapimg import TileSource
from app.nav import Hospital, route_from_osrm, project, next_manoeuvre, T_RIGHT, T_ARRIVE

ADM = {"X-Admin-Key": "adm"}
DEV = {"X-Device-Key": "dev"}
LAT0, LNG0 = 28.6139, 77.2090
MN = 110540.0                         # metres per degree of latitude
ME = 111320.0 * 0.8767                # metres per degree of longitude at this latitude


def at(north_m, east_m=0.0):
    return LAT0 + north_m / MN, LNG0 + east_m / ME


def osrm_L(a, b):
    """OSRM-shaped answer: north/south first, then east/west (one turn)."""
    mid = (b[0], a[1])
    def seg(p, q):
        n = max(2, int(haversine_m(p[0], p[1], q[0], q[1]) / 50))
        return [(p[0] + (q[0] - p[0]) * i / n, p[1] + (q[1] - p[1]) * i / n) for i in range(n + 1)]
    pts = seg(a, mid) + seg(mid, b)[1:]
    d1, d2 = haversine_m(*a, *mid), haversine_m(*mid, *b)
    steps = [{"distance": d1, "name": "Main Road", "maneuver": {"type": "depart", "location": [a[1], a[0]]}}]
    if d2 > 1:
        steps.append({"distance": d2, "name": "Side Street é",
                      "maneuver": {"type": "turn", "modifier": "right" if b[1] > a[1] else "left", "location": [mid[1], mid[0]]}})
    steps.append({"distance": 0, "name": "", "maneuver": {"type": "arrive", "location": [b[1], b[0]]}})
    return {"code": "Ok", "routes": [{"distance": d1 + d2, "duration": (d1 + d2) / 10,
                                      "geometry": {"coordinates": [[p[1], p[0]] for p in pts]},
                                      "legs": [{"steps": steps}]}]}


class FakeProviders:
    def __init__(self):
        self.routes = 0
        self.fail_routes = 0
        self.hospitals_ok = True

    async def route(self, a, b):
        self.routes += 1
        if self.fail_routes > 0:
            self.fail_routes -= 1
            return None
        return route_from_osrm(osrm_L(a, b))

    async def hospitals(self, pos):
        if not self.hospitals_ok:
            return []
        return [Hospital("City Hospital", *at(1500, 0), 1800, 300),
                Hospital("Metro Care Hospital", *at(1000, 800), 2600, 420),
                Hospital("AIIMS Trauma Centre", *at(-900, 1500), 4200, 700)]

    async def close(self):
        pass


def fake_tile(z, x, y):
    b = io.BytesIO()
    Image.new("RGB", (256, 256), (240, 238, 232)).save(b, "PNG")
    return b.getvalue()


@pytest.fixture()
def client():
    m.hub.__init__()
    m.hq_clients.clear()
    m.providers = FakeProviders()
    m.tiles = TileSource(fetcher=fake_tile)
    with TestClient(m.app) as c:
        yield c


def post_loc(c, north=0.0, east=0.0, speed=30.0, course=0.0):
    la, ln = at(north, east)
    return c.post("/api/location", json={"id": "amb-1", "lat": la, "lng": ln, "speed_kmh": speed, "course": course,
                                         "sats": 9, "hdop": 1.0, "fix": True}, headers=DEV)


def ready_unit(c):
    c.post("/api/ambulances/register", json={"id": "amb-1", "name": "Unit 1"}, headers=DEV)
    c.post("/api/ambulances/amb-1/approve", headers=ADM)
    assert post_loc(c).json()["accepted"]


def wait_nav(c, key, north=0.0, east=0.0, tries=60, **kw):
    for _ in range(tries):
        v = post_loc(c, north, east, **kw).json().get("nav")
        if v and key in v:
            return v
        time.sleep(0.03)
    raise AssertionError(f"nav never got {key}: {v}")


# ---------------------------------------------------------------- pure logic
def test_osrm_route_steps_and_progress():
    a, b = at(0), at(1000, 500)
    r = route_from_osrm(osrm_L(a, b))
    assert abs(r.length - 1500) < 15
    kinds = [s.turn for s in r.steps]
    assert kinds == [T_RIGHT, T_ARRIVE]
    assert r.steps[0].street == "Side Street"            # non-ASCII stripped for the small screen font
    p1, off1, _ = project(r, *at(200, 0))
    assert abs(p1 - 200) < 3 and off1 < 2
    s = next_manoeuvre(r, p1)
    assert s.turn == T_RIGHT and abs(s.offset_m - 1000) < 15
    p2, off2, _ = project(r, *at(1000, 300))
    assert abs(p2 - 1300) < 10
    assert next_manoeuvre(r, p2).turn == T_ARRIVE
    _, off3, _ = project(r, *at(300, 120))               # 120 m beside the road
    assert 110 < off3 < 130


def test_lights_on_route_only_counts_close_ones():
    r = route_from_osrm(osrm_L(at(0), at(1000, 500)))
    lights = [("near", *at(400, 8)), ("far", *at(400, -200)), ("corner", *at(1000, 300))]
    nav.compute_lights_on_route(r, lights)
    assert set(r.lights) == {"near", "corner"}
    assert abs(r.lights["near"][0] - 400) < 5 and abs(r.lights["corner"][0] - 1300) < 8


def test_straight_fallback_route():
    r = nav.straight_route(at(0), at(500, 0))
    assert r.approx and abs(r.length - 500) < 5 and r.steps[-1].turn == T_ARRIVE


def test_overpass_parser_keeps_named_hospitals_once():
    from app.providers import parse_overpass
    data = {"elements": [
        {"type": "node", "lat": 28.6, "lon": 77.2, "tags": {"name": "A Hospital", "emergency": "yes"}},
        {"type": "way", "center": {"lat": 28.61, "lon": 77.21}, "tags": {"name": "B Hospital", "name:en": "B Hosp EN"}},
        {"type": "node", "lat": 28.6, "lon": 77.2, "tags": {"name": "A Hospital"}},        # duplicate
        {"type": "node", "lat": 28.5, "lon": 77.1, "tags": {}},                              # no name
    ]}
    out = parse_overpass(data)
    assert [h["name"] for h in out] == ["A Hospital", "B Hosp EN"] and out[0]["emergency"] is True


# ---------------------------------------------------------------- full flow
def test_full_mission_flow(client):
    ready_unit(client)
    client.post("/api/lights", json={"id": "tl-1", "name": "Library crossing", "lat": at(400, 0)[0], "lng": at(400, 0)[1]}, headers=ADM)
    assert post_loc(client).json().get("nav") is None

    # HQ drops a pin 1 km north + 500 m east
    pin = at(1000, 500)
    r = client.post("/api/missions", json={"amb_id": "amb-1", "lat": pin[0], "lng": pin[1], "label": "Accident – Ring Rd"}, headers=ADM)
    assert r.status_code == 200
    v = wait_nav(client, "rem_m")
    assert v["phase"] == "to_patient" and v["dest"] == "Patient" and v["label"].startswith("Accident")
    assert 1450 < v["rem_m"] < 1550 and v["turn"] == T_RIGHT and 950 < v["turn_m"] < 1050
    assert v["light"]["name"] == "Library crossing" and 380 < v["light"]["m"] < 420 and v["light"]["on_route"]
    assert not v["arrive"]

    # drive 300 m: numbers shrink, light gets closer
    v2 = post_loc(client, 300).json()["nav"]
    assert v2["rem_m"] < v["rem_m"] - 250 and 80 < v2["light"]["m"] < 120

    # HQ sees the mission and the line
    snap = client.get("/api/snapshot", headers=ADM).json()
    mi = snap["ambulances"][0]["mission"]
    assert mi["phase"] == "to_patient" and mi["patient"]["lat"] == pytest.approx(pin[0])
    line = client.get("/api/missions/amb-1/route", headers=ADM).json()
    assert len(line["route"]) > 5 and line["rev"] == mi["rev"]

    # near the patient: the button appears
    v3 = post_loc(client, 1000, 450).json()["nav"]
    assert v3["arrive"] and v3["rem_m"] < 120

    # patient on board -> hospital list
    assert client.post("/api/nav/amb-1/pickup", headers=DEV).json()["phase"] == "choose_hospital"
    v4 = wait_nav(client, "hospitals", 1000, 450)
    for _ in range(60):
        v4 = post_loc(client, 1000, 450).json()["nav"]
        if v4.get("hs") == "ready":
            break
        time.sleep(0.03)
    assert v4["phase"] == "choose_hospital" and v4["hs"] == "ready"
    assert [h["n"] for h in v4["hospitals"]][0] == "City Hospital" and v4["hospitals"][0]["s"] == 300

    # choose the second one on the screen
    assert client.post("/api/nav/amb-1/hospital", json={"i": 10}, headers=DEV).status_code == 422
    assert client.post("/api/nav/amb-1/hospital", json={"i": 4}, headers=DEV).status_code == 409
    assert client.post("/api/nav/amb-1/hospital", json={"i": 1}, headers=DEV).json()["dest"] == "Metro Care Hospital"
    v5 = wait_nav(client, "rem_m", 1000, 450)
    assert v5["phase"] == "to_hospital" and v5["dest"] == "Metro Care Hospital" and 300 < v5["rem_m"] < 400

    # the map picture
    r = client.get("/api/nav/amb-1/map.jpg", headers=DEV)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    im = Image.open(io.BytesIO(r.content))
    assert im.size == (240, 208) and len(r.content) <= 19000 and not im.info.get("progressive")
    assert client.get("/api/nav/amb-1/map.jpg").status_code == 401

    # google-style view controls: zoom, drag, whole-trip overview all give a valid, different picture
    def pic(q):
        rr = client.get("/api/nav/amb-1/map.jpg" + q, headers=DEV)
        assert rr.status_code == 200 and len(rr.content) <= 19000, q
        assert Image.open(io.BytesIO(rr.content)).size == (240, 208)
        return rr.content
    base = pic("")
    assert pic("?dz=-2") != base and pic("?dz=1") != base
    assert pic("?px=60&py=-40") != base
    assert pic("?ov=1") != base
    assert client.get("/api/nav/amb-1/map.jpg?dz=9", headers=DEV).status_code == 422
    assert client.get("/api/nav/amb-1/map.jpg?px=999", headers=DEV).status_code == 422

    # handed over
    assert client.post("/api/nav/amb-1/complete", headers=DEV).json()["phase"] == "done"
    assert post_loc(client).json().get("nav") is None
    texts = [e["text"] for e in client.get("/api/snapshot", headers=ADM).json()["events"]]
    assert any("handed the patient over at Metro Care Hospital" in t for t in texts)
    assert any("assigned to Unit 1" in t for t in texts)


def test_reroute_when_off_route(client):
    ready_unit(client)
    pin = at(1000, 0)
    client.post("/api/missions", json={"amb_id": "amb-1", "lat": pin[0], "lng": pin[1], "label": "Test"}, headers=ADM)
    wait_nav(client, "rem_m")
    mi = m.hub.missions.by_amb["amb-1"]
    rev0, calls0 = mi.rev, m.providers.routes
    v = post_loc(client, 300, 300).json()["nav"]          # 300 m off the road
    assert v["off"] is True
    mi.off_since = time.monotonic() - 10                  # pretend it has been off route for a while
    mi.last_route_try = time.monotonic() - 30
    post_loc(client, 300, 300)
    for _ in range(60):
        if m.providers.routes > calls0:
            break
        time.sleep(0.03)
    v = wait_nav(client, "rem_m", 300, 300)
    assert m.providers.routes > calls0 and mi.rev > rev0
    assert v["off"] is False and 950 < v["rem_m"] < 1050   # new route starts where we are now (700 m north, 300 m back west)


def test_routing_service_down_falls_back_to_straight_line(client):
    ready_unit(client)
    m.providers.fail_routes = 99
    pin = at(800, 0)
    client.post("/api/missions", json={"amb_id": "amb-1", "lat": pin[0], "lng": pin[1], "label": "Test"}, headers=ADM)
    v = None
    for _ in range(40):
        mi = m.hub.missions.by_amb["amb-1"]
        mi.last_route_try = 0.0 if mi.route is None else mi.last_route_try      # do not wait the retry gap
        v = post_loc(client).json().get("nav") or {}
        if v.get("rem_m"):
            break
        time.sleep(0.05)
    assert v["approx"] is True and 780 < v["rem_m"] < 820 and v["turn"] == T_ARRIVE


def test_no_hospitals_found_reports_error_and_can_retry(client):
    ready_unit(client)
    pin = at(300, 0)
    client.post("/api/missions", json={"amb_id": "amb-1", "lat": pin[0], "lng": pin[1], "label": "Test"}, headers=ADM)
    wait_nav(client, "rem_m")
    m.providers.hospitals_ok = False
    client.post("/api/nav/amb-1/pickup", headers=DEV)
    for _ in range(60):
        v = post_loc(client).json()["nav"]
        if v.get("hs") == "error":
            break
        time.sleep(0.03)
    assert v["hs"] == "error" and v["hospitals"] == []
    m.providers.hospitals_ok = True
    client.post("/api/nav/amb-1/pickup", headers=DEV)       # the retry button
    for _ in range(60):
        v = post_loc(client).json()["nav"]
        if v.get("hs") == "ready":
            break
        time.sleep(0.03)
    assert v["hs"] == "ready" and len(v["hospitals"]) == 3


def test_hq_controls_and_permissions(client):
    ready_unit(client)
    pin = at(300, 0)
    body = {"amb_id": "amb-1", "lat": pin[0], "lng": pin[1], "label": "Heart attack"}
    assert client.post("/api/missions", json=body).status_code == 401                       # no admin key
    assert client.post("/api/missions", json={**body, "amb_id": "nope"}, headers=ADM).status_code == 404
    client.post("/api/ambulances/register", json={"id": "amb-2"}, headers=DEV)
    assert client.post("/api/missions", json={**body, "amb_id": "amb-2"}, headers=ADM).status_code == 409   # not approved
    assert client.post("/api/missions", json={**body, "lat": 99}, headers=ADM).status_code == 422
    assert client.post("/api/missions", json=body, headers=ADM).status_code == 200
    assert client.post("/api/nav/amb-1/pickup").status_code == 401                          # device key needed
    assert client.post("/api/missions/amb-1/pickup", headers=DEV).status_code == 401        # HQ route is admin only
    assert client.post("/api/missions/amb-1/pickup", headers=ADM).json()["phase"] == "choose_hospital"
    for _ in range(60):
        if m.hub.missions.by_amb["amb-1"].hosp_state == "ready":
            break
        time.sleep(0.03)
    assert client.post("/api/missions/amb-1/hospital", json={"i": 2}, headers=ADM).json()["dest"] == "AIIMS Trauma Centre"
    assert client.delete("/api/missions/amb-1", headers=ADM).status_code == 200
    assert client.delete("/api/missions/amb-1", headers=ADM).status_code == 404
    assert client.get("/api/missions/amb-1/route", headers=ADM).status_code == 404


def test_new_pin_replaces_old_and_revoke_cancels(client):
    ready_unit(client)
    a, b = at(300, 0), at(0, 400)
    client.post("/api/missions", json={"amb_id": "amb-1", "lat": a[0], "lng": a[1], "label": "First"}, headers=ADM)
    client.post("/api/missions", json={"amb_id": "amb-1", "lat": b[0], "lng": b[1], "label": "Second"}, headers=ADM)
    assert m.hub.missions.by_amb["amb-1"].label == "Second"
    client.post("/api/ambulances/amb-1/revoke", headers=ADM)
    assert "amb-1" not in m.hub.missions.by_amb


def test_map_works_without_a_mission_and_needs_a_position(client):
    client.post("/api/ambulances/register", json={"id": "amb-1"}, headers=DEV)
    assert client.get("/api/nav/amb-1/map.jpg", headers=DEV).status_code == 404            # no position yet
    ready_unit(client)
    assert client.get("/api/nav/amb-1/map.jpg", headers=DEV).status_code == 200
