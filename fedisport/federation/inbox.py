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
from fedisport.federation import fetch, instance, lookup, remote, replies, signing
from fedisport.federation.fetch import FetchError
from fedisport.federation.signing import SignatureError

log = logging.getLogger(__name__)
KEY_REFRESH = timedelta(minutes=1)  # refetch a key that fails, at most this often


class InboxError(Exception):
    """A signed request we won't act on (wrong actor, malformed); answered with 400."""


def _first(value):
    return lookup._first(value)


async def _key_owner(db: AsyncSession, key_id: str, refresh: bool) -> Actor:
    """The remote actor that owns key_id, from cache unless refreshing."""
    uri = key_id.split("#", 1)[0]
    if lookup.is_ours((urlsplit(uri).hostname or "").lower()):
        raise SignatureError("a key on our own host")
    actor = await db.scalar(select(Actor).where(Actor.uri == uri, Actor.user_id.is_(None)))
    if actor is not None and actor.public_key_pem and not refresh:
        return actor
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
    db: AsyncSession, method: str, path: str, headers: dict[str, str], body: bytes
) -> Actor:
    """The remote actor whose key signed this request, or SignatureError."""
    fields = signing.parse(headers.get("signature", ""))
    host = lookup.our_host()
    actor = await _key_owner(db, fields["keyId"], refresh=False)
    try:
        signing.check(method, path, headers, body, actor.public_key_pem or "", host)
        return actor
    except SignatureError:
        if actor.fetched_at and datetime.now(UTC) - actor.fetched_at < KEY_REFRESH:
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
    if kind not in ("Create", "Update") or not isinstance(author_uri, str) or not oid:
        return False
    if isinstance(obj, dict) and obj.get("type") not in (None, "Note"):
        return False
    host = (urlsplit(oid).hostname or "").lower()
    if host != (urlsplit(author_uri).hostname or "").lower() or lookup.is_ours(host):
        return True
    sign = await instance.signer(db)
    try:
        doc, came_from = await fetch.get_json(oid, signer=sign)
        if (
            doc.get("id") != oid
            or doc.get("type") != "Note"
            or _first(doc.get("attributedTo")) != author_uri
            or (urlsplit(came_from).hostname or "").lower() != host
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


async def receive(db: AsyncSession, sender: Actor, activity: dict) -> None:
    if activity.get("actor") != sender.uri:
        if await receive_forwarded(db, sender, activity):
            return
        raise InboxError("activity actor isn't the signer")
    kind = activity.get("type")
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
    elif kind == "Undo":
        if isinstance(obj, dict) and obj.get("type") == "Follow":
            await social.receive_undo_follow(db, sender, obj)
        elif isinstance(obj, dict) and obj.get("type") == "Like":
            await replies.receive_undo_like(db, sender, obj)
        elif isinstance(obj, str) and not await replies.receive_undo_like(db, sender, obj):
            await social.receive_undo_follow(db, sender, {"id": obj})
    elif kind in ("Create", "Update") and isinstance(obj, dict) and obj.get("type") == "Note":
        handled, ours = await replies.receive_reply(db, sender, obj, update=kind == "Update")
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
    elif kind == "Update" and isinstance(obj, dict) and obj.get("id") == sender.uri:
        if obj.get("type") in lookup.ACTOR_TYPES:
            await lookup.remember(db, obj, sender.uri)
    else:
        log.debug("inbox: ignoring %s from %s", kind, sender.uri)
