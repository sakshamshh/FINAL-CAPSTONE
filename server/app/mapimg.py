"""Draws the map picture shown on the ambulance screen: OpenStreetMap tiles, the route ahead,
traffic lights, the destination and the ambulance, turned so the direction of travel is up.
Output is a small baseline JPEG (the ESP32 decodes it with TJpg_Decoder)."""
from __future__ import annotations

import io
import math
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

import httpx
from PIL import Image, ImageDraw, ImageFont

TILE_URL = os.getenv("TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
UA = "AmbulancePriorityCapstone/1.0 (student project, github.com/sakshamshh/FINAL-CAPSTONE)"
MAX_BYTES = 19000

BLUE = (29, 95, 196)
ROUTE = (66, 133, 244)         # route fill, the familiar map blue
ROUTE_EDGE = (25, 103, 210)    # route outline
DOT = (66, 133, 244)
RED = (214, 50, 43)
AMBER = (232, 160, 0)
GREEN = (30, 155, 75)
GREY = (120, 128, 134)
LAMP = {"red": RED, "yellow": AMBER, "green": GREEN}


def world_px(lat: float, lng: float, z: int) -> Tuple[float, float]:
    n = 256.0 * (2 ** z)
    s = math.sin(math.radians(max(-85.05, min(85.05, lat))))
    return (lng + 180.0) / 360.0 * n, (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n


def metres_per_px(lat: float, z: int) -> float:
    return 156543.03392 * math.cos(math.radians(lat)) / (2 ** z)


class TileSource:
    def __init__(self, url: str = TILE_URL, capacity: int = 700,
                 fetcher: Optional[Callable[[int, int, int], Optional[bytes]]] = None) -> None:
        self.url = url
        self.capacity = capacity
        self.cache: "OrderedDict[Tuple[int,int,int], Image.Image]" = OrderedDict()
        self.failed: dict = {}
        self.lock = threading.Lock()
        self.fetcher = fetcher or self._http
        self.pool = ThreadPoolExecutor(max_workers=6)
        self._client: Optional[httpx.Client] = None

    def _http(self, z: int, x: int, y: int) -> Optional[bytes]:
        if self._client is None:
            self._client = httpx.Client(timeout=httpx.Timeout(6.0, connect=3.0), headers={"User-Agent": UA},
                                        follow_redirects=True)
        r = self._client.get(self.url.format(z=z, x=x, y=y))
        return r.content if r.status_code == 200 else None

    def _blank(self) -> Image.Image:
        im = Image.new("RGB", (256, 256), (236, 236, 232))
        ImageDraw.Draw(im).rectangle((0, 0, 255, 255), outline=(220, 220, 214))
        return im

    def get(self, z: int, x: int, y: int) -> Image.Image:
        n = 2 ** z
        if y < 0 or y >= n:
            return self._blank()
        x %= n
        key = (z, x, y)
        with self.lock:
            hit = self.cache.get(key)
            if hit is not None:
                self.cache.move_to_end(key)
                return hit
            if self.failed.get(key, 0) > time.time():
                return self._blank()
        try:
            data = self.fetcher(z, x, y)
            if not data:
                raise ValueError("no tile")
            im = Image.open(io.BytesIO(data)).convert("RGB")
            if im.size != (256, 256):
                im = im.resize((256, 256))
        except Exception:  # noqa: BLE001
            with self.lock:
                self.failed[key] = time.time() + 20
            return self._blank()
        with self.lock:
            self.cache[key] = im
            while len(self.cache) > self.capacity:
                self.cache.popitem(last=False)
        return im

    def many(self, z: int, xs: range, ys: range) -> dict:
        keys = [(x, y) for y in ys for x in xs]
        futs = {k: self.pool.submit(self.get, z, k[0], k[1]) for k in keys}
        return {k: f.result() for k, f in futs.items()}


@dataclass
class MapLight:
    lat: float
    lng: float
    state: str = "off"          # red | yellow | green | off
    radius_m: float = 50.0
    priority: bool = False


@dataclass
class MapReq:
    lat: float
    lng: float
    heading: Optional[float]
    zoom: int
    w: int = 240
    h: int = 208
    route: List[Tuple[float, float]] = field(default_factory=list)
    lights: List[MapLight] = field(default_factory=list)
    dest: Optional[Tuple[float, float]] = None
    dest_kind: str = "patient"   # patient | hospital
    amb_y: float = 0.70          # where the (lat, lng) point sits on the picture, fraction of the height
    pan: Tuple[int, int] = (0, 0)   # finger drag in picture pixels: the map slides by this much
    amb: Optional[Tuple[float, float]] = None   # the ambulance marker; None = at (lat, lng)
    overview: bool = False       # whole trip in view, north up, no ambulance-centred anchor


_FONT: dict = {}


def _font(size: int):
    if size not in _FONT:
        try:
            _FONT[size] = ImageFont.load_default(size)
        except Exception:  # noqa: BLE001
            _FONT[size] = ImageFont.load_default()
    return _FONT[size]


def pick_zoom(speed_kmh: float) -> int:
    if speed_kmh >= 60:
        return 15
    if speed_kmh >= 35:
        return 16
    return 17


def render(req: MapReq, tiles: TileSource, max_bytes: int = MAX_BYTES) -> bytes:
    w, h, z = req.w, req.h, req.zoom
    if req.overview:
        ax, ay = w / 2.0, h / 2.0
    else:
        ax, ay = w / 2.0 + req.pan[0], req.amb_y * h + req.pan[1]
    radius = math.hypot(max(ax, w - ax), max(ay, h - ay))
    S = int(2 * math.ceil(radius) + 8)
    wx, wy = world_px(req.lat, req.lng, z)
    ox, oy = int(round(wx - S / 2)), int(round(wy - S / 2))

    canvas = Image.new("RGB", (S, S), (236, 236, 232))
    tx0, tx1 = ox // 256, (ox + S - 1) // 256
    ty0, ty1 = oy // 256, (oy + S - 1) // 256
    got = tiles.many(z, range(tx0, tx1 + 1), range(ty0, ty1 + 1))
    for (tx, ty), im in got.items():
        canvas.paste(im, (tx * 256 - ox, ty * 256 - oy))

    def to_canvas(lat: float, lng: float) -> Tuple[float, float]:
        px, py = world_px(lat, lng, z)
        return px - ox, py - oy

    # route line (turns with the map)
    d = ImageDraw.Draw(canvas)
    if len(req.route) >= 2:
        line = [to_canvas(a, b) for a, b in req.route]
        d.line(line, fill=ROUTE_EDGE, width=11, joint="curve")
        d.line(line, fill=ROUTE, width=7, joint="curve")

    cx = cy = S / 2.0
    theta = 0.0 if req.overview else (req.heading if req.heading is not None else 0.0)
    rot = canvas.rotate(theta, resample=Image.BICUBIC, center=(cx, cy), fillcolor=(236, 236, 232)) if theta else canvas
    left, top = int(round(cx - ax)), int(round(cy - ay))
    pic = rot.crop((left, top, left + w, top + h)).convert("RGBA")

    th = math.radians(theta)
    ct, st = math.cos(th), math.sin(th)

    def to_pic(lat: float, lng: float) -> Tuple[float, float]:
        x, y = to_canvas(lat, lng)
        dx, dy = x - cx, y - cy
        return ax + dx * ct + dy * st, ay - dx * st + dy * ct

    mpp = metres_per_px(req.lat, z)
    layer = Image.new("RGBA", pic.size, (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    for L in req.lights:
        x, y = to_pic(L.lat, L.lng)
        rpx = L.radius_m / mpp
        if -rpx < x < w + rpx and -rpx < y < h + rpx:
            col = LAMP.get(L.state, GREY)
            ld.ellipse((x - rpx, y - rpx, x + rpx, y + rpx), fill=col + ((46 if L.priority else 22),),
                       outline=col + (150,), width=2)
    pic = Image.alpha_composite(pic, layer)
    dr = ImageDraw.Draw(pic)

    for L in req.lights:                                   # lamp dots on top of the rings
        x, y = to_pic(L.lat, L.lng)
        if -12 < x < w + 12 and -12 < y < h + 12:
            col = LAMP.get(L.state, GREY)
            dr.rounded_rectangle((x - 7, y - 11, x + 7, y + 11), radius=5, fill=(40, 44, 48), outline=(255, 255, 255), width=2)
            dr.ellipse((x - 4, y - 4, x + 4, y + 4), fill=col)

    if req.dest is not None:
        x, y = to_pic(*req.dest)
        if 14 <= x <= w - 14 and 16 <= y <= h - 14:
            _pin(dr, x, y, req.dest_kind)
        else:                                              # off the picture: arrow on the edge
            ex, ey = _edge(ax, ay, x, y, w, h, 16)
            ang = math.atan2(y - ay, x - ax)
            _arrow(dr, ex, ey, ang)

    # the ambulance: blue dot with a white ring, soft halo and a cone showing where it is heading
    mlat, mlng = req.amb if req.amb is not None else (req.lat, req.lng)
    mx, my = to_pic(mlat, mlng)
    if -30 < mx < w + 30 and -30 < my < h + 30:
        mark = Image.new("RGBA", pic.size, (0, 0, 0, 0))
        md = ImageDraw.Draw(mark)
        md.ellipse((mx - 20, my - 20, mx + 20, my + 20), fill=DOT + (55,))
        if req.heading is not None:
            a = math.radians((req.heading - theta) % 360.0)      # on the picture, up is the map's heading
            tip = 44
            wedge = [(mx, my)] + [(mx + tip * math.sin(a + dv), my - tip * math.cos(a + dv))
                                  for dv in [i * math.radians(5) for i in range(-8, 9)]]
            md.polygon(wedge, fill=DOT + (95,))
        pic = Image.alpha_composite(pic, mark)
        dr = ImageDraw.Draw(pic)
        dr.ellipse((mx - 11, my - 11, mx + 11, my + 11), fill=(255, 255, 255))
        dr.ellipse((mx - 8, my - 8, mx + 8, my + 8), fill=DOT)

    # scale bar
    for metres in (20, 50, 100, 200, 500, 1000, 2000):
        if 38 <= metres / mpp <= 96:
            break
    px = metres / mpp
    x0, y0 = 8, h - 10
    dr.line((x0, y0, x0 + px, y0), fill=(30, 30, 30), width=3)
    dr.line((x0, y0 - 4, x0, y0 + 4), fill=(30, 30, 30), width=2)
    dr.line((x0 + px, y0 - 4, x0 + px, y0 + 4), fill=(30, 30, 30), width=2)
    label = f"{metres} m" if metres < 1000 else f"{metres // 1000} km"
    dr.text((x0 + 2, y0 - 16), label, font=_font(11), fill=(20, 20, 20), stroke_width=2, stroke_fill=(255, 255, 255))

    out = pic.convert("RGB")
    for q in (64, 54, 44, 36, 28):
        buf = io.BytesIO()
        out.save(buf, "JPEG", quality=q, progressive=False, optimize=False, subsampling=2)
        if buf.tell() <= max_bytes:
            break
    return buf.getvalue()


def _pin(dr: ImageDraw.ImageDraw, x: float, y: float, kind: str) -> None:
    dr.ellipse((x - 13, y - 13, x + 13, y + 13), fill=RED, outline=(255, 255, 255), width=3)
    if kind == "hospital":
        dr.rectangle((x - 3, y - 8, x + 3, y + 8), fill=(255, 255, 255))
        dr.rectangle((x - 8, y - 3, x + 8, y + 3), fill=(255, 255, 255))
    else:
        dr.rectangle((x - 2, y - 8, x + 2, y + 2), fill=(255, 255, 255))
        dr.ellipse((x - 2.5, y + 4, x + 2.5, y + 9), fill=(255, 255, 255))


def _edge(ax: float, ay: float, x: float, y: float, w: int, h: int, inset: int) -> Tuple[float, float]:
    dx, dy = x - ax, y - ay
    ts = []
    if dx > 0: ts.append((w - inset - ax) / dx)
    if dx < 0: ts.append((inset - ax) / dx)
    if dy > 0: ts.append((h - inset - ay) / dy)
    if dy < 0: ts.append((inset - ay) / dy)
    t = min([t for t in ts if t > 0] or [0])
    return ax + dx * t, ay + dy * t


def _arrow(dr: ImageDraw.ImageDraw, x: float, y: float, ang: float) -> None:
    pts = [(14, 0), (-9, -10), (-4, 0), (-9, 10)]
    c, s = math.cos(ang), math.sin(ang)
    poly = [(x + px * c - py * s, y + px * s + py * c) for px, py in pts]
    dr.polygon(poly, fill=RED)
    dr.line(poly + [poly[0]], fill=(255, 255, 255), width=2)


def fit_zoom(points: List[Tuple[float, float]], w: int, h: int, margin: int = 34, lo: int = 11, hi: int = 18) -> Tuple[int, Tuple[float, float]]:
    """Highest zoom at which every point fits in w x h (with a margin), and the point to centre on."""
    lats = [p[0] for p in points]
    lngs = [p[1] for p in points]
    clat, clng = (min(lats) + max(lats)) / 2.0, (min(lngs) + max(lngs)) / 2.0
    for z in range(hi, lo - 1, -1):
        xs = [world_px(la, ln, z)[0] for la, ln in points]
        ys = [world_px(la, ln, z)[1] for la, ln in points]
        if max(xs) - min(xs) <= w - 2 * margin and max(ys) - min(ys) <= h - 2 * margin:
            return z, (clat, clng)
    return lo, (clat, clng)
