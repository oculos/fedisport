"""Town-level place names for activities ("Oslo, Norway"), via reverse geocoding.

Privacy and politeness, by design:
- Only the start of the *privacy-trimmed* route is used, snapped to a coarse grid
  (0.05°, ~5 × 3 km here), so the geocoder learns at most which town-sized area an
  activity started in, never the start itself (often someone's home).
- Labels are town/city level, never streets or neighbourhoods.
- Every cell is looked up once and cached; most activities start in a few places.
- Lookups run in one job at a time, at most one request per second (Nominatim's
  usage policy), with an identifying User-Agent and no personal data.
- Off unless the instance enables it (FEDISPORT_GEOCODER=nominatim); a self-hosted
  Nominatim can be used via FEDISPORT_GEOCODER_URL.
"""

import asyncio
import logging
import time

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.db.models import Activity, GeocodeCache

log = logging.getLogger(__name__)

GRID_DEG = 0.05  # cell size: coarse on purpose, a town name is all we ask for
MIN_INTERVAL_S = 1.1
USER_AGENT = "Fedisport/0.1 (self-hosted fitness log; https://fedisports.no)"
PLACE_KEYS = ("city", "town", "village", "municipality", "hamlet", "county", "state")

_last_call = 0.0


def cell_for(lat: float, lon: float) -> str:
    """Snap to the centre of a GRID_DEG cell: '59.90,10.75'."""

    def snap(v: float) -> float:
        return round(round(v / GRID_DEG) * GRID_DEG, 2)

    return f"{snap(lat):.2f},{snap(lon):.2f}"


def label_from(payload: dict) -> str | None:
    """Nominatim jsonv2 reverse answer → 'Town, Country'."""
    address = payload.get("address") or {}
    place = next((address[k] for k in PLACE_KEYS if address.get(k)), None)
    country = address.get("country")
    if place and country and place != country:
        return f"{place}, {country}"[:120]
    return (place or country or None) and str(place or country)[:120]


async def _polite_get(client: httpx.AsyncClient, url: str, params: dict) -> httpx.Response:
    global _last_call
    wait = _last_call + MIN_INTERVAL_S - time.monotonic()
    if wait > 0:
        await asyncio.sleep(wait)
    try:
        return await client.get(url, params=params)
    finally:
        _last_call = time.monotonic()


async def lookup(db: AsyncSession, client: httpx.AsyncClient, cell: str) -> tuple[str | None, bool]:
    """(label, was_cached). Network errors raise; 'nothing here' is cached as None.
    Cached per cell *and language*, ready for per-user name languages."""
    settings = get_settings()
    key = f"{cell}@{settings.geocoder_language or 'local'}"
    cached = await db.get(GeocodeCache, key)
    if cached is not None:
        return cached.label, True
    lat, lon = cell.split(",")
    params = {"format": "jsonv2", "lat": lat, "lon": lon, "zoom": 10}
    if settings.geocoder_language:
        params["accept-language"] = settings.geocoder_language
    r = await _polite_get(client, f"{settings.geocoder_url.rstrip('/')}/reverse", params)
    r.raise_for_status()
    label = label_from(r.json())
    await db.execute(insert(GeocodeCache).values(cell=key, label=label).on_conflict_do_nothing())
    return label, False


async def fill_locations(
    db: AsyncSession, max_requests: int = 600, transport: httpx.AsyncBaseTransport | None = None
) -> dict:
    """Give activities without a place name one, from their privacy-trimmed start.
    Stops after max_requests uncached lookups (the rest is picked up next run)."""
    if get_settings().geocoder != "nominatim":
        return {"enabled": False}
    rows = (
        await db.execute(
            select(
                Activity.id,
                func.ST_Y(func.ST_StartPoint(Activity.route_public)),
                func.ST_X(func.ST_StartPoint(Activity.route_public)),
            )
            .where(
                Activity.location_source.is_(None),
                Activity.route_public.is_not(None),
            )
            .order_by(Activity.start_time.desc())
        )
    ).all()
    stats = {"enabled": True, "activities": len(rows), "requests": 0, "labelled": 0, "failed": 0}
    by_cell: dict[str, list[int]] = {}
    for activity_id, lat, lon in rows:
        by_cell.setdefault(cell_for(lat, lon), []).append(activity_id)
    async with httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT}, timeout=10, follow_redirects=False, transport=transport
    ) as client:
        for cell, ids in by_cell.items():
            if stats["requests"] >= max_requests:
                break
            try:
                label, cached = await lookup(db, client, cell)
            except (httpx.HTTPError, ValueError) as exc:
                stats["failed"] += 1
                log.warning("geocoding %s failed: %s", cell, exc)
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (
                    403,
                    429,
                ):
                    break  # told to slow down or blocked: stop, try again next run
                continue
            stats["requests"] += 0 if cached else 1
            await db.execute(
                update(Activity)
                .where(Activity.id.in_(ids), Activity.location_source.is_(None))
                .values(location_name=label, location_source="geocoded")
            )
            stats["labelled"] += len(ids) if label else 0
            await db.commit()  # progress survives an interrupted run
    return stats
