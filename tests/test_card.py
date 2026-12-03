"""The activity picture: vector tile decoding and rendering."""

import gzip
import io
import math

from PIL import Image


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _field(num: int, payload: bytes | int) -> bytes:
    if isinstance(payload, int):
        return _varint(num << 3) + _varint(payload)
    return _varint(num << 3 | 2) + _varint(len(payload)) + payload


def _zz(v: int) -> int:
    return (v << 1) ^ (v >> 31)


def mvt(layer: str, ring: list[tuple[int, int]], kind: str = "lake") -> bytes:
    """One layer, one polygon (clockwise in tile coordinates, as the spec wants)."""
    cmds, x, y = [], 0, 0
    for i, (px, py) in enumerate(ring):
        if i == 0:
            cmds.append(1 | 1 << 3)
        elif i == 1:
            cmds.append(2 | (len(ring) - 1) << 3)
        cmds += [_zz(px - x), _zz(py - y)]
        x, y = px, py
    cmds.append(7 | 1 << 3)
    geom = b"".join(_varint(c) for c in cmds)
    feature = _field(2, b"".join(_varint(t) for t in (0, 0))) + _field(3, 3) + _field(4, geom)
    lyr = (
        _field(15, 2)
        + _field(1, layer.encode())
        + _field(2, feature)
        + _field(3, b"kind")
        + _field(4, _field(1, kind.encode()))
        + _field(5, 4096)
    )
    return _field(3, lyr)


def test_decoder_reads_layers_properties_and_rings():
    from fedisport.domain.card import decode_tile

    ring = [(0, 0), (4096, 0), (4096, 4096), (0, 4096)]
    layers = decode_tile(mvt("water", ring), {"water"})
    ((props, gtype, parts, extent),) = layers["water"]
    assert props == {"kind": "lake"} and gtype == 3 and extent == 4096
    assert parts == [ring + [ring[0]]]
    assert decode_tile(mvt("water", ring), {"roads"}) == {}


def _tile_of(lat, lon, z):
    n = 2**z
    return int((lon + 180) / 360 * n), int(
        (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    )


def test_picture_has_map_route_and_stats(tmp_path):
    from pmtiles.tile import Compression, TileType, zxy_to_tileid
    from pmtiles.writer import Writer

    from fedisport.domain.card import WATER, CardSpec, render

    # a lake filling every zoom-14 tile around the route
    lat, lon = 59.92, 10.74
    archive = tmp_path / "lake.pmtiles"
    lake = gzip.compress(mvt("water", [(0, 0), (4096, 0), (4096, 4096), (0, 4096)]))
    tx, ty = _tile_of(lat, lon, 14)
    with open(archive, "wb") as f:
        w = Writer(f)
        for tid in sorted(
            zxy_to_tileid(14, x, y) for x in range(tx - 3, tx + 4) for y in range(ty - 3, ty + 4)
        ):
            w.write_tile(tid, lake)
        w.finalize(
            {
                "tile_type": TileType.MVT,
                "tile_compression": Compression.GZIP,
                "min_zoom": 14,
                "max_zoom": 14,
                "min_lon_e7": 0,
                "min_lat_e7": 0,
                "max_lon_e7": 0,
                "max_lat_e7": 0,
                "center_zoom": 14,
                "center_lon_e7": 0,
                "center_lat_e7": 0,
            },
            {},
        )
    line = [[lon + i * 0.0001, lat] for i in range(30)]
    spec = CardSpec(
        segments=[(0, line[:15]), (8, line[14:])],
        markers=[(lon + 0.002, lat, "1")],
        title="Lunch run " * 20,
        subtitle="Sunday 22 November 2026 · Oslo",
        byline="@runner@fedisports.no",
        stats=[("Distance", "4.13", "km"), ("Moving time", "23:06", ""), ("Pace", "5:35", "/km")],
        colours={0: "#00806a", 8: "#c43a26", "neutral": "#2f6f62"},
        tile_paths=[str(archive)],
        maxzoom=14,
    )
    img = Image.open(io.BytesIO(render(spec))).convert("RGB")
    assert img.size == (1200, 800)

    def near(a, b):  # 256 colours: a shade off is the same colour
        return all(abs(x - y) <= 4 for x, y in zip(a, b, strict=True))

    assert near(img.getpixel((20, 20)), Image.new("RGB", (1, 1), WATER).getpixel((0, 0)))
    colours = {img.getpixel((x, 285)) for x in range(0, 1200, 2)}
    assert any(c[1] > 100 and c[0] < 40 for c in colours)  # the fast (green) half
    assert any(c[0] > 170 and c[1] < 90 for c in colours)  # the slow (red) half
    assert near(img.getpixel((600, 760)), (251, 250, 247))  # stats panel background

    # without tiles: the same picture on plain paper, and no map credit needed
    spec.tile_paths = []
    plain = Image.open(io.BytesIO(render(spec))).convert("RGB")
    assert plain.getpixel((20, 20)) != img.getpixel((20, 20))
