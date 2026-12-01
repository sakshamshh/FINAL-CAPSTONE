"""Ambulance map: a picture always arrives within the deadline, slow or failed tiles are retried quickly,
one download per tile, and tiles around a pin are fetched in the background."""
import os
os.environ["ADMIN_KEY"] = "adm"
os.environ["DEVICE_KEY"] = "dev"
import tempfile
os.environ["FIRMWARE_DIR"] = tempfile.mkdtemp()
os.environ.pop("SUPABASE_URL", None)
os.environ.pop("SUPABASE_KEY", None)

import io
import threading
import time

from fastapi.testclient import TestClient
from PIL import Image

import app.main as m
from app.mapimg import MapReq, TileSource, render

DEV = {"X-Device-Key": "dev"}
ADM = {"X-Admin-Key": "adm"}
LAT, LNG = 28.6139, 77.2090


def png():
    b = io.BytesIO()
    Image.new("RGB", (256, 256), (240, 238, 232)).save(b, "PNG")
    return b.getvalue()


def settle(t: TileSource, limit=5.0):
    t0 = time.time()
    while t.inflight and time.time() - t0 < limit:
        time.sleep(0.02)
    assert not t.inflight


def test_slow_tiles_do_not_hold_the_picture_and_arrive_for_the_next_one():
    calls = []

    def slow(z, x, y):
        calls.append((z, x, y))
        time.sleep(0.6)
        return png()

    t = TileSource(fetcher=slow)
    t.FRAME_DEADLINE_S = 0.15
    flag = []
    t0 = time.time()
    jpg = render(MapReq(LAT, LNG, None, 17), t, partial=flag)
    assert time.time() - t0 < 0.5 and flag == [True]              # sent on time, with blanks
    assert Image.open(io.BytesIO(jpg)).size == (240, 208)
    n = len(calls)
    flag.clear()
    render(MapReq(LAT, LNG, None, 17), t, partial=flag)           # asks again while they are still downloading
    assert len(calls) == n                                        # no second download of the same tile
    settle(t)
    flag.clear()
    render(MapReq(LAT, LNG, None, 17), t, partial=flag)
    assert flag == [] and len(calls) == n                         # complete now, all from the cache


def test_failed_tile_is_retried_after_a_few_seconds_not_twenty():
    state = {"n": 0}

    def flaky(z, x, y):
        state["n"] += 1
        return None if state["n"] <= 4 else png()

    t = TileSource(fetcher=flaky)
    t.FAIL_COOLDOWN_S = 0.1
    flag = []
    render(MapReq(LAT, LNG, None, 17), t, partial=flag)
    assert flag == [True]
    time.sleep(0.15)
    flag.clear()
    render(MapReq(LAT, LNG, None, 17), t, partial=flag)
    assert flag == []


def test_warm_fetches_around_a_point_once_per_tile_and_skips_when_nothing_moved():
    seen = set()
    lock = threading.Lock()

    def rec(z, x, y):
        with lock:
            seen.add((z, x, y))
        return png()

    t = TileSource(fetcher=rec)
    assert t.warm(LAT, LNG, tag="amb-1") > 0
    settle(t)
    assert {z for z, _, _ in seen} == {16, 17, 18}
    before = len(seen)
    assert t.warm(LAT, LNG, tag="amb-1") == 0                     # same tile, same tag: nothing to do
    assert t.warm(LAT, LNG) == 0                                  # everything is cached already
    assert len(seen) == before
    t0 = time.time()
    flag = []
    render(MapReq(LAT, LNG, None, 17), t, partial=flag)           # the first picture there is instant and complete
    assert flag == [] and time.time() - t0 < 0.5


def test_endpoint_marks_a_partial_picture_and_pin_warms_the_tiles():
    m.hub.__init__()
    m.hq_clients.clear()

    def slow(z, x, y):
        time.sleep(0.4)
        return png()

    m.tiles = TileSource(fetcher=slow)
    m.tiles.FRAME_DEADLINE_S = 0.1
    with TestClient(m.app) as c:
        c.post("/api/location", headers=DEV, json={"id": "amb-1", "lat": LAT, "lng": LNG, "speed_kmh": 0.0,
                                                    "course": 0.0, "sats": 9, "hdop": 0.9, "fix": True})
        r = c.get("/api/nav/amb-1/map.jpg", headers=DEV)
        assert r.status_code == 200 and r.headers.get("x-map-partial") == "1"
        assert Image.open(io.BytesIO(r.content)).size == (240, 208)
        settle(m.tiles)
        r = c.get("/api/nav/amb-1/map.jpg", headers=DEV)
        assert r.status_code == 200 and "x-map-partial" not in r.headers
        # HQ pins the ambulance somewhere new: tiles there start downloading before anyone asks for the picture
        far = (LAT + 0.02, LNG + 0.02)
        assert c.put("/api/ambulances/amb-1/position", headers=ADM, json={"lat": far[0], "lng": far[1]}).status_code == 200
        assert m.tiles.inflight                                        # downloading in the background
        settle(m.tiles)
        r = c.get("/api/nav/amb-1/map.jpg", headers=DEV)
        assert r.status_code == 200 and "x-map-partial" not in r.headers


def test_pinned_ambulance_with_no_job_gets_a_map_and_a_revision_that_follows_the_pin_and_the_lamps():
    m.hub.__init__()
    m.hq_clients.clear()
    m.tiles = TileSource(fetcher=lambda z, x, y: png())
    m.hub.upsert_light("tl-1", "Light 1", LAT, LNG, 50.0)
    with TestClient(m.app) as c:
        post = lambda: c.post("/api/location", headers=DEV, json={"id": "amb-1", "lat": 0.0, "lng": 0.0, "speed_kmh": 0.0,
                                                                  "course": 0.0, "sats": 0, "hdop": 99.0, "fix": False}).json()
        post()
        m.hub.set_approved("amb-1", True)
        assert c.put("/api/ambulances/amb-1/position", headers=ADM, json={"lat": LAT + 0.0003, "lng": LNG}).status_code == 200
        a = post()
        assert a["nav"] is None and a["pos"]["src"] == "manual" and isinstance(a["map_rev"], int) and a["map_rev"] > 0
        assert post()["map_rev"] == a["map_rev"]                              # nothing changed: no redraw
        r = c.get("/api/nav/amb-1/map.jpg", headers=DEV)                      # no job needed for the picture
        assert r.status_code == 200 and Image.open(io.BytesIO(r.content)).size == (240, 208)
        assert c.put("/api/ambulances/amb-1/position", headers=ADM, json={"lat": LAT + 0.0010, "lng": LNG}).status_code == 200
        b = post()
        assert b["map_rev"] != a["map_rev"]                                   # pin moved: redraw
        m.hub.lights["tl-1"].lamp = "green"
        assert post()["map_rev"] != b["map_rev"]                              # lamp colour changed: redraw
