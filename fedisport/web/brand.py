"""The favicon and logo files (domain/branding.py), and the admin's logo upload."""

import asyncio
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse

from fedisport.auth import oidc
from fedisport.domain import admin, branding
from fedisport.web.admin import _admin
from fedisport.web.common import DB

router = APIRouter()

SERVED = {
    "mark.png": "image/png",
    "favicon.ico": "image/x-icon",
    "favicon.svg": "image/svg+xml",
    "apple-touch-icon.png": "image/png",
    "logo.svg": "image/svg+xml",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
    "icon-maskable.png": "image/png",
}
# an SVG opened on its own runs no script and loads nothing (it only holds our text)
SVG_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox"


def _file(name: str) -> FileResponse:
    path = branding.folder() / name
    if name not in SERVED:
        raise HTTPException(404)
    if not path.exists():
        branding.ensure()
    headers = {"Cache-Control": "public, max-age=86400"}  # URLs carry ?v= when it changes
    if name.endswith(".svg"):
        headers["Content-Security-Policy"] = SVG_CSP
    return FileResponse(path, media_type=SERVED[name], headers=headers)


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return _file("favicon.ico")


@router.get("/apple-touch-icon.png", include_in_schema=False)
async def touch_icon():
    return _file("apple-touch-icon.png")


@router.get("/brand/{name}", include_in_schema=False)
async def brand_file(name: str):
    return _file(name)


@router.post("/admin/site/logo")
async def upload_logo(
    request: Request, db: DB, csrf: Annotated[str, Form()],
    logo: Annotated[UploadFile | None, File()] = None,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    data = await logo.read(branding.MAX_UPLOAD + 1) if logo and logo.filename else b""
    site = await admin.site(db)
    try:
        img = await asyncio.to_thread(branding.check_upload, data)
        await asyncio.to_thread(branding.save_upload, img, site.name)
    except branding.BrandError as exc:
        request.session["flash"] = [str(exc)]
        return RedirectResponse("/admin/site#logo", status_code=303)
    site.logo_version = (site.logo_version or 0) + 1
    await admin.audit(db, me, "site_settings", fields=["logo"])
    await db.commit()
    branding.invalidate()
    request.session["flash"] = ["Logo saved. Browsers show it at once; Keycloak's pages "
                                "within the hour."]  # fmt: skip
    return RedirectResponse("/admin/site#logo", status_code=303)


@router.post("/admin/site/logo/remove")
async def remove_logo(request: Request, db: DB, csrf: Annotated[str, Form()]):
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    site = await admin.site(db)
    await asyncio.to_thread(branding.remove_upload, site.name)
    site.logo_version = 0
    await admin.audit(db, me, "site_settings", fields=["logo removed"])
    await db.commit()
    branding.invalidate()
    request.session["flash"] = ["Back to Fedisport's own mark"]
    return RedirectResponse("/admin/site#logo", status_code=303)
