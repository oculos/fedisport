"""Invites (everyone), the invite link a friend opens, /about, and the admin pages."""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from fedisport.auth import oidc
from fedisport.auth.idp_admin import get_idp_admin
from fedisport.config import get_settings
from fedisport.db.models import Invite, User
from fedisport.domain import admin
from fedisport.web.common import DB, render

router = APIRouter()

ADMIN_TABS = [("users", "People"), ("invites", "Invites"), ("site", "Site"),
              ("reports", "Reports"), ("blocks", "Domain blocks"), ("connectors", "Connectors"),
              ("terms", "Terms & privacy"),
              ("audit", "Log")]  # fmt: skip


async def _me(request: Request, db) -> User:
    me = await oidc.current_user(request, db)
    if me is None:
        raise HTTPException(303, headers={"Location": "/auth/login"})
    return me


async def _admin(request: Request, db) -> User:
    me = await _me(request, db)
    if not me.is_admin:
        raise HTTPException(404)  # nothing to see here
    s = await admin.site(db)  # a newer Fedisport, for the banner on every admin page
    if s.update_latest:
        request.state.update = {"version": s.update_latest, "urgent": s.update_urgent,
                                "notes": s.update_notes}  # fmt: skip
    return me


# --- invites, for everyone ------------------------------------------------------------


async def _invites_ctx(db, me: User, **extra) -> dict:
    idp = get_idp_admin()
    rows = await admin.invites_of(db, me)
    return {
        "rows": [(inv, admin.invite_state(inv), used_by) for inv, _, used_by in rows],
        "left": await admin.invites_left(db, me),
        "with_accounts": idp.supports_invites,
        "site": await admin.site(db),
        **extra,
    }


@router.get("/invites", response_class=HTMLResponse)
async def invites_page(request: Request, db: DB):
    me = await _me(request, db)
    return render(request, "invites.html", await _invites_ctx(db, me), me)


@router.post("/invites", response_class=HTMLResponse)
async def create_invite(
    request: Request, db: DB, csrf: Annotated[str, Form()], note: Annotated[str, Form()] = ""
):
    oidc.check_csrf(request, csrf)
    me = await _me(request, db)
    try:
        made = await admin.create_invite(db, me, note=note)
    except admin.AdminError as exc:  # raised before anything is written
        ctx = await _invites_ctx(db, me, error=str(exc), form={"note": note})
        return render(request, "invites.html", ctx, me, 400)
    await db.commit()
    link = f"{get_settings().public_url}/invite/{made.code}"
    ctx = await _invites_ctx(db, me, made=made, link=link)
    return render(request, "invites.html", ctx, me)  # the code is shown this once


@router.post("/invites/{invite_id:int}/revoke")
async def revoke_invite(request: Request, db: DB, invite_id: int, csrf: Annotated[str, Form()]):
    oidc.check_csrf(request, csrf)
    me = await _me(request, db)
    inv = await db.get(Invite, invite_id)
    if inv is None:
        raise HTTPException(404)
    try:
        await admin.revoke_invite(db, me, inv, get_idp_admin())
    except admin.AdminError as exc:
        await db.commit()  # a revoke that couldn't tidy the provider still stands
        request.session["flash"] = [str(exc)]
    await db.commit()
    back = "/admin/invites" if request.query_params.get("from") == "admin" else "/invites"
    return RedirectResponse(back, status_code=303)


# --- the link a friend opens ----------------------------------------------------------


@router.get("/invite/{code}", response_class=HTMLResponse)
async def invite_landing(request: Request, db: DB, code: str):
    me = await oidc.current_user(request, db)
    inv = await admin.valid_invite(db, code)
    if me is not None:
        request.session["flash"] = ["You're already in."]
        return RedirectResponse("/", status_code=303)
    if inv is not None:
        request.session["invite"] = code  # the welcome page fills it in
    return await _landing(request, db, code, inv)


async def _landing(request, db, code, inv, status=None, **extra):
    inviter = await db.get(User, inv.created_by) if inv and inv.created_by else None
    ctx = {"invite": inv, "inviter": inviter, "site": await admin.site(db), "code": code,
           "with_accounts": get_idp_admin().supports_invites, "form": {}, **extra}  # fmt: skip
    return render(request, "invite.html", ctx, None, status or (200 if inv else 404))


@router.post("/invite/{code}", response_class=HTMLResponse)
async def claim_invite(
    request: Request, db: DB, code: str, csrf: Annotated[str, Form()],
    handle: Annotated[str, Form()] = "", email: Annotated[str, Form()] = "",
):  # fmt: skip
    """The friend picks their handle: their sign-in account is made with it."""
    oidc.check_csrf(request, csrf)
    if not get_idp_admin().supports_invites:
        raise HTTPException(404)
    try:
        claimed = await admin.claim_invite(
            db, code, get_idp_admin(), handle=handle, email=email,
            public_url=get_settings().public_url,
        )  # fmt: skip
    except admin.AdminError as exc:
        await db.rollback()
        inv = await admin.valid_invite(db, code)
        form = {"handle": handle, "email": email}
        return await _landing(request, db, code, inv, 400, error=str(exc), form=form)
    await db.commit()
    request.session["invite"] = code
    inv = await admin.valid_invite(db, code)
    return await _landing(request, db, code, inv, claimed=claimed)


@router.get("/invite/{code}/handle", response_class=HTMLResponse)
async def check_handle(request: Request, db: DB, code: str, handle: str = ""):
    """As they type: is it free? (Only for someone holding an open invite.)"""
    inv = await admin.valid_invite(db, code)
    if inv is None or inv.idp_subject:
        raise HTTPException(404)
    handle = handle.strip().lower()
    why = await admin.handle_problem(db, handle, inv) if handle else None
    ok = bool(handle) and why is None
    return HTMLResponse(
        f'<small id="handle-check" class="{"ok" if ok else "alert-text"}" role="status">'
        f"{'@' + handle + ' is free' if ok else (why or '')}</small>"
    )


@router.get("/about", response_class=HTMLResponse)
async def about(request: Request, db: DB):
    me = await oidc.current_user(request, db)
    from fedisport.domain import blocks

    admins = (
        await db.scalars(select(User).where(User.is_admin, User.suspended_at.is_(None)))
    ).all()
    site = await admin.site(db)
    moderated = blocks.public_list([b for b, _ in await blocks.all_blocks(db)], site.publish_blocks)
    ctx = {"site": site, "admins": admins, "moderated": moderated,
           "severities": blocks.SEVERITY_NAMES}  # fmt: skip
    return render(request, "about.html", ctx, me)


# --- admin ----------------------------------------------------------------------------


def _admin_render(request, tab: str, ctx: dict, me: User, status: int = 200):
    ctx = {"tab": tab, "tabs": ADMIN_TABS, "flash": request.session.pop("flash", []),
           "update": getattr(request.state, "update", None), **ctx}  # fmt: skip
    return render(request, f"admin_{tab}.html", ctx, me, status)


@router.get("/admin")
async def admin_home(request: Request, db: DB):
    await _admin(request, db)
    return RedirectResponse("/admin/users", status_code=303)


@router.get("/admin/users", response_class=HTMLResponse)
async def admin_users(request: Request, db: DB):
    me = await _admin(request, db)
    from fedisport.domain import signups

    ctx = {"people": await admin.people(db), "signups": await signups.waiting(db)}
    return _admin_render(request, "users", ctx, me)


@router.post("/admin/users/{user_id:int}/{action}")
async def admin_user_action(
    request: Request, db: DB, user_id: int, action: str, csrf: Annotated[str, Form()]
):
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    target = await db.get(User, user_id)
    if target is None:
        raise HTTPException(404)
    try:
        if action in ("suspend", "unsuspend"):
            await admin.set_suspended(db, me, target, action == "suspend")
        elif action in ("promote", "demote"):
            await admin.set_admin(db, me, target, action == "promote")
        else:
            raise HTTPException(404)
        await db.commit()
    except admin.AdminError as exc:
        await db.rollback()
        request.session["flash"] = [str(exc)]
    return RedirectResponse("/admin/users", status_code=303)


@router.get("/admin/invites", response_class=HTMLResponse)
async def admin_invites(request: Request, db: DB):
    me = await _admin(request, db)
    rows = [
        (inv, admin.invite_state(inv), by, used)
        for inv, by, used in await admin.invites_of(db, None)
    ]
    return _admin_render(request, "invites", {"rows": rows}, me)


@router.get("/admin/site", response_class=HTMLResponse)
async def admin_site(request: Request, db: DB):
    me = await _admin(request, db)
    saved = request.query_params.get("saved") == "1"
    site = await admin.site(db)
    if site.hub_state == "pending":  # did they open the email link yet?
        from fedisport.domain import network

        await network.refresh(db, site)
        await db.commit()
    ctx = {"site": site, "saved": saved, "can_take_signups": get_idp_admin().supports_invites,
           "hub_url": get_settings().hub_url, "domain": get_settings().domain,
           "config_update_check": get_settings().update_check}  # fmt: skip
    return _admin_render(request, "site", ctx, me)


@router.post("/admin/network/{action}")
async def network_action(
    request: Request, db: DB, action: str, csrf: Annotated[str, Form()],
    email: Annotated[str, Form()] = "", listed: Annotated[bool, Form()] = False,
    consent: Annotated[bool, Form()] = False,
):  # fmt: skip
    """Join the Fedisport network, change the listing, or leave."""
    from fedisport.domain import network

    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    site = await admin.site(db)
    try:
        if action == "join":
            if not consent:
                raise network.HubError("Tick the box to agree to be contacted")
            await network.join(db, site, email, listed)
            msg = f"Almost there: open the link we've emailed to {email} to confirm."
        elif action == "listing":
            await network.set_listed(db, site, listed)
            msg = "Listed on joinfedisport.org" if listed else "No longer listed publicly"
        elif action == "leave":
            await network.leave(db, site)
            msg = "This server left the Fedisport network; its address there is deleted."
        else:
            raise HTTPException(404)
        await admin.audit(db, me, "network_" + action)
        await db.commit()
    except network.HubError as exc:
        await db.rollback()
        msg = str(exc)
    request.session["flash"] = [msg]
    return RedirectResponse("/admin/site#network", status_code=303)


@router.post("/admin/site")
async def admin_site_save(
    request: Request, db: DB, csrf: Annotated[str, Form()],
    name: Annotated[str, Form()] = "", description: Annotated[str, Form()] = "",
    about: Annotated[str, Form()] = "", contact_email: Annotated[str, Form()] = "",
    rules: Annotated[str, Form()] = "", signups: Annotated[str, Form()] = "invite",
    invites_per_user: Annotated[int, Form()] = 5, invite_days: Annotated[int, Form()] = 14,
    default_profile_mode: Annotated[str, Form()] = "approval",
    registrations: Annotated[str, Form()] = "invite",
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    try:
        await admin.save_site(
            db, me, name=name, description=description, about=about,
            contact_email=contact_email, rules=rules, signups=signups,
            invites_per_user=invites_per_user, invite_days=invite_days,
            default_profile_mode=default_profile_mode,
            registrations=registrations if get_idp_admin().supports_invites else "invite",
        )  # fmt: skip
    except admin.AdminError as exc:
        raise HTTPException(400, str(exc)) from exc
    await db.commit()
    from fedisport.domain import branding

    branding.invalidate()
    branding.ensure(name.strip() or "Fedisport", rewrite=True)
    from fedisport.domain import network

    await network.settings_changed(db, await admin.site(db))  # the list on joinfedisport.org
    await db.commit()
    return RedirectResponse("/admin/site?saved=1", status_code=303)


@router.get("/admin/audit", response_class=HTMLResponse)
async def admin_audit(request: Request, db: DB):
    me = await _admin(request, db)
    return _admin_render(request, "audit", {"rows": await admin.audit_log(db)}, me)
