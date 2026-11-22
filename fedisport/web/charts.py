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


# --- stacked activity charts (shared distance axis) -------------------------------------

CHART_W, CHART_H = 800, 110


def _thin(n: int, target: int = 320) -> list[int]:
    step = max(1, n // target)
    idx = list(range(0, n, step))
    if idx[-1] != n - 1:
        idx.append(n - 1)
    return idx


def _line(xs: list[float], ys: list[float | None], lo: float, hi: float) -> str:
    """Polyline in the CHART_W×CHART_H box; gaps (None) break the line."""
    rng = (hi - lo) or 1.0
    parts, pen_down = [], False
    for x, y in zip(xs, ys, strict=True):
        if y is None:
            pen_down = False
            continue
        px = x * CHART_W
        py = CHART_H - 6 - (min(max(y, lo), hi) - lo) / rng * (CHART_H - 12)
        parts.append(f"{'L' if pen_down else 'M'}{px:.1f},{py:.1f}")
        pen_down = True
    return " ".join(parts)


def stream_charts(streams: dict, sport: str) -> dict | None:
    """Elevation, heart rate and pace/speed over distance, as SVG paths plus the thinned
    numbers the crosshair needs. None when there's nothing worth charting."""
    from fedisport.domain import sports
    from fedisport.web.routeviz import percentile, rate_label, smoothed_speeds

    d = streams.get("d") or []
    if len(d) < 10 or d[-1] <= 0:
        return None
    t = streams.get("t") or []
    total = d[-1]
    idx = _thin(len(d))
    xs = [d[i] / total for i in idx]
    charts: list[dict] = []
    data: dict = {"d": [round(d[i] / 1000, 3) for i in idx], "total_km": round(total / 1000, 2)}

    ele = streams.get("ele") or []
    ele_vals = [v for v in ele if v is not None]
    if len(ele_vals) >= 10:
        lo, hi = min(ele_vals), max(ele_vals)
        pad = max(5.0, (hi - lo) * 0.1)
        ys = [ele[i] for i in idx]
        path = _line(xs, ys, lo - pad, hi + pad)
        charts.append(
            {
                "key": "ele",
                "title": "Elevation",
                "path": path,
                "area": f"{path} L{CHART_W},{CHART_H} L0,{CHART_H} Z"
                if path.startswith("M")
                else "",
                "top": f"{hi:.0f} m",
                "bottom": f"{lo:.0f} m",
                "summary": f"{lo:.0f}–{hi:.0f} m",
            }
        )
        data["ele"] = [None if v is None else round(v) for v in ys]

    hr = streams.get("hr") or []
    hr_vals = [v for v in hr if v]
    if len(hr_vals) >= 10:
        lo, hi = min(hr_vals), max(hr_vals)
        avg = sum(hr_vals) / len(hr_vals)
        ys = [hr[i] or None for i in idx]
        rng_lo, rng_hi = lo - 3, hi + 3
        avg_y = CHART_H - 6 - (avg - rng_lo) / ((rng_hi - rng_lo) or 1) * (CHART_H - 12)
        charts.append(
            {
                "key": "hr",
                "title": "Heart rate",
                "path": _line(xs, ys, rng_lo, rng_hi),
                "avg_y": round(avg_y, 1),
                "top": f"{hi} bpm",
                "bottom": f"{lo} bpm",
                "summary": f"avg {avg:.0f} · max {hi} bpm",
            }
        )
        data["hr"] = ys

    rate = sports.get(sport).rate
    if rate and len(t) == len(d) and t[-1] > t[0]:
        speeds = smoothed_speeds(d, t)
        moving = sorted(v for v in speeds if v and v >= 0.5)
        if len(moving) >= 10:
            # clamp to the 2nd–98th percentile: stops and GPS spikes don't squash the scale
            lo, hi = percentile(moving, 0.02), percentile(moving, 0.98)
            ys = [speeds[i] if speeds[i] and speeds[i] >= 0.5 else None for i in idx]
            charts.append(
                {
                    "key": "rate",
                    "title": "Speed" if rate == "speed" else "Pace",
                    "path": _line(xs, ys, lo, hi),  # plotted as speed: up = faster, also for pace
                    "top": rate_label(sport, hi),
                    "bottom": rate_label(sport, lo),
                    "summary": "higher is faster",
                }
            )
            data["v"] = [None if v is None else round(v, 3) for v in ys]
            data["rate"] = rate
    if not charts:
        return None
    return {"charts": charts, "data": data, "axis_km": _axis_ticks(total)}


def _axis_ticks(total_m: float) -> list[dict]:
    km = total_m / 1000
    step = next(s for s in (0.5, 1, 2, 5, 10, 20, 50) if km / s <= 8)
    ticks, k = [], 0.0
    while k <= km + 1e-9:
        ticks.append({"x": round(k / km * 100, 2), "label": f"{k:g}"})
        k += step
    return ticks
