"""Upload → SourceFile row (pending) → worker → Activity row.

The SourceFile row is the source of truth: the web request only stores the file and
commits the row; the job is deferred after commit, and a periodic sweep re-queues
anything still pending, so a crash between the two never loses an upload.
"""

import asyncio
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport import storage
from fedisport.config import get_settings
from fedisport.cpu import TooSlow, run_cpu
from fedisport.db.models import Activity, Gear, SourceFile, User
from fedisport.domain.analysis.runner import invalidate as invalidate_analysis
from fedisport.domain.laps import to_rows as lap_rows
from fedisport.domain.localtime import default_title, local_start
from fedisport.domain.photos import attach_pending_photos
from fedisport.domain.privacy import linestring, public_route, user_zones
from fedisport.domain.terms import drop_heart_rate
from fedisport.ingest.metrics import cumulative_distance, downsample, summarize
from fedisport.ingest.model import ParseError, Sample
from fedisport.ingest.parsers import parse


class UploadRejected(ValueError):
    """Message is safe to show to the user."""


@dataclass
class UploadResult:
    source_file: SourceFile
    duplicate: bool


async def accept_upload(
    db: AsyncSession,
    user_id: int,
    filename: str,
    data: bytes,
    *,
    import_id: int | None = None,
    import_meta: dict | None = None,
) -> UploadResult:
    """Store the encrypted original and a pending row. Caller commits, then defers the job."""
    if len(data) > get_settings().max_upload_bytes:
        raise UploadRejected("That file is too large")
    if not data:
        raise UploadRejected("That file is empty")
    digest = storage.sha256(data)
    existing = await db.scalar(
        select(SourceFile).where(SourceFile.user_id == user_id, SourceFile.sha256 == digest)
    )
    if existing:
        return UploadResult(existing, duplicate=True)
    key = f"{user_id}/{digest}"
    await asyncio.to_thread(storage.put, key, data)  # encryption + disk off the event loop
    row = SourceFile(
        user_id=user_id,
        sha256=digest,
        filename=filename[:200],
        size_bytes=len(data),
        storage_key=key,
        status="pending",
        import_id=import_id,
        import_meta=import_meta,
    )
    db.add(row)
    await db.flush()
    return UploadResult(row, duplicate=False)


def _streams(samples: list[Sample], recorded_by: str | None = None) -> dict:
    """Chart data without positions: time, distance, elevation, HR, cadence, power and
    temperature, with the device that measured it ("temp_by"). Whether a temperature is
    worth showing (a watch reads the wrist) is the owner's call, made when it's shown."""
    thin = downsample(samples, step_m=10)
    dist = cumulative_distance(thin)
    t0 = thin[0].time
    out = {
        "t": [round((s.time - t0).total_seconds()) for s in thin],
        "d": [round(d, 1) for d in dist],
        "ele": [None if s.ele is None else round(s.ele, 1) for s in thin],
        "hr": [s.hr for s in thin],
        "cad": [s.cadence for s in thin],
        "power": [s.power for s in thin],
    }
    if any(s.temp is not None for s in thin):
        out["temp"] = [None if s.temp is None else round(s.temp, 1) for s in thin]
        if recorded_by:
            out["temp_by"] = recorded_by
    return out


async def process_source_file(db: AsyncSession, source_file_id: int) -> Activity | None:
    """Worker side. Idempotent: a parsed or failed file is left alone."""
    sf = await db.get(SourceFile, source_file_id, with_for_update=True)
    if sf is None or sf.status != "pending":
        return None
    try:
        parsed = await run_cpu(parse, sf.filename, storage.get(sf.storage_key))
    except ParseError as exc:
        if (sf.import_meta or {}).get("garmin_row"):  # Garmin knows the totals anyway
            activity = await _garmin_without_track(db, sf)
            if activity is not None:
                return activity
        sf.status, sf.error = "failed", str(exc)
        return None
    except TooSlow:
        sf.status, sf.error = "failed", "This file took too long to read"
        return None
    except MemoryError:
        sf.status, sf.error = "failed", "This file needs too much memory to read"
        return None

    if await db.scalar(select(User.hr_consent).where(User.id == sf.user_id)) is False:
        drop_heart_rate(parsed.samples, parsed.laps)  # no consent: never stored
    s = summarize(parsed.samples, device=parsed.device)
    meta = sf.import_meta or {}
    if meta.get("sport"):  # the type chosen in the source app beats the file's guess
        parsed.sport = meta["sport"]
        parsed.indoor = parsed.indoor or bool(meta.get("indoor"))
    duplicate = await db.scalar(
        select(Activity.id).where(
            Activity.user_id == sf.user_id,
            Activity.sport == parsed.sport,
            Activity.start_time.between(
                s.start_time - timedelta(seconds=60), s.start_time + timedelta(seconds=60)
            ),
        )
    )
    if duplicate:  # e.g. the Garmin file you uploaded is also in your Strava archive
        sf.status, sf.error = "skipped", "Already in your log (same start time)"
        if meta.get("photos"):  # Strava had photos the existing activity doesn't: keep them
            await attach_pending_photos(db, await db.get(Activity, duplicate), meta["photos"])
        return None
    user = await db.get(User, sf.user_id)
    zones = await user_zones(db, sf.user_id)
    route = None if parsed.indoor else linestring(parsed.samples)
    local = local_start(s.start_time, parsed.utc_offset_min, user.timezone if user else "UTC")
    activity = Activity(
        user_id=sf.user_id,
        source="file",
        source_file_id=sf.id,
        sport=parsed.sport,
        indoor=parsed.indoor,
        title=(
            meta.get("title")
            or parsed.name
            or default_title(parsed.sport, local, parsed.indoor, parsed.sub_sport)
        )[:120],
        notes=meta.get("notes"),
        effort=meta.get("effort"),
        visibility=meta.get("visibility", "followers"),
        shares=meta.get("shares", "both"),
        extra=_extra_from(meta),
        start_time=s.start_time,
        elapsed_s=s.elapsed_s,
        moving_s=s.moving_s,
        timer_s=s.timer_s,
        utc_offset_min=parsed.utc_offset_min,
        distance_m=s.distance_m,
        elevation_gain_m=s.elevation_gain_m,
        elevation_loss_m=s.elevation_loss_m,
        avg_hr=s.avg_hr,
        max_hr=s.max_hr,
        avg_power=s.avg_power,
        totals_source=s.source,
        route=route,
        route_public=None
        if route is None
        else public_route(parsed.samples, zones, user.privacy_trim_m if user else 0.0),
        streams=_streams(parsed.samples, parsed.recorded_by),
        splits=[
            {"i": x.index, "m": round(x.distance_m, 1), "s": round(x.elapsed_s, 1)}
            for x in s.splits
        ],
        laps=lap_rows(parsed.laps, s.start_time),
    )
    if sf.import_id is not None or "gear_ids" in meta or meta.get("source"):
        # history (an archive import, or a Garmin history download: meta["source"]):
        # only the gear the source recorded, never today's defaults; or the gear they
        # picked before saving (none at all is a choice too)
        ids = meta.get("gear_ids") or []
        activity.gear = (
            list((await db.scalars(select(Gear).where(Gear.id.in_(ids)))).all()) if ids else []
        )
    else:
        # the sport's default active gear (e.g. your everyday running shoes)
        activity.gear = list(
            (
                await db.scalars(
                    select(Gear).where(
                        Gear.user_id == sf.user_id,
                        Gear.retired_on.is_(None),
                        Gear.default_for_sports.any(parsed.sport),
                    )
                )
            ).all()
        )
    db.add(activity)
    sf.status, sf.error = "parsed", None
    await db.flush()
    if meta.get("photos"):
        await attach_pending_photos(db, activity, meta["photos"])
    return activity


def _extra_from(meta: dict) -> dict:
    """What the upload's metadata adds to the activity: where history came from, or the
    connector that sent it in and the device that recorded it."""
    extra = {"imported_from": meta["source"]} if meta.get("source") else {}
    for key in ("via", "device"):
        if meta.get(key):
            extra[key] = meta[key]
    return extra


async def _garmin_without_track(db: AsyncSession, sf: SourceFile) -> Activity | None:
    from fedisport.db.models import GarminActivity
    from fedisport.domain.garmin import manual_from_summary

    row = await db.get(GarminActivity, sf.import_meta["garmin_row"])
    if row is None or row.user_id != sf.user_id:
        return None
    activity = await manual_from_summary(db, row)
    if activity is not None:  # a manual entry: not tied to the file (which has no track)
        sf.status, sf.error = "parsed", None
    return activity


GENERIC_TITLES = {"Run", "Ride", "Swim", "Walk", "Hike", "Ski", "Workout"}


async def reprocess_activity(db: AsyncSession, activity: Activity) -> bool:
    """Re-derive an activity from its stored original after parser improvements.
    Keeps the id, visibility, gear and any title the user chose."""
    if activity.source_file_id is None:
        return False
    sf = await db.get(SourceFile, activity.source_file_id)
    parsed = await run_cpu(parse, sf.filename, storage.get(sf.storage_key))
    user = await db.get(User, activity.user_id)
    if user.hr_consent is False:
        drop_heart_rate(parsed.samples, parsed.laps)
    s = summarize(parsed.samples, device=parsed.device)
    zones = await user_zones(db, activity.user_id)
    route = None if parsed.indoor else linestring(parsed.samples)
    local = local_start(s.start_time, parsed.utc_offset_min, user.timezone)
    if activity.title in GENERIC_TITLES:
        activity.title = (
            parsed.name or default_title(parsed.sport, local, parsed.indoor, parsed.sub_sport)
        )[:120]
    activity.sport, activity.indoor = parsed.sport, parsed.indoor
    activity.start_time, activity.utc_offset_min = s.start_time, parsed.utc_offset_min
    activity.elapsed_s, activity.moving_s, activity.timer_s = s.elapsed_s, s.moving_s, s.timer_s
    activity.distance_m, activity.totals_source = s.distance_m, s.source
    activity.elevation_gain_m, activity.elevation_loss_m = s.elevation_gain_m, s.elevation_loss_m
    activity.avg_hr, activity.max_hr, activity.avg_power = s.avg_hr, s.max_hr, s.avg_power
    activity.route = route
    activity.route_public = (
        None if route is None else public_route(parsed.samples, zones, user.privacy_trim_m)
    )
    activity.streams = _streams(parsed.samples, parsed.recorded_by)
    activity.splits = [
        {"i": x.index, "m": round(x.distance_m, 1), "s": round(x.elapsed_s, 1)} for x in s.splits
    ]
    activity.laps = lap_rows(parsed.laps, s.start_time)
    await invalidate_analysis(db, activity.id)  # new streams: best efforts etc. again
    return True


def _read_laps(filename: str, data: bytes) -> tuple[list, object] | None:
    """In the CPU pool: just the laps and the start they're measured from."""
    parsed = parse(filename, data)
    return parsed.laps, parsed.samples[0].time


async def backfill_laps(db: AsyncSession, batch: int = 25) -> int:
    """Read laps for activities stored before laps existed. Returns how many were
    looked at; 0 means done. GPX has no laps, so those are settled without parsing."""
    rows = (
        await db.execute(
            select(Activity, SourceFile)
            .join(SourceFile, SourceFile.id == Activity.source_file_id)
            .where(Activity.laps.is_(None))
            .order_by(Activity.start_time.desc())  # recent sessions first
            .limit(batch)
            .with_for_update(of=Activity, skip_locked=True)
        )
    ).all()

    async def read(sf: SourceFile) -> list:
        if sf.filename.lower().endswith(".gpx"):
            return []
        try:
            data = await asyncio.to_thread(storage.get, sf.storage_key)
            laps, start = await run_cpu(_read_laps, sf.filename, data)
        except (ParseError, TooSlow, MemoryError, OSError):
            return []  # it parsed once; don't retry a file that now fails forever
        # offsets from the first sample, the same reference the activity's start uses
        return lap_rows(laps, start)

    # the whole batch at once: the CPU pool bounds how many parse in parallel
    results = await asyncio.gather(*(read(sf) for _, sf in rows))
    owners = {a.user_id for a, _ in rows}
    no_hr = set(
        await db.scalars(select(User.id).where(User.id.in_(owners), User.hr_consent.is_(False)))
    ) if owners else set()  # fmt: skip
    for (activity, _), laps in zip(rows, results, strict=True):
        if activity.user_id in no_hr:
            laps = [{k: v for k, v in lap.items() if k not in ("hr", "max_hr")} for lap in laps]
        activity.laps = laps
    return len(rows)
