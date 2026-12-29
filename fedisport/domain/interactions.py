"""Likes, comments and notifications between people on this server.

Who may see an activity is social.can_see; this module only adds who may like or comment
on what they can see. Like follows, everything is keyed on actors, so likes and comments
arriving from other servers (M4) are the same rows with a remote author.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import (
    Activity,
    Actor,
    Comment,
    CommentLike,
    Follow,
    Like,
    Notification,
    PersonalBlock,
    User,
)
from fedisport.domain import social

MAX_COMMENT = 2000
NAMES_SHOWN = 3


class InteractionError(Exception):
    """Shown to the user as is."""


# --- notifications --------------------------------------------------------------------


PUBLIC = ("https://www.w3.org/ns/activitystreams#Public", "as:Public", "Public")


def comment_audience(obj: dict) -> list[str] | None:
    """None for a public or unlisted reply; else everyone it was addressed to."""
    to: list[str] = []
    for key in ("to", "cc", "audience"):
        v = obj.get(key)
        to += [x for x in (v if isinstance(v, list) else [v]) if isinstance(x, str)]
    if any(x in PUBLIC for x in to):
        return None
    return sorted(set(to))


@dataclass
class Reach:
    """Who a viewer is, for comments not addressed to everyone."""

    actor_id: int
    uri: str
    collections: set[str]  # the followers collections they're in
    owner: bool = False  # of the activity: they see everything under it
    following: frozenset[int] = frozenset()  # the actors they follow


async def reach_of(db: AsyncSession, user: User | None, owner: User | None = None) -> Reach | None:
    """With the activity's owner given: whether user is them, who oversees its thread."""
    if user is None:
        return None
    me = await social.local_actor(db, user)
    cols: set[str] = set()
    ids: set[int] = set()
    for aid, uri, data in (
        await db.execute(
            select(Actor.id, Actor.uri, Actor.data)
            .join(Follow, Follow.followed_id == Actor.id)
            .where(Follow.follower_id == me.id, Follow.state == "accepted")
        )
    ).all():
        ids.add(aid)
        cols.add(f"{uri}/followers")  # ours, and Mastodon's
        if isinstance(data, dict) and isinstance(data.get("followers"), str):
            cols.add(data["followers"])
    return Reach(me.id, me.uri, cols, owner is not None and owner.id == user.id, frozenset(ids))


def _not_limited(author: Actor, reach: Reach | None) -> bool:
    """A comment from a limited server shows to the activity's owner, its author, and
    people who follow its author (a reply under a hidden one moves up)."""
    from fedisport.domain import blocks

    if author.user_id is not None or not blocks.silenced(author.domain):
        return True
    return reach is not None and (
        reach.owner or reach.actor_id == author.id or author.id in reach.following
    )


def may_read(c: Comment, reach: Reach | None) -> bool:
    if c.audience is None:
        return True
    if reach is None:
        return False
    return (
        reach.owner
        or c.author_id == reach.actor_id
        or reach.uri in c.audience
        or bool(reach.collections.intersection(c.audience))
    )


async def notify(
    db: AsyncSession,
    recipient_id: int,
    kind: str,
    by: "User | Actor",
    activity_id: int | None = None,
    comment_id: int | None = None,
    remote_activity_id: int | None = None,
) -> None:
    """by: a local user, or a remote actor (a follow from another server)."""
    from fedisport.domain import blocking

    if isinstance(by, User):
        if recipient_id == by.id:
            return  # nobody is told about their own doing
        actor_id = (await social.local_actor(db, by)).id
        if await blocking.silences(db, recipient_id, actor_id):
            return
    else:
        from fedisport.domain import blocks

        actor_id = by.id
        if blocks.silenced(by.domain) and not await blocks.follows(db, recipient_id, by.id):
            return
        if await blocking.silences(db, recipient_id, by.id):
            return
    db.add(
        Notification(
            user_id=recipient_id,
            kind=kind,
            actor_id=actor_id,
            activity_id=activity_id,
            comment_id=comment_id,
            remote_activity_id=remote_activity_id,
        )
    )
    await db.flush()
    from fedisport.domain import webpush

    if await webpush.subscribed(db, recipient_id):
        webpush.push_after_commit(db, recipient_id)


async def notify_self(db: AsyncSession, user_id: int, kind: str, **ids) -> None:
    """A notification about their own account or activities (nobody else did it): a
    connector paused, Garmin refused the key, an activity came in by itself."""
    from fedisport.domain import webpush

    user = await db.get(User, user_id)
    if user is None:
        return
    db.add(Notification(user_id=user_id, kind=kind,
                        actor_id=(await social.local_actor(db, user)).id, **ids))  # fmt: skip
    await db.flush()
    if await webpush.subscribed(db, user_id):
        webpush.push_after_commit(db, user_id)


async def tell_followers(db: AsyncSession, activity_id: int) -> int:
    """A new activity, once it's visible to followers: the people here who follow its
    owner and asked to hear of new activities. Once per activity; history (imported, or
    over a week old) is not news. How many were told."""
    from fedisport.domain import webpush
    from fedisport.federation import notes

    a = await db.get(Activity, activity_id)
    if a is None or (a.extra or {}).get("followers_told"):
        return 0
    owner = await db.get(User, a.user_id)
    if not social.can_see(a, owner, social.Access(follower=True)):
        return 0
    if not notes.announceable(a):
        return 0
    a.extra = {**(a.extra or {}), "followers_told": True}
    from fedisport.federation import remote

    told = 0
    for f in await remote.local_followers(db, await social.local_actor(db, owner)):
        if webpush.wants(f, "activity"):
            await notify(db, f.id, "activity", owner, activity_id=a.id)
            told += 1
    await db.flush()
    return told


async def unread_count(db: AsyncSession, user_id: int) -> int:
    return await db.scalar(
        select(func.count(Notification.id)).where(
            Notification.user_id == user_id, Notification.read_at.is_(None)
        )
    )


@dataclass
class NotificationRow:
    kind: str
    who: social.Person
    when: datetime
    unread: bool
    activity_id: int | None
    activity_title: str | None
    comment: str | None
    remote_activity_id: int | None = None


async def recent_notifications(db: AsyncSession, user: User, limit: int = 60):
    """Newest first, then marks them read (seeing the list is reading it)."""
    from fedisport.db.models import RemoteActivity

    rows = await db.execute(
        select(
            Notification,
            Actor,
            User,
            func.coalesce(Activity.title, RemoteActivity.title),
            Comment.body,
            Comment.deleted_at,
        )
        .join(Actor, Actor.id == Notification.actor_id)
        .outerjoin(User, User.id == Actor.user_id)
        .outerjoin(Activity, Activity.id == Notification.activity_id)
        .outerjoin(RemoteActivity, RemoteActivity.id == Notification.remote_activity_id)
        .outerjoin(Comment, Comment.id == Notification.comment_id)
        .where(Notification.user_id == user.id)
        .order_by(Notification.created_at.desc(), Notification.id.desc())
        .limit(limit)
    )
    out = [
        NotificationRow(
            kind=n.kind,
            who=social.person_of(actor, who),
            when=n.created_at,
            unread=n.read_at is None,
            activity_id=n.activity_id,
            activity_title=title,
            comment=None if deleted else body,
            remote_activity_id=n.remote_activity_id,
        )
        for n, actor, who, title, body, deleted in rows.all()
    ]
    await db.execute(
        update(Notification)
        .where(Notification.user_id == user.id, Notification.read_at.is_(None))
        .values(read_at=datetime.now(UTC))
    )
    return out


# --- likes ----------------------------------------------------------------------------


async def toggle_like(db: AsyncSession, user: User, activity: Activity, owner: User) -> bool:
    """Like or unlike; returns whether it's liked now. The caller has checked can_see."""
    if user.id == owner.id:
        raise InteractionError("You can't like your own activity")
    actor = await social.local_actor(db, user)
    from fedisport.domain import blocking

    if await blocking.blocks(db, owner.id, actor.id):
        raise InteractionError("You can't interact with this activity")
    existing = await db.scalar(
        select(Like).where(Like.activity_id == activity.id, Like.actor_id == actor.id)
    )
    if existing:
        await db.delete(existing)
        await db.flush()
        return False
    db.add(Like(activity_id=activity.id, actor_id=actor.id))
    await db.flush()
    await notify(db, owner.id, "like", user, activity_id=activity.id)
    return True


async def likes_summary(db: AsyncSession, activity_id: int, viewer: User | None) -> dict:
    """{'count', 'mine', 'names'}: the first few who liked it, the viewer's own first."""
    rows = [
        social.person_of(actor, user)
        for actor, user in (
            await db.execute(
                select(Actor, User)
                .join(Like, Like.actor_id == Actor.id)
                .outerjoin(User, User.id == Actor.user_id)
                .where(Like.activity_id == activity_id)
                .order_by(Like.created_at)
            )
        ).all()
    ]  # people here and elsewhere

    def is_viewer(p) -> bool:
        return viewer is not None and p.user is not None and p.user.id == viewer.id

    mine = any(is_viewer(p) for p in rows)
    others = [p for p in rows if not is_viewer(p)]
    return {"count": len(rows), "mine": mine, "names": others[:NAMES_SHOWN], "people": rows}


async def counts_for(db: AsyncSession, activity_ids: list[int]) -> dict[int, tuple[int, int]]:
    """activity id -> (likes, comments shown), for feed cards."""
    if not activity_ids:
        return {}
    likes = dict(
        (
            await db.execute(
                select(Like.activity_id, func.count(Like.id))
                .where(Like.activity_id.in_(activity_ids))
                .group_by(Like.activity_id)
            )
        ).all()
    )
    comments = dict(
        (
            await db.execute(
                select(Comment.activity_id, func.count(Comment.id))
                .where(
                    Comment.activity_id.in_(activity_ids),
                    Comment.deleted_at.is_(None),
                    Comment.audience.is_(None),  # the count everyone sees
                )
                .group_by(Comment.activity_id)
            )
        ).all()
    )
    return {i: (likes.get(i, 0), comments.get(i, 0)) for i in activity_ids}


async def toggle_comment_like(db: AsyncSession, user: User, comment: Comment):
    """Like or unlike a comment. Returns (liked now, the Like or Undo for its author's
    server when they're elsewhere or None, the author's actor). The caller has checked
    that user may see the activity."""
    from fedisport.federation import outbox, publish
    from fedisport.federation.publish import AS

    if comment.deleted_at is not None:
        raise InteractionError("That comment isn't there any more")
    author = await db.get(Actor, comment.author_id)
    if author.user_id == user.id:
        raise InteractionError("You can't like your own comment")
    me = await social.local_actor(db, user)
    me_uri = social.actor_uri(user.username)
    elsewhere = author.user_id is None and bool(comment.ap_id) and publish.published(user)
    existing = await db.scalar(
        select(CommentLike).where(
            CommentLike.comment_id == comment.id, CommentLike.actor_id == me.id
        )
    )
    if existing is not None:
        await db.delete(existing)
        await db.flush()
        send = None
        if elsewhere and existing.ap_id:
            like = {"id": existing.ap_id, "type": "Like", "actor": me_uri,
                    "object": comment.ap_id}  # fmt: skip
            send = {"@context": AS, "id": outbox.new_id(me_uri, "undo"), "type": "Undo",
                    "actor": me_uri, "object": like}  # fmt: skip
        return False, send, author
    ap_id = outbox.new_id(me_uri, "like") if elsewhere else None
    db.add(CommentLike(comment_id=comment.id, actor_id=me.id, ap_id=ap_id))
    await db.flush()
    if author.user_id:
        await notify(db, author.user_id, "comment_like", user,
                     activity_id=comment.activity_id, comment_id=comment.id)  # fmt: skip
    send = None
    if elsewhere:
        send = {"@context": AS, "id": ap_id, "type": "Like", "actor": me_uri,
                "object": comment.ap_id}  # fmt: skip
    return True, send, author


async def comment_like_counts(db: AsyncSession, comment_ids) -> dict[int, int]:
    ids = list(comment_ids)
    if not ids:
        return {}
    return dict(
        (
            await db.execute(
                select(CommentLike.comment_id, func.count(CommentLike.id))
                .where(CommentLike.comment_id.in_(ids))
                .group_by(CommentLike.comment_id)
            )
        ).all()
    )


# --- comments -------------------------------------------------------------------------


def comment_rule(activity: Activity, owner: User, viewer: User | None, acc) -> str | None:
    """None if this viewer may comment, otherwise why not (shown in place of the form)."""
    if viewer is None:
        return "Log in to comment"
    policy = activity.comment_policy
    if policy == "nobody":
        return "Comments are off"
    if acc.is_owner or policy == "everyone":
        return None
    if acc.follower:
        return None
    return f"Only people {owner.display_name} has accepted as followers can comment"


async def add_comment(
    db: AsyncSession,
    user: User,
    activity: Activity,
    owner: User,
    acc,
    body: str,
    reply_to: int | None = None,
) -> Comment:
    """The caller has checked can_see; this checks the comment policy and the reply."""
    why_not = comment_rule(activity, owner, user, acc)
    if why_not:
        raise InteractionError(why_not)
    from fedisport.domain import blocking

    if await blocking.blocks(db, owner.id, (await social.local_actor(db, user)).id):
        raise InteractionError("You can't comment here")
    body = body.strip().replace("\r\n", "\n")
    if not body:
        raise InteractionError("Write something first")
    if len(body) > MAX_COMMENT:
        raise InteractionError(f"Keep it under {MAX_COMMENT} characters")
    parent = None
    if reply_to is not None:
        parent = await db.get(Comment, reply_to)
        if (
            parent is None
            or parent.activity_id != activity.id
            or parent.deleted_at
            or not may_read(parent, await reach_of(db, user, owner))
        ):
            raise InteractionError("That comment isn't there any more")
    c = Comment(
        activity_id=activity.id,
        author_id=(await social.local_actor(db, user)).id,
        in_reply_to_id=parent.id if parent else None,
        body=body,
    )
    db.add(c)
    await db.flush()
    await notify(db, owner.id, "comment", user, activity_id=activity.id, comment_id=c.id)
    if parent is not None:
        parent_author = await db.scalar(select(Actor.user_id).where(Actor.id == parent.author_id))
        if parent_author and parent_author != owner.id:  # the owner was just told already
            await notify(db, parent_author, "reply", user, activity_id=activity.id, comment_id=c.id)
    return c


async def remove_comment(db: AsyncSession, user: User, comment: Comment, owner: User) -> None:
    """By its author, or by the activity's owner (their activity, their space)."""
    author = await db.scalar(select(Actor.user_id).where(Actor.id == comment.author_id))
    if user.id not in (author, owner.id):
        raise InteractionError("You can only remove your own comments")
    if comment.deleted_at is None:
        comment.deleted_at = datetime.now(UTC)
        comment.body = ""  # gone means gone, not hidden
        await db.flush()


@dataclass
class ThreadItem:
    id: int
    author: "social.Person | None"
    body: str
    when: datetime
    removed: bool
    replying_to: str | None  # the name, when a reply answers a reply
    can_remove: bool
    likes: int = 0
    liked: bool = False  # by the viewer
    can_like: bool = False
    can_report: bool = False


async def thread(db: AsyncSession, activity_id: int, viewer: User | None, owner: User):
    """[(top-level comment, [its replies, oldest first])]. Replies to replies stay in
    their top-level comment's list, with "replying to" naming whom they answer."""
    rows = (
        await db.execute(
            select(Comment, User, Actor)
            .join(Actor, Actor.id == Comment.author_id)
            .outerjoin(User, User.id == Actor.user_id)
            .where(Comment.activity_id == activity_id)
            .order_by(Comment.created_at, Comment.id)
        )
    ).all()
    reach = await reach_of(db, viewer, owner)
    from fedisport.domain import blocking

    # the owner's blocks hide comments for everyone; the viewer's blocks and mutes, for them
    hidden = {a for a, k in (await db.execute(select(PersonalBlock.actor_id, PersonalBlock.kind)
              .where(PersonalBlock.user_id == owner.id))).all() if k == "block"}  # fmt: skip
    if viewer is not None:  # (the owner too: muting someone hides them from you)
        hidden |= await blocking.hidden_from(db, viewer.id)
    rows = [
        r
        for r in rows
        if may_read(r[0], reach) and _not_limited(r[2], reach) and r[2].id not in hidden
    ]
    who = {c.id: social.person_of(actor, u) for c, u, actor in rows}
    counts = await comment_like_counts(db, who)
    liked: set[int] = set()
    if viewer is not None and who:
        mine = await db.scalar(select(Actor.id).where(Actor.user_id == viewer.id))
        liked = set(
            await db.scalars(
                select(CommentLike.comment_id).where(
                    CommentLike.actor_id == mine, CommentLike.comment_id.in_(list(who))
                )
            )
        )
    rows = [(c, u) for c, u, _ in rows]
    by_id = {c.id: (c, u) for c, u in rows}

    def root(c: Comment) -> int:
        seen = set()
        while c.in_reply_to_id and c.in_reply_to_id in by_id and c.id not in seen:
            seen.add(c.id)
            c = by_id[c.in_reply_to_id][0]
        return c.id

    def item(c: Comment, u: User | None) -> ThreadItem:
        parent = by_id.get(c.in_reply_to_id) if c.in_reply_to_id else None
        mine = viewer is not None and u is not None and u.id == viewer.id
        return ThreadItem(
            id=c.id,
            author=who[c.id],
            body=c.body,
            when=c.created_at,
            removed=c.deleted_at is not None,
            replying_to=(who[parent[0].id].name if parent and parent[0].in_reply_to_id else None),
            can_remove=c.deleted_at is None
            and viewer is not None
            and (mine or viewer.id == owner.id),
            likes=counts.get(c.id, 0),
            liked=c.id in liked,
            can_like=viewer is not None and not mine and c.deleted_at is None,
            can_report=viewer is not None and not mine and c.deleted_at is None,
        )

    tops: dict[int, tuple[ThreadItem, list[ThreadItem]]] = {}
    for c, u in rows:
        r = root(c)
        if r == c.id:
            tops[c.id] = (item(c, u), [])
        elif r in tops:
            tops[r][1].append(item(c, u))
    # a removed comment with nothing under it is just noise
    return [(top, replies) for top, replies in tops.values() if not (top.removed and not replies)]
