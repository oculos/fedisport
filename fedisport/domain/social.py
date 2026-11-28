"""Follows, and the one place that decides who may see what.

Every page, image and feed asks here; nothing else compares visibilities. The rules:

- the owner sees everything of their own;
- a private profile shows nothing to anyone else (it doesn't exist for them);
- an accepted follower sees public and followers-only activities;
- anyone else sees public activities, and only on an open profile: an approval-only
  profile shows strangers its header and nothing more.

Follows are between actors, not users, so the same rows carry follows from other servers
once federation arrives (M3). For now every actor is a local user's.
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


def actor_uri(username: str) -> str:
    return f"https://{get_settings().domain}/users/{username}"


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
    return Access(follower=await follow_state(db, viewer, owner) == "accepted")


def profile_exists(owner: User, acc: Access) -> bool:
    if owner.suspended_at is not None:
        return False  # suspended by an admin: gone for everyone else
    return acc.is_owner or owner.profile_mode != "private"


def shows_activities(owner: User, acc: Access) -> bool:
    if owner.suspended_at is not None:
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
    return Activity.user_id.in_(followed) & Activity.visibility.in_(SEEN_BY_FOLLOWERS)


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
    if accepted:
        from fedisport.domain.interactions import notify

        await notify(db, owner.id, "follow", viewer)
    return "accepted" if accepted else "pending"


async def _drop(db: AsyncSession, follower_user_id: int, followed_user_id: int) -> bool:
    f = await db.scalar(_follow_between(follower_user_id, followed_user_id))
    if f is None:
        return False
    await db.delete(f)
    await db.flush()
    return True


async def unfollow(db: AsyncSession, viewer: User, owner: User) -> bool:
    """Stop following, or withdraw a request."""
    return await _drop(db, viewer.id, owner.id)


async def remove_follower(db: AsyncSession, owner: User, follower_user_id: int) -> bool:
    """Decline a request, or remove someone who follows you."""
    return await _drop(db, follower_user_id, owner.id)


async def accept(db: AsyncSession, owner: User, follower_user_id: int) -> bool:
    f = await db.scalar(_follow_between(follower_user_id, owner.id))
    if f is None or f.state != "pending":
        return False
    f.state, f.accepted_at = "accepted", datetime.now(UTC)
    await db.flush()
    from fedisport.domain.interactions import notify

    await notify(db, follower_user_id, "follow_accepted", owner)
    return True


async def accept_all_pending(db: AsyncSession, owner: User) -> int:
    """An approval profile turned open: whoever was waiting is in."""
    actor = await db.scalar(select(Actor.id).where(Actor.user_id == owner.id))
    if actor is None:
        return 0
    waiting = (
        await db.scalars(
            select(Actor.user_id)
            .join(Follow, Follow.follower_id == Actor.id)
            .where(Follow.followed_id == actor, Follow.state == "pending")
        )
    ).all()
    await db.execute(
        update(Follow)
        .where(Follow.followed_id == actor, Follow.state == "pending")
        .values(state="accepted", accepted_at=datetime.now(UTC))
    )
    from fedisport.domain.interactions import notify

    for uid in waiting:
        if uid is not None:
            await notify(db, uid, "follow_accepted", owner)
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


async def people(db: AsyncSession, user: User, kind: str) -> list[tuple[User, Follow]]:
    """kind: 'requests' (waiting for you), 'followers', 'following'. Newest first."""
    me, other = aliased(Actor), aliased(Actor)
    if kind == "following":
        mine, theirs = Follow.follower_id, Follow.followed_id
    else:
        mine, theirs = Follow.followed_id, Follow.follower_id
    state = "pending" if kind == "requests" else "accepted"
    if kind == "following":
        state_clause = Follow.state.in_(("pending", "accepted"))  # your requests show too
    else:
        state_clause = Follow.state == state
    rows = await db.execute(
        select(User, Follow)
        .join(other, other.user_id == User.id)
        .join(Follow, theirs == other.id)
        .join(me, me.id == mine)
        .where(me.user_id == user.id, state_clause)
        .order_by(Follow.created_at.desc())
    )
    return [(u, f) for u, f in rows.all()]


async def forget_user(db: AsyncSession, user_id: int) -> None:
    """For account deletion later: the actor row cascades its follows."""
    await db.execute(delete(Actor).where(Actor.user_id == user_id))
