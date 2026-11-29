"""Import a Strava archive or a Fedisport export: upload, then watch it fill your log."""

import secrets
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from fedisport.auth import oidc
from fedisport.config import get_settings
from fedisport.db.models import Import, User
from fedisport.domain.strava_import import ArchiveError, cancel_import, progress
from fedisport.web.common import DB, render

router = APIRouter()
CHUNK = 1024 * 1024


async def _imports(db, uid: int) -> list[dict]:
    rows = (
        await db.scalars(
            select(Import).where(Import.user_id == uid).order_by(Import.id.desc()).limit(5)
        )
    ).all()
    return [{"imp": i, "p": await progress(db, i)} for i in rows]


def _busy(items: list[dict]) -> bool:
    return any(it["p"]["phase"] in ("waiting", "unpacking", "processing") for it in items)


@router.get("/import", response_class=HTMLResponse)
async def import_page(request: Request, db: DB, uid: int = oidc.RequireUser):
    items = await _imports(db, uid)
    return render(
        request,
        "import.html",
        {"items": items, "busy": _busy(items), "error": None},
        await db.get(User, uid),
    )


@router.get("/import/status", response_class=HTMLResponse)
async def import_status(request: Request, db: DB, uid: int = oidc.RequireUser):
    items = await _imports(db, uid)
    return render(request, "_imports.html", {"items": items, "busy": _busy(items)})


@router.post("/import", response_class=HTMLResponse)
async def start_import(
    request: Request,
    db: DB,
    csrf: Annotated[str, Form()],
    archive: Annotated[UploadFile, File()],
    visibility: Annotated[str, Form()] = "followers",
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    if visibility not in ("public", "followers", "private"):
        raise HTTPException(400)
    settings = get_settings()
    folder = Path(settings.upload_dir) / "imports"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uid}-{secrets.token_hex(8)}.zip"
    size, error = 0, None
    with path.open("wb") as out:  # streamed: archives can be gigabytes
        while chunk := await archive.read(CHUNK):
            if size == 0 and not chunk.startswith(b"PK"):
                error = "That isn't a zip file. Upload the archive or export unchanged."
                break
            size += len(chunk)
            if size > settings.max_import_bytes:
                error = "That archive is larger than this server accepts"
                break
            out.write(chunk)
    if error or size == 0:
        path.unlink(missing_ok=True)
        items = await _imports(db, uid)
        ctx = {"items": items, "busy": _busy(items), "error": error or "That file is empty"}
        return render(request, "import.html", ctx, await db.get(User, uid), 400)

    imp = Import(
        user_id=uid,
        filename=(archive.filename or "archive.zip")[:200],
        archive_path=str(path),
        visibility=visibility,
    )
    db.add(imp)
    await db.commit()
    from fedisport.jobs import import_archive

    await import_archive.defer_async(import_id=imp.id)
    return RedirectResponse("/import", status_code=303)


@router.post("/import/{import_id}/cancel")
async def cancel(
    request: Request,
    db: DB,
    import_id: int,
    csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):
    oidc.check_csrf(request, csrf)
    imp = await db.get(Import, import_id)
    if imp is None or imp.user_id != uid:
        raise HTTPException(404)
    try:
        await cancel_import(db, imp)
    except ArchiveError as exc:
        raise HTTPException(409, str(exc)) from exc
    await db.commit()
    return RedirectResponse("/import", status_code=303)


async def running_import(db, uid: int) -> dict | None:
    """For the feed banner: the newest import that's still working, if any."""
    imp = await db.scalar(
        select(Import)
        .where(
            Import.user_id == uid,
            Import.status.in_(("pending", "running", "done")),
            Import.finished_at.is_(None),
        )
        .order_by(Import.id.desc())
    )
    return {"imp": imp, "p": await progress(db, imp)} if imp else None
