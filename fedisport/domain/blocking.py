"""Blocking and muting: what each person can do about someone, without an admin.

- **Mute:** you stop seeing them: their activities leave your feeds, their comments
  disappear from what you read, and they can't notify you. They aren't told, and can
  still follow you and see what you share.
- **Block:** a mute, and more. Follows end both ways; they can't follow you, see your
  profile or activities (when signed in here; what's public stays public to the world),
  like or comment. Comments they already left under your activities are hidden for
  everyone. Someone on another server: their server is sent a `Block`, as Mastodon does,
  and whatever they send about you is dropped.

One row per (person, account); block wins over mute.
"""

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Actor, Follow, PersonalBlock, User
from fedisport.domain import social


class BlockingError(Exception):
    """Shown to the user as is."""


async def relation(db: AsyncSession, user_id: int, actor_id: int) -> str | None:
    """'block', 'mute' or None: what user did about actor."""
    return await db.scalar(
        select(PersonalBlock.kind).where(PersonalBlock.user_id == user_id,
                                         PersonalBlock.actor_id == actor_id)
    )  # fmt: skip


async def blocks(db: AsyncSession, user_id: int, actor_id: int) -> bool:
    return await relation(db, user_id, actor_id) == "block"


async def silences(db: AsyncSession, user_id: int, actor_id: int) -> bool:
    """Blocked or muted: user doesn't hear from actor."""
    return await relation(db, user_id, actor_id) is not None


async def hidden_from(db: AsyncSession, user_id: int) -> set[int]:
    """The actors user blocked or muted."""
    return set(
        await db.scalars(select(PersonalBlock.actor_id).where(PersonalBlock.user_id == user_id))
    )


def hidden_actors(user_id: int):
    """SQL: actor ids user blocked or muted."""
    return select(PersonalBlock.actor_id).where(PersonalBlock.user_id == user_id)


def blocked_by(viewer_actor_id):
    """SQL: users who blocked this actor."""
    return select(PersonalBlock.user_id).where(PersonalBlock.actor_id == viewer_actor_id,
                                               PersonalBlock.kind == "block")  # fmt: skip


async def _set(db: AsyncSession, user: User, actor: Actor, kind: str) -> str | None:
    row = await db.scalar(
        select(PersonalBlock).where(PersonalBlock.user_id == user.id,
                                    PersonalBlock.actor_id == actor.id)
    )  # fmt: skip
    before = row.kind if row else None
    if row is None:
        db.add(PersonalBlock(user_id=user.id, actor_id=actor.id, kind=kind))
    else:
        row.kind = kind
    await db.flush()
    return before


def _check(user: User, actor: Actor) -> None:
    if actor.user_id == user.id:
        raise BlockingError("That's you")


async def mute(db: AsyncSession, user: User, actor: Actor) -> None:
    _check(user, actor)
    if await relation(db, user.id, actor.id) == "block":
        return  # a block already hides them
    await _set(db, user, actor, "mute")


async def block(db: AsyncSession, user: User, actor: Actor) -> None:
    from fedisport.federation import outbox

    _check(user, actor)
    before = await _set(db, user, actor, "block")
    me = await social.local_actor(db, user)
    if actor.user_id is None:
        await social.unfollow_remote(db, user, actor)  # tells their server we stopped
        if before != "block":
            await outbox.send(user, actor, block_activity(me.uri, actor.uri))
    await db.execute(
        delete(Follow).where(
            or_(
                (Follow.follower_id == me.id) & (Follow.followed_id == actor.id),
                (Follow.follower_id == actor.id) & (Follow.followed_id == me.id),
            )
        )
    )
    await db.flush()


async def lift(db: AsyncSession, user: User, actor: Actor) -> str | None:
    """Unblock or unmute. Follows that a block ended don't come back."""
    from fedisport.federation import outbox

    was = await relation(db, user.id, actor.id)
    if was is None:
        return None
    await db.execute(
        delete(PersonalBlock).where(PersonalBlock.user_id == user.id,
                                    PersonalBlock.actor_id == actor.id)
    )  # fmt: skip
    if was == "block" and actor.user_id is None:
        me = await social.local_actor(db, user)
        b = block_activity(me.uri, actor.uri)
        await outbox.send(user, actor, {"@context": b["@context"],
                                        "id": outbox.new_id(me.uri, "undo"), "type": "Undo",
                                        "actor": me.uri, "object": b})  # fmt: skip
    await db.flush()
    return was


def block_activity(me: str, them: str) -> dict:
    from fedisport.federation.publish import AS

    # a stable id: the Undo can name the same Block later
    return {"@context": AS, "id": f"{me}#blocks/{them.encode().hex()[:64]}", "type": "Block",
            "actor": me, "object": them}  # fmt: skip


async def listing(db: AsyncSession, user: User) -> list[tuple[str, social.Person]]:
    rows = (
        await db.execute(
            select(PersonalBlock.kind, Actor, User)
            .join(Actor, Actor.id == PersonalBlock.actor_id)
            .outerjoin(User, User.id == Actor.user_id)
            .where(PersonalBlock.user_id == user.id)
            .order_by(PersonalBlock.kind, PersonalBlock.created_at.desc())
        )
    ).all()
    return [(kind, social.person_of(a, u)) for kind, a, u in rows]
