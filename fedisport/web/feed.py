"""Feed cards: the same activity card on the home feed and on profiles.

Paging is keyset-based: the cursor is the (start time, id) of the last card shown, and
the next page is everything strictly older. Unlike page numbers, activities added while
someone scrolls can't shift the list (no duplicates, no gaps), and page 50 costs the same
as page 1 (it's an index range scan on activities_user_start).
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from fedisport.db.models import Activity, ActivityPhoto, User
from fedisport.domain import sports
from fedisport.domain.localtime import local_start
from fedisport.domain.privacy import parse_linestring_m
from fedisport.web import routeviz
from fedisport.web.views import stat_tiles

PAGE_SIZE = 20
THUMB_SIMPLIFY_DEG = 0.00005  # ~5 m: plenty for a 120×90 thumbnail, a fraction of the points


@dataclass
class FeedPage:
    items: list[dict]
    next_cursor: str | None  # pass back as ?before= for the next (older) page
    months: dict[str, dict]  # "2024-06" → {"label", "n", "km", "time_s"} for headings


def encode_cursor(start: datetime, activity_id: int) -> str:
    return f"{int(start.timestamp() * 1_000_000)}-{activity_id}"


def decode_cursor(cursor: str | None) -> tuple[datetime, int] | None:
    try:
        micros, activity_id = (cursor or "").split("-", 1)
        return datetime.fromtimestamp(int(micros) / 1_000_000, tz=UTC), int(activity_id)
    except ValueError:
        return None  # a bad cursor simply starts from the newest


_owner = aliased(User)  # the activity's owner, for their map setting


async def feed_page(
    db: AsyncSession,
    condition,
    viewer_tz: str,
    before: str | None = None,
    limit: int = PAGE_SIZE,
    authors: bool = False,
    viewer_id: int | None = None,
) -> FeedPage:
    """`condition` decides what the viewer may see (see profile.visible_to)."""
    q = (
        select(
            Activity,
            # privacy-trimmed route only, simplified in the database (M values are kept)
            func.ST_AsText(func.ST_Simplify(Activity.route_public, THUMB_SIMPLIFY_DEG)),
            _owner.map_audience,
        )
        .join(_owner, _owner.id == Activity.user_id)
        .where(condition)
        .order_by(Activity.start_time.desc(), Activity.id.desc())
        .limit(limit + 1)  # one extra tells us whether there's another page
    )
    cursor = decode_cursor(before)
    if cursor:
        q = q.where(tuple_(Activity.start_time, Activity.id) < tuple_(*cursor))
    rows = (await db.execute(q)).all()
    more = len(rows) > limit
    rows = rows[:limit]

    # owners who keep maps to themselves: no route and no place on others' cards
    rows = [
        (a, wkt if (audience != "owner" and a.shares != "photos") or a.user_id == viewer_id
         else None, audience)
        for a, wkt, audience in rows
    ]  # fmt: skip
    ids = [a.id for a, _, _ in rows]
    first_photo: dict[int, tuple[int, int]] = {}  # activity → (photo id, count)
    if ids:
        for activity_id, photo_id, n in (
            await db.execute(
                select(
                    ActivityPhoto.activity_id,
                    func.min(ActivityPhoto.id),
                    func.count(ActivityPhoto.id),
                )
                .where(ActivityPhoto.activity_id.in_(ids))
                .group_by(ActivityPhoto.activity_id)
            )
        ).all():
            first_photo[activity_id] = (photo_id, n)
    for a, _, _ in rows:  # shared as map only: the photos stay with the owner
        if a.shares == "map" and a.user_id != viewer_id:
            first_photo.pop(a.id, None)

    people: dict[int, User] = {}
    if authors and ids:  # the Following feed: whose activity each card is
        uids = {a.user_id for a, _, _ in rows}
        people = {u.id: u for u in await db.scalars(select(User).where(User.id.in_(uids)))}

    from fedisport.domain.interactions import counts_for

    social_counts = await counts_for(db, ids)

    items = []
    for a, wkt, audience in rows:
        public = parse_linestring_m(wkt)
        place = a.location_name if audience != "owner" or a.user_id == viewer_id else None
        when = local_start(a.start_time, a.utc_offset_min, viewer_tz)
        items.append(
            {
                "id": a.id,
                "title": a.title,
                "sport": sports.label(a.sport),
                "manual": a.source == "manual",
                "when": when,
                "month": when.strftime("%Y-%m"),
                "stats": stat_tiles(a.sport, a.distance_m, a.moving_s, a.elevation_gain_m, None)[
                    :3
                ],
                "route": routeviz.build(
                    public, sport=a.sport, width=120, height=90, pad=8, markers=False, max_points=90
                )
                if len(public) >= 2
                else None,
                "visibility": a.visibility,
                "location": place,
                "photo": first_photo.get(a.id),
                "author": people.get(a.user_id),
                "social": social_counts.get(a.id, (0, 0)),
            }
        )

    return FeedPage(
        items=items,
        next_cursor=encode_cursor(rows[-1][0].start_time, rows[-1][0].id) if more else None,
        months=await _month_totals(db, condition, viewer_tz, {it["month"] for it in items}),
    )


async def _month_totals(db: AsyncSession, condition, tz: str, months: set[str]) -> dict:
    """Totals for the month headings, over everything the viewer may see in that month
    (not just the cards on this page)."""
    if not months:
        return {}
    month = func.to_char(func.timezone(tz, Activity.start_time), "YYYY-MM")
    rows = (
        await db.execute(
            select(
                month,
                func.count(Activity.id),
                func.coalesce(func.sum(Activity.distance_m), 0),
                func.coalesce(func.sum(Activity.moving_s), 0),
            )
            .where(condition, month.in_(months))
            .group_by(month)
        )
    ).all()
    out = {}
    for key, n, metres, secs in rows:
        label = datetime.strptime(key, "%Y-%m").strftime("%B %Y")
        out[key] = {"label": label, "n": n, "km": metres / 1000, "time_s": secs}
    return out


async def feed_items(db: AsyncSession, condition, viewer_tz: str, limit: int = 20) -> list[dict]:
    """First page only (kept for callers that don't page)."""
    return (await feed_page(db, condition, viewer_tz, limit=limit)).items
