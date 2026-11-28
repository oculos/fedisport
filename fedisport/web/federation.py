"""ActivityPub over HTTP: actors, WebFinger, NodeInfo and the inboxes.

The rules about who exists for other servers live in federation/publish.py; what an
inbox does with a signed activity lives in federation/inbox.py.
"""

import json
import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from fedisport.config import get_settings
from fedisport.db.models import Actor, Follow
from fedisport.federation import inbox, instance, publish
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


@router.get("/users/{username}/{collection}")
async def person_collection(db: DB, username: str, collection: str):
    user = await publish.by_username(db, username)
    if user is None or collection not in ("outbox", "followers", "following"):
        raise HTTPException(404)
    uri = f"{publish.social.actor_uri(user.username)}/{collection}"
    total = 0 if collection == "outbox" else await _count(db, user, collection)
    return ap(publish.collection(uri, total))


# --- inboxes ------------------------------------------------------------------------------


async def _inbox(request: Request, db) -> Response:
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
        return Response(status_code=202)  # an account we never knew is gone: nothing to do
    headers = {k.lower(): v for k, v in request.headers.items()}
    path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    try:
        sender = await inbox.verify(db, request.method, path, headers, body)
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
