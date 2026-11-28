"""ActivityPub endpoints. For now only the instance actor (federation/instance.py) and
the WebFinger that names it; people get actor documents and WebFinger in M3."""

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

from fedisport.config import get_settings
from fedisport.federation import instance
from fedisport.web.common import DB

router = APIRouter()
AP_JSON = "application/activity+json"


@router.get("/.well-known/webfinger")
async def webfinger(resource: str = ""):
    """acct:<domain>@<domain> (or the actor URL) names the instance actor. Servers check
    this after fetching /actor, before they trust its signatures."""
    domain = get_settings().domain
    acct = f"acct:{domain}@{domain}"
    if resource.lower() not in (acct, instance.actor_id().lower()):
        raise HTTPException(404)
    return JSONResponse(
        {
            "subject": acct,
            "aliases": [instance.actor_id()],
            "links": [
                {"rel": "self", "type": AP_JSON, "href": instance.actor_id()},
            ],
        },
        media_type="application/jrd+json",
        headers={"Cache-Control": "public, max-age=3600", "Access-Control-Allow-Origin": "*"},
    )


@router.get("/actor")
async def instance_actor(db: DB):
    return JSONResponse(
        await instance.document(db),
        media_type=AP_JSON,
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/actor/outbox")
async def instance_outbox():
    return JSONResponse(
        {
            "@context": "https://www.w3.org/ns/activitystreams",
            "id": f"{instance.actor_id()}/outbox",
            "type": "OrderedCollection",
            "totalItems": 0,
            "orderedItems": [],
        },
        media_type=AP_JSON,
    )


@router.post("/actor/inbox", status_code=202)
async def instance_inbox():
    """Accepted and dropped: nothing is addressed to the server yet (M3 reads it)."""
    return JSONResponse({}, status_code=202)
