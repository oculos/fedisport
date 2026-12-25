"""Shared web plumbing: templates, DB session dependency, rendering with theme + CSRF."""

import hashlib
import json
from collections.abc import AsyncIterator
from functools import lru_cache
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.auth import oidc
from fedisport.config import get_settings
from fedisport.db import get_sessionmaker
from fedisport.db.models import User
from fedisport.domain import format as fmt
from fedisport.domain.avatars import avatar_url
from fedisport.domain.localtime import local_start
from fedisport.web.views import SPORT_NAMES

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")

THEMES = ("auto", "light", "dark")
THEME_COOKIE = "fedisport_theme"


@lru_cache
def asset(path: str) -> str:
    """/static/... with ?v=<content hash>: a changed file gets a new URL, so no browser or
    proxy keeps serving the old one after a deploy."""
    try:
        digest = hashlib.sha256((HERE / path.lstrip("/")).read_bytes()).hexdigest()[:10]
    except OSError:
        return path
    return f"{path}?v={digest}"


def local_time(activity, user_tz: str):
    return local_start(activity.start_time, activity.utc_offset_min, user_tz)


def lines(text: str | None) -> Markup:
    """Plain text with its line breaks, escaped (comments)."""
    return Markup("<br>").join(escape(part) for part in (text or "").split("\n"))


templates.env.filters["lines"] = lines
templates.env.filters["fromjson"] = json.loads
templates.env.globals.update(
    fmt=fmt, sport_names=SPORT_NAMES, local_time=local_time, avatar_url=avatar_url, asset=asset
)


async def get_db() -> AsyncIterator[AsyncSession]:
    from fedisport.domain import blocks, branding

    async with get_sessionmaker()() as session:
        await blocks.fresh(session)
        await branding.fresh(session)
        yield session


DB = Annotated[AsyncSession, Depends(get_db)]


def theme_for(request: Request, user: User | None) -> str:
    if user is not None:
        return user.theme
    t = request.cookies.get(THEME_COOKIE, "auto")
    return t if t in THEMES else "auto"


def render(request: Request, name: str, ctx: dict, user: User | None = None, status: int = 200):
    from fedisport.domain import branding

    ctx = {
        "site_name": branding.site_name(),
        "logo_version": branding.logo_version(),
        "user": user,
        "csrf": oidc.csrf_token(request),
        "theme": theme_for(request, user),
        "path": request.url.path,
        "source_url": get_settings().source_url,
        "follow_requests": getattr(request.state, "follow_requests", 0),
        "notifications": getattr(request.state, "notifications", 0),
        "garmin_waiting": getattr(request.state, "garmin_waiting", 0),
        "garmin_asked": getattr(request.state, "garmin_asked", None),
        "admin_waiting": getattr(request.state, "admin_waiting", 0),
        "admin_reports": getattr(request.state, "admin_reports", 0),
        **ctx,
    }
    return templates.TemplateResponse(request, name, ctx, status_code=status)


def safe_back(request: Request, fallback: str = "/") -> str:
    """Where to send a no-JS form post back to: same-origin paths only."""
    ref = request.headers.get("referer", "")
    parts = urlsplit(ref)
    if parts.netloc and parts.netloc != request.url.netloc:
        return fallback
    path = parts.path or fallback
    return path if path.startswith("/") and not path.startswith("//") else fallback
