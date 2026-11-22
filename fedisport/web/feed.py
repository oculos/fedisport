"""Feed cards: the same activity card on the home feed and on profiles."""

import json

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Activity
from fedisport.domain import sports
from fedisport.domain.localtime import local_start
from fedisport.web import charts
from fedisport.web.views import stat_tiles


async def feed_items(db: AsyncSession, condition, viewer_tz: str, limit: int = 20) -> list[dict]:
    """`condition` decides what the viewer may see (see profile.visible_to)."""
    rows = (
        await db.execute(
            select(
                Activity,
                # privacy-trimmed route only, simplified hard: it's a thumbnail
                func.ST_AsGeoJSON(func.ST_Simplify(Activity.route_public, 0.0001)),
            )
            .where(condition)
            .order_by(Activity.start_time.desc())
            .limit(limit)
        )
    ).all()
    items = []
    for a, geojson in rows:
        points = [(lat, lon) for lon, lat in json.loads(geojson)["coordinates"]] if geojson else []
        tiles = stat_tiles(a.sport, a.distance_m, a.moving_s, a.elevation_gain_m, None)
        items.append(
            {
                "id": a.id,
                "title": a.title,
                "sport": sports.label(a.sport),
                "manual": a.source == "manual",
                "when": local_start(a.start_time, a.utc_offset_min, viewer_tz),
                "stats": tiles[:3],
                "route": charts.route_path(points, 120, 90, pad=8) if points else "",
                "visibility": a.visibility,
            }
        )
    return items
