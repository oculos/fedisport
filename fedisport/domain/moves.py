"""Moving accounts (ActivityPub Move, as Mastodon does it).

Two accounts are the same person when the new one lists the old one in `alsoKnownAs`
(an alias). Then the old one sets `movedTo` and sends `Move` to its followers, whose
servers check both sides and move the follow over. Here that means:

- aliases: accounts elsewhere that someone here says are also them (moving in);
- moving out: point at the new account, which must list this one, and tell followers;
- receiving a Move: follows from people here move to the new account.

Activities don't travel with a Move; the export and import carry them.
"""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Actor, Follow, Notification, User
from fedisport.domain import social
from fedisport.federation import lookup
from fedisport.federation.fetch import FetchError

MAX_ALIASES = 5
AS = "https://www.w3.org/ns/activitystreams"


class MoveError(Exception):
    """Shown to the user as is."""


def uris(value) -> list[str]:
    """alsoKnownAs as a list, whichever way a server wrote it."""
    items = value if isinstance(value, list) else [value]
    return [v for v in items if isinstance(v, str)]


async def fresh(db: AsyncSession, text: str, signer=None) -> Actor:
    """An account by handle or URL, fetched now (not from the cache): a move depends on
    what its document says at this moment."""
    q = lookup.parse(text)
    try:
        if q.kind == "acct":
            if lookup.is_ours(q.domain):
                actor = await db.scalar(
                    select(Actor).where(Actor.username == q.value, Actor.user_id.is_not(None))
                )
                if actor is None:
                    raise MoveError("There's no such account here")
                return actor
            href = await lookup._webfinger(q.value, q.domain, signer)
            doc, uri = await lookup._actor_doc(href, signer=signer)
        elif q.kind == "url":
            local = await social.local_user_for_uri(db, q.value)
            if local is not None:
                return await social.local_actor(db, local)
            doc, uri = await lookup._actor_doc(q.value, signer=signer)
        else:
            raise MoveError("Give the account as @name@server or as a link to its profile")
    except FetchError as exc:
        raise MoveError(str(exc)) from exc
    return await lookup.remember(db, doc, uri)


def _aliases_of(actor: Actor, user: User | None) -> list[str]:
    if user is not None:  # one of ours
        return list(user.also_known_as or [])
    return uris((actor.data or {}).get("alsoKnownAs"))


# --- aliases (moving in) -------------------------------------------------------------------


async def add_alias(db: AsyncSession, user: User, text: str, signer=None) -> Actor:
    actor = await fresh(db, text, signer)
    if actor.user_id == user.id:
        raise MoveError("That's this account")
    known = list(user.also_known_as or [])
    if actor.uri not in known:
        if len(known) >= MAX_ALIASES:
            raise MoveError(f"Up to {MAX_ALIASES} old accounts")
        user.also_known_as = [*known, actor.uri]
    await db.flush()
    return actor


async def remove_alias(db: AsyncSession, user: User, uri: str) -> None:
    user.also_known_as = [u for u in (user.also_known_as or []) if u != uri]
    await db.flush()


# --- moving out ----------------------------------------------------------------------------


def move_activity(old: str, new: str) -> dict:
    from fedisport.federation import outbox

    return {"@context": AS, "id": outbox.new_id(old, "moves"), "type": "Move", "actor": old,
            "object": old, "target": new, "to": [f"{old}/followers"]}  # fmt: skip


async def move_out(db: AsyncSession, user: User, text: str, signer=None) -> tuple[Actor, int]:
    """Point this account at its new home and tell its followers' servers. The new
    account has to list this one as an alias first: that's the proof it's the same
    person. Returns (the new account, how many servers were told)."""
    from fedisport import jobs
    from fedisport.federation import notes

    me = social.actor_uri(user.username)
    target = await fresh(db, text, signer)
    if target.user_id == user.id:
        raise MoveError("That's this account")
    target_user = await db.get(User, target.user_id) if target.user_id else None
    if me not in _aliases_of(target, target_user):
        raise MoveError(
            "First add this account as an alias on the new one (on Mastodon: Preferences → "
            "Account → Moving from a different account), then try again"
        )
    user.moved_to, user.moved_at = target.uri, datetime.now(UTC)
    await db.flush()
    activity = move_activity(me, target.uri)
    inboxes = await notes.follower_inboxes(db, user)
    for inbox in inboxes:
        await jobs.enqueue_delivery(inbox, activity, user.id)
    old = await social.local_actor(db, user)
    await follows_move(db, old, target, target_user)  # people on this server, here and now
    return target, len(inboxes)


async def cancel_move(db: AsyncSession, user: User) -> None:
    """The profile is no longer marked as moved. Followers already moved stay moved."""
    user.moved_to = user.moved_at = None
    await db.flush()


# --- receiving a Move ----------------------------------------------------------------------


async def receive_move(db: AsyncSession, sender: Actor, activity: dict, signer=None) -> int:
    """Someone elsewhere moved. Checked from both ends before anything changes: the new
    account names the old one as an alias, and the old one now points at the new one.
    Returns how many follows here moved."""
    old_uri = lookup._first(activity.get("object"))
    new_uri = lookup._first(activity.get("target"))
    if old_uri != sender.uri or not isinstance(new_uri, str) or new_uri == sender.uri:
        return 0
    target = await fresh(db, new_uri, signer)
    target_user = await db.get(User, target.user_id) if target.user_id else None
    if sender.uri not in _aliases_of(target, target_user):
        return 0  # the new account doesn't say it's them
    try:
        doc, uri = await lookup._actor_doc(sender.uri, signer=signer)
    except FetchError:
        return 0
    sender = await lookup.remember(db, doc, uri)
    if lookup._first(doc.get("movedTo")) != target.uri:
        return 0  # the old account doesn't say it moved there
    return await follows_move(db, sender, target, target_user)


async def follows_move(db: AsyncSession, old: Actor, new: Actor, new_user: User | None) -> int:
    """People here who followed `old` now follow `new` (when they can: across servers,
    Fedisport follows only Fedisport accounts), and are told."""
    rows = (
        await db.execute(
            select(Follow, User)
            .join(Actor, Actor.id == Follow.follower_id)
            .join(User, User.id == Actor.user_id)
            .where(Follow.followed_id == old.id)
        )
    ).all()
    moved = 0
    for f, follower in rows:
        if follower.id == (new_user.id if new_user else None):
            continue
        try:
            if new_user is not None:
                await social.follow(db, follower, new_user)
            elif new.is_fedisport:
                await social.follow_remote(db, follower, new)
            else:
                continue  # a Mastodon account: we can't follow it from here (yet)
        except social.SocialError:
            continue
        if old.user_id is None:
            await social.unfollow_remote(db, follower, old)
        else:
            await db.delete(f)
        db.add(Notification(user_id=follower.id, kind="moved", actor_id=new.id))
        moved += 1
    await db.flush()
    return moved
