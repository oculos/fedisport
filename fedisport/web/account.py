"""Settings → Your data: download everything, or delete the account."""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

from fedisport import storage
from fedisport.auth import oidc
from fedisport.auth.idp_admin import get_idp_admin
from fedisport.db.models import Export, User
from fedisport.domain import account
from fedisport.web.common import DB, render

router = APIRouter()


@router.post("/settings/export")
async def export(
    request: Request, db: DB, csrf: Annotated[str, Form()], uid: int = oidc.RequireUser
):
    oidc.check_csrf(request, csrf)
    from fedisport.jobs import enqueue_export

    e = await account.request_export(db, await db.get(User, uid))
    await db.commit()
    if e is not None:
        await enqueue_export(e.id)
    return RedirectResponse("/settings#data", status_code=303)


@router.get("/settings/export/{export_id:int}.zip")
async def download(request: Request, db: DB, export_id: int, uid: int = oidc.RequireUser):
    e = await db.get(Export, export_id)
    if e is None or e.user_id != uid or e.status != "ready" or not e.storage_key:
        raise HTTPException(404)
    user = await db.get(User, uid)
    name = f"fedisport-{user.username}-{e.finished_at:%Y-%m-%d}.zip"
    return StreamingResponse(
        storage.read_chunks(e.storage_key),  # decrypted 4 MB at a time, never whole
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Content-Length": str(e.size_bytes),
            "Cache-Control": "private, no-store",
        },
    )


@router.post("/settings/delete")
async def delete_me(
    request: Request, db: DB, csrf: Annotated[str, Form()],
    confirm: Annotated[str, Form()] = "", uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    user = await db.get(User, uid)
    if confirm.strip().lower().lstrip("@") != user.username:
        request.session["data_flash"] = [f"Type your handle, {user.username}, to confirm"]
        return RedirectResponse("/settings#data", status_code=303)
    try:
        username = user.username
        keys, warning = await account.delete_account(db, user, get_idp_admin())
    except account.AccountError as exc:
        request.session["data_flash"] = [str(exc)]
        return RedirectResponse("/settings#data", status_code=303)
    await db.commit()
    await account.tell_servers(db, username)  # other servers delete their copies too
    await asyncio.to_thread(account.remove_files, keys)
    request.session.clear()
    request.session["goodbye"] = warning or ""
    return RedirectResponse("/goodbye", status_code=303)


@router.get("/goodbye", response_class=HTMLResponse)
async def goodbye(request: Request):
    if "goodbye" not in request.session:
        return RedirectResponse("/", status_code=303)
    warning = request.session.pop("goodbye")
    return render(request, "goodbye.html", {"warning": warning}, None)
