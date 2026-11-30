"""Hospital lookup against pretend Overpass / OSRM servers (no internet needed)."""
import asyncio

import httpx

from app import providers as P

DELHI = (28.6139, 77.2090)
OVERPASS_OK = {"elements": [
    {"type": "node", "lat": 28.62, "lon": 77.21, "tags": {"name": "Test Hospital A", "amenity": "hospital"}},
    {"type": "way", "center": {"lat": 28.63, "lon": 77.22}, "tags": {"name": "Test Hospital B", "emergency": "yes"}},
    {"type": "node", "lat": 28.64, "lon": 77.23, "tags": {"name": "Test Hospital C"}},
]}


def make(handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return P.Providers(client=client)


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def test_one_good_mirror_is_enough_even_if_others_fail():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if "overpass" in req.url.host or "mail.ru" in req.url.host:
            if req.url.host == "overpass.kumi.systems":
                return httpx.Response(200, json=OVERPASS_OK)
            return httpx.Response(429, text="busy")
        return httpx.Response(500)                       # OSRM down too: distances are estimated

    prov = make(handler)
    out = run(prov.hospitals(DELHI))
    assert [h.name for h in out][:1] and {h.name for h in out} == {"Test Hospital A", "Test Hospital B", "Test Hospital C"}
    assert all(h.road_m > 0 and h.dur_s > 0 for h in out)


def test_every_mirror_down_uses_built_in_list_near_delhi():
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    out = run(make(handler).hospitals(DELHI))
    names = [h.name for h in out]
    assert "AIIMS New Delhi" in names and len(out) >= 3
    assert out == sorted(out, key=lambda h: h.dur_s)


def test_every_mirror_down_far_from_any_known_hospital_gives_nothing():
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert run(make(handler).hospitals((19.07, 72.87))) == []      # Mumbai: not in the fallback list


def test_results_are_cached_so_repeat_taps_do_not_hit_the_mirrors():
    n = {"overpass": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            n["overpass"] += 1
            return httpx.Response(200, json=OVERPASS_OK)
        return httpx.Response(500)

    prov = make(handler)
    run(prov.hospitals(DELHI))
    first = n["overpass"]
    run(prov.hospitals(DELHI))
    assert first > 0 and n["overpass"] == first
