"""Settings → Moving accounts: old accounts that are also you (aliases), and moving
this account somewhere else."""

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from fedisport.auth import oidc
from fedisport.db.models import User
from fedisport.domain import moves
from fedisport.federation import instance, outbox, publish
from fedisport.web.common import DB

router = APIRouter()


def _back(request: Request, msg: str, ok: bool = True):
    request.session["move_flash"] = [(ok, msg)]
    return RedirectResponse("/settings#moving", status_code=303)


async def _signer(db, user: User):
    return outbox.user_signer(user) if publish.published(user) else await instance.signer(db)


@router.post("/settings/aliases")
async def add_alias(
    request: Request, db: DB, csrf: Annotated[str, Form()], account: Annotated[str, Form()] = "",
    uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await db.get(User, uid)
    try:
        actor = await moves.add_alias(db, me, account, await _signer(db, me))
    except moves.MoveError as exc:
        return _back(request, str(exc), ok=False)
    await db.commit()
    await _profile_changed(uid)  # servers that check alsoKnownAs see it
    return _back(request, f"Added @{actor.username}@{actor.domain}. You can now move it here.")


async def _profile_changed(uid: int) -> None:
    from fedisport import jobs  # not at import: it opens the queue from settings

    await jobs.enqueue_profile_update(uid)


@router.post("/settings/aliases/remove")
async def remove_alias(request: Request, db: DB, csrf: Annotated[str, Form()],
                       uri: Annotated[str, Form()], uid: int = oidc.RequireUser):  # fmt: skip
    oidc.check_csrf(request, csrf)
    await moves.remove_alias(db, await db.get(User, uid), uri)
    await db.commit()
    await _profile_changed(uid)
    return _back(request, "Removed")


@router.post("/settings/move")
async def move_out(
    request: Request, db: DB, csrf: Annotated[str, Form()], account: Annotated[str, Form()] = "",
    confirm: Annotated[str, Form()] = "", uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    if not confirm:
        return _back(request, "Tick the box to confirm the move", ok=False)
    me = await db.get(User, uid)
    try:
        target, servers = await moves.move_out(db, me, account, await _signer(db, me))
    except moves.MoveError as exc:
        return _back(request, str(exc), ok=False)
    await db.commit()
    return _back(request, f"Moved to @{target.username}@{target.domain}. "
                          f"{servers} {'server' if servers == 1 else 'servers'} of your followers "
                          "were told.")  # fmt: skip


@router.post("/settings/move/cancel")
async def cancel_move(request: Request, db: DB, csrf: Annotated[str, Form()],
                      uid: int = oidc.RequireUser):  # fmt: skip
    oidc.check_csrf(request, csrf)
    await moves.cancel_move(db, await db.get(User, uid))
    await db.commit()
    return _back(request, "Your profile no longer says it moved.")
