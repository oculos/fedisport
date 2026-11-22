"""Upload → SourceFile row (pending) → worker → Activity row.

The SourceFile row is the source of truth: the web request only stores the file and
commits the row; the job is deferred after commit, and a periodic sweep re-queues
anything still pending, so a crash between the two never loses an upload.
"""

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport import storage
from fedisport.config import get_settings
from fedisport.db.models import Activity, Gear, SourceFile
from fedisport.db.models import PrivacyZone as ZoneRow
from fedisport.ingest.metrics import cumulative_distance, downsample, summarize
from fedisport.ingest.model import ParseError, Sample
from fedisport.ingest.parsers import parse
from fedisport.ingest.privacy import PrivacyZone, trim

SPORT_TITLES = {
    "run": "Run",
    "ride": "Ride",
    "swim": "Swim",
    "walk": "Walk",
    "hike": "Hike",
    "ski": "Ski",
    "other": "Workout",
}


class UploadRejected(ValueError):
    """Message is safe to show to the user."""


@dataclass
class UploadResult:
    source_file: SourceFile
    duplicate: bool


async def accept_upload(db: AsyncSession, user_id: int, filename: str, data: bytes) -> UploadResult:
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
    storage.put(key, data)
    row = SourceFile(
        user_id=user_id,
        sha256=digest,
        filename=filename[:200],
        size_bytes=len(data),
        storage_key=key,
        status="pending",
    )
    db.add(row)
    await db.flush()
    return UploadResult(row, duplicate=False)


def _linestring(samples: list[Sample]) -> str | None:
    pts = [s for s in samples if s.has_position]
    if len(pts) < 2:
        return None
    return "SRID=4326;LINESTRING(" + ",".join(f"{s.lon:.7f} {s.lat:.7f}" for s in pts) + ")"


def _streams(samples: list[Sample]) -> dict:
    """Chart data without positions: time, distance, elevation, HR, cadence, power."""
    thin = downsample(samples, step_m=10)
    dist = cumulative_distance(thin)
    t0 = thin[0].time
    return {
        "t": [round((s.time - t0).total_seconds()) for s in thin],
        "d": [round(d, 1) for d in dist],
        "ele": [None if s.ele is None else round(s.ele, 1) for s in thin],
        "hr": [s.hr for s in thin],
        "cad": [s.cadence for s in thin],
        "power": [s.power for s in thin],
    }


async def process_source_file(db: AsyncSession, source_file_id: int) -> Activity | None:
    """Worker side. Idempotent: a parsed or failed file is left alone."""
    sf = await db.get(SourceFile, source_file_id, with_for_update=True)
    if sf is None or sf.status != "pending":
        return None
    try:
        parsed = parse(sf.filename, storage.get(sf.storage_key))
    except ParseError as exc:
        sf.status, sf.error = "failed", str(exc)
        return None

    s = summarize(parsed.samples, device=parsed.device)
    zones = [
        PrivacyZone(lat=z.lat, lon=z.lon, radius_m=z.radius_m, extra_trim_m=z.extra_trim_m)
        for z in (
            await db.execute(
                select(
                    ZoneRow.radius_m,
                    ZoneRow.extra_trim_m,
                    func.ST_Y(ZoneRow.center).label("lat"),
                    func.ST_X(ZoneRow.center).label("lon"),
                ).where(ZoneRow.user_id == sf.user_id)
            )
        ).all()
    ]
    route = None if parsed.indoor else _linestring(parsed.samples)
    activity = Activity(
        user_id=sf.user_id,
        source="file",
        source_file_id=sf.id,
        sport=parsed.sport,
        indoor=parsed.indoor,
        title=parsed.name or f"{SPORT_TITLES.get(parsed.sport, 'Workout')}",
        start_time=s.start_time,
        elapsed_s=s.elapsed_s,
        moving_s=s.moving_s,
        timer_s=s.timer_s,
        distance_m=s.distance_m,
        elevation_gain_m=s.elevation_gain_m,
        elevation_loss_m=s.elevation_loss_m,
        avg_hr=s.avg_hr,
        max_hr=s.max_hr,
        avg_power=s.avg_power,
        totals_source=s.source,
        route=route,
        route_public=None if route is None else _linestring(trim(parsed.samples, zones)),
        streams=_streams(parsed.samples),
        splits=[
            {"i": x.index, "m": round(x.distance_m, 1), "s": round(x.elapsed_s, 1)}
            for x in s.splits
        ],
    )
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
    return activity
