"""Block and mute buttons (profiles), and the list in Settings."""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from fedisport.auth import oidc
from fedisport.db.models import Actor, User
from fedisport.domain import blocking
from fedisport.web.common import DB, safe_back

router = APIRouter()
DONE = {"block": "Blocked", "mute": "Muted", "lift": "Unblocked or unmuted"}


@router.post("/people/{actor_id:int}/{action}")
async def act(request: Request, db: DB, actor_id: int, action: str,
              csrf: Annotated[str, Form()], uid: int = oidc.RequireUser):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await db.get(User, uid)
    actor = await db.get(Actor, actor_id)
    if actor is None or action not in DONE:
        raise HTTPException(404)
    try:
        if action == "block":
            await blocking.block(db, me, actor)
            msg = f"Blocked @{actor.username}. They can't follow you or see your activities here."
        elif action == "mute":
            await blocking.mute(db, me, actor)
            msg = f"Muted @{actor.username}. You won't see them or hear from them."
        else:
            was = await blocking.lift(db, me, actor)
            msg = (f"Unblocked @{actor.username}" if was == "block"
                   else f"Unmuted @{actor.username}")  # fmt: skip
    except blocking.BlockingError as exc:
        raise HTTPException(400, str(exc)) from exc
    await db.commit()
    request.session["flash"] = [msg]
    return RedirectResponse(safe_back(request, "/settings#blocked"), status_code=303)
