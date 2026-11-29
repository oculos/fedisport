"""Speed-coloured routes with km markers, as SVG paths.

Colour is a *diverging* scale around the activity's own typical speed: green for
faster than usual, a light neutral for typical, red for slower. Relative to the
activity itself, so it works for every sport without per-sport thresholds.
Nine steps (0 = fastest … 4 = typical … 8 = slowest) map to CSS tokens --pace-0..8,
which differ in lightness as well as hue so they read with red-green colour blindness.

Inputs are (lat, lon, seconds) triples from LINESTRING M routes. Only the
privacy-trimmed route is ever drawn; the full route is used solely to know how far
from the real start the visible part begins (for honest km numbers).
"""

import math
from dataclasses import dataclass, field

from fedisport.domain import format as fmt
from fedisport.domain import sports
from fedisport.ingest.metrics import haversine

STEPS = 9
MID = 4
SMOOTH_M = 50.0  # speed is averaged over ±50 m so GPS jitter doesn't paint stripes
STOPPED_MS = 0.5
MAX_GAP_S = 30  # same rule as moving time in ingest.metrics
# Differences smaller than this share of typical speed aren't meaningful effort changes:
# each colour arm reaches full strength at no less than ±8% (5:00 vs 5:24/km).
MIN_SPREAD = 0.08

Point = tuple[float, float, float]  # lat, lon, seconds since start


@dataclass
class Segment:
    step: int  # 0..8, or -1 when there's no speed data
    path: str
    label: str  # e.g. "about 5:12/km", for the native tooltip
    coords: list = field(default_factory=list)  # [[lon, lat], …] for the basemap


@dataclass
class Marker:
    x: float
    y: float
    label: str
    lon: float = 0.0
    lat: float = 0.0


@dataclass
class RouteView:
    outline: str = ""
    segments: list[Segment] = field(default_factory=list)
    markers: list[Marker] = field(default_factory=list)
    legend: dict | None = None  # {"slow": "6:20/km", "typical": ..., "fast": ...}
    marker_every_km: int | None = None
    track: list = field(default_factory=list)  # [km from start, x, y] for the chart crosshair
    # owner only: the parts privacy settings hide from everyone else (start and finish)
    hidden: list = field(default_factory=list)  # [{"path": svg d, "coords": [[lon, lat]]}]


def _cumulative(points: list[Point]) -> list[float]:
    out = [0.0]
    for a, b in zip(points, points[1:], strict=False):
        out.append(out[-1] + haversine(a[0], a[1], b[0], b[1]))
    return out


def _projector(points: list[Point], width: int, height: int, pad: int):
    lat0 = sum(p[0] for p in points) / len(points)
    k = math.cos(math.radians(lat0))  # equirectangular is fine at workout scale
    xs = [p[1] * k for p in points]
    ys = [-p[0] for p in points]
    minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
    span = max(maxx - minx, maxy - miny) or 1e-9
    scale = min(
        (width - 2 * pad) / ((maxx - minx) or span), (height - 2 * pad) / ((maxy - miny) or span)
    )
    ox = (width - (maxx - minx) * scale) / 2
    oy = (height - (maxy - miny) * scale) / 2

    def project(lat: float, lon: float) -> tuple[float, float]:
        return ox + (lon * k - minx) * scale, oy + (-lat - miny) * scale

    return project


def smoothed_speeds(dist: list[float], secs: list[float]) -> list[float | None]:
    """Speed at each vertex over a ±SMOOTH_M window (two pointers, linear time).

    Recording gaps longer than MAX_GAP_S (auto-pause, watch stopped) count as paused,
    not as slow movement, so a break doesn't paint its neighbourhood as crawling."""
    moving_t = [0.0]
    for a, b in zip(secs, secs[1:], strict=False):
        dt = b - a
        moving_t.append(moving_t[-1] + (dt if 0 < dt <= MAX_GAP_S else 0.0))
    secs = moving_t
    n, lo, hi = len(dist), 0, 0
    out: list[float | None] = []
    for i in range(n):
        while dist[lo] < dist[i] - SMOOTH_M:
            lo += 1
        while hi + 1 < n and dist[hi + 1] <= dist[i] + SMOOTH_M:
            hi += 1
        dt = secs[hi] - secs[lo]
        out.append((dist[hi] - dist[lo]) / dt if dt > 0 else None)
    return out


def percentile(sorted_vals: list[float], q: float) -> float:
    i = (len(sorted_vals) - 1) * q
    lo, hi = math.floor(i), math.ceil(i)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (i - lo)


def rate_label(sport: str, speed_ms: float) -> str:
    rate = sports.get(sport).rate
    if rate == "pace_km":
        return fmt.pace(1000 / speed_ms)
    if rate == "pace_100m":
        return fmt.pace(100 / speed_ms).replace("/km", "/100 m")
    return f"{speed_ms * 3.6:.1f} km/h"


def _marker_step(total_m: float) -> float:
    if total_m <= 30_000:
        return 1000
    if total_m <= 100_000:
        return 5000
    return 10_000


def build(
    public: list[Point],
    *,
    sport: str,
    full: list[Point] | None = None,
    total_distance_m: float | None = None,
    width: int = 600,
    height: int = 420,
    pad: int = 24,
    markers: bool = True,
    max_points: int = 500,
    show_hidden: bool = False,
    span_m: tuple[float, float | None] | None = None,
) -> RouteView:
    """`show_hidden` (the owner's own view only!) adds the trimmed start and finish from
    `full`, so owners see their whole route and what others don't.

    `span_m`, without `full` (a route from another server, already trimmed): how far
    from the real start the visible route begins and ends, so km markers count from
    the real start. The end may be None (then the drawn length counts)."""
    if len(public) < 2:
        return RouteView()

    # distance of each visible vertex from the *real* start
    dist = _cumulative(public)
    offset, scale = 0.0, 1.0
    if full and len(full) >= 2:
        full_dist = _cumulative(full)
        start_m = public[0][2]
        idx = min(range(len(full)), key=lambda i: abs(full[i][2] - start_m))
        offset = full_dist[idx]
        if total_distance_m and full_dist[-1] > 0:
            scale = total_distance_m / full_dist[-1]  # agree with the official distance
        dist = [(offset + d) * scale for d in dist]
    elif span_m is not None:
        start, end = span_m
        if end is not None and end > start and dist[-1] > 0:
            scale = (end - start) / dist[-1]
        dist = [start + d * scale for d in dist]

    secs = [p[2] for p in public]
    speeds = smoothed_speeds(dist, secs)
    moving = sorted(v for v in speeds if v is not None and v >= STOPPED_MS)
    has_rate = sports.get(sport).rate is not None and len(moving) >= 10 and secs[-1] > secs[0]

    if has_rate:
        p05, med, p95 = (percentile(moving, q) for q in (0.05, 0.5, 0.95))

        def step_for(v: float | None) -> int:
            if v is None or v < STOPPED_MS:
                return STEPS - 1  # stopped reads as slowest
            if v >= med:
                frac = (v - med) / max(p95 - med, med * MIN_SPREAD)
                return MID - round(min(1.0, frac) * MID)
            frac = (med - v) / max(med - p05, med * MIN_SPREAD)
            return MID + round(min(1.0, frac) * MID)

    hidden_parts: list[list[Point]] = []
    if show_hidden and full and len(full) >= 2:
        # privacy only ever cuts the start and the end, so the hidden parts are whatever
        # lies before the first and after the last visible moment (M = seconds)
        head = [p for p in full if p[2] <= public[0][2]]
        tail = [p for p in full if p[2] >= public[-1][2]]
        hidden_parts = [part for part in (head, tail) if len(part) >= 2]
    project = _projector(public + [p for part in hidden_parts for p in part], width, height, pad)

    # thin out for drawing, keeping the first and last vertex
    min_gap = (dist[-1] - dist[0]) / max_points
    keep = [0]
    for i in range(1, len(public) - 1):
        if dist[i] - dist[keep[-1]] >= min_gap:
            keep.append(i)
    keep.append(len(public) - 1)
    xy = {i: project(public[i][0], public[i][1]) for i in keep}

    view = RouteView(outline="M" + " L".join(f"{xy[i][0]:.1f},{xy[i][1]:.1f}" for i in keep))
    for part in hidden_parts:
        step = max(1, len(part) // 150)
        pts = part[::step] + ([part[-1]] if (len(part) - 1) % step else [])
        view.hidden.append(
            {
                "path": "M" + " L".join("{:.1f},{:.1f}".format(*project(p[0], p[1])) for p in pts),
                "coords": [[round(p[1], 6), round(p[0], 6)] for p in pts],
            }
        )

    def ll(i: int) -> list[float]:
        return [round(public[i][1], 6), round(public[i][0], 6)]  # [lon, lat] for the basemap

    # [km from start, x, y, lon, lat]: the chart crosshair moves a dot on sketch or basemap
    view.track = [
        [round(dist[i] / 1000, 3), round(xy[i][0], 1), round(xy[i][1], 1), *ll(i)] for i in keep
    ]

    # group consecutive pieces of the same colour into one path each
    current, pts, coords, vals = None, [], [], []
    for a, b in zip(keep, keep[1:], strict=False):
        window = [v for v in speeds[a : b + 1] if v is not None]
        v = sum(window) / len(window) if window else None
        step = step_for(v) if has_rate else -1
        if step != current and pts:
            avg = sum(vals) / len(vals) if vals else None
            label = f"about {rate_label(sport, avg)}" if has_rate and avg else ""
            view.segments.append(Segment(current, "M" + " L".join(pts), label, coords))
            pts, coords, vals = [pts[-1]], [coords[-1]], []
        if not pts:
            pts, coords = [f"{xy[a][0]:.1f},{xy[a][1]:.1f}"], [ll(a)]
        pts.append(f"{xy[b][0]:.1f},{xy[b][1]:.1f}")
        coords.append(ll(b))
        if v is not None and v >= STOPPED_MS:
            vals.append(v)
        current = step
    if pts:
        avg = sum(vals) / len(vals) if vals else None
        label = f"about {rate_label(sport, avg)}" if has_rate and avg else ""
        view.segments.append(Segment(current, "M" + " L".join(pts), label, coords))

    if markers:
        every = _marker_step(total_distance_m or dist[-1])
        view.marker_every_km = int(every // 1000)
        k = math.floor(dist[0] / every) * every + every
        while k <= dist[-1]:
            for i in range(1, len(dist)):
                if dist[i - 1] < k <= dist[i]:
                    f = (k - dist[i - 1]) / ((dist[i] - dist[i - 1]) or 1)
                    lat = public[i - 1][0] + (public[i][0] - public[i - 1][0]) * f
                    lon = public[i - 1][1] + (public[i][1] - public[i - 1][1]) * f
                    x, y = project(lat, lon)
                    label = f"{int(k // 1000)}"
                    view.markers.append(
                        Marker(round(x, 1), round(y, 1), label, round(lon, 6), round(lat, 6))
                    )
                    break
            k += every

    if has_rate:
        view.legend = {
            "slow": rate_label(sport, p05),
            "typical": rate_label(sport, med),
            "fast": rate_label(sport, p95),
            "kind": "speed" if sports.get(sport).rate == "speed" else "pace",
        }
    return view
