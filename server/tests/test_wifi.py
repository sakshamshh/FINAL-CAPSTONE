"""Wi-Fi positioning and manual pins: the demo must never sit on "no position". A Wi-Fi position never moves a light (pins do: see test_pin.py)."""
import asyncio
import json
import os
os.environ["ADMIN_KEY"] = "adm"
os.environ["DEVICE_KEY"] = "dev"
import tempfile
os.environ["FIRMWARE_DIR"] = tempfile.mkdtemp()
os.environ.pop("SUPABASE_URL", None)
os.environ.pop("SUPABASE_KEY", None)

import time
import httpx
import pytest
from fastapi.testclient import TestClient

import app.main as m
import app.providers as P
from app.core import GPS_FRESH_S, WIFI_FRESH_S, Hub

ADM = {"X-Admin-Key": "adm"}
DEV = {"X-Device-Key": "dev"}
LAT, LNG = 28.6139, 77.2090

APS = [{"m": "a4:2b:b0:11:22:33", "r": -55, "c": 6}, {"m": "f8:1a:67:aa:bb:cc", "r": -70, "c": 11},
       {"m": "00:11:22:33:44:55", "r": -80, "c": 1}]


# ---------- provider ----------
def make_providers(handler):
    return P.Providers(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_clean_aps_drops_hotspots_duplicates_and_junk():
    aps = [{"m": "A4-2B-B0-11-22-33", "r": -60}, {"m": "a4:2b:b0:11:22:33", "r": -50},     # same, keep strongest
           {"m": "02:11:22:33:44:55", "r": -40},                                           # locally administered
           {"m": "nonsense", "r": -40}, {"m": "00:11:22:33:44:56", "r": 5},                # bad mac, bad rssi
           {"m": "00:11:22:33:44:57", "r": -90}]
    out = P.Providers.clean_aps(aps)
    assert [a["m"] for a in out] == ["a4:2b:b0:11:22:33", "00:11:22:33:44:57"]
    assert out[0]["r"] == -50


def test_wifi_locate_ok_and_cached(monkeypatch):
    monkeypatch.setattr(P, "GEO_URL", "https://geo.example/v1/geolocate")
    monkeypatch.setattr(P, "GEO_KEY", "")
    calls = []

    def handler(req: httpx.Request):
        calls.append(json.loads(req.content))
        assert "key" not in req.url.params                       # beaconDB needs no key
        return httpx.Response(200, json={"location": {"lat": LAT, "lng": LNG}, "accuracy": 42.0})

    p = make_providers(handler)
    res, st = asyncio.run(p.wifi_locate(APS))
    assert st == "ok" and res == (LAT, LNG, 42.0)
    assert calls[0]["considerIp"] is False and len(calls[0]["wifiAccessPoints"]) == 3
    res2, _ = asyncio.run(p.wifi_locate(APS))
    assert res2 == res and len(calls) == 1                        # second answer came from the cache


def test_wifi_locate_failure_states(monkeypatch):
    monkeypatch.setattr(P, "GEO_URL", "https://geo.example/v1/geolocate")
    assert asyncio.run(make_providers(lambda r: httpx.Response(404, json={})).wifi_locate(APS)) == (None, "not_found")
    assert asyncio.run(make_providers(lambda r: httpx.Response(500)).wifi_locate(APS)) == (None, "error")
    vague = lambda r: httpx.Response(200, json={"location": {"lat": LAT, "lng": LNG}, "accuracy": 90000})
    assert asyncio.run(make_providers(vague).wifi_locate(APS)) == (None, "not_found")
    assert asyncio.run(make_providers(lambda r: httpx.Response(200)).wifi_locate(APS[:1])) == (None, "no_aps")
    monkeypatch.setattr(P, "GEO_URL", "off")
    assert asyncio.run(make_providers(lambda r: httpx.Response(200)).wifi_locate(APS)) == (None, "off")


def test_ip_or_area_guess_is_never_used_as_a_position(monkeypatch):
    monkeypatch.setattr(P, "GEO_URL", "https://geo.example/v1/geolocate")
    guess = lambda r: httpx.Response(200, json={"location": {"lat": 45.5, "lng": -122.6}, "accuracy": 20000, "fallback": "ipf"})
    assert asyncio.run(make_providers(guess).wifi_locate(APS)) == (None, "not_found")
    tight_guess = lambda r: httpx.Response(200, json={"location": {"lat": 45.5, "lng": -122.6}, "accuracy": 100, "fallback": "ipf"})
    assert asyncio.run(make_providers(tight_guess).wifi_locate(APS)) == (None, "not_found")


def test_requests_identify_the_client():
    seen = {}
    c = P.Providers()
    seen["ua"] = c.client.headers.get("user-agent")
    assert "AmbulancePriorityCapstone" in seen["ua"]


def test_default_provider_is_beacondb_without_a_key():
    assert "beacondb" in P.GEO_URL and P.GEO_KEY == ""
    assert P.Providers(client=httpx.AsyncClient()).wifi_enabled is True


def test_optional_key_is_sent_when_set(monkeypatch):
    monkeypatch.setattr(P, "GEO_URL", "https://geo.example/v1/geolocate")
    monkeypatch.setattr(P, "GEO_KEY", "abc")
    seen = {}

    def handler(req):
        seen["key"] = req.url.params.get("key")
        return httpx.Response(200, json={"location": {"lat": LAT, "lng": LNG}, "accuracy": 30})
    asyncio.run(make_providers(handler).wifi_locate(APS))
    assert seen["key"] == "abc"


# ---------- hub: who wins ----------
def hub():
    h = Hub()
    h.upsert_light("tl-1", "Main St", LAT, LNG, 50.0)
    h.register_ambulance("amb-1", "A1", "van")
    h.set_approved("amb-1", True)
    return h


def gps(h, now, lat=LAT, lng=LNG + 0.0003):
    return h.post_location("amb-1", lat, lng, 20.0, 90.0, 8, 1.0, True, now=now)


def nofix(h, now):
    return h.post_location("amb-1", 0.0, 0.0, 0.0, None, 0, 99.9, False, now=now)


def test_wifi_position_fills_in_when_gps_has_no_fix():
    h = hub()
    nofix(h, 10.0)
    assert h.ambulances["amb-1"].lat is None
    assert h.set_wifi_position("amb-1", LAT + 0.001, LNG, 80.0, now=11.0) is True
    r = nofix(h, 12.0)
    a = h.ambulances["amb-1"]
    assert (a.lat, a.pos_src) == (LAT + 0.001, "wifi") and r["pos"] == {"src": "wifi", "acc": 80}


def test_wifi_never_triggers_a_light():
    h = hub()
    h.set_wifi_position("amb-1", LAT, LNG, 20.0, now=10.0)       # standing right on the light
    nofix(h, 11.0)
    assert h.geo.active_lights("amb-1") == []


def test_fresh_gps_beats_wifi_and_stale_gps_does_not():
    h = hub()
    gps(h, 10.0)
    assert h.set_wifi_position("amb-1", LAT + 0.01, LNG, 50.0, now=11.0) is False
    assert h.ambulances["amb-1"].pos_src == "gps"
    nofix(h, 10.0 + GPS_FRESH_S + 1)                              # GPS silent for a while: Wi-Fi takes over
    assert h.ambulances["amb-1"].pos_src == "wifi"


def test_wifi_expires_to_last_known():
    h = hub()
    h.set_wifi_position("amb-1", LAT, LNG, 50.0, now=10.0)
    nofix(h, 10.0 + WIFI_FRESH_S + 1)
    a = h.ambulances["amb-1"]
    assert a.pos_src == "last" and a.lat == LAT                   # keeps the place, says it is old


def test_manual_pin_beats_wifi_and_clears_when_gps_returns():
    h = hub()
    h.set_wifi_position("amb-1", LAT, LNG, 50.0, now=10.0)
    h.set_manual_position("amb-1", LAT + 0.002, LNG, now=11.0)
    nofix(h, 12.0)
    a = h.ambulances["amb-1"]
    assert (a.pos_src, a.lat) == ("manual", LAT + 0.002)
    h.set_wifi_position("amb-1", LAT, LNG, 50.0, now=13.0)        # a new Wi-Fi answer does not undo the pin
    assert a.pos_src == "manual"
    gps(h, 14.0)
    assert a.pos_src == "gps" and a.manual is None                 # real GPS wins and the pin is dropped
    nofix(h, 14.0 + GPS_FRESH_S + 2)
    assert a.pos_src == "wifi"                                     # the old pin does not come back


def test_clear_manual_falls_back():
    h = hub()
    h.set_wifi_position("amb-1", LAT, LNG, 50.0, now=10.0)
    h.set_manual_position("amb-1", LAT + 0.002, LNG, now=11.0)
    h.clear_manual_position("amb-1", now=12.0)
    assert h.ambulances["amb-1"].pos_src == "wifi"


def test_snapshot_reports_source():
    h = hub()
    h.set_wifi_position("amb-1", LAT, LNG, 61.0, now=10.0)
    s = h.snapshot(now=11.0)["ambulances"][0]
    assert s["pos_src"] == "wifi" and s["pos_acc"] == 61 and s["wifi_state"] == "ok"


# ---------- API ----------
class FakeWifi:
    wifi_enabled = True

    def __init__(self, inner):
        self.inner, self.calls = inner, 0

    def __getattr__(self, k):
        return getattr(self.inner, k)

    async def wifi_locate(self, aps):
        self.calls += 1
        return (LAT + 0.0005, LNG + 0.0005, 70.0), "ok"


@pytest.fixture()
def client(monkeypatch):
    m.hub.__init__()
    m.hq_clients.clear()
    m.wifi_busy.clear(); m.wifi_last.clear()
    fake = FakeWifi(m.providers)
    monkeypatch.setattr(m, "providers", fake)
    with TestClient(m.app) as c:
        c.fake = fake
        yield c


def reg(c):
    c.post("/api/ambulances/register", json={"id": "amb-1", "name": "Unit 1"}, headers=DEV)
    c.post("/api/ambulances/amb-1/approve", headers=ADM)


def post_nofix(c, aps=True):
    body = {"id": "amb-1", "lat": 0, "lng": 0, "sats": 0, "hdop": 99.9, "fix": False}
    if aps:
        body["aps"] = [{"m": a["m"], "r": a["r"], "c": a["c"]} for a in APS]
    return c.post("/api/location", json=body, headers=DEV)


def test_api_no_fix_with_aps_gets_a_wifi_position(client):
    reg(client)
    r = post_nofix(client).json()
    assert r["wifi_ok"] is True and r["nav_ok"] is False
    time.sleep(0.4)                                               # background lookup
    r = post_nofix(client).json()
    assert r["pos"]["src"] == "wifi" and r["pos"]["acc"] == 70
    snap = client.get("/api/snapshot", headers=ADM).json()
    assert snap["wifi_locate"] is True and snap["ambulances"][0]["pos_src"] == "wifi"


def test_api_lookups_are_throttled(client):
    reg(client)
    for _ in range(5):
        post_nofix(client)
    time.sleep(0.4)
    assert client.fake.calls == 1


def test_api_manual_pin_and_clear(client):
    reg(client)
    r = client.put("/api/ambulances/amb-1/position", json={"lat": 28.7, "lng": 77.1}, headers=ADM)
    assert r.status_code == 200 and r.json()["pos"]["src"] == "manual"
    assert client.put("/api/ambulances/amb-1/position", json={"lat": 128.7, "lng": 77.1}, headers=ADM).status_code == 422
    assert client.put("/api/ambulances/amb-1/position", json={"lat": 28.7, "lng": 77.1}).status_code == 401
    assert client.put("/api/ambulances/nope/position", json={"lat": 28.7, "lng": 77.1}, headers=ADM).status_code == 404
    a = client.get("/api/snapshot", headers=ADM).json()["ambulances"][0]
    assert (a["lat"], a["lng"], a["manual"]) == (28.7, 77.1, True)
    assert client.delete("/api/ambulances/amb-1/position", headers=ADM).status_code == 200


def test_api_pinned_ambulance_can_be_dispatched_and_routed(client):
    reg(client)
    client.put("/api/ambulances/amb-1/position", json={"lat": 28.6139, "lng": 77.2090}, headers=ADM)
    r = client.post("/api/missions", json={"amb_id": "amb-1", "lat": 28.62, "lng": 77.22, "label": "Test"}, headers=ADM)
    assert r.status_code == 200, r.text
