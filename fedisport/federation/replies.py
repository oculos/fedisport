"""Likes and comments from people on other servers, on our activities.

The same rules as for people here: they can only like or comment on what they may
see (public, or followers-only when they're an accepted follower), and the activity's
comment setting decides who may comment (everyone, followers, nobody). Comments are
kept as plain text.
"""

import logging
import re
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from fedisport.db.models import Activity, Actor, Boost, Comment, CommentLike, Follow, Like, User
from fedisport.domain.interactions import MAX_COMMENT, comment_audience, may_read, notify, reach_of
from fedisport.federation import lookup, notes

log = logging.getLogger(__name__)
_LEADING_MENTIONS = re.compile(r"^(?:@[\w.-]+(?:@[\w.-]+)?[\s,:]*)+")


def _host(url) -> str:
    from urllib.parse import urlsplit

    return (urlsplit(url).hostname or "").lower() if isinstance(url, str) else ""


async def _ours(db: AsyncSession, url) -> tuple[Activity, User] | None:
    path = lookup.local_path(url) if isinstance(url, str) else None
    if not path or not path.startswith("/activities/"):
        return None
    a = await db.get(Activity, int(path.rsplit("/", 1)[1]))
    if a is None:
        return None
    return a, await db.get(User, a.user_id)


async def _follows(db: AsyncSession, sender: Actor, owner: User) -> bool:
    mine = aliased(Actor)
    return bool(
        await db.scalar(
            select(Follow.id)
            .join(mine, mine.id == Follow.followed_id)
            .where(
                mine.user_id == owner.id,
                Follow.follower_id == sender.id,
                Follow.state == "accepted",
            )
        )
    )


async def receive_like(db: AsyncSession, sender: Actor, activity: dict) -> None:
    found = await _ours(db, lookup._first(activity.get("object")))
    if found is None:
        await _receive_comment_like(db, sender, activity)
        return
    a, owner = found
    from fedisport.domain import blocking

    if await blocking.blocks(db, owner.id, sender.id):
        return
    if not await notes.may_fetch(db, a, owner, sender):
        return
    if await db.scalar(select(Like.id).where(Like.activity_id == a.id, Like.actor_id == sender.id)):
        return
    ap_id = activity.get("id") if isinstance(activity.get("id"), str) else None
    if ap_id and _host(ap_id) != _host(sender.uri):
        ap_id = None  # not theirs to name
    if ap_id and await db.scalar(select(Like.id).where(Like.ap_id == ap_id)):
        return
    db.add(Like(activity_id=a.id, actor_id=sender.id, ap_id=ap_id))
    await db.flush()
    await notify(db, owner.id, "like", sender, activity_id=a.id)


async def receive_boost(db: AsyncSession, sender: Actor, activity: dict) -> None:
    """A boost of one of ours: remembered, so an edit or a deletion reaches its server."""
    found = await _ours(db, lookup._first(activity.get("object")))
    if found is None:
        return  # someone we follow boosting something else: nothing to keep
    a, owner = found
    from fedisport.domain import blocking

    if await blocking.blocks(db, owner.id, sender.id):
        return
    if not await notes.may_fetch(db, a, owner, sender):
        return
    if await db.scalar(
        select(Boost.id).where(Boost.activity_id == a.id, Boost.actor_id == sender.id)
    ):
        return
    ap_id = activity.get("id") if isinstance(activity.get("id"), str) else None
    if ap_id and _host(ap_id) != _host(sender.uri):
        ap_id = None  # not theirs to name
    if ap_id and await db.scalar(select(Boost.id).where(Boost.ap_id == ap_id)):
        return
    db.add(Boost(activity_id=a.id, actor_id=sender.id, ap_id=ap_id))
    await db.flush()


async def receive_undo_boost(db: AsyncSession, sender: Actor, obj) -> bool:
    """True if it was a boost of ours (by id, or by what it boosted)."""
    boost_id = obj if isinstance(obj, str) else obj.get("id") if isinstance(obj, dict) else None
    if boost_id:
        r = await db.execute(
            delete(Boost).where(Boost.ap_id == boost_id, Boost.actor_id == sender.id)
        )
        if r.rowcount:
            return True
    if isinstance(obj, dict) and obj.get("type") == "Announce":
        found = await _ours(db, lookup._first(obj.get("object")))
        if found:
            await db.execute(
                delete(Boost).where(Boost.activity_id == found[0].id, Boost.actor_id == sender.id)
            )
            return True
    return False


async def _comment(db: AsyncSession, url) -> Comment | None:
    """A comment we hold: one made here (by its URL), or one from elsewhere (its id)."""
    if not isinstance(url, str):
        return None
    local = notes.local_comment(url)
    if local:
        return await db.get(Comment, local)
    return await db.scalar(select(Comment).where(Comment.ap_id == url))


async def _receive_comment_like(db: AsyncSession, sender: Actor, activity: dict) -> None:
    target = lookup._first(activity.get("object"))
    c = await _comment(db, target)
    if c is None:
        await _about_remote_comment(db, sender, target, "comment_like", activity)
        return
    if c.deleted_at is not None or c.author_id == sender.id:
        return
    a = await db.get(Activity, c.activity_id)
    owner = await db.get(User, a.user_id)
    if not await notes.may_fetch(db, a, owner, sender):
        return
    ap_id = activity.get("id") if isinstance(activity.get("id"), str) else None
    dup = select(CommentLike.id).where(
        CommentLike.comment_id == c.id, CommentLike.actor_id == sender.id
    )
    if await db.scalar(dup) or (
        ap_id and await db.scalar(select(CommentLike.id).where(CommentLike.ap_id == ap_id))
    ):
        return
    db.add(CommentLike(comment_id=c.id, actor_id=sender.id, ap_id=ap_id))
    await db.flush()
    author = await db.get(Actor, c.author_id)
    if author is not None and author.user_id:
        await notify(db, author.user_id, "comment_like", sender, activity_id=a.id, comment_id=c.id)


async def _about_remote_comment(
    db: AsyncSession, sender: Actor, target, kind: str, activity: dict | None = None
) -> bool:
    """A like of (or reply to) a comment of ours on a workout elsewhere: we keep no
    count, but its author hears of it, and a like is forwarded to the thread's server,
    which keeps the count (Mastodon sends a like only to the comment's author)."""
    from fedisport.db.models import Notification
    from fedisport.federation.conversation import remote_comment_for

    rc = await remote_comment_for(db, target)
    if rc is None:
        return False
    told = await db.scalar(
        select(Notification.id).where(
            Notification.user_id == rc.user_id,
            Notification.actor_id == sender.id,
            Notification.kind == kind,
            Notification.remote_activity_id == rc.remote_activity_id,
        )
    )
    if not told or kind == "reply":
        await notify(db, rc.user_id, kind, sender, remote_activity_id=rc.remote_activity_id)
    if activity is not None:  # the thread's server keeps the count, and the thread
        await _to_thread_server(db, rc, activity)
    return True


async def _to_thread_server(db: AsyncSession, rc, activity: dict) -> None:
    from fedisport import jobs
    from fedisport.db.models import RemoteActivity

    ra = await db.get(RemoteActivity, rc.remote_activity_id)
    owner = await db.get(Actor, ra.actor_id) if ra else None
    if owner is not None:
        await jobs.enqueue_delivery(owner.shared_inbox or owner.inbox, activity, rc.user_id)


async def receive_undo_like(db: AsyncSession, sender: Actor, obj) -> bool:
    """True if it was a like of ours (by id, or by what it liked)."""
    like_id = obj if isinstance(obj, str) else obj.get("id") if isinstance(obj, dict) else None
    if like_id:
        r = await db.execute(delete(Like).where(Like.ap_id == like_id, Like.actor_id == sender.id))
        if r.rowcount:
            return True
        r = await db.execute(
            delete(CommentLike).where(
                CommentLike.ap_id == like_id, CommentLike.actor_id == sender.id
            )
        )
        if r.rowcount:
            return True
    if isinstance(obj, dict) and obj.get("type") == "Like":
        found = await _ours(db, lookup._first(obj.get("object")))
        if found:
            await db.execute(
                delete(Like).where(Like.activity_id == found[0].id, Like.actor_id == sender.id)
            )
            return True
        from fedisport.federation.conversation import remote_comment_for

        rc = await remote_comment_for(db, lookup._first(obj.get("object")))
        if rc is not None:  # their like of our comment elsewhere: the thread's server
            undo_id = f"{lookup._first(obj.get('id')) or sender.uri}#undo"
            undo = {"@context": "https://www.w3.org/ns/activitystreams", "id": undo_id,
                    "type": "Undo", "actor": sender.uri, "object": obj}  # fmt: skip
            await _to_thread_server(db, rc, undo)
            return True
        c = await _comment(db, lookup._first(obj.get("object")))
        if c is not None:
            await db.execute(
                delete(CommentLike).where(
                    CommentLike.comment_id == c.id, CommentLike.actor_id == sender.id
                )
            )
            return True
    return False


def strip_mentions(text: str) -> str:
    return _LEADING_MENTIONS.sub("", text).strip()[:MAX_COMMENT]


def _body(obj: dict) -> str:
    return strip_mentions(lookup._text(obj.get("content"), MAX_COMMENT + 200))


async def receive_reply(
    db: AsyncSession, sender: Actor, obj: dict, update: bool, activity: dict | None = None
) -> tuple[bool, int | None]:
    """A Note answering one of our activities (or a comment on one). Returns (it was such
    a reply, whether or not we kept it; the activity whose conversation should hear of it
    when we kept or changed it)."""
    target = lookup._first(obj.get("inReplyTo"))
    if not target:
        return False, None
    oid = obj.get("id")
    if not isinstance(oid, str) or lookup._first(obj.get("attributedTo")) != sender.uri:
        return False, None
    if _host(oid) != _host(sender.uri):
        return False, None  # a server speaks only for its own addresses
    existing = await db.scalar(select(Comment).where(Comment.ap_id == oid))
    if update:
        if existing is not None and existing.author_id == sender.id and existing.deleted_at is None:
            existing.body = _body(obj) or existing.body
            await db.flush()
            return True, existing.activity_id
        return existing is not None or await _ours(db, target) is not None, None
    parent = None
    found = await _ours(db, target)
    if found is None:
        parent = await db.scalar(select(Comment).where(Comment.ap_id == target))
        if parent is None and (local := notes.local_comment(target)):
            parent = await db.get(Comment, local)
        if parent is None:
            if not update and await _about_remote_comment(db, sender, target, "reply", activity):
                return True, None  # answers our comment on a workout elsewhere
            return False, None  # a reply to something that isn't ours
        a = await db.get(Activity, parent.activity_id)
        found = (a, await db.get(User, a.user_id))
    a, owner = found
    if existing is not None:
        return True, None
    from fedisport.domain import blocking

    if await blocking.blocks(db, owner.id, sender.id):
        log.info("reply %s: %s is blocked by the activity's owner", oid, sender.uri)
        return True, None
    if not await notes.may_fetch(db, a, owner, sender):
        log.info("reply %s: %s may not see activity %s", oid, sender.uri, a.id)
        return True, None
    policy = a.comment_policy
    if policy == "nobody" or (policy == "followers" and not await _follows(db, sender, owner)):
        log.info("reply %s: comments on activity %s are %s", oid, a.id, policy)
        return True, None
    body = _body(obj)
    if not body:
        log.info("reply %s: nothing left after the mentions", oid)
        return True, None
    c = Comment(
        activity_id=a.id,
        author_id=sender.id,
        in_reply_to_id=parent.id if parent else None,
        body=body,
        ap_id=oid,
        audience=comment_audience(obj),
    )
    db.add(c)
    await db.flush()
    await notify(db, owner.id, "comment", sender, activity_id=a.id, comment_id=c.id)
    if parent is not None:
        parent_author = await db.get(Actor, parent.author_id)
        reader = await db.get(User, parent_author.user_id) if parent_author else None
        if (
            reader is not None
            and reader.id != owner.id  # the owner was just told already
            and may_read(c, await reach_of(db, reader))
        ):
            await notify(db, reader.id, "reply", sender, activity_id=a.id, comment_id=c.id)
    return True, a.id


async def remove_comment(db: AsyncSession, sender: Actor, oid) -> int | None:
    """Their comment is gone: returns the activity it was on, for forwarding."""
    if not isinstance(oid, str):
        return None
    c = await db.scalar(select(Comment).where(Comment.ap_id == oid, Comment.author_id == sender.id))
    if c is not None and c.deleted_at is None:
        c.deleted_at = datetime.now(UTC)
        await db.flush()
        return c.activity_id
    return None
