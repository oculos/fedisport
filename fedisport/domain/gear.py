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


class GearError(ValueError):
    """Message is safe to show to the user."""


async def active_gear_for(db: AsyncSession, user_id: int, sport: str) -> list[Gear]:
    from fedisport.domain import sports

    rows = (
        await db.scalars(
            select(Gear)
            .where(Gear.user_id == user_id, Gear.retired_on.is_(None))
            .order_by(Gear.type, Gear.name)
        )
    ).all()
    return [g for g in rows if sports.gear_applies(sport, g.type)]


async def gear_ids_on(db: AsyncSession, activity_id: int) -> set[int]:
    return set(
        (
            await db.scalars(
                select(ActivityGear.gear_id).where(ActivityGear.activity_id == activity_id)
            )
        ).all()
    )


async def set_activity_gear(db: AsyncSession, user_id: int, activity, gear_ids: list[int]) -> None:
    """Replace the gear on an activity. Only the owner's gear; retired items may stay
    if they were already there (history), but can't be newly added."""
    from sqlalchemy import delete, insert

    wanted = set(gear_ids)
    if wanted:
        owned = (
            await db.execute(
                select(Gear.id, Gear.retired_on).where(Gear.id.in_(wanted), Gear.user_id == user_id)
            )
        ).all()
        if len(owned) != len(wanted):
            raise GearError("Unknown gear")
        current = await gear_ids_on(db, activity.id)
        if any(retired and gid not in current for gid, retired in owned):
            raise GearError("Retired gear can't be added to new activities")
    await db.execute(delete(ActivityGear).where(ActivityGear.activity_id == activity.id))
    if wanted:
        await db.execute(
            insert(ActivityGear), [{"activity_id": activity.id, "gear_id": g} for g in wanted]
        )


async def set_defaults(db: AsyncSession, gear: Gear, sports_list: list[str]) -> None:
    """Make `gear` the default for these sports. Only one item of each type is the
    default for a sport, so another pair of shoes stops being the default for running."""
    from fedisport.domain import sports

    sports_list = [
        s for s in sports_list if s in sports.SPORTS and sports.gear_applies(s, gear.type)
    ]
    if sports_list and gear.retired_on is None:
        others = (
            await db.scalars(
                select(Gear).where(
                    Gear.user_id == gear.user_id,
                    Gear.type == gear.type,
                    Gear.id != gear.id,
                    Gear.default_for_sports.overlap(sports_list),
                )
            )
        ).all()
        for other in others:
            other.default_for_sports = [s for s in other.default_for_sports if s not in sports_list]
    gear.default_for_sports = sports_list if gear.retired_on is None else []


async def save_gear(
    db: AsyncSession,
    user_id: int,
    *,
    gear: Gear | None,
    type: str,
    name: str,
    model: str,
    started_on: date | None,
    initial_km: float,
    alert_km: float | None,
    default_for: list[str],
    notes: str,
) -> Gear:
    from fedisport.domain import sports

    if type not in sports.GEAR_TYPES:
        raise GearError("Pick a type")
    if not name.strip():
        raise GearError("Give it a name")
    if not 0 <= initial_km <= 100_000 or (alert_km is not None and not 1 <= alert_km <= 100_000):
        raise GearError("Distances must be between 0 and 100,000 km")
    if gear is None:
        gear = Gear(user_id=user_id)
        db.add(gear)
    gear.type = type
    gear.name = name.strip()[:60]
    gear.model = model.strip()[:80] or None
    gear.started_on = started_on or date.today()
    gear.initial_distance_m = initial_km * 1000
    gear.alert_distance_m = alert_km * 1000 if alert_km else None
    gear.notes = notes.strip()[:1000] or None
    if gear.retired_on is not None and gear.retired_on < gear.started_on:
        raise GearError("It can't be retired before it was first used")
    await db.flush()
    await set_defaults(db, gear, default_for)
    return gear
