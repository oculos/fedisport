"""The home-screen app (manifest, service worker) and notifications on devices
(domain/webpush.py)."""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from fedisport.auth import oidc
from fedisport.domain import admin, branding, webpush
from fedisport.web.common import DB, HERE

router = APIRouter()

# the page colour (app.css --paper): the splash screen and the bar around the app
BACKGROUND = "#f6f4ef"


@router.get("/manifest.webmanifest", include_in_schema=False)
async def manifest(db: DB):
    site = await admin.site(db)
    name = branding.site_name()
    v = branding.logo_version()
    icon = "/brand/{}?v=" + str(v)
    body = {
        "id": "/",
        "name": name,
        "short_name": name if len(name) <= 12 else name[:12].rstrip(),
        "description": site.description or "Your sport activities, on the fediverse",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": BACKGROUND,
        "theme_color": BACKGROUND,
        "icons": [
            {"src": icon.format("icon-192.png"), "sizes": "192x192", "type": "image/png"},
            {"src": icon.format("icon-512.png"), "sizes": "512x512", "type": "image/png"},
            {
                "src": icon.format("icon-maskable.png"),
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    }
    return JSONResponse(
        body,
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@router.get("/sw.js", include_in_schema=False)
async def service_worker():
    """At the root, so it may handle the whole site's notifications. Always checked
    again: a fixed worker would otherwise stay on phones for a day."""
    return FileResponse(
        HERE / "static/js/sw.js",
        media_type="text/javascript",
        headers={"Cache-Control": "no-cache"},
    )


def _refused(exc: webpush.PushError) -> Response:
    return Response(str(exc), status_code=422, media_type="text/plain")


@router.post("/push/subscribe")
async def subscribe(
    request: Request, db: DB, csrf: Annotated[str, Form()], endpoint: Annotated[str, Form()],
    p256dh: Annotated[str, Form()], auth: Annotated[str, Form()],
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await oidc.current_user(request, db)
    if me is None:
        raise HTTPException(401)
    try:
        await webpush.subscribe(db, me, endpoint, p256dh, auth)
    except webpush.PushError as exc:
        return _refused(exc)
    await db.commit()
    return Response(status_code=204)


@router.post("/push/unsubscribe")
async def unsubscribe(
    request: Request, db: DB, csrf: Annotated[str, Form()], endpoint: Annotated[str, Form()]
):
    oidc.check_csrf(request, csrf)
    me = await oidc.current_user(request, db)
    if me is None:
        raise HTTPException(401)
    await webpush.unsubscribe(db, me, endpoint)
    await db.commit()
    return Response(status_code=204)


@router.post("/push/test")
async def test(
    request: Request, db: DB, csrf: Annotated[str, Form()], endpoint: Annotated[str, Form()]
):
    oidc.check_csrf(request, csrf)
    me = await oidc.current_user(request, db)
    if me is None:
        raise HTTPException(401)
    try:
        ok = await webpush.push_test(db, me, endpoint)
    except webpush.PushError as exc:
        return _refused(exc)
    await db.commit()
    if not ok:
        return _refused(webpush.PushError("The push service didn't take it. Try turning "
                                          "notifications off and on again."))  # fmt: skip
    return Response(status_code=204)
