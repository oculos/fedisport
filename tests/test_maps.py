"""Basemap regions on demand, and the tile endpoint."""

import gzip
import math

import pytest
from sqlalchemy import select

from .test_db import ADMIN_URL, db, login_as, make_user, test_db_url, web  # noqa: F401, I001 - fixtures

needs_db = [
    pytest.mark.skipif(not ADMIN_URL, reason="set FEDISPORT_TEST_DATABASE_URL"),
    pytest.mark.anyio,
]


def write_pmtiles(path, bbox, zooms=(0, 10)):
    """A tiny real PMTiles archive: every tile over `bbox` holds b"tile z/x/y" (gzipped)."""
    from pmtiles.tile import Compression, TileType, zxy_to_tileid
    from pmtiles.writer import Writer

    min_lon, min_lat, max_lon, max_lat = bbox

    def xy(lat, lon, z):
        n = 2**z
        x = int((lon + 180) / 360 * n)
        y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
        return min(x, n - 1), min(y, n - 1)

    tiles = {}
    for z in range(zooms[0], zooms[1] + 1):
        x0, y1 = xy(min_lat, min_lon, z)
        x1, y0 = xy(max_lat, max_lon, z)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                tiles[zxy_to_tileid(z, x, y)] = gzip.compress(f"tile {z}/{x}/{y}".encode())
    with open(path, "wb") as f:
        w = Writer(f)
        for tid in sorted(tiles):
            w.write_tile(tid, tiles[tid])
        w.finalize(
            {
                "tile_type": TileType.MVT,
                "tile_compression": Compression.GZIP,
                "min_zoom": zooms[0],
                "max_zoom": zooms[1],
                "min_lon_e7": int(min_lon * 1e7),
                "min_lat_e7": int(min_lat * 1e7),
                "max_lon_e7": int(max_lon * 1e7),
                "max_lat_e7": int(max_lat * 1e7),
                "center_zoom": zooms[0],
                "center_lon_e7": 0,
                "center_lat_e7": 0,
            },
            {"name": "test"},
        )


@pytest.fixture
def maps_on(monkeypatch, tmp_path):
    from fedisport import config
    from fedisport.domain import maps

    monkeypatch.setenv("FEDISPORT_MAPS", "regions")
    monkeypatch.setenv("FEDISPORT_MAP_DIR", str(tmp_path / "tiles"))
    monkeypatch.setenv("FEDISPORT_MAP_BUILD_URL", "https://example.invalid/planet.pmtiles")
    config.get_settings.cache_clear()
    maps.forget_ready()
    extracts = []

    async def fake_extract(source, target, bbox, maxzoom):
        extracts.append(bbox)
        write_pmtiles(target, bbox)

    monkeypatch.setattr(maps, "_run_extract", fake_extract)
    yield extracts
    monkeypatch.undo()
    config.get_settings.cache_clear()
    maps.forget_ready()


def test_cells_cover_a_box_and_low_zoom_tiles_use_any_region():
    from fedisport.domain.maps import _regions_under, cell_bbox, cells_for_bbox, tile_bbox

    assert cells_for_bbox(10.6, 59.8, 10.9, 59.95) == ["59.5,10.5"]
    assert cells_for_bbox(10.4, 59.9, 10.6, 60.1) == ["59.5,10", "59.5,10.5", "60,10", "60,10.5"]
    assert cells_for_bbox(-0.1, -0.1, 0.1, 0.1) == ["-0.5,-0.5", "-0.5,0", "0,-0.5", "0,0"]
    assert cell_bbox("59.5,10.5") == (10.5, 59.5, 11.0, 60.0)
    ready = {"59.5,10.5": "/a", "-34,151": "/b"}
    assert _regions_under(tile_bbox(0, 0, 0), ready) == ["/a", "/b"]  # world tile: no cell loop
    assert _regions_under(tile_bbox(14, 8681, 4766), ready) == ["/a"]  # Oslo, street level


async def _commit_route(username, lat, lon, trim_m=0, visibility=None):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Activity
    from fedisport.domain.ingest import accept_upload, process_source_file

    from .conftest import straight_line, to_gpx

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        u = await make_user(s, username)
        u.privacy_trim_m = trim_m
        if visibility == "public":
            u.profile_mode = "open"  # strangers see public activities on open profiles only
        pts = straight_line(200)
        for i, p in enumerate(pts):
            p.lat, p.lon = lat + i * 0.0001, lon
        up = await accept_upload(s, u.id, "far.gpx", to_gpx(pts))
        sf_id, uid = up.source_file.id, u.id
        await s.commit()
        await process_source_file(s, sf_id)
        await s.commit()
        activity_id = await s.scalar(select(Activity.id).where(Activity.source_file_id == sf_id))
        if visibility:
            (await s.get(Activity, activity_id)).visibility = visibility
            await s.commit()
    await engine.dispose()
    return uid, activity_id


@needs_db[0]
@needs_db[1]
async def test_regions_are_fetched_for_routes_and_tiles_served(db, maps_on, web):  # noqa: F811
    from fedisport.db.models import MapRegion
    from fedisport.domain import maps

    uid, activity_id = await _commit_route("faraway", -41.27, 173.28)  # Nelson, NZ

    login_as(web, uid)
    page = web.get(f"/activities/{activity_id}").text
    assert "data-basemap" not in page  # no region yet: the sketch only

    assert await maps.plan_regions(db) >= 1
    assert await maps.plan_regions(db) == 0  # known cells aren't queued twice
    while await maps.fetch_next_region(db):
        pass
    region = await db.get(MapRegion, "-41.5,173")
    assert region.status == "ready" and region.bytes > 0 and region.build == "planet.pmtiles"
    assert (173.0, -41.5, 173.5, -41.0) in maps_on  # the cell, not the route, is fetched

    maps.forget_ready()
    page = web.get(f"/activities/{activity_id}").text
    assert "data-basemap" in page and "OpenStreetMap contributors" in page
    assert "/static/js/basemap.js" in page

    # a street-level tile over the route, and the world tile (any region has it)
    n = 2**10
    x = int((173.28 + 180) / 360 * n)
    y = int((1 - math.asinh(math.tan(math.radians(-41.27))) / math.pi) / 2 * n)
    r = web.get(f"/tiles/10/{x}/{y}.mvt")
    assert r.status_code == 200 and r.headers["content-encoding"] == "gzip"
    assert r.content == f"tile 10/{x}/{y}".encode()  # the client decompressed it
    assert web.get("/tiles/0/0/0.mvt").status_code == 200
    assert web.get("/tiles/10/0/0.mvt").status_code == 204  # nobody's been there
    assert web.get("/tiles/3/9/0.mvt").status_code == 404  # not a tile


@needs_db[0]
@needs_db[1]
async def test_failed_and_interrupted_regions_are_retried(db, maps_on, monkeypatch):  # noqa: F811
    from fedisport.db.models import MapRegion
    from fedisport.domain import maps

    db.add(MapRegion(cell="-60,-60", status="pending"))
    db.add(MapRegion(cell="-60.5,-60", status="fetching"))  # a restart mid-extract
    await db.commit()

    async def broken(source, target, bbox, maxzoom):
        target.write_bytes(b"half")
        raise RuntimeError("connection reset")

    monkeypatch.setattr(maps, "_run_extract", broken)
    await maps.reset_stale(db)
    assert (await db.get(MapRegion, "-60.5,-60")).status == "pending"
    while await maps.fetch_next_region(db):
        pass
    failed = await db.get(MapRegion, "-60,-60")
    await db.refresh(failed)
    assert failed.status == "failed" and "connection reset" in failed.error
    assert not list((maps.Path(maps.get_settings().map_dir)).glob("*.partial"))  # cleaned up
    await maps.reset_stale(db)
    await db.refresh(failed)
    assert failed.status == "failed"  # only the daily run retries failures
    await maps.reset_stale(db, retry_failed=True)
    await db.refresh(failed)
    assert failed.status == "pending"
    for cell in ("-60,-60", "-60.5,-60"):
        await db.delete(await db.get(MapRegion, cell))
    await db.commit()


@needs_db[0]
@needs_db[1]
async def test_disk_budget_stops_fetching(db, maps_on, monkeypatch):  # noqa: F811
    from fedisport import config
    from fedisport.db.models import MapRegion
    from fedisport.domain import maps

    monkeypatch.setenv("FEDISPORT_MAP_MAX_GB", "0.000001")  # 1 kB
    config.get_settings.cache_clear()
    db.add(MapRegion(cell="-70,-70", status="ready", bytes=5000, path="/nonexistent"))
    db.add(MapRegion(cell="-70.5,-70", status="pending"))
    await db.commit()
    await maps.fetch_next_region(db)
    while (await db.scalar(select(MapRegion).where(MapRegion.status == "pending"))) is not None:
        await maps.fetch_next_region(db)
    skipped = await db.get(MapRegion, "-70.5,-70")
    await db.refresh(skipped)
    assert skipped.status == "skipped" and "budget" in skipped.error
    assert not maps_on  # nothing was extracted
    for cell in ("-70,-70", "-70.5,-70"):
        await db.delete(await db.get(MapRegion, cell))
    await db.commit()


def test_maps_are_off_by_default():
    from fedisport import config

    assert config.Settings.model_fields["maps"].default == "off"


@needs_db[0]
@needs_db[1]
async def test_only_the_owner_sees_the_hidden_start_and_finish(db, maps_on, web):  # noqa: F811
    import html
    import json
    import re

    from fedisport.domain import maps

    uid, activity_id = await _commit_route(
        "dashes", -41.27, 173.28, trim_m=500, visibility="public"
    )
    other, _ = await _commit_route("onlooker", -41.0, 173.0)
    await maps.plan_regions(db)
    while await maps.fetch_next_region(db):
        pass
    maps.forget_ready()

    def basemap(page):
        m = re.search(r'data-basemap="([^"]+)"', page)
        return json.loads(html.unescape(m.group(1)))

    login_as(web, uid)
    mine = web.get(f"/activities/{activity_id}").text
    assert mine.count('class="route-hidden"') == 2  # the start and the finish
    assert "Only you see it" in mine
    hidden = basemap(mine)["hidden"]
    assert len(hidden) == 2 and all(len(part) >= 2 for part in hidden)
    # the owner's map frames the whole route, hidden parts included
    assert basemap(mine)["bounds"][1] <= -41.27

    for who in (other, None):
        if who is None:
            web.cookies.clear()
        else:
            login_as(web, who)
        theirs = web.get(f"/activities/{activity_id}").text
        assert "route-hidden" not in theirs and "Only you see it" not in theirs
        assert basemap(theirs)["hidden"] == []
        assert basemap(theirs)["bounds"][1] > -41.27  # framed on the visible part only
        assert "Start and finish hidden" in theirs
