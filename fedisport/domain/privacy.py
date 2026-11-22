"""Privacy zones and the endpoint trim, applied to stored activities.

Every public route is derived from the full one: route_public = trim(route, zones, trim_m).
Whenever zones or the trim change, all of a user's routes are recomputed, so a new zone
also protects activities uploaded before it existed.
"""

import secrets
from dataclasses import dataclass, field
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


async def user_zones(
    db: AsyncSession, user_id: int, include_visible: bool = False
) -> list[PrivacyZone]:
    """The places routes are cut at. With include_visible, also the places the user
    chose to leave visible (used so suggestions don't offer them again)."""
    q = select(
        ZoneRow.radius_m,
        ZoneRow.extra_trim_m,
        func.ST_Y(ZoneRow.center).label("lat"),
        func.ST_X(ZoneRow.center).label("lon"),
    ).where(ZoneRow.user_id == user_id)
    if not include_visible:
        q = q.where(ZoneRow.hidden.is_(True))
    rows = await db.execute(q)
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
    db: AsyncSession,
    user_id: int,
    lat: float,
    lon: float,
    radius_m: float,
    label: str,
    hidden: bool = True,
) -> ZoneRow:
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("coordinates out of range")
    if radius_m not in RADIUS_CHOICES:
        raise ValueError("unsupported radius")
    zone = ZoneRow(
        user_id=user_id,
        label=(label or "").strip()[:40] or ("Private area" if hidden else "Visible place"),
        hidden=hidden,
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
    count: int  # how many activity starts/ends fall here
    activity_ids: list[int] = field(default_factory=list)  # newest first
    first_seen: datetime | None = None
    last_seen: datetime | None = None

    @property
    def period(self) -> str:
        """'2017–2019', 'since 2021', or '2024' — helps tell home from an old workplace."""
        if not self.first_seen or not self.last_seen:
            return ""
        a, b = self.first_seen.year, self.last_seen.year
        if b >= datetime.now(UTC).year - 1:
            return f"since {a}" if a < b else str(b)
        return f"{a}–{b}" if a < b else str(a)


async def suggest_zones(
    db: AsyncSession, user_id: int, cluster_m: float = 250, min_count: int = 3
) -> list[ZoneSuggestion]:
    """Places where at least `min_count` *different* activities start or end, that no
    saved place covers yet. Usually that's home or work; a single loop (start and end
    in one spot) or a couple of runs on holiday don't qualify. Most recently used first.
    Reads the stored start/end points, not whole routes."""
    rows = (
        await db.execute(
            select(
                Activity.id,
                Activity.start_time,
                func.ST_Y(Activity.start_point),
                func.ST_X(Activity.start_point),
                func.ST_Y(Activity.end_point),
                func.ST_X(Activity.end_point),
            )
            .where(Activity.user_id == user_id, Activity.start_point.is_not(None))
            .order_by(Activity.start_time.desc())
        )
    ).all()
    zones = await user_zones(db, user_id, include_visible=True)  # never re-offer a saved place
    clusters: list[dict] = []
    for activity_id, started, *coords in rows:
        for lat, lon in ((coords[0], coords[1]), (coords[2], coords[3])):
            if lat is None or any(
                haversine(z.lat, z.lon, lat, lon) <= max(z.radius_m, cluster_m) for z in zones
            ):
                continue
            for c in clusters:
                if haversine(c["lat0"], c["lon0"], lat, lon) <= cluster_m:
                    c["pts"].append((lat, lon))
                    if activity_id not in c["ids"]:
                        c["ids"].append(activity_id)
                    c["first"] = min(c["first"], started)
                    c["last"] = max(c["last"], started)
                    break
            else:
                clusters.append(
                    {
                        "lat0": lat,
                        "lon0": lon,
                        "pts": [(lat, lon)],
                        "ids": [activity_id],
                        "first": started,
                        "last": started,
                    }
                )
    out = []
    for c in clusters:
        if len(c["ids"]) >= min_count:
            lat = sum(p[0] for p in c["pts"]) / len(c["pts"])
            lon = sum(p[1] for p in c["pts"]) / len(c["pts"])
            out.append(ZoneSuggestion(lat, lon, len(c["pts"]), c["ids"], c["first"], c["last"]))
    return sorted(out, key=lambda s: (s.last_seen, s.count), reverse=True)


SKETCH_HALF_M = 900  # the sketch shows ±900 m around the suggested spot
SKETCH_W, SKETCH_H = 240, 180


async def suggestion_sketch(db: AsyncSession, user_id: int, s: ZoneSuggestion) -> dict:
    """A small map drawn from the owner's own routes near the spot: no tile server
    learns where it is. Routes are cut to the area in the database, so only a few
    hundred metres of each are read."""
    import math
    import re

    ids = s.activity_ids[:12]
    m_per_deg_lat = 111_320.0
    m_per_deg_lon = 111_320.0 * math.cos(math.radians(s.lat))
    # clip to a box a little larger than the sketch (box clipping is fast and robust;
    # intersecting with a geography circle returned empty lines for some tracks)
    dlat = SKETCH_HALF_M * 1.2 / m_per_deg_lat
    dlon = SKETCH_HALF_M * 1.2 * (SKETCH_W / SKETCH_H) / m_per_deg_lon
    box = func.ST_MakeEnvelope(s.lon - dlon, s.lat - dlat, s.lon + dlon, s.lat + dlat, 4326)
    rows = (
        await db.execute(
            select(
                Activity.id,
                Activity.title,
                Activity.start_time,
                func.ST_AsText(
                    func.ST_Force2D(
                        func.ST_ClipByBox2D(func.ST_Simplify(Activity.route, 0.00002), box)
                    )
                ),
            ).where(Activity.user_id == user_id, Activity.id.in_(ids))
        )
    ).all()
    m_per_px = (2 * SKETCH_HALF_M) / SKETCH_W

    def px(lon: float, lat: float) -> str:
        x = SKETCH_W / 2 + (lon - s.lon) * m_per_deg_lon / m_per_px
        y = SKETCH_H / 2 - (lat - s.lat) * m_per_deg_lat / m_per_px
        return f"{x:.1f},{y:.1f}"

    paths = []
    for _id, _title, _start, wkt in rows:
        for run in re.findall(r"\(([^()]+)\)", wkt or ""):  # LINESTRING or MULTILINESTRING
            pts = [p.split() for p in run.split(",")]
            if len(pts) >= 2:
                paths.append("M" + " L".join(px(float(x), float(y)) for x, y in pts))
    by_id = {r[0]: r for r in rows}
    links = [{"id": i, "title": by_id[i][1], "when": by_id[i][2]} for i in ids[:3] if i in by_id]
    return {
        "paths": paths,
        "m_per_px": round(m_per_px, 3),
        "w": SKETCH_W,
        "h": SKETCH_H,
        "links": links,
        "more": max(0, len(s.activity_ids) - len(links)),
        "osm": f"https://www.openstreetmap.org/?mlat={s.lat:.5f}&mlon={s.lon:.5f}#map=17/{s.lat:.5f}/{s.lon:.5f}",
    }
