"""Integration tests against a real PostGIS. Set FEDISPORT_TEST_DATABASE_URL to an admin URL
(e.g. postgresql+psycopg://fedisport:…@localhost:5432/fedisport); a throwaway database
`fedisport_test` is created and dropped around the session."""

import os
from datetime import date

import pytest

ADMIN_URL = os.environ.get("FEDISPORT_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.skipif(not ADMIN_URL, reason="set FEDISPORT_TEST_DATABASE_URL"),
    pytest.mark.anyio,
]


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="session")
def test_db_url(tmp_path_factory):
    import psycopg

    from fedisport import config
    from fedisport.crypto import generate_secret
    from fedisport.db import libpq_url

    base, _ = ADMIN_URL.rsplit("/", 1)
    url = f"{base}/fedisport_test"
    with psycopg.connect(libpq_url(ADMIN_URL), autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS fedisport_test WITH (FORCE)")
        conn.execute("CREATE DATABASE fedisport_test")

    os.environ.update(
        {
            "FEDISPORT_DATABASE_URL": url,
            "FEDISPORT_KEY_ENCRYPTION_KEY": generate_secret(),
            "FEDISPORT_UPLOAD_DIR": str(tmp_path_factory.mktemp("uploads")),
        }
    )
    config.get_settings.cache_clear()
    from fedisport.cli import main

    main(["migrate"])  # the same path the container's one-shot migrate job runs
    yield url
    with psycopg.connect(libpq_url(ADMIN_URL), autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS fedisport_test WITH (FORCE)")


@pytest.fixture
async def db(test_db_url):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(test_db_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
        await session.rollback()
    await engine.dispose()


async def make_user(db, username="francis"):
    from fedisport.config import get_settings
    from fedisport.crypto import generate_actor_keypair
    from fedisport.db.models import User

    keys = generate_actor_keypair(get_settings().key_encryption_key.get_secret_value())
    u = User(
        oidc_issuer="https://idp.test",
        oidc_subject=f"sub-{username}",
        username=username,
        display_name=username.title(),
        public_key_pem=keys.public_pem,
        encrypted_private_key=keys.encrypted_private,
    )
    db.add(u)
    await db.flush()
    return u


async def test_upload_becomes_activity_with_trimmed_route_and_default_gear(db):
    from sqlalchemy import func, select

    from fedisport.db.models import Activity, Gear, PrivacyZone, SourceFile
    from fedisport.domain.ingest import accept_upload, process_source_file

    from .conftest import straight_line, to_gpx

    user = await make_user(db)
    shoes = Gear(user_id=user.id, type="shoes", name="Daily trainers", default_for_sports=["run"])
    old = Gear(
        user_id=user.id,
        type="shoes",
        name="Old pair",
        default_for_sports=["run"],
        started_on=date(2024, 1, 1),
        retired_on=date(2025, 1, 1),
    )
    bike = Gear(user_id=user.id, type="bike", name="Gravel", default_for_sports=["ride"])
    db.add_all(
        [
            shoes,
            old,
            bike,
            PrivacyZone(
                user_id=user.id, center="SRID=4326;POINT(10.0 60.0)", radius_m=200, extra_trim_m=100
            ),
        ]
    )
    await db.flush()

    data = to_gpx(straight_line(101))
    up = await accept_upload(db, user.id, "morning.gpx", data)
    assert not up.duplicate and up.source_file.status == "pending"
    again = await accept_upload(db, user.id, "same-again.gpx", data)
    assert again.duplicate and again.source_file.id == up.source_file.id

    activity = await process_source_file(db, up.source_file.id)
    assert activity is not None
    assert (await db.get(SourceFile, up.source_file.id)).status == "parsed"
    assert await process_source_file(db, up.source_file.id) is None  # idempotent

    row = await db.scalar(select(Activity).where(Activity.id == activity.id))
    assert row.sport == "run" and row.distance_m == pytest.approx(1112, rel=0.01)
    n_full, start_lat = (
        await db.execute(
            select(
                func.ST_NPoints(Activity.route),
                func.ST_Y(func.ST_StartPoint(Activity.route_public)),
            ).where(Activity.id == activity.id)
        )
    ).one()
    assert n_full == 101  # full resolution kept for future segment matching
    assert start_lat > 60.0 + 290 / 111_195  # 200 m zone + 100 m extra trimmed
    assert "lat" not in row.streams and "lon" not in row.streams  # charts never carry positions
    assert [g.name for g in await row.awaitable_attrs.gear] == ["Daily trainers"]


async def test_broken_upload_fails_with_a_user_safe_message(db):
    from fedisport.domain.ingest import accept_upload, process_source_file

    user = await make_user(db, "broken")
    up = await accept_upload(
        db,
        user.id,
        "x.gpx",
        (
            b'<gpx version="1.1" creator="t" xmlns="http://www.topografix.com/GPX/1/1">'
            b"<trk><name>Treadmill</name><trkseg/></trk></gpx>"
        ),
    )
    assert await process_source_file(db, up.source_file.id) is None
    assert up.source_file.status == "failed"
    assert "upload the .fit or .tcx" in up.source_file.error


async def test_gear_totals_include_starting_km_and_survive_retirement(db):
    from datetime import UTC, datetime

    from fedisport.db.models import Activity, Gear
    from fedisport.domain.gear import gear_totals, retire

    user = await make_user(db, "gearhead")
    shoes = Gear(
        user_id=user.id,
        type="shoes",
        name="Racers",
        initial_distance_m=50_000,
        alert_distance_m=700_000,
        default_for_sports=["run"],
    )
    db.add(shoes)
    for km in (10, 21.1):
        db.add(
            Activity(
                user_id=user.id,
                source="manual",
                sport="run",
                title="Run",
                start_time=datetime(2026, 11, 1, tzinfo=UTC),
                elapsed_s=3600,
                moving_s=3500,
                distance_m=km * 1000,
                gear=[shoes],
            )
        )
    await db.flush()

    [t] = await gear_totals(db, user.id)
    assert t.distance_m == pytest.approx(81_100)
    assert t.activities == 2 and t.alert_progress == pytest.approx(81_100 / 700_000)

    retire(shoes)
    await db.flush()
    assert await gear_totals(db, user.id, include_retired=False) == []
    [t] = await gear_totals(db, user.id)
    assert t.distance_m == pytest.approx(81_100) and shoes.default_for_sports == []


async def test_schema_rejects_inconsistent_rows(db):
    from datetime import UTC, datetime

    from sqlalchemy.exc import IntegrityError

    from fedisport.db.models import Activity

    user = await make_user(db, "strict")
    db.add(
        Activity(
            user_id=user.id,
            source="file",
            sport="run",
            title="no file",
            start_time=datetime(2026, 11, 1, tzinfo=UTC),
            elapsed_s=1,
            moving_s=1,
        )
    )
    with pytest.raises(IntegrityError, match="source_consistent"):
        await db.flush()


# --- privacy defaults, zones, suggestions --------------------------------------------


async def test_onboarding_protects_by_default_and_stores_timezone(db):
    from fedisport.auth.oidc import complete_onboarding, create_invite

    code = await create_invite(db, None)
    identity = {"iss": "https://idp.test", "sub": "newbie"}
    user = await complete_onboarding(db, identity, code, "newbie", "New", tz="Europe/Oslo")
    assert user.privacy_trim_m == 500 and user.timezone == "Europe/Oslo"
    code2 = await create_invite(db, None)
    other = await complete_onboarding(
        db, {"iss": "https://idp.test", "sub": "x"}, code2, "evil", "E", 12345, "Mars/Base"
    )
    assert other.privacy_trim_m == 500 and other.timezone == "UTC"  # bad input → safe default


async def test_trim_setting_applies_to_uploads_and_new_zones_rewrite_old_routes(db):
    from sqlalchemy import func, select

    from fedisport.db.models import Activity
    from fedisport.domain.ingest import accept_upload, process_source_file
    from fedisport.domain.privacy import add_zone, recompute_public_routes, suggest_zones

    from .conftest import straight_line, to_gpx

    user = await make_user(db, "trimmed")
    user.privacy_trim_m = 200
    up = await accept_upload(db, user.id, "a.gpx", to_gpx(straight_line(101)))
    activity = await process_source_file(db, up.source_file.id)
    assert activity.title == "Test"  # a name inside the file wins over generated titles

    async def public_points():
        return await db.scalar(
            select(func.coalesce(func.ST_NPoints(Activity.route_public), 0)).where(
                Activity.id == activity.id
            )
        )

    trimmed = await public_points()
    assert trimmed == 101 - 2 * 18  # ~200 m (18 points of 11.1 m) cut at each end

    assert len(await suggest_zones(db, user.id, min_count=1)) == 2  # start and end, far apart
    zone = await add_zone(db, user.id, 60.0, 10.0, 400, "Home")
    assert 50 <= zone.extra_trim_m <= 250
    await recompute_public_routes(db, user.id)
    assert await public_points() < trimmed  # the new zone also protects the old upload
    assert all(
        s.lat > 60.003 for s in await suggest_zones(db, user.id, min_count=1)
    )  # covered places are no longer suggested


# --- web: profile & visibility, with a real signed session -----------------------------


def session_cookie(uid: int) -> str:
    import base64
    import json

    import itsdangerous

    from fedisport.config import get_settings

    secret = get_settings().session_secret.get_secret_value() or "dev-only-not-secret"
    data = base64.b64encode(json.dumps({"uid": uid}).encode())
    return itsdangerous.TimestampSigner(secret).sign(data).decode()


def login_as(client, uid: int) -> None:
    """Switch the signed-in user. Clear first: the server's own session cookie (set when it
    issued a CSRF token) would otherwise keep being sent next to ours."""
    client.cookies.clear()
    client.cookies.set("fedisport_session", session_cookie(uid))


@pytest.fixture
def web(test_db_url):
    from fastapi.testclient import TestClient

    from fedisport import db as dbmod
    from fedisport.web.app import create_app

    dbmod.get_engine.cache_clear()
    dbmod.get_sessionmaker.cache_clear()
    with TestClient(create_app(with_queue=False)) as client:
        yield client


async def _seed_profile(username: str, mode: str):
    """Commit a user with one public and one followers-only activity (web reads committed data)."""
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Activity

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        u = await make_user(s, username)
        u.profile_mode = mode
        for title, vis in (("Shared run", "public"), ("Secret run", "followers")):
            s.add(
                Activity(
                    user_id=u.id,
                    source="manual",
                    sport="run",
                    title=title,
                    start_time=datetime(2026, 11, 2, 7, tzinfo=UTC),
                    elapsed_s=1800,
                    moving_s=1800,
                    distance_m=5000,
                    visibility=vis,
                )
            )
        await s.commit()
        uid = u.id
    await engine.dispose()
    return uid


def test_profile_visibility_rules(web):
    import anyio

    open_uid = anyio.run(_seed_profile, "openrunner", "open")
    anyio.run(_seed_profile, "shyrunner", "approval")
    anyio.run(_seed_profile, "ghost", "private")

    r = web.get("/@openrunner")
    assert r.status_code == 200 and "Shared run" in r.text and "Secret run" not in r.text
    assert "5.0<small>km</small>" in r.text  # stats count only what the visitor may see

    r = web.get("/@shyrunner")
    assert r.status_code == 200 and "approves who can follow" in r.text
    assert "Shared run" not in r.text

    assert web.get("/@ghost").status_code == 404
    assert web.get("/@nobody").status_code == 404

    login_as(web, open_uid)
    r = web.get("/@openrunner")
    assert "Secret run" in r.text and "Edit profile" in r.text  # the owner sees everything
    web.cookies.clear()


def test_signed_in_theme_is_stored_on_the_user(web):
    import anyio

    uid = anyio.run(_seed_profile, "themer", "open")
    login_as(web, uid)
    page = web.get("/settings")
    assert page.status_code == 200 and "Route privacy" in page.text
    csrf = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post(
        "/prefs/theme", data={"csrf": csrf, "theme": "light"}, headers={"X-Fedisport-JS": "1"}
    )
    assert r.status_code == 204 and "set-cookie" not in r.headers  # saved on the account
    assert 'data-theme="light"' in web.get("/settings").text
    web.cookies.clear()


# --- manual entry & gear ------------------------------------------------------------------


async def test_manual_entries_validate_per_sport_and_store_local_time(db):
    from datetime import date, time

    from fedisport.domain.manual import ManualEntryError, ManualInput, create_manual_activity

    user = await make_user(db, "manual")
    user.timezone = "Europe/Oslo"
    run = await create_manual_activity(
        db, user, ManualInput("run", date(2026, 11, 20), time(18, 30), "52:10", "10,2")
    )
    assert run.distance_m == pytest.approx(10_200) and run.moving_s == 3130
    assert run.start_time.hour == 17 and run.utc_offset_min == 60  # 18:30 Oslo = 17:30 UTC
    assert run.title == "Evening run" and run.source == "manual" and run.route is None

    swim = await create_manual_activity(
        db, user, ManualInput("swim", date(2026, 11, 20), time(7, 0), "40", "1500", pool_length=25)
    )
    assert swim.distance_m == 1500 and swim.extra == {"pool_length_m": 25, "open_water": False}

    gym = await create_manual_activity(
        db, user, ManualInput("strength", date(2026, 11, 20), time(12, 0), "1:00:00", "99")
    )
    assert gym.distance_m is None  # distance is ignored where it means nothing

    for bad in (
        ManualInput("run", date(2026, 11, 20), time(8, 0), "30"),  # no distance
        ManualInput("swim", date(2026, 11, 20), time(8, 0), "30", "1000", pool_length=33),
        ManualInput("run", date(2099, 1, 1), time(8, 0), "30", "5"),  # future
        ManualInput("run", date(2026, 11, 20), time(8, 0), "30", "5", avg_hr="400"),
        ManualInput("run", date(2026, 11, 20), time(8, 0), "0:30", "5"),  # 30 seconds
    ):
        with pytest.raises(ManualEntryError):
            await create_manual_activity(db, user, bad)


async def test_gear_defaults_are_exclusive_per_type_and_retired_gear_cannot_be_added(db):
    from datetime import UTC, date, datetime

    from fedisport.db.models import Activity, Gear
    from fedisport.domain.gear import GearError, gear_ids_on, retire, save_gear, set_activity_gear

    user = await make_user(db, "shoefan")
    other = await make_user(db, "stranger")
    common = dict(model="", started_on=date(2026, 1, 1), initial_km=0, alert_km=None, notes="")
    a = await save_gear(
        db, user.id, gear=None, type="shoes", name="A", default_for=["run"], **common
    )
    b = await save_gear(
        db, user.id, gear=None, type="shoes", name="B", default_for=["run", "ride"], **common
    )
    bike = await save_gear(
        db, user.id, gear=None, type="bike", name="Bike", default_for=["ride", "run"], **common
    )
    assert a.default_for_sports == [] and b.default_for_sports == ["run", "ride"]
    assert bike.default_for_sports == ["ride"]  # a bike can't be a running default
    theirs = Gear(user_id=other.id, type="shoes", name="Not yours")
    db.add(theirs)
    activity = Activity(
        user_id=user.id,
        source="manual",
        sport="run",
        title="Run",
        start_time=datetime(2026, 11, 1, tzinfo=UTC),
        elapsed_s=60,
        moving_s=60,
    )
    db.add(activity)
    await db.flush()

    await set_activity_gear(db, user.id, activity, [a.id])
    assert await gear_ids_on(db, activity.id) == {a.id}
    with pytest.raises(GearError):
        await set_activity_gear(db, user.id, activity, [theirs.id])
    retire(a)
    await set_activity_gear(db, user.id, activity, [a.id, b.id])  # keeping retired history: ok
    retire(b)
    fresh = Activity(
        user_id=user.id,
        source="manual",
        sport="run",
        title="Run 2",
        start_time=datetime(2026, 11, 2, tzinfo=UTC),
        elapsed_s=60,
        moving_s=60,
    )
    db.add(fresh)
    await db.flush()
    with pytest.raises(GearError):
        await set_activity_gear(db, user.id, fresh, [b.id])  # but not on new activities


def test_manual_entry_gear_picker_and_delete_through_the_web(web):
    import anyio

    owner = anyio.run(_seed_profile, "webrunner", "open")
    intruder = anyio.run(_seed_profile, "intruder", "open")
    login_as(web, owner)

    page = web.get("/activities/new?sport=swim")
    assert page.status_code == 200 and "Open water" in page.text
    fragment = web.get("/activities/new?sport=swim", headers={"HX-Request": "true"}).text
    assert 'name="pool_length"' in fragment and "<html" not in fragment  # just the fields
    csrf = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    page = web.get("/gear")
    r = web.post(
        "/gear",
        data={
            "csrf": csrf,
            "type": "shoes",
            "name": "Blue racers",
            "initial_km": "120",
            "alert_km": "700",
            "default_for": "run",
        },
    )
    assert r.status_code == 200 and "Blue racers" in r.text and "120<small>km" in r.text

    r = web.post(
        "/activities/new",
        data={
            "csrf": csrf,
            "sport": "run",
            "day": "2026-11-20",
            "start": "18:30",
            "duration": "50:00",
            "distance": "10",
            "visibility": "public",
            "effort": "7",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    url = r.headers["location"]
    page = web.get(url)
    assert "Evening run" in page.text and "Blue racers" not in page.text  # gear not checked
    aid = url.rsplit("/", 1)[1]

    picker = web.get(f"/activities/{aid}/gear", headers={"HX-Request": "true"})
    gear_id = picker.text.split('name="gear" value="', 1)[1].split('"', 1)[0]
    saved = web.post(
        f"/activities/{aid}/gear",
        data={"csrf": csrf, "gear": gear_id},
        headers={"HX-Request": "true"},
    )
    assert "gear-chip" in saved.text and "Blue racers" in saved.text
    assert "130<small>km" in web.get("/gear").text  # 120 from before + this 10 km run

    login_as(web, intruder)
    other_csrf = web.get("/gear").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    assert web.get(f"/activities/{aid}/edit").status_code == 404
    assert web.post(f"/activities/{aid}/gear", data={"csrf": other_csrf}).status_code == 404
    assert "Blue racers" not in web.get(url).text  # gear is private to the owner

    login_as(web, owner)
    csrf = web.get(url).text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post(f"/activities/{aid}/delete", data={"csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303 and web.get(url).status_code == 404
    assert "120<small>km" in web.get("/gear").text  # back to the km it came with
    web.cookies.clear()


def test_feed_has_one_add_activity_menu_and_uploads_explain_skips(web, monkeypatch):
    import anyio

    from fedisport import jobs

    from .conftest import straight_line, to_gpx

    queued = []

    async def fake_enqueue(source_file_id):  # the worker isn't running in tests
        queued.append(source_file_id)

    monkeypatch.setattr(jobs, "enqueue_upload", fake_enqueue)
    uid = anyio.run(_seed_profile, "feeder", "open")
    login_as(web, uid)

    home = web.get("/").text
    assert home.count('href="/upload"') == 1 and 'href="/activities/new"' in home
    assert 'type="file"' not in home  # uploading lives on its own page now
    assert "feed-card" in home and "Shared run" in home and "Secret run" in home

    page = web.get("/upload")
    assert page.status_code == 200 and 'name="files"' in page.text
    csrf = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    gpx = to_gpx(straight_line(50))
    files = [("files", ("a.gpx", gpx)), ("files", ("again.gpx", gpx)), ("files", ("e.gpx", b""))]
    r = web.post("/upload", data={"csrf": csrf}, files=files)
    assert r.status_code == 200 and len(queued) == 1
    assert "again.gpx was already uploaded" in r.text and "e.gpx: That file is empty" in r.text
    assert "Processing" in r.text  # the pending upload sits at the top of the feed
    assert "already uploaded" not in web.get("/").text  # notices show once
    web.cookies.clear()


# --- Strava archive import ----------------------------------------------------------------


def strava_zip(path, gpx: bytes, tcx: bytes) -> None:
    import csv
    import gzip
    import io
    import zipfile

    header = [
        "Activity ID",
        "Activity Date",
        "Activity Name",
        "Activity Type",
        "Activity Description",
        "Elapsed Time",
        "Distance",
        "Max Heart Rate",
        "Relative Effort",
        "Commute",
        "Activity Private Note",
        "Activity Gear",
        "Filename",
        "Athlete Weight",
        "Bike Weight",
        "Elapsed Time",
        "Moving Time",
        "Distance",
        "Max Speed",
        "Average Speed",
        "Elevation Gain",
        "Media",
    ]
    media = {
        "101": "media/a.jpg|media/b.jpg|media/clip.mp4",
        "103": "media/c.jpg",
        "105": "media/d.jpg",
    }

    def row(i, date, name, kind, desc, elapsed, km, gear, filename, metres, elev=""):
        return [
            i,
            date,
            name,
            kind,
            desc,
            elapsed,
            km,
            "",
            "",
            "false",
            "secret note",
            gear,
            filename,
            "",
            "",
            elapsed,
            elapsed,
            metres,
            "",
            "",
            elev,
            media.get(i, ""),
        ]

    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(header)
    w.writerow(
        row(
            "101",
            "Jan 1, 2026, 8:00:00 AM",
            "Frosty loop",
            "Run",
            "Cold!",
            "330",
            "1.11",
            "Blue racers",
            "activities/101.gpx",
            "1112.0",
        )
    )
    w.writerow(
        row(
            "102",
            "Mar 3, 2026, 9:00:00 AM",
            "Commute",
            "Ride",
            "",
            "600",
            "3.0",
            "Old Trek",
            "activities/102.tcx.gz",
            "3000.0",
        )
    )
    w.writerow(
        row(
            "103",
            "Feb 2, 2026, 6:30:00 PM",
            "Leg day",
            "Weight Training",
            "Squats",
            "2700",
            "0",
            "",
            "",
            "0",
        )
    )
    w.writerow(
        row(
            "104",
            "Feb 3, 2026, 6:30:00 PM",
            "Lost file",
            "Run",
            "",
            "600",
            "2.0",
            "",
            "activities/missing.fit.gz",
            "2000.0",
        )
    )
    w.writerow(
        row(
            "105",
            "Jan 1, 2026, 8:00:00 AM",
            "Same run, other device",
            "Run",
            "",
            "330",
            "1.11",
            "",
            "activities/105.gpx",
            "1112.0",
        )
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("export_123/activities.csv", "﻿" + out.getvalue())
        zf.writestr(
            "export_123/shoes.csv",
            "Shoe Name,Shoe Brand,Shoe Model,Shoe Default Sport Types\n"
            "Blue racers,Brand,Tempo 4,Run\n",
        )
        zf.writestr(
            "export_123/bikes.csv", "Bike Name,Bike Brand,Bike Model,Bike Default Sport Types\n"
        )
        zf.writestr("activities/101.gpx", gpx)
        zf.writestr("activities/102.tcx.gz", gzip.compress(b"\n   " + tcx))
        zf.writestr("activities/105.gpx", gpx.replace(b"<name>Test</name>", b"<name>Dup</name>"))
        from .conftest import make_jpeg

        for name, colour in (
            ("a", (200, 0, 0)),
            ("b", (0, 200, 0)),
            ("c", (0, 0, 200)),
            ("d", (90, 90, 90)),
        ):
            zf.writestr(f"media/{name}.jpg", make_jpeg(colour=colour))
        zf.writestr("media/clip.mp4", b"\x00\x00\x00\x18ftypmp42")


async def test_strava_archive_import_end_to_end(db, tmp_path):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func, select

    from fedisport.db.models import Activity, ActivityGear, Gear, Import, SourceFile
    from fedisport.domain.ingest import process_source_file
    from fedisport.domain.strava_import import progress, run_import

    from .conftest import straight_line, to_gpx, to_tcx

    user = await make_user(db, "stravafan")
    run = straight_line(101)
    for i, s in enumerate(run):  # 2026-01-01 08:00 UTC, matching the CSV
        s.time = datetime(2026, 1, 1, 8, 0, tzinfo=UTC) + timedelta(seconds=3 * i)
    ride = straight_line(271, dt=2)
    for i, s in enumerate(ride):
        s.time = datetime(2026, 3, 3, 9, 0, tzinfo=UTC) + timedelta(seconds=2 * i)
    archive = tmp_path / "strava.zip"
    strava_zip(archive, to_gpx(run), to_tcx(ride))

    current = Gear(user_id=user.id, type="shoes", name="Today's shoes", default_for_sports=["run"])
    db.add(current)
    imp = Import(
        user_id=user.id, filename="strava.zip", archive_path=str(archive), visibility="private"
    )
    db.add(imp)
    await db.flush()

    queued = await run_import(db, imp)
    assert imp.totals["rows"] == 5 and imp.totals["manual"] == 1
    assert imp.totals["failed"] == 1 and "Lost file" in imp.totals["failures"][0]
    for sid in queued:
        await process_source_file(db, sid)

    acts = {
        a.title: a
        for a in (await db.scalars(select(Activity).where(Activity.user_id == user.id))).all()
    }
    assert set(acts) == {"Frosty loop", "Commute", "Leg day"}  # dup and lost file not created
    loop, commute, legs = acts["Frosty loop"], acts["Commute"], acts["Leg day"]
    assert loop.notes == "Cold!" and loop.visibility == "private"
    assert "secret note" not in (loop.notes or "")  # Strava's private note stays private
    # gzipped TCX with leading whitespace; Strava's "Ride" beats the file's Sport="Running"
    assert commute.sport == "ride" and commute.distance_m > 1000
    assert legs.source == "manual" and legs.sport == "strength" and legs.distance_m is None

    gear = {
        g.name: g for g in (await db.scalars(select(Gear).where(Gear.user_id == user.id))).all()
    }
    assert {"Blue racers", "Old Trek"} <= set(gear)
    assert gear["Old Trek"].type == "bike"  # named in an activity, missing from bikes.csv
    links = {
        (a, g)
        for a, g in (await db.execute(select(ActivityGear.activity_id, ActivityGear.gear_id))).all()
    }
    assert (loop.id, gear["Blue racers"].id) in links
    assert (loop.id, current.id) not in links  # history never gets today's defaults

    statuses = sorted(
        (await db.scalars(select(SourceFile.status).where(SourceFile.import_id == imp.id))).all()
    )
    assert statuses == ["parsed", "parsed", "skipped"]  # 105 duplicates 101 by start time
    p = await progress(db, imp)
    assert (p["parsed"], p["skipped"], p["failed"], p["manual"]) == (2, 1, 1, 1)

    from fedisport.db.models import ActivityPhoto

    photo_counts = dict(
        (
            await db.execute(
                select(ActivityPhoto.activity_id, func.count()).group_by(ActivityPhoto.activity_id)
            )
        ).all()
    )
    # 101 had two photos (the video is skipped); 105 duplicated 101, so its photo joined it
    assert photo_counts.get(loop.id) == 3 and photo_counts.get(legs.id) == 1
    assert p["photos"] == 4

    # importing the same archive again adds nothing
    imp2 = Import(user_id=user.id, filename="again.zip", archive_path=str(archive))
    db.add(imp2)
    await db.flush()
    for sid in await run_import(db, imp2):
        await process_source_file(db, sid)
    count = len((await db.scalars(select(Activity.id).where(Activity.user_id == user.id))).all())
    assert count == 3


def test_import_page_rejects_non_zip_uploads(web):
    import anyio

    uid = anyio.run(_seed_profile, "importer", "open")
    login_as(web, uid)
    page = web.get("/import")
    assert page.status_code == 200 and "Request your archive" in page.text
    csrf = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post(
        "/import", data={"csrf": csrf}, files={"archive": ("export.zip", b"not really a zip")}
    )
    assert r.status_code == 400 and "a zip file" in r.text  # (the apostrophe is HTML-escaped)
    assert "Import from Strava" in web.get("/").text  # in the Add activity menu
    web.cookies.clear()


def test_photos_follow_activity_visibility_and_show_in_feed(web):
    import re

    import anyio

    from .conftest import make_jpeg

    owner = anyio.run(_seed_profile, "snapper", "open")
    other = anyio.run(_seed_profile, "lurker", "open")
    login_as(web, owner)
    home = web.get("/").text
    ids = dict(
        (t.strip(), i)
        for i, t in re.findall(
            r'href="/activities/(\d+)" class="feed-card">.*?feed-card-title">([^<]+)', home, re.S
        )
    )
    public_id, secret_id = ids["Shared run"], ids["Secret run"]
    edit = web.get(f"/activities/{secret_id}/edit").text
    csrf = edit.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    for aid in (public_id, secret_id):
        r = web.post(
            f"/activities/{aid}/photos",
            data={"csrf": csrf},
            files=[("photos", ("p.jpg", make_jpeg())), ("photos", ("bad.txt", b"nope"))],
        )
        assert r.status_code == 200 and "bad.txt" in r.text  # the bad file is explained
    page = web.get(f"/activities/{secret_id}").text
    photo = re.search(r"/photos/(\d+)/display.webp", page).group(1)
    assert "data-carousel" in page and "feed-photo" in web.get("/").text

    web.cookies.clear()
    assert web.get(f"/photos/{photo}/display.webp").status_code == 404  # followers-only
    pub = web.get(f"/activities/{public_id}").text
    pub_photo = re.search(r"/photos/(\d+)/display.webp", pub).group(1)
    r = web.get(f"/photos/{pub_photo}/thumb.webp")
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    assert b"SERIAL-12345" not in r.content

    login_as(web, other)
    csrf2 = web.get("/gear").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    assert web.post(f"/photos/{pub_photo}/delete", data={"csrf": csrf2}).status_code == 404
    web.cookies.clear()


# --- import scheduling: pump, cancel, progress -----------------------------------------


async def _seed_import(n_files: int, status: str = "done"):
    """Committed import with n pending source files (the jobs use their own sessions)."""
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport import storage
    from fedisport.config import get_settings
    from fedisport.db.models import Import, SourceFile

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        u = await make_user(s, f"pumper{datetime.now(UTC).timestamp():.0f}{n_files}")
        imp = Import(
            user_id=u.id,
            filename="x.zip",
            status=status,
            started_at=datetime.now(UTC),
            rows_total=n_files,
            unpacked=n_files,
        )
        s.add(imp)
        await s.flush()
        for i in range(n_files):
            key = f"{u.id}/held-{imp.id}-{i}"
            storage.put(key, b"original")
            s.add(
                SourceFile(
                    user_id=u.id,
                    sha256=f"{imp.id:032d}{i:032d}",
                    filename=f"{i}.fit",
                    size_bytes=8,
                    storage_key=key,
                    import_id=imp.id,
                )
            )
        await s.commit()
        ids = (imp.id, u.id)
    await engine.dispose()
    return ids


class RecordingTask:
    """Stands in for task.configure(...): records deferrals instead of queueing them."""

    def __init__(self, log: list, **opts):
        self.log, self.opts = log, opts

    async def defer_async(self, source_file_id):
        self.log.append((source_file_id, self.opts.get("priority")))


def test_imports_are_pumped_a_few_files_at_a_time_and_finish(web, monkeypatch):
    import anyio
    from sqlalchemy import update

    from fedisport import jobs
    from fedisport.db.models import Import, SourceFile

    deferred = []
    monkeypatch.setattr(
        jobs.process_import_file, "configure", lambda **o: RecordingTask(deferred, **o)
    )

    async def no_locations():  # the location job needs an open queue; not under test here
        return None

    monkeypatch.setattr(jobs, "enqueue_fill_locations", no_locations)
    monkeypatch.setattr(jobs, "enqueue_map_regions", no_locations)  # same: not under test
    import_id, _ = anyio.run(_seed_import, 20)

    async def scenario():
        from fedisport.db import get_sessionmaker

        await jobs.pump_import(import_id)
        first = list(deferred)
        assert len(first) == jobs.IMPORT_IN_FLIGHT
        assert all(prio == jobs.PRIORITY_IMPORT < jobs.PRIORITY_UPLOAD for _, prio in first)
        async with get_sessionmaker()() as db:  # the worker finishes those 8
            await db.execute(
                update(SourceFile)
                .where(SourceFile.id.in_([sid for sid, _ in first]))
                .values(status="parsed")
            )
            await db.commit()
        deferred.clear()
        await jobs.pump_import(import_id)
        assert len(deferred) == 8 and not set(deferred) & set(first)  # the next eight
        async with get_sessionmaker()() as db:
            await db.execute(
                update(SourceFile).where(SourceFile.import_id == import_id).values(status="parsed")
            )
            await db.commit()
        await jobs.pump_import(import_id)
        async with get_sessionmaker()() as db:
            imp = await db.get(Import, import_id)
            assert imp.finished_at is not None  # nothing left: finished

    anyio.run(scenario)


def test_cancel_drops_the_rest_and_stops_the_pump(web, monkeypatch):
    import anyio
    from sqlalchemy import func, select

    from fedisport import jobs, storage
    from fedisport.db.models import Import, SourceFile

    deferred = []
    monkeypatch.setattr(
        jobs.process_import_file, "configure", lambda **o: RecordingTask(deferred, **o)
    )
    import_id, uid = anyio.run(_seed_import, 5)
    login_as(web, uid)
    page = web.get("/import")
    assert "Cancel the rest" in page.text
    csrf = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post(f"/import/{import_id}/cancel", data={"csrf": csrf})
    assert r.status_code == 200 and "Cancelled" in r.text

    async def check():
        from fedisport.db import get_sessionmaker

        async with get_sessionmaker()() as db:
            imp = await db.get(Import, import_id)
            assert imp.status == "cancelled"
            skipped = await db.scalar(
                select(func.count()).where(
                    SourceFile.import_id == import_id, SourceFile.status == "skipped"
                )
            )
            assert skipped == 5
            key = await db.scalar(
                select(SourceFile.storage_key).where(SourceFile.import_id == import_id).limit(1)
            )
        try:
            storage.get(key)
            raise AssertionError("held original should be deleted")
        except FileNotFoundError:
            pass
        await jobs.pump_import(import_id)
        assert deferred == []  # a cancelled import is never pumped again

    anyio.run(check)
    web.cookies.clear()


def test_progress_estimates_time_left_and_the_feed_shows_a_banner(web):
    import anyio

    import_id, uid = anyio.run(_seed_import, 30)

    async def finish_some():
        from datetime import UTC, datetime, timedelta

        from sqlalchemy import select

        from fedisport.db import get_sessionmaker
        from fedisport.db.models import Import, SourceFile
        from fedisport.domain.strava_import import progress

        async with get_sessionmaker()() as db:
            files = (
                await db.scalars(
                    select(SourceFile)
                    .where(SourceFile.import_id == import_id)
                    .order_by(SourceFile.id)
                )
            ).all()
            now = datetime.now(UTC)
            for k, sf in enumerate(files[:10]):  # 10 done over the last 50 s → 0.2/s
                sf.status, sf.processed_at = "parsed", now - timedelta(seconds=50 - 5 * k)
            await db.commit()
            p = await progress(db, await db.get(Import, import_id))
        assert p["phase"] == "processing" and (p["processed"], p["pending"]) == (10, 20)
        assert 0.15 < p["rate"] < 0.3 and 60 < p["eta_s"] < 140  # 20 left at ~0.2/s

    anyio.run(finish_some)
    login_as(web, uid)
    home = web.get("/").text
    assert "import-banner" in home and "10 of 30" in home and "min" in home
    # the import's pending files belong to the banner, not the "Processing…" upload box
    assert "Processing…" not in home and 'hx-get="/uploads/status"' not in home
    web.cookies.clear()


# --- feed paging ----------------------------------------------------------------------


async def _seed_many(username: str, n: int):
    """n activities, one a day going back from 2026-11-20, every 7th followers-only."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Activity

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        u = await make_user(s, username)
        u.profile_mode = "open"
        for i in range(n):
            s.add(
                Activity(
                    user_id=u.id,
                    source="manual",
                    sport="run",
                    title=f"Run {i:03d}",
                    start_time=datetime(2026, 11, 20, 7, tzinfo=UTC) - timedelta(days=i),
                    elapsed_s=1800,
                    moving_s=1800,
                    distance_m=5000,
                    visibility="followers" if i % 7 == 3 else "public",
                )
            )
        await s.commit()
        uid = u.id
    await engine.dispose()
    return uid


def test_feed_pages_through_everything_once_with_month_headings(web):
    import re

    import anyio

    uid = anyio.run(_seed_many, "pager", 45)
    login_as(web, uid)
    titles, months, url, pages = [], [], "/", 0
    while url:
        r = web.get(url, headers={"HX-Request": "true"} if pages else {})
        assert r.status_code == 200
        if pages:
            assert "<html" not in r.text  # htmx gets just the next cards
        titles += re.findall(r'feed-card-title">(Run \d+)<', r.text)
        months += re.findall(r'class="feed-month">\s*<h2>([^<]+)</h2>', r.text)
        tail = r.text.split('class="feed-more"', 1)
        nxt = re.search(r'hx-get="([^"]+)"', tail[1]) if len(tail) > 1 else None
        url = nxt.group(1).replace("&amp;", "&") if nxt else None
        pages += 1
    assert titles == [f"Run {i:03d}" for i in range(45)]  # all, newest first, no repeats
    assert pages == 3
    assert months == ["November 2026", "October 2026"]  # never repeated across pages
    assert "everything" in r.text  # the end is marked
    web.cookies.clear()


def test_profile_pages_only_show_what_visitors_may_see(web):
    import re

    import anyio

    anyio.run(_seed_many, "publicpager", 30)
    first = web.get("/@publicpager").text  # anonymous visitor
    shown = re.findall(r'feed-card-title">(Run \d+)<', first)
    nxt = re.search(r'hx-get="([^"]+)"', first)
    rest = web.get(nxt.group(1).replace("&amp;", "&"), headers={"HX-Request": "true"}).text
    shown += re.findall(r'feed-card-title">(Run \d+)<', rest)
    hidden = {f"Run {i:03d}" for i in range(30) if i % 7 == 3}
    assert set(shown) == {f"Run {i:03d}" for i in range(30)} - hidden
    assert len(shown) == len(set(shown))


def test_bad_cursor_starts_from_the_newest(web):
    import anyio

    uid = anyio.run(_seed_many, "badcursor", 3)
    login_as(web, uid)
    r = web.get("/?before=garbage", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "Run 000" in r.text
    web.cookies.clear()


async def test_zone_suggestion_comes_with_a_local_sketch_of_your_own_routes(db):
    from fedisport.domain.ingest import accept_upload, process_source_file
    from fedisport.domain.privacy import suggest_zones, suggestion_sketch

    from .conftest import straight_line, to_gpx

    user = await make_user(db, "sketchy")
    for k in range(3):  # three runs leaving the same spot, slightly different paths
        pts = straight_line(101)
        for i, s in enumerate(pts):
            s.lon += 0.0002 * k * (i / 100)
            s.time = s.time.replace(day=1 + k)
        up = await accept_upload(db, user.id, f"r{k}.gpx", to_gpx(pts))
        await process_source_file(db, up.source_file.id)

    [s, *_] = await suggest_zones(db, user.id)
    assert s.count >= 3 and len(s.activity_ids) == 3  # starts read from stored points
    sk = await suggestion_sketch(db, user.id, s)
    assert len(sk["paths"]) == 3 and all(p.startswith("M") for p in sk["paths"])
    assert len(sk["links"]) == 3 and sk["more"] == 0
    assert sk["osm"].startswith("https://www.openstreetmap.org/?mlat=60.0")
    assert 7 < sk["m_per_px"] < 8  # ±900 m across 240 px


def test_dont_hide_saves_a_visible_place_that_can_be_renamed_and_hidden_later(web):
    import re
    from datetime import UTC, datetime, timedelta

    import anyio

    async def seed():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from fedisport.config import get_settings
        from fedisport.domain.ingest import accept_upload, process_source_file

        from .conftest import straight_line, to_gpx

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            u = await make_user(s, "oldjob")
            this_year = datetime.now(UTC).year
            # "old job": 3 runs from (60, 10) in 2018; "home": 3 recent runs from (61, 11)
            for k, (lat0, lon0, year) in enumerate(
                [(60, 10, 2018)] * 3 + [(61, 11, this_year)] * 3
            ):
                pts = straight_line(30)
                for i, pt in enumerate(pts):
                    pt.lat, pt.lon = lat0 + i * 0.0001, lon0 + 0.00005 * k
                    pt.time = datetime(year, 3, 1 + k, 7, tzinfo=UTC) + timedelta(seconds=3 * i)
                up = await accept_upload(s, u.id, f"{k}.gpx", to_gpx(pts))
                await process_source_file(s, up.source_file.id)
            await s.commit()
            uid = u.id
        await engine.dispose()
        return uid

    def suggested_lats(html):
        return re.findall(r'name="lat" value="(\d+)\.\d+">', html)

    uid = anyio.run(seed)
    login_as(web, uid)
    page = web.get("/settings").text
    assert "2018" in re.findall(r'class="suggestion-period">([^<]+)<', page)
    old = re.search(
        r'name="lat" value="(60\.\d+)">\s*<input type="hidden" name="lon" value="([\d.]+)">', page
    )
    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    r = web.post(
        "/settings/zones",
        follow_redirects=False,
        headers={"referer": "http://testserver/"},
        data={
            "csrf": csrf,
            "lat": old.group(1),
            "lon": old.group(2),
            "radius_m": "400",
            "label": "",
            "period": "2018",
            "hidden": "0",
        },
    )
    assert r.status_code == 303 and r.headers["location"] == "/"  # back on the feed
    page = web.get("/settings").text
    assert "60" not in suggested_lats(page)  # the old job (start and end points) isn't offered
    assert "61" in suggested_lats(page)  # home still is
    assert 'value="Visible place (2018)"' in page and "Hide routes here" in page

    zone_id = re.search(r'action="/settings/zones/(\d+)" class="zone-rename"', page).group(1)
    web.post(f"/settings/zones/{zone_id}", data={"csrf": csrf, "label": "Old job"})
    assert 'value="Old job"' in web.get("/settings").text

    async def public_points():
        from sqlalchemy import func, select

        from fedisport.db import get_sessionmaker
        from fedisport.db.models import Activity

        async with get_sessionmaker()() as db:
            return sorted(
                (
                    await db.scalars(
                        select(func.coalesce(func.ST_NPoints(Activity.route_public), 0)).where(
                            Activity.user_id == uid
                        )
                    )
                ).all()
            )

    before = anyio.run(public_points)
    web.post(f"/settings/zones/{zone_id}", data={"csrf": csrf, "hidden": "1"})  # regret: hide it
    after = anyio.run(public_points)
    assert sum(after) < sum(before)  # the old-job runs are now cut at that place
    assert "Show routes here" in web.get("/settings").text
    web.cookies.clear()


# --- place names (reverse geocoding) ----------------------------------------------------


@pytest.fixture
def geocoder_on(monkeypatch):
    from fedisport import config
    from fedisport.domain import geocode

    monkeypatch.setenv("FEDISPORT_GEOCODER", "nominatim")
    monkeypatch.setattr(geocode, "MIN_INTERVAL_S", 0)
    config.get_settings.cache_clear()
    yield
    monkeypatch.undo()
    config.get_settings.cache_clear()


def test_place_labels_and_grid_cells():
    from fedisport.domain.geocode import cell_for, label_from

    assert cell_for(59.91234, 10.75678) == "59.90,10.75"  # ~5 km cells: a town, not a home
    assert cell_for(59.93, 10.78) == "59.95,10.80"
    assert label_from({"address": {"city": "Oslo", "country": "Norway"}}) == "Oslo, Norway"
    assert (
        label_from({"address": {"village": "Lom", "county": "Innlandet", "country": "Norway"}})
        == "Lom, Norway"
    )
    assert label_from({"address": {"country": "Norway"}}) == "Norway"
    assert label_from({}) is None


async def test_locations_are_looked_up_once_per_place_politely_and_never_overwrite_yours(
    db, geocoder_on
):
    import httpx
    from sqlalchemy import select

    from fedisport.db.models import Activity
    from fedisport.domain import geocode
    from fedisport.domain.ingest import accept_upload, process_source_file

    from .conftest import straight_line, to_gpx

    user = await make_user(db, "wanderer")
    user.privacy_trim_m = 500
    starts = [(60.0, 10.0), (60.0, 10.00005), (61.5, 9.0)]  # two side by side, one far away
    for k, (lat0, lon0) in enumerate(starts):
        pts = straight_line(120)
        for i, p in enumerate(pts):
            p.lat, p.lon = lat0 + i * 0.0001, lon0
            p.time = p.time.replace(day=1 + k)
        up = await accept_upload(db, user.id, f"{k}.gpx", to_gpx(pts))
        await process_source_file(db, up.source_file.id)
    typed = (await db.scalars(select(Activity).where(Activity.user_id == user.id))).all()[0]
    typed.location_name, typed.location_source = "My secret trail", "manual"
    await db.commit()

    calls = []

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        lat = float(request.url.params["lat"])
        town = "Oslo" if lat < 61 else "Lillehammer"
        return httpx.Response(200, json={"address": {"city": town, "country": "Norway"}})

    stats = await geocode.fill_locations(db, transport=httpx.MockTransport(answer))
    names = {
        a.location_name
        for a in (await db.scalars(select(Activity).where(Activity.user_id == user.id))).all()
    }
    assert names == {"My secret trail", "Oslo, Norway", "Lillehammer, Norway"}
    # the job covers every user's activities; what matters: each ~1 km cell is asked once,
    # and our two side-by-side runs shared a single request
    cells = [(req.url.params["lat"], req.url.params["lon"]) for req in calls]
    assert len(cells) == len(set(cells)) == stats["requests"]
    assert sum(1 for lat, _ in cells if lat.startswith("60.0")) == 1
    for req in calls:
        assert req.headers["user-agent"].startswith("Fedisport/")
        assert req.url.params["zoom"] == "10"  # town level, never streets
        for v in (float(req.url.params["lat"]), float(req.url.params["lon"])):
            assert abs(v / 0.05 - round(v / 0.05)) < 1e-9  # only the coarse cell is sent

    calls.clear()
    second = await geocode.fill_locations(db, transport=httpx.MockTransport(answer))
    assert calls == [] and second["activities"] == 0  # nothing left to do


async def test_geocoding_is_off_unless_the_instance_enables_it(db, monkeypatch):
    from fedisport import config
    from fedisport.domain import geocode

    assert config.Settings.model_fields["geocoder"].default == "none"  # the code's default
    monkeypatch.setenv("FEDISPORT_GEOCODER", "none")  # beats this machine's .env
    config.get_settings.cache_clear()
    try:
        assert (await geocode.fill_locations(db)) == {"enabled": False}
    finally:
        monkeypatch.undo()
        config.get_settings.cache_clear()


async def test_geocoding_stops_when_told_to_slow_down(db, geocoder_on):
    import httpx

    from fedisport.domain import geocode
    from fedisport.domain.ingest import accept_upload, process_source_file

    from .conftest import straight_line, to_gpx

    user = await make_user(db, "throttled")
    for k in range(3):
        pts = straight_line(50)
        for i, p in enumerate(pts):
            p.lat, p.lon = 62 + k + i * 0.0001, 8.0
            p.time = p.time.replace(day=1 + k)
        up = await accept_upload(db, user.id, f"t{k}.gpx", to_gpx(pts))
        await process_source_file(db, up.source_file.id)
    await db.commit()
    calls = []

    def busy(request):
        calls.append(request)
        return httpx.Response(429)

    stats = await geocode.fill_locations(db, transport=httpx.MockTransport(busy))
    assert len(calls) == 1 and stats["failed"] == 1  # stopped at the first 429


async def test_manual_entries_and_edits_set_the_location(db):
    from datetime import date, time

    from fedisport.domain.activities import update_details
    from fedisport.domain.manual import ManualInput, create_manual_activity

    user = await make_user(db, "typist")
    a = await create_manual_activity(
        db,
        user,
        ManualInput("run", date(2026, 11, 20), time(8, 0), "30", "5", location="Sognsvann, Oslo"),
    )
    assert (a.location_name, a.location_source) == ("Sognsvann, Oslo", "manual")
    update_details(a, a.title, "", "followers", None, "")
    assert a.location_name is None and a.location_source == "manual"  # cleared on purpose


def test_suggestions_need_three_activities_and_can_be_cleared_in_one_click(web):
    from datetime import UTC, datetime, timedelta

    import anyio

    async def seed():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from fedisport.config import get_settings
        from fedisport.domain.ingest import accept_upload, process_source_file

        from .conftest import straight_line, to_gpx

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            u = await make_user(s, "traveller")
            # one loop on holiday (start = end), and three trips from two other places each
            places = [(45.0, 2.0)] + [(50.0, 3.0)] * 3 + [(52.0, 4.0)] * 3
            for k, (lat0, lon0) in enumerate(places):
                n = 40
                pts = straight_line(n)
                for i, p in enumerate(pts):
                    back = i if i <= n // 2 else n - i  # out and back: a loop
                    p.lat, p.lon = lat0 + back * 0.0001, lon0 + 0.00003 * k
                    p.time = datetime(2020 + k, 5, 1, 7, tzinfo=UTC) + timedelta(seconds=3 * i)
                up = await accept_upload(s, u.id, f"{k}.gpx", to_gpx(pts))
                await process_source_file(s, up.source_file.id)
            await s.commit()
            uid = u.id
        await engine.dispose()
        return uid

    uid = anyio.run(seed)
    login_as(web, uid)
    page = web.get("/settings").text
    assert "Suggested (2)" in page  # the single holiday loop doesn't count
    assert page.index('value="52.') < page.index('value="50.')  # most recently used first
    home = web.get("/").text
    assert "1 of 2" in home and "Review all" in home

    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    web.post("/settings/zones/leave-visible", data={"csrf": csrf})
    page = web.get("/settings").text
    assert "Suggested (" not in page and page.count("Hide routes here") == 2
    assert "Protect your start" not in web.get("/").text
    web.cookies.clear()
