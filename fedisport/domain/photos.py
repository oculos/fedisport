"""Activity photos.

Every upload is decoded and re-encoded: only pixels survive. EXIF (GPS position,
camera serial, timestamps), XMP and ICC data are dropped, orientation is applied
first so photos still stand upright. Re-encoding also defuses malformed or
malicious files: what we store and serve is always a fresh WebP we produced.
"""

import io
import logging
import warnings
from dataclasses import dataclass
from datetime import UTC, datetime

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport import storage
from fedisport.cpu import TooSlow, run_cpu
from fedisport.db.models import Activity, ActivityPhoto

log = logging.getLogger(__name__)

try:  # iPhone photos (HEIC/HEIF)
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # pragma: no cover
    pass

Image.MAX_IMAGE_PIXELS = 60_000_000  # ~60 MP; bigger is refused (decompression bombs)
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP", "HEIF", "MPO"}  # MPO: some cameras' JPEG variant
MAX_INPUT_BYTES = 25 * 1024 * 1024
MAX_PHOTOS = 10
DISPLAY_PX = 1600
THUMB_PX = 400


class PhotoError(ValueError):
    """Message is safe to show to the user."""


@dataclass
class Processed:
    display: bytes
    thumb: bytes
    width: int
    height: int
    taken_at: datetime | None


def _taken_at(img: Image.Image) -> datetime | None:
    """DateTimeOriginal, read before stripping, used only to order photos."""
    try:
        exif = img.getexif()
        raw = exif.get_ifd(0x8769).get(0x9003) or exif.get(0x0132)  # DateTimeOriginal/DateTime
        return datetime.strptime(str(raw), "%Y:%m:%d %H:%M:%S").replace(tzinfo=UTC) if raw else None
    except Exception:
        return None


def process_image(data: bytes) -> Processed:
    if len(data) > MAX_INPUT_BYTES:
        raise PhotoError("That photo is too large (25 MB max)")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            img = Image.open(io.BytesIO(data))
            if img.format not in ALLOWED_FORMATS:
                raise PhotoError("Upload a JPEG, PNG, WebP or HEIC photo")
            taken = _taken_at(img)
            img.load()
        except (
            UnidentifiedImageError,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
            OSError,
            SyntaxError,
            ValueError,
        ) as exc:
            if isinstance(exc, PhotoError):
                raise
            raise PhotoError("That file isn't a photo we can read") from exc

    img = ImageOps.exif_transpose(img)  # stand it upright, then forget all metadata
    img = img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") else "RGB")
    clean = Image.new(img.mode, img.size)
    clean.paste(img)  # a fresh image object: no info dict, no EXIF, no ICC carried over

    display = clean.copy()
    display.thumbnail((DISPLAY_PX, DISPLAY_PX), Image.Resampling.LANCZOS)
    thumb = ImageOps.fit(clean, (THUMB_PX, THUMB_PX), Image.Resampling.LANCZOS)

    def webp(im: Image.Image, quality: int) -> bytes:
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=quality, method=4)  # no exif=/icc_profile= passed
        return buf.getvalue()

    return Processed(webp(display, 82), webp(thumb, 78), display.width, display.height, taken)


async def add_photo(
    db: AsyncSession, activity: Activity, data: bytes, alt: str | None = None
) -> ActivityPhoto | None:
    """Returns None for a duplicate of a photo already on this activity."""
    digest = storage.sha256(data)
    if await db.scalar(
        select(ActivityPhoto.id).where(
            ActivityPhoto.activity_id == activity.id, ActivityPhoto.sha256 == digest
        )
    ):
        return None
    count = await db.scalar(
        select(func.count(ActivityPhoto.id)).where(ActivityPhoto.activity_id == activity.id)
    )
    if (count or 0) >= MAX_PHOTOS:
        raise PhotoError(f"An activity can have up to {MAX_PHOTOS} photos")
    try:
        p = await run_cpu(process_image, data, timeout=60)
    except TooSlow:
        raise PhotoError("That photo took too long to process") from None
    except MemoryError:
        raise PhotoError("That photo is too large to process") from None
    base = f"{activity.user_id}/photos/{activity.id}-{digest[:16]}"
    storage.put(f"{base}.webp", p.display)
    storage.put(f"{base}-thumb.webp", p.thumb)
    photo = ActivityPhoto(
        activity_id=activity.id,
        user_id=activity.user_id,
        sha256=digest,
        display_key=f"{base}.webp",
        thumb_key=f"{base}-thumb.webp",
        width=p.width,
        height=p.height,
        alt=(alt or "").strip()[:500] or None,
        position=count or 0,
        taken_at=p.taken_at,
    )
    db.add(photo)
    await db.flush()
    return photo


async def photos_for(db: AsyncSession, activity_id: int) -> list[ActivityPhoto]:
    return list(
        (
            await db.scalars(
                select(ActivityPhoto)
                .where(ActivityPhoto.activity_id == activity_id)
                .order_by(ActivityPhoto.position, ActivityPhoto.taken_at, ActivityPhoto.id)
            )
        ).all()
    )


async def delete_photo(db: AsyncSession, photo: ActivityPhoto) -> None:
    storage.delete(photo.display_key)
    storage.delete(photo.thumb_key)
    await db.delete(photo)
    await db.flush()


async def attach_pending_photos(
    db: AsyncSession, activity: Activity, held: list[dict | str]
) -> int:
    """Turn photos held during an import into real (stripped) photos on an activity.
    The held copies are deleted either way. A bad photo never fails an import, but it
    is logged, not silently swallowed."""
    added = 0
    for item in held:
        key, alt = (item, None) if isinstance(item, str) else (item["key"], item.get("alt"))
        try:
            if await add_photo(db, activity, storage.get(key), alt):
                added += 1
        except PhotoError as exc:
            log.info("skipped imported photo %s: %s", key, exc)
        except Exception:
            log.exception("could not attach imported photo %s", key)
        finally:
            storage.delete(key)
    return added
