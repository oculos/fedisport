"""Manually entered activities: the gym, a forgotten watch, older history.

Same `activities` row as uploads, with source="manual", no route and no samples.
They count in totals and federate as text, but never count for records or segments.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Activity, User
from fedisport.domain import sports
from fedisport.domain.gear import set_activity_gear
from fedisport.domain.localtime import default_title


class ManualEntryError(ValueError):
    """Message is safe to show next to the form."""


def parse_duration(text: str) -> int:
    """'45' → 45 min, '45:30' → 45 min 30 s, '1:05:00' → 1 h 5 min. Returns seconds."""
    parts = (text or "").strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(p.isdigit() and len(p) <= 3 for p in parts):
        raise ManualEntryError("Write the duration like 45, 45:30 or 1:05:00")
    nums = [int(p) for p in parts]
    if len(nums) == 1:  # bare number = minutes
        return nums[0] * 60
    if any(n >= 60 for n in nums[1:]):
        raise ManualEntryError("Minutes and seconds must be below 60")
    if len(nums) == 2:  # mm:ss
        return nums[0] * 60 + nums[1]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


@dataclass
class ManualInput:
    sport: str
    day: date
    start: time
    duration: str
    distance: str = ""  # km (or metres for swims), as typed
    title: str = ""
    notes: str = ""
    visibility: str = "followers"
    effort: int | None = None
    elevation: str = ""
    avg_hr: str = ""
    avg_power: str = ""
    pool_length: int | None = None  # 25 | 50 | 0 (open water)
    location: str = ""
    gear_ids: tuple[int, ...] = ()


def _number(text: str, name: str, lo: float, hi: float) -> float | None:
    text = (text or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        raise ManualEntryError(f"{name} must be a number") from None
    if not lo <= value <= hi:
        raise ManualEntryError(f"{name} must be between {lo:g} and {hi:g}")
    return value


async def create_manual_activity(db: AsyncSession, user: User, f: ManualInput) -> Activity:
    if f.sport not in sports.SPORTS:
        raise ManualEntryError("Pick a sport")
    sport = sports.get(f.sport)
    seconds = parse_duration(f.duration)
    if not 60 <= seconds <= 48 * 3600:
        raise ManualEntryError("Duration must be between 1 minute and 48 hours")

    # the form is in the user's wall-clock time; store UTC plus the offset at that moment
    local = datetime.combine(f.day, f.start, tzinfo=ZoneInfo(user.timezone))
    start_utc = local.astimezone(UTC)
    if start_utc > datetime.now(UTC) + timedelta(hours=1):
        raise ManualEntryError("That's in the future")
    offset = local.utcoffset()
    offset_min = int(offset.total_seconds() // 60) if offset is not None else 0

    distance_m: float | None = None
    if sport.distance != "none":
        if sport.key == "swim":
            distance_m = _number(f.distance, "Distance", 25, 50_000)  # swims in metres
        else:
            km = _number(f.distance, "Distance", 0.01, 1000)
            distance_m = km * 1000 if km is not None else None
        if sport.distance == "required" and distance_m is None:
            raise ManualEntryError("Enter the distance")

    extra: dict = {}
    if "pool_length" in sport.extra_fields:
        if f.pool_length not in (*sports.POOL_LENGTHS, 0):
            raise ManualEntryError("Pick a pool length, or open water")
        extra["pool_length_m"] = f.pool_length or None
        extra["open_water"] = f.pool_length == 0
    elevation = (
        _number(f.elevation, "Elevation", 0, 10_000) if "elevation" in sport.extra_fields else None
    )
    avg_hr = _number(f.avg_hr, "Heart rate", 30, 230) if "avg_hr" in sport.extra_fields else None
    avg_power = (
        _number(f.avg_power, "Power", 1, 2500) if "avg_power" in sport.extra_fields else None
    )
    if f.effort is not None and not 1 <= f.effort <= 10:
        raise ManualEntryError("Effort goes from 1 to 10")
    if f.visibility not in ("public", "followers", "private"):
        raise ManualEntryError("Pick who can see it")

    activity = Activity(
        user_id=user.id,
        source="manual",
        sport=sport.key,
        indoor=False,
        title=(f.title.strip() or default_title(sport.key, local, False, None))[:120],
        notes=f.notes.strip()[:5000] or None,
        effort=f.effort,
        start_time=start_utc,
        utc_offset_min=offset_min,
        elapsed_s=seconds,
        moving_s=seconds,
        distance_m=distance_m,
        elevation_gain_m=elevation,
        avg_hr=avg_hr,
        avg_power=avg_power,
        totals_source="manual",
        location_name=f.location.strip()[:120] or None,
        location_source="manual" if f.location.strip() else None,
        extra=extra,
        visibility=f.visibility,
    )
    db.add(activity)
    await db.flush()
    await set_activity_gear(db, user.id, activity, list(f.gear_ids))
    return activity
