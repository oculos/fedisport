"""Server-side SVG for route sketches and elevation profiles.

Used where a full map isn't needed (cards, previews, no-JS) and works with a strict CSP.
Takes already privacy-trimmed samples only.
"""

import math

from fedisport.ingest.metrics import cumulative_distance
from fedisport.ingest.model import Sample


def route_path(samples: list[Sample], width: int = 600, height: int = 400, pad: int = 24) -> str:
    pts = [(s.lat, s.lon) for s in samples if s.has_position]
    if len(pts) < 2:
        return ""
    lat0 = sum(p[0] for p in pts) / len(pts)
    k = math.cos(math.radians(lat0))  # equirectangular is fine at workout scale
    xs = [lon * k for _, lon in pts]
    ys = [-lat for lat, _ in pts]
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


def elevation_area(samples: list[Sample], width: int = 600, height: int = 120) -> tuple[str, str]:
    """(line path, closed area path) of elevation over distance."""
    with_ele = [s for s in samples if s.ele is not None]
    if len(with_ele) < 2:
        return "", ""
    dist = cumulative_distance(with_ele, use_device=False)
    eles = [s.ele for s in with_ele]
    lo, hi = min(eles), max(eles)
    rng = (hi - lo) or 1.0
    total = dist[-1] or 1.0
    pts = [
        (d / total * width, height - 8 - (e - lo) / rng * (height - 16))  # type: ignore[operator]
        for d, e in zip(dist, eles, strict=True)
    ]
    line = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    area = line + f" L{width},{height} L0,{height} Z"
    return line, area
