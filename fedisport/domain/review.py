"""A year in review: what someone did in one calendar year, in their own local time.

Built from the activities the viewer may see (the same condition as the profile), so a
stranger's view of someone's year holds their public activities only. Plain numbers:
sums, counts and the longest of each sport, nothing guessed.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Activity
from fedisport.domain import sports
from fedisport.domain.localtime import local_start

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August",
               "September", "October", "November", "December")  # fmt: skip
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


@dataclass
class Top:
    """One activity that stands out: linked from the page."""

    activity_id: int
    title: str
    when: date
    metres: float
    seconds: float


@dataclass
class SportYear:
    sport: str
    count: int = 0
    metres: float = 0.0
    seconds: float = 0.0  # moving time
    climb_m: float = 0.0
    longest: Top | None = None  # by distance
    longest_time: Top | None = None


@dataclass
class Year:
    year: int
    count: int = 0
    metres: float = 0.0
    seconds: float = 0.0
    climb_m: float = 0.0
    days: int = 0  # days with at least one activity
    streak: int = 0  # most days in a row
    sports: list[SportYear] = field(default_factory=list)  # most time first
    months: list[tuple[str, float, float]] = field(default_factory=list)  # (name, s, m)
    busiest_month: str | None = None
    favourite_day: str | None = None  # the weekday with most activities
    activity_ids: list[int] = field(default_factory=list)


def _streak(days: set[date]) -> int:
    best = run = 0
    prev = None
    for d in sorted(days):
        run = run + 1 if prev is not None and d - prev == timedelta(days=1) else 1
        best, prev = max(best, run), d
    return best


async def year_review(db: AsyncSession, condition, year: int, tz: str) -> Year:
    """`condition`: which activities the viewer may see (social.activities_condition).
    An activity belongs to the year its local start falls in."""
    # a day either side in UTC: the local start decides
    lo = datetime(year, 1, 1, tzinfo=UTC) - timedelta(days=1)
    hi = datetime(year + 1, 1, 1, tzinfo=UTC) + timedelta(days=1)
    rows = (
        await db.execute(
            select(
                Activity.id,
                Activity.sport,
                Activity.title,
                Activity.start_time,
                Activity.utc_offset_min,
                Activity.distance_m,
                Activity.moving_s,
                Activity.elevation_gain_m,
            )
            .where(condition, Activity.start_time >= lo, Activity.start_time < hi)
            .order_by(Activity.start_time)
        )
    ).all()
    y = Year(year)
    by_sport: dict[str, SportYear] = {}
    month_s, month_m = [0.0] * 12, [0.0] * 12
    days: set[date] = set()
    weekdays: Counter[int] = Counter()
    for aid, sport, title, start, offset, metres, moving, climb in rows:
        local = local_start(start, offset, tz)
        if local.year != year:
            continue
        metres, moving, climb = metres or 0.0, moving or 0.0, climb or 0.0
        y.activity_ids.append(aid)
        y.count += 1
        y.seconds += moving
        y.climb_m += climb
        if sports.get(sport).distance != "none":
            y.metres += metres
        days.add(local.date())
        weekdays[local.weekday()] += 1
        month_s[local.month - 1] += moving
        month_m[local.month - 1] += metres
        s = by_sport.setdefault(sport, SportYear(sport))
        s.count += 1
        s.metres += metres
        s.seconds += moving
        s.climb_m += climb
        top = Top(aid, title or sports.label(sport), local.date(), metres, moving)
        if metres and (s.longest is None or metres > s.longest.metres):
            s.longest = top
        if moving and (s.longest_time is None or moving > s.longest_time.seconds):
            s.longest_time = top
    y.sports = sorted(by_sport.values(), key=lambda s: (-s.seconds, -s.count))
    y.days, y.streak = len(days), _streak(days)
    y.months = [(MONTHS[i], month_s[i], month_m[i]) for i in range(12)]
    if y.count:
        y.busiest_month = MONTH_NAMES[max(range(12), key=lambda i: (month_s[i], -i))]
        y.favourite_day = WEEKDAYS[max(range(7), key=lambda d: (weekdays[d], -d))]
    return y
