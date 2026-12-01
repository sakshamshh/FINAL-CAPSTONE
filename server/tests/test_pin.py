"""An ambulance pinned by HQ triggers a light while the pin is inside the light's radius (backup for a failed GPS)."""
from app.core import Hub, STALE_S

LAT, LNG = 28.6139, 77.2090
NEAR = (LAT + 0.0002, LNG)          # about 22 m from the light
FAR = (LAT + 0.0030, LNG)           # about 330 m


def mk(approve=True):
    h = Hub()
    h.upsert_light("tl-1", "Light 1", LAT, LNG, 50.0)
    h.register_ambulance("amb-1", "Amb 1")
    if approve:
        h.set_approved("amb-1", True)
    return h


def mode(h):
    return h.command_for(h.lights["tl-1"])["mode"]


def gps(h, now, lat=LAT + 0.0010, lng=LNG, speed=30.0, course=180.0):
    return h.post_location("amb-1", lat, lng, speed, course, 9, 0.9, True, now=now)


def test_pin_inside_radius_turns_the_light_to_priority():
    h = mk()
    h.set_manual_position("amb-1", *NEAR, now=1.0)
    assert h.geo.active_lights("amb-1") == ["tl-1"]
    assert mode(h) == "priority"
    assert h.nearest("amb-1")["active"] is True


def test_pin_outside_radius_does_nothing_and_moving_it_out_releases():
    h = mk()
    h.set_manual_position("amb-1", *FAR, now=1.0)
    assert mode(h) == "normal"
    h.set_manual_position("amb-1", *NEAR, now=2.0)
    assert mode(h) == "priority"
    h.set_manual_position("amb-1", *FAR, now=3.0)
    assert mode(h) == "normal"


def test_clearing_the_pin_releases_the_light():
    h = mk()
    h.set_manual_position("amb-1", *NEAR, now=1.0)
    h.clear_manual_position("amb-1", now=2.0)
    assert mode(h) == "normal" and h.geo.active_lights("amb-1") == []


def test_unapproved_ambulance_cannot_trigger_via_pin():
    h = mk(approve=False)
    h.set_manual_position("amb-1", *NEAR, now=1.0)
    assert mode(h) == "normal"
    h.set_approved("amb-1", True)
    h.sweep(now=2.0)                              # approval later: the standing pin now counts
    assert mode(h) == "priority"


def test_pin_holds_the_light_past_the_stale_timeout():
    h = mk()
    h.set_manual_position("amb-1", *NEAR, now=1.0)
    h.sweep(now=1.0 + STALE_S + 30)
    assert mode(h) == "priority"


def test_pin_follows_lights_added_or_moved_afterwards():
    h = mk()
    h.set_manual_position("amb-1", *FAR, now=1.0)
    h.upsert_light("tl-1", "Light 1", FAR[0] + 0.0001, FAR[1], 50.0)       # light is moved next to the pin
    assert h.sweep(now=2.0) is True
    assert mode(h) == "priority"


def test_a_good_gps_fix_replaces_the_pin_and_releases_its_light():
    h = mk()
    h.set_manual_position("amb-1", *NEAR, now=1.0)
    gps(h, 20.0, lat=FAR[0] + 0.01)               # strict fix, far from the light
    a = h.ambulances["amb-1"]
    assert a.pos_src == "gps" and a.manual is None
    assert mode(h) == "normal"


def test_a_weak_gps_fix_also_drops_the_pin_without_leaving_the_light_stuck():
    h = mk()
    h.set_manual_position("amb-1", *NEAR, now=1.0)
    h.post_location("amb-1", FAR[0], FAR[1], 0.0, None, 3, 12.0, True, now=20.0)   # navigation-grade only
    a = h.ambulances["amb-1"]
    assert a.manual is None
    assert mode(h) == "normal"


def test_gps_no_fix_posts_do_not_undo_the_pin():
    h = mk()
    h.set_manual_position("amb-1", *NEAR, now=1.0)
    for t in (2.0, 3.0, 4.0):
        h.post_location("amb-1", 0.0, 0.0, 0.0, None, 0, 99.9, False, now=t)
    assert h.ambulances["amb-1"].pos_src == "manual" and mode(h) == "priority"


def test_wifi_position_still_never_triggers_a_light():
    h = mk()
    h.set_wifi_position("amb-1", LAT, LNG, 20.0, now=1.0)
    h.post_location("amb-1", 0.0, 0.0, 0.0, None, 0, 99.9, False, now=2.0)
    assert mode(h) == "normal"
