"""Reporting (for everyone signed in) and Admin → Reports."""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from fedisport.auth import oidc
from fedisport.db.models import Actor, Report, User
from fedisport.domain import admin, reports
from fedisport.web.admin import _admin, _admin_render, _me
from fedisport.web.common import DB, render

router = APIRouter()
KINDS = ("comment", "activity", "remote_activity")


async def _what(db, actor_id: int | None, kind: str | None, item_id: int | None):
    """(target actor, [item]) from the link's parameters, or 404."""
    items = []
    target = None
    if kind:
        if kind not in KINDS or item_id is None:
            raise HTTPException(404)
        found = await reports.describe(db, kind, item_id)
        if found is None:
            raise HTTPException(404)
        item, author_id = found
        items.append(item)
        target = await db.get(Actor, author_id)
    elif actor_id is not None:
        target = await db.get(Actor, actor_id)
    if target is None:
        raise HTTPException(404)
    return target, items


@router.get("/report", response_class=HTMLResponse)
async def report_form(request: Request, db: DB, actor: int | None = None,
                      kind: str | None = None, id: int | None = None):  # noqa: A002  # fmt: skip
    me = await _me(request, db)
    target, items = await _what(db, actor, kind, id)
    ctx = {"target": target, "items": items, "kind": kind, "item_id": id,
           "handle": reports.handle_of(target), "remote": target.user_id is None,
           "server": reports.server_of(target), "form": {}}  # fmt: skip
    return render(request, "report.html", ctx, me)


@router.post("/report", response_class=HTMLResponse)
async def report_send(
    request: Request, db: DB, csrf: Annotated[str, Form()],
    actor: Annotated[int | None, Form()] = None, kind: Annotated[str, Form()] = "",
    item_id: Annotated[int | None, Form()] = None, reason: Annotated[str, Form()] = "",
    forward: Annotated[bool, Form()] = False,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await _me(request, db)
    target, items = await _what(db, actor, kind or None, item_id)
    try:
        await reports.file_local(db, me, target, items, reason, forward)
    except reports.ReportError as exc:
        ctx = {"target": target, "items": items, "kind": kind, "item_id": item_id,
               "handle": reports.handle_of(target), "remote": target.user_id is None,
               "server": reports.server_of(target), "error": str(exc),
               "form": {"reason": reason, "forward": forward}}  # fmt: skip
        return render(request, "report.html", ctx, me, 400)
    await db.commit()
    return render(request, "report.html", {"sent": True, "handle": reports.handle_of(target),
                                           "forwarded": forward and target.user_id is None,
                                           "server": reports.server_of(target)}, me)  # fmt: skip


# --- Admin → Reports -------------------------------------------------------------------------


@router.get("/admin/reports", response_class=HTMLResponse)
async def queue(request: Request, db: DB, state: str = "open"):
    me = await _admin(request, db)
    if state not in ("open", "resolved", "dismissed"):
        state = "open"
    ctx = {"rows": await reports.queue(db, state), "state": state,
           "open_n": await reports.open_count(db)}  # fmt: skip
    return _admin_render(request, "reports", ctx, me)


ACTIONS = {
    "dismiss": "Dismissed",
    "remove": "Removed the reported comments",
    "suspend": "Suspended the account",
    "unsuspend": "Unsuspended the account",
    "forward": "Sent it to their server",
    "resolve": "Resolved",
}


@router.post("/admin/reports/{report_id:int}/{action}")
async def act(request: Request, db: DB, report_id: int, action: str,
              csrf: Annotated[str, Form()]):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    r = await db.get(Report, report_id)
    if r is None or action not in ACTIONS:
        raise HTTPException(404)
    target = await db.get(Actor, r.target_actor_id) if r.target_actor_id else None
    msg = ACTIONS[action]
    if action == "dismiss":
        await reports.resolve(db, me, r, "dismissed", msg)
    elif action == "resolve":
        await reports.resolve(db, me, r, "resolved", msg)
    elif action == "remove":
        n = await reports.remove_items(db, r)
        msg = f"Removed {n} comment{'s' if n != 1 else ''}"
        await reports.resolve(db, me, r, "resolved", msg)
    elif action in ("suspend", "unsuspend"):
        if target is None:
            raise HTTPException(404)
        if target.user_id is not None:
            user = await db.get(User, target.user_id)
            try:
                await admin.set_suspended(db, me, user, action == "suspend")
            except admin.AdminError as exc:
                request.session["flash"] = [str(exc)]
                return RedirectResponse("/admin/reports", status_code=303)
        elif action == "suspend":
            await reports.suspend_remote(db, target)
            await admin.audit(db, me, "suspend_remote", account=reports.handle_of(target))
        else:
            target.suspended_at = None
            await admin.audit(db, me, "unsuspend_remote", account=reports.handle_of(target))
        if action == "suspend":
            await reports.resolve(db, me, r, "resolved", msg)
    elif action == "forward" and not await reports.send_flag(db, r):
        raise HTTPException(400)
    await db.commit()
    request.session["flash"] = [f"{r.target_label}: {msg.lower()}"]
    return RedirectResponse("/admin/reports", status_code=303)
