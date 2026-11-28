"""Self-hosted basemap tiles (OpenStreetMap vector tiles from Protomaps).

Two ways to get them (FEDISPORT_MAPS):

- "regions" (default when enabled): only the areas activities are in. The world is cut
  into 0.5° × 0.5° cells; for each cell an activity touches, the go-pmtiles CLI extracts
  that box from the remote planet file using HTTP range requests (a dense city cell up
  to street level is ~25 MB and takes ~15 s), within a disk budget. The planet's host
  learns which coarse boxes this server fetched, once each, from the server's address;
  never which views anyone opens.
- "planet": a whole-planet file downloaded by the admin (~140 GB). Nothing is fetched
  on demand and nobody learns anything.

Browsers only ever ask this server for tiles (/tiles/z/x/y.mvt).
"""

import asyncio
import logging
import math
import os
import time
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.db.models import Activity, MapRegion

log = logging.getLogger(__name__)

CELL_DEG = 0.5
BUILDS_INDEX = "https://build-metadata.protomaps.dev/builds.json"
BUILDS_BASE = "https://build.protomaps.com/"
EXTRACT_TIMEOUT_S = 15 * 60


# --- cells ----------------------------------------------------------------------------


def cell_name(lat0: float, lon0: float) -> str:
    return f"{lat0:g},{lon0:g}"


def cell_bbox(cell: str) -> tuple[float, float, float, float]:
    """(min_lon, min_lat, max_lon, max_lat)"""
    lat0, lon0 = (float(v) for v in cell.split(","))
    return lon0, lat0, lon0 + CELL_DEG, lat0 + CELL_DEG


def cells_for_bbox(min_lon: float, min_lat: float, max_lon: float, max_lat: float) -> list[str]:
    def floor_cell(v: float) -> float:
        return math.floor(v / CELL_DEG) * CELL_DEG

    out = []
    lat = floor_cell(min_lat)
    while lat <= max_lat:
        lon = floor_cell(min_lon)
        while lon <= max_lon:
            out.append(cell_name(round(lat, 4), round(lon, 4)))
            lon += CELL_DEG
        lat += CELL_DEG
    return out


def tile_bbox(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    n = 2**z

    def lat(yy: int) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * yy / n))))

    return x / n * 360 - 180, lat(y + 1), (x + 1) / n * 360 - 180, lat(y)


# --- planning and fetching --------------------------------------------------------------


async def plan_regions(db: AsyncSession) -> int:
    """Queue every cell that a public route touches and that isn't known yet: ours, and
    those of workouts from people elsewhere that we keep."""
    from fedisport.db.models import RemoteActivity

    rows = []
    for col in (Activity.route_public, RemoteActivity.route):
        rows += (
            await db.execute(
                select(
                    func.ST_XMin(func.ST_Envelope(col)),
                    func.ST_YMin(func.ST_Envelope(col)),
                    func.ST_XMax(func.ST_Envelope(col)),
                    func.ST_YMax(func.ST_Envelope(col)),
                ).where(col.is_not(None))
            )
        ).all()
    wanted = {c for r in rows for c in cells_for_bbox(*r)}
    if not wanted:
        return 0
    known = set((await db.scalars(select(MapRegion.cell).where(MapRegion.cell.in_(wanted)))).all())
    new = wanted - known
    if new:
        await db.execute(insert(MapRegion), [{"cell": c, "status": "pending"} for c in sorted(new)])
        await db.commit()
    return len(new)


_build_cache: tuple[float, str] | None = None


async def build_url() -> str:
    """The configured planet URL, or the newest Protomaps daily build (cached a day)."""
    global _build_cache
    configured = get_settings().map_build_url
    if configured:
        return configured
    if _build_cache and time.monotonic() - _build_cache[0] < 86_400:
        return _build_cache[1]
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(BUILDS_INDEX)
        r.raise_for_status()
        key = r.json()[-1]["key"]
    _build_cache = (time.monotonic(), BUILDS_BASE + key)
    return _build_cache[1]


async def _run_extract(source: str, target: Path, bbox: tuple, maxzoom: int) -> None:
    """Overridable in tests."""
    args = [
        get_settings().pmtiles_bin,
        "extract",
        source,
        str(target),
        "--bbox=" + ",".join(f"{v:g}" for v in bbox),
        f"--maxzoom={maxzoom}",
    ]
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), EXTRACT_TIMEOUT_S)
    except TimeoutError:
        proc.kill()
        raise RuntimeError("extract took too long") from None
    if proc.returncode != 0:
        raise RuntimeError((out or b"").decode(errors="replace")[-300:])


async def fetch_next_region(db: AsyncSession) -> str | None:
    """Fetch one pending region. Returns its cell, or None when there's nothing to do."""
    settings = get_settings()
    region = await db.scalar(
        select(MapRegion).where(MapRegion.status == "pending").order_by(MapRegion.created_at)
    )
    if region is None:
        return None
    used = await db.scalar(
        select(func.coalesce(func.sum(MapRegion.bytes), 0)).where(MapRegion.status == "ready")
    )
    if used >= settings.map_max_gb * 1e9:
        region.status, region.error = "skipped", "Disk budget for map regions reached"
        await db.commit()
        return region.cell
    region.status = "fetching"
    await db.commit()

    folder = Path(settings.map_dir)
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / f"{region.cell.replace(',', '_')}.pmtiles"
    partial = final.with_suffix(".partial")
    try:
        source = await build_url()
        await _run_extract(source, partial, cell_bbox(region.cell), settings.map_maxzoom)
        partial.replace(final)
    except Exception as exc:  # noqa: BLE001 - recorded on the region, retried later
        partial.unlink(missing_ok=True)
        region.status, region.error = "failed", str(exc)[:500]
        await db.commit()
        log.warning("map region %s failed: %s", region.cell, exc)
        return region.cell
    region.status, region.path, region.error = "ready", str(final), None
    region.bytes, region.build = final.stat().st_size, source.rsplit("/", 1)[-1]
    region.ready_at = datetime.now(UTC)
    await db.commit()
    forget_ready()
    log.info("map region %s ready (%.1f MB)", region.cell, region.bytes / 1e6)
    return region.cell


async def reset_stale(db: AsyncSession, retry_failed: bool = False) -> None:
    """Call only while holding the job lock: "fetching" then means interrupted.
    Failed regions are retried when asked (once a day)."""
    stale = ["fetching", "failed"] if retry_failed else ["fetching"]
    await db.execute(update(MapRegion).where(MapRegion.status.in_(stale)).values(status="pending"))
    await db.commit()


# --- serving ------------------------------------------------------------------------------


class _Archive:
    def __init__(self, path: str):
        from pmtiles.reader import MmapSource, Reader

        self._file = open(path, "rb")  # noqa: SIM115 - kept open for the reader's mmap
        self.reader = Reader(MmapSource(self._file))
        compression = self.reader.header()["tile_compression"]
        self.gzip = getattr(compression, "name", str(compression)).upper() == "GZIP"

    def get(self, z: int, x: int, y: int) -> bytes | None:
        return self.reader.get(z, x, y)


@lru_cache(maxsize=256)
def _archive(path: str) -> _Archive:
    return _Archive(path)


_ready_snapshot: tuple[float, dict[str, str]] = (0.0, {})  # (when, {cell: path})


def forget_ready() -> None:
    global _ready_snapshot
    _ready_snapshot = (0.0, {})


async def refresh_ready(db: AsyncSession, max_age_s: float = 30) -> dict[str, str]:
    global _ready_snapshot
    if time.monotonic() - _ready_snapshot[0] < max_age_s:
        return _ready_snapshot[1]
    rows = (
        await db.execute(select(MapRegion.cell, MapRegion.path).where(MapRegion.status == "ready"))
    ).all()
    _ready_snapshot = (time.monotonic(), {c: p for c, p in rows if p and os.path.exists(p)})
    return _ready_snapshot[1]


def get_tile(z: int, x: int, y: int, ready: dict[str, str]) -> tuple[bytes, bool] | None:
    """(tile, is_gzipped) from the planet file, or from any ready region covering it."""
    settings = get_settings()
    if settings.maps == "planet" and settings.map_planet_path:
        archive = _archive(settings.map_planet_path)
        data = archive.get(z, x, y)
        return (data, archive.gzip) if data else None
    for path in _regions_under(tile_bbox(z, x, y), ready):
        archive = _archive(path)
        data = archive.get(z, x, y)
        if data:
            return data, archive.gzip
    return None


def _regions_under(bbox: tuple, ready: dict[str, str]) -> list[str]:
    """Paths of ready regions overlapping a tile. A low-zoom tile spans thousands of
    cells, so then it's cheaper to test each ready region than to list the cells.
    (Every extract includes the low-zoom tiles over its box, so any one will do.)"""
    min_lon, min_lat, max_lon, max_lat = bbox
    n_cells = ((max_lon - min_lon) / CELL_DEG + 1) * ((max_lat - min_lat) / CELL_DEG + 1)
    if n_cells <= len(ready):
        return [ready[c] for c in cells_for_bbox(*bbox) if c in ready]
    out = []
    for cell, path in ready.items():
        a, b, c, d = cell_bbox(cell)
        if a < max_lon and c > min_lon and b < max_lat and d > min_lat:
            out.append(path)
    return out


async def paths_near(db: AsyncSession, bbox: tuple[float, float, float, float]) -> list[str]:
    """Archives that may hold tiles around a route (a picture shows more than the route)."""
    settings = get_settings()
    if settings.maps == "planet" and settings.map_planet_path:
        return [settings.map_planet_path]
    if settings.maps != "regions":
        return []
    ready = await refresh_ready(db)
    a, b, c, d = bbox
    return _regions_under((a - CELL_DEG, b - CELL_DEG, c + CELL_DEG, d + CELL_DEG), ready)


async def covered(db: AsyncSession, bbox: tuple[float, float, float, float]) -> bool:
    """Is a route's whole area available as basemap tiles?"""
    settings = get_settings()
    if settings.maps == "planet":
        return bool(settings.map_planet_path)
    if settings.maps != "regions":
        return False
    ready = await refresh_ready(db)
    return all(c in ready for c in cells_for_bbox(*bbox))
