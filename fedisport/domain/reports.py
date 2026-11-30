"""Reports and what admins do about them.

A report names an account (here or elsewhere), optionally some of its comments or
activities, and says why. It comes from someone here (the Report links), or from another
server as an ActivityPub `Flag` (how Mastodon and others pass reports on, signed by the
server, not the person). Admins are notified, and see the queue in Admin → Reports.

What an admin can do with one:
- dismiss it;
- remove the reported comments;
- suspend the account: here, as Admin → People does; elsewhere, the account is cut off
  (its follows, comments, likes and workouts here are deleted, and what it sends is
  dropped) until unsuspended;
- block its whole server (Admin → Domain blocks, filled in);
- send it on to the account's server, without the reporter's name, as a `Flag`.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import (
    Activity,
    Actor,
    Comment,
    CommentLike,
    Follow,
    Like,
    Notification,
    RemoteActivity,
    Report,
    User,
)
from fedisport.domain import social

MAX_REASON = 1000
MAX_ITEMS = 20
PER_DAY = 20  # reports one person may file in a day


class ReportError(Exception):
    """Shown to the user as is."""


@dataclass
class Item:
    kind: str  # "comment", "activity", "remote_activity"
    id: int
    excerpt: str
    url: str | None  # where an admin can look at it


def _excerpt(text: str | None, n: int = 200) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[: n - 1] + "…"


async def describe(db: AsyncSession, kind: str, item_id: int) -> tuple[Item, int] | None:
    """A reportable thing and its author's actor id, or None."""
    if kind == "comment":
        c = await db.get(Comment, item_id)
        if c is None:
            return None
        return Item("comment", c.id, _excerpt(c.body),
                    f"/activities/{c.activity_id}#comment-{c.id}"), c.author_id  # fmt: skip
    if kind == "activity":
        a = await db.get(Activity, item_id)
        if a is None:
            return None
        owner = await db.get(User, a.user_id)
        actor = await social.local_actor(db, owner)
        text = a.title + (f": {a.notes}" if a.notes else "")
        return Item("activity", a.id, _excerpt(text), f"/activities/{a.id}"), actor.id
    if kind == "remote_activity":
        ra = await db.get(RemoteActivity, item_id)
        if ra is None:
            return None
        return Item("remote_activity", ra.id, _excerpt(ra.title),
                    f"/remote/{ra.id}"), ra.actor_id  # fmt: skip
    return None


async def file_local(
    db: AsyncSession, reporter: User, target: Actor, items: list[Item], reason: str,
    forward: bool,
) -> Report:  # fmt: skip
    """Someone here reports an account (and maybe some of its things)."""
    reason = reason.strip()[:MAX_REASON]
    if not reason:
        raise ReportError("Say what's wrong, so the admins know what to look at")
    if target.user_id == reporter.id:
        raise ReportError("That's you")
    since = datetime.now(UTC) - timedelta(days=1)
    n = await db.scalar(
        select(func.count(Report.id)).where(Report.reporter_user_id == reporter.id,
                                            Report.created_at >= since)
    )  # fmt: skip
    if n >= PER_DAY:
        raise ReportError("You've sent a lot of reports today: the admins will get to them")
    r = Report(
        source="local", reporter_user_id=reporter.id, target_actor_id=target.id,
        target_label=handle_of(target), reason=reason,
        items=[i.__dict__ for i in items[:MAX_ITEMS]],
        forward=forward and target.user_id is None,
    )  # fmt: skip
    db.add(r)
    await db.flush()
    await _tell_admins(db, r, await social.local_actor(db, reporter))
    if r.forward:
        await send_flag(db, r)
    return r


def handle_of(actor: Actor) -> str:
    return f"@{actor.username}@{actor.domain}"


async def _tell_admins(db: AsyncSession, r: Report, by: Actor) -> None:
    q = select(User.id).where(User.is_admin, User.suspended_at.is_(None))
    admins = (await db.scalars(q)).all()
    for uid in admins:
        if uid != r.reporter_user_id:
            db.add(Notification(user_id=uid, kind="report", actor_id=by.id))
    await db.flush()


# --- from other servers -------------------------------------------------------------------


async def receive_flag(db: AsyncSession, sender: Actor, activity: dict) -> Report | None:
    """Another server reports one of ours. Only things that are ours count; the rest of
    the list (their own posts, for context) is ignored. Repeats are ignored."""
    from fedisport.federation import lookup, notes

    ap_id = activity.get("id") if isinstance(activity.get("id"), str) else None
    if ap_id and await db.scalar(select(Report.id).where(Report.ap_id == ap_id)):
        return None
    objs = activity.get("object")
    uris = [u for u in (objs if isinstance(objs, list) else [objs]) if isinstance(u, str)]
    target: Actor | None = None
    items: list[Item] = []
    for uri in uris[:50]:
        user = await social.local_user_for_uri(db, uri)
        if user is not None:
            target = target or await social.local_actor(db, user)
            continue
        path = lookup.local_path(uri)
        found = None
        if path and path.startswith("/activities/") and path.split("/")[2].isdigit():
            found = await describe(db, "activity", int(path.split("/")[2]))
        elif (cid := notes.local_comment(uri)) is not None:
            found = await describe(db, "comment", cid)
        if found:
            item, author = found
            items.append(item)
            if target is None:
                target = await db.get(Actor, author)
    if target is None or target.user_id is None:
        return None
    content = activity.get("content")
    r = Report(
        source="remote", reporter_actor_id=sender.id, origin_domain=sender.domain,
        target_actor_id=target.id, target_label=handle_of(target),
        reason=_excerpt(content if isinstance(content, str) else "", MAX_REASON),
        items=[i.__dict__ for i in items[:MAX_ITEMS]], ap_id=ap_id,
    )  # fmt: skip
    db.add(r)
    await db.flush()
    await _tell_admins(db, r, sender)
    return r


# --- to other servers ---------------------------------------------------------------------


async def send_flag(db: AsyncSession, r: Report) -> bool:
    """Pass the report to the account's server, from this server (nobody's name)."""
    from fedisport import jobs
    from fedisport.federation import instance, outbox

    target = await db.get(Actor, r.target_actor_id) if r.target_actor_id else None
    if target is None or target.user_id is not None:
        return False
    objects = [target.uri]
    for it in r.items or []:
        if it.get("kind") == "comment":
            c = await db.get(Comment, it["id"])
            if c is not None and c.ap_id:
                objects.append(c.ap_id)
        elif it.get("kind") == "remote_activity":
            ra = await db.get(RemoteActivity, it["id"])
            if ra is not None:
                objects.append(ra.ap_id)
    me = instance.actor_id()
    flag = {"@context": "https://www.w3.org/ns/activitystreams",
            "id": outbox.new_id(me, "flag"), "type": "Flag", "actor": me,
            "content": r.reason or "", "object": objects}  # fmt: skip
    await jobs.enqueue_delivery(target.shared_inbox or target.inbox, flag, 0)  # 0: the server
    r.forwarded_at = datetime.now(UTC)
    await db.flush()
    return True


# --- the queue -------------------------------------------------------------------------------


async def open_count(db: AsyncSession) -> int:
    return await db.scalar(select(func.count(Report.id)).where(Report.state == "open")) or 0


async def queue(db: AsyncSession, state: str = "open", limit: int = 100):
    """[(report, reporter user or None, reporting actor or None, target actor or None)]"""
    rows = (
        (
            await db.execute(
                select(Report)
                .where(Report.state == state)
                .order_by(Report.created_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    out = []
    for r in rows:
        out.append((
            r,
            await db.get(User, r.reporter_user_id) if r.reporter_user_id else None,
            await db.get(Actor, r.reporter_actor_id) if r.reporter_actor_id else None,
            await db.get(Actor, r.target_actor_id) if r.target_actor_id else None,
        ))  # fmt: skip
    return out


async def resolve(db: AsyncSession, admin: User, r: Report, state: str, what: str) -> None:
    from fedisport.domain.admin import audit

    r.state, r.resolution = state, what
    r.resolved_by, r.resolved_at = admin.id, datetime.now(UTC)
    await audit(db, admin, "report_" + state, report=r.id, account=r.target_label, what=what)
    await db.flush()


async def remove_items(db: AsyncSession, r: Report) -> int:
    """The reported comments, removed (their author's server is told, as usual)."""
    from fedisport import jobs

    n = 0
    for it in r.items or []:
        if it.get("kind") != "comment":
            continue
        c = await db.get(Comment, it["id"])
        if c is not None and c.deleted_at is None:
            c.deleted_at, c.body = datetime.now(UTC), ""
            n += 1
            await db.flush()
            await jobs.enqueue_uncomment(c.id)
    return n


async def suspend_remote(db: AsyncSession, actor: Actor) -> None:
    """Cut an account elsewhere off: what it has here goes, what it sends is dropped,
    and nobody here can follow it, until an admin unsuspends it."""
    actor.suspended_at = datetime.now(UTC)
    await db.execute(
        delete(Follow).where(or_(Follow.follower_id == actor.id, Follow.followed_id == actor.id))
    )
    await db.execute(delete(Like).where(Like.actor_id == actor.id))
    await db.execute(delete(CommentLike).where(CommentLike.actor_id == actor.id))
    await db.execute(delete(RemoteActivity).where(RemoteActivity.actor_id == actor.id))
    await db.execute(delete(Notification).where(Notification.actor_id == actor.id,
                                                Notification.kind != "report"))  # fmt: skip
    await db.execute(
        update(Comment)
        .where(Comment.author_id == actor.id, Comment.deleted_at.is_(None))
        .values(deleted_at=datetime.now(UTC), body="")
    )
    await db.flush()


def server_of(actor: Actor) -> str:
    return (urlsplit(actor.uri).hostname or actor.domain or "").lower()
