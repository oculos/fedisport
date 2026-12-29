"""Follows, and the one place that decides who may see what.

Every page, image and feed asks here; nothing else compares visibilities. The rules:

- the owner sees everything of their own;
- a private profile shows nothing to anyone else (it doesn't exist for them);
- an accepted follower sees public and followers-only activities;
- anyone else sees public activities, and only on an open profile: an approval-only
  profile shows strangers its header and nothing more.

Follows are between actors, not users, so the same rows carry follows to and from other
servers. A remote actor has no user_id; its follows travel as ActivityPub (federation/).
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import delete, false, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from fedisport.config import get_settings
from fedisport.db.models import Activity, Actor, Follow, User

SEEN_BY_FOLLOWERS = ("public", "followers")


class SocialError(Exception):
    """Shown to the user as is."""


@dataclass(frozen=True, slots=True)
class Access:
    is_owner: bool = False
    follower: bool = False  # an accepted follower
    blocked: bool = False  # the owner blocked this viewer


def actor_uri(username: str) -> str:
    return f"{get_settings().public_url}/users/{username}"


@dataclass(frozen=True, slots=True)
class Person:
    """Someone in a list (People, notifications), from here or another server."""

    actor_id: int
    name: str
    handle: str  # "@ana" here, "@ana@far.example" elsewhere
    href: str
    user: User | None  # None when remote
    remote: bool
    remote_avatar: str | None = None  # their picture, through our proxy


def person_of(actor: Actor, user: User | None) -> Person:
    if user is not None:
        return Person(
            actor.id, user.display_name, f"@{user.username}", f"/@{user.username}", user, False
        )
    from fedisport.federation.lookup import profile_url

    href = f"/@{actor.username}@{actor.domain}" if actor.is_fedisport else profile_url(actor)
    return Person(
        actor.id,
        actor.display_name or actor.username,
        f"@{actor.username}@{actor.domain}",
        href,
        None,
        True,
        actor.remote_avatar,
    )


async def local_user_for_uri(db: AsyncSession, uri: str | None) -> User | None:
    """The local user an actor URI names (their actor row may not exist yet)."""
    if not uri:
        return None
    prefix = f"{get_settings().public_url}/users/"
    if not uri.startswith(prefix):
        return None
    return await db.scalar(select(User).where(User.username == uri[len(prefix) :].lower()))


async def local_actor(db: AsyncSession, user: User) -> Actor:
    actor = await db.scalar(select(Actor).where(Actor.user_id == user.id))
    if actor is None:
        uri = actor_uri(user.username)
        actor = Actor(
            user_id=user.id,
            uri=uri,
            inbox=f"{uri}/inbox",
            username=user.username,
            domain=get_settings().domain,
            is_fedisport=True,
        )
        db.add(actor)
        await db.flush()
    return actor


def _follow_between(follower_user_id: int, followed_user_id: int):
    a, b = aliased(Actor), aliased(Actor)
    return (
        select(Follow)
        .join(a, a.id == Follow.follower_id)
        .join(b, b.id == Follow.followed_id)
        .where(a.user_id == follower_user_id, b.user_id == followed_user_id)
    )


async def follow_state(db: AsyncSession, viewer: User | None, owner: User) -> str | None:
    """'accepted', 'pending', or None."""
    if viewer is None or viewer.id == owner.id:
        return None
    f = await db.scalar(_follow_between(viewer.id, owner.id))
    return f.state if f else None


async def access(db: AsyncSession, viewer: User | None, owner: User) -> Access:
    if viewer is not None and viewer.id == owner.id:
        return Access(is_owner=True)
    if viewer is not None:
        from fedisport.domain import blocking

        if await blocking.blocks(db, owner.id, (await local_actor(db, viewer)).id):
            return Access(blocked=True)
    return Access(follower=await follow_state(db, viewer, owner) == "accepted")


def profile_exists(owner: User, acc: Access) -> bool:
    if owner.suspended_at is not None:
        return False  # suspended by an admin: gone for everyone else
    if acc.blocked:
        return False
    return acc.is_owner or owner.profile_mode != "private"


def shows_activities(owner: User, acc: Access) -> bool:
    if owner.suspended_at is not None or acc.blocked:
        return False
    if acc.is_owner:
        return True
    if owner.profile_mode == "private":
        return False
    return owner.profile_mode == "open" or acc.follower


def activities_condition(owner: User, acc: Access):
    """SQL: which of owner's activities this viewer may see."""
    own = Activity.user_id == owner.id
    if acc.is_owner:
        return own
    if not shows_activities(owner, acc):
        return own & false()
    if acc.follower:
        return own & Activity.visibility.in_(SEEN_BY_FOLLOWERS)
    return own & (Activity.visibility == "public")


def can_see(activity: Activity, owner: User, acc: Access) -> bool:
    """The same rule as activities_condition, for one activity already loaded."""
    if acc.is_owner:
        return True
    if not shows_activities(owner, acc):
        return False
    return activity.visibility in (SEEN_BY_FOLLOWERS if acc.follower else ("public",))


MAP_AUDIENCES = ("everyone", "server", "owner")


def shows_map(owner: User, viewer_id: int | None) -> bool:
    """May this viewer (here) see the route, map and place of owner's activities they can
    see at all? Not when the owner keeps maps to themselves."""
    return owner.map_audience != "owner" or viewer_id == owner.id


def shows_route(a: Activity, owner: User, viewer_id: int | None) -> bool:
    """The route and map pictures of this activity: the owner's map rule, and the
    activity's own choice to share its photos only."""
    if viewer_id == owner.id:
        return True
    return shows_map(owner, viewer_id) and a.shares != "photos"


def shows_photos(a: Activity, owner: User, viewer_id: int | None) -> bool:
    return viewer_id == owner.id or a.shares != "map"


def cacheable_publicly(activity: Activity, owner: User) -> bool:
    """Whether a shared cache may keep its pictures: only what strangers may see."""
    return can_see(activity, owner, Access())


def following_condition(viewer: User):
    """SQL for the Following feed: what the viewer may see from everyone they follow."""
    me, them = aliased(Actor), aliased(Actor)
    followed = (
        select(them.user_id)
        .join(Follow, Follow.followed_id == them.id)
        .join(me, me.id == Follow.follower_id)
        .join(User, User.id == them.user_id)
        .where(
            me.user_id == viewer.id,
            Follow.state == "accepted",
            User.profile_mode != "private",
            User.suspended_at.is_(None),
        )
    )
    return (
        Activity.user_id.in_(followed)
        & Activity.visibility.in_(SEEN_BY_FOLLOWERS)
        & _not_hidden(viewer)
    )


def _not_hidden(viewer: User):
    """SQL: the activity's owner hasn't blocked the viewer, nor the viewer them."""
    from fedisport.domain import blocking

    mine = select(Actor.id).where(Actor.user_id == viewer.id).scalar_subquery()
    hidden_users = select(Actor.user_id).where(
        Actor.id.in_(blocking.hidden_actors(viewer.id)), Actor.user_id.is_not(None)
    )
    return Activity.user_id.not_in(blocking.blocked_by(mine)) & Activity.user_id.not_in(
        hidden_users
    )


def everyone_condition(viewer: User):
    """SQL for the Everyone feed: the activities on this server the viewer may see.

    Public activities of open profiles, public and followers-only ones of people the
    viewer follows, and the viewer's own (not the private ones: this is a shared feed).
    The same rules as a profile page, so nothing shows here that wouldn't show there."""
    me, them = aliased(Actor), aliased(Actor)
    followed = (
        select(them.user_id)
        .join(Follow, Follow.followed_id == them.id)
        .join(me, me.id == Follow.follower_id)
        .where(me.user_id == viewer.id, Follow.state == "accepted")
    )
    visible = User.suspended_at.is_(None) & (User.profile_mode != "private")
    open_owners = select(User.id).where(visible, User.profile_mode == "open")
    listed_owners = select(User.id).where(visible)
    return ((Activity.user_id == viewer.id) & Activity.visibility.in_(SEEN_BY_FOLLOWERS)) | (
        Activity.user_id.in_(listed_owners)
        & _not_hidden(viewer)
        & (
            (Activity.user_id.in_(open_owners) & (Activity.visibility == "public"))
            | (Activity.user_id.in_(followed) & Activity.visibility.in_(SEEN_BY_FOLLOWERS))
        )
    )


# --- changing follows -----------------------------------------------------------------


async def follow(db: AsyncSession, viewer: User, owner: User) -> str:
    """Follow someone: accepted at once on an open profile, a request otherwise."""
    if viewer.id == owner.id:
        raise SocialError("You can't follow yourself")
    if owner.suspended_at is not None:
        raise SocialError("This profile isn't available")
    if owner.profile_mode == "private":
        raise SocialError("This profile is private")
    if owner.moved_to:
        raise SocialError("This account has moved")
    from fedisport.domain import blocking

    if await blocking.blocks(db, owner.id, (await local_actor(db, viewer)).id):
        raise SocialError("You can't follow this account")
    if await blocking.blocks(db, viewer.id, (await local_actor(db, owner)).id):
        raise SocialError("You blocked this account: unblock it first")
    existing = await db.scalar(_follow_between(viewer.id, owner.id))
    if existing:
        return existing.state
    accepted = owner.profile_mode == "open"
    now = datetime.now(UTC)
    db.add(
        Follow(
            follower_id=(await local_actor(db, viewer)).id,
            followed_id=(await local_actor(db, owner)).id,
            state="accepted" if accepted else "pending",
            accepted_at=now if accepted else None,
        )
    )
    await db.flush()
    from fedisport.domain.interactions import notify

    await notify(db, owner.id, "follow" if accepted else "follow_request", viewer)
    return "accepted" if accepted else "pending"


async def _request_settled(db: AsyncSession, f: Follow) -> None:
    """A follow request was answered or withdrawn: its notification has nothing left to
    ask, so it goes (from the list and the unread count)."""
    from sqlalchemy import delete

    from fedisport.db.models import Notification

    owner_id = await db.scalar(select(Actor.user_id).where(Actor.id == f.followed_id))
    if owner_id is not None:
        await db.execute(
            delete(Notification).where(
                Notification.user_id == owner_id,
                Notification.kind == "follow_request",
                Notification.actor_id == f.follower_id,
            )
        )


async def _drop(db: AsyncSession, follower_user_id: int, followed_user_id: int) -> bool:
    f = await db.scalar(_follow_between(follower_user_id, followed_user_id))
    if f is None:
        return False
    await _request_settled(db, f)
    await db.delete(f)
    await db.flush()
    return True


async def unfollow(db: AsyncSession, viewer: User, owner: User) -> bool:
    """Stop following, or withdraw a request."""
    return await _drop(db, viewer.id, owner.id)


async def remove_follower(db: AsyncSession, owner: User, follower_actor_id: int) -> bool:
    """Decline a request, or remove someone who follows you (a remote one is told)."""
    f = await _follow_of(db, follower_actor_id, owner)
    if f is None:
        return False
    follower = await db.get(Actor, follower_actor_id)
    if follower.user_id is None:
        from fedisport.federation import outbox

        me = actor_uri(owner.username)
        await outbox.send(owner, follower, outbox.answer("Reject", me, follower.uri, f.ap_id))
    await _request_settled(db, f)
    await db.delete(f)
    await db.flush()
    return True


async def _follow_of(db: AsyncSession, follower_actor_id: int, owner: User) -> Follow | None:
    them = aliased(Actor)
    return await db.scalar(
        select(Follow)
        .join(them, them.id == Follow.followed_id)
        .where(Follow.follower_id == follower_actor_id, them.user_id == owner.id)
    )


async def accept(db: AsyncSession, owner: User, follower_actor_id: int) -> bool:
    f = await _follow_of(db, follower_actor_id, owner)
    if f is None or f.state != "pending":
        return False
    await _request_settled(db, f)
    f.state, f.accepted_at = "accepted", datetime.now(UTC)
    await db.flush()
    follower = await db.get(Actor, follower_actor_id)
    if follower.user_id is None:  # from another server: tell it
        from fedisport.federation import outbox

        me = actor_uri(owner.username)
        await outbox.send(owner, follower, outbox.answer("Accept", me, follower.uri, f.ap_id))
        from fedisport import jobs

        await jobs.enqueue_welcome(owner.id, follower.id)
        return True
    from fedisport.domain.interactions import notify

    await notify(db, follower.user_id, "follow_accepted", owner)
    return True


async def accept_all_pending(db: AsyncSession, owner: User) -> int:
    """An approval profile turned open: whoever was waiting is in."""
    actor = await db.scalar(select(Actor.id).where(Actor.user_id == owner.id))
    if actor is None:
        return 0
    waiting = (
        await db.execute(
            select(Actor, Follow.ap_id)
            .join(Follow, Follow.follower_id == Actor.id)
            .where(Follow.followed_id == actor, Follow.state == "pending")
        )
    ).all()
    for follower, _ in waiting:
        await _request_settled(db, Follow(follower_id=follower.id, followed_id=actor))
    await db.execute(
        update(Follow)
        .where(Follow.followed_id == actor, Follow.state == "pending")
        .values(state="accepted", accepted_at=datetime.now(UTC))
    )
    from fedisport.domain.interactions import notify
    from fedisport.federation import outbox

    for follower, ap_id in waiting:
        if follower.user_id is not None:
            await notify(db, follower.user_id, "follow_accepted", owner)
        else:
            me = actor_uri(owner.username)
            await outbox.send(owner, follower, outbox.answer("Accept", me, follower.uri, ap_id))
            from fedisport import jobs

            await jobs.enqueue_welcome(owner.id, follower.id)
    return len(waiting)


# --- reading follows ------------------------------------------------------------------


async def pending_count(db: AsyncSession, user_id: int) -> int:
    them = aliased(Actor)
    return await db.scalar(
        select(func.count(Follow.id))
        .join(them, them.id == Follow.followed_id)
        .where(them.user_id == user_id, Follow.state == "pending")
    )


async def counts(db: AsyncSession, user: User) -> tuple[int, int]:
    """(followers, following), accepted only."""
    actor = aliased(Actor)
    rows = dict(
        (
            await db.execute(
                select(Follow.followed_id == actor.id, func.count(Follow.id))
                .join(
                    actor,
                    (actor.id == Follow.followed_id) | (actor.id == Follow.follower_id),
                )
                .where(actor.user_id == user.id, Follow.state == "accepted")
                .group_by(Follow.followed_id == actor.id)
            )
        ).all()
    )
    return rows.get(True, 0), rows.get(False, 0)


async def people(db: AsyncSession, user: User, kind: str) -> list[tuple[Person, Follow]]:
    """kind: 'requests' (waiting for you), 'followers', 'following'. Newest first.
    Remote people included; local ones that are suspended are left out."""
    me, other = aliased(Actor), aliased(Actor)
    if kind == "following":
        mine, theirs = Follow.follower_id, Follow.followed_id
        state_clause = Follow.state.in_(("pending", "accepted"))  # your requests show too
    else:
        mine, theirs = Follow.followed_id, Follow.follower_id
        state_clause = Follow.state == ("pending" if kind == "requests" else "accepted")
    rows = await db.execute(
        select(other, User, Follow)
        .join(Follow, theirs == other.id)
        .join(me, me.id == mine)
        .outerjoin(User, User.id == other.user_id)
        .where(
            me.user_id == user.id,
            state_clause,
            other.user_id.is_(None) | User.suspended_at.is_(None),
        )
        .order_by(Follow.created_at.desc())
    )
    return [(person_of(a, u), f) for a, u, f in rows.all()]


async def forget_user(db: AsyncSession, user_id: int) -> None:
    """For account deletion later: the actor row cascades its follows."""
    await db.execute(delete(Actor).where(Actor.user_id == user_id))


# --- following people on other servers ------------------------------------------------


async def remote_follow_state(db: AsyncSession, viewer: User, actor: Actor) -> str | None:
    me = await db.scalar(select(Actor.id).where(Actor.user_id == viewer.id))
    if me is None:
        return None
    return await db.scalar(
        select(Follow.state).where(Follow.follower_id == me, Follow.followed_id == actor.id)
    )


async def follow_remote(db: AsyncSession, viewer: User, actor: Actor) -> str:
    """Ask to follow someone on another Fedisport server: pending until their server
    answers (an open profile answers at once)."""
    from fedisport.federation import outbox

    if actor.user_id is not None:
        raise SocialError("That's someone on this server")
    if actor.suspended_at is not None:
        raise SocialError("This server's admins have suspended that account")
    from fedisport.domain import blocking

    if await blocking.blocks(db, viewer.id, actor.id):
        raise SocialError("You blocked this account: unblock it first")
    if not actor.is_fedisport:
        raise SocialError("Following people on other kinds of servers comes later")
    me = await local_actor(db, viewer)
    existing = await db.scalar(
        select(Follow).where(Follow.follower_id == me.id, Follow.followed_id == actor.id)
    )
    if existing:
        return existing.state
    ap_id = outbox.new_id(me.uri, "follows")
    db.add(Follow(follower_id=me.id, followed_id=actor.id, state="pending", ap_id=ap_id))
    await db.flush()
    await outbox.send(viewer, actor, outbox.follow(me.uri, actor.uri, ap_id))
    return "pending"


async def unfollow_remote(db: AsyncSession, viewer: User, actor: Actor) -> bool:
    from fedisport.federation import outbox

    me = await db.scalar(select(Actor).where(Actor.user_id == viewer.id))
    if me is None:
        return False
    f = await db.scalar(
        select(Follow).where(Follow.follower_id == me.id, Follow.followed_id == actor.id)
    )
    if f is None:
        return False
    if f.ap_id:
        await outbox.send(viewer, actor, outbox.undo_follow(me.uri, actor.uri, f.ap_id))
    await db.delete(f)
    await db.flush()
    return True


async def receive_follow(db: AsyncSession, sender: Actor, target: str | None, ap_id) -> str:
    """Someone elsewhere follows one of ours: the profile's mode decides, as here."""
    from fedisport.domain.interactions import notify
    from fedisport.federation import outbox

    owner = await local_user_for_uri(db, target)
    ap_id = ap_id if isinstance(ap_id, str) else None
    from fedisport.domain import blocking

    blocked = owner is not None and await blocking.blocks(db, owner.id, sender.id)
    if owner is None or not profile_exists(owner, Access()) or owner.moved_to or blocked:
        if owner is not None:  # private, suspended, moved or blocking them: say no
            await outbox.send(
                owner, sender, outbox.answer("Reject", actor_uri(owner.username), sender.uri, ap_id)
            )
        return "rejected"
    me = await local_actor(db, owner)
    f = await db.scalar(
        select(Follow).where(Follow.follower_id == sender.id, Follow.followed_id == me.id)
    )
    if f is None:
        from fedisport.domain import blocks

        accepted = owner.profile_mode == "open" and not blocks.silenced(sender.domain)
        f = Follow(
            follower_id=sender.id,
            followed_id=me.id,
            state="accepted" if accepted else "pending",
            accepted_at=datetime.now(UTC) if accepted else None,
            ap_id=ap_id,
        )
        db.add(f)
        await db.flush()
        if accepted:
            await notify(db, owner.id, "follow", sender)
            from fedisport import jobs

            await jobs.enqueue_welcome(owner.id, sender.id)
        else:
            await notify(db, owner.id, "follow_request", sender)
    elif ap_id and f.ap_id != ap_id:
        f.ap_id = ap_id  # a repeated Follow: answer the new one
        await db.flush()
    if f.state == "accepted":
        await outbox.send(owner, sender, outbox.answer("Accept", me.uri, sender.uri, f.ap_id))
    return f.state


async def _our_follow_of(db: AsyncSession, sender: Actor, follow: dict) -> Follow | None:
    """Our Follow of sender that an Accept/Reject refers to: by its id, or (servers that
    don't echo the id) by who follows whom."""
    fid = follow.get("id") if isinstance(follow.get("id"), str) else None
    if fid:
        f = await db.scalar(select(Follow).where(Follow.ap_id == fid))
        if f is not None and f.followed_id == sender.id:
            return f
    follower = await local_user_for_uri(db, follow.get("actor"))
    if follower is None or follow.get("object") not in (None, sender.uri):
        return None
    me = await db.scalar(select(Actor.id).where(Actor.user_id == follower.id))
    return await db.scalar(
        select(Follow).where(Follow.follower_id == me, Follow.followed_id == sender.id)
    )


async def receive_answer(db: AsyncSession, sender: Actor, kind: str, follow: dict) -> int | None:
    """Their answer to our follow. Returns the local follower's user id when it was just
    accepted."""
    from fedisport.domain.interactions import notify

    f = await _our_follow_of(db, sender, follow)
    if f is None:
        return None
    follower = await db.get(Actor, f.follower_id)
    if follower is None or follower.user_id is None:
        return None
    accepted = None
    if kind == "Reject":
        await db.delete(f)
    elif f.state == "pending":
        f.state, f.accepted_at = "accepted", datetime.now(UTC)
        await notify(db, follower.user_id, "follow_accepted", sender)
        accepted = follower.user_id
    await db.flush()
    return accepted


async def receive_undo_follow(db: AsyncSession, sender: Actor, follow: dict) -> None:
    """Someone elsewhere stops following (or withdraws a request)."""
    f = None
    fid = follow.get("id") if isinstance(follow.get("id"), str) else None
    if fid:
        f = await db.scalar(
            select(Follow).where(Follow.ap_id == fid, Follow.follower_id == sender.id)
        )
    if f is None:
        owner = await local_user_for_uri(db, follow.get("object"))
        if owner is None:
            return
        me = await db.scalar(select(Actor.id).where(Actor.user_id == owner.id))
        f = await db.scalar(
            select(Follow).where(Follow.follower_id == sender.id, Follow.followed_id == me)
        )
    if f is not None:
        await _request_settled(db, f)
        await db.delete(f)
        await db.flush()
