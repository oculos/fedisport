"""Our activities on the fediverse: which servers get what, and when.

- Only public and followers-only activities of published profiles leave the server,
  and only to the servers of accepted followers (one delivery per server).
- New activities are announced (Create) when they're recent: an archive import of
  ten years doesn't flood anyone's feed. Older ones are still in the outbox.
- An edit sends Update; going private, or deleting, sends Delete.
- Every server gets a plain Note (numbers, caption, map picture) it can show as is.
  Fedisport servers also read `workout` and fetch `detail`, the privacy-trimmed route,
  with a signed request that we check: followers-only detail only to followers.
- Heart rate, streams and the untrimmed route never leave.
"""

import hashlib
import hmac
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from fedisport.config import get_settings
from fedisport.db.models import Activity, Actor, Boost, Comment, Follow, Like, User
from fedisport.domain import social
from fedisport.domain.privacy import parse_linestring_m
from fedisport.federation import publish
from fedisport.federation.workout_note import CONTEXT, WorkoutPublic, build_note

ANNOUNCE_WINDOW = timedelta(days=7)
BASEMAP_WAIT = timedelta(hours=1)  # then it goes out with whatever map there is
DETAIL_SIMPLIFY_DEG = 0.00002  # ~2 m
DETAIL_EVERY_S = 20  # and a point at least this often: pace needs times (gaps > 30 s = paused)
OUTBOX_PAGE = 20


def note_id(a: Activity) -> str:
    return f"{get_settings().public_url}/activities/{a.id}"


def comment_id(c) -> str:
    """A comment's ActivityPub id: its own for one from elsewhere, ours for one here."""
    return c.ap_id or f"{get_settings().public_url}/comments/{c.id}"


def local_comment(url) -> int | None:
    """The id of the comment here that url names (or None)."""
    from fedisport.federation import lookup

    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    if not lookup.is_ours((parts.hostname or "").lower()):
        return None
    m = re.fullmatch(r"/comments/(\d+)", parts.path)
    return int(m.group(1)) if m else None


def map_token(a: Activity) -> str:
    """Unguessable, and tied to the visibility: going private or changing who can see it
    makes the old picture link stop working."""
    key = get_settings().session_secret.get_secret_value().encode() or b"dev"
    msg = f"map:{a.id}:{a.visibility}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def picture_version(a: Activity, owner: User) -> str:
    """Changes with anything the map picture shows. Mastodon keeps an attachment whose
    link it already has, even from an Update, so a changed picture needs a new link."""
    route = a.route_public
    parts = (
        a.title, a.distance_m, a.moving_s, a.elevation_gain_m, a.location_name,
        a.start_time.isoformat(), a.utc_offset_min, owner.username, owner.timezone,
    )  # fmt: skip
    digest = hashlib.sha256(repr(parts).encode())
    if route is not None:
        data = route.data  # WKB from the database; WKT if just set in this session
        digest.update(data.encode() if isinstance(data, str) else bytes(data))
    return digest.hexdigest()[:10]


def map_url(a: Activity, owner: User) -> str:
    """The token is the key; the version after it only makes the link new."""
    return f"{note_id(a)}/map/{map_token(a)}-{picture_version(a, owner)}.png"


MAX_PHOTOS = 3  # Mastodon shows four images: the map and three photos


def photo_token(a: Activity, photo_id: int) -> str:
    key = get_settings().session_secret.get_secret_value().encode() or b"dev"
    msg = f"photo:{a.id}:{photo_id}:{a.visibility}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:32]


def photo_url(a: Activity, photo_id: int) -> str:
    return f"{note_id(a)}/photos/{photo_id}/{photo_token(a, photo_id)}.webp"


async def note_for(db: AsyncSession, a: Activity, owner: User) -> dict:
    """The Note, with the owner's photos attached (behind links like the map's)."""
    from fedisport.domain.photos import photos_for

    photos = (await photos_for(db, a.id))[:MAX_PHOTOS] if a.shares != "map" else []
    return note(a, owner, tuple((photo_url(a, p.id), p.alt, p.width, p.height) for p in photos))


def shared_visibility(a: Activity, owner: User) -> str | None:
    """What other servers may hold of this activity: 'public', 'followers' or None."""
    if not publish.published(owner) or a.visibility not in social.SEEN_BY_FOLLOWERS:
        return None
    return a.visibility


def announceable(a: Activity) -> bool:
    """New activities go to followers; history (imported, or over a week old) doesn't,
    unless its owner asked for it (the activity page's "Post it to followers")."""
    if (a.extra or {}).get("announce"):
        return True
    imported = bool((a.extra or {}).get("imported_from"))
    return not imported and a.start_time >= datetime.now(UTC) - ANNOUNCE_WINDOW


def unannounced_reason(a: Activity, owner: User) -> str | None:
    """For the owner: why a shared activity wasn't posted to followers, if it wasn't."""
    if a.federated_visibility or not shared_visibility(a, owner):
        return None
    if (a.extra or {}).get("announce"):
        return "posting"  # asked for, not sent yet
    if announceable(a):
        return None
    return "imported" if (a.extra or {}).get("imported_from") else "old"


async def basemap_pending(db: AsyncSession, a: Activity) -> bool:
    """A new activity whose area's basemap is still being fetched: its map picture would
    go out bare, and Mastodon keeps the first copy it gets for good. The sweep (and the
    end of each region fetch) tries again."""
    from fedisport.domain import maps

    if get_settings().maps != "regions" or a.route_public is None:
        return False
    if a.created_at and datetime.now(UTC) - a.created_at > BASEMAP_WAIT:
        return False
    box = (
        await db.execute(
            select(
                func.ST_XMin(Activity.route_public),
                func.ST_YMin(Activity.route_public),
                func.ST_XMax(Activity.route_public),
                func.ST_YMax(Activity.route_public),
            ).where(Activity.id == a.id)
        )
    ).one()
    return None not in box and not await maps.covered(db, tuple(box))


def map_alt(a: Activity, owner: User) -> str:
    """What the map picture shows, in words: title, sport, day, place and its numbers."""
    from fedisport.domain import sports
    from fedisport.domain.localtime import local_start
    from fedisport.web.views import stat_tiles

    when = local_start(a.start_time, a.utc_offset_min, owner.timezone)
    sport = sports.label(a.sport).lower()
    text = f"Route map of {a.title or 'an activity'}, a {sport} on {when:%A %-d %B %Y}"
    if a.location_name:
        text += f" near {a.location_name}"
    stats = [
        f"{t['label']} {t['value']}{' ' + t['unit'] if t['unit'] else ''}"
        for t in stat_tiles(a.sport, a.distance_m, a.moving_s, a.elevation_gain_m, None)
    ]
    return text + (". " + ", ".join(stats) + "." if stats else ".")


def _map_out(a: Activity, owner: User) -> bool:
    """Other servers get the route and map picture: the owner's rule and this activity's."""
    return owner.federate_map and a.shares != "photos"


def note(a: Activity, owner: User, photos: tuple = ()) -> dict:
    vis = shared_visibility(a, owner)
    if vis is None:
        raise ValueError("not shared")
    me = social.actor_uri(owner.username)
    w = WorkoutPublic(
        note_id=note_id(a),
        # every server that gets the Note fetches a link in it for a preview card (178 on
        # one boost): only link the page when a stranger may open it
        page_url=note_id(a) if social.can_see(a, owner, social.Access()) else None,
        actor_id=me,
        followers_id=f"{me}/followers",
        detail_id=f"{note_id(a)}/detail",
        published=a.created_at or a.start_time,
        sport=a.sport,
        distance_m=a.distance_m or 0.0,
        moving_s=a.moving_s or 0.0,
        elapsed_s=a.elapsed_s or 0.0,
        elevation_gain_m=a.elevation_gain_m or 0.0,
        caption=a.notes,
        map_png_url=map_url(a, owner)
        if a.route_public is not None and _map_out(a, owner)
        else None,
        map_alt=map_alt(a, owner) if _map_out(a, owner) else None,
        title=a.title,
        photos=photos,
        start_time=a.start_time,
        utc_offset_min=a.utc_offset_min,
        comment_policy=a.comment_policy,
        replies_id=f"{note_id(a)}/replies",
        likes_id=f"{note_id(a)}/likes",
        updated=a.edited_at,
    )
    return build_note(w, vis)


def _wrap(kind: str, obj: dict, actor: str, suffix: str) -> dict:
    return {
        "@context": CONTEXT,
        "id": f"{obj['id']}#{suffix}",
        "type": kind,
        "actor": actor,
        "published": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "to": obj.get("to", []),
        "cc": obj.get("cc", []),
        "object": obj,
    }


def create(n: dict) -> dict:
    return _wrap("Create", n, n["attributedTo"], "create")


def update(n: dict) -> dict:
    return _wrap("Update", n, n["attributedTo"], f"update/{int(datetime.now(UTC).timestamp())}")


def delete(owner: User, activity_id: int, visibility: str) -> dict:
    me = social.actor_uri(owner.username)
    oid = f"{get_settings().public_url}/activities/{activity_id}"
    to = [f"{me}/followers"]
    if visibility == "public":
        to = ["https://www.w3.org/ns/activitystreams#Public", f"{me}/followers"]
    return {
        "@context": CONTEXT,
        "id": f"{oid}#delete",
        "type": "Delete",
        "actor": me,
        "to": to,
        "object": {"id": oid, "type": "Tombstone"},
    }


async def follower_inboxes(db: AsyncSession, owner: User) -> list[str]:
    """The inboxes of servers where someone follows owner (shared inbox when offered)."""
    mine = aliased(Actor)
    rows = await db.execute(
        select(Actor.shared_inbox, Actor.inbox)
        .join(Follow, Follow.follower_id == Actor.id)
        .join(mine, mine.id == Follow.followed_id)
        .where(mine.user_id == owner.id, Actor.user_id.is_(None), Follow.state == "accepted")
    )
    return sorted({shared or inbox for shared, inbox in rows.all()})


async def reached_inboxes(db: AsyncSession, activity_id: int) -> list[str]:
    """The servers of everyone elsewhere who boosted, liked or commented on it: they hold
    a copy too, so an edit or a deletion goes to them as well as to followers (what
    Mastodon does for its own posts)."""
    from sqlalchemy import union

    who = union(
        select(Boost.actor_id).where(Boost.activity_id == activity_id),
        select(Like.actor_id).where(Like.activity_id == activity_id),
        select(Comment.author_id).where(Comment.activity_id == activity_id),
    )
    rows = await db.execute(
        select(Actor.shared_inbox, Actor.inbox).where(
            Actor.id.in_(select(who.subquery().c[0])),
            Actor.user_id.is_(None),
            Actor.suspended_at.is_(None),
        )
    )
    return sorted({shared or inbox for shared, inbox in rows.all()})


async def _deliver(db: AsyncSession, owner: User, activity: dict, also=()) -> int:
    from fedisport import jobs

    inboxes = sorted(set(await follower_inboxes(db, owner)) | set(also))
    for inbox in inboxes:
        await jobs.enqueue_delivery(inbox, activity, owner.id)
    return len(inboxes)


async def send_to_followers(db: AsyncSession, owner: User, activity: dict) -> int:
    """Queue one activity for every server where someone follows owner."""
    return await _deliver(db, owner, activity)


async def sync(db: AsyncSession, activity_id: int) -> str | None:
    """Bring followers' servers in line with the activity as it is now. Returns what was
    sent ('Create', 'Update', 'Delete') or None."""
    a = await db.get(Activity, activity_id)
    if a is None:
        return None
    owner = await db.get(User, a.user_id)
    want, had = shared_visibility(a, owner), a.federated_visibility
    sent = None
    if want and not had:
        if not announceable(a) or await basemap_pending(db, a):
            return None
        await _deliver(db, owner, create(await note_for(db, a, owner)))
        sent = "Create"
    elif want and had:
        a.edited_at = datetime.now(UTC)
        reached = await reached_inboxes(db, a.id)
        await _deliver(db, owner, update(await note_for(db, a, owner)), reached)
        forget_note(a.id)  # the copy kept for fetches lacks the new `updated`
        sent = "Update"
    elif had and not want:
        await _deliver(db, owner, delete(owner, a.id, had), await reached_inboxes(db, a.id))
        sent = "Delete"
    if sent:
        a.federated_visibility = want
        a.federated_at = datetime.now(UTC)
        await db.flush()
    return sent


async def recently_sent(db: AsyncSession, owner: User, limit: int = 100) -> list[int]:
    """The owner's latest activities that other servers have: what a change of their map
    setting is sent again for (as an Update: nothing is posted anew)."""
    return list(
        (
            await db.scalars(
                select(Activity.id)
                .where(Activity.user_id == owner.id, Activity.federated_visibility.is_not(None))
                .order_by(Activity.start_time.desc())
                .limit(limit)
            )
        ).all()
    )


async def retract(db: AsyncSession, owner_id: int, activity_id: int, visibility: str,
                  reached=()) -> None:  # fmt: skip
    """An activity that was sent is gone: tell the same servers. reached: the servers
    of those who boosted, liked or commented, found before it (and they) went."""
    owner = await db.get(User, owner_id)
    if owner is not None:
        await _deliver(db, owner, delete(owner, activity_id, visibility), reached)


async def may_fetch(db: AsyncSession, a: Activity, owner: User, signer: Actor | None) -> bool:
    """The page's rule, for other servers: public to anyone, followers-only to a server
    that signs as an accepted follower."""
    vis = shared_visibility(a, owner)
    if signer is not None and signer.user_id is None:
        from fedisport.domain import blocking

        if await blocking.blocks(db, owner.id, signer.id):
            return False  # they're blocked, public or not
    if vis == "public":
        return True
    if vis != "followers" or signer is None or signer.user_id is not None:
        return False
    mine = aliased(Actor)
    return bool(
        await db.scalar(
            select(Follow.id)
            .join(mine, mine.id == Follow.followed_id)
            .where(
                mine.user_id == owner.id,
                Follow.follower_id == signer.id,
                Follow.state == "accepted",
            )
        )
    )


async def detail(db: AsyncSession, a: Activity, owner: User | None = None) -> dict:
    """The privacy-trimmed route and the splits, for Fedisport servers. No route when its
    owner keeps maps to this server."""
    owner = owner or await db.get(User, a.user_id)
    full_wkt, simple_wkt = (
        await db.execute(
            select(
                func.ST_AsText(Activity.route_public),
                func.ST_AsText(func.ST_Simplify(Activity.route_public, DETAIL_SIMPLIFY_DEG)),
            ).where(Activity.id == a.id)
        )
    ).one()
    # the simplified line's corners, plus a point at least every DETAIL_EVERY_S
    corners = {t for _, _, t in parse_linestring_m(simple_wkt)}
    pts = parse_linestring_m(full_wkt)
    kept: list = []
    for i, p in enumerate(pts):
        if not kept or p[2] in corners or p[2] - kept[-1][2] >= DETAIL_EVERY_S or i == len(pts) - 1:
            kept.append(p)
    # [lon, lat, seconds from the start]: the page shows the same, as pace colours
    coords = [[round(lon, 5), round(lat, 5), round(t)] for lat, lon, t in kept]
    doc = {
        "@context": CONTEXT,
        "id": f"{note_id(a)}/detail",
        "type": "fedisport:WorkoutDetail",
        "workout": note_id(a),
    }
    if len(coords) >= 2 and _map_out(a, owner):
        doc["route"] = {"type": "LineString", "coordinates": coords}
    splits = [
        {"m": round(sp["m"], 1), "s": round(sp["s"], 1)}
        for sp in (a.splits or [])
        if isinstance(sp.get("m"), int | float) and isinstance(sp.get("s"), int | float)
    ]  # distance and time only: heart rate stays here
    if splits:
        doc["splits"] = splits
    return doc


async def outbox(db: AsyncSession, owner: User, page: bool) -> dict:
    """Public activities only, newest first; one page is all a new follower needs."""
    me = social.actor_uri(owner.username)
    uri = f"{me}/outbox"
    shown = (Activity.user_id == owner.id) & (Activity.visibility == "public")
    if not page:
        total = await db.scalar(select(func.count(Activity.id)).where(shown))
        return {
            "@context": publish.AS,
            "id": uri,
            "type": "OrderedCollection",
            "totalItems": total,
            "first": f"{uri}?page=true",
        }
    rows = await db.scalars(
        select(Activity).where(shown).order_by(Activity.start_time.desc()).limit(OUTBOX_PAGE)
    )
    return {
        "@context": CONTEXT,
        "id": f"{uri}?page=true",
        "type": "OrderedCollectionPage",
        "partOf": uri,
        "orderedItems": [create(await note_for(db, a, owner)) for a in rows],
    }


WELCOME_WINDOW = timedelta(days=14)
WELCOME_MAX = 20


async def welcome(db: AsyncSession, owner_id: int, follower_actor_id: int) -> int:
    """A follower elsewhere was just accepted: send their server what owner shared in the
    last two weeks, followers-only ones included (the outbox only lists public ones)."""
    from fedisport import jobs

    owner = await db.get(User, owner_id)
    follower = await db.get(Actor, follower_actor_id)
    if owner is None or follower is None or follower.user_id is not None:
        return 0
    if not publish.published(owner):
        return 0
    rows = await db.scalars(
        select(Activity)
        .where(
            Activity.user_id == owner.id,
            Activity.visibility.in_(social.SEEN_BY_FOLLOWERS),
            Activity.start_time >= datetime.now(UTC) - WELCOME_WINDOW,
        )
        .order_by(Activity.start_time.desc())
        .limit(WELCOME_MAX)
    )
    n = 0
    for a in rows:
        if a.federated_visibility is None:
            a.federated_visibility, a.federated_at = a.visibility, datetime.now(UTC)
        await jobs.enqueue_delivery(
            follower.shared_inbox or follower.inbox, create(await note_for(db, a, owner)), owner.id
        )
        n += 1
    await db.commit()
    return n


# --- a boost brings a crowd -----------------------------------------------------------------
# When an activity is boosted, every server with followers of the booster fetches its Note
# within seconds: 200 in 6 s on fedisport.no, each the same document. Building it costs
# ~20 ms of CPU (the row, then the Note), which fills a web process's one core. Public
# Notes are kept for a minute, per process; any change to the activity forgets it here
# (jobs.enqueue_sync), and other processes catch up within the minute, well inside the
# five minutes the response already allows other servers to cache it.
NOTE_CACHE_S = 60.0
_note_cache: dict[int, tuple[float, dict, int]] = {}


def cached_note(activity_id: int) -> tuple[dict, int] | None:
    """(the Note, its owner's user id), if a fresh copy is kept."""
    import time

    hit = _note_cache.get(activity_id)
    if hit is None or hit[0] < time.monotonic():
        return None
    return hit[1], hit[2]


def keep_note(activity_id: int, doc: dict, owner_id: int) -> None:
    import time

    now = time.monotonic()
    if len(_note_cache) > 1000:  # a long tail of old posts: drop what's stale
        for k in [k for k, v in _note_cache.items() if v[0] < now]:
            _note_cache.pop(k, None)
    _note_cache[activity_id] = (now + NOTE_CACHE_S, doc, owner_id)


def forget_note(activity_id: int) -> None:
    _note_cache.pop(activity_id, None)
    for k in [k for k in _short_cache if k[1] == activity_id]:
        _short_cache.pop(k, None)


# The same crowd takes the comments, the likes and the map picture: kept briefly too.
# Comments may be up to 30 s late for other servers; the map's file name (its storage
# key, a fingerprint of the whole picture) for a minute.
_short_cache: dict[tuple[str, int, str], tuple[float, object]] = {}


def _short_get(kind: str, activity_id: int, part: str):
    import time

    hit = _short_cache.get((kind, activity_id, part))
    return hit[1] if hit is not None and hit[0] >= time.monotonic() else None


def _short_put(kind: str, activity_id: int, part: str, value, seconds: float) -> None:
    import time

    now = time.monotonic()
    if len(_short_cache) > 2000:
        for k in [k for k, v in _short_cache.items() if v[0] < now]:
            _short_cache.pop(k, None)
    _short_cache[(kind, activity_id, part)] = (now + seconds, value)


def cached_collection(activity_id: int, collection: str) -> dict | None:
    return _short_get("collection", activity_id, collection)


def keep_collection(activity_id: int, collection: str, doc: dict) -> None:
    _short_put("collection", activity_id, collection, doc, 30.0)


def cached_map_key(activity_id: int, token: str) -> str | None:
    return _short_get("map", activity_id, token)


def keep_map_key(activity_id: int, token: str, key: str) -> None:
    _short_put("map", activity_id, token, key, 60.0)
