"""Admin → Domain blocks, and the public list other servers can follow."""

import asyncio
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select

from fedisport.auth import oidc
from fedisport.db.models import BlockSuggestion, DomainBlock
from fedisport.domain import admin, blocks
from fedisport.web.admin import _admin, _admin_render
from fedisport.web.common import DB

router = APIRouter()
MAX_CSV = 4 * 1024 * 1024
BACK = "/admin/blocks"


def _back(request: Request, msg: str | None = None, anchor: str = ""):
    if msg:
        request.session["flash"] = [msg]
    return RedirectResponse(BACK + anchor, status_code=303)


def _removed(n: int) -> str:
    return f", and {n} account{'s' if n != 1 else ''} from there forgotten" if n else ""


async def _page(request, db, me, status=200, **extra):
    edit = None
    if (eid := request.query_params.get("edit", "")).isdigit():
        edit = await db.get(DomainBlock, int(eid))
    ctx = {
        "blocks": await blocks.all_blocks(db),
        "suggestions": await blocks.suggestions(db),
        "sources": await blocks.sources(db),
        "site": await admin.site(db),
        "severities": blocks.SEVERITY_NAMES,
        "edit": edit,
        "form": {"domain": request.query_params.get("domain", "")[:253]}
        if request.query_params.get("domain")
        else {},
        **extra,
    }
    return _admin_render(request, "blocks", ctx, me, status)


@router.get("/admin/blocks", response_class=HTMLResponse)
async def blocks_page(request: Request, db: DB):
    me = await _admin(request, db)
    return await _page(request, db, me)


@router.post("/admin/blocks", response_class=HTMLResponse)
async def save_block(
    request: Request, db: DB, csrf: Annotated[str, Form()],
    domain: Annotated[str, Form()] = "", severity: Annotated[str, Form()] = "suspend",
    reject_media: Annotated[bool, Form()] = False, obfuscate: Annotated[bool, Form()] = False,
    public_comment: Annotated[str, Form()] = "", private_comment: Annotated[str, Form()] = "",
    confirm: Annotated[bool, Form()] = False,
):  # fmt: skip
    """Block a server, or change a block. A suspension that would forget accounts people
    here follow or are followed by is shown first, and done once confirmed."""
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    form = {"domain": domain, "severity": severity, "reject_media": reject_media,
            "obfuscate": obfuscate, "public_comment": public_comment,
            "private_comment": private_comment}  # fmt: skip
    try:
        name = blocks.normalize(domain)
        if severity == "suspend" and not confirm:
            hit = await blocks.impact(db, name)
            if hit.followers or hit.following:
                return await _page(request, db, me, confirm=hit, form={**form, "domain": name})
        _, removed = await blocks.save(
            db, me, name, severity, reject_media=reject_media, obfuscate=obfuscate,
            public_comment=public_comment, private_comment=private_comment,
        )  # fmt: skip
    except blocks.BlockError as exc:
        return await _page(request, db, me, 400, error=str(exc), form=form)
    await db.commit()
    verb = blocks.SEVERITY_NAMES[severity].lower()
    return _back(request, f"{name}: {verb}{_removed(removed)}")


@router.post("/admin/blocks/{block_id:int}/remove")
async def remove_block(request: Request, db: DB, block_id: int, csrf: Annotated[str, Form()]):
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    try:
        name = await blocks.remove(db, me, block_id)
    except blocks.BlockError as exc:
        return _back(request, str(exc))
    await db.commit()
    return _back(request, f"{name} isn't blocked any more. Accounts forgotten when it was "
                          "suspended don't come back by themselves.")  # fmt: skip


@router.post("/admin/blocks/import")
async def import_csv(
    request: Request, db: DB, csrf: Annotated[str, Form()],
    file: Annotated[UploadFile | None, File()] = None,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    data = await file.read(MAX_CSV + 1) if file and file.filename else b""
    if not data or len(data) > MAX_CSV:
        return _back(request, "Choose a CSV file (at most 4 MB)", "#import")
    entries = await asyncio.to_thread(blocks.parse_csv, data.decode("utf-8", errors="replace"))
    if not entries:
        return _back(request, "No servers found in that file", "#import")
    changed, removed = await blocks.import_entries(db, me, entries)
    await db.commit()
    return _back(request, f"{len(entries)} in the file: {changed} added or made stricter"
                          f"{_removed(removed)}")  # fmt: skip


@router.get("/admin/blocks/export.csv")
async def export_csv(request: Request, db: DB):
    await _admin(request, db)
    rows = [b for b, _ in await blocks.all_blocks(db)]
    return Response(blocks.to_csv(rows), media_type="text/csv", headers={
        "Content-Disposition": 'attachment; filename="domain_blocks.csv"'})  # fmt: skip


@router.post("/admin/blocks/publish")
async def publish(request: Request, db: DB, csrf: Annotated[str, Form()],
                  mode: Annotated[str, Form()] = "off"):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    if mode not in blocks.PUBLISH_MODES:
        raise HTTPException(400)
    site = await admin.site(db)
    site.publish_blocks = mode
    await admin.audit(db, me, "site_settings", fields=["published blocks"])
    await db.commit()
    return _back(request, "Saved", "#publish")


# --- subscriptions -----------------------------------------------------------------------


@router.post("/admin/blocks/sources")
async def add_source(request: Request, db: DB, csrf: Annotated[str, Form()],
                     url: Annotated[str, Form()] = "",
                     mode: Annotated[str, Form()] = "review"):  # fmt: skip
    """Follow another server's list; it's read now, then every night."""
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    try:
        s = await blocks.add_source(db, me, url, mode)
    except blocks.BlockError as exc:
        return _back(request, str(exc), "#sources")
    got = await blocks.sync_source(db, s)
    await db.commit()
    return _back(request, _synced(s.name, got), "#sources")


def _synced(name: str, got: dict) -> str:
    if "error" in got:
        return f"{name}: {got['error']}. It's tried again every night."
    parts = [f"{got['listed']} listed"]
    if got["suggested"]:
        parts.append(f"{got['suggested']} new for you to review")
    if got["applied"]:
        parts.append(f"{got['applied']} applied" + _removed(got["removed"]))
    if len(parts) == 1:
        parts.append("nothing new")
    return f"{name}: " + ", ".join(parts)


@router.post("/admin/blocks/sources/{source_id:int}/{action}")
async def source_action(request: Request, db: DB, source_id: int, action: str,
                        csrf: Annotated[str, Form()]):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    from fedisport.db.models import BlockSource

    s = await db.get(BlockSource, source_id)
    if s is None:
        raise HTTPException(404)
    if action == "remove":
        name = s.name
        await blocks.remove_source(db, me, source_id)
        await db.commit()
        return _back(request, f"No longer following {name}. The blocks it brought stay.",
                     "#sources")  # fmt: skip
    if action == "sync":
        got = await blocks.sync_source(db, s)
        await db.commit()
        return _back(request, _synced(s.name, got), "#sources")
    if action in blocks.SOURCE_MODES:
        s.mode = action
        msg = None
        if action == "auto":  # trusted now: what it has waiting goes in as well
            q = select(BlockSuggestion.id).where(
                BlockSuggestion.source_id == s.id, BlockSuggestion.state == "pending"
            )
            waiting = (await db.scalars(q)).all()
            removed = 0
            for sid in waiting:
                removed += (await blocks.apply_suggestion(db, me, sid))[1]
            if waiting:
                msg = (f"{s.name}: applied at once from now on; {len(waiting)} waiting "
                       f"blocked{_removed(removed)}")  # fmt: skip
        await db.commit()
        return _back(request, msg, "#sources")
    raise HTTPException(404)


@router.post("/admin/blocks/suggestions/selected")
async def suggestions_selected(request: Request, db: DB, csrf: Annotated[str, Form()],
                               action: Annotated[str, Form()] = "",
                               ids: Annotated[list[int] | None, Form()] = None):  # fmt: skip
    """The ticked suggestions, blocked or dismissed together."""
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    if action not in ("apply", "dismiss"):
        raise HTTPException(400)
    if not ids:
        return _back(request, "Tick the servers first", "#review")
    done = removed = 0
    for sid in ids[:5000]:
        try:
            if action == "apply":
                removed += (await blocks.apply_suggestion(db, me, sid))[1]
            else:
                await blocks.dismiss_suggestion(db, sid)
            done += 1
        except blocks.BlockError:
            continue  # handled meanwhile
    await db.commit()
    verb = "blocked" if action == "apply" else "dismissed"
    return _back(request, f"{done} {verb}{_removed(removed)}", "#review")


@router.post("/admin/blocks/suggestions/{sid:int}/{action}")
async def suggestion_action(request: Request, db: DB, sid: int, action: str,
                            csrf: Annotated[str, Form()]):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    try:
        if action == "apply":
            name, removed = await blocks.apply_suggestion(db, me, sid)
            msg = f"{name} blocked{_removed(removed)}"
        elif action == "dismiss":
            await blocks.dismiss_suggestion(db, sid)
            msg = None
        else:
            raise HTTPException(404)
    except blocks.BlockError as exc:
        return _back(request, str(exc), "#review")
    await db.commit()
    return _back(request, msg, "#review")


@router.post("/admin/blocks/suggestions/all")
async def suggestions_all(request: Request, db: DB, csrf: Annotated[str, Form()],
                          action: Annotated[str, Form()] = ""):  # fmt: skip
    oidc.check_csrf(request, csrf)
    me = await _admin(request, db)
    ids = (await db.scalars(select(BlockSuggestion.id)
                            .where(BlockSuggestion.state == "pending"))).all()  # fmt: skip
    removed = 0
    for sid in ids:
        if action == "apply":
            removed += (await blocks.apply_suggestion(db, me, sid))[1]
        elif action == "dismiss":
            await blocks.dismiss_suggestion(db, sid)
        else:
            raise HTTPException(400)
    await db.commit()
    done = "blocked" if action == "apply" else "dismissed"
    return _back(request, f"{len(ids)} {done}{_removed(removed)}", "#review")


# --- for other servers ---------------------------------------------------------------------


@router.get("/api/v1/instance/domain_blocks")
async def public_blocks(db: DB):
    """Mastodon's endpoint, so Mastodon tools and other servers can follow this list."""
    site = await admin.site(db)
    if site.publish_blocks not in ("domains", "reasons"):
        raise HTTPException(404)
    rows = [b for b, _ in await blocks.all_blocks(db)]
    return JSONResponse(blocks.public_list(rows, site.publish_blocks),
                        headers={"Cache-Control": "public, max-age=3600",
                                 "Access-Control-Allow-Origin": "*"})  # fmt: skip
