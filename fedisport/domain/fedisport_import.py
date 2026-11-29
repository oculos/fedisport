"""Importing a Fedisport export (Settings → Your data → Export, on this server or
another): how someone moving brings their activities along.

Private places come first, so every route is trimmed as before; then the gear (reused
when the same name is already here); then each activity: its original file goes
through ingest like an upload, with its title, notes, sport, visibility, effort, gear
and photos; one without a file becomes a manual entry. All of it is history
(`imported_from: fedisport`): nothing is announced to followers. Comments and likes
stay behind: they're other people's.
"""

import asyncio
import json
import zipfile
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport import storage
from fedisport.db.models import (
    GEAR_TYPES,
    SPORTS,
    VISIBILITIES,
    Activity,
    Gear,
    Import,
    User,
)
from fedisport.db.models import PrivacyZone as ZoneRow
from fedisport.domain.gear import set_activity_gear
from fedisport.domain.ingest import UploadRejected, accept_upload
from fedisport.domain.photos import attach_pending_photos

MAX_MEMBER = 64 * 1024 * 1024
MAX_PHOTO = 25 * 1024 * 1024


def is_export(names: set[str]) -> bool:
    return {"profile.json", "activities.json", "README.txt"} <= names


def _load(zf: zipfile.ZipFile, name: str, default):
    try:
        info = zf.getinfo(name)
    except KeyError:
        return default
    if info.file_size > MAX_MEMBER:
        return default
    try:
        return json.loads(zf.read(info))
    except (ValueError, UnicodeDecodeError):
        return default


def _when(v) -> datetime | None:
    try:
        return datetime.fromisoformat(v) if isinstance(v, str) else None
    except ValueError:
        return None


def _day(v) -> date | None:
    try:
        return date.fromisoformat(v[:10]) if isinstance(v, str) else None
    except ValueError:
        return None


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


async def _zones(db: AsyncSession, user_id: int, rows: list) -> int:
    from fedisport.domain.privacy import RADIUS_CHOICES, add_zone

    added = 0
    for z in rows if isinstance(rows, list) else []:
        c = z.get("center_lat_lon") if isinstance(z, dict) else None
        if not (isinstance(c, list) and len(c) == 2 and all(_num(x) is not None for x in c)):
            continue
        lat, lon = float(c[0]), float(c[1])
        near = await db.scalar(
            select(ZoneRow.id).where(
                ZoneRow.user_id == user_id,
                func.ST_DWithin(
                    func.Geography(ZoneRow.center),
                    func.Geography(func.ST_SetSRID(func.ST_MakePoint(lon, lat), 4326)),
                    100,
                ),
            )
        )
        if near:
            continue  # already one here
        r = _num(z.get("radius_m")) or RADIUS_CHOICES[0]
        radius = min(RADIUS_CHOICES, key=lambda x: abs(x - r))
        try:
            await add_zone(db, user_id, lat, lon, radius, str(z.get("label") or ""),
                           hidden=bool(z.get("hidden", True)))  # fmt: skip
        except ValueError:
            continue
        added += 1
    return added


async def _gear(db: AsyncSession, user_id: int, rows: list) -> tuple[dict[int, list[int]], int]:
    """Their gear, matched by type and name or added. Returns (old activity id -> new
    gear ids, how many were added)."""
    by_activity: dict[int, list[int]] = {}
    added = 0
    for g in rows if isinstance(rows, list) else []:
        if not isinstance(g, dict) or not g.get("name"):
            continue
        kind = g.get("type") if g.get("type") in GEAR_TYPES else "other"
        name = str(g["name"])[:120]
        gear = await db.scalar(
            select(Gear).where(Gear.user_id == user_id, Gear.type == kind, Gear.name == name)
        )
        if gear is None:
            gear = Gear(
                user_id=user_id, type=kind, name=name,
                model=(str(g["model"])[:120] if g.get("model") else None),
                initial_distance_m=_num(g.get("initial_distance_m")) or 0.0,
                alert_distance_m=_num(g.get("alert_distance_m")),
                default_for_sports=[s for s in (g.get("default_for_sports") or []) if s in SPORTS],
                notes=(str(g["notes"])[:2000] if g.get("notes") else None),
                retired_on=_day(g.get("retired_on")),
            )  # fmt: skip
            if _day(g.get("started_on")):
                gear.started_on = _day(g.get("started_on"))
            db.add(gear)
            await db.flush()
            added += 1
        for aid in g.get("activity_ids") or []:
            if isinstance(aid, int):
                by_activity.setdefault(aid, []).append(gear.id)
    return by_activity, added


def _stash_photos(zf: zipfile.ZipFile, imp: Import, old_id, photos) -> list[dict]:
    held = []
    for n, p in enumerate(photos if isinstance(photos, list) else []):
        name = p.get("file") if isinstance(p, dict) else None
        try:
            info = zf.getinfo(name) if isinstance(name, str) else None
        except KeyError:
            info = None
        if info is None or info.file_size > MAX_PHOTO:
            continue
        key = f"{imp.user_id}/pending-photos/{imp.id}-fs{old_id}-{n}"
        storage.put(key, zf.read(info))
        held.append({"key": key, "alt": p.get("alt")})
    return held


async def run(db: AsyncSession, imp: Import, zf: zipfile.ZipFile, on_progress=None) -> list[int]:
    """Unpack an export: source files are queued for ingest (returned), manual entries
    made here. imp.totals says what happened."""
    imp.kind = "fedisport"
    user = await db.get(User, imp.user_id)
    totals = {"rows": 0, "files": 0, "manual": 0, "skipped": 0, "failed": 0, "gear": 0,
              "photos": 0, "zones": 0}  # fmt: skip
    failures: list[str] = []
    queued: list[int] = []
    totals["zones"] = await _zones(db, imp.user_id, _load(zf, "privacy_zones.json", []))
    gear_of, totals["gear"] = await _gear(db, imp.user_id, _load(zf, "gear.json", []))
    rows = [r for r in _load(zf, "activities.json", []) if isinstance(r, dict)]
    totals["rows"] = len(rows)
    for n, row in enumerate(rows, start=1):
        if on_progress and (n % 25 == 0 or n == len(rows)):
            await on_progress(n, len(rows))
        files = row.get("files") if isinstance(row.get("files"), dict) else {}
        sport = row.get("sport") if row.get("sport") in SPORTS else "other"
        effort = row.get("effort") if isinstance(row.get("effort"), int) else None
        meta = {
            "source": "fedisport",
            "title": (str(row["title"])[:120] if row.get("title") else None),
            "notes": (str(row["notes"])[:5000] if row.get("notes") else None),
            "visibility": row.get("visibility") if row.get("visibility") in VISIBILITIES
            else imp.visibility,
            "effort": effort if effort is None or 1 <= effort <= 10 else None,
            "gear_ids": gear_of.get(row.get("id"), []),
            "sport": sport if sport != "other" else None,
            "indoor": bool(row.get("indoor")),
            "photos": await asyncio.to_thread(_stash_photos, zf, imp, row.get("id"),
                                              files.get("photos")),
        }  # fmt: skip
        totals["photos"] += len(meta["photos"])
        original = files.get("original")
        if isinstance(original, str):
            try:
                info = zf.getinfo(original)
                if info.file_size > MAX_MEMBER:
                    raise UploadRejected("That file is too large")
                data = await asyncio.to_thread(zf.read, info)
                name = original.rsplit("/", 1)[-1].split("_", 1)[-1] or "activity.fit"
                up = await accept_upload(db, imp.user_id, name, data, import_id=imp.id,
                                         import_meta=meta)  # fmt: skip
            except (KeyError, UploadRejected) as exc:
                totals["failed"] += 1
                failures.append(f"{meta['title'] or row.get('start_time')}: {exc}")
                continue
            if up.duplicate:
                totals["skipped"] += 1
                for held in meta["photos"]:
                    storage.delete(held["key"])
            else:
                totals["files"] += 1
                queued.append(up.source_file.id)
        else:
            made = await _manual(db, imp, user, row, meta, sport)
            totals["manual" if made else "skipped"] += 1
    imp.totals = {**totals, "failures": failures[:50]}
    return queued


async def _manual(db: AsyncSession, imp: Import, user: User, row: dict, meta: dict, sport: str):
    start, elapsed = _when(row.get("start_time")), _num(row.get("elapsed_s"))
    if start is None or not elapsed:
        return False
    dup = await db.scalar(
        select(Activity.id).where(
            Activity.user_id == imp.user_id,
            Activity.sport == sport,
            Activity.start_time.between(start - timedelta(seconds=60),
                                        start + timedelta(seconds=60)),
        )
    )  # fmt: skip
    if dup:
        await attach_pending_photos(db, await db.get(Activity, dup), meta["photos"])
        return False
    a = Activity(
        user_id=imp.user_id, source="manual", sport=sport, indoor=meta["indoor"],
        title=meta["title"] or "Imported activity", notes=meta["notes"], effort=meta["effort"],
        start_time=start, elapsed_s=elapsed, moving_s=_num(row.get("moving_s")) or elapsed,
        distance_m=_num(row.get("distance_m")), elevation_gain_m=_num(row.get("elevation_gain_m")),
        avg_hr=_num(row.get("avg_hr")) if user.hr_consent else None,
        location_name=row.get("location_name") if isinstance(row.get("location_name"), str)
        else None,
        totals_source="manual", visibility=meta["visibility"],
        extra={"imported_from": "fedisport"},
    )  # fmt: skip
    db.add(a)
    await db.flush()
    await set_activity_gear(db, imp.user_id, a, meta["gear_ids"])
    await attach_pending_photos(db, a, meta["photos"])
    return True
