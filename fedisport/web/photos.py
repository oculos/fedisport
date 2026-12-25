"""Photos on activities: upload, caption, delete, and serving with visibility checks."""

from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response

from fedisport import storage
from fedisport.auth import oidc
from fedisport.db.models import Activity, ActivityPhoto, User
from fedisport.domain import social
from fedisport.domain.photos import MAX_INPUT_BYTES, PhotoError, add_photo, delete_photo
from fedisport.web.common import DB

router = APIRouter()


async def _owned_activity(db, activity_id: int, uid: int) -> Activity:
    a = await db.get(Activity, activity_id)
    if a is None or a.user_id != uid:
        raise HTTPException(404)
    return a


@router.post("/activities/{activity_id}/photos")
async def upload_photos(
    request: Request,
    db: DB,
    activity_id: int,
    csrf: Annotated[str, Form()],
    photos: Annotated[list[UploadFile], File()],
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    a = await _owned_activity(db, activity_id, uid)
    notes = []
    for f in photos[:10]:
        data = await f.read(MAX_INPUT_BYTES + 1)
        try:
            await add_photo(db, a, data)
        except PhotoError as exc:
            notes.append(f"{f.filename}: {exc}")
    await db.commit()
    await _changed(activity_id)
    if notes:
        request.session["flash"] = notes
    return RedirectResponse(f"/activities/{activity_id}/edit#photos", status_code=303)


async def _changed(activity_id: int) -> None:
    """The Note lists the photos: servers that have it get the new version (and the copy
    kept for fetches goes)."""
    from fedisport import jobs

    await jobs.enqueue_sync(activity_id)


@router.post("/photos/{photo_id}/delete")
async def remove_photo(
    request: Request,
    db: DB,
    photo_id: int,
    csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    photo = await db.get(ActivityPhoto, photo_id)
    if photo is None or photo.user_id != uid:
        raise HTTPException(404)
    activity_id = photo.activity_id
    await delete_photo(db, photo)
    await db.commit()
    await _changed(activity_id)
    return RedirectResponse(f"/activities/{activity_id}/edit#photos", status_code=303)


@router.post("/photos/{photo_id}/alt")
async def set_alt(
    request: Request,
    db: DB,
    photo_id: int,
    csrf: Annotated[str, Form()],
    alt: Annotated[str, Form()] = "",
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    photo = await db.get(ActivityPhoto, photo_id)
    if photo is None or photo.user_id != uid:
        raise HTTPException(404)
    photo.alt = alt.strip()[:500] or None
    await db.commit()
    await _changed(photo.activity_id)
    return RedirectResponse(f"/activities/{photo.activity_id}/edit#photos", status_code=303)


@router.get("/photos/{photo_id}/{size}.webp")
async def serve_photo(request: Request, db: DB, photo_id: int, size: str):
    """Same rule as the activity page (domain/social)."""
    if size not in ("display", "thumb"):
        raise HTTPException(404)
    photo = await db.get(ActivityPhoto, photo_id)
    if photo is None:
        raise HTTPException(404)
    activity = await db.get(Activity, photo.activity_id)
    owner = await db.get(User, activity.user_id)
    viewer = await oidc.current_user(request, db)
    if not social.can_see(
        activity, owner, await social.access(db, viewer, owner)
    ) or not social.shows_photos(activity, owner, viewer.id if viewer else None):
        raise HTTPException(404)
    etag = f'"{photo.sha256[:20]}-{size}"'
    public = social.cacheable_publicly(activity, owner)
    cache = "public, max-age=86400" if public else "private, max-age=3600"
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": cache})
    data = storage.get(photo.display_key if size == "display" else photo.thumb_key)
    return Response(data, media_type="image/webp", headers={"ETag": etag, "Cache-Control": cache})
