"""Likes and comments that leave this server.

- A comment here on one of our activities goes to the servers in that conversation:
  those of the owner's followers when the activity was sent to them, and those of the
  people elsewhere who liked or commented on it (for a followers-only activity, only
  those who still follow). A reply to someone elsewhere mentions them, so their server
  tells them. Removing it sends Delete to the same servers.
- A workout from another Fedisport server keeps its thread on its own server: likes and
  comments from here are sent there, and we show what its /replies and /likes say.
  Only our own likes are kept here (for the button, and so Undo can name them).
"""

import asyncio
import logging
import re
from datetime import UTC, datetime
from html import escape
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.db.models import (
    Activity,
    Actor,
    Comment,
    Like,
    RemoteActivity,
    RemoteComment,
    RemoteLike,
    User,
)
from fedisport.domain import social
from fedisport.domain.interactions import MAX_COMMENT
from fedisport.federation import fetch, lookup, notes, publish
from fedisport.federation.fetch import FetchError
from fedisport.federation.publish import AS
from fedisport.federation.workout_note import CONTEXT

log = logging.getLogger(__name__)
AS_PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
THREAD_MAX = 200
POLICIES = ("everyone", "followers", "nobody")


def _iso(t) -> str | None:
    return t.isoformat().replace("+00:00", "Z") if t else None


def html(body: str, mention: Actor | None = None) -> str:
    """Plain text as HTML paragraphs, with an @mention first when it answers someone."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", body.strip()) if p.strip()]
    out = [escape(p).replace("\n", "<br>") for p in paras] or [""]
    if mention is not None:
        href = escape(lookup.profile_url(mention))
        out[0] = (
            f'<span class="h-card" translate="no"><a href="{href}" class="u-url mention">'
            f"@<span>{escape(mention.username)}</span></a></span> " + out[0]
        )
    return "".join(f"<p>{p}</p>" for p in out)


def _audience(vis: str, owner_uri: str, author_uri: str, extra: list[str]) -> tuple[list, list]:
    if vis == "public":
        to, cc = [AS_PUBLIC], [f"{author_uri}/followers", owner_uri, *extra]
    else:
        to, cc = [f"{owner_uri}/followers"], [owner_uri, *extra]
    cc = [x for i, x in enumerate(cc) if x not in cc[:i] and x != author_uri]
    return to, cc


async def _local_author(db: AsyncSession, c: Comment) -> User | None:
    actor = await db.get(Actor, c.author_id)
    return await db.get(User, actor.user_id) if actor and actor.user_id else None


async def comment_note(db: AsyncSession, c: Comment):
    """(Note, activity, owner, author) for a comment made here on an activity here, or
    None when it doesn't leave the server."""
    a = await db.get(Activity, c.activity_id)
    user = await _local_author(db, c)
    if a is None or user is None or c.deleted_at is not None or not publish.published(user):
        return None
    owner = await db.get(User, a.user_id)
    vis = notes.shared_visibility(a, owner)
    if vis is None:
        return None
    parent = await db.get(Comment, c.in_reply_to_id) if c.in_reply_to_id else None
    parent_author = await db.get(Actor, parent.author_id) if parent else None
    mention = (
        parent_author
        if parent_author and parent_author.user_id is None and parent.deleted_at is None
        else None
    )
    me, owner_uri = social.actor_uri(user.username), social.actor_uri(owner.username)
    to, cc = _audience(vis, owner_uri, me, [mention.uri] if mention else [])
    n = {
        "@context": AS,
        "id": notes.comment_id(c),
        "type": "Note",
        "attributedTo": me,
        "inReplyTo": notes.comment_id(parent) if parent else notes.note_id(a),
        "published": _iso(c.created_at),
        "url": f"{notes.note_id(a)}#comment-{c.id}",
        "to": to,
        "cc": cc,
        "content": html(c.body, mention),
        "tag": [],
    }
    if mention:
        n["tag"].append(
            {
                "type": "Mention",
                "href": mention.uri,
                "name": f"@{mention.username}@{mention.domain}",
            }
        )
    return n, a, owner, user


async def inboxes(db: AsyncSession, a: Activity, owner: User) -> list[str]:
    """The servers in an activity's conversation (one inbox per server when offered)."""
    out = set(await notes.follower_inboxes(db, owner)) if a.federated_visibility else set()
    involved = await db.scalars(
        select(Actor).where(
            Actor.user_id.is_(None),
            or_(
                Actor.id.in_(select(Comment.author_id).where(Comment.activity_id == a.id)),
                Actor.id.in_(select(Like.actor_id).where(Like.activity_id == a.id)),
            ),
        )
    )
    for actor in involved:
        if await notes.may_fetch(db, a, owner, actor):
            out.add(actor.shared_inbox or actor.inbox)
    return sorted(i for i in out if i)


def _audience_of(activity: dict) -> set[str]:
    out: set[str] = set()
    for doc in (activity, activity.get("object")):
        if isinstance(doc, dict):
            for key in ("to", "cc"):
                v = doc.get(key)
                out |= {x for x in (v if isinstance(v, list) else [v]) if isinstance(x, str)}
    return out


async def forward(db: AsyncSession, activity_id: int, activity: dict, sender: Actor) -> int:
    """Inbox forwarding (ActivityPub 7.1.2): a reply to one of our activities, as its
    author's server sent it, passed on to the other servers in the conversation. Only
    when it's public or addressed to the owner's followers: we never widen who sees it."""
    from fedisport import jobs
    from fedisport.federation.remote import PUBLIC

    a = await db.get(Activity, activity_id)
    owner = await db.get(User, a.user_id) if a else None
    if owner is None or notes.shared_visibility(a, owner) is None:
        return 0
    audience = _audience_of(activity)
    if not (audience & PUBLIC or f"{social.actor_uri(owner.username)}/followers" in audience):
        return 0
    theirs = {sender.inbox, sender.shared_inbox}
    targets = [i for i in await inboxes(db, a, owner) if i not in theirs]
    for inbox in targets:
        await jobs.enqueue_delivery(inbox, activity, owner.id)
    return len(targets)


async def send_comment(db: AsyncSession, comment_id: int) -> int:
    from fedisport import jobs

    c = await db.get(Comment, comment_id)
    built = await comment_note(db, c) if c else None
    if built is None:
        return 0
    n, a, owner, user = built
    targets = set(await inboxes(db, a, owner))
    if AS_PUBLIC in n["to"] and user.id != owner.id:  # addressed to their followers too
        targets |= set(await notes.follower_inboxes(db, user))
    for inbox in sorted(targets):
        await jobs.enqueue_delivery(inbox, notes.create(n), user.id)
    return len(targets)


async def send_uncomment(db: AsyncSession, comment_id: int) -> int:
    from fedisport import jobs

    c = await db.get(Comment, comment_id)
    if c is None or c.deleted_at is None:
        return 0
    user = await _local_author(db, c)
    a = await db.get(Activity, c.activity_id)
    if user is None or a is None or not publish.published(user):
        return 0
    owner = await db.get(User, a.user_id)
    me, cid = social.actor_uri(user.username), notes.comment_id(c)
    vis = notes.shared_visibility(a, owner) or a.federated_visibility or "followers"
    to, cc = _audience(vis, social.actor_uri(owner.username), me, [])
    activity = {
        "@context": AS,
        "id": f"{cid}#delete",
        "type": "Delete",
        "actor": me,
        "to": to,
        "cc": cc,
        "object": {"id": cid, "type": "Tombstone"},
    }
    targets = await inboxes(db, a, owner)
    for inbox in targets:
        await jobs.enqueue_delivery(inbox, activity, user.id)
    return len(targets)


# --- our activities' threads, for other servers ----------------------------------------


def _person(actor: Actor, user: User | None) -> dict:
    if user is not None:
        return {"id": social.actor_uri(user.username), "type": "Person",
                "name": user.display_name, "preferredUsername": user.username,
                "url": f"{get_settings().public_url}/@{user.username}"}  # fmt: skip
    return {"id": actor.uri, "type": "Person", "name": actor.display_name or actor.username,
            "preferredUsername": actor.username, "url": lookup.profile_url(actor)}  # fmt: skip


async def replies_collection(db: AsyncSession, a: Activity) -> dict:
    """Comments that are still there, oldest first (people here who aren't visible to
    other servers are left out)."""
    rows = (
        await db.execute(
            select(Comment, Actor, User)
            .join(Actor, Actor.id == Comment.author_id)
            .outerjoin(User, User.id == Actor.user_id)
            .where(
                Comment.activity_id == a.id,
                Comment.deleted_at.is_(None),
                Comment.audience.is_(None),  # the rest is for whom it was addressed to
            )
            .order_by(Comment.created_at, Comment.id)
            .limit(THREAD_MAX)
        )
    ).all()
    by_id = {c.id: c for c, _, _ in rows}
    from fedisport.domain.interactions import comment_like_counts

    counts = await comment_like_counts(db, by_id)
    likers: dict[int, list[str]] = {}
    if by_id:
        from fedisport.db.models import CommentLike

        for cid, uri, username in (
            await db.execute(
                select(CommentLike.comment_id, Actor.uri, User.username)
                .join(Actor, Actor.id == CommentLike.actor_id)
                .outerjoin(User, User.id == Actor.user_id)
                .where(CommentLike.comment_id.in_(list(by_id)))
                .order_by(CommentLike.created_at)
            )
        ).all():
            likers.setdefault(cid, []).append(social.actor_uri(username) if username else uri)
    items = []
    for c, actor, user in rows:
        if user is not None and not publish.published(user):
            continue
        parent = None
        if c.in_reply_to_id:
            parent = by_id.get(c.in_reply_to_id) or await db.get(Comment, c.in_reply_to_id)
        items.append(
            {
                "id": notes.comment_id(c),
                "type": "Note",
                "attributedTo": _person(actor, user),
                "inReplyTo": notes.comment_id(parent) if parent else notes.note_id(a),
                "published": _iso(c.created_at),
                "content": html(c.body),
                # who: so another server can show its own people whether they liked it
                "likes": {
                    "type": "Collection",
                    "totalItems": counts.get(c.id, 0),
                    "items": likers.get(c.id, [])[:100],
                },  # fmt: skip
            }
        )
    return {
        "@context": CONTEXT,
        "id": f"{notes.note_id(a)}/replies",
        "type": "OrderedCollection",
        "totalItems": len(items),
        "commentPolicy": a.comment_policy,
        "orderedItems": items,
    }


async def likes_collection(db: AsyncSession, a: Activity) -> dict:
    rows = (
        await db.execute(
            select(Actor, User)
            .join(Like, Like.actor_id == Actor.id)
            .outerjoin(User, User.id == Actor.user_id)
            .where(Like.activity_id == a.id)
            .order_by(Like.created_at)
        )
    ).all()
    return {
        "@context": AS,
        "id": f"{notes.note_id(a)}/likes",
        "type": "OrderedCollection",
        "totalItems": len(rows),
        "orderedItems": [
            _person(actor, user) for actor, user in rows if user is None or publish.published(user)
        ],
    }


# --- workouts from other Fedisport servers ---------------------------------------------


def interactive(ra: RemoteActivity) -> bool:
    """Its server tells us where its thread is (an older Fedisport doesn't)."""
    return bool((ra.data or {}).get("replies"))


def _items(doc: dict) -> list:
    if not isinstance(doc, dict):
        return []
    items = doc.get("orderedItems") or doc.get("items")
    first = doc.get("first")
    if not items and isinstance(first, dict):
        items = first.get("orderedItems") or first.get("items")
    return items if isinstance(items, list) else []


def _who(obj, mine: str) -> SimpleNamespace:
    if not isinstance(obj, dict):
        obj = {"id": obj}
    uri = obj.get("id") if isinstance(obj.get("id"), str) else ""
    host = (urlsplit(uri).hostname or "").lower()
    user = obj.get("preferredUsername") if isinstance(obj.get("preferredUsername"), str) else ""
    name = lookup._text(obj.get("name"), 80) or user or host or "Someone"
    if user and lookup.is_ours(host):
        handle, href = f"@{user}", f"/@{user}"
    elif user:
        handle, href = f"@{user}@{host}", f"/@{user}@{host}"
    else:
        handle, href = host, None
    return SimpleNamespace(
        uri=uri, name=name, handle=handle, href=href, mine=uri == mine, remote_avatar=None
    )


async def _pictures(db: AsyncSession, people: list) -> None:
    """Pictures for the people in a thread that this server knows (people here, and
    people elsewhere we've met), through the same proxy as everywhere else."""
    from fedisport.domain.avatars import avatar_url

    uris = {p.uri for p in people if p.uri}
    if not uris:
        return
    rows = (
        await db.execute(
            select(Actor, User).outerjoin(User, User.id == Actor.user_id).where(Actor.uri.in_(uris))
        )
    ).all()
    found = {a.uri: avatar_url(u) if u is not None else a.remote_avatar for a, u in rows}
    for p in people:
        p.remote_avatar = found.get(p.uri)


async def remote_thread(ra: RemoteActivity, me_uri: str, signer, db=None) -> dict:
    """What ra's server says about its likes and comments, ready for the page."""
    from fedisport.federation.remote import _time
    from fedisport.federation.replies import strip_mentions

    data = ra.data or {}

    async def get(url):
        if not isinstance(url, str):
            return None
        try:
            return (await fetch.get_json(url, signer=signer))[0]
        except FetchError as e:
            log.info("thread of %s: %s", ra.ap_id, e)
            return False

    replies, likes = await asyncio.gather(get(data.get("replies")), get(data.get("likes")))
    rows = []
    for it in _items(replies)[:THREAD_MAX]:
        if not isinstance(it, dict) or not isinstance(it.get("id"), str):
            continue
        body = strip_mentions(lookup._text(it.get("content"), MAX_COMMENT + 200))
        if not body:
            continue
        likes = it.get("likes")
        n = likes.get("totalItems") if isinstance(likes, dict) else None
        who = likes.get("items") if isinstance(likes, dict) else None
        liked = isinstance(who, list) and me_uri in who
        rows.append(
            SimpleNamespace(
                id=it["id"],
                parent=lookup._first(it.get("inReplyTo")),
                author=_who(it.get("attributedTo"), me_uri),
                body=body,
                when=_time(it.get("published")),
                replying_to=None,
                likes=n if isinstance(n, int) and n > 0 else 0,
                liked=liked,
            )
        )
    by_id = {r.id: r for r in rows}

    def root(r):
        seen = set()
        while r.parent in by_id and r.id not in seen:
            seen.add(r.id)
            r = by_id[r.parent]
        return r.id

    tops: dict[str, tuple] = {}
    for r in rows:
        top = root(r)
        if top == r.id:
            tops[r.id] = (r, [])
        elif top in tops:
            parent = by_id[r.parent]
            if parent.id != top:
                r.replying_to = parent.author.name
            tops[top][1].append(r)
    people = [_who(p, me_uri) for p in _items(likes)] if likes else []
    if db is not None:
        await _pictures(db, [r.author for r in rows] + people)
    total = likes.get("totalItems") if isinstance(likes, dict) else None
    policy = (replies or {}).get("commentPolicy") if isinstance(replies, dict) else None
    return {
        "ok": replies is not False and likes is not False,
        "thread": list(tops.values()),
        "like_people": [p for p in people if not p.mine],
        "like_total": total if isinstance(total, int) and total >= 0 else len(people),
        "policy": policy if policy in POLICIES else data.get("commentPolicy"),
    }


def _note_id(me_uri: str) -> str:
    return f"{me_uri}/notes/{uuid4().hex}"


async def toggle_remote_like(db: AsyncSession, me: User, ra: RemoteActivity) -> tuple[dict, bool]:
    """(the Like or Undo to send, liked now)."""
    from fedisport.federation import outbox

    me_uri = social.actor_uri(me.username)
    row = await db.scalar(
        select(RemoteLike).where(
            RemoteLike.remote_activity_id == ra.id, RemoteLike.user_id == me.id
        )
    )
    if row is not None:
        await db.delete(row)
        await db.flush()
        return {
            "@context": AS, "id": outbox.new_id(me_uri, "undo"), "type": "Undo", "actor": me_uri,
            "object": {"id": row.ap_id, "type": "Like", "actor": me_uri, "object": ra.ap_id},
        }, False  # fmt: skip
    ap_id = outbox.new_id(me_uri, "like")
    db.add(RemoteLike(remote_activity_id=ra.id, user_id=me.id, ap_id=ap_id))
    await db.flush()
    return {"@context": AS, "id": ap_id, "type": "Like", "actor": me_uri, "object": ra.ap_id}, True


def remote_comment(
    me: User,
    ra: RemoteActivity,
    author: Actor,
    body: str,
    reply_to,
    mention: Actor | None = None,
    note_id: str | None = None,
    published=None,
) -> dict:
    """A Create of our comment on ra (or on a comment in its thread). mention: whom a
    reply answers, when they're on yet another server (their server gets it too)."""
    me_uri = social.actor_uri(me.username)
    if ra.visibility == "public":
        to, cc = [AS_PUBLIC], [f"{me_uri}/followers", author.uri]
    else:
        # the workout's audience: its owner's followers (whom its server may forward to)
        followers = (author.data or {}).get("followers") or f"{author.uri}/followers"
        to, cc = [author.uri], [followers]
    if mention is not None and mention.uri not in to + cc:
        cc.append(mention.uri)
    target = reply_to if isinstance(reply_to, str) and reply_to.startswith("https://") else None
    n = {
        "@context": AS,
        "id": note_id or _note_id(me_uri),
        "type": "Note",
        "attributedTo": me_uri,
        "inReplyTo": target or ra.ap_id,
        "published": _iso(published or datetime.now(UTC)),
        "to": to,
        "cc": cc,
        "content": html(body, mention),
        "tag": [],
        "_body": body,
    }
    if mention is not None:
        n["tag"].append(
            {
                "type": "Mention",
                "href": mention.uri,
                "name": f"@{mention.username}@{mention.domain}",
            }
        )
    return notes.create(n)


def remote_uncomment(me: User, author: Actor, note_id: str) -> dict | None:
    me_uri = social.actor_uri(me.username)
    if not note_id.startswith(f"{me_uri}/notes/"):
        return None
    return {
        "@context": AS,
        "id": f"{note_id}#delete",
        "type": "Delete",
        "actor": me_uri,
        "to": [author.uri],
        "object": {"id": note_id, "type": "Tombstone"},
    }


async def send_now(inbox: str, activity: dict, me: User) -> bool:
    """POST it while the person waits (so the thread shows it at once); queued for retry
    if their server doesn't answer."""
    from fedisport import jobs
    from fedisport.federation import outbox

    try:
        await fetch.post_activity(inbox, activity, outbox.user_signer(me))
        return True
    except FetchError as e:
        log.info("to %s: %s (queued)", inbox, e)
        await jobs.enqueue_delivery(inbox, activity, me.id)
        return False


async def keep_remote_comment(db: AsyncSession, me: User, ra: RemoteActivity, create: dict):
    n = create["object"]
    db.add(RemoteComment(remote_activity_id=ra.id, user_id=me.id, ap_id=n["id"],
                         in_reply_to=n["inReplyTo"], body=n["_body"]))  # fmt: skip
    del n["_body"]
    await db.flush()


async def forget_remote_comment(db: AsyncSession, me: User, note_id: str) -> None:
    c = await db.scalar(
        select(RemoteComment).where(RemoteComment.ap_id == note_id, RemoteComment.user_id == me.id)
    )
    if c is not None and c.deleted_at is None:
        c.deleted_at = datetime.now(UTC)
        c.body = ""
        await db.flush()


async def remote_comment_note(db: AsyncSession, c: RemoteComment) -> dict | None:
    """Our comment on a workout elsewhere, as served at its id (public workouts only:
    a followers-only thread is its server's to show)."""
    ra = await db.get(RemoteActivity, c.remote_activity_id)
    me = await db.get(User, c.user_id)
    author = await db.get(Actor, ra.actor_id) if ra else None
    if ra is None or me is None or author is None or ra.visibility != "public":
        return None
    n = remote_comment(me, ra, author, c.body, c.in_reply_to, None, c.ap_id, c.created_at)["object"]
    n.pop("_body", None)
    return {"@context": AS, **n}


async def remote_comment_for(db: AsyncSession, url) -> RemoteComment | None:
    if not isinstance(url, str):
        return None
    return await db.scalar(
        select(RemoteComment).where(RemoteComment.ap_id == url, RemoteComment.deleted_at.is_(None))
    )


def remote_comment_like(me: User, note_id: str, on: bool) -> dict:
    """A Like of a comment in a thread elsewhere, or (on: liked already) its Undo, which
    names the like by what it liked: we don't keep these here, the thread's server does."""
    from fedisport.federation import outbox

    me_uri = social.actor_uri(me.username)
    like = {"type": "Like", "actor": me_uri, "object": note_id}
    if not on:
        return {"@context": AS, "id": outbox.new_id(me_uri, "like"), **like}
    return {"@context": AS, "id": outbox.new_id(me_uri, "undo"), "type": "Undo",
            "actor": me_uri, "object": like}  # fmt: skip
