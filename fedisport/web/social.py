"""Following people: the button on profiles, your requests and lists, the Following feed."""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from fedisport.auth import oidc
from fedisport.db.models import Actor, User
from fedisport.domain import social
from fedisport.web.common import DB, render, safe_back
from fedisport.web.feed import feed_page

router = APIRouter()

TABS = {"requests": "Requests", "followers": "Followers", "following": "Following"}


async def _person(db, username: str) -> User:
    owner = await db.scalar(select(User).where(User.username == username.lower()))
    if owner is None:
        raise HTTPException(404)
    return owner


@router.post("/@{username}/follow")
async def follow(
    request: Request, db: DB, username: str, csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    viewer, owner = await db.get(User, uid), await _person(db, username)
    if owner.profile_mode == "private" and viewer.id != owner.id:
        raise HTTPException(404)  # it doesn't exist for anyone else
    try:
        state = await social.follow(db, viewer, owner)
    except social.SocialError as exc:
        raise HTTPException(400, str(exc)) from exc
    await db.commit()
    if state == "pending":
        request.session["flash"] = [
            f"Request sent. You'll see {owner.display_name}'s activities once they accept."
        ]
    return RedirectResponse(f"/@{owner.username}", status_code=303)


@router.post("/@{username}/unfollow")
async def unfollow(
    request: Request, db: DB, username: str, csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    viewer, owner = await db.get(User, uid), await _person(db, username)
    await social.unfollow(db, viewer, owner)
    await db.commit()
    return RedirectResponse(safe_back(request, f"/@{owner.username}"), status_code=303)


@router.post("/follows/{follower_id:int}/{action}")
async def answer(
    request: Request, db: DB, follower_id: int, action: str, csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):  # fmt: skip
    """accept or decline a request; remove a follower (both are the same delete).
    follower_id is the follower's actor id: they may be on another server."""
    oidc.check_csrf(request, csrf)
    me = await db.get(User, uid)
    if action == "accept":
        await social.accept(db, me, follower_id)
    elif action in ("decline", "remove"):
        await social.remove_follower(db, me, follower_id)
    else:
        raise HTTPException(404)
    await db.commit()
    return RedirectResponse(safe_back(request, "/follows"), status_code=303)


@router.post("/actors/{actor_id:int}/{action}")
async def remote_follow(
    request: Request, db: DB, actor_id: int, action: str, csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):  # fmt: skip
    """Follow or unfollow someone on another server (found through search)."""
    oidc.check_csrf(request, csrf)
    me = await db.get(User, uid)
    actor = await db.get(Actor, actor_id)
    if actor is None or actor.user_id is not None:
        raise HTTPException(404)
    if action == "follow":
        try:
            state = await social.follow_remote(db, me, actor)
        except social.SocialError as exc:
            raise HTTPException(400, str(exc)) from exc
        if state == "pending":
            request.session["flash"] = [f"Request sent to {actor.domain}."]
    elif action == "unfollow":
        await social.unfollow_remote(db, me, actor)
    else:
        raise HTTPException(404)
    await db.commit()
    return RedirectResponse(
        safe_back(request, f"/search?q=@{actor.username}@{actor.domain}"), status_code=303
    )


@router.get("/follows", response_class=HTMLResponse)
async def follows_page(request: Request, db: DB, tab: str = "", uid: int = oidc.RequireUser):
    me = await db.get(User, uid)
    waiting = await social.pending_count(db, me.id)
    if tab not in TABS:
        tab = "requests" if waiting else "followers"
    followers, following = await social.counts(db, me)
    return render(
        request,
        "follows.html",
        {
            "tab": tab,
            "tabs": [
                (
                    key,
                    label,
                    {"requests": waiting, "followers": followers, "following": following}[key],
                )
                for key, label in TABS.items()
            ],
            "rows": await social.people(db, me, tab),
            "approval": me.profile_mode == "approval",
        },
        me,
    )


@router.get("/following", response_class=HTMLResponse)
async def following_feed(request: Request, db: DB, uid: int = oidc.RequireUser):
    return await following_response(request, db, await oidc.current_user(request, db))


@router.get("/everyone", response_class=HTMLResponse)
async def everyone_feed(request: Request, db: DB, uid: int = oidc.RequireUser):
    return await everyone_response(request, db, await oidc.current_user(request, db))


async def everyone_response(request: Request, db, me: User):
    """Everyone on this server, as far as you may see them. The signed-in home page
    until you follow someone."""
    before = request.query_params.get("before")
    page = await feed_page(
        db,
        social.everyone_condition(me),
        me.timezone,
        before=before,
        authors=True,
        viewer_id=me.id,
    )
    from fedisport.web.remote import merge_following

    page = await merge_following(db, me, page, before)  # and people you follow elsewhere
    ctx = {"page": page, "more_base": "/everyone", "prev_month": request.query_params.get("m"),
           "month_totals": False}  # fmt: skip
    if before and request.headers.get("hx-request") == "true":
        return render(request, "_feed_page.html", ctx, me)
    return render(request, "everyone.html", ctx, me)


async def following_response(request: Request, db, me: User):
    """Also the signed-in home page, once you follow someone."""
    before = request.query_params.get("before")
    page = await feed_page(
        db,
        social.following_condition(me),
        me.timezone,
        before=before,
        authors=True,
        viewer_id=me.id,
    )
    from fedisport.web.remote import merge_following

    page = await merge_following(db, me, page, before)  # and people elsewhere
    ctx = {"page": page, "more_base": "/following", "prev_month": request.query_params.get("m"),
           "month_totals": False}  # fmt: skip
    if before and request.headers.get("hx-request") == "true":
        return render(request, "_feed_page.html", ctx, me)
    _, following = await social.counts(db, me)
    return render(request, "following.html", {**ctx, "following": following}, me)
