"""Garmin Connect: the key in Settings, and /garmin, where new activities wait for a
title, notes and photos, and the history comparison (the dry run) is shown."""

import asyncio
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import delete, select, text

from fedisport import storage
from fedisport.auth import oidc
from fedisport.db.models import SHARES, VISIBILITIES, Activity, GarminActivity, GarminLink, User
from fedisport.domain import garmin
from fedisport.web.common import DB, render

router = APIRouter()

MAX_PHOTOS = 10
MAX_PHOTO_BYTES = 25 * 1024 * 1024


def _back(msg: str | None = None, request: Request | None = None):
    if msg and request is not None:
        request.session["garmin_flash"] = [msg]
    return RedirectResponse("/settings#garmin", status_code=303)


@router.post("/settings/garmin")
async def connect(
    request: Request, db: DB, csrf: Annotated[str, Form()], key: Annotated[str, Form()] = "",
    uid: int = oidc.RequireUser,
):  # fmt: skip
    """Check the key with Garmin, then keep it (encrypted). Only what starts from now on
    is offered as new; history waits for "Compare with my log"."""
    oidc.check_csrf(request, csrf)
    key = key.strip()
    if not key or len(key) > 4000:
        return _back("Paste the key from Garmin Connect first", request)
    try:
        token, expires = await garmin.exchange(key)
    except garmin.GarminError as exc:
        return _back(str(exc), request)
    link = await db.get(GarminLink, uid)
    now = datetime.now(UTC)
    if link is None:
        link = GarminLink(user_id=uid, since=now)
        db.add(link)
    link.encrypted_key, link.status, link.last_error = garmin.seal(key), "ok", None
    link.encrypted_token, link.token_expires_at = garmin.seal(token), expires
    await db.commit()
    return _back("Connected to Garmin", request)


@router.post("/settings/garmin/disconnect")
async def disconnect(request: Request, db: DB, csrf: Annotated[str, Form()],
                     uid: int = oidc.RequireUser):  # fmt: skip
    """Forget the key and the list; activities already saved stay."""
    oidc.check_csrf(request, csrf)
    await db.execute(delete(GarminActivity).where(GarminActivity.user_id == uid))
    await db.execute(delete(GarminLink).where(GarminLink.user_id == uid))
    await db.commit()
    return _back("Disconnected from Garmin", request)


@router.post("/settings/garmin/survey")
async def survey(request: Request, db: DB, csrf: Annotated[str, Form()],
                 uid: int = oidc.RequireUser):  # fmt: skip
    oidc.check_csrf(request, csrf)
    link = await db.get(GarminLink, uid)
    if link is None or link.status != "ok":
        return _back("Connect Garmin first", request)
    link.surveyed_at = None  # "comparing…" until the job is done
    # start over: what's been uploaded or imported since may match now
    await db.execute(
        delete(GarminActivity).where(
            GarminActivity.user_id == uid, GarminActivity.state.in_(("matched", "missing"))
        )
    )
    await db.commit()
    from fedisport import jobs

    await jobs.enqueue_garmin_survey(uid)
    return RedirectResponse("/garmin#history", status_code=303)


async def garmin_settings(db, uid: int) -> dict:
    """For the Garmin card in Settings."""
    link = await db.get(GarminLink, uid)
    return {"garmin": link, "garmin_new": await garmin.waiting(db, uid) if link else 0}


# --- /garmin -----------------------------------------------------------------------------


async def surveying(db, uid: int) -> bool:
    """A comparison queued or running for them (the job queue is the truth)."""
    return bool(
        await db.scalar(
            text(
                "SELECT 1 FROM procrastinate_jobs WHERE task_name = 'garmin.survey'"
                " AND status IN ('todo', 'doing') AND (args->>'user_id')::bigint = :uid LIMIT 1"
            ),
            {"uid": uid},
        )
    )


async def _ctx(request, db, uid: int, link: GarminLink) -> dict:
    rows = (
        await db.scalars(
            select(GarminActivity)
            .where(GarminActivity.user_id == uid)
            .order_by(GarminActivity.start_time.desc())
        )
    ).all()
    by_state: dict[str, list] = {}
    for r in rows:
        by_state.setdefault(r.state, []).append(r)
    matched_ids = [r.activity_id for r in by_state.get("matched", []) if r.activity_id]
    titles = {}
    if matched_ids:
        q = select(Activity.id, Activity.title).where(Activity.id.in_(matched_ids))
        titles = dict((await db.execute(q)).all())
    running = await surveying(db, uid)
    from fedisport.domain.gear import active_gear_for

    gear_for, by_sport = {}, {}
    for r in by_state.get("new", []) + by_state.get("failed", []):
        sport = garmin.sport_of(r.kind)
        if sport not in by_sport:
            by_sport[sport] = await active_gear_for(db, uid, sport)
        choices = by_sport[sport]
        gear_for[r.id] = (choices, {g.id for g in choices if sport in g.default_for_sports})
    return {
        "gear_for": gear_for,
        "link": link,
        "by_state": by_state,
        "titles": titles,
        "visibilities": VISIBILITIES,
        "surveying": running,
        "listed": sum(len(v) for k, v in by_state.items() if k in ("matched", "missing")),
        "flash": request.session.pop("garmin_flash", []),
    }


@router.get("/garmin", response_class=HTMLResponse)
async def garmin_page(request: Request, db: DB, uid: int = oidc.RequireUser):
    me = await oidc.current_user(request, db)
    link = await db.get(GarminLink, uid)
    if link is None:
        return RedirectResponse("/settings#garmin", status_code=303)
    return render(request, "garmin.html", await _ctx(request, db, uid, link), me)


BANNER_TRIES = 15  # every 2 s: half a minute for Garmin to answer


@router.get("/garmin/banner", response_class=HTMLResponse)
async def banner_part(
    request: Request, db: DB, was: str = "", tries: int = 0, uid: int = oidc.RequireUser
):
    """The banner alone, polled from a page drawn while Garmin was being asked: the
    answer is in once the look's stamp differs from the one the page saw."""
    link = await db.get(GarminLink, uid)
    if link is None:
        return HTMLResponse("")
    done = garmin.stamp(link.checked_at) != was or tries + 1 >= BANNER_TRIES
    ctx = {"waiting": await garmin.waiting(db, uid), "was": None if done else was,
           "tries": tries + 1}  # fmt: skip
    return render(request, "_garmin_banner.html", ctx, await db.get(User, uid))


@router.get("/garmin/history", response_class=HTMLResponse)
async def history_part(request: Request, db: DB, uid: int = oidc.RequireUser):
    """The history card alone: polled while a comparison runs."""
    link = await db.get(GarminLink, uid)
    if link is None:
        raise HTTPException(404)
    return render(request, "_garmin_history.html", await _ctx(request, db, uid, link),
                  await db.get(User, uid))  # fmt: skip


async def _row(db, uid: int, row_id: int, *states: str) -> GarminActivity:
    row = await db.get(GarminActivity, row_id)
    if row is None or row.user_id != uid or row.state not in states:
        raise HTTPException(404)
    return row


@router.post("/garmin/{row_id:int}/save")
async def save(
    request: Request, db: DB, row_id: int, csrf: Annotated[str, Form()],
    title: Annotated[str, Form()] = "", notes: Annotated[str, Form()] = "",
    visibility: Annotated[str, Form()] = "followers",
    shares: Annotated[str, Form()] = "both",
    effort: Annotated[str, Form()] = "",
    gear: Annotated[list[int] | None, Form()] = None,
    gear_shown: Annotated[str, Form()] = "",
    photos: Annotated[list[UploadFile] | None, File()] = None,
    uid: int = oidc.RequireUser,
):  # fmt: skip
    """Keep a new Garmin activity with what they wrote; the file is fetched and
    processed in the background, and it's published like an upload."""
    oidc.check_csrf(request, csrf)
    row = await _row(db, uid, row_id, "new", "failed")
    held = []
    for n, f in enumerate((photos or [])[:MAX_PHOTOS]):
        if not f.filename:
            continue
        data = await f.read(MAX_PHOTO_BYTES + 1)
        if not data or len(data) > MAX_PHOTO_BYTES:
            continue
        key = f"{uid}/pending-photos/garmin-{row.id}-{n}"
        await asyncio.to_thread(storage.put, key, data)
        held.append({"key": key, "alt": None})
    meta = {"visibility": visibility if visibility in VISIBILITIES else "followers"}
    if shares in SHARES and shares != "both":
        meta["shares"] = shares
    if title.strip():
        meta["title"] = title.strip()[:120]
    if notes.strip():
        meta["notes"] = notes.strip()[:5000]
    if held:
        meta["photos"] = held
    if effort.isdigit() and 1 <= int(effort) <= 10:
        meta["effort"] = int(effort)
    if gear_shown:  # the picker was there: what's ticked is the gear (maybe none)
        from fedisport.domain.gear import active_gear_for

        mine = {g.id for g in await active_gear_for(db, uid, garmin.sport_of(row.kind))}
        meta["gear_ids"] = [g for g in (gear or []) if g in mine]
    row.meta, row.state, row.error = meta, "saving", None
    await db.commit()
    from fedisport import jobs

    await jobs.enqueue_garmin_fetch(row.id)
    request.session["garmin_flash"] = ["Saved: it'll be in your log in a moment"]
    return RedirectResponse("/garmin", status_code=303)


@router.post("/garmin/{row_id:int}/skip")
async def skip(request: Request, db: DB, row_id: int, csrf: Annotated[str, Form()],
               uid: int = oidc.RequireUser):  # fmt: skip
    oidc.check_csrf(request, csrf)
    row = await _row(db, uid, row_id, "new", "missing", "failed")
    anchor = "history" if row.state == "missing" else "new"
    row.state = "skipped"
    await db.commit()
    return RedirectResponse(f"/garmin#{anchor}", status_code=303)


@router.post("/garmin/history")
async def history(
    request: Request, db: DB, csrf: Annotated[str, Form()], action: Annotated[str, Form()],
    visibility: Annotated[str, Form()] = "followers", uid: int = oidc.RequireUser,
):  # fmt: skip
    """The activities Garmin has and the log doesn't: import them all as history (not
    posted to followers, like a Strava import), or ignore them all."""
    oidc.check_csrf(request, csrf)
    rows = (
        await db.scalars(
            select(GarminActivity).where(
                GarminActivity.user_id == uid, GarminActivity.state == "missing"
            )
        )
    ).all()
    if action == "ignore":
        for r in rows:
            r.state = "skipped"
        await db.commit()
        return RedirectResponse("/garmin#history", status_code=303)
    if action != "import":
        raise HTTPException(400)
    vis = visibility if visibility in VISIBILITIES else "followers"
    for r in rows:
        r.meta = {"source": "garmin", "visibility": vis}
        if r.name:
            r.meta["title"] = r.name
        r.state, r.error = "saving", None
    await db.commit()
    from fedisport import jobs

    for r in rows:
        await jobs.enqueue_garmin_fetch(r.id)
    request.session["garmin_flash"] = [f"Importing {len(rows)} activities from Garmin"]
    return RedirectResponse("/garmin#history", status_code=303)
