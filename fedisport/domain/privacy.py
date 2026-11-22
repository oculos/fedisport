"""Privacy zones and the endpoint trim, applied to stored activities.

Every public route is derived from the full one: route_public = trim(route, zones, trim_m).
Whenever zones or the trim change, all of a user's routes are recomputed, so a new zone
also protects activities uploaded before it existed.
"""

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.db.models import Activity, User
from fedisport.db.models import PrivacyZone as ZoneRow
from fedisport.ingest.metrics import haversine
from fedisport.ingest.model import Sample
from fedisport.ingest.privacy import PrivacyZone, trim

TRIM_CHOICES = (0, 200, 500, 1000)  # metres; offered in onboarding and settings
RADIUS_CHOICES = (200, 400, 800)


async def user_zones(db: AsyncSession, user_id: int) -> list[PrivacyZone]:
    rows = await db.execute(
        select(
            ZoneRow.radius_m,
            ZoneRow.extra_trim_m,
            func.ST_Y(ZoneRow.center).label("lat"),
            func.ST_X(ZoneRow.center).label("lon"),
        ).where(ZoneRow.user_id == user_id)
    )
    return [PrivacyZone(r.lat, r.lon, r.radius_m, r.extra_trim_m) for r in rows]


def linestring(samples: list[Sample], t0: datetime | None = None) -> str | None:
    """EWKT LINESTRING M: lon, lat, seconds since the activity started."""
    pts = [s for s in samples if s.has_position]
    if len(pts) < 2:
        return None
    t0 = t0 or samples[0].time
    coords = ",".join(f"{s.lon:.7f} {s.lat:.7f} {(s.time - t0).total_seconds():.1f}" for s in pts)
    return f"SRID=4326;LINESTRINGM({coords})"


def parse_linestring_m(wkt: str | None) -> list[tuple[float, float, float]]:
    """'LINESTRING M (lon lat m, ...)' → [(lat, lon, seconds)]."""
    if not wkt or "(" not in wkt:
        return []
    body = wkt[wkt.index("(") + 1 : wkt.rindex(")")]
    out = []
    for part in body.split(","):
        lon, lat, m = (float(x) for x in part.split())
        out.append((lat, lon, m))
    return out


def public_route(samples: list[Sample], zones: list[PrivacyZone], trim_m: float) -> str | None:
    # measure time from the real start, not the visible one
    return linestring(
        trim(samples, zones, min_trim_m=trim_m), t0=samples[0].time if samples else None
    )


async def recompute_public_routes(db: AsyncSession, user_id: int) -> int:
    """Re-derive route_public for every activity of the user. Returns how many changed."""
    user = await db.get(User, user_id)
    if user is None:
        return 0
    zones = await user_zones(db, user_id)
    rows = await db.execute(
        select(Activity.id, func.ST_AsText(Activity.route)).where(
            Activity.user_id == user_id, Activity.route.is_not(None)
        )
    )
    epoch = datetime(2000, 1, 1, tzinfo=UTC)
    n = 0
    for activity_id, wkt in rows:
        samples = [
            Sample(time=epoch + timedelta(seconds=m), lat=lat, lon=lon)
            for lat, lon, m in parse_linestring_m(wkt)
        ]
        await db.execute(
            update(Activity)
            .where(Activity.id == activity_id)
            .values(route_public=public_route(samples, zones, user.privacy_trim_m))
        )
        n += 1
    return n


async def add_zone(
    db: AsyncSession, user_id: int, lat: float, lon: float, radius_m: float, label: str
) -> ZoneRow:
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("coordinates out of range")
    if radius_m not in RADIUS_CHOICES:
        raise ValueError("unsupported radius")
    zone = ZoneRow(
        user_id=user_id,
        label=(label or "Private area").strip()[:40],
        center=f"SRID=4326;POINT({lon:.6f} {lat:.6f})",
        radius_m=radius_m,
        # chosen once and stored: the trim never stops exactly on the circle, so the
        # zone's centre can't be reconstructed from where public routes begin
        extra_trim_m=50 + secrets.randbelow(201),
    )
    db.add(zone)
    await db.flush()
    return zone


@dataclass
class ZoneSuggestion:
    lat: float
    lon: float
    count: int  # how many activities start or end here


async def suggest_zones(
    db: AsyncSession, user_id: int, cluster_m: float = 250, min_count: int = 2
) -> list[ZoneSuggestion]:
    """Places where your activities keep starting or ending that no zone covers yet.
    Usually that's home or work."""
    rows = await db.execute(
        select(
            func.ST_Y(func.ST_StartPoint(Activity.route)),
            func.ST_X(func.ST_StartPoint(Activity.route)),
            func.ST_Y(func.ST_EndPoint(Activity.route)),
            func.ST_X(func.ST_EndPoint(Activity.route)),
        ).where(Activity.user_id == user_id, Activity.route.is_not(None))
    )
    points = [p for r in rows for p in ((r[0], r[1]), (r[2], r[3]))]
    zones = await user_zones(db, user_id)
    clusters: list[list[tuple[float, float]]] = []
    for lat, lon in points:
        if any(haversine(z.lat, z.lon, lat, lon) <= z.radius_m for z in zones):
            continue
        for c in clusters:
            clat, clon = c[0]
            if haversine(clat, clon, lat, lon) <= cluster_m:
                c.append((lat, lon))
                break
        else:
            clusters.append([(lat, lon)])
    out = []
    for c in clusters:
        if len(c) >= min_count:
            lat = sum(p[0] for p in c) / len(c)
            lon = sum(p[1] for p in c) / len(c)
            out.append(ZoneSuggestion(lat, lon, len(c)))
    return sorted(out, key=lambda s: -s.count)
