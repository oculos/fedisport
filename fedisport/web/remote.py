"""Pages for people and workouts on other Fedisport servers. Signed-in only: this server
fetches on the viewer's behalf, and isn't a public mirror of anyone."""

import time
from types import SimpleNamespace
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select

from fedisport.auth import oidc
from fedisport.db.models import Actor, RemoteActivity, RemoteLike, User
from fedisport.domain import blocking, social, sports
from fedisport.domain.interactions import MAX_COMMENT
from fedisport.domain.localtime import local_start
from fedisport.federation import conversation, fetch, instance, lookup, outbox, publish, remote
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


def _points(wkt: str | None, times=None) -> list[tuple[float, float, float]]:
    """'LINESTRING(lon lat, ...)' -> [(lat, lon, seconds)], with the times its server sent
    (pace colours) or 0 when it sent none."""
    if not wkt or "(" not in wkt:
        return []
    body = wkt[wkt.index("(") + 1 : wkt.rindex(")")]
    out = []
    for part in body.split(","):
        lon, lat = (float(x) for x in part.split()[:2])
        out.append((lat, lon, 0.0))
    if isinstance(times, list) and len(times) == len(out):
        out = _fill([(lat, lon, float(t)) for (lat, lon, _), t in zip(out, times, strict=True)])
    return out


FILL_M = 20.0  # the pace colours average over ±50 m, so no stretch may be longer


def _fill(pts: list[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
    """Points every FILL_M along each stretch, times in proportion: a server may send its
    route thinned out, and a stretch then shows its average pace."""
    import math

    out = pts[:1]
    for (la1, lo1, t1), (la2, lo2, t2) in zip(pts, pts[1:], strict=False):
        dx = (lo2 - lo1) * 111_320 * math.cos(math.radians((la1 + la2) / 2))
        n = min(int(math.hypot(dx, (la2 - la1) * 110_540) // FILL_M), 200)
        for k in range(1, n + 1):
            f = k / (n + 1)
            out.append((la1 + (la2 - la1) * f, lo1 + (lo2 - lo1) * f, t1 + (t2 - t1) * f))
        out.append((la2, lo2, t2))
    return out


def _times(ra: RemoteActivity):
    return (ra.data or {}).get("t")


def span_m(times, splits) -> tuple[float, float | None] | None:
    """Where the route its server sent begins and ends, in metres from the real start.

    The route comes trimmed around the runner's private places, but its times count from
    the real start, and the splits say how far they went by when: together they place
    the visible part, so km markers number from the real start. None when that can't be
    known (and markers would mislead)."""
    if not isinstance(times, list) or len(times) < 2:
        return None
    marks = [(0.0, 0.0)]  # (seconds, metres) at the end of each split
    for sp in splits if isinstance(splits, list) else []:
        m, s = sp.get("m"), sp.get("s")
        if not isinstance(m, int | float) or not isinstance(s, int | float) or s <= 0:
            return (0.0, None) if times[0] == 0 else None
        marks.append((marks[-1][0] + s, marks[-1][1] + m))

    def at(t: float) -> float | None:
        for (t1, d1), (t2, d2) in zip(marks, marks[1:], strict=False):
            if t1 <= t <= t2:
                return d1 + (d2 - d1) * (t - t1) / ((t2 - t1) or 1)
        return None

    if len(marks) < 2:
        return (0.0, None) if times[0] == 0 else None  # no splits: only an untrimmed start
    start, end = at(times[0]), at(times[-1])
    if start is None:
        return (0.0, None) if times[0] == 0 else None
    return start, end


def author_of(actor: Actor) -> SimpleNamespace:
    """Enough of a person for the feed card's byline (initial, no remote image)."""
    return SimpleNamespace(
        display_name=actor.display_name or actor.username,
        username=f"{actor.username}@{actor.domain}",
        avatar_key=None,
        remote_avatar=actor.remote_avatar,
    )


def item(ra: RemoteActivity, actor: Actor, wkt: str | None, tz: str, size=(120, 90)) -> dict:
    when = local_start(ra.start_time, ra.utc_offset_min, tz)
    pts = _points(wkt, _times(ra))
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
            pts,
            sport=ra.sport,
            width=w,
            height=h,
            pad=8,
            markers=False,
            max_points=90,
            total_distance_m=ra.distance_m,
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
    """Mix workouts from people elsewhere that me follows into a page of the Following
    (or Everyone) feed, by time. The cursor stays the local one; remote workouts fill
    the same time window."""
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
    cond = (RemoteActivity.id == ra_id) & remote.visible_to(me)
    rows = await _rows(db, cond, 1)
    if not rows:
        raise HTTPException(404)
    ra, actor, wkt = rows[0]
    stale = not conversation.interactive(ra) or (wkt and not _times(ra))
    if actor.is_fedisport and stale:
        signer = outbox.user_signer(me) if publish.published(me) else await instance.signer(db)
        if await remote.refresh(db, ra, actor, signer):
            await db.commit()
            rows = await _rows(db, cond, 1) or rows
            ra, actor, wkt = rows[0]
        else:
            await db.commit()
    big = item(ra, actor, wkt, me.timezone, size=(600, 420))
    pts = _points(wkt, _times(ra))
    if big["route"] is not None:
        span = span_m(_times(ra), (ra.data or {}).get("splits"))
        big["route"] = routeviz.build(pts, sport=ra.sport, width=600, height=420,
                                      markers=span is not None, span_m=span,
                                      total_distance_m=ra.distance_m)  # fmt: skip
    tiles = stat_tiles(ra.sport, ra.distance_m, ra.moving_s, ra.elevation_gain_m, None)
    from fedisport.web.views import split_rows

    splits = split_rows((ra.data or {}).get("splits") or [])
    basemap = None
    if big["route"] is not None and len(pts) >= 2:
        from fedisport.config import get_settings
        from fedisport.domain import maps

        lats, lons = [p[0] for p in pts], [p[1] for p in pts]
        bbox = (min(lons), min(lats), max(lons), max(lats))
        if await maps.covered(db, bbox):
            basemap = {
                "bounds": [round(v, 6) for v in bbox],
                "maxzoom": get_settings().map_maxzoom,
                "segments": [{"step": s.step, "coords": s.coords} for s in big["route"].segments],
                "markers": [[m.lon, m.lat, m.label] for m in big["route"].markers],
                "hidden": [],
                "near_base": None,
            }
    return render(
        request,
        "remote_activity.html",
        {
            "it": big,
            "ra": ra,
            "actor": actor,
            "tiles": tiles,
            "handle": f"{actor.username}@{actor.domain}",
            "interactive": conversation.interactive(ra),
            "basemap": basemap,
            "splits": splits,
        },
        me,
    )


# --- likes and comments on it, which live on its server --------------------------------


async def _one(db, ra_id: int, me: User) -> tuple[RemoteActivity, Actor]:
    rows = await _rows(db, (RemoteActivity.id == ra_id) & remote.visible_to(me), 1)
    if not rows:
        raise HTTPException(404)
    return rows[0][0], rows[0][1]


def _like_rule(me: User, ra: RemoteActivity) -> str | None:
    if not conversation.interactive(ra):
        return "Its server doesn't take likes and comments from here yet"
    if not publish.published(me):
        return "Your profile is private, so other servers can't tell who you are"
    return None


async def _comment_rule(db, me: User, ra: RemoteActivity, actor: Actor, policy) -> str | None:
    why = _like_rule(me, ra)
    if why:
        return why
    if policy == "nobody":
        return "Comments are off"
    if policy == "followers" and await social.remote_follow_state(db, me, actor) != "accepted":
        name = actor.display_name or actor.username
        return f"Only people {name} has accepted as followers can comment"
    return None


@router.get("/remote/{ra_id:int}/social", response_class=HTMLResponse)
async def remote_social(request: Request, db: DB, ra_id: int, uid: int = oidc.RequireUser):
    from fedisport.web.interactions import like_line

    me = await db.get(User, uid)
    ra, actor = await _one(db, ra_id, me)
    liked = bool(
        await db.scalar(
            select(RemoteLike.id).where(
                RemoteLike.remote_activity_id == ra.id, RemoteLike.user_id == me.id
            )
        )
    )
    signer = outbox.user_signer(me) if publish.published(me) else await instance.signer(db)
    t = await conversation.remote_thread(ra, social.actor_uri(me.username), signer, db)
    likes = {"mine": liked, "names": t["like_people"][:3],
             "count": max(t["like_total"], len(t["like_people"]) + liked)}  # fmt: skip
    return render(
        request,
        "_remote_social.html",
        {
            "ra_id": ra.id,
            "domain": actor.domain,
            "ok": t["ok"],
            "thread": t["thread"],
            "liked": liked,
            "like_line": like_line(likes),
            "like_rule": _like_rule(me, ra),
            "comment_rule": await _comment_rule(db, me, ra, actor, t["policy"]),
            "max_comment": MAX_COMMENT,
            "flash": request.session.pop("flash", None),
        },
        me,
    )


async def _sent(request: Request, ok: bool, domain: str) -> None:
    if not ok:
        request.session["flash"] = [f"{domain} didn't answer; it'll be sent when it does."]


@router.post("/remote/{ra_id:int}/like")
async def remote_like(
    request: Request, db: DB, ra_id: int, csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await db.get(User, uid)
    ra, actor = await _one(db, ra_id, me)
    why = _like_rule(me, ra)
    if why:
        raise HTTPException(400, why)
    activity, _ = await conversation.toggle_remote_like(db, me, ra)
    await db.commit()
    await _sent(request, await conversation.send_now(actor.shared_inbox or actor.inbox,
                                                     activity, me), actor.domain)  # fmt: skip
    return RedirectResponse(f"/remote/{ra_id}#likes", status_code=303)


@router.post("/remote/{ra_id:int}/comments")
async def remote_comment(
    request: Request, db: DB, ra_id: int, csrf: Annotated[str, Form()],
    body: Annotated[str, Form()] = "", reply_to: Annotated[str | None, Form()] = None,
    reply_to_author: Annotated[str | None, Form()] = None, uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await db.get(User, uid)
    ra, actor = await _one(db, ra_id, me)
    why = await _comment_rule(db, me, ra, actor, (ra.data or {}).get("commentPolicy"))
    body = body.strip().replace("\r\n", "\n")
    if not why and not body:
        why = "Write something first"
    if not why and len(body) > MAX_COMMENT:
        why = f"Keep it under {MAX_COMMENT} characters"
    if why:
        request.session["flash"] = [why]
        return RedirectResponse(f"/remote/{ra_id}#comments", status_code=303)
    mention = None
    if reply_to and reply_to_author and reply_to_author != actor.uri:
        # answering someone on a third server (a Mastodon reply in the thread): only
        # someone we already know, so a form field can't send it anywhere else
        mention = await db.scalar(
            select(Actor).where(Actor.uri == reply_to_author, Actor.user_id.is_(None))
        )
    activity = conversation.remote_comment(me, ra, actor, body, reply_to, mention)
    await conversation.keep_remote_comment(db, me, ra, activity)
    await db.commit()
    origin = actor.shared_inbox or actor.inbox
    ok = await conversation.send_now(origin, activity, me)
    done = {origin}
    if mention is not None and (mention.shared_inbox or mention.inbox) not in done:
        done.add(mention.shared_inbox or mention.inbox)
        ok = await conversation.send_now(mention.shared_inbox or mention.inbox, activity, me) and ok
    if ra.visibility == "public":  # addressed to our followers too
        from fedisport import jobs
        from fedisport.federation import notes

        for inbox in await notes.follower_inboxes(db, me):
            if inbox not in done:
                await jobs.enqueue_delivery(inbox, activity, me.id)
    await _sent(request, ok, actor.domain)
    return RedirectResponse(f"/remote/{ra_id}#comments", status_code=303)


@router.post("/remote/{ra_id:int}/comments/like")
async def remote_comment_like(
    request: Request, db: DB, ra_id: int, csrf: Annotated[str, Form()],
    note: Annotated[str, Form()], author: Annotated[str | None, Form()] = None,
    on: Annotated[bool, Form()] = False, uid: int = oidc.RequireUser,
):  # fmt: skip
    """Like (or unlike) a comment in a thread elsewhere: told to the thread's server, and
    to the commenter's when that's yet another one we know (Mastodon: a favourite)."""
    oidc.check_csrf(request, csrf)
    me = await db.get(User, uid)
    ra, actor = await _one(db, ra_id, me)
    why = _like_rule(me, ra)
    if why:
        raise HTTPException(400, why)
    if not note.startswith("https://") or author == social.actor_uri(me.username):
        raise HTTPException(400, "You can't like your own comment")
    activity = conversation.remote_comment_like(me, note, on)
    theirs = None
    if author and author != actor.uri:
        theirs = await db.scalar(select(Actor).where(Actor.uri == author, Actor.user_id.is_(None)))
    await db.commit()
    origin = actor.shared_inbox or actor.inbox
    ok = await conversation.send_now(origin, activity, me)
    if theirs is not None and (theirs.shared_inbox or theirs.inbox) != origin:
        ok = await conversation.send_now(theirs.shared_inbox or theirs.inbox, activity, me) and ok
    await _sent(request, ok, actor.domain)
    return RedirectResponse(f"/remote/{ra_id}#comments", status_code=303)


@router.post("/remote/{ra_id:int}/comments/delete")
async def remote_uncomment(
    request: Request, db: DB, ra_id: int, csrf: Annotated[str, Form()],
    note: Annotated[str, Form()], uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await db.get(User, uid)
    ra, actor = await _one(db, ra_id, me)
    activity = conversation.remote_uncomment(me, actor, note)
    if activity is None:
        raise HTTPException(403, "You can only remove your own comments")
    await conversation.forget_remote_comment(db, me, note)
    await db.commit()
    ok = await conversation.send_now(actor.shared_inbox or actor.inbox, activity, me)
    await _sent(request, ok, actor.domain)
    return RedirectResponse(f"/remote/{ra_id}#comments", status_code=303)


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
            "my_relation": await blocking.relation(db, me.id, actor.id),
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
    from fedisport.domain import blocks

    actor = await db.get(Actor, actor_id)
    url = lookup._first((actor.data or {}).get("icon")) if actor and actor.user_id is None else None
    if not url or blocks.rejects_media(actor.domain):
        raise HTTPException(404)
    try:
        data, ctype = await fetch.get_image(url)
    except FetchError:
        raise HTTPException(404) from None
    if len(_avatars) >= AVATAR_MAX:
        _avatars.pop(next(iter(_avatars)))
    _avatars[actor_id] = (time.time(), data, ctype)
    return Response(data, media_type=ctype, headers={"Cache-Control": "private, max-age=3600"})
