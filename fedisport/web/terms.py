"""/terms (anyone), /consent (asked at the next visit when the terms change), heart-rate
consent in Settings, and the admin's editor for the text."""

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from fedisport.auth import oidc
from fedisport.config import get_settings
from fedisport.db.models import User
from fedisport.domain import admin, terms
from fedisport.web.common import DB, render

router = APIRouter()


async def _doc(db) -> tuple:
    site = await admin.site(db)
    return site, terms.current(site, get_settings().domain)


@router.get("/terms", response_class=HTMLResponse)
async def terms_page(request: Request, db: DB):
    me = await oidc.current_user(request, db)
    site, body = await _doc(db)
    ctx = {"site": site, "body": terms.render(body)}
    return render(request, "terms.html", ctx, me)


@router.get("/consent", response_class=HTMLResponse)
async def consent_page(request: Request, db: DB, uid: int = oidc.RequireUser):
    me = await oidc.current_user(request, db)
    site, body = await _doc(db)
    if me is None:
        return RedirectResponse("/", status_code=303)
    return render(request, "consent.html", {
        "site": site, "body": terms.render(body),
        "changed": me.terms_version is not None and me.terms_version < site.terms_version,
        "terms_ok": me.terms_version is not None and me.terms_version >= site.terms_version,
    }, me)  # fmt: skip


@router.post("/consent")
async def consent_save(
    request: Request, db: DB, csrf: Annotated[str, Form()],
    agree: Annotated[str, Form()] = "", heart_rate: Annotated[str, Form()] = "",
    uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await db.get(User, uid)
    site = await admin.site(db)
    if not agree:
        request.session["flash"] = ["To keep using this server, agree to the terms"]
        return RedirectResponse("/consent", status_code=303)
    await terms.agree(db, me, site, hr=heart_rate == "yes")
    await db.commit()
    return RedirectResponse("/", status_code=303)


@router.post("/settings/heart-rate")
async def heart_rate(
    request: Request, db: DB, csrf: Annotated[str, Form()], keep: Annotated[str, Form()] = "",
    uid: int = oidc.RequireUser,
):  # fmt: skip
    """Give or withdraw consent; withdrawing deletes the heart rate already stored."""
    oidc.check_csrf(request, csrf)
    me = await db.get(User, uid)
    await terms.set_hr_consent(db, me, keep == "yes")
    await db.commit()
    return RedirectResponse("/settings?saved=heart#heart-rate", status_code=303)


# --- the admin's editor -------------------------------------------------------------------


@router.get("/admin/terms", response_class=HTMLResponse)
async def admin_terms(request: Request, db: DB):
    from fedisport.web.admin import _admin, _admin_render

    me = await _admin(request, db)
    site, body = await _doc(db)
    return _admin_render(request, "terms", {
        "site": site, "body": body, "missing": terms.placeholders(body),
        "saved": request.query_params.get("saved") == "1",
    }, me)  # fmt: skip


@router.post("/admin/terms")
async def admin_terms_save(
    request: Request, db: DB, csrf: Annotated[str, Form()], body: Annotated[str, Form()] = "",
    reset: Annotated[str, Form()] = "",
):  # fmt: skip
    from fedisport.web.admin import _admin

    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    await admin.save_terms(db, me, "" if reset else body, get_settings().domain)
    await db.commit()
    return RedirectResponse("/admin/terms?saved=1", status_code=303)
