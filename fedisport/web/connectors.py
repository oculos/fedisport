"""Connectors: the signed endpoints a connector calls, linking from Settings, and
Admin → Connectors. The rules are in domain/connectors.py and docs/admin/connectors.md."""

import json
import logging
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select

from fedisport.auth import oidc
from fedisport.config import get_settings
from fedisport.db.models import Connector
from fedisport.domain import admin as admin_domain
from fedisport.domain import connectors
from fedisport.federation import lookup, signing
from fedisport.web.common import DB

log = logging.getLogger(__name__)
router = APIRouter()


def _error(exc: connectors.ConnectorError) -> JSONResponse:
    return JSONResponse({"error": str(exc)}, status_code=exc.status)


async def _signed(request: Request, db, source: str) -> tuple[Connector, dict]:
    """The connector this request is from, and its JSON body; HTTPException otherwise."""
    connector = await db.scalar(select(Connector).where(Connector.source == source))
    if connector is None or not connector.enabled:
        raise HTTPException(404)
    limit = get_settings().max_upload_bytes * 4 // 3 + 65536  # a base64 file and its summary
    if int(request.headers.get("content-length") or 0) > limit:
        raise HTTPException(413)
    body = await request.body()
    if len(body) > limit:
        raise HTTPException(413)
    headers = {k.lower(): v for k, v in request.headers.items()}
    path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    try:
        if signing.parse(headers.get("signature", "")).get("keyId") != connector.key_id:
            raise signing.SignatureError("not the connector's key")
        signing.check(request.method, path, headers, body, connector.public_key_pem,
                      lookup.our_host(), max_skew=connectors.SIGNATURE_SKEW)  # fmt: skip
    except signing.SignatureError as exc:
        log.info("connector %s: refused a request: %s", source, exc)
        raise HTTPException(401) from None
    try:
        doc = json.loads(body)
    except ValueError:
        raise HTTPException(400) from None
    return connector, doc


@router.post("/connectors/{source}/links/{token}")
async def link_report(request: Request, db: DB, source: str, token: str):
    """The connector: this link is now active, paused or ended."""
    connector, doc = await _signed(request, db, source)
    if not isinstance(doc, dict):
        raise HTTPException(400)
    try:
        link = await connectors.report_link(db, connector, token, str(doc.get("state")),
                                            doc.get("reason"))  # fmt: skip
    except connectors.ConnectorError as exc:
        await db.commit()  # a stale pending link is forgotten even so
        return _error(exc)
    await db.commit()
    return {"state": link.state}


@router.post("/connectors/{source}/activities")
async def deliver(request: Request, db: DB, source: str):
    """The connector: an activity for one of its links."""
    from fedisport import jobs

    connector, doc = await _signed(request, db, source)
    try:
        received = await connectors.receive(db, connector, connectors.parse_delivery(doc))
    except connectors.ConnectorError as exc:
        await db.rollback()
        return _error(exc)
    await db.commit()
    if received.source_file_id:
        await jobs.enqueue_upload(received.source_file_id)  # announced once it's made
    if received.activity_id:
        await jobs.enqueue_sync(received.activity_id)
        await jobs.enqueue_analyze()
    return {"status": received.status}


# --- Settings ------------------------------------------------------------------------


def _back(request: Request, msg: str, ok: bool = True):
    request.session["connector_flash"] = [(ok, msg)]
    return RedirectResponse("/settings#connectors", status_code=303)


async def _offered(db, source: str) -> Connector:
    c = await db.scalar(select(Connector).where(Connector.source == source, Connector.enabled))
    if c is None:
        raise HTTPException(404)
    return c


@router.post("/settings/connectors/{source}/connect")
async def connect(
    request: Request, db: DB, source: str, csrf: Annotated[str, Form()],
    visibility: Annotated[str, Form()] = "followers", shares: Annotated[str, Form()] = "both",
    uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    c = await _offered(db, source)
    user = await oidc.current_user(request, db)
    try:
        link = await connectors.start_link(db, user, c, visibility, shares)
    except connectors.ConnectorError as exc:
        return _back(request, str(exc), ok=False)
    ticket = await connectors.ticket(db, c, link)
    await db.commit()
    sep = "&" if "?" in c.link_url else "?"
    return RedirectResponse(f"{c.link_url}{sep}ticket={ticket}", status_code=303)


@router.post("/settings/connectors/{source}/disconnect")
async def disconnect(request: Request, db: DB, source: str, csrf: Annotated[str, Form()],
                     uid: int = oidc.RequireUser):  # fmt: skip
    oidc.check_csrf(request, csrf)
    c = await db.scalar(select(Connector).where(Connector.source == source))
    if c is None:
        raise HTTPException(404)
    todo = await connectors.disconnect(db, uid, c)
    await db.commit()
    await connectors.queue_unlinks(todo)
    return _back(request, f"Disconnected from {c.name}. Activities already here stay.")


async def connector_settings(request: Request, db, uid: int) -> dict:
    """For the Connected services card in Settings."""
    return {
        "connectors": await connectors.for_settings(db, uid),
        "connector_flash": request.session.pop("connector_flash", []),
        "connector_back": request.query_params.get("connector"),
    }


def settings_csp(offered) -> str | None:
    """The Settings page's policy when connectors are offered: its Connect forms end in a
    redirect to each connector's link page, and browsers hold that redirect to the
    page's form-action (Safari drops it silently). Only those origins are added."""
    from urllib.parse import urlsplit

    from fedisport.web.app import CSP

    origins = set()
    for c, _link in offered:
        u = urlsplit(c.link_url)
        if u.scheme == "https" and u.netloc and all(ch not in u.netloc for ch in " ;,'\""):
            origins.add(f"https://{u.netloc}")
    if not origins:
        return None
    return CSP.replace("form-action 'self'", "form-action 'self' " + " ".join(sorted(origins)))


# --- Admin → Connectors ------------------------------------------------------------------


@router.get("/admin/connectors")
async def admin_connectors(request: Request, db: DB):
    from fedisport.web.admin import _admin, _admin_render

    me = await _admin(request, db)
    rows = []
    for c in (await db.scalars(select(Connector).order_by(Connector.name))).all():
        live = await connectors.live_links(db, connector_id=c.id)
        rows.append((c, connectors.fingerprint(c.public_key_pem),
                     sum(1 for link in live if link.state != "pending")))  # fmt: skip
    return _admin_render(request, "connectors", {"rows": rows}, me)


@router.post("/admin/connectors")
async def admin_add_connector(request: Request, db: DB, csrf: Annotated[str, Form()],
                              url: Annotated[str, Form()] = ""):  # fmt: skip
    from fedisport.web.admin import _admin

    me = await _admin(request, db)
    oidc.check_csrf(request, csrf)
    try:
        c = await connectors.add(db, url)
    except connectors.ConnectorError as exc:
        await db.rollback()
        request.session["flash"] = [f"Not added: {exc}"]
        return RedirectResponse("/admin/connectors", status_code=303)
    await admin_domain.audit(db, me, "connector_add", url=c.descriptor_url)
    await db.commit()
    request.session["flash"] = [
        f"{c.name} is offered in everyone's Settings now. Check its "
        f"key fingerprint with its operator: {connectors.fingerprint(c.public_key_pem)}"
    ]
    return RedirectResponse("/admin/connectors", status_code=303)


@router.post("/admin/connectors/{connector_id:int}/{action}")
async def admin_connector_action(request: Request, db: DB, connector_id: int, action: str,
                                 csrf: Annotated[str, Form()]):  # fmt: skip
    from fedisport.web.admin import _admin

    me = await _admin(request, db)
    oidc.check_csrf(request, csrf)
    c = await db.get(Connector, connector_id)
    if c is None or action not in ("enable", "disable", "remove"):
        raise HTTPException(404)
    todo = []
    if action == "remove":
        todo = await connectors.remove(db, c)
    else:
        c.enabled = action == "enable"
    await admin_domain.audit(db, me, f"connector_{action}", url=c.descriptor_url)
    await db.commit()
    await connectors.queue_unlinks(todo)
    return RedirectResponse("/admin/connectors", status_code=303)
