"""A weak GPS fix may move the map dot and navigation, but must never trigger a light."""
from app.core import Hub

LAT, LNG = 28.6139, 77.2090


def hub():
    h = Hub()
    h.upsert_light("tl-1", "Main St", LAT, LNG, 50.0)
    h.register_ambulance("amb-1", "A1", "van")
    h.set_approved("amb-1", True)
    return h


def post(h, lat, lng, sats, hdop, now, fix=True):
    return h.post_location("amb-1", lat, lng, 20.0, 90.0, sats, hdop, fix, now=now)


def test_good_fix_is_accepted_and_nav_ok():
    h = hub()
    r = post(h, LAT, LNG + 0.0003, 8, 1.2, 10.0)
    assert r["accepted"] and r["nav_ok"]


def test_three_sats_moves_dot_but_never_triggers_a_light():
    h = hub()
    r = post(h, LAT, LNG + 0.0003, 3, 8.0, 10.0)           # ~30 m from the light, weak signal
    assert not r["accepted"] and r["nav_ok"] and r["reason"] in ("few_sats", "high_hdop")
    assert h.ambulances["amb-1"].lat == LAT
    assert h.geo.active_lights("amb-1") == []


def test_two_sats_or_awful_hdop_is_not_usable_even_for_navigation():
    h = hub()
    assert not post(h, LAT, LNG, 2, 2.0, 10.0)["nav_ok"]
    assert not post(h, LAT, LNG, 7, 20.0, 11.0)["nav_ok"]
    assert h.ambulances["amb-1"].lat is None


def test_weak_fix_that_jumps_is_rejected():
    h = hub()
    assert post(h, LAT, LNG, 8, 1.0, 10.0)["nav_ok"]
    r = post(h, LAT + 0.5, LNG, 3, 8.0, 11.0)               # 55 km in 1 s
    assert not r["nav_ok"]


def test_no_fix_is_never_usable():
    h = hub()
    assert not post(h, 0.0, 0.0, 0, 99.9, 10.0, fix=False)["nav_ok"]
