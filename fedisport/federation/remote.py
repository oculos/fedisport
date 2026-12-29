"""Workouts from people on other Fedisport servers.

We keep a workout only when someone here follows its author (or, for public ones, when
someone here opens the author's profile and we read their outbox), and we show it only
to people who may see it: public ones to anyone signed in here, followers-only ones only
to the people here who follow the author. Posts that aren't workouts (Mastodon toots)
are ignored for now.
"""

import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from fedisport.db.models import Actor, Follow, RemoteActivity, User
from fedisport.federation import fetch, lookup
from fedisport.federation.fetch import FetchError
from fedisport.federation.signing import Signer

log = logging.getLogger(__name__)
PUBLIC = {"https://www.w3.org/ns/activitystreams#Public", "as:Public", "Public"}
MAX_ROUTE_POINTS = 5000


def _host(url) -> str:
    return (urlsplit(url).hostname or "").lower() if isinstance(url, str) else ""


def _list(v) -> list:
    return v if isinstance(v, list) else [v] if v else []


def visibility_of(obj: dict) -> str:
    to = {lookup._first(x) or x for x in _list(obj.get("to")) + _list(obj.get("cc"))}
    return "public" if to & PUBLIC else "followers"


def _num(v) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) and v >= 0 else None


def _time(v) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _route_wkt(detail: dict) -> tuple[str | None, list[int] | None]:
    """The route as WKT, and seconds from the start per point when every point has one."""
    route = detail.get("route")
    if not isinstance(route, dict) or route.get("type") != "LineString":
        return None, None
    pts, times = [], []
    for c in _list(route.get("coordinates"))[:MAX_ROUTE_POINTS]:
        if (
            isinstance(c, list)
            and len(c) >= 2
            and all(isinstance(x, int | float) for x in c[:2])
            and -180 <= c[0] <= 180
            and -90 <= c[1] <= 90
        ):
            pts.append(f"{float(c[0])} {float(c[1])}")
            t = c[2] if len(c) >= 3 else None
            times.append(round(t) if isinstance(t, int | float) and t >= 0 else None)
    if len(pts) < 2:
        return None, None
    timed = all(t is not None for t in times) and times == sorted(times) and times[-1] > 0
    return f"LINESTRING({', '.join(pts)})", times if timed else None


def _splits(detail: dict) -> list[dict] | None:
    out = []
    for sp in _list(detail.get("splits"))[:500]:
        if isinstance(sp, dict) and _num(sp.get("m")) and _num(sp.get("s")):
            out.append({"m": float(sp["m"]), "s": float(sp["s"])})
    return out or None


async def local_followers(db: AsyncSession, actor: Actor) -> list[User]:
    """People here with an accepted follow of actor."""
    mine = aliased(Actor)
    return list(
        await db.scalars(
            select(User)
            .join(mine, mine.user_id == User.id)
            .join(Follow, Follow.follower_id == mine.id)
            .where(Follow.followed_id == actor.id, Follow.state == "accepted")
            .order_by(User.id)
        )
    )


async def store(
    db: AsyncSession, sender: Actor, obj: dict, signer: Signer | None
) -> RemoteActivity | None:
    """Keep (or refresh) a workout Note from sender. None if it isn't one we take."""
    if obj.get("type") != "Note" or not isinstance(obj.get("id"), str):
        return None
    if (
        _host(obj["id"]) != _host(sender.uri)
        or lookup._first(obj.get("attributedTo")) != sender.uri
    ):
        return None  # only an author's own server speaks for their workouts
    w = obj.get("workout")
    if not isinstance(w, dict) or not isinstance(w.get("sport"), str):
        return None
    start = _time(w.get("startTime")) or _time(obj.get("published"))
    if start is None:
        return None
    ra = await db.scalar(select(RemoteActivity).where(RemoteActivity.ap_id == obj["id"]))
    if ra is None:
        ra = RemoteActivity(ap_id=obj["id"], actor_id=sender.id)
        db.add(ra)
    elif ra.actor_id != sender.id:
        return None
    ra.url = lookup.web_url(obj.get("url")) or obj["id"]
    if _host(ra.url) != _host(sender.uri):
        ra.url = obj["id"]
    ra.visibility = visibility_of(obj)
    ra.sport = w["sport"][:40]
    ra.title = lookup._text(w.get("name") or w.get("title"), 120) or ra.sport.capitalize()
    ra.caption = lookup._text(w.get("caption"), 2000) or None
    ra.start_time = start
    off = w.get("utcOffset")
    ra.utc_offset_min = off if isinstance(off, int) and -900 <= off <= 900 else None
    ra.distance_m = _num(w.get("distance"))
    ra.moving_s = _num(w.get("movingTime"))
    ra.elapsed_s = _num(w.get("elapsedTime"))
    ra.elevation_gain_m = _num(w.get("elevationGain"))
    detail = w.get("detail") if isinstance(w.get("detail"), str) else None
    ra.detail_url = detail if detail and _host(detail) == _host(sender.uri) else None
    data = {}
    policy = w.get("commentPolicy")
    if policy in ("everyone", "followers", "nobody"):
        data["commentPolicy"] = policy
    for key in ("replies", "likes"):
        url = lookup._first(obj.get(key))
        if url and _host(url) == _host(sender.uri):
            data[key] = url
    for key in ("t", "splits"):  # from the detail: kept until a new detail replaces them
        if (ra.data or {}).get(key):
            data[key] = ra.data[key]
    ra.data = data or None
    ra.updated_at = datetime.now(UTC)
    await db.flush()
    if ra.detail_url and signer is not None:
        try:
            doc, _ = await fetch.get_json(ra.detail_url, signer=signer)
            wkt, times = _route_wkt(doc)
            data = {k: v for k, v in (ra.data or {}).items() if k not in ("t", "splits")}
            if splits := _splits(doc):
                data["splits"] = splits
            if wkt:
                from geoalchemy2.elements import WKTElement

                ra.route = WKTElement(wkt, srid=4326)
                if times:
                    data["t"] = times
            else:
                ra.route = None  # its owner doesn't share maps (any more): forget it
            ra.data = data or None
            await db.flush()
            if wkt:
                from fedisport import jobs

                await jobs.enqueue_map_regions_soon()  # a basemap under it, when there's room
        except FetchError as e:
            log.info("detail of %s: %s", ra.ap_id, e)
    return ra


REFRESH_EVERY = timedelta(minutes=10)


async def refresh(db: AsyncSession, ra: RemoteActivity, actor: Actor, signer) -> bool:
    """Read a workout again from its server: a copy from an older Fedisport may lack what
    a newer one says (where its likes and comments are). At most every few minutes."""
    now = datetime.now(UTC)
    if ra.updated_at and now - ra.updated_at < REFRESH_EVERY:
        return False
    ra.updated_at = now
    try:
        doc, _ = await fetch.get_json(ra.ap_id, signer=signer)
    except FetchError as e:
        log.info("refresh of %s: %s", ra.ap_id, e)
        return False
    return await store(db, actor, doc, signer) is not None


async def receive_note(db: AsyncSession, sender: Actor, obj: dict) -> None:
    """A Create or Update from sender's server."""
    followers = await local_followers(db, sender)
    exists = await db.scalar(select(RemoteActivity.id).where(RemoteActivity.ap_id == obj.get("id")))
    if not followers and not exists:
        return  # nobody here asked for it
    from fedisport.federation import outbox

    signer = outbox.user_signer(followers[0]) if followers else None
    ra = await store(db, sender, obj, signer)
    if ra is not None and not exists:
        await _tell(db, ra, sender, followers)


async def _tell(db: AsyncSession, ra: RemoteActivity, sender: Actor, followers) -> None:
    """A workout new to this server: its author's followers here who asked to hear of
    new activities (domain/webpush.py). Not history: one that started over a week ago."""
    from fedisport.domain import webpush
    from fedisport.domain.interactions import notify
    from fedisport.federation import notes

    if ra.start_time < datetime.now(UTC) - notes.ANNOUNCE_WINDOW:
        return
    if ra.visibility not in ("public", "followers"):
        return
    for f in followers:
        if webpush.wants(f, "activity"):
            await notify(db, f.id, "activity", sender, remote_activity_id=ra.id)


async def remove(db: AsyncSession, sender: Actor, object_id) -> None:
    if isinstance(object_id, str):
        await db.execute(
            delete(RemoteActivity).where(
                RemoteActivity.ap_id == object_id, RemoteActivity.actor_id == sender.id
            )
        )


async def backfill(db: AsyncSession, actor: Actor, signer: Signer | None, limit: int = 20) -> int:
    """Read the first page of a Fedisport author's outbox (their public workouts)."""
    if not actor.is_fedisport:
        return 0
    actor.outbox_fetched_at = datetime.now(UTC)
    outbox_url = lookup._first((actor.data or {}).get("outbox"))
    if not outbox_url or _host(outbox_url) != _host(actor.uri):
        return 0
    n = 0
    try:
        col, _ = await fetch.get_json(outbox_url, signer=signer)
        page = col.get("first")
        if isinstance(page, str):
            if _host(page) != _host(actor.uri):
                return 0
            page, _ = await fetch.get_json(page, signer=signer)
        items = (page if isinstance(page, dict) else col).get("orderedItems") or []
        for item in items[:limit]:
            if not isinstance(item, dict) or item.get("type") != "Create":
                continue
            if item.get("actor") != actor.uri or not isinstance(item.get("object"), dict):
                continue
            if await store(db, actor, item["object"], signer):
                n += 1
    except FetchError as e:
        log.info("outbox of %s: %s", actor.uri, e)
    await db.flush()
    return n


def visible_to(viewer: User):
    """SQL: the remote workouts viewer may see."""
    me, followed = aliased(Actor), aliased(Actor)
    following = (
        select(followed.id)
        .join(Follow, Follow.followed_id == followed.id)
        .join(me, me.id == Follow.follower_id)
        .where(me.user_id == viewer.id, Follow.state == "accepted")
    )
    from fedisport.domain import blocking

    return (
        (RemoteActivity.visibility == "public") | RemoteActivity.actor_id.in_(following)
    ) & RemoteActivity.actor_id.not_in(blocking.hidden_actors(viewer.id))


def following(viewer: User):
    """SQL: remote workouts for viewer's Following feed (people viewer follows)."""
    me, followed = aliased(Actor), aliased(Actor)
    ids = (
        select(followed.id)
        .join(Follow, Follow.followed_id == followed.id)
        .join(me, me.id == Follow.follower_id)
        .where(me.user_id == viewer.id, Follow.state == "accepted")
    )
    from fedisport.domain import blocking

    return RemoteActivity.actor_id.in_(ids) & RemoteActivity.actor_id.not_in(
        blocking.hidden_actors(viewer.id)
    )
