"""Pages for people and workouts on other Fedisport servers. Signed-in only: this server
fetches on the viewer's behalf, and isn't a public mirror of anyone."""

import time
from types import SimpleNamespace

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select

from fedisport.auth import oidc
from fedisport.db.models import Actor, RemoteActivity, User
from fedisport.domain import social, sports
from fedisport.domain.localtime import local_start
from fedisport.federation import fetch, instance, lookup, remote
from fedisport.federation.fetch import FetchError
from fedisport.web import routeviz
from fedisport.web.common import DB, render
from fedisport.web.feed import FeedPage, decode_cursor, encode_cursor
from fedisport.web.views import stat_tiles

router = APIRouter()
BACKFILL_EVERY_S = 3600
_avatars: dict[int, tuple[float, bytes, str]] = {}  # actor id -> (fetched, bytes, type)
AVATAR_TTL_S = 3600
AVATAR_MAX = 300


def _points(wkt: str | None) -> list[tuple[float, float, float]]:
    """'LINESTRING(lon lat, ...)' -> [(lat, lon, 0)] (remote routes carry no times)."""
    if not wkt or "(" not in wkt:
        return []
    body = wkt[wkt.index("(") + 1 : wkt.rindex(")")]
    out = []
    for part in body.split(","):
        lon, lat = (float(x) for x in part.split()[:2])
        out.append((lat, lon, 0.0))
    return out


def author_of(actor: Actor) -> SimpleNamespace:
    """Enough of a person for the feed card's byline (initial, no remote image)."""
    return SimpleNamespace(
        display_name=actor.display_name or actor.username,
        username=f"{actor.username}@{actor.domain}",
        avatar_key=None,
    )


def item(ra: RemoteActivity, actor: Actor, wkt: str | None, tz: str, size=(120, 90)) -> dict:
    when = local_start(ra.start_time, ra.utc_offset_min, tz)
    pts = _points(wkt)
    w, h = size
    return {
        "id": ra.id,
        "href": f"/remote/{ra.id}",
        "title": ra.title,
        "sport": sports.label(ra.sport),
        "manual": False,
        "when": when,
        "month": when.strftime("%Y-%m"),
        "stats": stat_tiles(ra.sport, ra.distance_m, ra.moving_s, ra.elevation_gain_m, None)[:3],
        "route": routeviz.build(
            pts, sport=ra.sport, width=w, height=h, pad=8, markers=False, max_points=90
        )
        if len(pts) >= 2
        else None,
        "visibility": ra.visibility,
        "location": None,
        "photo": None,
        "author": author_of(actor),
        "social": (0, 0),
        "remote": True,
        "domain": actor.domain,
    }


async def _rows(db, condition, limit: int):
    return (
        await db.execute(
            select(RemoteActivity, Actor, func.ST_AsText(RemoteActivity.route))
            .join(Actor, Actor.id == RemoteActivity.actor_id)
            .where(condition)
            .order_by(RemoteActivity.start_time.desc(), RemoteActivity.id.desc())
            .limit(limit)
        )
    ).all()


async def merge_following(db, me: User, page: FeedPage, before: str | None) -> FeedPage:
    """Mix workouts from people elsewhere into a page of the Following feed, by time.
    The cursor stays the local one; remote workouts fill the same time window."""
    cond = remote.following(me)
    cursor = decode_cursor(before)
    if cursor:
        cond = cond & (RemoteActivity.start_time < cursor[0])
    if page.next_cursor:  # more local cards follow: only the window this page covers
        lower = decode_cursor(page.next_cursor)[0]
        cond = cond & (RemoteActivity.start_time >= lower)
        rows = await _rows(db, cond, 60)
        more_cursor = page.next_cursor
    else:  # local ones end here: page through what's left elsewhere
        rows = await _rows(db, cond, 21)
        more_cursor = None
        if len(rows) > 20:
            rows = rows[:20]
            more_cursor = encode_cursor(rows[-1][0].start_time, 0)
    extra = [item(ra, actor, wkt, me.timezone) for ra, actor, wkt in rows]
    items = sorted(page.items + extra, key=lambda it: it["when"], reverse=True)
    return FeedPage(items=items, next_cursor=more_cursor, months=page.months)


@router.get("/remote/{ra_id:int}", response_class=HTMLResponse)
async def remote_activity(request: Request, db: DB, ra_id: int, uid: int = oidc.RequireUser):
    me = await db.get(User, uid)
    rows = await _rows(db, (RemoteActivity.id == ra_id) & remote.visible_to(me), 1)
    if not rows:
        raise HTTPException(404)
    ra, actor, wkt = rows[0]
    big = item(ra, actor, wkt, me.timezone, size=(600, 420))
    if big["route"] is not None:
        pts = _points(wkt)
        big["route"] = routeviz.build(pts, sport=ra.sport, width=600, height=420, markers=False)
    tiles = stat_tiles(ra.sport, ra.distance_m, ra.moving_s, ra.elevation_gain_m, None)
    return render(
        request,
        "remote_activity.html",
        {
            "it": big,
            "ra": ra,
            "actor": actor,
            "tiles": tiles,
            "handle": f"{actor.username}@{actor.domain}",
        },
        me,
    )


async def _find(db, handle: str) -> Actor | None:
    user, _, domain = handle.partition("@")
    domain = domain.lower()
    if not user or not domain:
        return None
    actor = await lookup.cached_account(db, user, domain)
    if actor is None:
        try:
            actor = await lookup.find_account(db, user, domain, await instance.signer(db))
            await db.commit()
        except FetchError:
            return None
    return actor


async def remote_profile(request: Request, db, handle: str):
    """/@name@server: someone on another server, as far as we may show them."""
    me = await oidc.current_user(request, db)
    if me is None:
        return RedirectResponse(f"/auth/login?next=/@{handle}", status_code=303)
    actor = await _find(db, handle)
    if actor is None or actor.user_id is not None:
        raise HTTPException(404)
    stale = actor.outbox_fetched_at is None or (
        time.time() - actor.outbox_fetched_at.timestamp() > BACKFILL_EVERY_S
    )
    if actor.is_fedisport and stale:
        await remote.backfill(db, actor, await instance.signer(db))
        await db.commit()
    rows = await _rows(db, (RemoteActivity.actor_id == actor.id) & remote.visible_to(me), 20)
    items = [item(ra, a, wkt, me.timezone) for ra, a, wkt in rows]
    for it in items:
        it["author"] = None  # it's their page: no byline on every card
    return render(
        request,
        "remote_profile.html",
        {
            "actor": actor,
            "handle": f"{actor.username}@{actor.domain}",
            "summary": lookup.summary(actor),
            "profile_url": lookup.profile_url(actor),
            "remote_state": await social.remote_follow_state(db, me, actor),
            "has_icon": bool(lookup._first((actor.data or {}).get("icon"))),
            "page": FeedPage(items=items, next_cursor=None, months={}),
            "more_base": f"/@{actor.username}@{actor.domain}",
            "prev_month": None,
        },
        me,
    )


@router.get("/actors/{actor_id:int}/avatar")
async def remote_avatar(db: DB, actor_id: int, uid: int = oidc.RequireUser):
    """Their picture through us, so their server never sees who's looking."""
    cached = _avatars.get(actor_id)
    if cached and time.time() - cached[0] < AVATAR_TTL_S:
        return Response(
            cached[1], media_type=cached[2], headers={"Cache-Control": "private, max-age=3600"}
        )
    actor = await db.get(Actor, actor_id)
    url = lookup._first((actor.data or {}).get("icon")) if actor and actor.user_id is None else None
    if not url:
        raise HTTPException(404)
    try:
        data, ctype = await fetch.get_image(url)
    except FetchError:
        raise HTTPException(404) from None
    if len(_avatars) >= AVATAR_MAX:
        _avatars.pop(next(iter(_avatars)))
    _avatars[actor_id] = (time.time(), data, ctype)
    return Response(data, media_type=ctype, headers={"Cache-Control": "private, max-age=3600"})
