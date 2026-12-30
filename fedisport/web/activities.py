"""Manual entry, editing, deleting, and the gear picker on activities."""

from datetime import date, datetime, time
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from fedisport.auth import oidc
from fedisport.db.models import Activity, Gear, User
from fedisport.domain import sports
from fedisport.domain.activities import ActivityError, delete_activity, update_details
from fedisport.domain.gear import GearError, active_gear_for, gear_ids_on, set_activity_gear
from fedisport.domain.localtime import local_start
from fedisport.domain.manual import ManualEntryError, ManualInput, create_manual_activity
from fedisport.domain.photos import photos_for
from fedisport.web.common import DB, render

router = APIRouter()


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


async def _owned(db, activity_id: int, uid: int) -> Activity:
    a = await db.get(Activity, activity_id)
    if a is None or a.user_id != uid:
        raise HTTPException(404)  # not yours = doesn't exist
    return a


def _int_or_none(text: str) -> int | None:
    text = (text or "").strip()
    return int(text) if text.isdigit() else None


# --- manual entry ------------------------------------------------------------------------


async def _form_ctx(db, user: User, sport: str, values: dict, error: str | None) -> dict:
    now = local_start(datetime.now().astimezone(), None, user.timezone)
    choices = await active_gear_for(db, user.id, sport)
    return {
        "sports": sports.SPORTS,
        "sport": sports.get(sport),
        "pool_lengths": sports.POOL_LENGTHS,
        "gear": choices,
        "defaults": values.get(
            "gear_ids", {g.id for g in choices if sport in g.default_for_sports}
        ),
        "v": {"day": now.date().isoformat(), "start": now.strftime("%H:%M"), **values},
        "error": error,
    }


@router.get("/activities/new", response_class=HTMLResponse)
async def new_activity(request: Request, db: DB, sport: str = "run", uid: int = oidc.RequireUser):
    user = await oidc.current_user(request, db)  # with the nav counts
    ctx = await _form_ctx(db, user, sport if sport in sports.SPORTS else "run", {}, None)
    if _is_htmx(request):  # sport changed: swap just the sport-specific fields
        return render(request, "_manual_fields.html", ctx, user)
    return render(request, "manual_new.html", ctx, user)


@router.post("/activities/new", response_class=HTMLResponse)
async def create_activity(
    request: Request,
    db: DB,
    csrf: Annotated[str, Form()],
    sport: Annotated[str, Form()],
    day: Annotated[date, Form()],
    start: Annotated[time, Form()],
    duration: Annotated[str, Form()],
    distance: Annotated[str, Form()] = "",
    title: Annotated[str, Form()] = "",
    notes: Annotated[str, Form()] = "",
    visibility: Annotated[str, Form()] = "followers",
    effort: Annotated[str, Form()] = "",
    elevation: Annotated[str, Form()] = "",
    avg_hr: Annotated[str, Form()] = "",
    avg_power: Annotated[str, Form()] = "",
    pool_length: Annotated[str, Form()] = "",
    location: Annotated[str, Form()] = "",
    gear: Annotated[list[int] | None, Form()] = None,
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    user = await db.get(User, uid)
    form = ManualInput(
        sport=sport,
        day=day,
        start=start,
        duration=duration,
        distance=distance,
        title=title,
        notes=notes,
        visibility=visibility,
        effort=_int_or_none(effort),
        elevation=elevation,
        avg_hr=avg_hr,
        avg_power=avg_power,
        pool_length=_int_or_none(pool_length),
        location=location,
        gear_ids=tuple(gear or ()),
    )
    try:
        activity = await create_manual_activity(db, user, form)
        await db.commit()
        from fedisport import jobs

        await jobs.enqueue_sync(activity.id)
    except (ManualEntryError, GearError) as exc:
        await db.rollback()
        values = {**form.__dict__, "day": day.isoformat(), "start": start.strftime("%H:%M")}
        values["gear_ids"] = set(form.gear_ids)
        ctx = await _form_ctx(db, user, sport, values, str(exc))
        return render(request, "manual_new.html", ctx, user, status=400)
    return RedirectResponse(f"/activities/{activity.id}", status_code=303)


# --- edit & delete -------------------------------------------------------------------------


@router.get("/activities/{activity_id}/edit", response_class=HTMLResponse)
async def edit_activity(request: Request, db: DB, activity_id: int, uid: int = oidc.RequireUser):
    a = await _owned(db, activity_id, uid)
    user = await oidc.current_user(request, db)  # with the nav counts
    photos = await photos_for(db, a.id)
    ctx = {
        "a": a,
        "error": None,
        "photos": photos,
        "flash": request.session.pop("flash", []),
        "losing": await _what_goes_with(db, a.id, len(photos)),
        "sport_choices": sport_choices(),
    }
    return render(request, "activity_edit.html", ctx, user)


def sport_choices() -> list[tuple[str, str]]:
    """What a recorded activity can be called: the sports that have a distance."""
    return [(k, s.label) for k, s in sports.SPORTS.items() if s.distance != "none"]


async def _what_goes_with(db, activity_id: int, photos: int) -> dict:
    """What deleting an activity takes along: other people's comments and likes too."""
    from sqlalchemy import func

    from fedisport.db.models import Comment, Like

    comments = await db.scalar(
        select(func.count(Comment.id)).where(
            Comment.activity_id == activity_id, Comment.deleted_at.is_(None)
        )
    )
    likes = await db.scalar(select(func.count(Like.id)).where(Like.activity_id == activity_id))
    return {"comments": comments, "likes": likes, "photos": photos}


@router.post("/activities/{activity_id}/edit", response_class=HTMLResponse)
async def save_activity(
    request: Request,
    db: DB,
    activity_id: int,
    csrf: Annotated[str, Form()],
    title: Annotated[str, Form()],
    visibility: Annotated[str, Form()],
    notes: Annotated[str, Form()] = "",
    effort: Annotated[str, Form()] = "",
    location: Annotated[str | None, Form()] = None,
    no_records: Annotated[str, Form()] = "",  # a checkbox: absent = counts
    comment_policy: Annotated[str | None, Form()] = None,
    shares: Annotated[str | None, Form()] = None,
    sport: Annotated[str | None, Form()] = None,
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    a = await _owned(db, activity_id, uid)
    if a.source == "file" and sport and sport != a.sport and sport in dict(sport_choices()):
        from fedisport.domain.analysis.runner import invalidate

        a.sport = sport  # the file said something else, or nothing we knew
        await invalidate(db, a.id)  # best efforts are per sport
    try:
        update_details(
            a,
            title,
            notes,
            visibility,
            _int_or_none(effort),
            location,
            not no_records,
            comment_policy,
            shares,
        )
    except ActivityError as exc:
        user = await db.get(User, uid)
        ctx = {"a": a, "error": str(exc), "photos": await photos_for(db, a.id), "flash": [],
               "sport_choices": sport_choices()}  # fmt: skip
        return render(request, "activity_edit.html", ctx, user, 400)
    await db.commit()
    from fedisport import jobs

    await jobs.enqueue_sync(a.id)  # followers elsewhere get the edit (or the retraction)
    return RedirectResponse(f"/activities/{activity_id}", status_code=303)


@router.post("/activities/{activity_id}/announce")
async def announce(request: Request, db: DB, activity_id: int, csrf: Annotated[str, Form()],
                   uid: int = oidc.RequireUser):  # fmt: skip
    """Post an old or imported activity to followers after all: the owner's call."""
    oidc.check_csrf(request, csrf)
    a = await db.get(Activity, activity_id)
    if a is None or a.user_id != uid:
        raise HTTPException(404)
    a.extra = {**(a.extra or {}), "announce": True}
    await db.commit()
    from fedisport import jobs

    await jobs.enqueue_sync(a.id)
    return RedirectResponse(f"/activities/{a.id}", status_code=303)


@router.post("/activities/{activity_id}/delete")
async def remove_activity(
    request: Request,
    db: DB,
    activity_id: int,
    csrf: Annotated[str, Form()],
    confirm: Annotated[str, Form()] = "",
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    a = await _owned(db, activity_id, uid)
    losing = await _what_goes_with(db, a.id, 0)
    if (losing["comments"] or losing["likes"]) and not confirm:
        request.session["flash"] = ["Tick the box to delete it with its comments and likes"]
        return RedirectResponse(f"/activities/{a.id}/edit", status_code=303)
    sent = a.federated_visibility
    from fedisport.federation import notes

    reached = await notes.reached_inboxes(db, a.id) if sent else []  # before they go with it
    await delete_activity(db, a)
    await db.commit()
    if sent:
        from fedisport import jobs

        await jobs.enqueue_retract(uid, activity_id, sent, reached)
    return RedirectResponse("/you", status_code=303)


# --- gear picker ---------------------------------------------------------------------------


async def _gear_ctx(db, a: Activity, uid: int, editing: bool) -> dict:
    on = await gear_ids_on(db, a.id)
    attached = (await db.scalars(select(Gear).where(Gear.id.in_(on)))).all() if on else []
    choices = await active_gear_for(db, uid, a.sport)
    # keep retired gear that's already attached selectable, so saving doesn't drop it
    choices += [g for g in attached if g.retired_on is not None]
    return {
        "activity_id": a.id,
        "attached": attached,
        "choices": choices,
        "on": on,
        "editing": editing,
    }


@router.get("/activities/{activity_id}/gear", response_class=HTMLResponse)
async def gear_picker(
    request: Request, db: DB, activity_id: int, edit: bool = True, uid: int = oidc.RequireUser
):
    a = await _owned(db, activity_id, uid)
    ctx = await _gear_ctx(db, a, uid, editing=edit)
    if _is_htmx(request):
        return render(request, "_activity_gear.html", ctx)
    user = await db.get(User, uid)
    return render(request, "activity_gear_page.html", {**ctx, "a": a}, user)


@router.post("/activities/{activity_id}/gear", response_class=HTMLResponse)
async def save_gear_on_activity(
    request: Request,
    db: DB,
    activity_id: int,
    csrf: Annotated[str, Form()],
    gear: Annotated[list[int] | None, Form()] = None,
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    a = await _owned(db, activity_id, uid)
    try:
        await set_activity_gear(db, uid, a, gear or [])
    except GearError as exc:
        raise HTTPException(400, str(exc)) from exc
    await db.commit()
    if _is_htmx(request):
        return render(request, "_activity_gear.html", await _gear_ctx(db, a, uid, editing=False))
    return RedirectResponse(f"/activities/{activity_id}", status_code=303)
