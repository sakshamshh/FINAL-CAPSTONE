"""Manual control from HQ: safe green -> red, timed holds, release."""
from app.core import YELLOW_CLEAR_S, Hub


def hub_with_light(lamp="green"):
    h = Hub()
    L = h.upsert_light("tl-1", "Main St", 28.6139, 77.2090, 50.0)
    L.ws = object()
    L.lamp = lamp
    return h, L


def test_green_to_red_goes_through_yellow_then_red():
    h, L = hub_with_light("green")
    h.set_override("tl-1", "red", now=100.0)
    assert h.command_for(L)["mode"] == "yellow"                     # never straight to red
    h.sweep(now=100.0 + YELLOW_CLEAR_S - 0.5)
    assert h.command_for(L)["mode"] == "yellow"
    assert h.sweep(now=100.0 + YELLOW_CLEAR_S + 0.1) is True
    assert h.command_for(L)["mode"] == "red" and L.pending is None


def test_red_from_other_lamps_is_immediate():
    for lamp in ("red", "yellow", "off", None):
        h, L = hub_with_light(lamp)
        h.set_override("tl-1", "red", now=5.0)
        assert h.command_for(L)["mode"] == "red", lamp


def test_green_and_yellow_and_off_are_immediate():
    h, L = hub_with_light("red")
    for m in ("green", "yellow", "off"):
        h.set_override("tl-1", m, now=1.0)
        assert h.command_for(L)["mode"] == m


def test_auto_cancels_a_pending_switch():
    h, L = hub_with_light("green")
    h.set_override("tl-1", "red", now=10.0)
    h.set_override("tl-1", "normal", now=11.0)
    h.sweep(now=30.0)
    assert L.override is None and L.pending is None and h.command_for(L)["mode"] == "normal"


def test_timed_hold_releases_itself():
    h, L = hub_with_light("red")
    h.set_override("tl-1", "green", hold_s=60, now=0.0)
    snap = h.snapshot(now=10.0)["lights"][0]
    assert snap["override"] == "green" and snap["hold_left_s"] == 50
    assert h.sweep(now=59.0) is False and L.override == "green"
    assert h.sweep(now=60.1) is True
    assert L.override is None and h.command_for(L)["mode"] == "normal"
    assert h.snapshot(now=61.0)["lights"][0]["hold_left_s"] is None
    assert any("hold" in e["text"] and "ended" in e["text"] for e in h.events)


def test_hold_without_time_stays_until_released():
    h, L = hub_with_light("red")
    h.set_override("tl-1", "green", now=0.0)
    h.sweep(now=99999.0)
    assert L.override == "green"


def test_all_lights_stop_is_safe_per_light():
    h, L1 = hub_with_light("green")
    L2 = h.upsert_light("tl-2", "Ring Rd", 28.62, 77.21, 50.0)
    L2.ws = object(); L2.lamp = "red"
    h.set_override_all("red", now=0.0)
    assert h.command_for(L1)["mode"] == "yellow" and h.command_for(L2)["mode"] == "red"
    h.sweep(now=YELLOW_CLEAR_S + 1)
    assert h.command_for(L1)["mode"] == "red"
    h.set_override_all("normal", now=20.0)
    assert L1.override is None and L2.override is None


def test_snapshot_says_what_it_is_switching_to():
    h, L = hub_with_light("green")
    h.set_override("tl-1", "red", now=0.0)
    assert h.snapshot(now=1.0)["lights"][0]["switching_to"] == "red"
