"""The activity picture: street map, coloured route and stats in one PNG.

This is what servers that don't speak Fedisport (Mastodon and friends) get: an image
attachment on a plain Note. It's drawn from the privacy-trimmed route only, so it shows
exactly what the activity page shows, and no coordinates travel with it (PNG text
chunks aren't written).

Drawn here with Pillow from the same vector tiles the interactive map uses (no browser,
no tile service): land use, water, buildings and roads in the Protomaps light colours,
toned down so the route stands out. Rendered at 2× and scaled down for smooth lines.
`render` is a pure function of plain data, so it runs in the CPU process pool.
"""

import io
import math
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFont

W, H = 1200, 800
PANEL_H = 230
SS = 2  # supersampling

# Protomaps "light" flavour (basemaps 5.7.2), the lighter variants where there's a choice
EARTH = "#e2dfda"
NO_MAP = "#ebe8e2"
LANDUSE = [
    (
        {
            "park",
            "national_park",
            "protected_area",
            "nature_reserve",
            "golf_course",
            "grass",
            "grassland",
            "allotments",
            "village_green",
            "playground",
            "cemetery",
            "garden",
        },
        "#cfddd5",
    ),
    ({"forest", "wood"}, "#d0ded0"),
    ({"scrub"}, "#cedcd7"),
    ({"hospital"}, "#e4dad9"),
    ({"industrial"}, "#d1dde1"),
    ({"school", "university", "college"}, "#e4ded7"),
    ({"beach"}, "#e8e4d0"),
    ({"sand"}, "#e2e0d7"),
    ({"glacier"}, "#e7e7e7"),
    ({"zoo"}, "#c6dcdc"),
    ({"aerodrome"}, "#dadbdf"),
    ({"pedestrian", "dam"}, "#e3e0d4"),
    ({"pier"}, "#e0e0e0"),
]
LANDCOVER = {
    "forest": "#d6e0d3",
    "grassland": "#d9e0d8",
    "scrub": "#d6dfd9",
    "glacier": "#e7e7e7",
    "barren": "#e2e0d7",
    "farmland": "#dfe0d5",
}
WATER = "#a9e3ec"  # #80deea, a step lighter
BUILDINGS = "#d4d1cc"
CASING = "#d9d6d1"
RAIL = "#a7b1b3"
# kind → (width at zoom 15 in output px, fill)
ROADS = {
    "highway": (7.0, "#ffffff"),
    "major_road": (5.5, "#ffffff"),
    "minor_road": (3.5, "#ffffff"),
    "other": (1.6, "#efedea"),
    "path": (1.6, "#efedea"),
}

PAPER = "#fbfaf7"
INK = "#1f2421"
INK_2 = "#5d6460"
LINE = "#e3e0da"


@dataclass
class CardSpec:
    segments: list  # [(step, [[lon, lat], ...]), ...]; step -1 = no speed data
    markers: list  # [(lon, lat, label), ...]
    title: str
    subtitle: str  # "Sunday 22 November 2026 · Oslo"
    byline: str  # "@ana@example.org"
    stats: list  # [(label, value, unit), ...]
    colours: dict  # step → hex, plus "neutral"
    tile_paths: list = field(default_factory=list)  # PMTiles archives that may hold the tiles
    maxzoom: int = 14
    fonts_dir: str = ""


# --- a minimal Mapbox Vector Tile decoder ------------------------------------------------
# (protobuf by hand: the format is small, and it keeps the dependency list short)


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7


def _fields(buf: bytes):
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            val, i = _varint(buf, i)
        elif wire == 2:
            length, i = _varint(buf, i)
            val, i = buf[i : i + length], i + length
        elif wire == 1:
            val, i = buf[i : i + 8], i + 8
        elif wire == 5:
            val, i = buf[i : i + 4], i + 4
        else:
            raise ValueError("unsupported protobuf wire type")
        yield num, wire, val


def _packed(buf: bytes) -> list[int]:
    out, i = [], 0
    while i < len(buf):
        v, i = _varint(buf, i)
        out.append(v)
    return out


def _value(buf: bytes):
    for num, _wire, val in _fields(buf):
        if num == 1:
            return val.decode("utf-8", "replace")
        if num in (4, 5):
            return val
        if num == 6:
            return (val >> 1) ^ -(val & 1)
        if num == 7:
            return bool(val)
    return None


def _geometry(cmds: list[int]) -> list[list[tuple[int, int]]]:
    """Command stream → list of parts (rings or lines), in tile extent units."""
    parts, cur, x, y, i = [], [], 0, 0, 0
    while i < len(cmds):
        cmd, count = cmds[i] & 7, cmds[i] >> 3
        i += 1
        if cmd == 7:  # ClosePath
            if cur:
                cur.append(cur[0])
            continue
        for _ in range(count):
            dx, dy = cmds[i], cmds[i + 1]
            i += 2
            x += (dx >> 1) ^ -(dx & 1)
            y += (dy >> 1) ^ -(dy & 1)
            if cmd == 1:  # MoveTo
                if cur:
                    parts.append(cur)
                cur = [(x, y)]
            else:
                cur.append((x, y))
    if cur:
        parts.append(cur)
    return parts


def decode_tile(data: bytes, wanted: set[str]) -> dict[str, list[tuple[dict, int, list, int]]]:
    """{layer name: [(properties, geometry type, parts, extent), ...]} for wanted layers."""
    out: dict[str, list] = {}
    for num, _wire, layer in _fields(data):
        if num != 3:
            continue
        name, feats, keys, values, extent = None, [], [], [], 4096
        for n, _w, v in _fields(layer):
            if n == 1:
                name = v.decode()
            elif n == 2:
                feats.append(v)
            elif n == 3:
                keys.append(v.decode())
            elif n == 4:
                values.append(_value(v))
            elif n == 5:
                extent = v
        if name not in wanted:
            continue
        rows = out.setdefault(name, [])
        for f in feats:
            tags, gtype, geom = [], 0, []
            for n, _w, v in _fields(f):
                if n == 2:
                    tags = _packed(v)
                elif n == 3:
                    gtype = v
                elif n == 4:
                    geom = _packed(v)
            props = {keys[tags[k]]: values[tags[k + 1]] for k in range(0, len(tags) - 1, 2)}
            rows.append((props, gtype, _geometry(geom), extent))
    return out


# --- projection ------------------------------------------------------------------------------


def _world(lon: float, lat: float, z: float) -> tuple[float, float]:
    """Web Mercator world pixels (256-px tiles) at fractional zoom z."""
    lat = max(min(lat, 85.0511), -85.0511)
    n = 256 * 2**z
    x = (lon + 180) / 360 * n
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return x, y


def _fit_zoom(bbox, width: float, height: float, pad: float) -> float:
    (x0, y0), (x1, y1) = _world(bbox[0], bbox[3], 0), _world(bbox[2], bbox[1], 0)
    dx, dy = max(x1 - x0, 1e-9), max(y1 - y0, 1e-9)
    z = math.log2(min((width - 2 * pad) / dx, (height - 2 * pad) / dy))
    return max(2.0, min(z, 16.5))


# --- drawing ---------------------------------------------------------------------------------


def _font(spec: CardSpec, name: str, size: float):
    try:
        return ImageFont.truetype(f"{spec.fonts_dir}/{name}.ttf", round(size * SS))
    except OSError:
        return ImageFont.load_default(round(size * SS))


def _tile_reader(paths: list[str]):
    from pmtiles.reader import MmapSource, Reader

    handles = []
    for p in paths:
        try:
            f = open(p, "rb")  # noqa: SIM115 - closed below
        except OSError:
            continue
        handles.append((f, Reader(MmapSource(f))))

    def get(z: int, x: int, y: int) -> bytes | None:
        import gzip

        for _f, reader in handles:
            data = reader.get(z, x, y)
            if data:
                return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data
        return None

    def close():
        for f, _r in handles:
            f.close()

    return get, close


def _draw_basemap(img: Image.Image, spec: CardSpec, z: float, ox: float, oy: float, mh: int):
    """Draw tiles covering the map area. (ox, oy) = world-pixel origin at zoom z."""
    tz = max(0, min(int(math.floor(z)), spec.maxzoom))
    scale = 2 ** (z - tz) * SS  # tile-zoom world px → output px
    n = 2**tz
    tx0, ty0 = int(ox / 2 ** (z - tz) // 256), int(oy / 2 ** (z - tz) // 256)
    tx1 = int((ox + W) / 2 ** (z - tz) // 256)
    ty1 = int((oy + mh) / 2 ** (z - tz) // 256)
    get, close = _tile_reader(spec.tile_paths)
    tiles = []
    try:
        for tx in range(tx0, tx1 + 1):
            for ty in range(max(0, ty0), min(n - 1, ty1) + 1):
                data = get(tz, tx % n, ty)
                if data:
                    layers = decode_tile(
                        data, {"earth", "landcover", "landuse", "water", "buildings", "roads"}
                    )
                    tiles.append((tx, ty, layers))
    finally:
        close()
    if not tiles:
        return False

    def project(tx, ty, extent, parts):
        k = 256 / extent
        return [
            [
                ((tx * 256 + gx * k) * scale - ox * SS, (ty * 256 + gy * k) * scale - oy * SS)
                for gx, gy in part
            ]
            for part in parts
        ]

    def fill(layer: str, colour_for):
        """Polygons by colour; holes cut through a mask per colour."""
        masks: dict[str, Image.Image] = {}
        for tx, ty, layers in tiles:
            for props, gtype, parts, extent in layers.get(layer, []):
                if gtype != 3:
                    continue
                colour = colour_for(props)
                if not colour:
                    continue
                mask = masks.get(colour)
                if mask is None:
                    mask = masks[colour] = Image.new("L", img.size, 0)
                d = ImageDraw.Draw(mask)
                for ring in project(tx, ty, extent, parts):
                    if len(ring) < 3:
                        continue
                    area = sum(
                        a[0] * b[1] - b[0] * a[1] for a, b in zip(ring, ring[1:], strict=False)
                    )
                    d.polygon(ring, fill=255 if area > 0 else 0)  # y down: exterior is clockwise
        for colour, mask in masks.items():
            img.paste(colour, (0, 0), mask)

    def landuse_colour(props):
        kind = props.get("kind")
        for kinds, colour in LANDUSE:
            if kind in kinds:
                return colour
        return None

    fill("landcover", lambda p: LANDCOVER.get(p.get("kind")))
    fill("landuse", landuse_colour)
    fill("water", lambda p: WATER)
    if z >= 13.5:
        fill("buildings", lambda p: BUILDINGS)

    draw = ImageDraw.Draw(img)
    zoom_k = 2 ** ((z - 15) * 0.75)  # roads thin out gently when zoomed out
    order = ["other", "path", "minor_road", "major_road", "highway"]
    roads = []
    for tx, ty, layers in tiles:
        for props, gtype, parts, extent in layers.get("roads", []):
            if gtype != 2 or props.get("is_tunnel"):
                continue
            kind = props.get("kind")
            if kind == "rail":
                roads.append((-1, None, project(tx, ty, extent, parts)))
            elif kind in ROADS:
                roads.append((order.index(kind), kind, project(tx, ty, extent, parts)))
    roads.sort(key=lambda r: r[0])
    for _rank, kind, lines in roads:  # casings first, so crossings merge
        if kind in ("minor_road", "major_road", "highway"):
            w = max(1.0, ROADS[kind][0] * zoom_k) * SS
            for line in lines:
                if len(line) > 1:
                    draw.line(line, fill=CASING, width=round(w + 2 * SS), joint="curve")
    for _rank, kind, lines in roads:
        if kind is None:
            for line in lines:
                if len(line) > 1:
                    draw.line(line, fill=RAIL, width=max(1, round(1.2 * SS)))
            continue
        w, colour = ROADS[kind]
        w = max(0.8, w * zoom_k) * SS
        for line in lines:
            if len(line) > 1:
                draw.line(line, fill=colour, width=round(w), joint="curve")
    return True


def _fit_text(draw, text: str, font, max_w: float) -> str:
    if draw.textlength(text, font=font) <= max_w:
        return text
    while text and draw.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text.rstrip() + "…"


def render(spec: CardSpec) -> bytes:
    mh = H - PANEL_H  # map area height
    img = Image.new("RGB", (W * SS, H * SS), NO_MAP)
    coords = [c for _s, line in spec.segments for c in line]
    has_map = False
    if coords:
        lons, lats = [c[0] for c in coords], [c[1] for c in coords]
        bbox = (min(lons), min(lats), max(lons), max(lats))
        z = _fit_zoom(bbox, W, mh, 70)
        (x0, y0), (x1, y1) = _world(bbox[0], bbox[3], z), _world(bbox[2], bbox[1], z)
        ox, oy = (x0 + x1) / 2 - W / 2, (y0 + y1) / 2 - mh / 2
        if spec.tile_paths:
            map_img = Image.new("RGB", (W * SS, mh * SS), EARTH)
            has_map = _draw_basemap(map_img, spec, z, ox, oy, mh)
            if has_map:
                img.paste(map_img, (0, 0))

        draw = ImageDraw.Draw(img)

        def px(lon, lat):
            x, y = _world(lon, lat, z)
            return (x - ox) * SS, (y - oy) * SS

        lines = [(step, [px(*c) for c in line]) for step, line in spec.segments if len(line) > 1]
        for _step, pts in lines:
            draw.line(pts, fill="#ffffff", width=13 * SS, joint="curve")
        for _step, pts in lines:
            for p in (pts[0], pts[-1]):
                r = 6.5 * SS
                draw.ellipse((p[0] - r, p[1] - r, p[0] + r, p[1] + r), fill="#ffffff")
        for step, pts in lines:
            colour = spec.colours.get(step, spec.colours["neutral"])
            draw.line(pts, fill=colour, width=7 * SS, joint="curve")
            for p in (pts[0], pts[-1]):  # round caps
                r = 3.5 * SS
                draw.ellipse((p[0] - r, p[1] - r, p[0] + r, p[1] + r), fill=colour)
        small = _font(spec, "Inter-SemiBold", 13)
        for lon, lat, label in spec.markers:
            x, y = px(lon, lat)
            r = 13 * SS
            draw.ellipse((x - r, y - r, x + r, y + r), fill="#ffffff", outline=INK, width=2 * SS)
            draw.text((x, y), str(label), font=small, fill=INK, anchor="mm")

    draw = ImageDraw.Draw(img)
    if has_map:  # ODbL: the data needs credit wherever the picture goes
        credit = "© OpenStreetMap contributors"
        f = _font(spec, "Inter-Regular", 13)
        tw = draw.textlength(credit, font=f)
        x1, y1 = W * SS - 10 * SS, mh * SS - 10 * SS
        draw.rounded_rectangle(
            (x1 - tw - 16 * SS, y1 - 24 * SS, x1, y1), radius=6 * SS, fill="#ffffff"
        )
        draw.text((x1 - 8 * SS, y1 - 12 * SS), credit, font=f, fill=INK_2, anchor="rm")

    # the stats panel
    top = mh * SS
    draw.rectangle((0, top, W * SS, H * SS), fill=PAPER)
    draw.line((0, top, W * SS, top), fill=LINE, width=SS)
    m = 48 * SS
    title_f = _font(spec, "InterDisplay-SemiBold", 38)
    sub_f = _font(spec, "Inter-Regular", 19)
    label_f = _font(spec, "Inter-SemiBold", 14)
    value_f = _font(spec, "InterDisplay-SemiBold", 40)
    unit_f = _font(spec, "Inter-Regular", 20)
    by_w = draw.textlength(spec.byline, font=sub_f)
    draw.text((W * SS - m, top + 36 * SS), spec.byline, font=sub_f, fill=INK_2, anchor="ra")
    title = _fit_text(draw, spec.title, title_f, W * SS - 2 * m - by_w - 24 * SS)
    draw.text((m, top + 26 * SS), title, font=title_f, fill=INK)
    draw.text((m, top + 78 * SS), spec.subtitle, font=sub_f, fill=INK_2)
    stats = spec.stats[:4]
    if stats:
        col = (W * SS - 2 * m) / len(stats)
        for i, (label, value, unit) in enumerate(stats):
            x = m + i * col
            if i:
                draw.line(
                    (x - 20 * SS, top + 128 * SS, x - 20 * SS, top + 200 * SS), fill=LINE, width=SS
                )
            draw.text((x, top + 130 * SS), label.upper(), font=label_f, fill=INK_2)
            draw.text((x, top + 156 * SS), value, font=value_f, fill=INK)
            if unit:
                vw = draw.textlength(value, font=value_f)
                draw.text(
                    (x + vw + 6 * SS, top + 196 * SS), unit, font=unit_f, fill=INK_2, anchor="ls"
                )

    out = io.BytesIO()
    # 256 colours: looks the same, a fifth of the size (a map picture went from ~1 MB to
    # ~200 KB). It matters: a boosted post is fetched by every server that sees it, a
    # hundred or more within minutes, and each takes the picture.
    small = img.resize((W, H), Image.LANCZOS).convert("RGB")
    small.quantize(256, method=Image.Quantize.FASTOCTREE).save(out, "PNG", optimize=True)
    return out.getvalue()
