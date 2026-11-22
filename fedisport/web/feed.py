"""Feed cards: the same activity card on the home feed and on profiles."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Activity, ActivityPhoto
from fedisport.domain import sports
from fedisport.domain.localtime import local_start
from fedisport.domain.privacy import parse_linestring_m
from fedisport.web import routeviz
from fedisport.web.views import stat_tiles


async def feed_items(db: AsyncSession, condition, viewer_tz: str, limit: int = 20) -> list[dict]:
    """`condition` decides what the viewer may see (see profile.visible_to)."""
    rows = (
        await db.execute(
            select(
                Activity,
                func.ST_AsText(Activity.route_public),  # privacy-trimmed route only
            )
            .where(condition)
            .order_by(Activity.start_time.desc())
            .limit(limit)
        )
    ).all()
    ids = [a.id for a, _ in rows]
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
    items = []
    for a, wkt in rows:
        public = parse_linestring_m(wkt)
        tiles = stat_tiles(a.sport, a.distance_m, a.moving_s, a.elevation_gain_m, None)
        items.append(
            {
                "id": a.id,
                "title": a.title,
                "sport": sports.label(a.sport),
                "manual": a.source == "manual",
                "when": local_start(a.start_time, a.utc_offset_min, viewer_tz),
                "stats": tiles[:3],
                "route": routeviz.build(
                    public, sport=a.sport, width=120, height=90, pad=8, markers=False, max_points=90
                )
                if len(public) >= 2
                else None,
                "visibility": a.visibility,
                "photo": first_photo.get(a.id),
            }
        )
    return items
