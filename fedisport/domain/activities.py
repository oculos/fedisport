"""Owner actions on activities: edit details, delete."""

from sqlalchemy.ext.asyncio import AsyncSession

from fedisport import storage
from fedisport.db.models import SHARES, Activity, SourceFile
from fedisport.domain.photos import photos_for


class ActivityError(ValueError):
    pass


def update_details(
    activity: Activity,
    title: str,
    notes: str,
    visibility: str,
    effort: int | None,
    location: str | None = None,
    counts_for_records: bool = True,
    comment_policy: str | None = None,
    shares: str | None = None,
) -> None:
    if visibility not in ("public", "followers", "private"):
        raise ActivityError("Pick who can see it")
    if effort is not None and not 1 <= effort <= 10:
        raise ActivityError("Effort goes from 1 to 10")
    activity.title = title.strip()[:120] or activity.title
    activity.counts_for_records = counts_for_records
    if comment_policy is not None:
        if comment_policy not in ("everyone", "followers", "nobody"):
            raise ActivityError("Pick who can comment")
        activity.comment_policy = comment_policy
    if shares is not None:
        if shares not in SHARES:
            raise ActivityError("Pick what to share")
        activity.shares = shares
    activity.notes = notes.strip()[:5000] or None
    activity.visibility = visibility
    activity.effort = effort
    if location is not None and location.strip() != (activity.location_name or ""):
        # typed by the user: wins over geocoding, and an emptied field stays empty
        activity.location_name = location.strip()[:120] or None
        activity.location_source = "manual"


async def delete_activity(db: AsyncSession, activity: Activity) -> None:
    """Really gone: the row, its gear links and photos (cascade), the upload record, the
    encrypted original and the photo files. Uploading the same file again later works normally."""
    source = await db.get(SourceFile, activity.source_file_id) if activity.source_file_id else None
    for photo in await photos_for(db, activity.id):  # rows cascade; files need removing
        storage.delete(photo.display_key)
        storage.delete(photo.thumb_key)
    forget_map_pictures([activity.id])
    await db.delete(activity)
    if source is not None:
        storage.delete(source.storage_key)
        await db.delete(source)
    await db.flush()


def forget_map_pictures(activity_ids) -> None:
    """The map pictures rendered for other servers (web/federation.py), every version."""
    import contextlib

    folder = storage._path("federated-maps/x").parent
    for aid in activity_ids:
        for f in folder.glob(f"{int(aid)}-*.png"):
            with contextlib.suppress(OSError):
                f.unlink()
