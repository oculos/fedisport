"""ActivityPub over HTTP: actors, WebFinger, NodeInfo and the inboxes.

The rules about who exists for other servers live in federation/publish.py; what an
inbox does with a signed activity lives in federation/inbox.py.
"""

import asyncio
import json
import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import aliased, load_only

from fedisport.config import get_settings
from fedisport.db.models import Activity, Actor, Comment, Follow, User
from fedisport.federation import conversation, inbox, instance, notes, publish, signing
from fedisport.federation.signing import SignatureError
from fedisport.web.common import DB

log = logging.getLogger(__name__)
router = APIRouter()
AP_JSON = "application/activity+json"
MAX_INBOX_BYTES = 256 * 1024


def wants_activitypub(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "application/activity+json" in accept or "application/ld+json" in accept


def ap(doc: dict, cache: str = "public, max-age=300") -> JSONResponse:
    return JSONResponse(doc, media_type=AP_JSON, headers={"Cache-Control": cache, "Vary": "Accept"})


# --- discovery --------------------------------------------------------------------------


@router.get("/.well-known/webfinger")
async def webfinger(db: DB, resource: str = ""):
    """acct:<name>@<domain> (or an actor or profile URL) for a published person, and
    acct:<domain>@<domain> for the instance actor, which servers check before trusting
    its signatures."""
    s = get_settings()
    r = resource.strip()
    r_low = r.lower()
    domain = s.domain.lower()
    headers = {"Cache-Control": "public, max-age=300", "Access-Control-Allow-Origin": "*"}
    if r_low in (f"acct:{domain}@{domain}", instance.actor_id().lower()):
        return JSONResponse(
            {
                "subject": f"acct:{s.domain}@{s.domain}",
                "aliases": [instance.actor_id()],
                "links": [{"rel": "self", "type": AP_JSON, "href": instance.actor_id()}],
            },
            media_type="application/jrd+json",
            headers=headers,
        )
    name = None
    if r_low.startswith("acct:") and r_low.endswith(f"@{domain}"):
        name = r_low[5 : -len(domain) - 1].lstrip("@")
    for prefix in (f"{s.public_url}/users/", f"{s.public_url}/@"):
        if r.startswith(prefix):
            name = r[len(prefix) :].strip("/").lower()
    user = await publish.by_username(db, name) if name else None
    if user is None:
        raise HTTPException(404)
    return JSONResponse(publish.webfinger(user), media_type="application/jrd+json", headers=headers)


@router.get("/.well-known/nodeinfo")
async def nodeinfo_links():
    return JSONResponse(publish.nodeinfo_links(), headers={"Cache-Control": "public, max-age=3600"})


@router.get("/.well-known/fedisport-hub")
async def hub_proof(db: DB):
    """The one-time token the Fedisport network fetches to see the domain is ours."""
    from fedisport.domain.admin import site

    proof = (await site(db)).hub_proof
    if not proof:
        raise HTTPException(404)
    return Response(proof, media_type="text/plain", headers={"Cache-Control": "no-store"})


@router.get("/nodeinfo/2.1")
async def nodeinfo(db: DB):
    return JSONResponse(
        await publish.nodeinfo(db),
        media_type='application/json; profile="http://nodeinfo.diaspora.software/ns/schema/2.1#"',
        headers={"Cache-Control": "public, max-age=1800"},
    )


# --- the instance actor -----------------------------------------------------------------


@router.get("/actor")
async def instance_actor(db: DB):
    return ap(await instance.document(db), "public, max-age=3600")


@router.get("/actor/outbox")
async def instance_outbox():
    return ap(publish.collection(f"{instance.actor_id()}/outbox", 0))


# --- people -------------------------------------------------------------------------------


@router.get("/users/{username}")
async def person(request: Request, db: DB, username: str):
    user = await publish.by_username(db, username)
    if user is None:
        from fedisport.db.models import DepartedActor

        gone = await db.scalar(
            select(DepartedActor).where(DepartedActor.username == username.lower())
        )
        if gone is not None:  # deleted: say so, so other servers drop their copy
            return JSONResponse(
                {"@context": "https://www.w3.org/ns/activitystreams", "id": gone.uri,
                 "type": "Tombstone", "deleted": gone.deleted_at.isoformat()},
                status_code=410, media_type="application/activity+json",
            )  # fmt: skip
        raise HTTPException(404)
    if not wants_activitypub(request) and "text/html" in request.headers.get("accept", ""):
        return RedirectResponse(f"/@{user.username}", status_code=303)
    return ap(publish.person(user))


async def _count(db, user, kind: str) -> int:
    me = aliased(Actor)
    side = Follow.followed_id if kind == "followers" else Follow.follower_id
    return await db.scalar(
        select(func.count(Follow.id))
        .join(me, me.id == side)
        .where(me.user_id == user.id, Follow.state == "accepted")
    )


# A boost also makes every server look its author up again (Mastodon refreshes an account
# it hasn't checked for a day): WebFinger, the actor, then its followers, following and
# outbox, 175 times each within 13 s on fedisport.no. The person is looked up every time,
# so a suspension, a deletion or a change of privacy takes effect at once; the counts and
# the outbox are kept a minute per process, well inside the five minutes the response
# lets other servers keep them anyway.
COLLECTION_CACHE_S = 60.0
_collections: dict[tuple[int, str], tuple[float, dict]] = {}


async def _collection_doc(db, user: User, collection: str, page: bool) -> dict:
    import time

    key, now = (user.id, f"{collection}:{page}"), time.monotonic()
    hit = _collections.get(key)
    if hit is not None and hit[0] > now:
        return hit[1]
    if collection == "outbox":
        doc = await notes.outbox(db, user, page=page)
    else:
        uri = f"{publish.social.actor_uri(user.username)}/{collection}"
        doc = publish.collection(uri, await _count(db, user, collection))
    if len(_collections) > 1000:
        _collections.clear()
    _collections[key] = (now + COLLECTION_CACHE_S, doc)
    return doc


@router.get("/users/{username}/{collection}")
async def person_collection(request: Request, db: DB, username: str, collection: str):
    user = await publish.by_username(db, username)
    if user is None or collection not in ("outbox", "followers", "following"):
        raise HTTPException(404)
    return ap(await _collection_doc(db, user, collection, "page" in request.query_params))


# --- inboxes ------------------------------------------------------------------------------


def _later(wait: float) -> Response:
    return Response(status_code=429, headers={"Retry-After": str(max(1, round(wait)))})


async def _inbox(request: Request, db) -> Response:
    if wait := inbox.limit("inbox").take(request.client.host if request.client else "-"):
        return _later(wait)
    if int(request.headers.get("content-length") or 0) > MAX_INBOX_BYTES:
        return Response(status_code=413)
    body = await request.body()
    if len(body) > MAX_INBOX_BYTES:
        return Response(status_code=413)
    try:
        activity = json.loads(body)
    except ValueError:
        return Response(status_code=400)
    if not isinstance(activity, dict) or not isinstance(activity.get("actor"), str):
        return Response(status_code=400)
    if inbox.is_self_delete(activity) and not await inbox.known_actor(db, activity["actor"]):
        # an account we never knew is gone (servers tell everyone): nothing to do
        log.info("inbox: ignored Delete of %s: an account never seen here", activity["actor"])
        return Response(status_code=202)
    headers = {k.lower(): v for k, v in request.headers.items()}
    key_id = (
        signing.parse(headers.get("signature", "")).get("keyId") if "signature" in headers else None
    )
    if inbox.blocked(activity["actor"], key_id):
        # a suspended server: taken, and dropped unread
        log.info("inbox: dropped %s from %s: its server is suspended here",
                 activity.get("type"), activity["actor"])  # fmt: skip
        return Response(status_code=202)
    path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    try:
        sender = await inbox.verify(db, request.method, path, headers, body)
    except inbox.Throttled as e:
        log.info("inbox: %s from %s: too many new keys, %s", activity.get("type"),
                 activity.get("actor"), e)  # fmt: skip
        return _later(e.wait)
    except SignatureError as e:
        log.info("inbox: refused %s from %s: %s", activity.get("type"), activity.get("actor"), e)
        return Response(status_code=401)
    try:
        await inbox.receive(db, sender, activity)
    except inbox.InboxError as e:
        log.info("inbox: %s from %s: %s", activity.get("type"), sender.uri, e)
        await db.rollback()
        return Response(status_code=400)
    await db.commit()
    return Response(status_code=202)


@router.post("/inbox")
async def shared_inbox(request: Request, db: DB):
    return await _inbox(request, db)


@router.post("/users/{username}/inbox")
async def person_inbox(request: Request, db: DB, username: str):
    return await _inbox(request, db)


@router.post("/actor/inbox")
async def instance_inbox(request: Request, db: DB):
    return await _inbox(request, db)


# --- activities, for other servers ----------------------------------------------------------


async def signer_of(request: Request, db, known_only: bool = False) -> Actor | None:
    """Who signed this GET, if anyone (and if the signature holds). known_only: only an
    account already known here counts, nothing is fetched (see fetcher_of)."""
    if "signature" not in request.headers:
        return None
    headers = {k.lower(): v for k, v in request.headers.items()}
    path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    try:
        inbox.check_not_blocked(signing.parse(headers.get("signature", "")).get("keyId"))
        return await inbox.verify(db, "GET", path, headers, b"", known_only=known_only)
    except inbox.UnknownKey:
        return None  # a stranger fetching something public: fine as it is
    except SignatureError as e:
        log.info("signed GET %s refused: %s", path, e)
        return None


async def fetcher_of(request: Request, db, a: Activity, owner: User) -> Actor | None:
    """The signer, as far as may_fetch needs one. For something public, only accounts
    already known here (that's where blocks live), with no fetch: when an activity is
    boosted, every server with followers of the booster fetches it at once."""
    public = notes.shared_visibility(a, owner) == "public"
    return await signer_of(request, db, known_only=public)


async def _shared_light(db, activity_id: int) -> tuple[Activity, User]:
    """The activity's id, owner and visibility only: enough for may_fetch and the
    picture links. The whole row carries the recorded streams and the full route (~10 ms
    to load), and a boost brings hundreds of requests for photos and comments."""
    row = (
        await db.execute(
            select(Activity, User)
            .options(
                load_only(
                    Activity.id,
                    Activity.user_id,
                    Activity.visibility,
                    Activity.comment_policy,
                    Activity.shares,
                    raiseload=True,
                )
            )  # fmt: skip
            .join(User, User.id == Activity.user_id)
            .where(Activity.id == activity_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404)
    return row


async def _shared(db, activity_id: int) -> tuple[Activity, User]:
    row = (
        await db.execute(
            select(Activity, User)
            .join(User, User.id == Activity.user_id)
            .where(Activity.id == activity_id)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404)
    return row


async def activity_object(request: Request, db, activity_id: int):
    if (hit := notes.cached_note(activity_id)) is not None:  # public, built moments ago
        doc, owner_id = hit
        signer = await signer_of(request, db, known_only=True)
        if signer is not None and signer.user_id is None:
            from fedisport.domain import blocking

            if await blocking.blocks(db, owner_id, signer.id):
                raise HTTPException(404)  # blocked, public or not
        return ap(doc, "public, max-age=300")
    a, owner = await _shared(db, activity_id)
    signer = await fetcher_of(request, db, a, owner)
    if not await notes.may_fetch(db, a, owner, signer):
        raise HTTPException(404)
    doc = await notes.note_for(db, a, owner)
    public = notes.shared_visibility(a, owner) == "public"
    if public:
        notes.keep_note(activity_id, doc, owner.id)
    return ap(doc, "public, max-age=300" if a.visibility == "public" else "private, no-store")


@router.get("/activities/{activity_id:int}/detail")
async def activity_detail(request: Request, db: DB, activity_id: int):
    """The privacy-trimmed route, for Fedisport servers: always a signed request."""
    a, owner = await _shared(db, activity_id)
    signer = await signer_of(request, db)
    if signer is None:
        return Response(status_code=401)
    if not await notes.may_fetch(db, a, owner, signer):
        raise HTTPException(404)
    return ap(await notes.detail(db, a, owner), "private, no-store")


@router.get("/activities/{activity_id:int}/replies")
async def activity_replies(request: Request, db: DB, activity_id: int):
    return await _thread(request, db, activity_id, "replies")


@router.get("/activities/{activity_id:int}/likes")
async def activity_likes(request: Request, db: DB, activity_id: int):
    return await _thread(request, db, activity_id, "likes")


async def _thread(request: Request, db, activity_id: int, collection: str):
    """Its comments and likes, by the same rule as the activity itself."""
    a, owner = await _shared_light(db, activity_id)
    if not await notes.may_fetch(db, a, owner, await fetcher_of(request, db, a, owner)):
        raise HTTPException(404)
    public = notes.shared_visibility(a, owner) == "public"
    if public and (doc := notes.cached_collection(activity_id, collection)) is not None:
        return ap(doc, "private, no-store")
    if collection == "replies":
        doc = await conversation.replies_collection(db, a)
    else:
        doc = await conversation.likes_collection(db, a)
    if public:
        notes.keep_collection(activity_id, collection, doc)
    return ap(doc, "private, no-store")


@router.get("/users/{username}/notes/{note}")
async def remote_comment_object(request: Request, db: DB, username: str, note: str):
    """A comment from here on a workout elsewhere, at its id."""
    from fedisport.db.models import RemoteComment

    ap_id = f"{get_settings().public_url}/users/{username}/notes/{note}"
    c = await db.scalar(select(RemoteComment).where(RemoteComment.ap_id == ap_id))
    if c is None:
        raise HTTPException(404)
    if not wants_activitypub(request):
        return RedirectResponse(f"/remote/{c.remote_activity_id}#comments", status_code=303)
    if c.deleted_at is not None:
        return Response(status_code=410)
    n = await conversation.remote_comment_note(db, c)
    if n is None:
        raise HTTPException(404)
    return ap(n)


@router.get("/comments/{comment_id:int}")
async def comment_object(request: Request, db: DB, comment_id: int):
    """A comment made here: the Note for other servers, the activity page for people."""
    c = await db.get(Comment, comment_id)
    if c is None:
        raise HTTPException(404)
    if not wants_activitypub(request):
        return RedirectResponse(f"/activities/{c.activity_id}#comment-{c.id}", status_code=303)
    if c.deleted_at is not None:
        return Response(status_code=410)
    built = None if c.ap_id else await conversation.comment_note(db, c)
    if built is None:
        raise HTTPException(404)
    n, a, owner, _ = built
    if not await notes.may_fetch(db, a, owner, await fetcher_of(request, db, a, owner)):
        raise HTTPException(404)
    return ap(n, "public, max-age=300" if a.visibility == "public" else "private, no-store")


_render_locks: dict[str, asyncio.Lock] = {}


async def _map_fingerprint(db, a: Activity, owner: User, tile_paths) -> str:
    """Everything the picture shows: a change to any of it makes a new picture."""
    import hashlib

    route = await db.scalar(
        select(func.md5(func.ST_AsBinary(Activity.route_public))).where(Activity.id == a.id)
    )
    parts = (
        a.title,
        a.distance_m,
        a.moving_s,
        a.elevation_gain_m,
        a.location_name,
        a.start_time.isoformat(),
        a.utc_offset_min,
        owner.username,
        owner.timezone,
        route,
        sorted(tile_paths or []),  # a picture made before the basemap arrived is redone
    )
    return hashlib.sha256(repr(parts).encode()).hexdigest()[:24]


@router.api_route("/activities/{activity_id:int}/map/{token}.png", methods=["GET", "HEAD"])
async def activity_map(request: Request, db: DB, activity_id: int, token: str):
    """The map picture attached to the Note. Other servers fetch it without signing, so
    the link itself is the key, and it changes with the visibility.

    Rendering takes seconds of CPU, and a public post gets fetched by every server that
    sees it: render once per version, keep it, and let go of the database first."""
    import hmac

    from fedisport import storage
    from fedisport.cpu import TooSlow, run_cpu
    from fedisport.domain.card import render as render_card
    from fedisport.web.picture import card_spec

    a, owner = await _shared_light(db, activity_id)
    if (
        notes.shared_visibility(a, owner) is None
        or not owner.federate_map
        or a.shares == "photos"
        or not hmac.compare_digest(token.split("-", 1)[0], notes.map_token(a))
    ):
        raise HTTPException(404)
    headers = {"Cache-Control": "public, max-age=86400"}
    if (known := notes.cached_map_key(activity_id, token)) and storage.exists(known):
        await db.rollback()
        return Response(b"" if request.method == "HEAD" else storage.get(known),
                        media_type="image/png", headers=headers)  # fmt: skip
    a, owner = await _shared(db, activity_id)  # the whole row, for the picture
    spec = await card_spec(db, a, owner)
    key = (
        f"federated-maps/{a.id}-{token}-{await _map_fingerprint(db, a, owner, spec.tile_paths)}"
        "-p8.png"  # p8: the 256-colour pictures; older, larger ones are drawn again
    )
    if storage.exists(key):
        notes.keep_map_key(activity_id, token, key)
        await db.rollback()
        return Response(
            b"" if request.method == "HEAD" else storage.get(key),
            media_type="image/png",
            headers=headers,
        )
    lock = _render_locks.setdefault(key, asyncio.Lock())
    async with lock:  # simultaneous requests wait for one render
        if not storage.exists(key):
            await db.rollback()  # the connection goes back to the pool during the render
            try:
                png = await run_cpu(render_card, spec, timeout=30)
            except TooSlow:
                raise HTTPException(503, "Busy, try again") from None
            storage.put(key, png)
    _render_locks.pop(key, None)
    notes.keep_map_key(activity_id, token, key)
    return Response(
        b"" if request.method == "HEAD" else storage.get(key),
        media_type="image/png",
        headers=headers,
    )


@router.api_route(
    "/activities/{activity_id:int}/photos/{photo_id:int}/{token}.webp", methods=["GET", "HEAD"]
)
async def activity_photo(request: Request, db: DB, activity_id: int, photo_id: int, token: str):
    """A photo attached to the Note: like the map, the link is the key."""
    import hmac

    from fedisport import storage
    from fedisport.db.models import ActivityPhoto

    a, owner = await _shared_light(db, activity_id)
    photo = await db.get(ActivityPhoto, photo_id)
    if (
        photo is None
        or photo.activity_id != a.id
        or notes.shared_visibility(a, owner) is None
        or a.shares == "map"
        or not hmac.compare_digest(token, notes.photo_token(a, photo_id))
    ):
        raise HTTPException(404)
    key = photo.display_key
    await db.rollback()  # before reading the file: nothing else needs the connection
    return Response(
        b"" if request.method == "HEAD" else storage.get(key),
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=86400"},
    )
