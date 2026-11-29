"""Likes and comments on activities, and the notifications page."""

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from fedisport.auth import oidc
from fedisport.db.models import Activity, Comment, User
from fedisport.domain import interactions, social
from fedisport.web.common import DB, render

router = APIRouter()


def like_line(likes: dict) -> str:
    """'You, Ana and 2 others liked this'."""
    names = (["You"] if likes["mine"] else []) + [p.name for p in likes["names"]]
    if not names:
        return ""
    rest = likes["count"] - len(names)
    if rest > 0:
        text = f"{', '.join(names)} and {rest} {'other' if rest == 1 else 'others'}"
    elif len(names) == 1:
        text = names[0]
    else:
        text = f"{', '.join(names[:-1])} and {names[-1]}"
    return f"{text} liked this"


async def social_ctx(db, activity: Activity, owner: User, viewer: User | None, acc) -> dict:
    """Everything the activity page needs for its likes and comments."""
    likes = await interactions.likes_summary(db, activity.id, viewer)
    thread = await interactions.thread(db, activity.id, viewer, owner)
    return {
        "likes": likes,
        "like_line": like_line(likes),
        "thread": thread,
        "n_comments": sum(
            (not top.removed) + sum(not r.removed for r in replies) for top, replies in thread
        ),
        "comment_rule": interactions.comment_rule(activity, owner, viewer, acc),
        "max_comment": interactions.MAX_COMMENT,
    }


async def _visible(db, request: Request, activity_id: int, uid: int):
    a = await db.get(Activity, activity_id)
    if a is None:
        raise HTTPException(404)
    owner, me = await db.get(User, a.user_id), await db.get(User, uid)
    acc = await social.access(db, me, owner)
    if not social.can_see(a, owner, acc):
        raise HTTPException(404)
    return a, owner, me, acc


@router.post("/activities/{activity_id:int}/like")
async def like(
    request: Request, db: DB, activity_id: int, csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    a, owner, me, acc = await _visible(db, request, activity_id, uid)
    try:
        await interactions.toggle_like(db, me, a, owner)
    except interactions.InteractionError as exc:
        raise HTTPException(400, str(exc)) from exc
    await db.commit()
    if request.headers.get("hx-request") == "true":
        likes = await interactions.likes_summary(db, a.id, me)
        ctx = {"likes": likes, "like_line": like_line(likes), "activity_id": a.id,
               "is_owner": acc.is_owner, "n_comments": None}  # fmt: skip
        return render(request, "_likes.html", ctx, me)
    return RedirectResponse(f"/activities/{a.id}#likes", status_code=303)


@router.post("/activities/{activity_id:int}/comments")
async def comment(
    request: Request, db: DB, activity_id: int, csrf: Annotated[str, Form()],
    body: Annotated[str, Form()] = "", reply_to: Annotated[int | None, Form()] = None,
    uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    a, owner, me, acc = await _visible(db, request, activity_id, uid)
    try:
        c = await interactions.add_comment(db, me, a, owner, acc, body, reply_to)
    except interactions.InteractionError as exc:
        request.session["flash"] = [str(exc)]
        request.session["draft"] = body[: interactions.MAX_COMMENT]
        return RedirectResponse(f"/activities/{a.id}#comments", status_code=303)
    await db.commit()
    from fedisport import jobs  # not at import: it opens the queue from settings

    await jobs.enqueue_comment(c.id)  # to the servers in the conversation, if any
    return RedirectResponse(f"/activities/{a.id}#comment-{c.id}", status_code=303)


@router.post("/comments/{comment_id:int}/like")
async def like_comment(
    request: Request, db: DB, comment_id: int, csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    c = await db.get(Comment, comment_id)
    if c is None:
        raise HTTPException(404)
    a, owner, me, _ = await _visible(db, request, c.activity_id, uid)
    if not interactions.may_read(c, await interactions.reach_of(db, me, owner)):
        raise HTTPException(404)
    try:
        _, send, author = await interactions.toggle_comment_like(db, me, c)
    except interactions.InteractionError as exc:
        raise HTTPException(400, str(exc)) from exc
    await db.commit()
    if send is not None:  # their server shows the like too (Mastodon: a favourite)
        from fedisport import jobs

        await jobs.enqueue_delivery(author.shared_inbox or author.inbox, send, me.id)
    return RedirectResponse(f"/activities/{a.id}#comment-{c.id}", status_code=303)


@router.get("/activities/{activity_id:int}/comments")
async def comments_page(activity_id: int):
    """A reload (or a browser repeating the form's address) after commenting."""
    return RedirectResponse(f"/activities/{activity_id}#comments", status_code=303)


@router.post("/comments/{comment_id:int}/delete")
async def delete_comment(
    request: Request, db: DB, comment_id: int, csrf: Annotated[str, Form()],
    uid: int = oidc.RequireUser,
):  # fmt: skip
    oidc.check_csrf(request, csrf)
    c = await db.get(Comment, comment_id)
    if c is None:
        raise HTTPException(404)
    a, owner, me, _ = await _visible(db, request, c.activity_id, uid)
    try:
        await interactions.remove_comment(db, me, c, owner)
    except interactions.InteractionError as exc:
        raise HTTPException(403, str(exc)) from exc
    await db.commit()
    from fedisport import jobs

    await jobs.enqueue_uncomment(c.id)
    return RedirectResponse(f"/activities/{a.id}#comments", status_code=303)


@router.get("/notifications", response_class=HTMLResponse)
async def notifications_page(request: Request, db: DB, uid: int = oidc.RequireUser):
    me = await oidc.current_user(request, db)
    rows = await interactions.recent_notifications(db, me)
    await db.commit()  # marks them read
    request.state.notifications = 0
    return render(request, "notifications.html", {"rows": rows}, me)
