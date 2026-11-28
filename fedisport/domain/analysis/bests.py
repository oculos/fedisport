"""Personal bests, picked at read time from activity_metrics.

Not a stored per-user table on purpose: which bests someone sees depends on which
activities they may see (a visitor gets bests from public activities only), so the
caller passes the same visibility condition the feed uses."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Activity, ActivityMetric
from fedisport.domain.analysis import best_efforts


@dataclass(frozen=True, slots=True)
class Best:
    sport: str
    key: str  # best_5000 | longest
    label: str  # "5 km", "Longest"
    metres: float
    seconds: float
    activity_id: int
    title: str
    start_time: datetime
    utc_offset_min: int | None


_LABELS = {
    best_efforts.key(m): (label, m)
    for targets in best_efforts.DISTANCES.values()
    for m, label in targets
}


@dataclass(frozen=True, slots=True)
class _Row:
    id: int
    sport: str
    title: str
    start_time: datetime
    utc_offset_min: int | None
    distance_m: float
    moving_s: float


def _counts(a=Activity):
    # recorded, outdoor activities only: manual entries and treadmill/trainer distances
    # (calibrated footpods, wheel sensors) don't make records, nor what the owner excluded
    return (a.source == "file") & (a.indoor.is_(False)) & (a.counts_for_records.is_(True))


# Just what a Best needs. Never select whole activities here: the query sorts one row per
# metric (~10 per activity), and dragging the streams JSONB through that sort spilled
# gigabytes to pgsql_tmp and filled the disk.
_COLS = (
    Activity.id,
    Activity.sport,
    Activity.title,
    Activity.start_time,
    Activity.utc_offset_min,
    Activity.distance_m,
    Activity.moving_s,
)


async def personal_bests(db: AsyncSession, condition) -> list[Best]:
    efforts = (
        await db.execute(
            select(*_COLS, ActivityMetric.key, ActivityMetric.value)
            .join(ActivityMetric, ActivityMetric.activity_id == Activity.id)
            .where(condition, _counts(), ActivityMetric.analyzer == best_efforts.ANALYZER.name)
            .distinct(Activity.sport, ActivityMetric.key)
            # the fastest; on a tie, the first time you ran it
            .order_by(Activity.sport, ActivityMetric.key, ActivityMetric.value, Activity.start_time)
        )
    ).all()
    longest = (
        await db.execute(
            select(*_COLS)
            .where(condition, _counts(), Activity.distance_m > 0)
            .distinct(Activity.sport)
            .order_by(Activity.sport, Activity.distance_m.desc(), Activity.start_time)
        )
    ).all()
    out = []
    for *cols, key, value in efforts:
        a = _Row(*cols)
        if key not in _LABELS:
            continue  # an analyzer key no longer offered
        label, metres = _LABELS[key]
        out.append(
            Best(a.sport, key, label, metres, value, a.id, a.title, a.start_time, a.utc_offset_min)
        )
    for cols in longest:
        a = _Row(*cols)
        out.append(
            Best(
                a.sport,
                "longest",
                "Longest",
                a.distance_m,
                a.moving_s,
                a.id,
                a.title,
                a.start_time,
                a.utc_offset_min,
            )
        )
    order = {key: i for i, key in enumerate(_LABELS)}
    return sorted(out, key=lambda b: (b.sport, order.get(b.key, len(order))))
