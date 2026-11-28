"""Profile pictures. The same pipeline as activity photos (format allow-list, size and
pixel caps, decompression-bomb guard, re-encoded so EXIF/GPS never survive), cropped to
a 400×400 square."""

from sqlalchemy.ext.asyncio import AsyncSession

from fedisport import storage
from fedisport.cpu import TooSlow, run_cpu
from fedisport.db.models import User
from fedisport.domain.photos import PhotoError, process_image


async def set_avatar(db: AsyncSession, user: User, data: bytes) -> None:
    try:
        p = await run_cpu(process_image, data, timeout=60)
    except TooSlow:
        raise PhotoError("That picture took too long to process") from None
    except MemoryError:
        raise PhotoError("That picture is too large to process") from None
    old = user.avatar_key
    user.avatar_version += 1
    user.avatar_key = f"{user.id}/avatar-{user.avatar_version}.webp"
    storage.put(user.avatar_key, p.thumb)  # the square crop
    await db.flush()
    if old:
        storage.delete(old)


async def remove_avatar(db: AsyncSession, user: User) -> None:
    if user.avatar_key:
        storage.delete(user.avatar_key)
    user.avatar_key = None
    user.avatar_version += 1
    await db.flush()


def avatar_url(user) -> str | None:
    """A person here's picture, or (for an Actor, Person or feed author from elsewhere)
    the proxied one of someone on another server."""
    remote = getattr(user, "remote_avatar", None)
    if remote:
        return remote
    if not getattr(user, "avatar_key", None):
        return None
    return f"/@{user.username}/avatar.webp?v={user.avatar_version}"
