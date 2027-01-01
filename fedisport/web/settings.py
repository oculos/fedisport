"""Settings (profile, privacy, appearance) and the theme switch."""

from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import delete, func, select

from fedisport.auth import oidc
from fedisport.config import get_settings
from fedisport.db.models import Activity, User
from fedisport.db.models import PrivacyZone as ZoneRow
from fedisport.domain import avatars, blocking, privacy, social, webpush
from fedisport.domain.account import describe, latest_export
from fedisport.domain.localtime import all_timezones, valid_timezone
from fedisport.domain.photos import MAX_INPUT_BYTES, PhotoError
from fedisport.web.common import DB, THEME_COOKIE, THEMES, render, safe_back
from fedisport.web.connectors import connector_settings, settings_csp
from fedisport.web.garmin import garmin_settings

router = APIRouter()

RECOMPUTE_INLINE_LIMIT = 200  # above this, re-trimming routes goes to the worker

PROFILE_MODES = {
    "approval": ("Approve followers", "You decide who follows you. Others see only your name "
                 "and the activities you make public."),
    "open": ("Open", "Anyone can follow you, here or elsewhere on the fediverse, and see the "
             "activities you share with followers."),
    "private": ("Private", "Only you. Your profile doesn't exist for anyone else."),
}  # fmt: skip


async def _apply_privacy(db, user_id: int) -> None:
    n = await db.scalar(
        select(func.count(Activity.id)).where(
            Activity.user_id == user_id, Activity.route.is_not(None)
        )
    )
    if (n or 0) <= RECOMPUTE_INLINE_LIMIT:
        await privacy.recompute_public_routes(db, user_id)
        await db.commit()
    else:
        await db.commit()
        from fedisport.jobs import enqueue_recompute

        await enqueue_recompute(user_id)


# --- theme ---------------------------------------------------------------------------


@router.post("/prefs/theme")
async def set_theme(
    request: Request, db: DB, csrf: Annotated[str, Form()], theme: Annotated[str, Form()]
):
    oidc.check_csrf(request, csrf)
    if theme not in THEMES:
        raise HTTPException(400)
    user = await oidc.current_user(request, db)
    if user:
        user.theme = theme
        await db.commit()
    resp: Response
    if request.headers.get("x-fedisport-js"):
        resp = Response(status_code=204)  # theme.js already switched the page
    else:
        resp = RedirectResponse(safe_back(request), status_code=303)
    if user is None:  # visitors keep their choice in a cookie
        resp.set_cookie(THEME_COOKIE, theme, max_age=365 * 24 * 3600, samesite="lax")
    return resp


# --- settings page -------------------------------------------------------------------


def account_signing_in() -> str | None:
    """Keycloak's own page for every sign-in method (recovery codes and security keys
    too), when that's the provider: its issuer is the realm's URL."""
    from fedisport.config import get_settings

    st = get_settings()
    if st.idp_admin != "keycloak" or not st.oidc_issuer:
        return None
    return f"{st.oidc_issuer.rstrip('/')}/account/account-security/signing-in"


async def sign_in_methods(user: User):
    """(how they sign in, or None when the provider can't tell us)."""
    from fedisport.auth.idp_admin import get_idp_admin

    idp = get_idp_admin()
    if not idp.supports_invites:
        return None
    try:
        return await idp.credentials(user.oidc_subject)
    except Exception:  # Keycloak down: Settings still opens
        return None


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, db: DB, uid: int = oidc.RequireUser):
    user = await oidc.current_user(request, db)  # with the nav counts
    zones = (
        await db.execute(
            select(ZoneRow.id, ZoneRow.label, ZoneRow.radius_m, ZoneRow.hidden)
            .where(ZoneRow.user_id == uid)
            .order_by(ZoneRow.hidden.desc(), ZoneRow.id)
        )
    ).all()
    offered = await connector_settings(request, db, uid)
    push_key = await webpush.public_key(db)  # made on first use
    await db.commit()
    response = render(
        request,
        "settings.html",
        {
            "zones": zones,
            "suggestions": [
                (s, await privacy.suggestion_sketch(db, uid, s))
                for s in (await privacy.suggest_zones(db, uid))[:20]
            ],
            "modes": PROFILE_MODES,
            "timezones": all_timezones(),
            "trim_choices": privacy.TRIM_CHOICES,
            "radius_choices": privacy.RADIUS_CHOICES,
            "saved": request.query_params.get("saved"),
            "methods": await sign_in_methods(user),
            **await garmin_settings(db, uid),
            **offered,
            "garmin_flash": request.session.pop("garmin_flash", []),
            "move_flash": request.session.pop("move_flash", []),
            "aliases": list(user.also_known_as or []),
            "domain": get_settings().domain,
            "account_signing_in": account_signing_in(),
            "flash": request.session.pop("flash", []),
            "blocked": await blocking.listing(db, user),
            "export": (export := await latest_export(db, uid)),
            "export_contents": describe(export.contents) if export else [],
            "data_flash": request.session.pop("data_flash", []),
            "push_key": push_key,
            "push_devices": await webpush.devices(db, uid),
            "push_categories": webpush.shown_categories(user),
            "push_flash": request.session.pop("push_flash", []),
        },
        user,
    )
    if csp := settings_csp(offered["connectors"]):
        response.headers["Content-Security-Policy"] = csp
    return response


async def _profile_changed(uid: int) -> None:
    from fedisport import jobs  # not at import: it opens the queue from settings

    await jobs.enqueue_profile_update(uid)


@router.post("/settings/profile")
async def save_profile(
    request: Request,
    db: DB,
    csrf: Annotated[str, Form()],
    display_name: Annotated[str, Form()],
    profile_mode: Annotated[str, Form()],
    timezone: Annotated[str, Form()],
    summary: Annotated[str, Form()] = "",
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    if profile_mode not in PROFILE_MODES or not valid_timezone(timezone):
        raise HTTPException(400)
    user = await db.get(User, uid)
    before = (user.display_name, user.summary, user.profile_mode)
    user.display_name = display_name.strip()[:80] or user.username
    user.summary = summary.strip()[:500] or None
    if profile_mode == "open" and user.profile_mode != "open":
        await social.accept_all_pending(db, user)  # whoever was waiting is in
    user.profile_mode = profile_mode
    user.timezone = timezone
    await db.commit()
    if (user.display_name, user.summary, user.profile_mode) != before:
        await _profile_changed(uid)  # other servers show the new one
    return RedirectResponse("/settings?saved=profile#profile", status_code=303)


@router.post("/settings/avatar")
async def upload_avatar(
    request: Request,
    db: DB,
    csrf: Annotated[str, Form()],
    picture: Annotated[UploadFile, File()],
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    user = await db.get(User, uid)
    try:
        await avatars.set_avatar(db, user, await picture.read(MAX_INPUT_BYTES + 1))
    except PhotoError as exc:
        request.session["flash"] = [str(exc)]
        return RedirectResponse("/settings#profile", status_code=303)
    await db.commit()
    await _profile_changed(uid)
    return RedirectResponse("/settings?saved=profile#profile", status_code=303)


@router.post("/settings/avatar/delete")
async def delete_avatar(
    request: Request, db: DB, csrf: Annotated[str, Form()], uid: int = oidc.RequireUser
):
    oidc.check_csrf(request, csrf)
    await avatars.remove_avatar(db, await db.get(User, uid))
    await db.commit()
    await _profile_changed(uid)
    return RedirectResponse("/settings?saved=profile#profile", status_code=303)


@router.post("/settings/privacy")
async def save_privacy(
    request: Request,
    db: DB,
    csrf: Annotated[str, Form()],
    privacy_trim_m: Annotated[int, Form()],
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    if privacy_trim_m not in privacy.TRIM_CHOICES:
        raise HTTPException(400)
    user = await db.get(User, uid)
    user.privacy_trim_m = privacy_trim_m
    await _apply_privacy(db, uid)
    return RedirectResponse("/settings?saved=privacy#privacy", status_code=303)


@router.post("/settings/temperature")
async def save_temperature(
    request: Request, db: DB, csrf: Annotated[str, Form()],
    show: Annotated[str, Form()] = "", uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    user = await db.get(User, uid)
    user.show_temperature = show == "yes"
    await db.commit()
    return RedirectResponse("/settings?saved=temperature#temperature", status_code=303)


@router.post("/settings/map-sharing")
async def save_map_sharing(
    request: Request, db: DB, csrf: Annotated[str, Form()],
    audience: Annotated[str, Form()] = "everyone", uid: int = oidc.RequireUser,
):  # fmt: skip
    """Who sees the maps. When that changes what other servers get, what they already
    have is sent again (an Update, with or without the map)."""
    from fedisport.domain import social

    oidc.check_csrf(request, csrf)
    if audience not in social.MAP_AUDIENCES:
        raise HTTPException(400)
    user = await db.get(User, uid)
    federated_before = user.federate_map
    user.map_audience = audience
    await db.commit()
    if user.federate_map != federated_before:
        from fedisport import jobs
        from fedisport.federation import notes

        for aid in await notes.recently_sent(db, user):
            await jobs.enqueue_sync(aid)
    return RedirectResponse("/settings?saved=maps#map-sharing", status_code=303)


@router.post("/settings/zones")
async def add_zone(
    request: Request,
    db: DB,
    csrf: Annotated[str, Form()],
    radius_m: Annotated[int, Form()],
    label: Annotated[str, Form()] = "",
    lat: Annotated[float | None, Form()] = None,
    lon: Annotated[float | None, Form()] = None,
    activity_id: Annotated[int | None, Form()] = None,
    hidden: Annotated[str, Form()] = "1",
    period: Annotated[str, Form()] = "",
    uid: int = oidc.RequireUser,
):
    """Either a suggested point (lat/lon), or "hide where this activity started".
    hidden=0 is "Don't hide": the place is saved as visible (not suggested again),
    and can be switched to hidden later."""
    oidc.check_csrf(request, csrf)
    if activity_id is not None:
        row = (
            await db.execute(
                select(
                    func.ST_Y(func.ST_StartPoint(Activity.route)),
                    func.ST_X(func.ST_StartPoint(Activity.route)),
                ).where(
                    Activity.id == activity_id,
                    Activity.user_id == uid,
                    Activity.route.is_not(None),
                )
            )
        ).one_or_none()
        if row is None:
            raise HTTPException(404)
        lat, lon = row
    if lat is None or lon is None:
        raise HTTPException(400)
    try:
        keep_hidden = hidden != "0"
        if not label.strip() and period:
            label = f"{'Private area' if keep_hidden else 'Visible place'} ({period})"
        await privacy.add_zone(db, uid, lat, lon, radius_m, label, hidden=keep_hidden)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    await _apply_privacy(db, uid)
    if activity_id is not None:
        return RedirectResponse(f"/activities/{activity_id}", status_code=303)
    back = safe_back(request, "/settings")
    if back in ("/", "/you"):
        return RedirectResponse("/you", status_code=303)  # stay on the feed
    return RedirectResponse("/settings?saved=zones#places", status_code=303)


@router.post("/settings/zones/{zone_id:int}/delete")
async def delete_zone(
    request: Request,
    db: DB,
    zone_id: int,
    csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    await db.execute(delete(ZoneRow).where(ZoneRow.id == zone_id, ZoneRow.user_id == uid))
    await _apply_privacy(db, uid)
    return RedirectResponse("/settings?saved=zones#places", status_code=303)


@router.post("/settings/zones/{zone_id:int}")
async def edit_zone(
    request: Request,
    db: DB,
    zone_id: int,
    csrf: Annotated[str, Form()],
    label: Annotated[str | None, Form()] = None,
    hidden: Annotated[str | None, Form()] = None,
    uid: int = oidc.RequireUser,
):
    """Rename a place, or switch it between hidden and visible (routes are re-trimmed)."""
    oidc.check_csrf(request, csrf)
    zone = await db.get(ZoneRow, zone_id)
    if zone is None or zone.user_id != uid:
        raise HTTPException(404)
    if label is not None:
        zone.label = label.strip()[:40] or zone.label
    if hidden is not None and (hidden != "0") != zone.hidden:
        zone.hidden = hidden != "0"
        await db.flush()
        await _apply_privacy(db, uid)  # cutting starts or stops on every route
    await db.commit()
    return RedirectResponse("/settings?saved=zones#places", status_code=303)


@router.post("/settings/zones/leave-visible")
async def leave_all_visible(
    request: Request, db: DB, csrf: Annotated[str, Form()], uid: int = oidc.RequireUser
):
    """Triage in one click: every place currently suggested is saved as visible. Each
    can still be renamed or switched to hidden later."""
    oidc.check_csrf(request, csrf)
    for s in await privacy.suggest_zones(db, uid):
        label = f"Visible place ({s.period})" if s.period else "Visible place"
        await privacy.add_zone(db, uid, s.lat, s.lon, 400, label, hidden=False)
    await db.commit()  # visible places don't change any route: no re-trim needed
    return RedirectResponse("/settings?saved=zones#places", status_code=303)


@router.post("/settings/notifications")
async def save_notification_choices(
    request: Request, db: DB, csrf: Annotated[str, Form()],
    on: Annotated[list[str] | None, Form()] = None, uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    user = await db.get(User, uid)
    webpush.save_choices(user, on or [])
    await db.commit()
    request.session["push_flash"] = ["Saved"]
    return RedirectResponse("/settings#push", status_code=303)
