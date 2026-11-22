"""Gear collection: totals per item, retire / un-retire."""

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Activity, ActivityGear, Gear


@dataclass
class GearTotals:
    gear: Gear
    distance_m: float  # includes the km the item had before it was added
    moving_s: float
    activities: int
    last_used: datetime | None

    @property
    def alert_reached(self) -> bool:
        return bool(self.gear.alert_distance_m) and self.distance_m >= self.gear.alert_distance_m

    @property
    def alert_progress(self) -> float | None:
        if not self.gear.alert_distance_m:
            return None
        return min(1.0, self.distance_m / self.gear.alert_distance_m)


async def gear_totals(
    db: AsyncSession, user_id: int, include_retired: bool = True
) -> list[GearTotals]:
    usage = (
        select(
            ActivityGear.gear_id,
            func.coalesce(func.sum(Activity.distance_m), 0.0).label("distance"),
            func.coalesce(func.sum(Activity.moving_s), 0.0).label("moving"),
            func.count(Activity.id).label("n"),
            func.max(Activity.start_time).label("last"),
        )
        .join(Activity, Activity.id == ActivityGear.activity_id)
        .group_by(ActivityGear.gear_id)
        .subquery()
    )
    q = (
        select(Gear, usage.c.distance, usage.c.moving, usage.c.n, usage.c.last)
        .outerjoin(usage, usage.c.gear_id == Gear.id)
        .where(Gear.user_id == user_id)
        .order_by(Gear.retired_on.is_not(None), Gear.type, Gear.name)
    )
    if not include_retired:
        q = q.where(Gear.retired_on.is_(None))
    return [
        GearTotals(g, g.initial_distance_m + (dist or 0.0), moving or 0.0, n or 0, last)
        for g, dist, moving, n, last in (await db.execute(q)).all()
    ]


def retire(gear: Gear, on: date | None = None) -> None:
    gear.retired_on = on or date.today()
    gear.default_for_sports = []  # a retired item is never auto-assigned


def unretire(gear: Gear) -> None:
    gear.retired_on = None
