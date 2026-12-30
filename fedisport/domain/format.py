"""Human formatting shared by templates and federated content."""

SPORT_LABEL = {
    "run": "run",
    "ride": "ride",
    "swim": "swim",
    "walk": "walk",
    "hike": "hike",
    "ski": "cross-country ski",
    "alpine_ski": "alpine ski",
    "other": "workout",
}


def duration(seconds: float) -> str:
    s = round(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def distance_km(metres: float) -> str:
    return f"{metres / 1000:.2f} km" if metres < 10_000 else f"{metres / 1000:.1f} km"


def pace(seconds_per_km: float | None) -> str:
    if not seconds_per_km:
        return "–"
    m, s = divmod(round(seconds_per_km), 60)
    return f"{m}:{s:02d}/km"


def speed(kmh: float | None) -> str:
    return f"{kmh:.1f} km/h" if kmh else "–"


def headline(sport: str, distance_m: float, moving_s: float) -> str:
    """'10.2 km run · 52:14 · 5:07/km' (pace for foot sports, speed otherwise)."""
    label = SPORT_LABEL.get(sport, "workout")
    parts = [f"{distance_km(distance_m)} {label}", duration(moving_s)]
    if distance_m > 0 and moving_s > 0:
        if sport in {"run", "walk", "hike"}:
            parts.append(pace(moving_s / (distance_m / 1000)))
        else:
            parts.append(speed(distance_m / moving_s * 3.6))
    return " · ".join(parts)


def roughly(seconds: float | None) -> str:
    """'about 12 min', 'about 1 h 5 min', 'less than a minute' (for time left)."""
    if seconds is None:
        return "estimating…"
    s = max(0, round(seconds))
    if s < 60:
        return "less than a minute"
    m = round(s / 60)
    if m < 60:
        return f"about {m} min"
    h, m = divmod(m, 60)
    return f"about {h} h {m} min" if m else f"about {h} h"


def ago(when) -> str:
    """'just now', '5 min ago', '3 h ago', 'yesterday', '4 days ago', '12 Mar 2025'."""
    from datetime import UTC, datetime

    s = (datetime.now(UTC) - when).total_seconds()
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    if s < 2 * 86400:
        return "yesterday"
    if s < 7 * 86400:
        return f"{int(s // 86400)} days ago"
    return when.strftime("%-d %b %Y")
