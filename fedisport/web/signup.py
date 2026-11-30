"""/join (when the admin allows sign-ups), and the waiting list in Admin → People."""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from fedisport.auth import oidc
from fedisport.auth.idp_admin import get_idp_admin
from fedisport.config import get_settings
from fedisport.db.models import SignupRequest
from fedisport.domain import admin, signups
from fedisport.web.admin import _admin
from fedisport.web.common import DB, render

router = APIRouter()


def _ip(request: Request) -> str:
    return request.client.host if request.client else "-"


async def _ctx(db, **extra) -> dict:
    import json

    from fedisport.domain import pow

    site = await admin.site(db)
    return {"site": site, "mode": site.registrations, "form": {},
            "possible": get_idp_admin().supports_invites,
            "pow": json.dumps(pow.challenge()), **extra}  # fmt: skip


@router.get("/join", response_class=HTMLResponse)
async def join_page(request: Request, db: DB):
    if await oidc.current_user(request, db):
        return RedirectResponse("/", status_code=303)
    return render(request, "join.html", await _ctx(db))


@router.post("/join", response_class=HTMLResponse)
async def join(
    request: Request, db: DB, csrf: Annotated[str, Form()],
    handle: Annotated[str, Form()] = "", email: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "", website: Annotated[str, Form()] = "",
    pow_salt: Annotated[str, Form()] = "", pow_number: Annotated[str, Form()] = "",
    pow_challenge: Annotated[str, Form()] = "", pow_signature: Annotated[str, Form()] = "",
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    ctx = await _ctx(db)
    if ctx["mode"] == "invite" or not ctx["possible"]:
        raise HTTPException(404)
    form = {"handle": handle, "email": email, "reason": reason}
    if website:  # the field people never see: filled in only by bots
        return render(request, "join.html", {**ctx, "asked": True})
    from fedisport.domain import pow

    if not pow.verify(pow_salt, pow_number, pow_challenge, pow_signature):
        return render(request, "join.html", {**ctx, "form": form, "error": "The check "
                      "that you're not a bot didn't finish. Wait for it, then send again."},
                      None, 400)  # fmt: skip
    try:
        signups.throttle(_ip(request))
        if ctx["mode"] == "open":
            claimed = await signups.join_now(db, get_idp_admin(), handle, email,
                                             get_settings().public_url)  # fmt: skip
            await db.commit()
            return render(request, "join.html", {**ctx, "claimed": claimed})
        await signups.ask(db, handle, email, reason, _ip(request))
    except signups.SignupError as exc:
        await db.rollback()  # (an invite made before the error goes too)
        ctx = await _ctx(db)
        return render(request, "join.html", {**ctx, "error": str(exc), "form": form}, None, 400)
    await db.commit()
    return render(request, "join.html", {**ctx, "asked": True})


@router.get("/join/handle", response_class=HTMLResponse)
async def check_handle(request: Request, db: DB, handle: str = ""):
    """As they type (rate limited like the form itself, but more generously)."""
    site = await admin.site(db)
    if site.registrations == "invite":
        raise HTTPException(404)
    handle = handle.strip().lower()
    why = await signups.handle_problem(db, handle) if handle else None
    ok = bool(handle) and why is None
    from markupsafe import escape

    text = f"@{escape(handle)} is free" if ok else escape(why or "")
    return HTMLResponse(f'<small id="handle-check" class="{"ok" if ok else "alert-text"}" '
                        f'role="status">{text}</small>')  # fmt: skip


@router.post("/admin/signups/{request_id:int}/{action}")
async def decide(request: Request, db: DB, request_id: int, action: str,
                 csrf: Annotated[str, Form()]):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    r = await db.get(SignupRequest, request_id)
    if r is None or action not in ("approve", "decline"):
        raise HTTPException(404)
    try:
        if action == "approve":
            claimed = await signups.approve(db, me, r, get_idp_admin(), get_settings().public_url)
            msg = (f"@{r.handle} approved: we've emailed them a link to set their password"
                   if claimed.emailed else
                   f"@{r.handle} approved, but no email could be sent: their one-time "
                   f"password is {claimed.temporary_password}")  # fmt: skip
        else:
            await signups.decline(db, me, r)
            msg = f"@{r.handle} declined"
    except signups.SignupError as exc:
        await db.rollback()
        msg = str(exc)
    await db.commit()
    request.session["flash"] = [msg]
    return RedirectResponse("/admin/users#signups", status_code=303)
