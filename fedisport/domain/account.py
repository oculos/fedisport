"""Your data, yours to take and to delete: the export zip, and deleting the account.

The export holds everything this server keeps about you in a form other tools can read:
your originals as uploaded, every activity as JSON (full route included: it's yours),
photos, gear, privacy areas, and your social side. Deleting removes all of it, here and
at the sign-in provider; copies already sent to other servers (M3+) can only be asked
to delete theirs.
"""

import asyncio
import contextlib
import json
import zipfile
from datetime import UTC, date, datetime, timedelta

from geoalchemy2.elements import WKBElement
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from fedisport import storage
from fedisport.auth.idp_admin import IdpAdmin
from fedisport.config import get_settings
from fedisport.db.models import (
    Activity,
    ActivityGear,
    ActivityPhoto,
    Actor,
    Comment,
    Export,
    Follow,
    Gear,
    Like,
    PrivacyZone,
    SourceFile,
    User,
)
from fedisport.domain import social
from fedisport.domain.privacy import parse_linestring_m

EXPORT_DAYS = 7
_PRIVATE_USER_FIELDS = {"public_key_pem", "encrypted_private_key", "avatar_key", "oidc_subject"}


class AccountError(Exception):
    """Shown to the user as is."""


def _plain(obj, skip=()) -> dict:
    """A model row as JSON-ready values (geometry left out: routes are written apart)."""
    out = {}
    for col in obj.__table__.columns:
        if col.key in skip:
            continue
        v = getattr(obj, col.key)
        if isinstance(v, WKBElement):
            continue
        if isinstance(v, (datetime, date)):
            v = v.isoformat()
        out[col.key] = v
    return out


def _json(data) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=1, default=str).encode()


README = """Your Fedisport export
====================

profile.json          your profile and settings
activities.json       every activity, one line each, with where to find its files
activities/<id>.json  one activity in full: streams, splits, laps, and the full route
                      (GeoJSON, with the seconds since the start of every point)
originals/            your uploaded files, exactly as uploaded (.fit, .gpx, .tcx)
photos/<activity>/    your photos (as stored here: resized, location data removed)
gear.json             your gear and which activities used it
privacy_zones.json    your private areas
social.json           who you follow, who follows you, your likes and comments,
                      and the comments others left on your activities
avatar.webp           your profile picture, if you set one

Everything here was yours on {site} on {when}.
"""


async def build_export(db: AsyncSession, user: User, out) -> dict:
    """Write the zip to `out` (a file-like, e.g. storage.EncryptedWriter). Returns what
    went in, counted, so the person can see it before downloading."""
    settings = get_settings()
    n = dict.fromkeys(("activities", "originals", "missing", "photos", "gear", "places",
                       "followers", "following", "likes", "comments"), 0)  # fmt: skip
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:

        async def put(name: str, data: bytes, stored: bool = False) -> None:
            kind = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
            await asyncio.to_thread(zf.writestr, name, data, kind)

        await put(
            "README.txt",
            README.format(
                site=settings.domain, when=datetime.now(UTC).strftime("%-d %B %Y")
            ).encode(),
        )
        profile = _plain(user, skip=_PRIVATE_USER_FIELDS)
        profile["handle"] = f"@{user.username}@{settings.domain}"
        await put("profile.json", _json(profile))
        if user.avatar_key:
            await put("avatar.webp", await asyncio.to_thread(storage.get, user.avatar_key), True)

        gear = (await db.scalars(select(Gear).where(Gear.user_id == user.id))).all()
        used = {}
        for gear_id, activity_id in (
            await db.execute(
                select(ActivityGear.gear_id, ActivityGear.activity_id)
                .join(Gear, Gear.id == ActivityGear.gear_id)
                .where(Gear.user_id == user.id)
            )
        ).all():
            used.setdefault(gear_id, []).append(activity_id)
        await put(
            "gear.json", _json([_plain(g) | {"activity_ids": used.get(g.id, [])} for g in gear])
        )
        zones = (await db.scalars(select(PrivacyZone).where(PrivacyZone.user_id == user.id))).all()
        centers = {
            zid: [lat, lon]
            for zid, lat, lon in (
                await db.execute(
                    select(
                        PrivacyZone.id,
                        func.ST_Y(PrivacyZone.center),
                        func.ST_X(PrivacyZone.center),
                    ).where(PrivacyZone.user_id == user.id)
                )
            ).all()
        }
        zone_rows = [_plain(z) | {"center_lat_lon": centers.get(z.id)} for z in zones]
        n["gear"], n["places"] = len(gear), len(zone_rows)
        await put("privacy_zones.json", _json(zone_rows))

        photos: dict[int, list[ActivityPhoto]] = {}
        for ph in (
            await db.scalars(select(ActivityPhoto).where(ActivityPhoto.user_id == user.id))
        ).all():
            photos.setdefault(ph.activity_id, []).append(ph)
        originals = dict(
            (
                await db.execute(
                    select(SourceFile.id, SourceFile).where(SourceFile.user_id == user.id)
                )
            ).all()
        )

        index = []
        result = await db.stream(
            select(Activity, func.ST_AsText(Activity.route))
            .where(Activity.user_id == user.id)
            .order_by(Activity.start_time)
            .execution_options(yield_per=50)
        )
        async for a, route_wkt in result:
            row = _plain(a)
            files = {"detail": f"activities/{a.id}.json"}
            sf = originals.get(a.source_file_id) if a.source_file_id else None
            if sf is not None:
                name = f"originals/{a.id}_{sf.filename.replace('/', '_')}"
                try:
                    await put(name, await asyncio.to_thread(storage.get, sf.storage_key))
                    files["original"] = name
                    n["originals"] += 1
                except FileNotFoundError:
                    files["original_missing"] = sf.filename
                    n["missing"] += 1
            pics = []
            for ph in sorted(photos.get(a.id, []), key=lambda p: p.position):
                name = f"photos/{a.id}/{ph.id}.webp"
                try:
                    await put(name, await asyncio.to_thread(storage.get, ph.display_key), True)
                    pics.append({"file": name, "alt": ph.alt, "taken_at": ph.taken_at})
                    n["photos"] += 1
                except FileNotFoundError:
                    pass
            if pics:
                files["photos"] = pics
            points = parse_linestring_m(route_wkt)
            detail = row | {
                "route": {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[lon, lat] for lat, lon, _ in points],
                    },
                    "properties": {"seconds": [m for _, _, m in points]},
                }
                if points
                else None,
            }
            await put(files["detail"], _json(detail))
            summary = {k: row[k] for k in row if k not in ("streams", "splits", "laps")}
            index.append(summary | {"files": files})
        await put("activities.json", _json(index))
        social = await _social(db, user)
        await put("social.json", _json(social))
    n["activities"] = len(index)
    for k in ("followers", "following", "likes", "comments"):
        n[k] = len(social[k])
    return n


async def _social(db: AsyncSession, user: User) -> dict:
    me = await db.scalar(select(Actor).where(Actor.user_id == user.id))
    if me is None:
        return {
            "followers": [],
            "following": [],
            "likes": [],
            "comments": [],
            "comments_received": [],
        }
    them = aliased(Actor)

    async def handles(mine, theirs):
        rows = await db.execute(
            select(them.username, them.domain, Follow.state, Follow.created_at)
            .join(Follow, theirs == them.id)
            .where(mine == me.id)
        )
        return [{"handle": f"@{u}@{d}", "state": s, "since": t} for u, d, s, t in rows.all()]

    owner = aliased(User)
    likes = await db.execute(
        select(Like.activity_id, Activity.title, owner.username, Like.created_at)
        .join(Activity, Activity.id == Like.activity_id)
        .join(owner, owner.id == Activity.user_id)
        .where(Like.actor_id == me.id)
    )
    written = await db.execute(
        select(
            Comment.activity_id, Activity.title, owner.username, Comment.body, Comment.created_at
        )
        .join(Activity, Activity.id == Comment.activity_id)
        .join(owner, owner.id == Activity.user_id)
        .where(Comment.author_id == me.id, Comment.deleted_at.is_(None))
    )
    author = aliased(Actor)
    received = await db.execute(
        select(
            Comment.activity_id, author.username, author.domain, Comment.body, Comment.created_at
        )
        .join(Activity, Activity.id == Comment.activity_id)
        .join(author, author.id == Comment.author_id)
        .where(
            Activity.user_id == user.id, Comment.deleted_at.is_(None), Comment.author_id != me.id
        )
    )
    return {
        "followers": await handles(Follow.followed_id, Follow.follower_id),
        "following": await handles(Follow.follower_id, Follow.followed_id),
        "likes": [
            {"activity_id": i, "title": t, "by_owner": f"@{o}", "at": at}
            for i, t, o, at in likes.all()
        ],
        "comments": [
            {"activity_id": i, "title": t, "on": f"@{o}", "text": b, "at": at}
            for i, t, o, b, at in written.all()
        ],  # fmt: skip
        "comments_received": [
            {"activity_id": i, "from": f"@{u}@{d}", "text": b, "at": at}
            for i, u, d, b, at in received.all()
        ],  # fmt: skip
    }


# --- requesting and serving -----------------------------------------------------------


async def latest_export(db: AsyncSession, user_id: int) -> Export | None:
    return await db.scalar(
        select(Export).where(Export.user_id == user_id).order_by(Export.created_at.desc()).limit(1)
    )


async def request_export(db: AsyncSession, user: User) -> Export | None:
    """A new export, unless one is already on its way (then None)."""
    last = await latest_export(db, user.id)
    if last is not None and last.status in ("pending", "building"):
        return None
    e = Export(user_id=user.id, status="pending")
    db.add(e)
    await db.flush()
    return e


async def run_export(db: AsyncSession, export_id: int) -> None:
    e = await db.get(Export, export_id)
    if e is None or e.status != "pending":
        return
    user = await db.get(User, e.user_id)
    e.status = "building"
    await db.commit()
    key = f"exports/{user.id}/{e.id}.zip.enc"
    out = storage.EncryptedWriter(key)
    try:
        contents = await build_export(db, user, out)
        size = await asyncio.to_thread(out.close)
    except Exception:
        out.abort()
        e.status, e.error, e.finished_at = "failed", "Something went wrong", datetime.now(UTC)
        await db.commit()
        raise
    now = datetime.now(UTC)
    e.status, e.storage_key, e.size_bytes, e.contents = "ready", key, size, contents
    e.finished_at, e.expires_at = now, now + timedelta(days=EXPORT_DAYS)
    await db.commit()


def describe(contents: dict | None) -> list[str]:
    """For the download button: "12 activities", "10 original files", …"""
    if contents is None:
        return []
    names = [
        ("activities", "activity", "activities"),
        ("originals", "original file", "original files"),
        ("photos", "photo", "photos"),
        ("gear", "piece of gear", "pieces of gear"),
        ("places", "private place", "private places"),
        ("followers", "follower", "followers"),
        ("following", "account followed", "accounts followed"),
        ("likes", "like", "likes"),
        ("comments", "comment", "comments"),
    ]
    return [f"{contents.get(k, 0):,} {one if contents.get(k, 0) == 1 else many}"
            for k, one, many in names]  # fmt: skip


async def expire_exports(db: AsyncSession) -> int:
    old = (await db.scalars(select(Export).where(Export.expires_at < datetime.now(UTC)))).all()
    for e in old:
        if e.storage_key:
            storage.delete(e.storage_key)
        await db.delete(e)
    return len(old)


# --- deleting -------------------------------------------------------------------------


async def delete_account(
    db: AsyncSession, user: User, idp: IdpAdmin
) -> tuple[list[str], str | None]:
    """Delete the user and everything theirs. Returns the stored files to remove once
    the transaction has committed (the database first: a crash then leaves orphan
    files, never a half-deleted person), and a warning if the sign-in account at the
    provider couldn't be removed. Raises AccountError, before deleting anything, when
    it mustn't happen."""
    others = await db.scalar(select(func.count(User.id)).where(User.id != user.id))
    admins = await db.scalar(
        select(func.count(User.id)).where(
            User.is_admin, User.id != user.id, User.suspended_at.is_(None)
        )
    )
    if user.is_admin and others and not admins:
        raise AccountError("You're the only admin. Make someone else admin first.")
    keys = list(
        (
            await db.scalars(select(SourceFile.storage_key).where(SourceFile.user_id == user.id))
        ).all()
    )
    for display, thumb in (
        await db.execute(
            select(ActivityPhoto.display_key, ActivityPhoto.thumb_key).where(
                ActivityPhoto.user_id == user.id
            )
        )
    ).all():
        keys += [display, thumb]
    keys += [
        k
        for k in (
            await db.scalars(select(Export.storage_key).where(Export.user_id == user.id))
        ).all()
        if k
    ]
    if user.avatar_key:
        keys.append(user.avatar_key)
    subject = user.oidc_subject
    from fedisport.domain.activities import forget_map_pictures

    forget_map_pictures(
        (await db.scalars(select(Activity.id).where(Activity.user_id == user.id))).all()
    )
    from fedisport.domain import connectors

    # connected services let go of them too (queued now: it's harmless if this fails)
    await connectors.queue_unlinks(await connectors.unlinks_for_user(db, user.id))
    await _depart(db, user)
    await db.execute(delete(User).where(User.id == user.id))  # the rest cascades
    await db.flush()
    warning = None
    try:
        await idp.delete_account(subject)
    except Exception:  # keep going: Fedisport's side is what we promise
        warning = (
            "Your data here is deleted, but the sign-in account couldn't be removed. "
            "Ask the admin to delete it."
        )
    return keys, warning


async def _depart(db: AsyncSession, user: User) -> None:
    """A tombstone for the handle, with the key to sign the goodbye."""
    from fedisport.db.models import DepartedActor

    db.add(DepartedActor(username=user.username, uri=social.actor_uri(user.username),
                         encrypted_private_key=user.encrypted_private_key))  # fmt: skip
    await db.flush()


async def farewell_inboxes(db: AsyncSession) -> list[str]:
    """Every server we know of, once (shared inboxes when offered): an account Delete
    goes to all of them, as Mastodon does, since any may hold a copy of something."""
    rows = await db.execute(
        select(Actor.shared_inbox, Actor.inbox).where(
            Actor.user_id.is_(None), Actor.suspended_at.is_(None)
        )
    )
    return sorted({shared or inbox for shared, inbox in rows.all() if shared or inbox})


def farewell(uri: str) -> dict:
    return {"@context": "https://www.w3.org/ns/activitystreams", "id": f"{uri}#delete",
            "type": "Delete", "actor": uri, "object": uri,
            "to": ["https://www.w3.org/ns/activitystreams#Public"]}  # fmt: skip


async def tell_servers(db: AsyncSession, username: str) -> int:
    """After the deletion is committed: queue the signed Delete to every server."""
    from fedisport import jobs
    from fedisport.db.models import DepartedActor

    gone = await db.scalar(select(DepartedActor).where(DepartedActor.username == username))
    if gone is None or not gone.encrypted_private_key:
        return 0
    inboxes = await farewell_inboxes(db)
    for inbox in inboxes:
        await jobs.enqueue_delivery(inbox, farewell(gone.uri), -gone.id)  # < 0: departed
    return len(inboxes)


def remove_files(keys: list[str]) -> None:
    for k in keys:
        with contextlib.suppress(OSError, ValueError):  # already gone, or not ours
            storage.delete(k)
