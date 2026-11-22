"""View models: turn stored or computed activities into what templates show."""

from datetime import datetime

from fedisport.domain import format as fmt
from fedisport.domain import sports
from fedisport.web import charts

SPORT_NAMES = {k: v.label for k, v in sports.SPORTS.items()}


def stat_tiles(
    sport: str,
    distance_m: float | None,
    moving_s: float,
    elevation_gain_m: float | None,
    avg_hr: float | None,
) -> list[dict]:
    tiles = []
    if distance_m and sport == "swim":
        tiles.append({"label": "Distance", "value": f"{distance_m:,.0f}", "unit": "m"})
    elif distance_m:
        tiles.append({"label": "Distance", "value": f"{distance_m / 1000:.2f}", "unit": "km"})
    tiles.append({"label": "Moving time", "value": fmt.duration(moving_s), "unit": ""})
    rate = sports.get(sport).rate
    if distance_m and moving_s and rate:
        if rate == "pace_km":
            p = fmt.pace(moving_s / (distance_m / 1000)).removesuffix("/km")
            tiles.append({"label": "Pace", "value": p, "unit": "/km"})
        elif rate == "pace_100m":
            p = fmt.pace(moving_s / (distance_m / 100)).removesuffix("/km")
            tiles.append({"label": "Pace", "value": p, "unit": "/100 m"})
        else:
            tiles.append(
                {"label": "Speed", "value": f"{distance_m / moving_s * 3.6:.1f}", "unit": "km/h"}
            )
    if elevation_gain_m:
        tiles.append({"label": "Elevation", "value": f"{elevation_gain_m:.0f}", "unit": "m"})
    if avg_hr:
        tiles.append({"label": "Heart rate", "value": f"{avg_hr:.0f}", "unit": "bpm"})
    return tiles


def _split_hr(splits: list[dict], streams: dict) -> list[int | None]:
    """Average heart rate within each split, from the downsampled streams."""
    d, hr = streams.get("d") or [], streams.get("hr") or []
    if not d or not any(hr):
        return [None] * len(splits)
    out, start, i = [], 0.0, 0
    for sp in splits:
        end, vals = start + sp["m"], []
        while i < len(d) and d[i] <= end:
            if d[i] >= start and hr[i]:
                vals.append(hr[i])
            i += 1
        out.append(round(sum(vals) / len(vals)) if vals else None)
        start = end
    return out


def split_rows(splits: list[dict], streams: dict | None = None) -> list[dict]:
    """splits: [{"m": metres, "s": seconds}] → rows with pace, avg HR and a relative bar."""
    if not splits:
        return []
    hrs = _split_hr(splits, streams or {})
    paces = [sp["s"] / (sp["m"] / 1000) for sp in splits]
    full = [p for sp, p in zip(splits, paces, strict=True) if sp["m"] >= 1000] or paces
    fastest, slowest = min(full), max(paces)
    return [
        {
            "label": str(i) if sp["m"] >= 1000 else f"{sp['m'] / 1000:.1f}",
            "pace": fmt.pace(p),
            # faster is longer, scaled into 35–100 so slow splits stay visible
            "bar": round(35 + 65 * (slowest - p) / ((slowest - fastest) or 1), 1),
            "fastest": p == fastest and len(splits) > 1,
            "hr": hrs[i - 1],
        }
        for i, (sp, p) in enumerate(zip(splits, paces, strict=True), start=1)
    ]


def activity_view(
    *,
    title: str,
    sport: str,
    start_time: datetime,
    athlete_name: str,
    handle: str,
    distance_m: float | None,
    moving_s: float,
    elevation_gain_m: float | None,
    avg_hr: float | None,
    route_view,  # routeviz.RouteView, already privacy-trimmed
    streams: dict,
    splits: list[dict],
    indoor: bool,
    visibility: str,
    source_note: str,
    privacy: str | None,  # "trimmed" | "exposed" (owner only) | None
) -> dict:
    return {
        "title": title,
        "sport": sport,
        "sport_name": sports.label(sport),
        "start_time": start_time,
        "athlete": {"name": athlete_name, "handle": handle},
        "tiles": stat_tiles(sport, distance_m, moving_s, elevation_gain_m, avg_hr),
        "route": None if indoor or not route_view.outline else route_view,
        "privacy": privacy,
        "charts": charts.stream_charts(streams or {}, sport),
        "splits": split_rows(splits, streams),
        "indoor": indoor,
        "visibility": {
            "public": "Public",
            "followers": "Visible to followers",
            "private": "Only you",
        }[visibility],
        "source_note": source_note,
    }
