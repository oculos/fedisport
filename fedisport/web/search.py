"""Search: people here by name, anyone on the fediverse by @user@domain or URL."""

from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import case, or_, select

from fedisport.auth import oidc
from fedisport.db.models import Actor, User
from fedisport.domain import social
from fedisport.federation import instance, lookup, outbox, publish, remote
from fedisport.federation.fetch import FetchError
from fedisport.web.common import DB, render

router = APIRouter()


async def local_people(db, me: User, text: str) -> list[User]:
    """People on this server whose handle or name contains text (never private or
    suspended profiles, except yourself)."""
    text = text.lstrip("@")
    visible = User.suspended_at.is_(None) & ((User.profile_mode != "private") | (User.id == me.id))
    match = or_(
        User.username.icontains(text, autoescape=True),
        User.display_name.icontains(text, autoescape=True),
    )
    exact = case((User.username == text.lower(), 0), else_=1)
    return list(
        await db.scalars(
            select(User).where(visible, match).order_by(exact, User.username).limit(20)
        )
    )


async def known_remote(db, text: str) -> list[Actor]:
    """Remote accounts already looked up here, so a second search needs no fetch."""
    text = text.lstrip("@")
    return list(
        await db.scalars(
            select(Actor)
            .where(
                Actor.user_id.is_(None),
                or_(
                    Actor.username.icontains(text, autoescape=True),
                    Actor.display_name.icontains(text, autoescape=True),
                ),
            )
            .order_by(Actor.username)
            .limit(10)
        )
    )


@router.get("/search", response_class=HTMLResponse)
async def search(request: Request, db: DB, q: str = "", uid: int = oidc.RequireUser):
    """The page, and (htmx, while typing) just its results. Typing only ever queries
    this server's database; a remote lookup happens when the search is submitted."""
    me = await oidc.current_user(request, db)
    live = request.headers.get("hx-request") == "true"
    q = q.strip()[:300]
    ctx = {
        "q": q,
        "people": [],
        "known": [],
        "remote": None,
        "obj": None,
        "error": None,
        "pending": None,  # live: what Enter would look up
        "remote_profile_url": lookup.profile_url,
        "remote_summary": lookup.summary,
    }
    page = "_search_results.html" if live else "search.html"
    if not q:
        return render(request, page, ctx, me)
    query = lookup.parse(q)

    if query.kind == "url" and lookup.is_ours(urlsplit(query.value).hostname or ""):
        path = lookup.local_path(query.value)
        if path and live:
            ctx["pending"] = {"text": "Press Enter to open this page", "href": path}
        elif path:
            return RedirectResponse(path, status_code=303)
        else:
            ctx["error"] = "There's nothing on this server at that address."
    elif query.kind == "acct" and lookup.is_ours(query.domain):
        owner = await db.scalar(select(User).where(User.username == query.value.lower()))
        if owner and social.profile_exists(owner, await social.access(db, me, owner)):
            if live:
                ctx["people"] = [owner]
            else:
                return RedirectResponse(f"/@{owner.username}", status_code=303)
        else:
            ctx["error"] = f"No one here is called @{query.value}."
    elif query.kind == "text":
        ctx["people"] = await local_people(db, me, query.value)
        ctx["known"] = await known_remote(db, query.value)
    elif live:
        cached = (
            await lookup.cached_account(db, query.value, query.domain)
            if query.kind == "acct"
            else None
        )
        if cached:
            ctx["remote"] = cached
        else:
            target = f"@{query.value}@{query.domain}" if query.kind == "acct" else "this link"
            ctx["pending"] = {"text": f"Press Enter to look up {target}", "href": None}
    else:
        try:
            sign = await instance.signer(db)
            if query.kind == "acct":
                ctx["remote"] = await lookup.find_account(db, query.value, query.domain, sign)
            else:
                if publish.published(me):  # as you: followers-only posts of whom you follow
                    sign = outbox.user_signer(me)
                ctx["remote"], ctx["obj"] = await lookup.find_url(db, query.value, sign)
                obj, actor = ctx["obj"], ctx["remote"]
                if obj and obj.doc and actor.is_fedisport:
                    ra = await remote.store(db, actor, obj.doc, sign)
                    if ra is not None:  # a workout: open it here, where you can comment
                        await db.commit()
                        return RedirectResponse(f"/remote/{ra.id}", status_code=303)
            await db.commit()
        except FetchError as e:
            ctx["error"] = str(e)
    if ctx["remote"] is not None:
        ctx["remote_state"] = await social.remote_follow_state(db, me, ctx["remote"])
    return render(request, page, ctx, me)
