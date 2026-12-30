"""Import a Strava account archive ("Download or Delete Your Account" → request archive).

What we read from the zip (videos and everything else are ignored):
  activities.csv   one row per activity; "Filename" points into activities/
  activities/      originals as .fit.gz, .gpx(.gz), .tcx(.gz)
  bikes.csv, shoes.csv   the gear list
  media/                 photos listed in the "Media" column (metadata is stripped)

Everything in the archive is untrusted: member sizes are capped before reading,
gzip is decompressed with a cap, and nothing is ever extracted to disk by name.
"""

import asyncio
import csv
import gzip
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport import storage
from fedisport.config import get_settings
from fedisport.db.models import Activity, Gear, Import, SourceFile
from fedisport.domain.gear import set_activity_gear
from fedisport.domain.ingest import UploadRejected, accept_upload
from fedisport.domain.photos import attach_pending_photos

MAX_ROWS = 20_000

STRAVA_SPORTS = {
    "run": "run",
    "trail run": "run",
    "virtual run": "run",
    "trailrun": "run",
    "ride": "ride",
    "virtual ride": "ride",
    "gravel ride": "ride",
    "mountain bike ride": "ride",
    "e-bike ride": "ride",
    "e-mountain bike ride": "ride",
    "velomobile": "ride",
    "handcycle": "ride",
    "virtualride": "ride",
    "ebikeride": "ride",
    "swim": "swim",
    "walk": "walk",
    "hike": "hike",
    "alpine ski": "alpine_ski",
    "backcountry ski": "alpine_ski",
    "nordic ski": "ski",
    "snowboard": "alpine_ski",
    "alpineski": "alpine_ski",
    "backcountryski": "alpine_ski",
    "nordicski": "ski",
    "weight training": "strength",
    "weighttraining": "strength",
    "crossfit": "strength",
    "yoga": "yoga",
    "pilates": "yoga",
}
INDOOR_TYPES = {"virtual run", "virtual ride", "virtualride", "virtualrun"}
GEAR_TYPE_FOR_SPORT = {
    "run": "shoes",
    "walk": "shoes",
    "hike": "shoes",
    "ride": "bike",
    "ski": "skis",
    "alpine_ski": "skis",
}


class ArchiveError(ValueError):
    """Message is safe to show to the user."""


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def _num(text: str | None) -> float | None:
    text = (text or "").strip().replace(",", "")
    try:
        return float(text) if text else None
    except ValueError:
        return None


def _date(text: str) -> datetime | None:
    """Strava writes e.g. 'Nov 14, 2026, 9:12:00 AM' (UTC)."""
    for fmt in ("%b %d, %Y, %I:%M:%S %p", "%b %d, %Y, %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text.strip(), fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


@dataclass
class Row:
    strava_id: str
    start: datetime | None
    name: str
    sport: str
    indoor: bool
    description: str
    gear_name: str
    filename: str  # path inside the zip, or "" for manual activities
    elapsed_s: float | None
    moving_s: float | None
    distance_m: float | None
    elevation_m: float | None
    commute: bool
    media: list[str] = field(default_factory=list)  # photo paths inside the zip


@dataclass
class Archive:
    rows: list[Row] = field(default_factory=list)
    gear: list[dict] = field(default_factory=list)  # {name, brand, model, type}
    captions: dict[str, str] = field(default_factory=dict)  # media path → caption


def _reader(zf: zipfile.ZipFile, name: str) -> list[list[str]] | None:
    member = next((m for m in zf.infolist() if m.filename.lower().endswith(name)), None)
    if member is None:
        return None
    if member.file_size > 50 * 1024 * 1024:
        raise ArchiveError(f"{name} is unexpectedly large")
    text = zf.read(member).decode("utf-8-sig", errors="replace")
    return list(csv.reader(io.StringIO(text)))


def read_archive(zf: zipfile.ZipFile) -> Archive:
    table = _reader(zf, "activities.csv")
    if not table:
        raise ArchiveError("This doesn't look like a Strava archive: no activities.csv inside")
    header = [_norm(h) for h in table[0]]

    def col(name: str, nth: int = 0) -> int | None:
        hits = [i for i, h in enumerate(header) if h == name]
        return hits[nth] if len(hits) > nth else None

    # Strava repeats some names: the first "distance" is km, a later one is metres
    c = {
        "id": col("activity id"),
        "date": col("activity date"),
        "name": col("activity name"),
        "type": col("activity type"),
        "desc": col("activity description"),
        "elapsed": col("elapsed time"),
        "moving": col("moving time"),
        "distance_km": col("distance"),
        "distance_m": col("distance", 1),
        "elev": col("elevation gain"),
        "gear": col("activity gear"),
        "file": col("filename"),
        "commute": col("commute"),
        "media": col("media"),
    }
    if c["date"] is None or c["type"] is None:
        raise ArchiveError("activities.csv is missing the date or type column")

    def get(row: list[str], key: str) -> str:
        i = c[key]
        return row[i] if i is not None and i < len(row) else ""

    archive = Archive()
    for row in table[1 : MAX_ROWS + 1]:
        if not any(row):
            continue
        kind = _norm(get(row, "type"))
        dist_m = _num(get(row, "distance_m"))
        if dist_m is None:
            km = _num(get(row, "distance_km"))
            dist_m = km * 1000 if km is not None else None
        archive.rows.append(
            Row(
                strava_id=get(row, "id"),
                start=_date(get(row, "date")),
                name=get(row, "name").strip(),
                sport=STRAVA_SPORTS.get(kind, "other"),
                indoor=kind in INDOOR_TYPES,
                description=get(row, "desc").strip(),
                gear_name=get(row, "gear").strip(),
                filename=get(row, "file").strip(),
                elapsed_s=_num(get(row, "elapsed")),
                moving_s=_num(get(row, "moving")),
                distance_m=dist_m,
                elevation_m=_num(get(row, "elev")),
                commute=get(row, "commute").strip().lower() in ("true", "1", "yes"),
                media=[m.strip() for m in get(row, "media").split("|") if m.strip()][:10],
            )
        )

    media = _reader(zf, "media.csv")  # "Media Filename", "Media Caption"
    if media and len(media) > 1:
        mh = [_norm(x) for x in media[0]]
        if "media filename" in mh and "media caption" in mh:
            fi, ci = mh.index("media filename"), mh.index("media caption")
            for r in media[1:]:
                if len(r) > max(fi, ci) and r[ci].strip():
                    archive.captions[r[fi].strip()] = r[ci].strip()[:500]

    for fname, gtype in (("bikes.csv", "bike"), ("shoes.csv", "shoes")):
        t = _reader(zf, fname)
        if not t or len(t) < 2:
            continue
        h = [_norm(x) for x in t[0]]

        def pick(r: list[str], *names: str, h=h) -> str:
            for n in names:
                if n in h and h.index(n) < len(r):
                    return r[h.index(n)].strip()
            return ""

        for r in t[1:]:
            name = pick(r, "bike name", "shoe name", "name")
            brand = pick(r, "bike brand", "shoe brand", "brand")
            model = pick(r, "bike model", "shoe model", "model")
            if name or brand or model:
                archive.gear.append({"name": name, "brand": brand, "model": model, "type": gtype})
    return archive


def read_member(zf: zipfile.ZipFile, path: str) -> tuple[str, bytes]:
    """Bytes of an activity file, gunzipped with a cap. Returns (filename, data)."""
    cap = get_settings().max_upload_bytes
    try:
        member = zf.getinfo(path)
    except KeyError:
        raise UploadRejected("The file listed for this activity isn't in the archive") from None
    if member.file_size > cap * 4:
        raise UploadRejected("That file is too large")
    data = zf.read(member)
    name = path.rsplit("/", 1)[-1]
    if name.lower().endswith(".gz"):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
            data = gz.read(cap + 1)
        name = name[:-3]
    if len(data) > cap:
        raise UploadRejected("That file is too large")
    return name, data


def _gear_keys(g: dict) -> set[str]:
    """Strava shows gear by name, or by brand + model when unnamed; match any of them."""
    name, brand, model = g["name"], g["brand"], g["model"]
    keys = {name, f"{brand} {model}", f"{brand} {model} {name}", f"{name} ({brand} {model})"}
    return {_norm(k) for k in keys if _norm(k)}


async def _ensure_gear(db: AsyncSession, user_id: int, archive: Archive) -> dict[str, int]:
    """Create the archive's gear (reusing items you already have by name) and return
    {normalised name: gear id} for matching the per-activity gear column."""
    existing = {
        _norm(g.name): g
        for g in (await db.scalars(select(Gear).where(Gear.user_id == user_id))).all()
    }
    lookup: dict[str, int] = {}
    for g in archive.gear:
        label = g["name"] or f"{g['brand']} {g['model']}".strip()
        item = existing.get(_norm(label))
        if item is None:
            item = Gear(
                user_id=user_id,
                type=g["type"],
                name=label[:60],
                model=f"{g['brand']} {g['model']}".strip()[:80] or None,
                notes="Imported from Strava",
            )
            db.add(item)
            await db.flush()
            existing[_norm(label)] = item
        for key in _gear_keys(g):
            lookup[key] = item.id
    return lookup


async def _gear_for(db, user_id: int, row: Row, lookup: dict[str, int], created: list) -> list[int]:
    if not row.gear_name:
        return []
    gid = lookup.get(_norm(row.gear_name))
    if gid is None:  # named in an activity but missing from bikes.csv/shoes.csv
        item = Gear(
            user_id=user_id,
            type=GEAR_TYPE_FOR_SPORT.get(row.sport, "other"),
            name=row.gear_name[:60],
            notes="Imported from Strava",
        )
        db.add(item)
        await db.flush()
        gid = lookup[_norm(row.gear_name)] = item.id
        created.append(item.id)
    return [gid]


PHOTO_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif")


def _stash_photos(
    zf: zipfile.ZipFile, imp: Import, row: Row, captions: dict[str, str]
) -> list[dict]:
    """Copy a row's photos out of the archive (it's deleted after unpacking) into
    encrypted holding storage; ingest turns them into stripped photos later."""
    keys = []
    for n, path in enumerate(row.media):
        if not path.lower().endswith(PHOTO_EXTENSIONS):
            continue  # videos and other media are skipped
        try:
            member = zf.getinfo(path)
        except KeyError:
            continue
        if member.file_size > 25 * 1024 * 1024:
            continue
        key = f"{imp.user_id}/pending-photos/{imp.id}-{row.strava_id or 'x'}-{n}"
        storage.put(key, zf.read(member))
        keys.append({"key": key, "alt": captions.get(path)})  # captions become alt text
    return keys


async def run_import(db: AsyncSession, imp: Import, on_progress=None) -> list[int]:
    """Unpack the archive into source files (queued for the ingest worker) and manual
    activities. Returns the source file ids to enqueue."""
    totals = {"rows": 0, "files": 0, "manual": 0, "skipped": 0, "failed": 0, "gear": 0}
    totals["photos"] = 0
    failures: list[str] = []
    queued: list[int] = []
    try:
        zf = zipfile.ZipFile(imp.archive_path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise ArchiveError("That isn't a readable zip file") from exc
    with zf:
        from fedisport.domain import fedisport_import

        if fedisport_import.is_export(set(zf.namelist())):  # moving here from a Fedisport
            return await fedisport_import.run(db, imp, zf, on_progress)
        archive = read_archive(zf)
        totals["rows"] = len(archive.rows)
        before = await db.scalar(select(func.count(Gear.id)).where(Gear.user_id == imp.user_id))
        lookup = await _ensure_gear(db, imp.user_id, archive)
        extra_gear: list[int] = []
        for n, row in enumerate(archive.rows, start=1):
            if on_progress and (n % 25 == 0 or n == len(archive.rows)):
                await on_progress(n, len(archive.rows))
            gear_ids = await _gear_for(db, imp.user_id, row, lookup, extra_gear)
            meta = {
                "source": "strava",
                "strava_id": row.strava_id,
                "title": row.name or None,
                "notes": row.description or None,
                "visibility": imp.visibility,
                "gear_ids": gear_ids,
                # the type chosen on Strava beats whatever sport the file claims
                "sport": row.sport if row.sport != "other" else None,
                "indoor": row.indoor,
                "photos": await asyncio.to_thread(_stash_photos, zf, imp, row, archive.captions),
            }
            totals["photos"] += len(meta["photos"])
            if row.filename:
                try:
                    name, data = await asyncio.to_thread(read_member, zf, row.filename)
                    up = await accept_upload(
                        db, imp.user_id, name, data, import_id=imp.id, import_meta=meta
                    )
                except UploadRejected as exc:
                    totals["failed"] += 1
                    failures.append(f"{row.name or row.strava_id}: {exc}")
                    continue
                if up.duplicate:
                    totals["skipped"] += 1
                    for held in meta["photos"]:  # same file already imported: drop the copies
                        storage.delete(held["key"])
                else:
                    totals["files"] += 1
                    queued.append(up.source_file.id)
            else:
                created = await _manual_from_row(db, imp, row, meta)
                totals["manual" if created else "skipped"] += 1
        after = await db.scalar(select(func.count(Gear.id)).where(Gear.user_id == imp.user_id))
        totals["gear"] = (after or 0) - (before or 0)
    imp.totals = {**totals, "failures": failures[:50]}
    return queued


async def _manual_from_row(db: AsyncSession, imp: Import, row: Row, meta: dict) -> bool:
    """Strava activities without a file (entered by hand there) become manual entries."""
    if row.start is None or not row.elapsed_s:
        return False
    dup = await db.scalar(
        select(Activity.id).where(
            Activity.user_id == imp.user_id,
            Activity.sport == row.sport,
            Activity.start_time.between(
                row.start - timedelta(seconds=60), row.start + timedelta(seconds=60)
            ),
        )
    )
    if dup:
        existing = await db.get(Activity, dup)
        await attach_pending_photos(db, existing, meta.get("photos") or [])
        return False
    activity = Activity(
        user_id=imp.user_id,
        source="manual",
        sport=row.sport,
        indoor=row.indoor,
        title=(row.name or "Imported activity")[:120],
        notes=row.description or None,
        start_time=row.start,
        elapsed_s=row.elapsed_s,
        moving_s=row.moving_s or row.elapsed_s,
        distance_m=row.distance_m if row.sport not in ("strength", "yoga") else None,
        elevation_gain_m=row.elevation_m,
        totals_source="manual",
        extra={"imported_from": "strava", "strava_id": row.strava_id},
        visibility=imp.visibility,
    )
    db.add(activity)
    await db.flush()
    await set_activity_gear(db, imp.user_id, activity, meta["gear_ids"])
    await attach_pending_photos(db, activity, meta.get("photos") or [])
    return True


RATE_WINDOW_S = 120


async def progress(db: AsyncSession, imp: Import) -> dict:
    """Live state for the progress page: phase, counts, rate and time left.

    The rate is measured over the last couple of minutes, so the estimate adapts as the
    mix changes (photo-heavy activities are slower than plain ones)."""
    now = datetime.now(UTC)
    by = dict(
        (
            await db.execute(
                select(SourceFile.status, func.count())
                .where(SourceFile.import_id == imp.id)
                .group_by(SourceFile.status)
            )
        ).all()
    )
    totals = imp.totals or {}
    pending = by.get("pending", 0)
    files_total = sum(by.values())
    processed = files_total - pending

    phase = {
        "pending": "waiting",
        "running": "unpacking",
        "failed": "failed",
        "cancelled": "cancelled",
    }.get(imp.status, "processing" if pending else "finished")

    rate = eta_s = None
    if phase == "unpacking" and imp.started_at and imp.unpacked:
        elapsed = (now - imp.started_at).total_seconds()
        rate = imp.unpacked / elapsed if elapsed > 0 else None
        if rate and imp.rows_total:
            eta_s = (imp.rows_total - imp.unpacked) / rate
    elif phase == "processing":
        since = now - timedelta(seconds=RATE_WINDOW_S)
        recent, first = (
            await db.execute(
                select(func.count(), func.min(SourceFile.processed_at)).where(
                    SourceFile.import_id == imp.id, SourceFile.processed_at >= since
                )
            )
        ).one()
        if recent and first:
            window = max(10.0, (now - first).total_seconds())
            rate = recent / window
            eta_s = pending / rate

    errors = (
        await db.scalars(
            select(SourceFile.filename + ": " + SourceFile.error)
            .where(SourceFile.import_id == imp.id, SourceFile.status == "failed")
            .limit(20)
        )
    ).all()
    took_s = (
        (imp.finished_at - imp.started_at).total_seconds()
        if imp.finished_at and imp.started_at
        else None
    )
    return {
        "phase": phase,
        "pending": pending,
        "processed": processed,
        "files_total": files_total,
        "unpacked": imp.unpacked,
        "rows_total": imp.rows_total,
        "rate": rate,
        "eta_s": eta_s,
        "took_s": took_s,
        "parsed": by.get("parsed", 0),
        "skipped": by.get("skipped", 0) + totals.get("skipped", 0),
        "failed": by.get("failed", 0) + totals.get("failed", 0),
        "manual": totals.get("manual", 0),
        "gear": totals.get("gear", 0),
        "photos": totals.get("photos", 0),
        "errors": list(errors) + totals.get("failures", []),
    }


async def cancel_import(db: AsyncSession, imp: Import) -> int:
    """Stop an import that is processing: files not yet processed are dropped (with any
    photos held for them). Activities already created stay. Returns how many dropped."""
    if imp.status != "done" or imp.finished_at is not None:
        raise ArchiveError("Only an import that is still processing can be cancelled")
    pending = (
        await db.scalars(
            select(SourceFile).where(SourceFile.import_id == imp.id, SourceFile.status == "pending")
        )
    ).all()
    now = datetime.now(UTC)
    for sf in pending:
        storage.delete(sf.storage_key)
        for held in (sf.import_meta or {}).get("photos") or []:
            storage.delete(held["key"] if isinstance(held, dict) else held)
        sf.status, sf.error, sf.processed_at = "skipped", "Import cancelled", now
    imp.status, imp.finished_at = "cancelled", now
    return len(pending)
