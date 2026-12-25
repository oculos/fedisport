"""The activity picture (map, route and stats in one PNG) for servers that don't speak
Fedisport. Shown to the same people as the activity page; attached to the federated Note
in M3. Rendered in the CPU pool from the privacy-trimmed route only."""

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import func, select

from fedisport.auth import oidc
from fedisport.config import get_settings
from fedisport.cpu import TooSlow, run_cpu
from fedisport.db.models import Activity, User
from fedisport.domain import maps, social
from fedisport.domain.card import CardSpec, render
from fedisport.domain.localtime import local_start
from fedisport.domain.privacy import parse_linestring_m
from fedisport.web import routeviz
from fedisport.web.common import DB, HERE
from fedisport.web.views import stat_tiles

router = APIRouter()

# the light pace palette from app.css (the picture is always light: it goes anywhere)
PACE_LIGHT = {
    0: "#00806a",
    1: "#529682",
    2: "#81ab9b",
    3: "#adc0b5",
    4: "#c9c5bd",
    5: "#d9b2a5",
    6: "#d68e7d",
    7: "#ce6753",
    8: "#c43a26",
    "neutral": "#2f6f62",
}


async def card_spec(db, a: Activity, owner: User) -> CardSpec:
    settings = get_settings()
    full_wkt, public_wkt = (
        await db.execute(
            select(func.ST_AsText(Activity.route), func.ST_AsText(Activity.route_public)).where(
                Activity.id == a.id
            )
        )
    ).one()
    public = parse_linestring_m(public_wkt)
    segments, markers, paths = [], [], []
    if len(public) >= 2:
        route = routeviz.build(
            public, sport=a.sport, full=parse_linestring_m(full_wkt), total_distance_m=a.distance_m
        )
        segments = [(s.step, s.coords) for s in route.segments]
        markers = [(m.lon, m.lat, m.label) for m in route.markers]
        lats, lons = [p[0] for p in public], [p[1] for p in public]
        paths = await maps.paths_near(db, (min(lons), min(lats), max(lons), max(lats)))
    when = local_start(a.start_time, a.utc_offset_min, owner.timezone)
    subtitle = when.strftime("%A %-d %B %Y")
    if a.location_name:
        subtitle += f" · {a.location_name}"
    stats = [
        (t["label"], t["value"], t["unit"])
        for t in stat_tiles(a.sport, a.distance_m, a.moving_s, a.elevation_gain_m, None)
    ]  # no heart rate: health data stays on the activity page
    return CardSpec(
        segments=segments,
        markers=markers,
        title=a.title or "Activity",
        subtitle=subtitle,
        byline=f"@{owner.username}@{settings.domain}",
        stats=stats,
        colours=PACE_LIGHT,
        tile_paths=paths,
        maxzoom=settings.map_maxzoom,
        fonts_dir=str(HERE / "static" / "vendor" / "inter"),
    )


@router.get("/activities/{activity_id:int}/picture.png")
async def picture(request: Request, db: DB, activity_id: int):
    viewer = await oidc.current_user(request, db)
    row = (
        await db.execute(
            select(Activity, User)
            .join(User, User.id == Activity.user_id)
            .where(Activity.id == activity_id)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404)
    a, owner = row
    acc = await social.access(db, viewer, owner)
    is_owner = acc.is_owner
    if not social.can_see(a, owner, acc) or not social.shows_route(
        a, owner, viewer.id if viewer else None
    ):
        raise HTTPException(404)  # same rule as the activity page
    try:
        png = await run_cpu(render, await card_spec(db, a, owner), timeout=30)
    except TooSlow:
        raise HTTPException(503, "Busy, try again") from None
    return Response(
        png,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=300" if not is_owner else "no-store"},
    )
