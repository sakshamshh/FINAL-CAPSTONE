import math
from app.geofence import Fix, Geofence, LightRef, LEAD_S, haversine_m, bearing_deg

M_PER_DEG = 111194.9
LIGHT = LightRef("L1", 30.0, 76.0, 50.0)


def north(m):            # point m metres north of the light (negative = south)
    return 30.0 + m / M_PER_DEG, 76.0


def run(gf, positions, speed=10.0, course=0.0, start_ts=0.0, hdop=1.0, sats=9):
    last = None
    for i, (lat, lng) in enumerate(positions):
        last = gf.update("a", Fix(lat, lng, start_ts + i, speed, course, sats, hdop), [LIGHT])
    return last


def test_haversine_and_bearing():
    assert abs(haversine_m(30, 76, 30.001, 76) - 111.19) < 0.5
    assert abs(bearing_deg(30, 76, 30.001, 76) - 0) < 0.5
    assert abs(bearing_deg(30, 76, 30, 76.001) - 90) < 0.5


def test_approach_triggers_inside_radius_only():
    gf = Geofence()
    seq = [north(-200 + 10 * i) for i in range(0, 20)]      # 200 m south -> 10 m south
    states = []
    for i, p in enumerate(seq):
        ev = gf.update("a", Fix(*p, ts=i, speed_ms=2.0, course=0.0, sats=9, hdop=1.0), [LIGHT])
        states.append((haversine_m(*p, 30.0, 76.0), ev[0].active))
    assert not any(a for d, a in states if d > 55)
    assert any(a for d, a in states if d < 45)


def test_moving_away_does_not_trigger():
    gf = Geofence()
    seq = [north(-10 - 5 * i) for i in range(10)]            # leaving southwards, course south
    ev = run(gf, seq, speed=2.0, course=180.0)
    assert ev[0].active is False


def test_stationary_does_not_enter_but_stays_if_already_active():
    gf = Geofence()
    ev = run(gf, [north(-30)] * 5, speed=0.0, course=None)
    assert ev[0].active is False                              # parked near a light: no trigger
    gf2 = Geofence()
    run(gf2, [north(-80), north(-60), north(-40)], speed=5.0, course=0.0)
    assert gf2.active_lights("a") == ["L1"]
    ev = gf2.update("a", Fix(*north(-40), ts=10, speed_ms=0.0, course=None, sats=9, hdop=1.0), [LIGHT])
    assert ev[0].active is True                               # stopped at the light: stays green


def test_released_after_passing():
    gf = Geofence()
    run(gf, [north(-60), north(-40), north(-20), north(-5)], speed=8.0, course=0.0)
    assert gf.active_lights("a") == ["L1"]
    ev = gf.update("a", Fix(*north(+15), ts=10, speed_ms=8.0, course=0.0, sats=9, hdop=1.0), [LIGHT])
    assert ev[0].active is True                               # just past, within margin
    ev = gf.update("a", Fix(*north(+30), ts=11, speed_ms=8.0, course=0.0, sats=9, hdop=1.0), [LIGHT])
    assert ev[0].active is False


def test_speed_widens_zone():
    gf = Geofence()
    ev = gf.update("a", Fix(*north(-120), ts=0, speed_ms=15.0, course=0.0, sats=9, hdop=1.0), [LIGHT])
    assert ev[0].radius_m == 15.0 * LEAD_S and ev[0].active is True   # 15 m/s * LEAD_S, beyond the 50 m base
    gf = Geofence()
    ev = gf.update("a", Fix(*north(-120), ts=0, speed_ms=2.0, course=0.0, sats=9, hdop=1.0), [LIGHT])
    assert ev[0].active is False


def test_bad_fixes_rejected():
    gf = Geofence()
    for kw in (dict(valid=False), dict(sats=2), dict(hdop=12.0)):
        f = Fix(*north(-10), ts=0, speed_ms=3.0, course=0.0, **{"sats": 9, "hdop": 1.0, **kw})
        assert gf.update("a", f, [LIGHT]) is None
    assert gf.update("a", Fix(0.0, 0.0, 0, 3.0, 0.0, 9, 1.0), [LIGHT]) is None


def test_glitch_jump_rejected():
    gf = Geofence()
    gf.update("a", Fix(*north(-100), ts=0, speed_ms=3.0, course=0.0, sats=9, hdop=1.0), [LIGHT])
    # 5 km in 1 s
    assert gf.update("a", Fix(*north(+5000), ts=1, speed_ms=3.0, course=0.0, sats=9, hdop=1.0), [LIGHT]) is None


def test_course_derived_when_device_gives_none():
    gf = Geofence()
    pts = [north(-90 + 5 * i) for i in range(12)]
    ev = None
    for i, p in enumerate(pts):
        ev = gf.update("a", Fix(*p, ts=i, speed_ms=None, course=None, sats=9, hdop=1.0), [LIGHT])
    assert ev[0].active is True                                # speed + course derived from positions


def test_deleted_light_releases_zone():
    gf = Geofence()
    run(gf, [north(-60), north(-40), north(-30)], speed=8.0, course=0.0)
    assert gf.active_lights("a") == ["L1"]
    gf.update("a", Fix(*north(-20), ts=20, speed_ms=8.0, course=0.0, sats=9, hdop=1.0), [])
    assert gf.active_lights("a") == []
