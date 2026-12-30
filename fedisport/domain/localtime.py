"""Wall-clock time for activities, and the titles that follow from it."""

from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

_ZONES: set[str] | None = None


def valid_timezone(name: str) -> bool:
    global _ZONES
    if _ZONES is None:
        _ZONES = available_timezones()
    return name in _ZONES


def all_timezones() -> list[str]:
    valid_timezone("UTC")
    return sorted(z for z in _ZONES or () if "/" in z or z == "UTC")


def local_start(start_utc: datetime, utc_offset_min: int | None, user_tz: str) -> datetime:
    """The offset the watch recorded wins (it knows where you were); else your profile's zone."""
    if utc_offset_min is not None:
        return start_utc.astimezone(timezone(timedelta(minutes=utc_offset_min)))
    try:
        return start_utc.astimezone(ZoneInfo(user_tz))
    except (ZoneInfoNotFoundError, ValueError):
        return start_utc.astimezone(UTC)


def part_of_day(local: datetime) -> str:
    h = local.hour
    if 5 <= h < 11:
        return "Morning"
    if 11 <= h < 14:
        return "Lunch"
    if 14 <= h < 18:
        return "Afternoon"
    if 18 <= h < 22:
        return "Evening"
    return "Night"


_NOUN = {
    "run": "run",
    "ride": "ride",
    "swim": "swim",
    "walk": "walk",
    "hike": "hike",
    "ski": "cross-country ski",
    "alpine_ski": "alpine ski",
    "strength": "strength session",
    "yoga": "yoga",
    "other": "workout",
}


def default_title(sport: str, local: datetime, indoor: bool, sub_sport: str | None) -> str:
    """'Morning run', 'Treadmill run', 'Indoor ride', 'Pool swim'…"""
    noun = _NOUN.get(sport, "workout")
    if sub_sport == "treadmill":
        return f"Treadmill {noun}"
    if sub_sport == "lap_swimming":
        return "Pool swim"
    if indoor and sport in {"ride", "run", "walk"}:
        return f"Indoor {noun}"
    return f"{part_of_day(local)} {noun}"
