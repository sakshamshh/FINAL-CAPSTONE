"""Traffic light timing set from HQ: validated, pushed to the lights, and a light's own saved values are never overwritten by defaults."""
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
from app.core import LIGHT_CFG_DEFAULTS, Hub, clean_light_cfg

ADM = {"X-Admin-Key": "adm"}


def test_defaults_match_the_firmware_defaults():
    assert LIGHT_CFG_DEFAULTS == {"red_ms": 10000, "green_ms": 8000, "yellow_ms": 3000,
                                  "enter_blinks": 5, "exit_blinks": 3, "blink_on_ms": 500, "blink_off_ms": 400}


@pytest.mark.parametrize("bad", [{"red_ms": 10}, {"enter_blinks": 99}, {"blink_on_ms": "x"}, {"yellow_ms": 1.5},
                                 {"green_ms": True}, "nope"])
def test_bad_values_are_refused(bad):
    with pytest.raises(ValueError):
        clean_light_cfg(bad)


def test_unknown_keys_are_ignored_and_loose_mode_skips_bad_values():
    assert clean_light_cfg({"red_ms": 12000, "evil": 1}) == {"red_ms": 12000}
    assert clean_light_cfg({"red_ms": 5, "green_ms": 9000}, strict=False) == {"green_ms": 9000}


def test_cfg_is_not_sent_to_lights_until_hq_chooses():
    h = Hub()
    l = h.upsert_light("tl-1")
    assert "cfg" not in h.stamped(l)
    h.set_light_cfg({"enter_blinks": 7})
    assert h.stamped(l)["cfg"]["enter_blinks"] == 7 and h.stamped(l)["cfg"]["red_ms"] == 10000


def test_hq_shows_what_the_light_runs_until_hq_chooses():
    h = Hub()
    l = h.upsert_light("tl-1")
    saved = dict(LIGHT_CFG_DEFAULTS, red_ms=20000, enter_blinks=4)
    h.adopt_light_cfg(l, saved)
    assert h.light_cfg == saved and h.light_cfg_set is False       # a restarted server learns it from the light
    h.set_light_cfg({"red_ms": 15000})
    h.adopt_light_cfg(l, saved)                                    # after HQ chose, the light's report no longer overrides
    assert h.light_cfg["red_ms"] == 15000
    assert h.light_cfg_view()["lights_synced"] == 0                # (no websocket attached yet)


def test_incomplete_report_is_ignored():
    h = Hub()
    l = h.upsert_light("tl-1")
    h.adopt_light_cfg(l, {"red_ms": 20000})
    assert h.light_cfg == LIGHT_CFG_DEFAULTS and l.cfg is None


def test_one_blink_must_be_long_enough():
    h = Hub()
    with pytest.raises(ValueError):
        h.set_light_cfg({"blink_on_ms": 100, "blink_off_ms": 100})


def test_reset_goes_back_to_defaults():
    h = Hub()
    h.set_light_cfg({"red_ms": 30000})
    h.set_light_cfg(reset=True)
    assert h.light_cfg == LIGHT_CFG_DEFAULTS and h.light_cfg_set is True


def test_api_roundtrip_and_push_to_a_connected_light():
    m.hub.__init__()
    c = TestClient(m.app)
    assert c.get("/api/settings/lights").status_code == 401
    r = c.get("/api/settings/lights", headers=ADM).json()
    assert r["cfg"] == LIGHT_CFG_DEFAULTS and r["user_set"] is False and "enter_blinks" in r["limits"]
    with c.websocket_connect("/ws/light/tl-1?key=dev") as ws:
        first = ws.receive_json()
        assert first["type"] == "cmd" and "cfg" not in first        # HQ has not chosen: nothing to overwrite
        ws.send_json({"type": "status", "lamp": "red", "mode": "normal", "rssi": -50, "fw": "abc",
                      "cfg": dict(LIGHT_CFG_DEFAULTS, enter_blinks=6)})
        r = c.put("/api/settings/lights", headers=ADM, json={"enter_blinks": 2, "red_ms": 12000})
        assert r.status_code == 200 and r.json()["cfg"]["enter_blinks"] == 2
        got = None
        for _ in range(5):
            msg = ws.receive_json()
            if "cfg" in msg:
                got = msg
                break
        assert got and got["cfg"]["enter_blinks"] == 2 and got["cfg"]["red_ms"] == 12000
        ws.send_json({"type": "status", "lamp": "red", "mode": "normal", "rssi": -50, "fw": "abc", "cfg": got["cfg"]})
        snap = c.get("/api/snapshot", headers=ADM).json()
        assert snap["light_cfg"]["user_set"] is True and snap["light_cfg"]["lights_synced"] == 1
    assert c.put("/api/settings/lights", headers=ADM, json={"red_ms": 5}).status_code == 422
    assert c.put("/api/settings/lights", headers=ADM, json={"blink_on_ms": 100, "blink_off_ms": 100}).status_code == 422
    assert c.post("/api/settings/lights/reset", headers=ADM).json()["cfg"] == LIGHT_CFG_DEFAULTS
