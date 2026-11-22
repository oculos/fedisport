"""The gear collection page: what you own, how far it has gone, retire it."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from fedisport.auth import oidc
from fedisport.db.models import Gear, User
from fedisport.domain import sports
from fedisport.domain.gear import GearError, gear_totals, retire, save_gear, unretire
from fedisport.web.common import DB, render

router = APIRouter()


def _float(text: str) -> float | None:
    text = (text or "").strip().replace(",", ".")
    try:
        return float(text) if text else None
    except ValueError:
        raise GearError("Distances must be numbers") from None


async def _owned(db, gear_id: int, uid: int) -> Gear:
    g = await db.get(Gear, gear_id)
    if g is None or g.user_id != uid:
        raise HTTPException(404)
    return g


def _sports_for_type(gear_type: str) -> list:
    return [s for s in sports.SPORTS.values() if gear_type in s.gear_types]


async def _page(request, db, user: User, form: dict | None, error: str | None, status=200):
    totals = await gear_totals(db, user.id)
    return render(
        request,
        "gear.html",
        {
            "active": [t for t in totals if t.gear.retired_on is None],
            "retired": [t for t in totals if t.gear.retired_on is not None],
            "types": sports.GEAR_TYPES,
            "default_sports": [s for s in sports.SPORTS.values() if s.gear_types],
            "form": form or {"type": "shoes"},
            "error": error,
            "today": date.today().isoformat(),
        },
        user,
        status,
    )


@router.get("/gear", response_class=HTMLResponse)
async def gear_page(request: Request, db: DB, uid: int = oidc.RequireUser):
    return await _page(request, db, await db.get(User, uid), None, None)


@router.post("/gear", response_class=HTMLResponse)
async def add_gear(
    request: Request,
    db: DB,
    csrf: Annotated[str, Form()],
    type: Annotated[str, Form()],
    name: Annotated[str, Form()],
    model: Annotated[str, Form()] = "",
    started_on: Annotated[date | None, Form()] = None,
    initial_km: Annotated[str, Form()] = "",
    alert_km: Annotated[str, Form()] = "",
    default_for: Annotated[list[str] | None, Form()] = None,
    notes: Annotated[str, Form()] = "",
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    try:
        await save_gear(
            db,
            uid,
            gear=None,
            type=type,
            name=name,
            model=model,
            started_on=started_on,
            initial_km=_float(initial_km) or 0.0,
            alert_km=_float(alert_km),
            default_for=default_for or [],
            notes=notes,
        )
        await db.commit()
    except GearError as exc:
        await db.rollback()
        form = {
            "type": type,
            "name": name,
            "model": model,
            "initial_km": initial_km,
            "alert_km": alert_km,
            "notes": notes,
        }
        return await _page(request, db, await db.get(User, uid), form, str(exc), 400)
    return RedirectResponse("/gear", status_code=303)


@router.get("/gear/{gear_id}/edit", response_class=HTMLResponse)
async def edit_gear(request: Request, db: DB, gear_id: int, uid: int = oidc.RequireUser):
    g = await _owned(db, gear_id, uid)
    return render(
        request,
        "gear_edit.html",
        {"g": g, "types": sports.GEAR_TYPES, "sports": _sports_for_type(g.type), "error": None},
        await db.get(User, uid),
    )


@router.post("/gear/{gear_id}", response_class=HTMLResponse)
async def update_gear(
    request: Request,
    db: DB,
    gear_id: int,
    csrf: Annotated[str, Form()],
    name: Annotated[str, Form()],
    model: Annotated[str, Form()] = "",
    started_on: Annotated[date | None, Form()] = None,
    initial_km: Annotated[str, Form()] = "",
    alert_km: Annotated[str, Form()] = "",
    default_for: Annotated[list[str] | None, Form()] = None,
    notes: Annotated[str, Form()] = "",
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    g = await _owned(db, gear_id, uid)
    try:
        await save_gear(
            db,
            uid,
            gear=g,
            type=g.type,  # the type is fixed once created
            name=name,
            model=model,
            started_on=started_on,
            initial_km=_float(initial_km) or 0.0,
            alert_km=_float(alert_km),
            default_for=default_for or [],
            notes=notes,
        )
        await db.commit()
    except GearError as exc:
        await db.rollback()
        g = await _owned(db, gear_id, uid)
        ctx = {
            "g": g,
            "types": sports.GEAR_TYPES,
            "sports": _sports_for_type(g.type),
            "error": str(exc),
        }
        return render(request, "gear_edit.html", ctx, await db.get(User, uid), 400)
    return RedirectResponse("/gear", status_code=303)


@router.post("/gear/{gear_id}/retire")
async def retire_gear(
    request: Request,
    db: DB,
    gear_id: int,
    csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    g = await _owned(db, gear_id, uid)
    retire(g, max(date.today(), g.started_on))
    await db.commit()
    return RedirectResponse("/gear", status_code=303)


@router.post("/gear/{gear_id}/unretire")
async def unretire_gear(
    request: Request,
    db: DB,
    gear_id: int,
    csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    g = await _owned(db, gear_id, uid)
    unretire(g)
    await db.commit()
    return RedirectResponse("/gear", status_code=303)
