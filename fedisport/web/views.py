"""View models: turn stored or computed activities into what templates show."""

from datetime import datetime

from fedisport.domain import format as fmt
from fedisport.domain import laps as lapmod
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


SPLIT_KM = (1, 2, 5, 10)  # the lengths to choose from


def default_split_km(sport: str) -> int:
    """Kilometre splits on foot; on a bike they come every couple of minutes, so 5."""
    return 5 if sports.get(sport).rate == "speed" else 1


def splits_every(streams: dict, step_m: float) -> list[dict]:
    """Splits of any length from the chart data: [{"m", "s"}], the last one partial.
    (Kilometre splits come from the full-resolution track at upload; these are as close
    as 10-metre samples allow, which is well within a second at any length.)"""
    d, t = streams.get("d") or [], streams.get("t") or []
    if len(d) < 2 or len(d) != len(t) or d[-1] < step_m:
        return []
    out, mark, t_prev, d_prev = [], step_m, 0.0, 0.0
    for i in range(1, len(d)):
        while d[i] >= mark:
            f = (mark - d[i - 1]) / ((d[i] - d[i - 1]) or 1)
            at = t[i - 1] + f * (t[i] - t[i - 1])
            out.append({"m": round(mark - d_prev, 1), "s": round(at - t_prev, 1)})
            t_prev, d_prev, mark = at, mark, mark + step_m
    if d[-1] - d_prev >= 50:  # what's left past the last whole split
        out.append({"m": round(d[-1] - d_prev, 1), "s": round(t[-1] - t_prev, 1)})
    return out


def split_rows(splits: list[dict], streams: dict | None = None, sport: str = "run",
               split_km: int = 1) -> list[dict]:  # fmt: skip
    """splits: [{"m": metres, "s": seconds}] → rows with pace (speed on a bike), avg HR
    and a relative bar."""
    if not splits:
        return []
    hrs = _split_hr(splits, streams or {})
    step = split_km * 1000
    speed = sports.get(sport).rate == "speed"
    paces = [sp["s"] / (sp["m"] / 1000) for sp in splits]
    full = [p for sp, p in zip(splits, paces, strict=True) if sp["m"] >= step * 0.999] or paces
    fastest, slowest = min(full), max(paces)
    done = 0.0
    labels = []
    for sp in splits:
        done += sp["m"]
        labels.append(f"{round(done / 1000):g}" if sp["m"] >= step * 0.999
                      else f"{done / 1000:.1f}")  # fmt: skip
    return [
        {
            "label": labels[i - 1],
            "pace": f"{3600 / p:.1f}" if speed else fmt.pace(p),
            # faster is longer, scaled into 35–100 so slow splits stay visible
            "bar": round(35 + 65 * (slowest - p) / ((slowest - fastest) or 1), 1),
            "fastest": p == fastest and len(splits) > 1,
            "hr": hrs[i - 1],
        }
        for i, (sp, p) in enumerate(zip(splits, paces, strict=True), start=1)
    ]


KIND = {
    "warmup": "Warm-up",
    "active": "Work",
    "interval": "Work",
    "rest": "Rest",
    "recovery": "Recovery",
    "cooldown": "Cool-down",
}


def _rate(sport: str, metres: float, seconds: float) -> str:
    rate = sports.get(sport).rate
    if not metres or not seconds:
        return "–"
    if rate == "pace_100m":
        return fmt.pace(seconds / (metres / 100)).replace("/km", "/100 m")
    if rate == "speed":
        return fmt.speed(metres / seconds * 3.6)
    return fmt.pace(seconds / (metres / 1000))


def lap_rows(laps: list[dict] | None, sport: str, show_hr: bool) -> dict | None:
    """The device's laps as a table, or None when they'd only repeat the km splits.
    Work/rest kinds appear only when the file tagged them (see domain/laps.py)."""
    if not lapmod.worth_showing(laps):
        return None
    tagged = lapmod.structured(laps)
    stepped = lapmod.has_steps(laps)
    speeds = []
    for lap in laps:
        m, s = lap.get("m") or 0, lapmod.duration_s(lap) or 0
        work = not tagged or lapmod.is_work(lap, stepped)
        # short laps (the lap press ending a rep, stopping the watch) can't win "fastest"
        speeds.append(m / s if m >= 200 and s > 0 and work else None)
    ranked = [v for v in speeds if v]
    fastest, slowest = (max(ranked), min(ranked)) if ranked else (None, None)
    rows = []
    for i, (lap, v) in enumerate(zip(laps, speeds, strict=True), start=1):
        m, s = lap.get("m") or 0, lapmod.duration_s(lap) or 0
        kind = KIND.get(lap.get("intensity")) if tagged else None
        if kind == "Work" and not lapmod.is_work(lap, stepped):
            kind = "After"  # tagged active, but recorded once the workout had ended
        rows.append(
            {
                "n": i,
                "kind": kind,
                "easy": tagged and kind not in ("Work", None),
                "distance": f"{m:,.0f} m" if sport == "swim" or m < 1000 else fmt.distance_km(m),
                "time": fmt.duration(s) if s else "–",
                "rate": _rate(sport, m, s),
                "hr": lap.get("hr") if show_hr else None,
                "bar": round(35 + 65 * (v - slowest) / ((fastest - slowest) or 1), 1) if v else 0,
                "fastest": v is not None and v == fastest and len(ranked) > 1,
            }
        )
    return {
        "rows": rows,
        "tagged": tagged,
        "has_hr": any(r["hr"] for r in rows),
        "rate_label": {"pace_km": "Pace", "pace_100m": "Pace"}.get(sports.get(sport).rate, "Speed"),
    }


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
    laps: list[dict] | None = None,
    show_health: bool = False,
    split_km: int = 1,
    avg_power: float | None = None,
    show_temperature: bool = True,
) -> dict:
    """show_health: heart rate is health data (a GDPR special category), so it's the
    owner's only. It's dropped here, before tiles, charts, splits and laps are built,
    so no template can leak it. Safe by default: callers opt in for the owner."""
    streams = streams or {}
    has_hr = bool(avg_hr) or any(streams.get("hr") or [])
    if not show_health:
        avg_hr = None
        streams = {k: v for k, v in streams.items() if k != "hr"}
    return {
        "title": title,
        "sport": sport,
        "sport_name": sports.label(sport),
        "start_time": start_time,
        "athlete": {"name": athlete_name, "handle": handle},
        "tiles": stat_tiles(sport, distance_m, moving_s, elevation_gain_m, avg_hr),
        "route": None if indoor or not route_view.outline else route_view,
        "privacy": privacy,
        "charts": charts.stream_charts(streams, sport, avg_power, show_temperature),
        "splits": split_rows(splits, streams, sport, split_km),
        "split_km": split_km,
        "split_head": "km/h" if sports.get(sport).rate == "speed" else "Pace",
        # the lengths that give at least two splits; none to choose from without a track
        "split_choices": [k for k in SPLIT_KM if (distance_m or 0) >= 2 * k * 1000]
        if len(streams.get("d") or []) > 1
        else [],
        "laps": lap_rows(laps, sport, show_health),
        # tell the owner who sees it (needless on an activity only they can see)
        "health_private": show_health and has_hr and visibility != "private",
        "workout": lapmod.interval_label(laps),
        "indoor": indoor,
        "visibility": {
            "public": "Public",
            "followers": "Visible to followers",
            "private": "Only you",
        }[visibility],
        "source_note": source_note,
    }


BEST_SPORT_ORDER = ("run", "ride", "swim", "walk", "hike", "ski", "alpine_ski")


def bests_view(bests: list, tz: str) -> list[dict]:
    """Profile cards: one per sport (most-recorded sports first), each row a best with
    time, pace or speed, date and a link."""
    from fedisport.domain.localtime import local_start

    by_sport: dict[str, list] = {}
    for b in bests:
        by_sport.setdefault(b.sport, []).append(b)
    cards = []
    for sport in sorted(
        by_sport, key=lambda s: BEST_SPORT_ORDER.index(s) if s in BEST_SPORT_ORDER else 99
    ):
        rows = []
        for b in by_sport[sport]:
            rows.append(
                {
                    "label": b.label,
                    "value": fmt.duration(b.seconds)
                    if b.key != "longest"
                    else (f"{b.metres:,.0f} m" if sport == "swim" else fmt.distance_km(b.metres)),
                    "rate": _rate(sport, b.metres, b.seconds),
                    "when": local_start(b.start_time, b.utc_offset_min, tz).strftime("%-d %b %Y"),
                    "url": f"/activities/{b.activity_id}",
                    "title": b.title,
                }
            )
        cards.append({"sport": sports.label(sport), "rows": rows})
    return cards


def best_badges(bests: list, activity_id: int) -> list[str]:
    """'Best 5 km', 'Longest run': the bests this activity currently holds."""
    out = []
    for b in bests:
        if b.activity_id == activity_id:
            out.append(
                f"Longest {sports.get(b.sport).noun}" if b.key == "longest" else f"Best {b.label}"
            )
    return out
