"""What other servers send us: who it's from (the signature decides, not the body), and
what to do about it. For now: follows and their answers, unfollows, account deletions
and profile updates. Anything else is accepted and dropped.
"""

import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Actor
from fedisport.domain import social
from fedisport.federation import fetch, instance, lookup, ratelimit, remote, replies, signing
from fedisport.federation.fetch import FetchError
from fedisport.federation.signing import SignatureError

log = logging.getLogger(__name__)
KEY_REFRESH = timedelta(minutes=1)  # refetch a key that fails, at most this often


class InboxError(Exception):
    """A signed request we won't act on (wrong actor, malformed); answered with 400."""


class Throttled(Exception):
    """Too much, too fast: answered with 429, and the sender tries again later."""

    def __init__(self, wait: float):
        super().__init__(f"retry in {wait:.0f}s")
        self.wait = wait


_limits: dict[str, ratelimit.Bucket] = {}


def limit(name: str) -> ratelimit.Bucket:
    """The process's buckets: "inbox" per client address, "keys" per server."""
    if name not in _limits:
        from fedisport.config import get_settings

        s = get_settings()
        per = s.inbox_per_minute if name == "inbox" else s.key_fetches_per_minute
        _limits[name] = ratelimit.Bucket(per, per)
    return _limits[name]


def blocked(*uris) -> bool:
    """Does any of these (actor, key id) belong to a suspended server?"""
    from fedisport.domain import blocks

    return any(isinstance(u, str) and blocks.suspended(u) for u in uris)


def check_not_blocked(key_id) -> None:
    if blocked(key_id):
        raise SignatureError("a suspended server")


def _first(value):
    return lookup._first(value)


class UnknownKey(SignatureError):
    """A key we haven't seen, and weren't asked to go and fetch."""


async def _key_owner(db: AsyncSession, key_id: str, refresh: bool,
                     known_only: bool = False) -> Actor:  # fmt: skip
    """The remote actor that owns key_id, from cache unless refreshing; known_only: never
    fetched (a public object needs no proof, and a boost brings dozens of servers at
    once: a fetch each would hold a database connection for seconds)."""
    uri = key_id.split("#", 1)[0]
    if lookup.is_ours((urlsplit(uri).hostname or "").lower()):
        raise SignatureError("a key on our own host")
    actor = await db.scalar(select(Actor).where(Actor.uri == uri, Actor.user_id.is_(None)))
    if actor is not None and actor.public_key_pem and not refresh:
        return actor
    if known_only:
        raise UnknownKey(f"{uri} isn't known here")
    if wait := limit("keys").take((urlsplit(uri).hostname or "").lower()):
        raise Throttled(wait)  # a burst of keys we don't know: not a fetch each
    sign = await instance.signer(db)
    try:
        doc, came_from = await fetch.get_json(uri, signer=sign)
        if doc.get("type") not in lookup.ACTOR_TYPES and doc.get("owner"):
            doc, came_from = await fetch.get_json(str(doc["owner"]), signer=sign)
        doc, actor_id = await lookup._actor_doc(came_from, doc, came_from, sign)
    except FetchError as e:
        raise SignatureError(f"can't fetch {uri}: {e}") from None
    keys = doc.get("publicKey")
    keys = keys if isinstance(keys, list) else [keys]
    if not any(isinstance(k, dict) and k.get("id") == key_id for k in keys):
        raise SignatureError(f"{actor_id} doesn't list key {key_id}")
    try:
        actor = await lookup.remember(db, doc, actor_id)
    except FetchError as e:
        raise SignatureError(f"unusable actor {actor_id}: {e}") from None
    match = next(k for k in keys if isinstance(k, dict) and k.get("id") == key_id)
    actor.public_key_pem = match.get("publicKeyPem") or actor.public_key_pem
    await db.flush()
    return actor


async def verify(
    db: AsyncSession,
    method: str,
    path: str,
    headers: dict[str, str],
    body: bytes,
    known_only: bool = False,
) -> Actor:
    """The remote actor whose key signed this request, or SignatureError. known_only:
    only actors already known here, never a fetch (UnknownKey otherwise)."""
    fields = signing.parse(headers.get("signature", ""))
    host = lookup.our_host()
    actor = await _key_owner(db, fields["keyId"], refresh=False, known_only=known_only)
    try:
        signing.check(method, path, headers, body, actor.public_key_pem or "", host)
        return actor
    except SignatureError:
        if known_only or (actor.fetched_at
                          and datetime.now(UTC) - actor.fetched_at < KEY_REFRESH):  # fmt: skip
            raise
    actor = await _key_owner(db, fields["keyId"], refresh=True)  # they may have a new key
    signing.check(method, path, headers, body, actor.public_key_pem or "", host)
    return actor


def is_self_delete(activity: dict) -> bool:
    return activity.get("type") == "Delete" and _first(activity.get("object")) == activity.get(
        "actor"
    )


async def known_actor(db: AsyncSession, uri: str) -> bool:
    return bool(await db.scalar(select(Actor.id).where(Actor.uri == uri, Actor.user_id.is_(None))))


async def receive_forwarded(db: AsyncSession, forwarder: Actor, activity: dict) -> bool:
    """A reply forwarded by another server in the conversation (signed by them, not its
    author). We believe only what the author's own server says: the post is fetched from
    there. Never forwarded again. False if it isn't something we take forwarded."""
    kind, obj = activity.get("type"), activity.get("object")
    author_uri, oid = activity.get("actor"), _first(obj)
    if kind in ("Like", "Undo"):
        return await _forwarded_like(db, forwarder, activity)
    if kind not in ("Create", "Update") or not isinstance(author_uri, str) or not oid:
        return False
    if isinstance(obj, dict) and obj.get("type") not in (None, "Note"):
        return False
    host = (urlsplit(oid).hostname or "").lower()
    if host != (urlsplit(author_uri).hostname or "").lower() or lookup.is_ours(host):
        return True
    sign = await instance.signer(db)
    try:
        if await _vouched(db, forwarder, obj, author_uri):
            doc = obj  # a reply to the forwarder's own comment: it got it, signed
        else:
            doc, came_from = await fetch.get_json(oid, signer=sign)
            if (urlsplit(came_from).hostname or "").lower() != host:
                return True
        if (
            doc.get("id") != oid
            or doc.get("type") != "Note"
            or _first(doc.get("attributedTo")) != author_uri
        ):
            return True
        author = await db.scalar(
            select(Actor).where(Actor.uri == author_uri, Actor.user_id.is_(None))
        )
        if author is None:
            adoc, uri = await lookup._actor_doc(author_uri, signer=sign)
            author = await lookup.remember(db, adoc, uri)
    except FetchError as e:
        log.info("forwarded %s from %s: %s", oid, forwarder.uri, e)
        return True
    await replies.receive_reply(db, author, doc, update=kind == "Update")
    return True


async def _vouched(db: AsyncSession, forwarder: Actor, obj, author_uri: str) -> bool:
    """Is obj (embedded) a reply to a comment in one of our threads that is from the
    forwarder's server? Then that server received it, signed by its author, and may pass
    it on: a followers-only reply can't be fetched from its author's server to check."""
    from fedisport.db.models import Comment

    if not isinstance(obj, dict) or _first(obj.get("attributedTo")) != author_uri:
        return False
    target = _first(obj.get("inReplyTo"))
    c = await db.scalar(select(Comment).where(Comment.ap_id == target)) if target else None
    fwd = (urlsplit(forwarder.uri).hostname or "").lower()
    return c is not None and (urlsplit(c.ap_id).hostname or "").lower() == fwd


async def _forwarded_like(db: AsyncSession, forwarder: Actor, activity: dict) -> bool:
    """A like (or its undo) of a comment in one of our threads, forwarded by the server
    the comment is from: it got the like (Mastodon sends likes to the author only), and
    only it may vouch for likes of its own comment. False if it isn't such a thing."""
    from fedisport.db.models import Comment

    kind, liker_uri = activity.get("type"), activity.get("actor")
    like = activity if kind == "Like" else activity.get("object")
    if not isinstance(like, dict) or like.get("type") != "Like" or not isinstance(liker_uri, str):
        return False
    if like.get("actor") not in (None, liker_uri):
        return True
    target = _first(like.get("object"))
    c = await db.scalar(select(Comment).where(Comment.ap_id == target)) if target else None
    fwd_host = (urlsplit(forwarder.uri).hostname or "").lower()
    if c is None or (urlsplit(c.ap_id).hostname or "").lower() != fwd_host:
        return True
    liker = await db.scalar(select(Actor).where(Actor.uri == liker_uri, Actor.user_id.is_(None)))
    if liker is None:
        try:
            sign = await instance.signer(db)
            adoc, uri = await lookup._actor_doc(liker_uri, signer=sign)
            liker = await lookup.remember(db, adoc, uri)
        except FetchError as e:
            log.info("forwarded like by %s: %s", liker_uri, e)
            return True
    if kind == "Like":
        await replies.receive_like(db, liker, like if like is activity else activity)
    else:
        await replies.receive_undo_like(db, liker, like)
    return True


async def receive(db: AsyncSession, sender: Actor, activity: dict) -> None:
    obj = activity.get("object")
    log.info(
        "inbox: %s %s from %s%s",
        activity.get("type"),
        activity.get("id"),
        sender.uri,
        f" (object {obj.get('type')} {obj.get('id')}, in reply to {obj.get('inReplyTo')})"
        if isinstance(obj, dict)
        else f" (object {obj})",
    )
    if sender.suspended_at is not None:
        log.info("inbox: dropped %s from suspended %s", activity.get("type"), sender.uri)
        return
    if activity.get("actor") != sender.uri:
        if await receive_forwarded(db, sender, activity):
            return
        raise InboxError("activity actor isn't the signer")
    kind = activity.get("type")
    if kind == "Flag":
        from fedisport.domain import reports

        r = await reports.receive_flag(db, sender, activity)
        log.info(
            "inbox: report from %s about %s", sender.domain, r.target_label if r else "nothing here"
        )
        return
    obj = activity.get("object")
    if kind == "Follow":
        await social.receive_follow(db, sender, _first(obj), activity.get("id"))
    elif kind in ("Accept", "Reject"):
        follow = obj if isinstance(obj, dict) else {"id": obj}
        if follow.get("type") not in (None, "Follow"):
            return
        follower_id = await social.receive_answer(db, sender, kind, follow)
        if follower_id and sender.is_fedisport:  # just accepted: catch up on their workouts
            from fedisport import jobs

            await jobs.enqueue_backfill(sender.id, follower_id)
    elif kind == "Like":
        await replies.receive_like(db, sender, activity)
    elif kind == "Announce":
        await replies.receive_boost(db, sender, activity)
    elif kind == "Undo":
        if isinstance(obj, dict) and obj.get("type") == "Follow":
            await social.receive_undo_follow(db, sender, obj)
        elif isinstance(obj, dict) and obj.get("type") == "Like":
            await replies.receive_undo_like(db, sender, obj)
        elif isinstance(obj, dict) and obj.get("type") == "Announce":
            await replies.receive_undo_boost(db, sender, obj)
        elif (
            isinstance(obj, str)
            and not await replies.receive_undo_like(db, sender, obj)
            and not await replies.receive_undo_boost(db, sender, obj)
        ):
            await social.receive_undo_follow(db, sender, {"id": obj})
    elif kind in ("Create", "Update") and isinstance(obj, dict) and obj.get("type") == "Note":
        handled, ours = await replies.receive_reply(
            db, sender, obj, update=kind == "Update", activity=activity
        )
        if ours:
            from fedisport.federation import conversation

            await conversation.forward(db, ours, activity, sender)
        elif not handled:
            await remote.receive_note(db, sender, obj)
    elif kind == "Delete" and is_self_delete(activity):
        await db.execute(delete(Actor).where(Actor.id == sender.id))
    elif kind == "Delete":
        await remote.remove(db, sender, _first(obj))
        ours = await replies.remove_comment(db, sender, _first(obj))
        if ours:
            from fedisport.federation import conversation

            await conversation.forward(db, ours, activity, sender)
    elif kind == "Block":
        target = await social.local_user_for_uri(db, _first(obj))
        if target is not None:
            me = await social.local_actor(db, target)
            from sqlalchemy import or_

            from fedisport.db.models import Follow

            await db.execute(
                delete(Follow).where(
                    or_(
                        (Follow.follower_id == me.id) & (Follow.followed_id == sender.id),
                        (Follow.follower_id == sender.id) & (Follow.followed_id == me.id),
                    )
                )
            )
            log.info("inbox: %s blocked %s: follows between them ended", sender.uri, me.uri)
    elif kind == "Move":
        from fedisport.domain import moves
        from fedisport.federation import instance

        n = await moves.receive_move(db, sender, activity, await instance.signer(db))
        log.info("inbox: %s moved to %s; %s follows here moved", sender.uri,
                 activity.get("target"), n)  # fmt: skip
    elif kind == "Update" and isinstance(obj, dict) and obj.get("id") == sender.uri:
        if obj.get("type") in lookup.ACTOR_TYPES:
            await lookup.remember(db, obj, sender.uri)
    else:
        log.debug("inbox: ignoring %s from %s", kind, sender.uri)
