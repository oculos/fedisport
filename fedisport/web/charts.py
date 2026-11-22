"""Server-side SVG for route sketches and elevation profiles.

Used where a full map isn't needed (cards, previews, no-JS) and works with a strict CSP.
Takes already privacy-trimmed coordinates only.
"""

import math


def route_path(
    points: list[tuple[float, float]], width: int = 600, height: int = 400, pad: int = 24
) -> str:
    """points: (lat, lon) pairs → SVG path in a width×height box, aspect preserved."""
    if len(points) < 2:
        return ""
    lat0 = sum(p[0] for p in points) / len(points)
    k = math.cos(math.radians(lat0))  # equirectangular is fine at workout scale
    xs = [lon * k for _, lon in points]
    ys = [-lat for lat, _ in points]
    minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
    span = max(maxx - minx, maxy - miny) or 1e-9
    scale = min(
        (width - 2 * pad) / ((maxx - minx) or span),
        (height - 2 * pad) / ((maxy - miny) or span),
    )
    ox = (width - (maxx - minx) * scale) / 2
    oy = (height - (maxy - miny) * scale) / 2
    coords = [
        f"{ox + (x - minx) * scale:.1f},{oy + (y - miny) * scale:.1f}"
        for x, y in zip(xs, ys, strict=True)
    ]
    return "M" + " L".join(coords)


def elevation_area(
    distances: list[float], elevations: list[float | None], width: int = 800, height: int = 140
) -> tuple[str, str]:
    """(line path, closed area path) of elevation over distance."""
    pairs = [(d, e) for d, e in zip(distances, elevations, strict=True) if e is not None]
    if len(pairs) < 2:
        return "", ""
    eles = [e for _, e in pairs]
    lo, hi = min(eles), max(eles)
    rng = (hi - lo) or 1.0
    d0, total = pairs[0][0], (pairs[-1][0] - pairs[0][0]) or 1.0
    pts = [
        ((d - d0) / total * width, height - 8 - (e - lo) / rng * (height - 16)) for d, e in pairs
    ]
    line = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    area = line + f" L{width},{height} L0,{height} Z"
    return line, area
