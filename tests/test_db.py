"""Integration tests against a real PostGIS. Run them with scripts/test.sh, which starts a
throwaway database (compose.test.yaml) and sets FEDISPORT_TEST_DATABASE_URL. A database
`fedisport_test` is created and dropped on that server around the session, so the URL
must never be a server that holds real data: see _refuse_the_live_database."""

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


def _refuse_the_live_database(admin_url: str) -> None:
    """These tests drop and create databases. Stop before connecting if the test URL is
    the server this checkout's settings use, or anything on 5432, where real Postgres
    servers listen (the live one included). The throwaway one is on 55432."""
    from sqlalchemy.engine import make_url

    from fedisport import config

    test, live = make_url(admin_url), make_url(config.get_settings().database_url)
    port = test.port or 5432
    # live.database == fedisport_test: another test module already pointed us at it
    same = (test.host, port) == (live.host, live.port or 5432) and live.database != "fedisport_test"
    if port == 5432 or same:
        pytest.exit(
            f"refusing to run the database tests against {test.host}:{test.port}: "
            "it may hold real data. Use scripts/test.sh (a throwaway PostGIS).",
            returncode=2,
        )


@pytest.fixture(scope="session")
def test_db_url(tmp_path_factory):
    import psycopg

    from fedisport import config
    from fedisport.crypto import generate_secret
    from fedisport.db import libpq_url

    _refuse_the_live_database(ADMIN_URL)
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
        terms_version=10**6,  # agreed to whatever version a test sets, and to heart rate
        hr_consent=True,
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


def session_cookie(uid: int, epoch: int = 0) -> str:
    import base64
    import json

    import itsdangerous

    from fedisport.config import get_settings

    secret = get_settings().session_secret.get_secret_value() or "dev-only-not-secret"
    data = base64.b64encode(json.dumps({"uid": uid, "epoch": epoch}).encode())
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
    from fedisport.domain import blocks
    from fedisport.federation import inbox
    from fedisport.web.app import create_app

    dbmod.get_engine.cache_clear()
    dbmod.get_sessionmaker.cache_clear()
    inbox._limits.clear()  # fresh rate limits, and block rules read again, for each test
    blocks.invalidate()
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

    home = web.get("/you").text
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
    assert "already uploaded" not in web.get("/you").text  # notices show once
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
    assert "Import from another server" in web.get("/you").text  # in the Add activity menu
    web.cookies.clear()


def test_photos_follow_activity_visibility_and_show_in_feed(web):
    import re

    import anyio

    from .conftest import make_jpeg

    owner = anyio.run(_seed_profile, "snapper", "open")
    other = anyio.run(_seed_profile, "lurker", "open")
    login_as(web, owner)
    home = web.get("/you").text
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
    assert "data-carousel" in page and "feed-photo" in web.get("/you").text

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


def test_an_activity_shares_its_map_its_photos_or_both(web):
    """The owner picks what others see of one activity: here, in feeds, and in the Note
    other servers get (and the files behind its links). The owner always sees both."""
    import json
    import re

    import anyio
    from geoalchemy2 import WKTElement

    from fedisport import db as dbmod
    from fedisport.db.models import Activity, User
    from fedisport.federation import notes

    from .conftest import make_jpeg

    owner = anyio.run(_seed_profile, "sharer", "open")
    login_as(web, owner)
    aid = int(re.search(r'href="/activities/(\d+)" class="feed-card">.*?Shared run',
                        web.get("/you").text, re.S).group(1))  # fmt: skip
    line = "LINESTRING M (10.70 59.92 0, 10.71 59.925 300, 10.72 59.93 600)"

    async def give_route():
        async with dbmod.get_sessionmaker()() as s:
            a = await s.get(Activity, aid)
            a.route = a.route_public = WKTElement(line, srid=4326)
            await s.commit()

    async def the_note():
        async with dbmod.get_sessionmaker()() as s:
            a = await s.get(Activity, aid)
            return json.dumps(await notes.note_for(s, a, await s.get(User, owner)))

    anyio.run(give_route)
    csrf = web.get(f"/activities/{aid}/edit").text.split('name="csrf" value="', 1)[1]
    csrf = csrf.split('"', 1)[0]
    web.post(f"/activities/{aid}/photos", data={"csrf": csrf},
             files=[("photos", ("p.jpg", make_jpeg()))])  # fmt: skip
    photo = re.search(r"/photos/(\d+)/display.webp", web.get(f"/activities/{aid}").text).group(1)
    edit = {"csrf": csrf, "title": "Shared run", "visibility": "public"}
    assert 'name="shares"' in web.get(f"/activities/{aid}/edit").text
    note = anyio.run(the_note)
    assert "/map/" in note and "/photos/" in note  # both, by default

    # map only: the photos stay with the owner
    assert web.post(f"/activities/{aid}/edit", data={**edit, "shares": "map"}).status_code == 200
    assert "Others see the map only" in web.get(f"/activities/{aid}").text
    assert "feed-photo" in web.get("/you").text
    note = anyio.run(the_note)
    assert "/map/" in note and "/photos/" not in note
    web.cookies.clear()
    assert f"/photos/{photo}/" not in web.get(f"/activities/{aid}").text
    assert web.get(f"/photos/{photo}/display.webp").status_code == 404
    assert "feed-photo" not in web.get("/@sharer").text
    assert web.get(f"/activities/{aid}/picture.png").status_code != 404

    # photos only: no route, no map picture, for anyone else
    login_as(web, owner)
    csrf = web.get(f"/activities/{aid}/edit").text.split('name="csrf" value="', 1)[1]
    edit["csrf"] = csrf.split('"', 1)[0]  # a new session
    r = web.post(f"/activities/{aid}/edit", data={**edit, "shares": "photos"})
    assert r.status_code == 200
    assert "Others see the photos only" in web.get(f"/activities/{aid}").text
    note = anyio.run(the_note)
    assert "/map/" not in note and "/photos/" in note
    web.cookies.clear()
    page = web.get(f"/activities/{aid}").text
    assert "shared the photos of this one, not the map" in page and f"/photos/{photo}/" in page
    assert web.get(f"/photos/{photo}/display.webp").status_code == 200
    assert web.get(f"/activities/{aid}/picture.png").status_code == 404
    titles = r'feed-card-title">([^<]+)<'
    assert "Shared run" not in re.findall(titles, web.get("/@sharer?near=59.925,10.71").text)
    login_as(web, owner)  # their own search still finds it by where it went
    assert "Shared run" in re.findall(titles, web.get("/?near=59.925,10.71").text)
    web.cookies.clear()


def test_year_in_review_counts_what_the_viewer_may_see_in_local_time(web):
    import re
    from datetime import UTC, datetime

    import anyio

    from fedisport import db as dbmod
    from fedisport.db.models import Activity

    owner = anyio.run(_seed_profile, "yearling", "open")  # a public and a followers run, 2 Nov
    anyio.run(_seed_profile, "shyyear", "approval")
    anyio.run(_seed_profile, "hiddenyear", "private")

    async def more():
        async with dbmod.get_sessionmaker()() as s:
            for when, offset, sport, metres in (
                (datetime(2026, 11, 3, 7, tzinfo=UTC), None, "ride", 40000),  # 2 days in a row
                (datetime(2025, 12, 31, 23, 30, tzinfo=UTC), 60, "run", 21100),  # 00:30 on 1 Jan
                (datetime(2026, 12, 31, 23, 30, tzinfo=UTC), 60, "run", 9000),  # next year's
            ):
                s.add(Activity(user_id=owner, source="manual", sport=sport, title=f"{sport} {metres}",  # noqa: E501
                               start_time=when, utc_offset_min=offset, elapsed_s=3600,
                               moving_s=3600, distance_m=metres, visibility="public"))  # fmt: skip
            await s.commit()

    anyio.run(more)
    stat = lambda html, label: re.search(  # noqa: E731
        rf"<dt>{label}</dt><dd>([^<]+)", html
    ).group(1)

    page = web.get("/@yearling/year/2026").text  # a stranger: the public ones
    assert stat(page, "Activities") == "3"
    assert 'property="og:image" content="' in page and "/@yearling/year/2026.png" in page
    login_as(web, owner)
    page = web.get("/@yearling/year/2026").text
    assert stat(page, "Activities") == "4" and stat(page, "Distance") == "71.1"
    assert "2 days</strong> in a row" in page and "<strong>November</strong>" in page
    assert "21.1 km" in page  # the longest run, linked
    assert 'href="/@yearling/year/2025"' in page  # the New Year run was 2025 in UTC
    r = web.get("/@yearling/year/2026.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert 'href="/@yearling/year/2026"' in web.get("/@yearling").text
    web.cookies.clear()

    assert "followers only" in web.get("/@shyyear/year/2026").text
    assert web.get("/@shyyear/year/2026.png").status_code == 404

    # made public: anyone counts it as followers do, "only me" never, titles held back
    async def shy_extra():
        async with dbmod.get_sessionmaker()() as s:
            from sqlalchemy import select as _select

            from fedisport.db.models import User

            shy = await s.scalar(_select(User.id).where(User.username == "shyyear"))
            for title, vis, metres in (("Diary ride", "private", 90000),
                                       ("Long secret run", "followers", 30000)):  # fmt: skip
                s.add(Activity(user_id=shy, source="manual", sport="run" if metres < 50000
                               else "ride", title=title, visibility=vis, elapsed_s=3600,
                               moving_s=3600, distance_m=metres,
                               start_time=datetime(2026, 6, 1, 7, tzinfo=UTC)))  # fmt: skip
            await s.commit()
            return shy

    shy = anyio.run(shy_extra)
    login_as(web, owner)  # someone else can't flip it
    tok = web.get("/@yearling/year/2026").text.split('name="csrf" value="', 1)[1].split('"')[0]
    r = web.post("/@shyyear/year/2026/public", data={"csrf": tok, "public": "1"})
    assert r.status_code == 404
    login_as(web, shy)
    page = web.get("/@shyyear/year/2026").text
    assert "Make this year public" in page
    tok = page.split('name="csrf" value="', 1)[1].split('"')[0]
    web.post("/@shyyear/year/2026/public", data={"csrf": tok, "public": "1"})
    assert "Make it followers-only again" in web.get("/@shyyear/year/2026").text
    web.cookies.clear()
    page = web.get("/@shyyear/year/2026").text
    assert stat(page, "Activities") == "3"  # public + 2 followers-only; not the diary ride
    assert "Diary ride" not in page and "90" not in stat(page, "Distance")
    assert "Long secret run" not in page and "a run" in page  # the longest, untitled
    assert 'href="/activities/' not in page.split("Fastest this year")[0].split("review-sports")[1]
    assert web.get("/@shyyear/year/2026.png").status_code == 200
    assert "followers only" in web.get("/@shyyear/year/2025").text  # one year at a time
    login_as(web, shy)
    tok = web.get("/@shyyear/year/2026").text.split('name="csrf" value="', 1)[1].split('"')[0]
    web.post("/@shyyear/year/2026/public", data={"csrf": tok})
    web.cookies.clear()
    assert "followers only" in web.get("/@shyyear/year/2026").text
    assert web.get("/@hiddenyear/year/2026").status_code == 404
    assert web.get("/@yearling/year/1999").status_code == 404
    assert "No activities in 2024" in web.get("/@yearling/year/2024").text

    async def tidy():  # other tests count every public activity by month
        from sqlalchemy import delete as _delete

        async with dbmod.get_sessionmaker()() as s:
            await s.execute(_delete(Activity).where(Activity.user_id.in_((owner, shy))))
            await s.commit()

    anyio.run(tidy)


def test_head_is_answered_wherever_get_is(web):
    """Preview fetchers ask HEAD first: the same status and headers, no body."""
    import anyio

    anyio.run(_seed_profile, "headcheck", "open")
    for path in ("/about", "/@headcheck", "/@headcheck/year/2026", "/healthz"):
        get, head = web.get(path), web.head(path)
        assert head.status_code == get.status_code == 200, path
        assert head.content == b"" and head.headers["content-type"] == get.headers["content-type"]
    assert web.head("/@nobody-here").status_code == 404
    assert web.post("/about").status_code == 405  # other methods as before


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
    monkeypatch.setattr(jobs, "enqueue_analyze", no_locations)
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
    home = web.get("/you").text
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
    assert r.status_code == 303 and r.headers["location"] == "/you"  # back on the feed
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
    home = web.get("/you").text
    assert "1 of 2" in home and "Review all" in home

    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    web.post("/settings/zones/leave-visible", data={"csrf": csrf})
    page = web.get("/settings").text
    assert "Suggested (" not in page and page.count("Hide routes here") == 2
    assert "Protect your start" not in web.get("/you").text
    web.cookies.clear()


async def _seed_sports(username: str):
    """25 public runs, 3 public rides, and 2 private swims (which visitors mustn't see)."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Activity

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        u = await make_user(s, username)
        u.profile_mode = "open"
        plan = [("run", "public")] * 25 + [("ride", "public")] * 3 + [("swim", "private")] * 2
        for i, (sport, vis) in enumerate(plan):
            s.add(
                Activity(
                    user_id=u.id,
                    source="manual",
                    sport=sport,
                    title=f"{sport} {i:03d}",
                    start_time=datetime(2026, 11, 20, 7, tzinfo=UTC) - timedelta(days=i),
                    elapsed_s=1800,
                    moving_s=1800,
                    distance_m=5000 if sport != "swim" else 1500,
                    visibility=vis,
                )
            )
        await s.commit()
        uid = u.id
    await engine.dispose()
    return uid


CHIP = (
    r'class="sport-chip[^"]*"[^>]*>\s*<span>([A-Za-z]+)</span> <span class="count">([\d ]+)</span>'
)


def test_feed_filters_by_sport_and_keeps_the_filter_while_paging(web):
    import re

    import anyio

    uid = anyio.run(_seed_sports, "sporty")
    login_as(web, uid)
    home = web.get("/you").text
    chips = re.findall(CHIP, home)
    assert chips == [("All", "30"), ("Run", "25"), ("Ride", "3"), ("Swim", "2")]

    rides = web.get("/?sport=ride").text
    assert re.findall(r'feed-card-title">(\w+) \d+<', rides) == ["ride"] * 3
    assert re.search(r'aria-current="page">\s*<span>Ride<', rides)

    # 25 runs: the second page must stay runs only
    first = web.get("/?sport=run").text
    nxt = re.search(r'hx-get="([^"]+)"', first.split('class="feed-more"', 1)[1]).group(1)
    assert "sport=run" in nxt
    rest = web.get(nxt.replace("&amp;", "&"), headers={"HX-Request": "true"}).text
    shown = re.findall(r'feed-card-title">(\w+) \d+<', first + rest)
    assert shown == ["run"] * 25

    assert web.get("/?sport=nonsense").status_code == 200  # unknown sport: everything
    web.cookies.clear()

    # visitors get chips for what they may see only: the private swims don't exist
    visitor = web.get("/@sporty").text
    chips = re.findall(CHIP, visitor)
    assert chips == [("All", "28"), ("Run", "25"), ("Ride", "3")]
    swims = web.get("/@sporty?sport=swim").text
    assert not re.findall(r'feed-card-title">swim', swims) and "Nothing matches." in swims


def test_feed_jumps_to_a_month_and_keeps_going_into_older(web):
    import re

    import anyio

    uid = anyio.run(_seed_sports, "timetraveller")  # one a day, 20 Nov back to 22 Oct 2026
    login_as(web, uid)
    titles = r'feed-card-title">(\w+ \d+)<'
    home = web.get("/you").text
    assert 'class="feed-filters"' in home and '<option value="" selected' not in home

    # October 2026: from 31 Oct (i = 20) down, everything older; no November
    october = web.get("/?year=2026&mon=10").text
    shown = re.findall(titles, october)
    assert shown[0] == "run 020" and shown[-1] == "swim 029" and len(shown) == 10
    assert "November 2026" not in october.split('class="feed-filters"', 1)[1]
    assert 'href="/you">Back to latest' in october
    # the sport chips keep the month, and the month keeps the sport
    assert 'href="/you?sport=ride&amp;year=2026&amp;mon=10"' in october
    rides = re.findall(titles, web.get("/?sport=ride&year=2026&mon=10").text)
    assert rides == ["ride 025", "ride 026", "ride 027"]

    # paging from a jump: the next page keeps the jump (21 runs up to 31 Oct... 20 Nov)
    nov = web.get("/?sport=run&year=2026&mon=11").text
    nxt = re.search(r'hx-get="([^"]+)"', nov.split('class="feed-more"', 1)[1]).group(1)
    assert "year=2026" in nxt and "sport=run" in nxt

    # before the first activity: an empty list that says so, with the picker still there
    empty = web.get("/?year=2025&mon=1").text
    assert "Nothing in January 2025 or before it." in empty and 'class="feed-filters"' in empty
    assert "<option selected>2025</option>" in empty

    for bad in ("/?year=abc", "/?year=1800&mon=3", "/?year=2026&mon=13"):
        r = web.get(bad)
        assert r.status_code == 200 and len(re.findall(titles, r.text)) == 20  # ignored
    web.cookies.clear()

    # a visitor's jump on the profile: the private swims still don't exist
    visitor = re.findall(titles, web.get("/@timetraveller?year=2026&mon=10").text)
    assert visitor[0] == "run 020" and visitor[-1] == "ride 027"


async def _seed_places(username: str):
    """Routes around a made-up Oslo: one loop past a spot by the water, one run from home
    whose start (home) is cut from the public route, and two runs without a route."""
    from datetime import UTC, datetime, timedelta

    from geoalchemy2 import WKTElement
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Activity

    def line(*pts):
        wkt = ", ".join(f"{lon} {lat} {i * 60}" for i, (lon, lat) in enumerate(pts))
        return WKTElement(f"LINESTRING M ({wkt})", srid=4326)

    loop = line((10.690, 59.920), (10.700, 59.920), (10.710, 59.920))  # past the spot
    home = line((10.750, 59.930), (10.760, 59.930), (10.770, 59.930))
    home_public = line((10.760, 59.930), (10.770, 59.930))  # the first ~560 m hidden
    plan = [
        ("Frognerkilen loop", None, loop, loop),
        ("Run from home", None, home, home_public),
        ("Interval at Bislett", "Oslo, Norway", None, None),
        ("Morning run", "Lacanau, France", None, None),
        ("100% effort", None, None, None),
    ]
    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        u = await make_user(s, username)
        u.profile_mode = "open"
        for i, (title, place, route, public) in enumerate(plan):
            s.add(
                Activity(
                    user_id=u.id,
                    source="manual",
                    sport="run",
                    title=title,
                    location_name=place,
                    start_time=datetime(2026, 11, 20, 7, tzinfo=UTC) - timedelta(days=i),
                    elapsed_s=1800,
                    moving_s=1800,
                    distance_m=5000,
                    route=route,
                    route_public=public,
                    visibility="public",
                )
            )
        await s.commit()
        uid = u.id
    await engine.dispose()
    return uid


def test_search_and_the_spot_filter_and_the_spot_respects_privacy_zones(web):
    import re

    import anyio

    uid = anyio.run(_seed_places, "placefinder")
    login_as(web, uid)
    titles = r'feed-card-title">([^<]+)<'

    def shown(url):
        return re.findall(titles, web.get(url).text)

    assert shown("/?q=bislett") == ["Interval at Bislett"]  # the title, any case
    assert shown("/?q=lacanau") == ["Morning run"]  # the place name
    assert shown("/?q=100%25") == ["100% effort"]  # % is a character, not a wildcard
    assert shown("/?q=50%25") == [] and "Nothing matches." in web.get("/?q=50%25").text

    # a spot by the loop; the owner's own home spot matches on the full route
    assert shown("/?near=59.92,10.70") == ["Frognerkilen loop"]
    assert shown("/?near=59.93,10.75") == ["Run from home"]
    # ~400 m north of the loop: outside 250 m, inside 500 m
    assert shown("/?near=59.9236,10.70") == []
    assert shown("/?near=59.9236,10.70&r=500") == ["Frognerkilen loop"]
    page = web.get("/?near=59.92,10.70&r=500").text
    assert 'name="near" value="59.92,10.7"' in page and "Anywhere</a>" in page
    assert shown("/?near=junk") == shown("/you")  # a bad spot is ignored

    # visitors are matched against the public route: home is hidden, so it finds nothing
    web.cookies.clear()
    assert shown("/@placefinder?near=59.92,10.70") == ["Frognerkilen loop"]
    assert shown("/@placefinder?near=59.93,10.75") == []
    assert shown("/@placefinder?q=bislett") == ["Interval at Bislett"]


async def _seed_circle():
    """Three people. ana approves followers and has one activity of each visibility;
    bo is open; cy watches from outside."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Activity

    engine = create_async_engine(get_settings().database_url)
    ids = {}
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        for name, mode in (("ana", "approval"), ("bo", "open"), ("cy", "open")):
            u = await make_user(s, f"circle_{name}")
            u.profile_mode = mode
            ids[name] = u
        await s.flush()
        for i, vis in enumerate(("public", "followers", "private")):
            a = Activity(
                user_id=ids["ana"].id,
                source="manual",
                sport="run",
                title=f"Ana {vis}",
                start_time=datetime(2026, 11, 20, 7, tzinfo=UTC) - timedelta(days=i),
                elapsed_s=1800,
                moving_s=1800,
                distance_m=5000,
                visibility=vis,
            )
            s.add(a)
            await s.flush()
            ids[f"ana_{vis}"] = a.id
        s.add(
            Activity(
                user_id=ids["bo"].id,
                source="manual",
                sport="ride",
                title="Bo public",
                start_time=datetime(2026, 11, 21, 7, tzinfo=UTC),
                elapsed_s=3600,
                moving_s=3600,
                distance_m=20000,
                visibility="public",
            )
        )
        await s.commit()
        out = {k: (v.id if hasattr(v, "id") else v) for k, v in ids.items()}
    await engine.dispose()
    return out


def test_follows_requests_and_what_followers_see(web):
    import re

    import anyio

    ids = anyio.run(_seed_circle)
    titles = r'feed-card-title">([^<]+)<'

    def csrf(url="/follows"):
        return web.get(url).text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    def post(url, **data):
        return web.post(url, data={"csrf": csrf(), **data}, follow_redirects=False)

    def sees(activity):
        return web.get(f"/activities/{ids[activity]}").status_code == 200

    # cy, a stranger: ana approves followers, so nothing of hers shows, not even public
    login_as(web, ids["cy"])
    profile = web.get("/@circle_ana").text
    assert "Request to follow" in profile and "approves followers" in profile
    assert not re.findall(titles, profile)
    assert not any(sees(f"ana_{v}") for v in ("public", "followers", "private"))

    # cy asks; it waits for ana
    assert post("/@circle_ana/follow").status_code == 303
    assert "Requested" in web.get("/@circle_ana").text and not sees("ana_public")
    assert web.post("/@circle_ana/follow", data={"csrf": "wrong"}).status_code in (400, 403)
    assert post("/@circle_cy/follow").status_code == 400  # not yourself

    # ana sees the request in the nav and on People, and accepts
    login_as(web, ids["ana"])
    home = web.get("/").text
    assert 'class="nav-badge">1' in home
    people = web.get("/follows").text
    assert "Circle_Cy" in people and "Accept" in people
    import re as _re

    cy_actor = _re.search(r'action="/follows/(\d+)/accept"', people).group(1)
    assert post(f"/follows/{cy_actor}/accept").status_code == 303
    assert 'class="nav-badge"' not in web.get("/").text

    # now cy sees public and followers-only, never private, in the feed and on the page
    login_as(web, ids["cy"])
    assert sees("ana_public") and sees("ana_followers") and not sees("ana_private")
    assert re.findall(titles, web.get("/@circle_ana").text) == ["Ana public", "Ana followers"]
    feed = web.get("/following").text
    assert re.findall(titles, feed) == ["Ana public", "Ana followers"]
    assert 'class="feed-author"' in feed and "Circle_Ana" in feed

    # following an open profile is instant
    assert post("/@circle_bo/follow").status_code == 303
    assert re.findall(titles, web.get("/following").text)[0] == "Bo public"
    assert "<strong>2</strong> following</a>" in web.get("/@circle_cy").text  # own: links
    assert "Following" in web.get("/follows?tab=following").text

    # ana removes cy: back to a stranger
    login_as(web, ids["ana"])
    assert post(f"/follows/{cy_actor}/remove").status_code == 303
    login_as(web, ids["cy"])
    assert not sees("ana_followers") and not sees("ana_public")
    assert re.findall(titles, web.get("/following").text) == ["Bo public"]

    # cy unfollows bo; requests to ana again, and ana opening her profile lets cy in
    assert post("/@circle_bo/unfollow").status_code == 303
    assert re.findall(titles, web.get("/following").text) == []
    post("/@circle_ana/follow")
    login_as(web, ids["ana"])
    settings = web.get("/settings").text
    token = settings.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post(
        "/settings/profile",
        data={"csrf": token, "display_name": "Ana", "profile_mode": "open", "timezone": "UTC"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    login_as(web, ids["cy"])
    assert sees("ana_followers")  # the waiting request was accepted with the switch

    # a private profile can't be followed, and doesn't exist for others
    login_as(web, ids["bo"])
    r = web.post(
        "/settings/profile",
        data={
            "csrf": csrf("/settings"),
            "display_name": "Bo",
            "profile_mode": "private",
            "timezone": "UTC",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    login_as(web, ids["cy"])
    assert web.get("/@circle_bo").status_code == 404
    assert post("/@circle_bo/follow").status_code == 404

    # logged out: the photo/picture/activity rules are the same one
    web.cookies.clear()
    assert web.get(f"/activities/{ids['ana_public']}").status_code == 200  # ana is open now
    pic = web.get(f"/activities/{ids['ana_public']}/picture.png")
    assert pic.status_code == 200 and pic.headers["content-type"] == "image/png"
    import io as _io

    from PIL import Image as _Image

    assert _Image.open(_io.BytesIO(pic.content)).mode == "P"  # 256 colours: small to share
    assert web.get(f"/activities/{ids['ana_followers']}").status_code == 404
    assert web.get(f"/activities/{ids['ana_followers']}/picture.png").status_code == 404
    assert web.get("/following", follow_redirects=False).status_code in (302, 303, 401)


def _session_with(data: dict) -> str:
    import base64
    import json

    import itsdangerous

    from fedisport.config import get_settings

    secret = get_settings().session_secret.get_secret_value() or "dev-only-not-secret"
    return (
        itsdangerous.TimestampSigner(secret)
        .sign(base64.b64encode(json.dumps(data).encode()))
        .decode()
    )


async def _invite_code() -> str:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.auth.oidc import create_invite
    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        code = await create_invite(s, created_by=None)
        await s.commit()
    await engine.dispose()
    return code


def test_the_sign_in_name_is_the_handle_and_the_form_cant_change_it(web):
    import re

    import anyio

    def arrive(pending):
        web.cookies.clear()
        web.cookies.set("fedisport_session", _session_with({"pending": pending}))
        page = web.get("/welcome").text
        return page, page.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    ident = {"iss": "https://idp.test", "name": "Kim", "suggested": "kimlogin"}
    page, token = arrive({**ident, "sub": "kc-kim", "handle": "kimlogin"})
    assert "Welcome, @kimlogin" in page and 'name="username"' not in page
    assert 'value="approval" checked' in page and "Recommended" in page  # approve followers
    r = web.post(
        "/welcome",
        data={
            "csrf": token,
            "invite": anyio.run(_invite_code),
            "username": "sneaky",
            "accept_terms": "1",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "@kimlogin" in web.get("/settings").text and web.get("/@sneaky").status_code == 404

    # a sign-in name that can't be a handle: the welcome page asks, as before
    page, token = arrive({**ident, "sub": "kc-dot", "handle": None, "suggested": "kimdot"})
    assert "Pick your handle" in page and re.search(r'name="username"[^>]*', page)
    r = web.post(
        "/welcome",
        data={
            "csrf": token,
            "invite": anyio.run(_invite_code),
            "username": "kim_dot",
            "accept_terms": "1",
            "profile_mode": "approval",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303 and "Approves followers" in web.get("/@kim_dot").text
    web.cookies.clear()


async def test_handle_from_idp_takes_only_usable_free_names(db):
    from fedisport.auth.oidc import handle_from_idp

    await make_user(db, "taken_one")
    assert await handle_from_idp(db, {"preferred_username": "Fresh_Name"}) == "fresh_name"
    assert await handle_from_idp(db, {"preferred_username": "taken_one"}) is None
    assert await handle_from_idp(db, {"preferred_username": "kim.dot"}) is None
    assert await handle_from_idp(db, {"preferred_username": "x" * 31}) is None
    assert await handle_from_idp(db, {}) is None


async def _seed_chat():
    """dee is open, with three public activities, one per comment policy; and one only
    for followers. eli will follow her; fay is a signed-in stranger."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Activity

    engine = create_async_engine(get_settings().database_url)
    ids = {}
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        for name in ("dee", "eli", "fay"):
            u = await make_user(s, f"chat_{name}")
            u.profile_mode = "open"
            ids[name] = u
        await s.flush()
        plan = [
            ("followers", "public", "followers"),
            ("everyone", "public", "everyone"),
            ("nobody", "public", "nobody"),
            ("secret", "followers", "followers"),
        ]
        for i, (key, vis, policy) in enumerate(plan):
            a = Activity(
                user_id=ids["dee"].id,
                source="manual",
                sport="run",
                title=f"Dee {key}",
                start_time=datetime(2026, 11, 20, 7, tzinfo=UTC) - timedelta(days=i),
                elapsed_s=1800,
                moving_s=1800,
                distance_m=5000,
                visibility=vis,
                comment_policy=policy,
            )
            s.add(a)
            await s.flush()
            ids[key] = a.id
        await s.commit()
        out = {k: (v.id if hasattr(v, "id") else v) for k, v in ids.items()}
    await engine.dispose()
    return out


def test_likes_comments_replies_and_notifications(web):
    import re

    import anyio

    ids = anyio.run(_seed_chat)

    def csrf():
        return web.get("/follows").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    def post(url, **data):
        return web.post(url, data={"csrf": csrf(), **data}, follow_redirects=False)

    def page(key):
        return web.get(f"/activities/{ids[key]}").text

    def comment(key, body, reply_to=None):
        data = {"body": body} | ({"reply_to": reply_to} if reply_to else {})
        r = post(f"/activities/{ids[key]}/comments", **data)
        m = re.search(r"#comment-(\d+)", r.headers.get("location", ""))
        return int(m.group(1)) if m else None

    # eli follows dee (open: at once, and dee hears about it)
    login_as(web, ids["eli"])
    post("/@chat_dee/follow")

    # fay, a stranger, may like what she can see, but "followers" means followers
    login_as(web, ids["fay"])
    assert post(f"/activities/{ids['followers']}/like").status_code == 303
    assert "You liked this" in page("followers")
    assert comment("followers", "hello") is None
    assert "Only people Chat_Dee has accepted as followers can comment" in page("followers")
    assert comment("everyone", "Lovely loop") is not None  # "everyone" lets her
    assert post(f"/activities/{ids['secret']}/like").status_code == 404  # can't see it
    assert post(f"/activities/{ids['secret']}/comments", body="hi").status_code == 404

    # eli, a follower, comments; the text stays text
    login_as(web, ids["eli"])
    first = comment("followers", "Nice <b>run</b>\nsecond line")
    shown = page("followers")
    assert "Nice &lt;b&gt;run&lt;/b&gt;<br>second line" in shown and "<b>run</b>" not in shown
    r = web.post(
        f"/activities/{ids['followers']}/like",
        data={"csrf": csrf()},
        headers={"HX-Request": "true"},
    )
    assert (
        r.status_code == 200 and 'id="likes"' in r.text and "You and Chat_Fay liked this" in r.text
    )

    # dee answers eli; fay answers dee's answer, which names whom she replies to
    login_as(web, ids["dee"])
    assert post(f"/activities/{ids['followers']}/like").status_code == 400  # not her own
    answer = comment("followers", "Thanks!", reply_to=first)
    login_as(web, ids["fay"])
    assert comment("followers", "me too", reply_to=answer) is None  # still not a follower
    login_as(web, ids["eli"])
    nested = comment("followers", "See you Sunday", reply_to=answer)
    assert "replying to Chat_Dee" in page("followers")

    # notifications: eli hears dee replied; dee hears of the follow, likes and comments
    assert 'class="nav-badge">1' in web.get("/you").text
    notes = web.get("/notifications").text
    assert "replied to your comment on" in notes and "Thanks!" in notes
    assert 'class="nav-badge"' not in web.get("/you").text  # seen is read
    login_as(web, ids["dee"])
    notes = web.get("/notifications").text
    for line in ("started following you", "liked <em>Dee followers</em>",
                 "commented on <em>Dee everyone</em>", "Lovely loop"):  # fmt: skip
        assert line in notes, line
    assert notes.count("commented on <em>Dee followers</em>") == 2  # eli twice, not her own

    # "nobody": no form, not even for dee
    assert "Comments are off" in page("nobody") and comment("nobody", "x") is None

    # removing: eli can't remove fay's comment; dee can (her activity); eli his own
    login_as(web, ids["eli"])
    fays = re.search(r'id="comment-(\d+)"', page("everyone")).group(1)
    assert post(f"/comments/{fays}/delete").status_code == 403
    assert post(f"/comments/{nested}/delete").status_code == 303
    login_as(web, ids["dee"])
    assert post(f"/comments/{fays}/delete").status_code == 303
    assert "Lovely loop" not in page("everyone")  # gone, and nothing left to show
    assert "Comment removed" in page("followers")  # eli's reply, inside a live thread

    # the feed shows the counts; the edit page sets the policy
    you = web.get("/you").text
    assert "♥ 2" in you and "💬 2" in you
    edit = web.get(f"/activities/{ids['followers']}/edit").text
    token = edit.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    web.post(
        f"/activities/{ids['followers']}/edit",
        data={
            "csrf": token,
            "title": "Dee followers",
            "visibility": "public",
            "comment_policy": "nobody",
        },
    )
    assert "Comments are off" in page("followers") and "Thanks!" in page("followers")
    web.cookies.clear()
    assert "Log in</a> to comment" in page("everyone")


class _FakeKeycloak:
    """Stands in for Keycloak's admin API: records what it was asked to do."""

    supports_invites = True

    def __init__(self):
        self.created, self.deleted = [], []

    async def create_account(self, username, email, redirect_uri):
        from fedisport.auth.idp_admin import NewAccount

        self.created.append((username, email, redirect_uri))
        return NewAccount(f"kc-{username}", "abcd-ef01-2345-67", False)

    async def delete_account(self, subject):
        self.deleted.append(subject)

    async def credentials(self, subject):
        from fedisport.auth.idp_admin import Credential

        return [Credential("pw-1", "password", None, 1764400000000),
                Credential("pk-1", "passkey", "MacBook", 1764400000000)]  # fmt: skip


def test_settings_show_how_you_sign_in(web, monkeypatch):
    import anyio

    from fedisport.auth import idp_admin

    kc = _FakeKeycloak()
    monkeypatch.setattr(idp_admin, "get_idp_admin", lambda settings=None: kc)

    async def seed():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from fedisport.config import get_settings

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            u = await make_user(s, "keys_kim")
            await s.commit()
        await engine.dispose()
        return u.id

    login_as(web, anyio.run(seed))
    page = web.get("/settings").text
    assert "<strong>Passkey</strong> <small>MacBook · added" in page
    assert "/auth/action/remove?credential=pk-1" in page  # a password is left
    assert "/auth/action/passkey" in page and "/auth/action/otp" in page
    # (the account page link needs FEDISPORT_IDP_ADMIN=keycloak, which tests don't set)
    assert "Change</a>" in page

    # Keycloak can't be reached: Settings still opens, with the plain password link
    async def broken(subject):
        raise RuntimeError("down")

    monkeypatch.setattr(kc, "credentials", broken)
    page = web.get("/settings")
    assert page.status_code == 200 and "/auth/action/password" in page.text
    assert "Add a passkey" not in page.text


async def _seed_staff():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        boss = await make_user(s, "staff_boss")
        boss.is_admin = True
        mem = await make_user(s, "staff_mem")
        await s.commit()
        out = {"boss": boss.id, "mem": mem.id}
    await engine.dispose()
    return out


def test_invites_accounts_admin_and_suspension(web, monkeypatch):
    import re

    import anyio

    from fedisport.web import admin as admin_routes

    kc = _FakeKeycloak()
    monkeypatch.setattr(admin_routes, "get_idp_admin", lambda: kc)
    ids = anyio.run(_seed_staff)

    def csrf(url="/invites"):
        return web.get(url).text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    def post(url, follow=False, **data):
        return web.post(url, data={"csrf": csrf(), **data}, follow_redirects=follow)

    # a member invites a friend: just a link (no handle to guess, no account yet)
    login_as(web, ids["mem"])
    r = post("/invites", note="from the running club")
    assert r.status_code == 200 and "Send this to from the running club" in r.text
    code = re.search(r"/invite/([0-9a-f-]+)", r.text).group(1)
    assert kc.created == [] and "You have 4 invites left." in r.text

    # the friend opens the link (signed out): the page knows who invited them, and they
    # choose their own handle, checked as they type
    web.cookies.clear()
    landing = web.get(f"/invite/{code}")
    assert landing.status_code == 200 and "Staff_Mem invited you" in landing.text
    assert 'name="handle"' in landing.text
    assert web.get("/invite/0000-nope").status_code == 404
    check = f"/invite/{code}/handle"
    assert "is free" in web.get(check, params={"handle": "staff_newbie"}).text
    assert "taken" in web.get(check, params={"handle": "staff_mem"}).text
    assert "reserved" in web.get(check, params={"handle": "admin"}).text
    assert "3–30" in web.get(check, params={"handle": "ab"}).text
    assert web.get("/invite/0000-nope/handle", params={"handle": "x"}).status_code == 404

    def claim(handle, email="newbie@example.test", c=None):
        c = c or code
        return web.post(f"/invite/{c}", data={"csrf": csrf(f"/invite/{c}"), "handle": handle,
                                             "email": email})  # fmt: skip

    assert claim("Bad Name!").status_code == 400
    assert claim("staff_mem").status_code == 400  # taken
    assert claim("staff_newbie", email="not-an-email").status_code == 400
    r = claim("staff_newbie")
    assert r.status_code == 200 and "abcd-ef01-2345-67" in r.text and "@staff_newbie" in r.text
    assert kc.created[0][:2] == ("staff_newbie", "newbie@example.test")
    assert kc.created[0][2].endswith(f"/invite/{code}")
    # one account per invite; the link now just says to sign in; the handle is held
    r = claim("staff_other")
    assert r.status_code == 400 and "already has an account" in r.text and len(kc.created) == 1
    assert "Your account <strong>@staff_newbie</strong> is ready" in web.get(f"/invite/{code}").text
    assert web.get(check, params={"handle": "staff_other"}).status_code == 404
    login_as(web, ids["mem"])
    assert "Chose @staff_newbie, hasn" in web.get("/invites").text

    # a second invite, taken up and then revoked: its Keycloak account goes too, and the
    # handle is free again
    r = post("/invites", note="oops")
    oops_code = re.search(r"/invite/([0-9a-f-]+)", r.text).group(1)
    web.cookies.clear()
    assert claim("staff_newbie", c=oops_code).status_code == 400  # held by the first
    assert claim("staff_oops", "oops@example.test", c=oops_code).status_code == 200
    login_as(web, ids["mem"])
    oops = re.findall(r"/invites/(\d+)/revoke", web.get("/invites").text)[0]
    post(f"/invites/{oops}/revoke")
    assert kc.deleted == ["kc-staff_oops"] and "Revoked" in web.get("/invites").text
    web.cookies.clear()
    assert web.get(f"/invite/{oops_code}").status_code == 404

    # the admin adds rules; the friend must accept them, and the code is already filled in
    login_as(web, ids["boss"])
    post("/admin/site", name="Club", rules="Be kind\nNo spam", signups="invite",
         invites_per_user="5", invite_days="14", default_profile_mode="open")  # fmt: skip
    web.cookies.clear()
    pending = {"iss": "https://idp.test", "sub": "kc-staff_newbie", "name": "Newbie",
               "suggested": "staff_newbie", "handle": "staff_newbie"}  # fmt: skip
    web.cookies.set("fedisport_session", _session_with({"pending": pending, "invite": code}))
    welcome = web.get("/welcome").text
    assert f'name="invite" value="{code}"' in welcome and "Be kind" in welcome
    token = welcome.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post("/welcome", data={"csrf": token, "invite": code}, follow_redirects=False)
    assert r.status_code == 400 and "accept the rules" in r.text
    r = web.post(
        "/welcome",
        data={"csrf": token, "invite": code, "accept_rules": "1", "accept_terms": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "Approves followers" not in web.get("/@staff_newbie").text  # the site default: open

    # the admin sees who invited whom, and every action lands in the log
    login_as(web, ids["boss"])
    people = web.get("/admin/users").text
    assert "invited by @staff_mem" in people
    assert "joined as" in web.get("/admin/invites").text

    # suspension: signed out at once, gone for everyone, and logged
    login_as(web, ids["mem"])
    assert web.get("/you", follow_redirects=False).status_code == 200
    login_as(web, ids["boss"])
    assert post(f"/admin/users/{ids['mem']}/suspend").status_code == 303
    assert web.get("/@staff_mem").status_code == 404
    login_as(web, ids["mem"])
    assert web.get("/you", follow_redirects=False).status_code == 303  # to the login
    login_as(web, ids["boss"])
    post(f"/admin/users/{ids['boss']}/suspend")  # refused: you can't suspend yourself
    post(f"/admin/users/{ids['boss']}/demote")  # refused: ask another admin
    page = web.get("/admin/users")  # still an admin, still here
    assert page.status_code == 200 and 'Staff_Boss <em class="rec">admin</em></strong>' in page.text
    post(f"/admin/users/{ids['mem']}/unsuspend")
    assert web.get("/@staff_mem").status_code == 200
    log = web.get("/admin/audit").text
    for line in ("suspended @staff_mem", "unsuspended @staff_mem", "changed site settings"):
        assert line in log, line

    # closed: members can't invite; and the admin pages don't exist for members
    post("/admin/site", name="Club", rules="", signups="closed", invites_per_user="5",
         invite_days="14", default_profile_mode="approval")  # fmt: skip
    login_as(web, ids["mem"])
    assert "Invites are paused" in web.get("/invites").text
    assert post("/invites", note="late").status_code == 400
    assert web.get("/admin/users").status_code == 404
    assert web.get("/about").status_code == 200 and "Staff_Boss" in web.get("/about").text
    # suspended members can't act through any page either, not just the ones that load them
    login_as(web, ids["boss"])
    post(f"/admin/users/{ids['mem']}/suspend")
    login_as(web, ids["mem"])
    assert web.get("/follows", follow_redirects=False).status_code == 303
    login_as(web, ids["boss"])  # leave the shared site settings as the other tests expect
    post(f"/admin/users/{ids['mem']}/unsuspend")
    post("/admin/site", name="Fedisport", rules="", signups="invite", invites_per_user="5",
         invite_days="14", default_profile_mode="approval")  # fmt: skip
    web.cookies.clear()


async def test_a_claimed_invite_only_lets_its_handle_in(db):
    from fedisport.auth import oidc
    from fedisport.domain import admin

    boss = await make_user(db, "solo_boss")
    boss.is_admin = True
    made = await admin.create_invite(db, boss)
    await admin.claim_invite(db, made.code, _FakeKeycloak(), handle="solo_kim",
                             email="kim@example.test", public_url="https://x.test")  # fmt: skip
    ident = {"iss": "https://idp.test", "sub": "kc-other"}
    with pytest.raises(oidc.OnboardingError, match="This invite is for @solo_kim"):
        await oidc.complete_onboarding(db, ident, made.code, "solo_someone", "Someone")
    user = await oidc.complete_onboarding(
        db,
        ident,
        made.code,
        "solo_kim",
        "Kim",
        accepted_rules=True,  # whatever the site has
    )
    assert user.username == "solo_kim" and made.invite.used_by == user.id


async def test_encrypted_writer_round_trips_in_chunks(db, monkeypatch):
    import os

    from fedisport import storage

    monkeypatch.setattr(storage, "CHUNK", 1000)
    data = os.urandom(4321)
    w = storage.EncryptedWriter("exports/test/roundtrip.enc")
    for i in range(0, len(data), 333):
        w.write(data[i : i + 333])
    assert w.tell() == len(data) and w.close() == len(data)
    raw = storage._path("exports/test/roundtrip.enc").read_bytes()
    assert raw.count(b"\n") == 5 and data[:50] not in raw  # five tokens, nothing plain
    assert b"".join(storage.read_chunks("exports/test/roundtrip.enc")) == data
    storage.delete("exports/test/roundtrip.enc")


async def _seed_leaver():
    """leaver has a recorded run (with its original), gear, a private area; stayer
    follows them and commented on the run."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Gear
    from fedisport.domain import privacy, social
    from fedisport.domain.ingest import accept_upload, process_source_file
    from fedisport.domain.interactions import add_comment

    from .conftest import to_gpx

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        leaver, stayer = await make_user(s, "bye_leaver"), await make_user(s, "bye_stayer")
        leaver.profile_mode = stayer.profile_mode = "open"
        leaver.privacy_trim_m = 0
        gpx = to_gpx(_run_samples(6, 300, 4.0))
        up = await accept_upload(s, leaver.id, "morning.gpx", gpx)
        await s.commit()
        run = await process_source_file(s, up.source_file.id)
        s.add(Gear(user_id=leaver.id, type="shoes", name="Old faithful"))
        await privacy.add_zone(s, leaver.id, 59.9, 10.7, 200, "Home")
        await social.follow(s, stayer, leaver)
        acc = await social.access(s, stayer, leaver)
        await add_comment(s, stayer, run, leaver, acc, "Strong finish!")
        await s.commit()
        out = {"leaver": leaver.id, "stayer": stayer.id, "run": run.id, "gpx": gpx,
               "key": up.source_file.storage_key, "sub": leaver.oidc_subject}  # fmt: skip
    await engine.dispose()
    return out


async def _run_export_job(export_id: int):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.domain.account import run_export

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        await run_export(s, export_id)
    await engine.dispose()


def test_export_everything_then_delete_the_account(web, monkeypatch):
    import io
    import json
    import re
    import zipfile

    import anyio

    from fedisport import jobs, storage
    from fedisport.web import account as account_routes

    queued = []

    async def fake_enqueue(export_id):
        queued.append(export_id)

    monkeypatch.setattr(jobs, "enqueue_export", fake_enqueue)
    kc = _FakeKeycloak()
    monkeypatch.setattr(account_routes, "get_idp_admin", lambda: kc)
    ids = anyio.run(_seed_leaver)

    def csrf():
        return web.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    # ask for an export; a second ask while it's being made doesn't queue another
    login_as(web, ids["leaver"])
    web.post("/settings/export", data={"csrf": csrf()}, follow_redirects=False)
    web.post("/settings/export", data={"csrf": csrf()}, follow_redirects=False)
    assert len(queued) == 1 and "Making your export" in web.get("/settings").text
    anyio.run(_run_export_job, queued[0])
    page = web.get("/settings").text
    url = re.search(r'href="(/settings/export/\d+\.zip)"', page).group(1)
    # what's inside is said before downloading
    assert "Ready, with 1 activity, 1 original file, 0 photos," in page
    assert "1 private place, 1 follower, 0 accounts followed, 0 likes, 0 comments." in page
    r = web.get(url)
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    names = set(z.namelist())
    run = ids["run"]
    expected = ["README.txt", "profile.json", "activities.json", f"activities/{run}.json"]
    expected += [f"originals/{run}_morning.gpx", "gear.json", "privacy_zones.json", "social.json"]
    for name in expected:
        assert name in names, name
    assert z.read(f"originals/{run}_morning.gpx") == ids["gpx"]  # exactly as uploaded
    profile = json.loads(z.read("profile.json"))
    assert profile["handle"].startswith("@bye_leaver@") and "encrypted_private_key" not in profile
    detail = json.loads(z.read(f"activities/{run}.json"))
    assert len(detail["route"]["geometry"]["coordinates"]) > 100  # the full route: it's theirs
    assert json.loads(z.read("gear.json"))[0]["name"] == "Old faithful"
    social_part = json.loads(z.read("social.json"))
    assert social_part["followers"][0]["handle"].startswith("@bye_stayer@")
    assert social_part["comments_received"][0]["text"] == "Strong finish!"

    # nobody else can fetch it
    login_as(web, ids["stayer"])
    assert web.get(url).status_code == 404

    # deleting: the handle must be typed; then everything goes, the sign-in account too
    login_as(web, ids["leaver"])
    r = web.post(
        "/settings/delete", data={"csrf": csrf(), "confirm": "nope"}, follow_redirects=False
    )
    assert r.headers["location"] == "/settings#data" and web.get("/@bye_leaver").status_code == 200
    assert storage._path(ids["key"]).exists()
    r = web.post(
        "/settings/delete", data={"csrf": csrf(), "confirm": "@bye_leaver"}, follow_redirects=False
    )
    assert r.headers["location"] == "/goodbye"
    assert kc.deleted == [ids["sub"]]
    assert not storage._path(ids["key"]).exists()  # the original, gone from disk
    login_as(web, ids["stayer"])
    assert web.get("/@bye_leaver").status_code == 404
    assert web.get(f"/activities/{run}").status_code == 404
    assert "<strong>0</strong> following" in web.get("/@bye_stayer").text
    web.cookies.clear()


async def test_the_only_admin_cant_delete_their_account(db):
    from sqlalchemy import update

    from fedisport.auth.idp_admin import NullAdmin
    from fedisport.db.models import User
    from fedisport.domain.account import AccountError, delete_account

    boss = await make_user(db, "lone_boss")
    await make_user(db, "lone_member")
    # alone at the top (this transaction is rolled back, other tests' admins come back)
    await db.execute(update(User).where(User.id != boss.id).values(is_admin=False))
    boss.is_admin = True
    await db.flush()
    with pytest.raises(AccountError, match="only admin"):
        await delete_account(db, boss, NullAdmin())


def _run_samples(start_hour: int, steps: int, secs_per_step: float):
    """A straight run north, 11.12 m per step, starting at a given hour (distinct starts)."""
    from datetime import UTC, datetime, timedelta

    from fedisport.ingest.model import Sample

    t0 = datetime(2026, 3, 1, start_hour, 0, tzinfo=UTC)
    return [
        Sample(time=t0 + timedelta(seconds=i * secs_per_step), lat=60 + i * 0.0001, lon=10.0)
        for i in range(steps)
    ]


async def test_personal_bests_follow_visibility_and_recompute_on_a_version_bump(db, monkeypatch):
    from dataclasses import replace

    from sqlalchemy import select

    from fedisport.db.models import Activity
    from fedisport.domain.analysis import best_efforts
    from fedisport.domain.analysis.bests import personal_bests
    from fedisport.domain.analysis.runner import analyze_pending
    from fedisport.domain.ingest import accept_upload, process_source_file
    from fedisport.web.profile import visible_to

    from .conftest import to_gpx

    user = await make_user(db, "bestie")
    user.privacy_trim_m = 0
    user.profile_mode = "open"  # visitors see public activities on open profiles only
    ids = {}
    # a slow public 6.7 km run, and a faster followers-only 5.6 km one
    for name, hour, steps, pace, vis in (
        ("slow", 7, 600, 4.0, "public"),
        ("fast", 9, 500, 3.0, "followers"),
    ):
        up = await accept_upload(
            db, user.id, f"{name}.gpx", to_gpx(_run_samples(hour, steps, pace))
        )
        a = await process_source_file(db, up.source_file.id)
        a.visibility = vis
        ids[name] = a.id
    await db.flush()

    from fedisport.db.models import ActivityAnalysis

    async def versions():
        rows = await db.execute(
            select(ActivityAnalysis.activity_id, ActivityAnalysis.version).where(
                ActivityAnalysis.activity_id.in_(ids.values())
            )
        )
        return dict(rows.all())

    while await analyze_pending(db):  # (other tests' committed activities come along too)
        pass
    v = best_efforts.VERSION
    assert await versions() == {ids["slow"]: v, ids["fast"]: v}
    assert await analyze_pending(db) == 0  # done: nothing left at this version

    def by_key(bests):
        return {b.key: b for b in bests}

    mine = by_key(await personal_bests(db, visible_to(user, user)))
    assert mine["best_5000"].activity_id == ids["fast"]
    assert mine["best_5000"].seconds == pytest.approx(5000 / 11.119 * 3, rel=0.01)
    assert mine["longest"].activity_id == ids["slow"]

    # a visitor only gets bests from what they may see: the private fast run doesn't exist
    theirs = by_key(await personal_bests(db, visible_to(None, user)))
    assert theirs["best_5000"].activity_id == ids["slow"]

    # treadmill sessions don't make records
    fast = await db.get(Activity, ids["fast"])
    fast.indoor = True
    await db.flush()
    assert (
        by_key(await personal_bests(db, visible_to(user, user)))["best_5000"].activity_id
        == (ids["slow"])
    )

    # the owner's "doesn't count for records" switch: the next best takes over, and
    # switching it back restores the record
    fast.indoor = False
    fast.counts_for_records = False
    await db.flush()
    mine = by_key(await personal_bests(db, visible_to(user, user)))
    assert mine["best_5000"].activity_id == ids["slow"]
    fast.counts_for_records = True
    await db.flush()
    mine = by_key(await personal_bests(db, visible_to(user, user)))
    assert mine["best_5000"].activity_id == ids["fast"]

    # bumping the analyzer's version recomputes the history
    monkeypatch.setattr(best_efforts, "ANALYZER", replace(best_efforts.ANALYZER, version=v + 1))
    while await analyze_pending(db):
        pass
    assert await versions() == {ids["slow"]: v + 1, ids["fast"]: v + 1}


def test_the_edit_form_switches_records_off_and_on(web):
    import re

    import anyio
    from sqlalchemy import select

    from fedisport.db.models import Activity

    owner = anyio.run(_seed_profile, "recordkeeper", "open")
    login_as(web, owner)
    aid = int(
        re.search(r'href="/activities/(\d+)" class="feed-card"', web.get("/you").text).group(1)
    )
    edit = web.get(f"/activities/{aid}/edit").text
    csrf = edit.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    form = {"csrf": csrf, "title": "Track session", "visibility": "followers"}

    async def counts():
        from sqlalchemy.ext.asyncio import create_async_engine

        from fedisport.config import get_settings

        engine = create_async_engine(get_settings().database_url)
        try:
            async with engine.connect() as c:
                q = select(Activity.counts_for_records).where(Activity.id == aid)
                return await c.scalar(q)
        finally:
            await engine.dispose()

    r = web.post(f"/activities/{aid}/edit", data=form | {"no_records": "1"}, follow_redirects=False)
    assert r.status_code == 303 and anyio.run(counts) is False
    # an unticked checkbox sends nothing: saving without it counts again
    web.post(f"/activities/{aid}/edit", data=form, follow_redirects=False)
    assert anyio.run(counts) is True
    web.cookies.clear()


async def _seed_everyone():
    """Who shows on Everyone: open, approval (followed and not), private and suspended."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Activity, Follow

    engine = create_async_engine(get_settings().database_url)
    ids = {}
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        people = {}
        for name, mode in (
            ("me", "approval"),
            ("open", "open"),
            ("appr", "approval"),
            ("friend", "approval"),
            ("priv", "private"),
            ("gone", "open"),
        ):
            u = await make_user(s, f"every_{name}")
            u.profile_mode = mode
            people[name] = u
        people["gone"].suspended_at = datetime.now(UTC)
        await s.flush()
        n = 0
        for name, u in people.items():
            for vis in ("public", "followers", "private"):
                n += 1
                s.add(
                    Activity(
                        user_id=u.id,
                        source="manual",
                        sport="run",
                        title=f"Every {name} {vis}",
                        start_time=datetime(2030, 1, 1, 7, tzinfo=UTC) - timedelta(hours=n),
                        elapsed_s=1800,
                        moving_s=1800,
                        distance_m=5000,
                        visibility=vis,
                    )
                )
        from fedisport.domain.social import local_actor

        me, friend = await local_actor(s, people["me"]), await local_actor(s, people["friend"])
        s.add(Follow(follower_id=me.id, followed_id=friend.id, state="accepted"))
        await s.commit()
        ids = {k: v.id for k, v in people.items()}
    await engine.dispose()
    return ids


def test_everyone_feed_shows_only_what_profiles_would(web):
    import re

    import anyio

    ids = anyio.run(_seed_everyone)
    login_as(web, ids["me"])
    shown = set(re.findall(r'feed-card-title">(Every [^<]+)<', web.get("/everyone").text))
    assert shown == {
        "Every me public",
        "Every me followers",
        "Every open public",
        "Every friend public",
        "Every friend followers",
    }
    tabs = web.get("/everyone").text
    assert tabs.index(">Everyone<") < tabs.index(">Following<") < tabs.index(">You<")
    # following someone: home is Following; the feed carries author names
    assert "Every friend public" in web.get("/").text
    web.cookies.clear()
    assert web.get("/everyone", follow_redirects=False).status_code in (302, 303, 401)


async def _seed_search():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        ids = {}
        for name, mode in (
            ("seek_me", "approval"),
            ("seek_open", "open"),
            ("seek_hidden", "private"),
        ):
            u = await make_user(s, name)
            u.profile_mode = mode
            ids[name] = u
        await s.commit()
        ids = {k: v.id for k, v in ids.items()}
    await engine.dispose()
    return ids


def test_search_finds_people_here_and_elsewhere(web, monkeypatch):
    import anyio

    from fedisport.config import get_settings
    from fedisport.federation import fetch
    from fedisport.federation.fetch import FetchError

    ids = anyio.run(_seed_search)
    login_as(web, ids["seek_me"])
    assert 'href="/search"' in web.get("/you").text  # the button in the top bar

    # by name: open and approval profiles, never a private one
    page = web.get("/search?q=seek_").text
    assert "@seek_open" in page and "@seek_me" in page and "@seek_hidden" not in page
    assert "No one here matches" in web.get("/search?q=zzznobody").text

    # our own handles and URLs go straight to the page
    domain = get_settings().domain
    r = web.get(f"/search?q=@seek_open@{domain}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/@seek_open"
    r = web.get(f"/search?q=@seek_hidden@{domain}", follow_redirects=False)
    assert r.status_code == 200 and "No one here is called" in r.text
    base = get_settings().public_url
    r = web.get(f"/search?q={base}/@seek_open", follow_redirects=False)
    assert r.headers["location"] == "/@seek_open"
    r = web.get(f"/search?q={base}/activities/5", follow_redirects=False)
    assert r.headers["location"] == "/activities/5"

    # someone elsewhere: WebFinger, then their actor document; remembered for next time
    calls = []

    async def fake_get_json(url, accept=fetch.AP_ACCEPT, signer=None):
        if "nodeinfo" not in url:
            assert signer is not None  # lookups are signed as the instance actor
        calls.append(url)
        if "/.well-known/webfinger" in url:
            assert "resource=acct%3Arunner%40remote.example" in url
            return {
                "links": [
                    {
                        "rel": "self",
                        "type": "application/activity+json",
                        "href": "https://remote.example/users/runner",
                    }
                ]
            }, url
        if url == "https://remote.example/users/runner":
            return {
                "id": url,
                "type": "Person",
                "preferredUsername": "runner",
                "name": "Rita <b>Runner</b>",
                "summary": "<p>Trail &amp; road</p>",
                "inbox": url + "/inbox",
                "url": "https://remote.example/@runner",
            }, url
        if url == "https://remote.example/@runner/42":
            return {
                "id": "https://remote.example/users/runner/statuses/42",
                "type": "Note",
                "attributedTo": "https://remote.example/users/runner",
                "content": "<p>Long run today</p>",
                "url": url,
                "published": "2026-11-27T08:00:00Z",
            }, url
        raise FetchError("remote.example doesn't know that address")

    monkeypatch.setattr(fetch, "get_json", fake_get_json)
    page = web.get("/search?q=@runner@remote.example").text
    assert "Rita Runner" in page and "@runner@remote.example" in page
    assert "Trail &amp; road" in page and 'href="https://remote.example/@runner"' in page
    n = len(calls)
    web.get("/search?q=runner@remote.example")
    assert len(calls) == n  # cached: no second fetch
    assert "@runner@remote.example" in web.get("/search?q=rita").text  # looked up before

    page = web.get("/search?q=https://remote.example/@runner/42").text
    assert "Long run today" in page and "Open on remote.example" in page

    # a post whose author is on another server is refused
    async def lying(url, accept=fetch.AP_ACCEPT, signer=None):
        return {"id": url, "type": "Note", "attributedTo": "https://other.example/users/x"}, url

    monkeypatch.setattr(fetch, "get_json", lying)
    assert (
        "claims an author on another server"
        in web.get("/search?q=https://remote.example/notes/1").text
    )

    # live (htmx, while typing): just the results, and never a remote fetch
    async def no_fetch(*a, **kw):
        raise AssertionError("typing must not fetch")

    monkeypatch.setattr(fetch, "get_json", no_fetch)
    hx = {"HX-Request": "true"}
    part = web.get("/search?q=seek_op", headers=hx)
    assert "<html" not in part.text and "@seek_open" in part.text
    assert (
        "Press Enter to look up @someone@far.example"
        in web.get("/search?q=@someone@far.example", headers=hx).text
    )
    assert "Rita Runner" in web.get("/search?q=@runner@remote.example", headers=hx).text  # cached
    part = web.get(f"/search?q=@seek_open@{domain}", headers=hx, follow_redirects=False)
    assert part.status_code == 200 and "@seek_open" in part.text
    assert 'href="/@seek_open"' in web.get(f"/search?q={base}/@seek_open", headers=hx).text
    assert 'hx-get="/search"' in web.get("/search").text

    web.cookies.clear()
    assert web.get("/search?q=x", follow_redirects=False).status_code in (302, 303, 401)

    # the instance actor that signed those lookups, and its key verifies a signature
    import base64

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    from fedisport.federation.signing import signing_string

    r = web.get("/actor")
    assert r.headers["content-type"].startswith("application/activity+json")
    doc = r.json()
    assert doc["id"] == f"{base}/actor" and doc["type"] == "Application"
    assert doc["publicKey"]["id"] == f"{base}/actor#main-key"
    assert "PRIVATE" not in r.text
    import anyio as _anyio

    from fedisport import db as dbmod
    from fedisport.federation import instance

    async def sign_one():
        async with dbmod.get_sessionmaker()() as s:
            return (await instance.signer(s))(
                "GET", "https://remote.example/users/x?a=1", "remote.example"
            )

    h = _anyio.run(sign_one)
    fields = dict(p.split("=", 1) for p in h["Signature"].split(","))
    assert fields["keyId"].strip('"') == f"{base}/actor#main-key"
    sig = base64.b64decode(fields["signature"].strip('"'))
    load_pem_public_key(doc["publicKey"]["publicKeyPem"].encode()).verify(
        sig,
        signing_string(
            "GET", "https://remote.example/users/x?a=1", "remote.example", h["Date"]
        ).encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    assert web.get("/actor").json()["publicKey"] == doc["publicKey"]  # made once, then kept
    domain = get_settings().domain
    jrd = web.get(f"/.well-known/webfinger?resource=acct:{domain}@{domain}").json()
    assert jrd["links"][0]["href"] == f"{base}/actor"
    person = web.get(f"/.well-known/webfinger?resource=acct:seek_open@{domain}").json()
    assert person["links"][0]["href"] == f"{base}/users/seek_open"  # people are published


# --- federation: publishing, the inbox, following across servers ----------------------


async def _seed_fed():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        ids = {}
        from sqlalchemy import select as _select

        from fedisport.db.models import User as _User

        for name, mode in (("fed_open", "open"), ("fed_appr", "approval"), ("fed_priv", "private")):
            u = await s.scalar(_select(_User).where(_User.username == name))  # shared by tests
            u = u or await make_user(s, name)
            u.profile_mode = mode
            ids[name] = u
        await s.commit()
        ids = {k: v.id for k, v in ids.items()}
    await engine.dispose()
    return ids


class _FarServer:
    """A pretend Fedisport server at far.example (and a Mastodon at masto.example)."""

    _keys = None  # one keypair per server, like a real one (the inbox caches keys)

    def __init__(self):
        from fedisport.crypto import generate_actor_keypair, generate_secret, load_private_key

        if _FarServer._keys is None:
            kek = generate_secret()
            _FarServer._keys = (kek, generate_actor_keypair(kek), generate_actor_keypair(kek))
        kek, pair, other = _FarServer._keys
        self.key = load_private_key(kek, pair.encrypted_private)
        self.uri = "https://far.example/users/rita"
        self.key_id = self.uri + "#main-key"
        self.doc = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": self.uri,
            "type": "Person",
            "preferredUsername": "rita",
            "name": "Rita Far",
            "inbox": self.uri + "/inbox",
            "endpoints": {"sharedInbox": "https://far.example/inbox"},
            "url": "https://far.example/@rita",
            "outbox": self.uri + "/outbox",
            "icon": {"type": "Image", "url": "https://far.example/rita.png"},
            "publicKey": {"id": self.key_id, "owner": self.uri, "publicKeyPem": pair.public_pem},
        }
        self.outbox_items = []
        self.extra = {}  # url -> document, for a test to serve
        self.detail_seen_signed = []
        self.masto = {
            **self.doc,
            "id": "https://masto.example/users/max",
            "preferredUsername": "max",
            "name": "Max",
            "inbox": "https://masto.example/users/max/inbox",
            "endpoints": {},
            "url": "https://masto.example/@max",
            "publicKey": {
                "id": "https://masto.example/users/max#main-key",
                "owner": "https://masto.example/users/max",
                "publicKeyPem": other.public_pem,
            },
        }

    async def get_json(self, url, accept=None, signer=None):
        from fedisport.federation.fetch import FetchError

        if url in self.extra:
            return self.extra[url], url
        for host, software, doc in (
            ("far.example", "fedisport", self.doc),
            ("masto.example", "mastodon", self.masto),
        ):
            if url == f"https://{host}/.well-known/nodeinfo":
                return {
                    "links": [
                        {
                            "rel": "http://nodeinfo.diaspora.software/ns/schema/2.1",
                            "href": f"https://{host}/nodeinfo/2.1",
                        }
                    ]
                }, url
            if url == f"https://{host}/nodeinfo/2.1":
                return {"software": {"name": software}}, url
            if url.startswith(f"https://{host}/.well-known/webfinger"):
                return {
                    "links": [
                        {"rel": "self", "type": "application/activity+json", "href": doc["id"]}
                    ]
                }, url
            if url == doc["id"]:
                return doc, url
        if url == self.uri + "/outbox":
            return {"type": "OrderedCollection", "first": self.uri + "/outbox?page=true"}, url
        if url == self.uri + "/outbox?page=true":
            return {"type": "OrderedCollectionPage", "orderedItems": self.outbox_items}, url
        if url.startswith(self.uri + "/workouts/") and url.endswith("/detail"):
            self.detail_seen_signed.append(signer is not None)
            return {
                "type": "fedisport:WorkoutDetail",
                "route": {
                    "type": "LineString",
                    "coordinates": [
                        [10.70 + i * 0.002, 59.92 + i * 0.001, i * 20 + i % 3 * 3]
                        for i in range(12)
                    ],
                },
                "splits": [{"m": 1000.0, "s": 300.0, "hr": 150}, {"m": 500.0, "s": 160.0}],
            }, url
        raise FetchError("not found")

    def note(self, n, title, visibility="followers", start="2030-01-02T07:00:00Z"):
        public = "https://www.w3.org/ns/activitystreams#Public"
        to = (
            [public, self.uri + "/followers"]
            if visibility == "public"
            else [self.uri + "/followers"]
        )
        oid = f"{self.uri}/workouts/{n}"
        return {
            "id": oid, "type": "Note", "attributedTo": self.uri, "to": to, "cc": [],
            "content": f"<p>{title}</p>", "url": f"https://far.example/@rita/workouts/{n}",
            "workout": {"sport": "run", "name": title, "distance": 10000.0, "movingTime": 3000,
                        "elapsedTime": 3100, "elevationGain": 80, "startTime": start,
                        "detail": oid + "/detail"},
        }  # fmt: skip

    def get(self, web, path, key=None, key_id=None):
        from fedisport.config import get_settings
        from fedisport.federation import lookup
        from fedisport.federation.signing import signer_for

        h = signer_for(key or self.key, key_id or self.key_id)(
            "GET", f"{get_settings().public_url}{path}", lookup.our_host()
        )
        return web.get(path, headers={**h, "Accept": "application/activity+json"})

    def post(self, web, path, activity, key=None, key_id=None, body=None):
        import json

        from fedisport.config import get_settings
        from fedisport.federation import lookup
        from fedisport.federation.signing import signer_for

        signed = json.dumps(activity).encode()
        h = signer_for(key or self.key, key_id or self.key_id)(
            "POST", f"{get_settings().public_url}{path}", lookup.our_host(), signed
        )
        return web.post(
            path,
            content=body if body is not None else signed,
            headers={**h, "Content-Type": "application/activity+json"},
        )


def test_people_are_published_as_their_profile_mode_allows(web):
    import anyio

    from fedisport.config import get_settings

    anyio.run(_seed_fed)
    base, domain = get_settings().public_url, get_settings().domain
    AP = {"Accept": "application/activity+json"}

    doc = web.get("/users/fed_open", headers=AP).json()
    assert doc["id"] == f"{base}/users/fed_open" and doc["type"] == "Person"
    assert doc["manuallyApprovesFollowers"] is False
    assert doc["publicKey"]["id"] == f"{base}/users/fed_open#main-key"
    assert doc["endpoints"]["sharedInbox"] == f"{base}/inbox"
    assert "PRIVATE" not in web.get("/users/fed_open", headers=AP).text
    assert web.get("/users/fed_appr", headers=AP).json()["manuallyApprovesFollowers"] is True
    assert web.get("/users/fed_priv", headers=AP).status_code == 404
    assert web.get("/@fed_open", headers=AP).json()["id"] == doc["id"]  # profile links resolve
    assert web.get("/@fed_priv", headers=AP).status_code == 404

    jrd = web.get(f"/.well-known/webfinger?resource=acct:fed_open@{domain}").json()
    assert {"rel": "self", "type": "application/activity+json", "href": doc["id"]} in jrd["links"]
    assert web.get(f"/.well-known/webfinger?resource=acct:fed_priv@{domain}").status_code == 404
    assert web.get(f"/.well-known/webfinger?resource=acct:nobody@{domain}").status_code == 404

    href = web.get("/.well-known/nodeinfo").json()["links"][0]["href"]
    assert href == f"{base}/nodeinfo/2.1"
    info = web.get("/nodeinfo/2.1").json()
    assert info["software"]["name"] == "fedisport" and info["openRegistrations"] is False
    assert web.get("/users/fed_open/followers").json()["totalItems"] == 0
    assert "orderedItems" not in web.get("/users/fed_open/followers").json()  # totals only


def test_the_inbox_checks_signatures_and_handles_follows_from_other_servers(web, monkeypatch):
    import re

    import anyio

    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.crypto import generate_actor_keypair, generate_secret, load_private_key
    from fedisport.federation import fetch

    ids = anyio.run(_seed_fed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    sent = []

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity, sender_id))

    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    base = get_settings().public_url
    follow = {"id": "https://far.example/f/1", "type": "Follow", "actor": far.uri,
              "object": f"{base}/users/fed_open"}  # fmt: skip

    # no signature, a stranger's key, a body other than the one signed, someone else's name
    assert web.post("/inbox", json=follow).status_code == 401
    kek = generate_secret()
    stranger = load_private_key(kek, generate_actor_keypair(kek).encrypted_private)
    assert far.post(web, "/inbox", follow, key=stranger).status_code == 401
    assert far.post(web, "/inbox", follow, body=b'{"type":"Follow","actor":"x"}').status_code == 401
    other = {**follow, "actor": "https://far.example/users/someone-else"}
    assert far.post(web, "/inbox", other).status_code == 400
    assert sent == []

    # a follow of an open profile: accepted, and their server is told
    assert far.post(web, "/users/fed_open/inbox", follow).status_code == 202
    inbox, accept, sender = sent.pop()
    assert inbox == "https://far.example/inbox" and sender == ids["fed_open"]
    assert accept["type"] == "Accept" and accept["object"]["id"] == follow["id"]
    assert web.get("/users/fed_open/followers").json()["totalItems"] == 1
    login_as(web, ids["fed_open"])
    notes = web.get("/notifications").text
    assert "Rita Far" in notes and "started following you" in notes and "@rita@far.example" in notes
    assert "@rita@far.example" in web.get("/follows?tab=followers").text

    # an approval profile: a request, answered when its owner accepts
    req = {**follow, "id": "https://far.example/f/2", "object": f"{base}/users/fed_appr"}
    assert far.post(web, "/inbox", req).status_code == 202
    assert sent == []
    login_as(web, ids["fed_appr"])
    page = web.get("/follows?tab=requests").text
    assert "Rita Far" in page
    actor_id = re.search(r'action="/follows/(\d+)/accept"', page).group(1)
    token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    assert web.post(f"/follows/{actor_id}/accept", data={"csrf": token},
                    follow_redirects=False).status_code == 303  # fmt: skip
    assert sent.pop()[1]["type"] == "Accept"

    # a private profile says no; an unfollow removes the follow
    priv = {**follow, "id": "https://far.example/f/3", "object": f"{base}/users/fed_priv"}
    assert far.post(web, "/inbox", priv).status_code == 202
    assert sent.pop()[1]["type"] == "Reject"
    undo = {"id": "https://far.example/u/1", "type": "Undo", "actor": far.uri, "object": follow}
    assert far.post(web, "/inbox", undo).status_code == 202
    assert web.get("/users/fed_open/followers").json()["totalItems"] == 0

    # an account deleted on a server we never heard from: nothing to check, nothing to do
    gone = "https://gone.example/users/x"
    r = web.post("/inbox", json={"type": "Delete", "actor": gone, "object": gone})
    assert r.status_code == 202


def test_following_someone_on_another_fedisport_server(web, monkeypatch):
    import anyio

    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.federation import fetch

    ids = anyio.run(_seed_fed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    sent = []

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity, sender_id))

    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    base = get_settings().public_url
    login_as(web, ids["fed_appr"])

    page = web.get("/search?q=@rita@far.example").text
    assert "Rita Far" in page and "On a Fedisport server" in page and ">Follow<" in page
    action = page.split('class="remote-follow"', 1)[0].rsplit('action="', 1)[1].split('"', 1)[0]
    token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    assert web.post(action, data={"csrf": token}, follow_redirects=False).status_code == 303
    inbox, activity, sender = sent.pop()
    assert inbox == "https://far.example/inbox" and sender == ids["fed_appr"]
    assert activity["type"] == "Follow" and activity["object"] == far.uri
    assert activity["actor"] == f"{base}/users/fed_appr"
    assert "Requested" in web.get("/search?q=@rita@far.example").text

    # their server accepts: we're following, and told so
    accept = {"id": "https://far.example/a/1", "type": "Accept", "actor": far.uri,
              "object": {"id": activity["id"], "type": "Follow", "actor": activity["actor"],
                         "object": far.uri}}  # fmt: skip
    assert far.post(web, "/users/fed_appr/inbox", accept).status_code == 202
    assert "accepted your follow request" in web.get("/notifications").text
    assert "Following" in web.get("/search?q=@rita@far.example").text
    assert "@rita@far.example" in web.get("/follows?tab=following").text

    # unfollow sends Undo of that same Follow
    page = web.get("/search?q=@rita@far.example").text
    token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    web.post(action.replace("/follow", "/unfollow"), data={"csrf": token})
    undo = sent.pop()[1]
    assert undo["type"] == "Undo" and undo["object"]["id"] == activity["id"]

    # a Mastodon account: shown, but no follow button (and the route refuses)
    page = web.get("/search?q=@max@masto.example").text
    assert "Max" in page and "runs Mastodon" in page and "remote-follow" not in page
    from sqlalchemy import select as _select

    async def max_id():
        from fedisport import db as dbmod
        from fedisport.db.models import Actor

        async with dbmod.get_sessionmaker()() as s:
            return await s.scalar(_select(Actor.id).where(Actor.username == "max"))

    r = web.post(f"/actors/{anyio.run(max_id)}/follow", data={"csrf": token})
    assert r.status_code == 400


def test_deliveries_are_signed_as_the_sender(web, monkeypatch):
    import anyio

    from fedisport import db as dbmod
    from fedisport.config import get_settings
    from fedisport.federation import fetch, lookup, outbox, signing

    ids = anyio.run(_seed_fed)
    seen = {}

    async def fake_post(inbox, activity, signer):
        import json

        body = json.dumps(activity).encode()
        headers = {k.lower(): v for k, v in signer("POST", inbox, "far.example", body).items()}
        seen.update(headers=headers, body=body, inbox=inbox)

    monkeypatch.setattr(fetch, "post_activity", fake_post)

    async def run():
        async with dbmod.get_sessionmaker()() as s:
            await outbox.deliver_now(
                s, "https://far.example/inbox", {"type": "Follow"}, ids["fed_open"]
            )

    anyio.run(run)
    pem = web.get("/users/fed_open", headers={"Accept": "application/activity+json"}).json()
    assert (
        f'keyId="{get_settings().public_url}/users/fed_open#main-key"'
        in seen["headers"]["signature"]
    )
    signing.check("POST", "/inbox", seen["headers"], seen["body"],
                  pem["publicKey"]["publicKeyPem"], "far.example")  # fmt: skip
    assert lookup  # imported for parity with the other tests


async def _activities_for(user_id: int):
    """One activity of each kind for fed_open: shared or not, recent or old, imported."""
    from datetime import UTC, datetime, timedelta

    from geoalchemy2.elements import WKTElement
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Activity

    engine = create_async_engine(get_settings().database_url)
    now = datetime.now(UTC)
    line = "LINESTRING M (10.70 59.92 0, 10.71 59.925 300, 10.72 59.93 600)"
    out = {}
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        for key, vis, age, extra in (
            ("pub", "public", 1, {}),
            ("fol", "followers", 1, {}),
            ("priv", "private", 1, {}),
            ("old", "public", 30, {}),
            ("imp", "public", 1, {"imported_from": "strava"}),
        ):
            a = Activity(
                user_id=user_id, source="manual", sport="run", title=f"Fedrun {key}",
                start_time=now - timedelta(days=age), elapsed_s=3000, moving_s=2900,
                distance_m=10000, elevation_gain_m=50, visibility=vis, extra=extra,
                route=WKTElement(line, srid=4326), route_public=WKTElement(line, srid=4326),
            )  # fmt: skip
            s.add(a)
            await s.flush()
            out[key] = a.id
        await s.commit()
    await engine.dispose()
    return out


def test_activities_go_to_the_servers_of_followers(web, monkeypatch):
    import anyio

    from fedisport import db as dbmod
    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.db.models import Activity
    from fedisport.federation import fetch, notes

    ids = anyio.run(_seed_fed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    sent = []

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity))

    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    base = get_settings().public_url
    follow = {"id": "https://far.example/f/act", "type": "Follow", "actor": far.uri,
              "object": f"{base}/users/fed_open"}  # fmt: skip
    assert far.post(web, "/inbox", follow).status_code == 202  # rita follows fed_open
    sent.clear()
    acts = anyio.run(_activities_for, ids["fed_open"])

    async def sync(key, change=None):
        async with dbmod.get_sessionmaker()() as s:
            if change:
                a = await s.get(Activity, acts[key])
                for k, v in change.items():
                    setattr(a, k, v)
            r = await notes.sync(s, acts[key])
            await s.commit()
            return r

    from fedisport.domain import maps

    tiles = {"ready": False}

    async def covered(db, bbox):
        return tiles["ready"]

    monkeypatch.setattr(maps, "covered", covered)
    monkeypatch.setattr(get_settings(), "maps", "regions")
    assert anyio.run(sync, "pub") is None and not sent  # its basemap is still coming
    tiles["ready"] = True
    assert anyio.run(sync, "pub") == "Create"
    inbox, create = sent.pop()
    note = create["object"]
    assert inbox == "https://far.example/inbox" and create["type"] == "Create"
    assert "https://www.w3.org/ns/activitystreams#Public" in note["to"]
    alt = next(x["name"] for x in note["attachment"] if x["mediaType"] == "image/png")
    assert alt.startswith("Route map of Fedrun pub, a run on ") and "Distance 10" in alt
    assert note["workout"]["name"] == "Fedrun pub" and note["workout"]["distance"] == 10000
    assert "/map/" in note["attachment"][0]["url"] and "heart" not in str(note).lower()
    assert anyio.run(sync, "fol") == "Create"
    assert sent.pop()[1]["object"]["to"] == [f"{base}/users/fed_open/followers"]
    for key in ("priv", "old", "imp"):  # private, too old to announce, imported
        assert anyio.run(sync, key) is None
    assert sent == []
    assert anyio.run(sync, "pub", {"title": "Fedrun renamed"}) == "Update"
    assert sent.pop()[1]["object"]["workout"]["name"] == "Fedrun renamed"
    assert anyio.run(sync, "fol", {"visibility": "private"}) == "Delete"
    assert sent.pop()[1]["object"]["id"] == f"{base}/activities/{acts['fol']}"
    anyio.run(sync, "fol", {"visibility": "followers", "federated_visibility": None})
    sent.clear()

    # a newly accepted follower's server gets the last two weeks, followers-only included
    async def welcome():
        from sqlalchemy import select as _select

        from fedisport.db.models import Actor

        async with dbmod.get_sessionmaker()() as s:
            rita = await s.scalar(_select(Actor).where(Actor.uri == far.uri))
            return await notes.welcome(s, ids["fed_open"], rita.id)

    assert anyio.run(welcome) >= 2
    welcomed = {a["object"]["workout"]["name"] for _, a in sent}
    assert {
        "Fedrun renamed",
        "Fedrun fol",
        "Fedrun imp",
    } <= welcomed and "Fedrun priv" not in welcomed
    assert "Fedrun old" not in welcomed  # 30 days ago: outside the window
    sent.clear()

    # fetching: the Note follows the page's rules; detail needs a signature, from a follower
    AP = {"Accept": "application/activity+json"}
    assert web.get(f"/activities/{acts['pub']}", headers=AP).json()["type"] == "Note"
    # the crowd gets one copy; a change drops it
    from fedisport import jobs as _jobs

    built = []
    real_note_for = notes.note_for

    async def counting(db, a, owner):
        built.append(a.id)
        return await real_note_for(db, a, owner)

    notes.forget_note(acts["pub"])
    monkeypatch.setattr(notes, "note_for", counting)
    for _ in range(5):
        assert web.get(f"/activities/{acts['pub']}", headers=AP).status_code == 200
    assert built == [acts["pub"]]
    anyio.run(_jobs.enqueue_sync, acts["pub"])
    assert notes.cached_note(acts["pub"]) is None
    monkeypatch.setattr(notes, "note_for", real_note_for)
    assert web.get(f"/activities/{acts['fol']}", headers=AP).status_code == 404  # not kept
    assert notes.cached_note(acts["fol"]) is None
    # a boost brings strangers: a public Note checks no unknown key, so fetches nothing
    from fedisport.federation import fetch as _fetch

    real_get_json, went_out = _fetch.get_json, []

    async def watching(url, *a, **kw):
        went_out.append(url)
        return await real_get_json(url, *a, **kw)

    monkeypatch.setattr(_fetch, "get_json", watching)
    r = far.get(web, f"/activities/{acts['pub']}", key_id="https://stranger.example/actor#k")
    assert r.status_code == 200 and r.json()["type"] == "Note"
    assert not any("stranger.example" in u for u in went_out)
    monkeypatch.setattr(_fetch, "get_json", real_get_json)
    assert web.get(f"/activities/{acts['fol']}", headers=AP).status_code == 404
    assert far.get(web, f"/activities/{acts['fol']}").json()["id"].endswith(str(acts["fol"]))
    assert web.get(f"/activities/{acts['fol']}/detail", headers=AP).status_code == 401
    detail = far.get(web, f"/activities/{acts['fol']}/detail").json()
    assert detail["route"]["coordinates"][0] == [10.7, 59.92, 0]  # with seconds from the start
    stranger = far.masto["publicKey"]["id"]
    kek, _, other = _FarServer._keys
    from fedisport.crypto import load_private_key

    max_key = load_private_key(kek, other.encrypted_private)
    assert far.get(web, f"/activities/{acts['fol']}/detail", key=max_key,
                   key_id=stranger).status_code == 404  # fmt: skip
    assert (
        far.get(
            web,
            f"/activities/{acts['priv']}",
        ).status_code
        == 404
    )
    assert web.get(f"/activities/{acts['pub']}/map/{'0' * 32}.png").status_code == 404
    assert web.get(f"/activities/{acts['priv']}/map/{'0' * 32}.png").status_code == 404

    # photos travel with the Note, each behind its own link
    async def add_photo():
        from fedisport import storage
        from fedisport.db.models import ActivityPhoto

        async with dbmod.get_sessionmaker()() as s:
            key = "test/fedphoto.webp"
            storage.put(key, b"RIFF0000WEBPfake")
            p = ActivityPhoto(activity_id=acts["pub"], user_id=ids["fed_open"], sha256="f" * 64,
                              display_key=key, thumb_key=key, width=800, height=600,
                              alt="At the finish")  # fmt: skip
            s.add(p)
            await s.commit()
            return p.id

    pid = anyio.run(add_photo)
    notes.forget_note(acts["pub"])  # added behind the web's back: as the upload route does
    n = web.get(f"/activities/{acts['pub']}", headers=AP).json()
    photo = [x for x in n["attachment"] if x["mediaType"] == "image/webp"][0]
    assert photo["name"] == "At the finish" and f"/photos/{pid}/" in photo["url"]
    assert web.get(photo["url"].replace(base, "")).content == b"RIFF0000WEBPfake"
    assert web.get(f"/activities/{acts['pub']}/photos/{pid}/{'0' * 32}.webp").status_code == 404
    assert web.get(f"/activities/{acts['fol']}/photos/{pid}/{'0' * 32}.webp").status_code == 404

    # the outbox: public activities only
    first = web.get("/users/fed_open/outbox", headers=AP).json()["first"]
    items = web.get(first.replace(base, ""), headers=AP).json()["orderedItems"]
    titles = [i["object"]["workout"]["name"] for i in items]
    assert "Fedrun renamed" in titles and "Fedrun fol" not in titles and "Fedrun priv" not in titles


def test_workouts_from_people_elsewhere_show_to_who_may_see_them(web, monkeypatch):
    import anyio

    from fedisport import jobs
    from fedisport.federation import fetch

    ids = anyio.run(_seed_fed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    sent, backfills = [], []

    async def capture(inbox, activity, sender_id):
        sent.append(activity)

    async def bf(actor_id, user_id):
        backfills.append(user_id)

    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    monkeypatch.setattr(jobs, "enqueue_backfill", bf)

    # fed_appr follows rita (search, Follow, their Accept)
    login_as(web, ids["fed_appr"])
    page = web.get("/search?q=@rita@far.example").text
    assert 'href="/@rita@far.example"' in page  # opens here, not on far.example
    token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    action = page.split('class="remote-follow"', 1)[0].rsplit('action="', 1)[1].split('"', 1)[0]
    state = page.split('class="remote-follow"', 1)[0]
    if "Following" in state or "Requested" in state:  # left over from an earlier test
        web.post(action, data={"csrf": token})
        page = web.get("/search?q=@rita@far.example").text
        token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
        action = page.split('class="remote-follow"', 1)[0].rsplit('action="', 1)[1].split('"', 1)[0]
    web.post(action, data={"csrf": token})
    follow = [a for a in sent if a["type"] == "Follow"][-1]
    accept = {"id": "https://far.example/a/9", "type": "Accept", "actor": far.uri,
              "object": {"id": follow["id"], "type": "Follow"}}  # fmt: skip
    assert far.post(web, "/inbox", accept).status_code == 202
    assert backfills == [ids["fed_appr"]]  # catching up on their workouts was queued

    # a followers-only workout: stored with its route, for fed_appr only
    n = far.note(901, "Rita's tempo run")
    assert far.post(web, "/inbox", {"id": "https://far.example/c/901", "type": "Create",
                                    "actor": far.uri, "object": n}).status_code == 202  # fmt: skip
    assert far.detail_seen_signed[-1] is True  # the detail was fetched with a signature
    feed = web.get("/following").text
    assert "Rita&#39;s tempo run" in feed and "far.example" in feed
    assert 'src="/actors/' in feed  # her picture, through us
    everyone = web.get("/everyone").text
    assert "Rita&#39;s tempo run" in everyone and " activities · " not in everyone
    import re

    rid = re.search(r'href="/remote/(\d+)"(?:(?!href=).)*?Rita&#39;s tempo run', feed, re.S)[1]
    page = web.get(f"/remote/{rid}").text
    assert "Rita&#39;s tempo run" in page and '<svg class="remote-route' in page
    assert "pace-" in page and '<h2 class="card-title">Splits</h2>' in page  # from the detail
    login_as(web, ids["fed_open"])  # doesn't follow rita
    assert web.get(f"/remote/{rid}").status_code == 404
    assert "Rita&#39;s tempo run" not in web.get("/following").text

    # edits and deletions from their server
    login_as(web, ids["fed_appr"])
    n2 = {**n, "workout": {**n["workout"], "name": "Rita's easy run"}}
    far.post(
        web,
        "/inbox",
        {"id": "https://far.example/u/901", "type": "Update", "actor": far.uri, "object": n2},
    )
    assert "Rita&#39;s easy run" in web.get(f"/remote/{rid}").text
    far.post(web, "/inbox", {"id": "https://far.example/d/901", "type": "Delete", "actor": far.uri,
                             "object": {"id": n["id"], "type": "Tombstone"}})  # fmt: skip
    assert web.get(f"/remote/{rid}").status_code == 404

    # nobody here follows max: his server's posts aren't kept
    max_note = {**far.note(5, "Max run"), "id": "https://masto.example/users/max/s/5",
                "attributedTo": far.masto["id"]}  # fmt: skip
    kek, _, other = _FarServer._keys
    from fedisport.crypto import load_private_key

    r = far.post(web, "/inbox", {"id": "https://masto.example/c/5", "type": "Create",
                                 "actor": far.masto["id"], "object": max_note},
                 key=load_private_key(kek, other.encrypted_private),
                 key_id=far.masto["publicKey"]["id"])  # fmt: skip
    assert r.status_code == 202

    # their profile here: public workouts from the outbox, for anyone signed in
    far.outbox_items = [{"type": "Create", "actor": far.uri,
                         "object": far.note(902, "Rita's public long run", "public")}]  # fmt: skip
    login_as(web, ids["fed_open"])

    async def stale():
        from sqlalchemy import update

        from fedisport import db as dbmod
        from fedisport.db.models import Actor

        async with dbmod.get_sessionmaker()() as s:
            await s.execute(
                update(Actor).where(Actor.uri == far.uri).values(outbox_fetched_at=None)
            )
            await s.commit()

    anyio.run(stale)
    prof = web.get("/@rita@far.example").text
    assert "Rita Far" in prof and "@rita@far.example" in prof
    assert "Rita&#39;s public long run" in prof and ">Follow<" in prof
    assert "Max run" not in web.get("/search?q=max").text


def test_likes_and_comments_from_people_elsewhere(web, monkeypatch):
    import anyio

    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.crypto import load_private_key
    from fedisport.federation import fetch

    ids = anyio.run(_seed_fed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)

    async def nothing(*a, **kw):
        return None

    monkeypatch.setattr(jobs, "enqueue_delivery", nothing)
    monkeypatch.setattr(jobs, "enqueue_welcome", nothing)
    base = get_settings().public_url
    follow = {"id": "https://far.example/f/lc", "type": "Follow", "actor": far.uri,
              "object": f"{base}/users/fed_open"}  # fmt: skip
    far.post(web, "/inbox", follow)  # rita follows fed_open (open: accepted)
    acts = anyio.run(_activities_for, ids["fed_open"])
    note = f"{base}/activities/{acts['fol']}"

    like = {"id": "https://far.example/l/1", "type": "Like", "actor": far.uri, "object": note}
    assert far.post(web, "/inbox", like).status_code == 202
    login_as(web, ids["fed_open"])
    page = web.get(f"/activities/{acts['fol']}").text
    assert "Rita Far liked this" in page
    assert "liked <em>Fedrun fol</em>" in web.get("/notifications").text

    reply = {"id": "https://far.example/n/1", "type": "Note", "attributedTo": far.uri,
             "inReplyTo": note, "to": [f"{base}/users/fed_open"],
             "content": '<p><span class="h-card"><a href="x">@fed_open</a></span>'
                        " Great run!</p>"}  # fmt: skip
    create = {"id": "https://far.example/c/n1", "type": "Create", "actor": far.uri, "object": reply}
    assert far.post(web, "/inbox", create).status_code == 202
    page = web.get(f"/activities/{acts['fol']}").text
    assert "Great run!" in page and "@fed_open Great" not in page and "@rita@far.example" in page
    assert "commented on <em>Fedrun fol</em>" in web.get("/notifications").text

    edited = {**reply, "content": "<p>Great run, well paced!</p>"}
    far.post(web, "/inbox", {"id": "https://far.example/u/n1", "type": "Update", "actor": far.uri,
                             "object": edited})  # fmt: skip
    assert "well paced" in web.get(f"/activities/{acts['fol']}").text
    far.post(web, "/inbox", {"id": "https://far.example/d/n1", "type": "Delete", "actor": far.uri,
                             "object": {"id": reply["id"], "type": "Tombstone"}})  # fmt: skip
    assert "well paced" not in web.get(f"/activities/{acts['fol']}").text
    far.post(web, "/inbox", {"id": "https://far.example/u/l1", "type": "Undo", "actor": far.uri,
                             "object": like})  # fmt: skip
    assert "Rita Far liked this" not in web.get(f"/activities/{acts['fol']}").text

    # max doesn't follow: no likes or comments on a followers-only activity
    kek, _, other = _FarServer._keys
    mkey, mid = load_private_key(kek, other.encrypted_private), far.masto["publicKey"]["id"]
    mlike = {
        "id": "https://masto.example/l/1",
        "type": "Like",
        "actor": far.masto["id"],
        "object": note,
    }
    far.post(web, "/inbox", mlike, key=mkey, key_id=mid)
    assert "Max liked this" not in web.get(f"/activities/{acts['fol']}").text


def test_a_reply_not_for_everyone_is_seen_only_by_whom_it_addresses(web, monkeypatch):
    import anyio

    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.federation import fetch

    ids = anyio.run(_seed_fed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)

    async def nothing(*a, **kw):
        return None

    monkeypatch.setattr(jobs, "enqueue_delivery", nothing)
    monkeypatch.setattr(jobs, "enqueue_welcome", nothing)
    base = get_settings().public_url
    public = "https://www.w3.org/ns/activitystreams#Public"
    far.post(web, "/inbox", {"id": "https://far.example/f/aud", "type": "Follow",
                             "actor": far.uri, "object": f"{base}/users/fed_open"})  # fmt: skip
    acts = anyio.run(_activities_for, ids["fed_open"])
    note = f"{base}/activities/{acts['pub']}"
    login_as(web, ids["fed_open"])
    before = web.get("/notifications").text.count("commented on")
    for n, to, cc, text in (
        ("aud1", [public], [], "Everyone may read this"),
        ("aud2", [far.uri + "/followers"], [], "Only my followers"),
        ("aud3", [far.uri + "/followers"], [f"{base}/users/fed_open"], "Just you and mine"),
    ):
        reply = {"id": f"https://far.example/n/{n}", "type": "Note", "attributedTo": far.uri,
                 "inReplyTo": note, "to": to, "cc": cc, "content": f"<p>{text}</p>"}  # fmt: skip
        create = {"id": f"https://far.example/c/{n}", "type": "Create", "actor": far.uri,
                  "to": to, "cc": cc, "object": reply}  # fmt: skip
        assert far.post(web, "/inbox", create).status_code == 202

    # the owner oversees the thread: all three are there, and they were told of each
    login_as(web, ids["fed_open"])
    page = web.get(f"/activities/{acts['pub']}").text
    assert "Everyone may read this" in page and "Just you and mine" in page
    assert "Only my followers" in page
    assert web.get("/notifications").text.count("commented on") == before + 3

    # someone else here, addressed by none of them and following nobody: the public one
    async def stranger():
        from sqlalchemy import select as _select
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from fedisport.db.models import User as _User

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            u = await s.scalar(_select(_User).where(_User.username == "fed_aud"))
            u = u or await make_user(s, "fed_aud")
            await s.commit()
        await engine.dispose()
        return u.id

    login_as(web, anyio.run(stranger))
    page = web.get(f"/activities/{acts['pub']}").text
    assert "Everyone may read this" in page and "Only my" not in page and "Just you" not in page

    # a stranger sees only the public one, and so do other servers
    web.cookies.clear()
    page = web.get(f"/activities/{acts['pub']}").text
    assert "Everyone may read this" in page and "Just you" not in page
    AP = {"Accept": "application/activity+json"}
    col = web.get(f"{note}/replies", headers=AP).json()
    assert [i["id"] for i in col["orderedItems"]] == ["https://far.example/n/aud1"]


def _token(web):
    return web.get("/follows").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]


def test_comments_here_reach_the_servers_in_the_conversation(web, monkeypatch):
    import anyio
    from sqlalchemy import select as _select

    from fedisport import db as dbmod
    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.db.models import Comment
    from fedisport.federation import conversation, fetch

    ids = anyio.run(_seed_fed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    sent, queued = [], {"comment": [], "uncomment": []}

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity, sender_id))

    async def nothing(*a, **kw):
        return None

    async def q_comment(cid):
        queued["comment"].append(cid)

    async def q_uncomment(cid):
        queued["uncomment"].append(cid)

    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    monkeypatch.setattr(jobs, "enqueue_welcome", nothing)
    monkeypatch.setattr(jobs, "enqueue_comment", q_comment)
    monkeypatch.setattr(jobs, "enqueue_uncomment", q_uncomment)
    base = get_settings().public_url
    public = "https://www.w3.org/ns/activitystreams#Public"
    acts = anyio.run(_activities_for, ids["fed_open"])
    note = f"{base}/activities/{acts['pub']}"
    follow = {"id": "https://far.example/f/conv", "type": "Follow", "actor": far.uri,
              "object": f"{base}/users/fed_open"}  # fmt: skip
    far.post(web, "/inbox", follow)  # rita follows fed_open (open: accepted)
    reply = {"id": "https://far.example/n/conv1", "type": "Note", "attributedTo": far.uri,
             "inReplyTo": note, "to": [public], "content": "<p>Lovely route</p>"}  # fmt: skip
    create = {"id": "https://far.example/c/conv1", "type": "Create", "actor": far.uri,
              "object": reply}  # fmt: skip
    assert far.post(web, "/inbox", create).status_code == 202

    async def comments():
        async with dbmod.get_sessionmaker()() as s:
            rows = await s.scalars(_select(Comment).where(Comment.activity_id == acts["pub"]))
            return {c.ap_id or c.id: (c.id, c.in_reply_to_id) for c in rows}

    rita_c = anyio.run(comments)[reply["id"]][0]

    # fed_open answers rita: it goes to far.example, mentioning her
    login_as(web, ids["fed_open"])
    data = {"csrf": _token(web), "body": "Thanks!\n\nSee you out there", "reply_to": rita_c}
    r = web.post(f"/activities/{acts['pub']}/comments", data=data, follow_redirects=False)
    assert r.status_code == 303
    mine = queued["comment"].pop()
    r = web.get(f"/activities/{acts['pub']}/comments", follow_redirects=False)
    assert r.headers["location"] == f"/activities/{acts['pub']}#comments"

    async def run(fn, cid):
        async with dbmod.get_sessionmaker()() as s:
            return await fn(s, cid)

    assert anyio.run(run, conversation.send_comment, mine) == 1
    inbox, activity, sender = sent.pop()
    assert inbox == "https://far.example/inbox" and sender == ids["fed_open"]
    n = activity["object"]
    assert activity["type"] == "Create" and n["id"] == f"{base}/comments/{mine}"
    assert n["inReplyTo"] == reply["id"] and n["attributedTo"] == f"{base}/users/fed_open"
    assert public in n["to"] and far.uri in n["cc"]
    assert n["tag"][0]["href"] == far.uri and "@<span>rita</span>" in n["content"]
    assert "<p>See you out there</p>" in n["content"]

    # the comment and the thread, for other servers
    AP = {"Accept": "application/activity+json"}
    assert web.get(f"/comments/{mine}", headers=AP).json()["id"] == n["id"]
    r = web.get(f"/comments/{mine}", follow_redirects=False)
    assert r.headers["location"] == f"/activities/{acts['pub']}#comment-{mine}"
    col = web.get(f"/activities/{acts['pub']}/replies", headers=AP).json()
    by = {i["id"]: i for i in col["orderedItems"]}
    assert by[reply["id"]]["attributedTo"]["name"] == "Rita Far"
    assert by[n["id"]]["inReplyTo"] == reply["id"] and col["commentPolicy"] == "followers"
    assert web.get(f"/activities/{acts['pub']}/likes", headers=AP).json()["totalItems"] == 0
    shown = web.get(f"/activities/{acts['pub']}", headers=AP).json()
    assert shown["replies"] == f"{note}/replies" and shown["workout"]["commentPolicy"]

    # rita answers our comment: a reply under it here
    answer = {**reply, "id": "https://far.example/n/conv2", "inReplyTo": n["id"],
              "content": "<p>Deal!</p>"}  # fmt: skip
    far.post(web, "/inbox", {**create, "id": "https://far.example/c/conv2", "object": answer})
    assert anyio.run(comments)[answer["id"]][1] == mine

    # removing ours sends Delete to the same server
    web.post(f"/comments/{mine}/delete", data={"csrf": _token(web)})
    assert queued["uncomment"].pop() == mine
    assert anyio.run(run, conversation.send_uncomment, mine) == 1
    _, gone, _ = sent.pop()
    assert gone["type"] == "Delete" and gone["object"]["id"] == n["id"]
    assert web.get(f"/comments/{mine}", headers=AP).status_code == 410


def test_likes_and_comments_on_a_workout_elsewhere(web, monkeypatch):
    import anyio

    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.crypto import load_private_key
    from fedisport.federation import fetch

    ids = anyio.run(_seed_fed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    posted = []

    async def fake_post(inbox, activity, signer):
        posted.append((inbox, activity))

    monkeypatch.setattr(fetch, "post_activity", fake_post)
    me_uri = f"{get_settings().public_url}/users/fed_open"
    n = far.note(41, "Hill reps", visibility="public")
    n.update(replies=n["id"] + "/replies", likes=n["id"] + "/likes")
    n["workout"]["commentPolicy"] = "everyone"
    far.extra[n["id"]] = n
    far.extra[n["replies"]] = {"type": "OrderedCollection", "commentPolicy": "everyone",
                               "orderedItems": []}  # fmt: skip
    far.extra[n["likes"]] = {"type": "OrderedCollection", "totalItems": 0, "orderedItems": []}

    # found by search, it opens here
    login_as(web, ids["fed_open"])
    r = web.get(f"/search?q={n['id']}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/remote/")
    path = r.headers["location"]
    page = web.get(path).text
    assert "Hill reps" in page and f'hx-get="{path}/social"' in page
    social = web.get(path + "/social").text
    assert "No comments yet." in social and "<span>Like</span>" in social
    token = _token(web)

    web.post(path + "/like", data={"csrf": token}, follow_redirects=False)
    inbox, like = posted.pop()
    assert inbox == "https://far.example/inbox" and like["type"] == "Like"
    assert like["object"] == n["id"] and like["actor"] == me_uri
    far.extra[n["likes"]] = {"totalItems": 2, "orderedItems": [
        {"id": far.uri, "name": "Rita Far", "preferredUsername": "rita"},
        {"id": me_uri, "name": "Me", "preferredUsername": "fed_open"}]}  # fmt: skip
    social = web.get(path + "/social").text
    assert "You and Rita Far liked this" in social and "<span>Liked</span>" in social

    web.post(path + "/comments", data={"csrf": token, "body": "Brutal hills!"})
    _, create = posted.pop()
    c = create["object"]
    assert create["type"] == "Create" and c["inReplyTo"] == n["id"]
    assert c["attributedTo"] == me_uri and "Brutal hills!" in c["content"]
    rita_c = "https://far.example/comments/9"
    far.extra[n["replies"]] = {"commentPolicy": "everyone", "orderedItems": [
        {"id": rita_c, "type": "Note", "inReplyTo": n["id"], "published": "2030-01-02T09:00:00Z",
         "attributedTo": {"id": far.uri, "name": "Rita Far", "preferredUsername": "rita"},
         "content": "<p>Thanks for coming</p>"},
        {**c, "inReplyTo": rita_c, "likes": {"totalItems": 3},
         "attributedTo": {"id": me_uri, "name": "Me",
                                                   "preferredUsername": "fed_open"}}]}  # fmt: skip
    social = web.get(path + "/social").text
    assert "Thanks for coming" in social and "Brutal hills!" in social
    assert "@rita@far.example" in social and social.count("/comments/delete") == 1  # only ours
    assert "♥ 3" in social and social.count("/comments/like") == 1  # rita's, not ours
    web.post(path + "/comments/like", data={"csrf": token, "note": rita_c, "author": far.uri})
    inbox, cl = posted.pop()
    assert inbox == "https://far.example/inbox" and cl["type"] == "Like" and cl["object"] == rita_c
    far.extra[n["replies"]]["orderedItems"][0]["likes"] = {"totalItems": 1, "items": [me_uri]}
    social = web.get(path + "/social").text
    assert 'class="linkish comment-like on"' in social and 'name="on" value="true"' in social
    web.post(path + "/comments/like", data={"csrf": token, "note": rita_c, "author": far.uri,
                                            "on": "true"})  # fmt: skip
    undo_cl = posted.pop()[1]
    assert undo_cl["type"] == "Undo" and undo_cl["object"]["object"] == rita_c

    web.post(path + "/comments", data={"csrf": token, "body": "Again soon", "reply_to": rita_c})
    assert posted.pop()[1]["object"]["inReplyTo"] == rita_c
    web.get("/search?q=@max@masto.example")  # someone this server knows, on Mastodon
    max_c = "https://masto.example/users/max/statuses/1"
    web.post(path + "/comments", data={"csrf": token, "body": "Hi Max", "reply_to": max_c,
                                       "reply_to_author": far.masto["id"]})  # fmt: skip
    (to_max, a2), (to_far, a1) = posted.pop(), posted.pop()
    assert to_far == "https://far.example/inbox" and to_max == far.masto["inbox"] and a1 == a2
    assert a1["object"]["tag"][0]["href"] == far.masto["id"] and "@<span>max</span>" in a1[
        "object"]["content"]  # fmt: skip
    web.post(path + "/comments", data={"csrf": token, "body": "x", "reply_to": max_c,
                                       "reply_to_author": "https://evil.example/u"})  # fmt: skip
    assert posted.pop()[0] == "https://far.example/inbox" and not posted  # unknown: origin only
    # it's ours: served at its id, and a like of it from elsewhere reaches us
    AP = {"Accept": "application/activity+json"}
    note_path = c["id"].split("://", 1)[1].split("/", 1)[1]
    assert web.get("/" + note_path, headers=AP).json()["content"] == c["content"]
    assert "_body" not in c
    queued = []

    async def queue(inbox, activity, sender_id):
        queued.append((inbox, activity))

    monkeypatch.setattr(jobs, "enqueue_delivery", queue)
    mlike = {"id": "https://masto.example/l/rc", "type": "Like", "actor": far.masto["id"],
             "object": c["id"]}  # fmt: skip
    kek, _, other = _FarServer._keys
    mkey, mid = load_private_key(kek, other.encrypted_private), far.masto["publicKey"]["id"]
    assert far.post(web, "/inbox", mlike, key=mkey, key_id=mid).status_code == 202
    assert queued == [("https://far.example/inbox", mlike)]  # forwarded to the thread's
    mreply = {"id": "https://masto.example/n/rc", "type": "Note", "attributedTo": far.masto["id"],
              "inReplyTo": c["id"], "content": "<p>Thanks</p>"}  # fmt: skip
    mcreate = {"id": "https://masto.example/c/rc", "type": "Create", "actor": far.masto["id"],
               "object": mreply}  # fmt: skip
    far.post(web, "/inbox", mcreate, key=mkey, key_id=mid)
    assert queued[-1] == ("https://far.example/inbox", mcreate)  # the reply too
    notes_page = web.get("/notifications").text
    assert "liked your comment on <em>Hill reps</em>" in notes_page and path in notes_page
    web.post(path + "/comments/delete", data={"csrf": token, "note": c["id"]})
    _, d = posted.pop()
    assert d["type"] == "Delete" and d["object"]["id"] == c["id"]
    assert web.get("/" + note_path, headers=AP).status_code == 410
    r = web.post(path + "/comments/delete", data={"csrf": token, "note": rita_c})
    assert r.status_code == 403 and not posted

    web.post(path + "/like", data={"csrf": token})
    undo = posted.pop()[1]
    assert undo["type"] == "Undo" and undo["object"]["id"] == like["id"]

    far.extra[n["replies"]] = {"commentPolicy": "nobody", "orderedItems": []}
    assert "Comments are off" in web.get(path + "/social").text


def test_comments_can_be_liked_here_and_from_elsewhere(web, monkeypatch):
    import anyio
    from sqlalchemy import select as _select

    from fedisport import db as dbmod
    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.db.models import Comment
    from fedisport.federation import fetch

    ids = anyio.run(_seed_fed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    sent = []

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity))

    async def nothing(*a, **kw):
        return None

    for name in ("enqueue_welcome", "enqueue_comment", "enqueue_uncomment"):
        monkeypatch.setattr(jobs, name, nothing)
    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    base = get_settings().public_url
    acts = anyio.run(_activities_for, ids["fed_open"])
    page_url = f"/activities/{acts['pub']}"
    far.post(web, "/inbox", {"id": "https://far.example/f/cl", "type": "Follow", "actor": far.uri,
                             "object": f"{base}/users/fed_open"})  # fmt: skip
    reply = {"id": "https://far.example/n/cl1", "type": "Note", "attributedTo": far.uri,
             "inReplyTo": f"{base}{page_url}", "to": ["https://www.w3.org/ns/activitystreams#Public"],
             "content": "<p>Nice one</p>"}  # fmt: skip
    far.post(web, "/inbox", {"id": "https://far.example/c/cl1", "type": "Create", "actor": far.uri,
                             "object": reply})  # fmt: skip
    login_as(web, ids["fed_open"])
    web.post(page_url + "/comments", data={"csrf": _token(web), "body": "Cheers"})

    async def comment_ids():
        async with dbmod.get_sessionmaker()() as s:
            rows = await s.scalars(_select(Comment).where(Comment.activity_id == acts["pub"]))
            return {c.ap_id or "mine": c.id for c in rows}

    cids = anyio.run(comment_ids)
    mine, ritas = cids["mine"], cids[reply["id"]]
    sent.clear()

    # rita (on far.example, Mastodon-like) likes our comment: counted, and we're told
    like = {"id": "https://far.example/l/cl", "type": "Like", "actor": far.uri,
            "object": f"{base}/comments/{mine}"}  # fmt: skip
    assert far.post(web, "/inbox", like).status_code == 202
    assert "♥ 1" in web.get(page_url).text
    assert "liked your comment on <em>Fedrun pub</em>" in web.get("/notifications").text
    replies = web.get(page_url + "/replies", headers={"Accept": "application/activity+json"})
    by = {i["id"]: i for i in replies.json()["orderedItems"]}
    assert by[f"{base}/comments/{mine}"]["likes"]["totalItems"] == 1
    assert by[f"{base}/comments/{mine}"]["likes"]["items"] == [far.uri]
    far.post(web, "/inbox", {"id": "https://far.example/u/cl", "type": "Undo", "actor": far.uri,
                             "object": like})  # fmt: skip
    assert "♥ 1" not in web.get(page_url).text

    # we like rita's comment: her server gets a Like of it; again: an Undo
    assert web.post(f"/comments/{mine}/like", data={"csrf": _token(web)}).status_code == 400
    web.post(f"/comments/{ritas}/like", data={"csrf": _token(web)})
    inbox, sent_like = sent.pop()
    assert inbox == "https://far.example/inbox" and sent_like["type"] == "Like"
    assert sent_like["object"] == reply["id"] and sent_like["actor"] == f"{base}/users/fed_open"
    page = web.get(page_url).text
    assert 'class="linkish comment-like on"' in page and "♥ 1" in page
    web.post(f"/comments/{ritas}/like", data={"csrf": _token(web)})
    undo = sent.pop()[1]
    assert undo["type"] == "Undo" and undo["object"]["id"] == sent_like["id"]

    # max (Mastodon) likes rita's comment: his server tells hers, hers forwards it here
    from fedisport.crypto import load_private_key

    mlike = {"id": "https://masto.example/l/fwd", "type": "Like", "actor": far.masto["id"],
             "object": reply["id"]}  # fmt: skip
    assert far.post(web, "/inbox", mlike).status_code == 202  # signed by far.example
    assert "♥ 1" in web.get(page_url).text
    far.post(web, "/inbox", {"id": "https://masto.example/u/fwd", "type": "Undo",
                             "actor": far.masto["id"], "object": mlike})  # fmt: skip
    assert "♥ 1" not in web.get(page_url).text
    # ...but max's server can't vouch for likes of rita's comment
    kek, _, other = _FarServer._keys
    mkey, mid = load_private_key(kek, other.encrypted_private), far.masto["publicKey"]["id"]
    fake = {**mlike, "id": "https://masto.example/l/fake", "actor": far.uri}
    far.post(web, "/inbox", fake, key=mkey, key_id=mid)
    assert "♥ 1" not in web.get(page_url).text


def test_replies_are_forwarded_to_the_rest_of_the_conversation(web, monkeypatch):
    import anyio

    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.crypto import load_private_key
    from fedisport.federation import fetch

    ids = anyio.run(_seed_fed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    sent = []

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity, sender_id))

    async def nothing(*a, **kw):
        return None

    for name in ("enqueue_welcome", "enqueue_comment", "enqueue_uncomment"):
        monkeypatch.setattr(jobs, name, nothing)
    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    base = get_settings().public_url
    public = "https://www.w3.org/ns/activitystreams#Public"
    acts = anyio.run(_activities_for, ids["fed_open"])
    note = f"{base}/activities/{acts['pub']}"
    kek, _, other = _FarServer._keys
    mkey, mid = load_private_key(kek, other.encrypted_private), far.masto["publicKey"]["id"]
    far.post(
        web,
        "/inbox",
        {
            "id": "https://masto.example/l/fw",
            "type": "Like",
            "actor": far.masto["id"],
            "object": note,
        },
        key=mkey,
        key_id=mid,
    )  # fmt: skip  max is in the conversation now
    sent.clear()

    # rita replies in public: passed on to max's server, as she sent it
    reply = {"id": "https://far.example/n/fw1", "type": "Note", "attributedTo": far.uri,
             "inReplyTo": note, "to": [public], "content": "<p>Forward me</p>"}  # fmt: skip
    create = {"id": "https://far.example/c/fw1", "type": "Create", "actor": far.uri,
              "to": [public], "object": reply}  # fmt: skip
    far.post(web, "/inbox", create)
    assert [(i, a["id"], who) for i, a, who in sent] == [
        (far.masto["inbox"], create["id"], ids["fed_open"])]  # fmt: skip
    sent.clear()

    # only to her followers: not ours to spread
    quiet = {**reply, "id": "https://far.example/n/fw2", "to": [far.uri + "/followers"],
             "content": "<p>Quietly</p>"}  # fmt: skip
    far.post(web, "/inbox", {**create, "id": "https://far.example/c/fw2", "to": quiet["to"],
                             "object": quiet})  # fmt: skip
    assert sent == []

    # max's server forwards a reply of rita's: we take it as her server has it
    fwd = {**reply, "id": "https://far.example/n/fw3", "content": "<p>Via Max</p>"}
    far.extra[fwd["id"]] = fwd
    r = far.post(web, "/inbox", {**create, "id": "https://far.example/c/fw3", "object": fwd},
                 key=mkey, key_id=mid)  # fmt: skip
    assert r.status_code == 202
    login_as(web, ids["fed_open"])
    assert "Via Max" in web.get(f"/activities/{acts['pub']}").text
    # ...and not something her server doesn't have
    fake = {**reply, "id": "https://far.example/n/fw4", "content": "<p>Made up</p>"}
    far.post(web, "/inbox", {**create, "id": "https://far.example/c/fw4", "object": fake},
             key=mkey, key_id=mid)  # fmt: skip
    assert "Made up" not in web.get(f"/activities/{acts['pub']}").text

    far.post(
        web,
        "/inbox",
        {
            "id": "https://masto.example/f/fw",
            "type": "Follow",
            "actor": far.masto["id"],
            "object": f"{base}/users/fed_open",
        },
        key=mkey,
        key_id=mid,
    )  # fmt: skip  (comments here are for followers)
    # max answers rita's comment (followers-only, naming fed_open: nobody else can fetch
    # it); his server sends it to hers, and hers, which got it signed, forwards it here
    answer = {"id": "https://masto.example/n/fw5", "type": "Note", "attributedTo": far.masto["id"],
              "inReplyTo": reply["id"], "to": [far.masto["id"] + "/followers"],
              "cc": [f"{base}/users/fed_open"], "content": "<p>Private-ish answer</p>"}  # fmt: skip
    far.post(web, "/inbox", {"id": "https://masto.example/c/fw5", "type": "Create",
                             "actor": far.masto["id"], "object": answer})  # fmt: skip
    assert "Private-ish answer" in web.get(f"/activities/{acts['pub']}").text


def test_garmin_new_activities_wait_for_notes_and_history_is_compared_first(web, monkeypatch):
    import re
    from datetime import UTC, datetime, timedelta

    import anyio
    from sqlalchemy import select as _select

    from fedisport import db as dbmod
    from fedisport import jobs
    from fedisport.db.models import Activity, GarminActivity, GarminLink, Gear, SourceFile
    from fedisport.domain import garmin

    now = datetime.now(UTC)

    async def seed():
        async with dbmod.get_sessionmaker()() as s:
            u = await make_user(s, "garmin_gus")
            s.add(Activity(user_id=u.id, source="manual", sport="run", title="Strava run",
                           start_time=now - timedelta(days=40), elapsed_s=3000, moving_s=2900,
                           distance_m=10000, visibility="followers"))  # fmt: skip
            s.add(
                Gear(user_id=u.id, type="shoes", name="Daily trainers", default_for_sports=["run"])
            )
            s.add(Gear(user_id=u.id, type="shoes", name="Race flats"))
            s.add(Gear(user_id=u.id, type="bike", name="Gravel bike"))  # not for a run
            s.add(Activity(user_id=u.id, source="manual", sport="run", title="Treadmill fixed",
                           start_time=now - timedelta(days=50), elapsed_s=3000, moving_s=3000,
                           distance_m=10200, visibility="followers"))  # fmt: skip
            await s.commit()
            return u.id

    uid = anyio.run(seed)
    old_run = now - timedelta(days=40) + timedelta(seconds=40)  # the same run, on Garmin

    def item(gid, name, start, kind, dist, dur):  # as Garmin lists them
        return {"activityId": gid, "activityName": name,
                "startTimeGMT": start.strftime("%Y-%m-%d %H:%M:%S"),
                "activityType": {"typeKey": kind}, "distance": dist, "duration": dur}  # fmt: skip

    listing = [
        item(11, "Morning Run", old_run, "running", 10080.0, 3010.0),
        item(12, "Old Swim", now - timedelta(days=90), "lap_swimming", 1500.0, 1800.0),
        # a treadmill run whose distance was corrected afterwards: same start, same time
        item(14, "Treadmill", now - timedelta(days=50), "treadmill_running", 9000.0, 3000.0),
    ]
    keys = {"good-key"}

    async def exchange(key):
        if key not in keys:
            raise garmin.KeyRejected(
                "Garmin didn't accept this key: it may have expired, or been revoked"
            )
        return "tok", now + timedelta(hours=24)

    async def list_page(token, start, limit=100, since=None):
        return listing if start == 0 else []

    async def download(token, gid):
        return f"garmin-{gid}.fit", b"FIT" + str(gid).encode() * 50

    monkeypatch.setattr(garmin, "exchange", exchange)
    monkeypatch.setattr(garmin, "list_page", list_page)
    monkeypatch.setattr(garmin, "download", download)
    queued = []

    async def q_check(u):
        queued.append(("check", u))

    async def q_fetch(r):
        queued.append(("fetch", r))

    async def q_survey(u):
        queued.append(("survey", u))

    monkeypatch.setattr(jobs, "enqueue_garmin_check", q_check)
    monkeypatch.setattr(jobs, "enqueue_garmin_fetch", q_fetch)
    monkeypatch.setattr(jobs, "enqueue_garmin_survey", q_survey)

    login_as(web, uid)
    token = lambda: web.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]  # noqa: E731
    r = web.post("/settings/garmin", data={"csrf": token(), "key": "bad-key"})
    assert "didn&#39;t accept this key" in r.text or "didn't accept this key" in r.text
    r = web.post("/settings/garmin", data={"csrf": token(), "key": "good-key"})
    assert "Connected to Garmin" in r.text
    web.get("/")
    assert ("check", uid) in queued  # using the site is what makes it look

    async def run(fn, *a):
        async with dbmod.get_sessionmaker()() as s, s.begin():
            return await fn(s, *a)

    # the dry run: the Strava copy is matched, the swim is only on Garmin; nothing imported
    web.post("/settings/garmin/survey", data={"csrf": token()})
    assert ("survey", uid) in queued
    assert anyio.run(run, garmin.survey, uid) == {"matched": 2, "missing": 1}
    page = web.get("/garmin").text
    assert "<strong>2</strong> already in your log" in page and "Old Swim" in page
    assert "Comparing your Garmin history" not in page  # done: no spinner, no polling
    assert "already in your log" in web.get("/garmin/history").text
    assert "Strava run" in page  # the match, to check by eye

    # a new run shows up when they next use the site, and waits for notes
    listing.append(item(13, "Evening Run", now + timedelta(minutes=5), "running", 5000.0, 1500.0))

    # the first page after a while is drawn before Garmin answers: it asks again
    async def stale(s, u):
        (await s.get(GarminLink, u)).checked_at = now - timedelta(hours=1)

    anyio.run(run, stale, uid)
    page = web.get("/settings").text
    assert "new activity from Garmin" not in page
    was = re.search(r'/garmin/banner\?was=([^&"]+)', page).group(1)
    assert 'hx-get="/garmin/banner' in web.get(f"/garmin/banner?was={was}&tries=0").text
    assert "hx-get" not in web.get(f"/garmin/banner?was={was}&tries=14").text  # gives up
    assert anyio.run(run, garmin.check, uid) == 1
    part = web.get(f"/garmin/banner?was={was}&tries=1").text
    assert "1 new activity from Garmin" in part and "hx-get" not in part  # answered: stop
    assert "1 new activity from Garmin" in web.get("/settings").text
    page = web.get("/garmin").text
    new_id = int(re.search(r"/garmin/(\d+)/save", page).group(1))
    # effort and gear are asked too: the run's shoes, today's default ticked
    assert 'name="effort" value="7"' in page and "Gravel bike" not in page
    flats = int(re.search(r'value="(\d+)"><span>Race flats', page).group(1))
    assert re.search(r'value="\d+" checked><span>Daily trainers', page)
    form = {
        "csrf": token(),
        "title": "Easy 5k",
        "notes": "Legs felt fresh",
        "visibility": "public",
        "effort": "7",
        "gear": [str(flats)],
        "gear_shown": "1",
    }
    photo = ("photos", ("view.jpg", b"not really a jpeg", "image/jpeg"))
    r = web.post(f"/garmin/{new_id}/save", data=form, files=[photo])
    assert r.status_code == 200 and ("fetch", new_id) in queued

    async def fetch(s, row_id):
        row = await s.get(GarminActivity, row_id)
        sid = await garmin.fetch_and_queue(s, row)
        sf = await s.get(SourceFile, sid)
        return row.state, sf.import_meta

    state, meta = anyio.run(run, fetch, new_id)
    assert state == "saved" and meta["title"] == "Easy 5k" and meta["notes"] == "Legs felt fresh"

    # the file has no track (as for one typed in on Garmin): it becomes a manual entry
    # from Garmin's summary, with everything they wrote
    async def process(s, row_id):
        from fedisport.domain.ingest import process_source_file

        row = await s.get(GarminActivity, row_id)
        a = await process_source_file(s, row.source_file_id)
        gear = [g.name for g in await a.awaitable_attrs.gear]
        return a.source, a.title, a.notes, a.effort, a.distance_m, a.visibility, gear, a.extra

    src, title, notes_, effort, dist, vis, gear, extra = anyio.run(run, process, new_id)
    assert (src, title, notes_, effort, dist, vis) == ("manual", "Easy 5k", "Legs felt fresh",
                                                       7, 5000.0, "public")  # fmt: skip
    assert gear == ["Race flats"] and "imported_from" not in extra  # new: it's announced
    assert meta["visibility"] == "public" and len(meta["photos"]) == 1 and "source" not in meta
    assert meta["effort"] == 7 and meta["gear_ids"] == [flats]  # the flats, not the default

    # history import: as imported_from garmin (never posted as new)
    web.post("/garmin/history", data={"csrf": token(), "action": "import", "visibility": "private"})

    async def missing_meta(s):
        q = _select(GarminActivity).where(GarminActivity.garmin_id == 12)
        row = await s.scalar(q.where(GarminActivity.user_id == uid))
        return row.state, row.meta

    assert anyio.run(run, missing_meta) == ("saving", {"source": "garmin", "visibility": "private",
                                                       "title": "Old Swim"})  # fmt: skip

    # Garmin has no file at all for it: made from the summary, as history (not announced)
    async def no_file(token, gid):
        raise garmin.NoFile("Garmin has no file for this one")

    monkeypatch.setattr(garmin, "download", no_file)

    async def fetch_history(s):
        q = _select(GarminActivity).where(GarminActivity.garmin_id == 12)
        row = await s.scalar(q.where(GarminActivity.user_id == uid))
        await garmin.fetch_and_queue(s, row)
        a = await s.get(Activity, row.activity_id)
        return row.state, a.sport, a.title, a.extra.get("imported_from"), a.visibility

    assert anyio.run(run, fetch_history) == ("saved", "swim", "Old Swim", "garmin", "private")

    # the key stops working: one notification, and Settings asks for a new one
    keys.clear()

    async def expire(s):
        link = await s.get(GarminLink, uid)
        link.token_expires_at = now  # the cached token is used up too
        await garmin.check(s, uid)
        await garmin.check(s, uid)  # told once, not every time
        return link.status

    assert anyio.run(run, expire) == "rejected"
    notes = web.get("/notifications").text
    assert notes.count("stopped accepting your key") == 1
    assert "Paste a new one below" in web.get("/settings").text


def test_terms_are_agreed_to_and_heart_rate_needs_its_own_consent(web):
    from datetime import UTC, datetime

    import anyio

    from fedisport import db as dbmod
    from fedisport.db.models import Activity, User

    async def seed():
        async with dbmod.get_sessionmaker()() as s:
            boss = await make_user(s, "terms_boss")
            boss.is_admin = True
            old = await make_user(s, "terms_old")
            old.terms_version, old.hr_consent = None, None  # from before consent existed
            a = Activity(user_id=old.id, source="manual", sport="run", title="With HR",
                         start_time=datetime.now(UTC), elapsed_s=600, moving_s=600,
                         distance_m=2000, visibility="private", avg_hr=150, max_hr=171,
                         streams={"t": [0, 1], "hr": [140, 150]},
                         laps=[{"elapsed": 300, "m": 1000, "hr": 148, "max_hr": 160}])  # fmt: skip
            s.add(a)
            await s.commit()
            return boss.id, old.id, a.id

    boss, old, aid = anyio.run(seed)
    page = web.get("/terms").text
    assert "Who is responsible" in page and "art. 9" in page  # anyone can read them

    # someone who hasn't agreed: every page leads to the consent screen, but their data
    # (Settings: export, delete) stays reachable
    login_as(web, old)
    r = web.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/consent"
    assert web.get("/settings", follow_redirects=False).status_code == 200
    consent = web.get("/consent").text
    assert "Before you go on" in consent and "heart rate already stored is deleted" in consent
    token = consent.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    web.post("/consent", data={"csrf": token})  # not agreeing: still asked
    assert web.get("/", follow_redirects=False).status_code == 303
    web.post("/consent", data={"csrf": token, "agree": "1"})  # agree, no heart rate
    assert web.get("/", follow_redirects=False).status_code == 200

    async def state():
        async with dbmod.get_sessionmaker()() as s:
            u, a = await s.get(User, old), await s.get(Activity, aid)
            return u.terms_version, u.hr_consent, a.avg_hr, a.max_hr, a.streams, a.laps

    version, hr, avg, mx, streams, laps = anyio.run(state)
    assert version == 1 and hr is False and avg is None and mx is None
    assert "hr" not in streams and streams["t"] == [0, 1]
    assert laps == [{"elapsed": 300, "m": 1000}]  # the laps stay, without heart rate

    # the admin changes the terms: a new version, and everyone is asked again
    login_as(web, boss)
    editor = web.get("/admin/terms").text
    assert "[OPERATOR:" in editor and "Fill in what only you know" in editor
    token = editor.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    body = editor.split('class="terms-editor">', 1)[1].split("</textarea>", 1)[0]
    import html as _html

    new = _html.unescape(body).replace("[OPERATOR: your name or organisation, and postal address]",
                                       "Kim Test, Storgata 1, Oslo")  # fmt: skip
    web.post("/admin/terms", data={"csrf": token, "body": new})
    assert "Version 2" in web.get("/terms").text and "Kim Test" in web.get("/terms").text
    login_as(web, old)
    consent = web.get("/consent").text
    assert "The terms have changed" in consent

    # heart rate, given later in Settings, then withdrawn
    token = consent.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    web.post("/consent", data={"csrf": token, "agree": "1", "heart_rate": "yes"})
    assert anyio.run(state)[1] is True
    settings = web.get("/settings").text
    assert "Withdraw, and delete all my heart-rate data" in settings
    token = settings.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    web.post("/settings/heart-rate", data={"csrf": token, "keep": "no"})
    assert anyio.run(state)[1] is False


def test_deleting_an_activity_says_what_goes_with_it(web):
    from datetime import UTC, datetime

    import anyio

    from fedisport import db as dbmod
    from fedisport.db.models import Activity, Comment, Like
    from fedisport.domain import social

    async def seed():
        async with dbmod.get_sessionmaker()() as s:
            me, friend = await make_user(s, "del_me"), await make_user(s, "del_friend")
            a = Activity(user_id=me.id, source="manual", sport="run", title="Keep or not",
                         start_time=datetime.now(UTC), elapsed_s=600, moving_s=600,
                         distance_m=2000, visibility="public")  # fmt: skip
            s.add(a)
            await s.flush()
            fa = await social.local_actor(s, friend)
            s.add(Comment(activity_id=a.id, author_id=fa.id, body="Nice!"))
            s.add(Like(activity_id=a.id, actor_id=fa.id))
            await s.commit()
            return me.id, a.id

    me, aid = anyio.run(seed)
    login_as(web, me)
    page = web.get(f"/activities/{aid}/edit").text
    assert "It goes with 1 comment and 1 like" in page and 'name="confirm"' in page
    token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post(f"/activities/{aid}/delete", data={"csrf": token})  # not ticked: kept
    assert "Tick the box" in r.text and web.get(f"/activities/{aid}").status_code == 200
    web.post(f"/activities/{aid}/delete", data={"csrf": token, "confirm": "1"})
    assert web.get(f"/activities/{aid}").status_code == 404


def test_upload_notes_can_be_dismissed(web):
    import anyio

    from fedisport import db as dbmod
    from fedisport.db.models import SourceFile

    async def seed():
        async with dbmod.get_sessionmaker()() as s:
            u = await make_user(s, "notes_nina")
            s.add(SourceFile(user_id=u.id, sha256="0" * 64, filename="broken.fit", size_bytes=3,
                             storage_key="x", status="failed", error="No track"))  # fmt: skip
            await s.commit()
            return u.id

    login_as(web, anyio.run(seed))
    page = web.get("/you").text
    assert "broken.fit" in page and "/uploads/dismiss" in page
    token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    web.post("/uploads/dismiss", data={"csrf": token})
    assert "broken.fit" not in web.get("/you").text


def test_accounts_move_in_and_out_with_their_followers(web, monkeypatch):
    import anyio
    from sqlalchemy import select as _select

    from fedisport import db as dbmod
    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.db.models import Actor, Follow, Notification, User
    from fedisport.federation import fetch

    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    sent = []

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity))

    async def nothing(*a, **kw):
        return None

    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    monkeypatch.setattr(jobs, "enqueue_welcome", nothing)
    monkeypatch.setattr(jobs, "enqueue_backfill", nothing)
    base = get_settings().public_url

    async def seed():
        async with dbmod.get_sessionmaker()() as s:
            ids = {}
            for name, mode in (("mv_kim", "open"), ("mv_fan", "open"), ("mv_out", "open")):
                u = await make_user(s, name)
                u.profile_mode = mode
                ids[name] = u.id
            await s.commit()
            return ids

    ids = anyio.run(seed)

    def token():
        return web.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    # --- moving in: rita (another Fedisport server) moves to mv_kim here --------------
    login_as(web, ids["mv_fan"])  # mv_fan follows rita there

    async def fan_follows_rita():
        from fedisport.domain import social
        from fedisport.federation import lookup

        async with dbmod.get_sessionmaker()() as s:
            rita = await lookup.find_account(s, "rita", "far.example")
            await social.follow_remote(s, await s.get(User, ids["mv_fan"]), rita)
            fan = await s.scalar(_select(Actor.id).where(Actor.user_id == ids["mv_fan"]))
            q = _select(Follow).where(Follow.followed_id == rita.id, Follow.follower_id == fan)
            f = await s.scalar(q)
            f.state = "accepted"
            await s.commit()

    anyio.run(fan_follows_rita)
    login_as(web, ids["mv_kim"])
    r = web.post("/settings/aliases", data={"csrf": token(), "account": "@rita@far.example"})
    assert "Added @rita@far.example" in r.text
    doc = web.get(f"{base}/users/mv_kim", headers={"Accept": "application/activity+json"}).json()
    assert doc["alsoKnownAs"] == [far.uri]

    move = {
        "id": "https://far.example/m/1",
        "type": "Move",
        "actor": far.uri,
        "object": far.uri,
        "target": f"{base}/users/mv_kim",
    }
    far.post(web, "/inbox", move)  # rita's own profile doesn't say she moved yet: nothing

    async def fan_follows():
        async with dbmod.get_sessionmaker()() as s:
            fan = await s.scalar(_select(Actor.id).where(Actor.user_id == ids["mv_fan"]))
            rows = await s.execute(
                _select(Actor.uri, Follow.state)
                .join(Follow, Follow.followed_id == Actor.id)
                .where(Follow.follower_id == fan)
            )
            told = await s.scalar(
                _select(Notification.id).where(
                    Notification.user_id == ids["mv_fan"], Notification.kind == "moved"
                )
            )
            return dict(rows.all()), told is not None

    assert anyio.run(fan_follows) == ({far.uri: "accepted"}, False)
    far.doc["movedTo"] = f"{base}/users/mv_kim"
    far.post(web, "/inbox", {**move, "id": "https://far.example/m/2"})
    follows, told = anyio.run(fan_follows)
    assert follows == {f"{base}/users/mv_kim": "accepted"} and told  # moved, and told
    assert any(a["type"] == "Undo" and a["object"]["object"] == far.uri for _, a in sent)
    login_as(web, ids["mv_fan"])
    assert "is the new account of someone you followed" in web.get("/notifications").text

    # --- moving out: mv_out moves to max on Mastodon ---------------------------------
    far.post(
        web,
        "/inbox",
        {
            "id": "https://far.example/f/mv",
            "type": "Follow",
            "actor": far.uri,
            "object": f"{base}/users/mv_out",
        },
    )
    login_as(web, ids["mv_out"])
    data = {"csrf": token(), "account": "@max@masto.example", "confirm": "1"}
    r = web.post("/settings/move", data=data)
    assert "First add this account as an alias" in r.text  # max doesn't name us yet
    far.masto["alsoKnownAs"] = [f"{base}/users/mv_out"]
    sent.clear()
    r = web.post("/settings/move", data={**data, "csrf": token()})
    assert "Moved to @max@masto.example" in r.text
    moves = [(i, a) for i, a in sent if a["type"] == "Move"]
    assert (
        moves
        and moves[0][1]["target"] == far.masto["id"]
        and moves[0][0].startswith("https://far.example")
    )
    doc = web.get(f"{base}/users/mv_out", headers={"Accept": "application/activity+json"}).json()
    assert doc["movedTo"] == far.masto["id"]
    assert "has moved to" in web.get("/@mv_out").text
    login_as(web, ids["mv_fan"])
    page = web.get("/@mv_out").text
    assert "has moved to" in page and "/@mv_out/follow" not in page  # no follow button

    # and undoing it: the profile no longer says it moved
    login_as(web, ids["mv_out"])
    web.post("/settings/move/cancel", data={"csrf": token()})
    assert (
        "movedTo"
        not in web.get(
            f"{base}/users/mv_out", headers={"Accept": "application/activity+json"}
        ).json()
    )


async def test_a_fedisport_export_imports_into_another_account(db, tmp_path):
    import io
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select as _select

    from fedisport import storage
    from fedisport.db.models import Activity, Gear, Import, PrivacyZone, SourceFile
    from fedisport.domain import account, privacy
    from fedisport.domain.gear import set_activity_gear
    from fedisport.domain.strava_import import run_import

    old = await make_user(db, "exp_old")
    new = await make_user(db, "exp_new")
    await privacy.add_zone(db, old.id, 59.91, 10.75, 400, "Home")
    shoes = Gear(user_id=old.id, type="shoes", name="Trail shoes", default_for_sports=["run"])
    db.add(shoes)
    when = datetime.now(UTC).replace(microsecond=0) - timedelta(days=3)
    manual = Activity(user_id=old.id, source="manual", sport="run", title="Long hike-run",
                      notes="Muddy!", effort=6, start_time=when, elapsed_s=3600, moving_s=3500,
                      distance_m=9000, visibility="public", totals_source="manual")  # fmt: skip
    db.add(manual)
    await db.flush()
    await set_activity_gear(db, old.id, manual, [shoes.id])
    key = f"{old.id}/exportfixture"
    storage.put(key, b"FIT-ORIGINAL-BYTES")
    sf = SourceFile(user_id=old.id, sha256="e" * 64, filename="morning.fit", size_bytes=18,
                    storage_key=key, status="parsed")  # fmt: skip
    db.add(sf)
    await db.flush()
    db.add(Activity(user_id=old.id, source="file", source_file_id=sf.id, sport="run",
                    title="Track session", start_time=when - timedelta(days=1), elapsed_s=1800,
                    moving_s=1700, distance_m=6000, visibility="private"))  # fmt: skip
    await db.flush()

    buf = io.BytesIO()
    await account.build_export(db, old, buf)
    path = tmp_path / "export.zip"
    path.write_bytes(buf.getvalue())

    imp = Import(user_id=new.id, filename="export.zip", archive_path=str(path))
    db.add(imp)
    await db.flush()
    queued = await run_import(db, imp)
    assert imp.kind == "fedisport" and len(queued) == 1
    assert imp.totals["manual"] == 1 and imp.totals["gear"] == 1 and imp.totals["zones"] == 1

    zone = await db.scalar(_select(PrivacyZone).where(PrivacyZone.user_id == new.id))
    assert zone.label == "Home" and zone.radius_m == 400
    a = await db.scalar(_select(Activity).where(Activity.user_id == new.id))
    gear = [g.name for g in await a.awaitable_attrs.gear]
    assert (a.title, a.notes, a.effort, a.visibility, a.distance_m) == (
        "Long hike-run", "Muddy!", 6, "public", 9000)  # fmt: skip
    assert gear == ["Trail shoes"] and a.extra["imported_from"] == "fedisport"
    assert a.start_time == when
    up = await db.get(SourceFile, queued[0])
    assert up.import_meta["title"] == "Track session" and up.import_meta["visibility"] == "private"
    assert (
        up.import_meta["source"] == "fedisport"
        and storage.get(up.storage_key) == b"FIT-ORIGINAL-BYTES"
    )

    # importing it again: nothing twice
    path.write_bytes(buf.getvalue())
    imp2 = Import(user_id=new.id, filename="export.zip", archive_path=str(path))
    db.add(imp2)
    await db.flush()
    assert await run_import(db, imp2) == []
    assert imp2.totals["manual"] == 0 and imp2.totals["zones"] == 0 and imp2.totals["gear"] == 0


async def _seed_blocks():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        boss = await make_user(s, "block_boss")
        boss.is_admin = True
        lane = await make_user(s, "block_open")  # nobody elsewhere follows it yet
        lane.profile_mode = "open"
        await s.commit()
        out = boss.id, lane.id
    await engine.dispose()
    return out


async def _actor_count(domain: str) -> int:
    from sqlalchemy import func as _func
    from sqlalchemy import select as _select
    from sqlalchemy.ext.asyncio import create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Actor

    engine = create_async_engine(get_settings().database_url)
    async with engine.connect() as c:
        n = await c.scalar(_select(_func.count(Actor.id)).where(Actor.domain == domain))
    await engine.dispose()
    return n


async def _clear_blocks():
    from sqlalchemy import text as _text
    from sqlalchemy.ext.asyncio import create_async_engine

    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with engine.begin() as c:
        await c.execute(_text("DELETE FROM block_suggestions; DELETE FROM domain_blocks; "
                              "DELETE FROM block_sources; "
                              "UPDATE instance_settings SET publish_blocks = 'off'"))  # fmt: skip
    await engine.dispose()


def test_domain_blocks_suspend_limit_publish_and_follow_lists(web, monkeypatch):
    import json as _json
    import re

    import anyio

    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.domain import blocks
    from fedisport.federation import fetch, outbox

    ids = anyio.run(_seed_fed)
    boss, lane = anyio.run(_seed_blocks)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    sent = []

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity, sender_id))

    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    base = get_settings().public_url

    def csrf():
        return web.get("/admin/blocks").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    def post(to, **data):
        return web.post(to, data={"csrf": csrf(), **data}, follow_redirects=False)

    try:
        # rita (far.example) follows an open profile here
        follow = {"id": "https://far.example/f/b1", "type": "Follow", "actor": far.uri,
                  "object": f"{base}/users/fed_open"}  # fmt: skip
        assert far.post(web, "/inbox", follow).status_code == 202
        followers = web.get("/users/fed_open/followers").json()["totalItems"]
        assert followers >= 1  # (others here may follow it too, from earlier tests)
        sent.clear()

        # only admins
        login_as(web, ids["fed_open"])
        assert web.get("/admin/blocks").status_code == 404
        login_as(web, boss)
        assert "Domain blocks" in web.get("/admin/blocks").text

        # names are cleaned up, and this server can't be blocked
        r = post("/admin/blocks", domain=get_settings().domain, severity="suspend")
        assert r.status_code == 400 and "this server" in r.text

        # suspending far.example: what it costs is shown first
        r = post("/admin/blocks", domain="https://FAR.example/@rita", severity="suspend")
        assert r.status_code == 200 and "removes 1 account" in r.text
        assert anyio.run(_actor_count, "far.example") == 1
        r = post("/admin/blocks", domain="far.example", severity="suspend", confirm="true",
                 public_comment="spam", private_comment="reports from three people")  # fmt: skip
        assert r.status_code == 303
        page = web.get("/admin/blocks").text
        assert "far.example: suspend, and 1 account from there forgotten" in page
        assert "reports from three people" in page
        assert anyio.run(_actor_count, "far.example") == 0
        assert web.get("/users/fed_open/followers").json()["totalItems"] == followers - 1

        # nothing comes in: dropped unread, so the follow isn't back
        assert (
            far.post(web, "/inbox", {**follow, "id": "https://far.example/f/b2"}).status_code == 202
        )
        assert anyio.run(_actor_count, "far.example") == 0 and sent == []
        # nothing goes out: no fetch, and a queued delivery is skipped (not retried)
        with __import__("pytest").raises(fetch.Blocked):
            anyio.run(fetch.get_text, "https://sub.far.example/x", "*/*")
        posted = []

        async def post_activity(inbox, activity, signer):
            posted.append(inbox)
            return 202

        monkeypatch.setattr(fetch, "post_activity", post_activity)

        async def deliver():
            from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

            engine = create_async_engine(get_settings().database_url)
            async with async_sessionmaker(engine)() as db:
                await outbox.deliver_now(db, "https://far.example/inbox", {"type": "Note"},
                                         ids["fed_open"])  # fmt: skip
            await engine.dispose()

        anyio.run(deliver)
        assert posted == []
        # signed fetches from there count as unsigned
        assert far.get(web, "/users/fed_open").status_code == 200

        # limiting masto.example: a follow of an open profile becomes a request
        r = post("/admin/blocks", domain="masto.example", severity="silence", reject_media="true")
        assert r.status_code == 303
        mfollow = {"id": "https://masto.example/f/1", "type": "Follow",
                   "actor": far.masto["id"], "object": f"{base}/users/block_open"}  # fmt: skip
        assert far.post(web, "/inbox", mfollow, key=_masto_key(),
                        key_id=far.masto["publicKey"]["id"]).status_code == 202  # fmt: skip
        assert not any(a["type"] == "Accept" for _, a, _ in sent)
        login_as(web, lane)
        assert "Max" in web.get("/follows?tab=requests").text
        login_as(web, boss)

        # export, then import a file: new ones added, none made milder
        csv_text = web.get("/admin/blocks/export.csv").text
        assert csv_text.splitlines()[0].startswith("#domain,#severity")
        assert "far.example,suspend,false,false,spam,false" in csv_text
        upload = (
            "#domain,#severity,#reject_media\nfar.example,silence,false\nbad.example,suspend,true\n"
        )
        r = web.post("/admin/blocks/import", data={"csrf": csrf()},
                     files={"file": ("blocks.csv", upload.encode(), "text/csv")},
                     follow_redirects=False)  # fmt: skip
        assert r.status_code == 303
        page = web.get("/admin/blocks").text
        assert "2 in the file: 1 added or made stricter" in page
        assert "bad.example" in page

        # published: off by default, then Mastodon's shape
        assert web.get("/api/v1/instance/domain_blocks").status_code == 404
        edit = re.search(r'href="/admin/blocks\?edit=(\d+)#add"', page).group(1)
        form = web.get(f"/admin/blocks?edit={edit}").text
        assert "Change the block on bad.example" in form and 'value="bad.example"' in form
        post("/admin/blocks", domain="bad.example", severity="suspend", obfuscate="true",
             reject_media="true", public_comment="malware")  # fmt: skip
        post("/admin/blocks/publish", mode="reasons")
        listed = {b["digest"]: b for b in web.get("/api/v1/instance/domain_blocks").json()}
        bad = listed[blocks.digest("bad.example")]
        assert bad["domain"] == blocks.obfuscated("bad.example") != "bad.example"
        assert bad["severity"] == "suspend" and bad["comment"] == "malware"
        assert listed[blocks.digest("far.example")]["domain"] == "far.example"
        login_as(web, ids["fed_open"])
        about = web.get("/about").text
        assert "Moderated servers" in about and "far.example" in about
        login_as(web, boss)

        # following another server's list: new ones wait for review, dismissed stay so
        served = [
            {"domain": "far.example", "severity": "silence", "comment": ""},  # milder: ignored
            {"domain": "spam.example", "severity": "suspend", "comment": "spam"},
            {"domain": "noise.example", "severity": "silence", "comment": ""},
            {"domain": "ma***.example", "severity": "suspend",
             "digest": blocks.digest("masto.example")},  # hidden, but a server we know
            {"domain": "lo***.example", "severity": "suspend", "digest": "0" * 64},  # unknown
        ]  # fmt: skip

        async def get_text(url, accept, max_bytes=None):
            assert url == "https://list.example/api/v1/instance/domain_blocks"
            return _json.dumps(served).encode(), "application/json"

        monkeypatch.setattr(fetch, "get_text", get_text)
        r = post("/admin/blocks/sources", url="list.example", mode="review")
        page = web.get("/admin/blocks").text
        assert "list.example: 4 listed, 3 new for you to review" in page
        assert "Waiting for you" in page and "spam.example" in page and "noise.example" in page
        sid = re.search(r"/admin/blocks/suggestions/(\d+)/apply", page).group(1)
        # the first in the list (by name) is masto.example, limited by hand: upgraded by consent
        assert post(f"/admin/blocks/suggestions/{sid}/apply").status_code == 303
        page = web.get("/admin/blocks").text
        nid = re.search(r"/admin/blocks/suggestions/(\d+)/apply", page).group(1)
        assert post(f"/admin/blocks/suggestions/{nid}/dismiss").status_code == 303
        page = web.get("/admin/blocks").text
        remaining = re.findall(r"/admin/blocks/suggestions/(\d+)/apply", page)
        assert len(remaining) == 1
        source_id = re.search(r"/admin/blocks/sources/(\d+)/sync", page).group(1)
        post(f"/admin/blocks/sources/{source_id}/sync")
        page = web.get("/admin/blocks").text
        # masto.example is forgotten now, so its hidden entry can't be matched: 3
        assert "list.example: 3 listed, nothing new" in page
        assert len(re.findall(r"/admin/blocks/suggestions/(\d+)/apply", page)) == 1

        # trusted: applied at once (a hand-made block is still left alone)
        post(f"/admin/blocks/sources/{source_id}/auto")
        served.append({"domain": "worse.example", "severity": "suspend", "comment": ""})
        post(f"/admin/blocks/sources/{source_id}/sync")
        page = web.get("/admin/blocks").text
        assert "worse.example" in page and "from list.example" in page
        r = web.get("/admin/blocks/export.csv").text
        assert "far.example,suspend" in r  # never made milder by a list

        # stop following: its blocks stay
        post(f"/admin/blocks/sources/{source_id}/remove")
        page = web.get("/admin/blocks").text
        assert "worse.example" in page and "Waiting for you" not in page
        assert "blocked far.example (suspend), 1 accounts forgotten" in web.get("/admin/audit").text

        # unblocking lets far.example back in
        far_id = re.search(r"<strong>far.example</strong>.*?/admin/blocks/(\d+)/remove", page, re.S)
        assert post(f"/admin/blocks/{far_id.group(1)}/remove").status_code == 303
        assert (
            far.post(web, "/inbox", {**follow, "id": "https://far.example/f/b3"}).status_code == 202
        )
        assert anyio.run(_actor_count, "far.example") == 1
    finally:
        anyio.run(_clear_blocks)
        blocks.invalidate()


def _masto_key():
    from fedisport.crypto import load_private_key

    kek, _, other = _FarServer._keys
    return load_private_key(kek, other.encrypted_private)


def test_the_inbox_is_rate_limited_per_address_and_new_keys_per_server(web, monkeypatch):
    import anyio

    from fedisport.config import get_settings
    from fedisport.federation import fetch, inbox, ratelimit

    anyio.run(_seed_fed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    inbox._limits["inbox"] = ratelimit.Bucket(per_minute=60, burst=2)
    follow = {"id": "https://far.example/f/r1", "type": "Undo", "actor": far.uri,
              "object": "https://far.example/f/none"}  # fmt: skip
    assert far.post(web, "/inbox", follow).status_code == 202
    assert far.post(web, "/inbox", follow).status_code == 202
    r = far.post(web, "/inbox", follow)
    assert r.status_code == 429 and r.headers["retry-after"] == "1"

    # keys we don't know yet: a few per server per minute, then "later"
    inbox._limits["inbox"] = ratelimit.Bucket(per_minute=6000, burst=6000)
    inbox._limits["keys"] = ratelimit.Bucket(per_minute=1, burst=0)
    stranger = {**far.doc, "id": "https://far.example/users/new", "preferredUsername": "new",
                "publicKey": {**far.doc["publicKey"], "id": "https://far.example/users/new#k",
                              "owner": "https://far.example/users/new"}}  # fmt: skip
    far.extra[stranger["id"]] = stranger
    r = far.post(
        web, "/inbox", {**follow, "actor": stranger["id"]}, key_id=stranger["publicKey"]["id"]
    )
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
    assert get_settings().inbox_per_minute == 300


def test_block_rules_names_csv_and_buckets():
    import pytest

    from fedisport.domain import blocks
    from fedisport.federation.ratelimit import Bucket

    assert blocks.normalize(" https://Spam.Example/@x ") == "spam.example"
    assert blocks.normalize("*.spam.example") == "spam.example"
    assert blocks.normalize("someone@spam.example") == "spam.example"
    assert blocks.normalize("bücher.example") == "xn--bcher-kva.example"
    with pytest.raises(blocks.BlockError):
        blocks.normalize("not a domain")
    assert blocks.parents("a.b.example") == ["a.b.example", "b.example", "example"]
    assert blocks.obfuscated("mastodon.example") == "masto***.***mple"

    old = blocks._rules
    try:
        blocks._rules = {
            "spam.example": blocks.Rule("spam.example", "silence", False),
            "x.spam.example": blocks.Rule("x.spam.example", "suspend", False),
        }
        assert blocks.silenced("a.spam.example") and not blocks.suspended("a.spam.example")
        assert blocks.suspended("https://y.x.spam.example/users/a")
        assert not blocks.silenced("notspam.example") and not blocks.suspended("example")
    finally:
        blocks._rules = old

    rows = blocks.parse_csv(
        "#domain,#severity,#reject_media,#reject_reports,#public_comment,#obfuscate\n"
        "a.example,silence,true,false,noisy,false\nb.example,suspend,false,false,,true\n"
        "bad name,suspend\n"
    )
    assert [(r.domain, r.severity, r.reject_media, r.obfuscate) for r in rows] == [
        ("a.example", "silence", True, False), ("b.example", "suspend", False, True)]  # fmt: skip
    assert [r.domain for r in blocks.parse_csv("c.example\nd.example\n")] == [
        "c.example",
        "d.example",
    ]
    assert blocks.parse_csv(blocks.to_csv([])) == []

    b = Bucket(per_minute=60, burst=2)
    assert b.take("k", now=0) == 0 and b.take("k", now=0) == 0
    assert b.take("k", now=0) == pytest.approx(1.0)
    assert b.take("k", now=1.0) == 0  # one a second comes back
    assert b.take("other", now=1.0) == 0


def test_comments_from_a_limited_server_show_to_the_owner_the_author_and_followers():
    from fedisport.db.models import Actor
    from fedisport.domain import blocks
    from fedisport.domain.interactions import Reach, _not_limited

    them = Actor(id=5, user_id=None, domain="loud.example")
    here = Actor(id=6, user_id=1, domain="localhost")
    old = blocks._rules
    try:
        blocks._rules = {"loud.example": blocks.Rule("loud.example", "silence", False)}
        stranger = Reach(1, "u", set())
        assert not _not_limited(them, None) and not _not_limited(them, stranger)
        assert _not_limited(them, Reach(1, "u", set(), owner=True))
        assert _not_limited(them, Reach(5, "u", set()))  # the author
        assert _not_limited(them, Reach(1, "u", set(), following=frozenset({5})))
        assert _not_limited(here, None)  # people here aren't limited
        blocks._rules = {}
        assert _not_limited(them, None)
    finally:
        blocks._rules = old


async def _seed_brand():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        boss = await make_user(s, "brand_boss")
        boss.is_admin = True
        await s.commit()
        out = boss.id
    await engine.dispose()
    return out


def test_the_logo_and_name_show_everywhere_and_keycloak_gets_the_files(web):
    import io
    import xml.dom.minidom

    import anyio
    from PIL import Image

    from fedisport.domain import branding

    boss = anyio.run(_seed_brand)
    login_as(web, boss)

    def csrf():
        return web.get("/admin/site").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    # Fedisport's own mark to begin with, as files Keycloak can mount too
    page = web.get("/admin/site").text
    assert "Fedisport's own mark" in page
    for name in branding.FILES:
        assert (branding.folder() / name).exists(), name
    r = web.get("/favicon.ico")
    assert r.status_code == 200 and r.headers["content-type"] == "image/x-icon"
    assert '<link rel="icon" href="/favicon.ico?v=0"' in page

    def png(w, h, colour=(200, 30, 30, 255)):
        buf = io.BytesIO()
        Image.new("RGBA", (w, h), colour).save(buf, "PNG")
        return buf.getvalue()

    def upload(data, name="logo.png"):
        return web.post(
            "/admin/site/logo",
            data={"csrf": csrf()},
            files={"logo": (name, data, "image/png")},
            follow_redirects=False,
        )

    try:
        # bad pictures are refused, with a reason
        upload(b"not a picture")
        assert "isn&#39;t a picture" in web.get("/admin/site").text
        upload(png(64, 64))
        assert "at least 128" in web.get("/admin/site").text
        upload(png(900, 200))
        assert "roughly square" in web.get("/admin/site").text

        # a real one: every size made from it, and the URLs change so browsers refetch
        assert upload(png(600, 400)).status_code == 303
        page = web.get("/admin/site").text
        assert "Logo saved" in page and "/favicon.ico?v=1" in page
        assert 'class="brand-logo" src="/brand/mark.png?v=1"' in page
        mark = Image.open(io.BytesIO(web.get("/brand/mark.png").content))
        assert mark.size == (512, 512) and mark.getpixel((256, 256))[:3] == (200, 30, 30)
        assert mark.getpixel((256, 10))[3] == 0  # fitted, not stretched: transparent above
        assert Image.open(io.BytesIO(web.get("/apple-touch-icon.png").content)).size == (180, 180)
        ico = Image.open(io.BytesIO(web.get("/favicon.ico").content))
        assert (16, 16) in ico.info["sizes"] and (64, 64) in ico.info["sizes"]

        # a new name: titles, the top bar, and Keycloak's header logo
        web.post("/admin/site", data={"csrf": csrf(), "name": "Oslo <Runs>",
                                      "signups": "invite", "invites_per_user": 5,
                                      "invite_days": 14,
                                      "default_profile_mode": "approval"})  # fmt: skip
        page = web.get("/settings").text
        assert "<title>Settings · Oslo &lt;Runs&gt;</title>" in page
        r = web.get("/brand/logo.svg")
        assert "sandbox" in r.headers["content-security-policy"]
        doc = xml.dom.minidom.parseString(r.content)  # well-formed: the name is escaped
        assert doc.getElementsByTagName("text")[0].firstChild.data == "Oslo <Runs>"

        # and back to the default
        web.post("/admin/site/logo/remove", data={"csrf": csrf()})
        page = web.get("/admin/site").text
        assert "Fedisport's own mark" in page and "/favicon.ico?v=0" in page
        assert not (branding.folder() / "source.png").exists()
    finally:
        web.post("/admin/site", data={"csrf": csrf(), "name": "Fedisport", "signups": "invite",
                                      "invites_per_user": 5, "invite_days": 14,
                                      "default_profile_mode": "approval"})  # fmt: skip
        (branding.folder() / "source.png").unlink(missing_ok=True)
        branding.ensure("Fedisport", rewrite=True)


async def _seed_old_run():
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Activity

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        u = await make_user(s, "late_poster")
        u.profile_mode = "approval"
        old = Activity(user_id=u.id, source="manual", sport="run", title="Last week's run",
                       start_time=datetime.now(UTC) - timedelta(days=9), elapsed_s=1800,
                       moving_s=1800, distance_m=5000, totals_source="manual",
                       visibility="followers", extra={})  # fmt: skip
        new = Activity(user_id=u.id, source="manual", sport="run", title="Today's run",
                       start_time=datetime.now(UTC) - timedelta(hours=2), elapsed_s=1800,
                       moving_s=1800, distance_m=5000, totals_source="manual",
                       visibility="followers", extra={})  # fmt: skip
        s.add_all([old, new])
        await s.commit()
        out = {"user": u.id, "old": old.id, "new": new.id}
    await engine.dispose()
    return out


def test_old_activities_say_why_they_werent_posted_and_can_be_posted(web, monkeypatch):
    import anyio

    from fedisport import jobs

    ids = anyio.run(_seed_old_run)
    queued = []

    async def fake_sync(activity_id):
        queued.append(activity_id)

    monkeypatch.setattr(jobs, "enqueue_sync", fake_sync)
    login_as(web, ids["user"])
    page = web.get(f"/activities/{ids['old']}").text
    assert "more than a week old" in page and "Post it to followers" in page
    assert "Post it to followers" not in web.get(f"/activities/{ids['new']}").text
    token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post(f"/activities/{ids['old']}/announce", data={"csrf": token},
                 follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and r.headers["location"] == f"/activities/{ids['old']}"
    assert queued == [ids["old"]]
    assert "Posting it to your followers" in web.get(r.headers["location"]).text

    # the owner's call: now it counts as announceable, and nobody else may ask
    from fedisport.federation import notes

    async def check():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from fedisport.config import get_settings
        from fedisport.db.models import Activity

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine)() as s:
            a = await s.get(Activity, ids["old"])
            ok = notes.announceable(a)
        await engine.dispose()
        return ok

    assert anyio.run(check)
    stranger = anyio.run(_seed_brand_stranger)
    login_as(web, stranger)
    token = web.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post(f"/activities/{ids['old']}/announce", data={"csrf": token},
                 follow_redirects=False)  # fmt: skip
    assert r.status_code == 404


async def _seed_brand_stranger():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        u = await make_user(s, "nosy_neighbour")
        await s.commit()
        out = u.id
    await engine.dispose()
    return out


async def _seed_mapper():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.domain.ingest import accept_upload, process_source_file

    from .conftest import to_gpx

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        u = await make_user(s, "map_keeper")
        u.profile_mode = "open"
        other = await make_user(s, "map_neighbour")
        up = await accept_upload(s, u.id, "loop.gpx", to_gpx(_run_samples(6, 300, 4.0)))
        await s.commit()
        run = await process_source_file(s, up.source_file.id)
        run.visibility = "public"
        run.federated_visibility = "public"  # as if already sent
        run.location_name = "Frognerkilen, Oslo"
        await s.commit()
        out = {"user": u.id, "run": run.id, "other": other.id}
    await engine.dispose()
    return out


def test_maps_can_be_kept_off_other_servers(web, monkeypatch):
    import anyio

    from fedisport import jobs
    from fedisport.federation import notes

    ids = anyio.run(_seed_mapper)
    queued = []

    async def fake_sync(activity_id):
        queued.append(activity_id)

    monkeypatch.setattr(jobs, "enqueue_sync", fake_sync)

    async def outgoing():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from fedisport.config import get_settings
        from fedisport.db.models import Activity, User

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine)() as s:
            a, u = await s.get(Activity, ids["run"]), await s.get(User, ids["user"])
            note, detail, url = notes.note(a, u), await notes.detail(s, a, u), notes.map_url(a, u)
        await engine.dispose()
        return note, detail, url

    # by default the map goes: a picture in the Note, the route in the detail
    note, detail, url = anyio.run(outgoing)
    assert any("/map/" in (x.get("url") or "") for x in note["attachment"])
    assert "route" in detail and "splits" in detail
    path = url.split("://", 1)[1].split("/", 1)[1]
    first = web.get("/" + path)
    assert first.status_code == 200

    # a new title is a new picture behind a new link: Mastodon keeps a link it has
    async def retitle(title):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from fedisport.config import get_settings
        from fedisport.db.models import Activity

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine)() as s:
            (await s.get(Activity, ids["run"])).title = title
            await s.commit()
        await engine.dispose()

    anyio.run(retitle, "Renamed run")
    _, _, url2 = anyio.run(outgoing)
    assert url2 != url and url2.rsplit("/", 1)[0] == url.rsplit("/", 1)[0]
    second = web.get("/" + url2.split("://", 1)[1].split("/", 1)[1])
    assert second.status_code == 200 and second.content != first.content
    _, _, url3 = anyio.run(outgoing)
    assert url3 == url2  # the same picture keeps its link

    # kept here: no picture, no route, no place name; the link stops working; the
    # servers that have the run get it again, without
    login_as(web, ids["user"])
    token = web.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post("/settings/map-sharing", data={"csrf": token, "audience": "server"},
                 follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and queued == [ids["run"]]
    assert "Saved" in web.get(r.headers["location"]).text
    note, detail, _ = anyio.run(outgoing)
    assert not any("/map/" in (x.get("url") or "") for x in note["attachment"])
    assert "route" not in detail and "splits" in detail
    assert web.get("/" + path).status_code == 404
    assert "Your maps stay on this server" in web.get(f"/activities/{ids['run']}").text

    # people here still see it all
    login_as(web, ids["other"])
    page = web.get(f"/activities/{ids['run']}").text
    assert "route-casing" in page and "Frognerkilen" in page
    login_as(web, ids["user"])

    # only me: other servers get nothing new (no resend: they already lack the map), and
    # nobody here sees the route, the place, the picture, or finds it by place
    token = web.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    web.post("/settings/map-sharing", data={"csrf": token, "audience": "owner"})
    assert queued == [ids["run"]]
    assert "Only you see this map" in web.get(f"/activities/{ids['run']}").text
    assert "Frognerkilen" in web.get("/you").text  # the owner sees everything
    login_as(web, ids["other"])
    page = web.get(f"/activities/{ids['run']}").text
    assert "route-casing" not in page and "Frognerkilen" not in page
    assert "keeps their maps private" in page
    profile = web.get("/@map_keeper").text
    assert "Frognerkilen" not in profile and "route-casing" not in profile
    assert web.get(f"/activities/{ids['run']}/picture.png").status_code == 404
    found = web.get("/@map_keeper?q=Frognerkilen").text  # (the box echoes the query)
    assert f'href="/activities/{ids["run"]}" class="feed-card"' not in found
    assert f'href="/activities/{ids["run"]}" class="feed-card"' in web.get("/@map_keeper").text
    note, detail, _ = anyio.run(outgoing)
    assert "route" not in detail
    assert not any("/map/" in (x.get("url") or "") for x in note["attachment"])

    # back to everyone: servers get it again, with the map
    login_as(web, ids["user"])
    token = web.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    web.post("/settings/map-sharing", data={"csrf": token, "audience": "everyone"})
    assert queued == [ids["run"], ids["run"]]
    assert web.get("/" + path).status_code == 200
    token = web.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    assert (
        web.post("/settings/map-sharing", data={"csrf": token, "audience": "x"}).status_code == 400
    )


async def _seed_reports():
    """mod_boss is an admin; mod_ann has a public run; mod_bob commented on it rudely;
    mod_cat reports."""
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Activity
    from fedisport.domain import social
    from fedisport.domain.interactions import add_comment

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        boss = await make_user(s, "mod_boss")
        boss.is_admin = True
        ann, bob, cat = [await make_user(s, n) for n in ("mod_ann", "mod_bob", "mod_cat")]
        for u in (ann, bob, cat):
            u.profile_mode = "open"
        run = Activity(user_id=ann.id, source="manual", sport="run", title="Ann's 10k",
                       start_time=datetime(2026, 11, 20, 7, tzinfo=UTC), elapsed_s=3000,
                       moving_s=3000, distance_m=10000, visibility="public",
                       comment_policy="everyone")  # fmt: skip
        s.add(run)
        await s.flush()
        c = await add_comment(s, bob, run, ann, await social.access(s, bob, ann), "You're slow")
        await s.commit()
        out = {"boss": boss.id, "ann": ann.id, "bob": bob.id, "cat": cat.id, "run": run.id,
               "comment": c.id}  # fmt: skip
    await engine.dispose()
    return out


def test_reports_from_here_and_from_other_servers_and_what_admins_do(web, monkeypatch):
    import re

    import anyio

    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.federation import fetch, outbox

    ids = anyio.run(_seed_reports)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    sent, uncommented = [], []

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity, sender_id))

    async def uncomment(cid):
        uncommented.append(cid)

    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    monkeypatch.setattr(jobs, "enqueue_uncomment", uncomment)
    base = get_settings().public_url

    def csrf(url="/settings"):
        return web.get(url).text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    # cat sees a Report link on bob's comment, and reports it
    login_as(web, ids["cat"])
    page = web.get(f"/activities/{ids['run']}").text
    assert f"/report?kind=comment&amp;id={ids['comment']}" in page
    form = web.get(f"/report?kind=comment&id={ids['comment']}").text
    assert "You&#39;re slow" in form and "Also send it" not in form  # bob is here
    r = web.post("/report", data={"csrf": csrf(), "kind": "comment",
                                  "item_id": ids["comment"], "reason": ""})  # fmt: skip
    assert r.status_code == 400 and "Say what" in r.text
    r = web.post("/report", data={"csrf": csrf(), "kind": "comment",
                                  "item_id": ids["comment"], "reason": "Rude to Ann"})  # fmt: skip
    assert "the admins will look at it" in r.text

    # the admin is told, and sees it in the queue; others don't get the queue
    assert web.get("/admin/reports").status_code == 404
    login_as(web, ids["boss"])
    assert "sent a report" in web.get("/notifications").text
    q = web.get("/admin/reports").text
    assert "@mod_bob@" in q and "Rude to Ann" in q and "from @mod_cat" in q
    rid = re.search(r"/admin/reports/(\d+)/remove", q).group(1)
    assert web.post(f"/admin/reports/{rid}/remove", data={"csrf": csrf("/admin/reports")},
                    follow_redirects=False).status_code == 303  # fmt: skip
    assert uncommented == [ids["comment"]]
    assert "You&#39;re slow" not in web.get(f"/activities/{ids['run']}").text
    assert "Removed 1 comment" in web.get("/admin/reports?state=resolved").text
    assert "resolved a report about @mod_bob" in web.get("/admin/audit").text

    # another server reports ann's run (a Flag, signed by that server): only ours counts
    flag = {"id": "https://far.example/flags/1", "type": "Flag", "actor": far.uri,
            "content": "Spam link in the notes",
            "object": [f"{base}/users/mod_ann", f"{base}/activities/{ids['run']}",
                       "https://far.example/users/rita/statuses/9"]}  # fmt: skip
    assert far.post(web, "/inbox", flag).status_code == 202
    assert far.post(web, "/inbox", flag).status_code == 202  # a repeat: ignored
    q = web.get("/admin/reports").text
    assert q.count("Spam link in the notes") == 1 and "far.example (their server" in q
    assert "Ann&#39;s 10k" in q

    # a report about someone elsewhere, sent on to their server without the reporter's name
    follow = {"id": "https://far.example/f/m1", "type": "Follow", "actor": far.uri,
              "object": f"{base}/users/mod_cat"}  # fmt: skip
    assert far.post(web, "/inbox", follow).status_code == 202
    sent.clear()
    login_as(web, ids["cat"])
    actor_id = re.search(r"/report\?actor=(\d+)", web.get("/@rita@far.example").text).group(1)
    assert "Also send it to far.example" in web.get(f"/report?actor={actor_id}").text
    web.post("/report", data={"csrf": csrf(), "actor": actor_id, "reason": "Harassing me",
                              "forward": "true"})  # fmt: skip
    inbox, activity, sender = sent.pop()
    assert inbox == "https://far.example/inbox" and sender == 0
    assert activity["type"] == "Flag" and activity["object"] == [far.uri]
    assert activity["actor"] == f"{base}/actor" and "mod_cat" not in str(activity)

    # a delivery from "0" is signed by the server itself
    signed = []

    async def post_activity(inbox, activity, signer):
        signed.append(signer("POST", inbox, "far.example", b"{}")["Signature"])
        return 202

    monkeypatch.setattr(fetch, "post_activity", post_activity)

    async def deliver():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            await outbox.deliver_now(db, inbox, activity, 0)
        await engine.dispose()

    anyio.run(deliver)
    assert f'keyId="{base}/actor#main-key"' in signed[0]

    # the admin suspends rita: her follow goes, what she sends is dropped, nobody can follow
    login_as(web, ids["boss"])
    q = web.get("/admin/reports").text
    assert "Block far.example" in q
    rid = re.search(r"/admin/reports/(\d+)/suspend", q).group(1)
    web.post(f"/admin/reports/{rid}/suspend", data={"csrf": csrf("/admin/reports")})
    assert web.get("/users/mod_cat/followers").json()["totalItems"] == 0
    again = {**follow, "id": "https://far.example/f/m2"}
    assert far.post(web, "/inbox", again).status_code == 202
    assert web.get("/users/mod_cat/followers").json()["totalItems"] == 0
    assert "suspended this account" in web.get("/@rita@far.example").text
    assert 'value="far.example"' in web.get("/admin/blocks?domain=far.example").text
    # and lifts it
    done = web.get("/admin/reports?state=resolved").text
    rid = re.search(r"/admin/reports/(\d+)/unsuspend", done).group(1)
    web.post(f"/admin/reports/{rid}/unsuspend", data={"csrf": csrf("/admin/reports")})
    assert far.post(web, "/inbox", {**follow, "id": "https://far.example/f/m3"}).status_code == 202
    assert web.get("/users/mod_cat/followers").json()["totalItems"] == 1

    # a day's worth of reports is the limit
    login_as(web, ids["cat"])
    for i in range(25):
        r = web.post("/report", data={"csrf": csrf(), "actor": actor_id, "reason": f"again {i}"})
    assert r.status_code == 400 and "a lot of reports" in r.text


async def _seed_two_devices():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        u = await make_user(s, "two_devices")
        await s.commit()
        out = u.id
    await engine.dispose()
    return out


def test_sign_out_everywhere_ends_copied_sessions_too(web):
    import anyio

    uid = anyio.run(_seed_two_devices)
    login_as(web, uid)  # this cookie stands for every copy of the session, anywhere
    page = web.get("/settings").text
    assert "Sign out everywhere" in page
    token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post("/auth/logout-everywhere", data={"csrf": token}, follow_redirects=False)
    assert r.status_code in (302, 303)
    login_as(web, uid)  # the same (copied) cookie again: no longer good
    r = web.get("/settings", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/auth/login"
    # a new sign-in carries the new epoch, and works
    web.cookies.clear()
    web.cookies.set("fedisport_session", session_cookie(uid, epoch=1))
    assert web.get("/settings").status_code == 200


def test_links_from_other_servers_are_https_only():
    from fedisport.db.models import Actor
    from fedisport.federation import lookup

    a = Actor(uri="https://far.example/users/x", data={"url": "javascript:alert(1)"})
    assert lookup.profile_url(a) == "https://far.example/users/x"
    a.data = {"url": [{"href": "https://far.example/@x"}]}
    assert lookup.profile_url(a) == "https://far.example/@x"
    assert lookup.web_url("data:text/html,hi") is None


def test_people_get_a_page_for_errors_and_machines_keep_json(web):
    import anyio

    uid = anyio.run(_seed_404)
    html = {"Accept": "text/html,application/xhtml+xml"}
    r = web.get("/activities/999999999", headers=html)
    assert r.status_code == 404 and "text/html" in r.headers["content-type"]
    assert "Not here" in r.text and "may have been deleted" in r.text and "Sign in" in r.text
    r = web.get("/activities/999999999")  # a script or another server: unchanged
    assert r.status_code == 404 and r.headers["content-type"].startswith("application/json")
    r = web.get("/activities/not-a-number/gear", headers=html, follow_redirects=False)
    assert r.status_code in (303, 400, 404)
    login_as(web, uid)
    r = web.get("/activities/999999999", headers={**html, "Referer": "http://testserver/you"})
    assert "your feed" in r.text and 'href="/you">Go back' in r.text
    assert web.get("/settings", headers=html, follow_redirects=False).status_code == 200
    r = web.get("/report?actor=abc", headers=html)  # a broken link: a word for a number
    assert r.status_code == 400 and "That didn" in r.text


async def _seed_404():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        u = await make_user(s, "lost_runner")
        await s.commit()
        out = u.id
    await engine.dispose()
    return out


async def _seed_blocking():
    """bk_ann has a public run with comments from bk_bob and bk_cat; bob follows ann."""
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import Activity
    from fedisport.domain import social
    from fedisport.domain.interactions import add_comment

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        ann, bob, cat = [await make_user(s, n) for n in ("bk_ann", "bk_bob", "bk_cat")]
        for u in (ann, bob, cat):
            u.profile_mode = "open"
        runs = {}
        for who in (ann, cat):
            a = Activity(user_id=who.id, source="manual", sport="run", title=f"{who.username} run",
                         start_time=datetime(2026, 11, 25, 7, tzinfo=UTC), elapsed_s=3000,
                         moving_s=3000, distance_m=10000, visibility="public",
                         comment_policy="everyone")  # fmt: skip
            s.add(a)
            await s.flush()
            runs[who.username] = a.id
        run = await s.get(Activity, runs["bk_ann"])
        await social.follow(s, bob, ann)
        await add_comment(s, bob, run, ann, await social.access(s, bob, ann), "Bob was here")
        await add_comment(s, cat, run, ann, await social.access(s, cat, ann), "Cat was here")
        await s.commit()
        out = {"ann": ann.id, "bob": bob.id, "cat": cat.id, "run": runs["bk_ann"],
               "cat_run": runs["bk_cat"],
               "bob_actor": (await social.local_actor(s, bob)).id,
               "ann_actor": (await social.local_actor(s, ann)).id}  # fmt: skip
    await engine.dispose()
    return out


def test_blocking_and_muting(web, monkeypatch):
    import re

    import anyio

    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.federation import fetch

    ids = anyio.run(_seed_blocking)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    sent = []

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity, sender_id))

    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    base = get_settings().public_url

    def csrf():
        return web.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    def act(actor_id, action):
        return web.post(f"/people/{actor_id}/{action}", data={"csrf": csrf()},
                        follow_redirects=False)  # fmt: skip

    # ann blocks bob, from his profile's More menu
    login_as(web, ids["ann"])
    assert f"/people/{ids['bob_actor']}/block" in web.get("/@bk_bob").text
    assert act(ids["bob_actor"], "block").status_code == 303
    assert "You blocked @bk_bob" in web.get("/@bk_bob").text
    assert web.get("/users/bk_ann/followers").json()["totalItems"] == 0  # bob's follow: gone
    page = web.get(f"/activities/{ids['run']}").text
    assert "Bob was here" not in page and "Cat was here" in page  # hidden for everyone
    blocked = web.get("/settings").text
    assert "bk_bob" in blocked and "Unblock" in blocked

    # bob can't see ann, follow her, like or comment
    login_as(web, ids["bob"])
    assert web.get("/@bk_ann").status_code == 404
    assert web.get(f"/activities/{ids['run']}").status_code == 404
    assert web.post("/@bk_ann/follow", data={"csrf": csrf()}).status_code in (400, 404)
    assert f"/activities/{ids['run']}" not in web.get("/everyone").text
    login_as(web, ids["cat"])
    assert "Bob was here" not in web.get(f"/activities/{ids['run']}").text

    # cat mutes ann: her activities and comments go from cat's view; ann can still look
    act(ids["ann_actor"], "mute")
    assert f"/activities/{ids['run']}" not in web.get("/everyone").text
    login_as(web, ids["ann"])
    assert web.get(f"/activities/{ids['cat_run']}").status_code == 200
    token = web.get(f"/activities/{ids['cat_run']}").text.split('name="csrf" value="', 1)[1]
    token = token.split('"', 1)[0]
    web.post(f"/activities/{ids['cat_run']}/comments", data={"csrf": token, "body": "Nice!"})
    web.post(f"/activities/{ids['cat_run']}/like", data={"csrf": token})
    login_as(web, ids["cat"])
    notes = web.get("/notifications").text
    assert "bk_ann" not in notes  # a muted account can't notify
    assert "Nice!" not in web.get(f"/activities/{ids['cat_run']}").text
    assert act(ids["ann_actor"], "lift").status_code == 303
    assert "Nice!" in web.get(f"/activities/{ids['cat_run']}").text

    # someone elsewhere: rita follows ann; ann blocks her; her server is told
    follow = {"id": "https://far.example/f/bk1", "type": "Follow", "actor": far.uri,
              "object": f"{base}/users/bk_ann"}  # fmt: skip
    assert far.post(web, "/inbox", follow).status_code == 202
    login_as(web, ids["ann"])
    rita = re.search(r"/people/(\d+)/block", web.get("/@rita@far.example").text).group(1)
    sent.clear()
    act(rita, "block")
    kinds = [a["type"] for _, a, _ in sent]
    assert "Block" in kinds and sent[-1][1]["object"] == far.uri
    assert web.get("/users/bk_ann/followers").json()["totalItems"] == 0
    sent.clear()
    assert far.post(web, "/inbox", {**follow, "id": "https://far.example/f/bk2"}).status_code == 202
    assert sent and sent[-1][1]["type"] == "Reject"
    reply = {"id": "https://far.example/users/rita/notes/bk", "type": "Create", "actor": far.uri,
             "object": {"id": "https://far.example/users/rita/notes/bk", "type": "Note",
                        "attributedTo": far.uri, "content": "<p>Rita reply</p>",
                        "inReplyTo": f"{base}/activities/{ids['run']}",
                        "to": ["https://www.w3.org/ns/activitystreams#Public"]}}  # fmt: skip
    assert far.post(web, "/inbox", reply).status_code == 202
    assert "Rita reply" not in web.get(f"/activities/{ids['run']}").text
    sent.clear()
    act(rita, "lift")
    assert sent and sent[-1][1]["type"] == "Undo" and sent[-1][1]["object"]["type"] == "Block"

    # rita's server says she blocked cat: follows between them end
    to_cat = {**follow, "id": "https://far.example/f/bk3", "object": f"{base}/users/bk_cat"}
    assert far.post(web, "/inbox", to_cat).status_code == 202
    assert web.get("/users/bk_cat/followers").json()["totalItems"] == 1
    block = {"id": "https://far.example/b/1", "type": "Block", "actor": far.uri,
             "object": f"{base}/users/bk_cat"}  # fmt: skip
    assert far.post(web, "/inbox", block).status_code == 202
    assert web.get("/users/bk_cat/followers").json()["totalItems"] == 0


class _MailingKeycloak(_FakeKeycloak):
    """A Keycloak that can send email."""

    async def create_account(self, username, email, redirect_uri):
        from fedisport.auth.idp_admin import NewAccount

        self.created.append((username, email, redirect_uri))
        return NewAccount(f"kc-{username}", None, True)


async def _seed_signup_admin():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        boss = await make_user(s, "join_boss")
        boss.is_admin = True
        await s.commit()
        out = boss.id
    await engine.dispose()
    return out


def test_joining_without_an_invite_when_the_admin_allows_it(web, monkeypatch):
    import re

    import anyio

    from fedisport.domain import signups
    from fedisport.web import admin as admin_routes
    from fedisport.web import signup as signup_routes

    kc = _MailingKeycloak()
    for mod in (admin_routes, signup_routes):
        monkeypatch.setattr(mod, "get_idp_admin", lambda: kc)
    signups.PER_ADDRESS.reset()
    signups.EVERYONE.reset()
    from fedisport.domain import pow

    pow.reset()
    boss = anyio.run(_seed_signup_admin)

    def csrf(url="/join"):
        return web.get(url).text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    def join(**data):
        """What the browser does: take the page's puzzle, solve it, send the form."""
        page = web.get("/join").text
        fields = dict(re.findall(r'name="(csrf|pow_salt|pow_challenge|pow_signature)" '
                                 r'value="([^"]*)"', page))  # fmt: skip
        return web.post("/join", data={**fields, "pow_number": _solve(page), **data},
                        follow_redirects=False)  # fmt: skip

    def site(mode):
        login_as(web, boss)
        web.post("/admin/site", data={"csrf": csrf("/admin/site"), "name": "Fedisport",
                                      "signups": "invite", "invites_per_user": 5,
                                      "invite_days": 14, "default_profile_mode": "approval",
                                      "registrations": mode})  # fmt: skip
        web.cookies.clear()

    try:
        # by invitation (the default): no Join, and the form is refused
        web.cookies.clear()
        assert "/join" not in web.get("/").text
        assert "Joining is by invitation" in web.get("/join").text
        r = join(**{"handle": "newbie", "email": "n@x.example"})
        assert r.status_code == 404

        # with approval: ask, wait, and an admin approves; the email goes out then
        site("approval")
        assert "Ask to join" in web.get("/").text
        r = join(**{"handle": "hopeful", "reason": "",
                                    "email": "h@x.example"})  # fmt: skip
        assert r.status_code == 400 and "a little about yourself" in r.text
        r = join(**{"handle": "hopeful",
                                    "email": "h@x.example", "reason": "I run a lot"})  # fmt: skip
        assert "on the list" in r.text and kc.created == []
        assert "is taken" in web.get("/join/handle?handle=hopeful").text  # held while waiting
        login_as(web, boss)
        page = web.get("/admin/users").text
        assert "@hopeful" in page and "I run a lot" in page
        assert re.search(r'title="Admin: [1-9][0-9]* waiting', page)  # shown everywhere
        rid = re.search(r"/admin/signups/(\d+)/approve", page).group(1)
        web.post(f"/admin/signups/{rid}/approve", data={"csrf": csrf("/admin/users")},
                 follow_redirects=False)  # fmt: skip
        assert kc.created[-1][:2] == ("hopeful", "h@x.example")
        assert "/invite/" in kc.created[-1][2]  # the email link leads to the welcome page
        assert "emailed them a link" in web.get("/admin/users").text
        assert "approved the sign-up of" in web.get("/admin/audit").text

        # a bot fills in the hidden field: nothing happens, and it isn't told
        site("open")
        join(**{"handle": "botty", "email": "b@x.example",
                                "website": "http://spam.example"})  # fmt: skip
        assert all(c[0] != "botty" for c in kc.created)

        # open: the account at once, checked by the email link
        signups.PER_ADDRESS.reset()  # (every try counts against the address, failed ones too)
        r = join(**{"handle": "quick", "email": "q@x.example"})
        assert "sent an email to <strong>q@x.example" in r.text
        assert kc.created[-1][0] == "quick"
        r = join(**{"handle": "quick", "email": "q2@x.example"})
        assert r.status_code == 400 and "taken" in r.text

        # three an hour from one address
        for n in range(3):
            r = join(**{"handle": f"many{n}",
                                        "email": f"m{n}@x.example"})  # fmt: skip
        assert r.status_code == 400 and "Try again in an hour" in r.text

        # without email, open sign-up can't work: the account made is removed again
        signups.PER_ADDRESS.reset()
        plain = _FakeKeycloak()
        monkeypatch.setattr(signup_routes, "get_idp_admin", lambda: plain)
        r = join(**{"handle": "nomail", "email": "x@x.example"})
        assert r.status_code == 400 and "send email right now" in r.text
        assert plain.deleted == ["kc-nomail"]
    finally:
        site("invite")


def _solve(page: str) -> str:
    import hashlib
    import html
    import json
    import re

    m = re.search(r'data-pow="([^"]*)"', page)
    if not m:
        return ""
    p = json.loads(html.unescape(m.group(1)))
    for n in range(p["maxnumber"] + 1):
        if hashlib.sha256(f"{p['salt']}{n}".encode()).hexdigest() == p["challenge"]:
            return str(n)
    return ""


def test_proof_of_work_puzzles_are_signed_single_use_and_get_harder_when_busy():
    import hashlib

    from fedisport.domain import pow

    pow.reset()
    now = 1_800_000_000.0
    p = pow.challenge(now)

    def digest(i):
        return hashlib.sha256(f"{p['salt']}{i}".encode()).hexdigest()

    n = next(i for i in range(p["maxnumber"] + 1) if digest(i) == p["challenge"])
    assert not pow.verify(p["salt"], str(n + 1), p["challenge"], p["signature"], now)  # wrong
    assert not pow.verify(p["salt"], str(n), p["challenge"], "0" * 64, now)  # not ours
    assert not pow.verify(p["salt"], str(n), p["challenge"], p["signature"], now + 601)  # late
    assert pow.verify(p["salt"], str(n), p["challenge"], p["signature"], now)
    assert not pow.verify(p["salt"], str(n), p["challenge"], p["signature"], now)  # again
    base = pow.difficulty(now)
    pow._recent.extend([now] * 25)
    assert pow.difficulty(now) == base * 4
    assert pow.difficulty(now + 4000) == base  # an hour later, back to normal
    pow.reset()


def test_an_invited_account_finishes_signing_up_without_the_code(web):
    """They set their password from the email, or got a one-time password, and sign in
    somewhere else: the welcome page knows their invite from the account itself."""
    import anyio

    from fedisport.auth import oidc

    async def seed():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from fedisport.config import get_settings
        from fedisport.db.models import Invite

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            await make_user(s, "first_one")  # (so the newcomer isn't the first, an admin)
            code = oidc.new_invite_code()
            s.add(Invite(code_hash=oidc.hash_code(code), handle="far_device",
                         email="f@x.example", idp_subject="kc-far-device",
                         expires_at=__import__("datetime").datetime(2099, 1, 1,
                         tzinfo=__import__("datetime").UTC)))  # fmt: skip
            await s.commit()
        await engine.dispose()

    anyio.run(seed)
    web.cookies.clear()
    web.cookies.set("fedisport_session", _session_with({"pending": {
        "iss": "https://idp.test", "sub": "kc-far-device", "name": "Far Device",
        "suggested": "far_device", "handle": "far_device"}}))  # fmt: skip
    page = web.get("/welcome").text
    assert "Invite code" not in page
    token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post("/welcome", data={"csrf": token, "invite": "", "display_name": "Far Device",
                                   "accept_terms": "yes", "accept_rules": "yes",
                                   "heart_rate": "no"}, follow_redirects=False)  # fmt: skip
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert web.get("/@far_device").status_code == 200


def test_a_deleted_account_tells_other_servers_and_its_handle_stays_retired(web, monkeypatch):
    import anyio

    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.domain import admin as admin_domain
    from fedisport.federation import fetch, outbox
    from fedisport.web import account as account_routes

    async def seed():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            await make_user(s, "stays_here")
            u = await make_user(s, "leaves_now")
            u.profile_mode = "open"
            await s.commit()
            out = u.id
        await engine.dispose()
        return out

    uid = anyio.run(seed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    monkeypatch.setattr(account_routes, "get_idp_admin", lambda: _FakeKeycloak())
    sent = []

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity, sender_id))

    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    base = get_settings().public_url
    follow = {"id": "https://far.example/f/bye", "type": "Follow", "actor": far.uri,
              "object": f"{base}/users/leaves_now"}  # fmt: skip
    assert far.post(web, "/inbox", follow).status_code == 202
    sent.clear()

    login_as(web, uid)
    token = web.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post("/settings/delete", data={"csrf": token, "confirm": "@leaves_now"},
                 follow_redirects=False)  # fmt: skip
    assert r.headers["location"] == "/goodbye"

    # one signed Delete of the account, to every server we know
    deletes = [(i, a, sid) for i, a, sid in sent if a["type"] == "Delete"]
    assert any(i == "https://far.example/inbox" for i, _, _ in deletes)
    inbox, activity, sender = deletes[0]
    assert activity["actor"] == activity["object"] == f"{base}/users/leaves_now"
    assert sender < 0  # signed as the person who left, with their kept key
    signed = []

    async def post_activity(inbox, activity, signer):
        signed.append(signer("POST", inbox, "far.example", b"{}")["Signature"])
        return 202

    monkeypatch.setattr(fetch, "post_activity", post_activity)

    async def deliver():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            await outbox.deliver_now(db, inbox, activity, sender)
        await engine.dispose()

    anyio.run(deliver)
    assert f'keyId="{base}/users/leaves_now#main-key"' in signed[0]

    # the old address says it's gone; the handle can't be had again
    web.cookies.clear()
    r = web.get("/users/leaves_now", headers={"Accept": "application/activity+json"})
    assert r.status_code == 410 and r.json()["type"] == "Tombstone"

    async def handle_free():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine)() as db:
            why = await admin_domain.handle_problem(db, "leaves_now")
        await engine.dispose()
        return why

    assert anyio.run(handle_free) == "That handle isn't available"


def test_map_pictures_go_with_their_activity(test_db_url):
    from fedisport import storage
    from fedisport.domain.activities import forget_map_pictures

    storage.put("federated-maps/424242-abc-1.png", b"png")
    storage.put("federated-maps/424242-def-2.png", b"png")
    storage.put("federated-maps/4242420-abc-1.png", b"png")  # another activity's
    forget_map_pictures([424242])
    assert not storage.exists("federated-maps/424242-abc-1.png")
    assert not storage.exists("federated-maps/424242-def-2.png")
    assert storage.exists("federated-maps/4242420-abc-1.png")
    storage.delete("federated-maps/4242420-abc-1.png")


class _Hub:
    """A pretend api.joinfedisport.org, for httpx."""

    def __init__(self):
        self.calls, self.state, self.listed, self.proof = [], None, False, None
        self.updates = [
            {
                "version": "9.1.0",
                "urgent": True,
                "type": "major",
                "releaseNotes": "https://github.com/oculos/fedisport/releases/9.1.0",
            }
        ]

    def __call__(self, request):
        import json as _json

        import httpx

        self.calls.append((request.method, request.url.path, dict(request.headers)))
        path = request.url.path
        if path == "/update-check":
            assert set(request.url.params) == {"version"}  # nothing else about us
            return httpx.Response(200, json={"updatesAvailable": self.updates})
        if path == "/v1/instances" and request.method == "POST":
            body = _json.loads(request.content)
            self.proof, self.listed, self.state = body["proof"], body["listed"], "pending"
            self.email = body["contact_email"]
            return httpx.Response(200, json={"state": "pending", "secret": "s3cret-from-hub"})
        if path.startswith("/v1/instances/"):
            if request.headers.get("authorization") != "Bearer s3cret-from-hub" or not self.state:
                return httpx.Response(404)
            if request.method == "GET":
                return httpx.Response(200, json={"state": self.state, "listed": self.listed})
            if request.method == "PATCH":
                self.listed = _json.loads(request.content)["listed"]
                return httpx.Response(200, json={"listed": self.listed})
            if request.method == "DELETE":
                self.state = None
                return httpx.Response(204)
        return httpx.Response(404)


async def _seed_network_admin():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        boss = await make_user(s, "net_boss")
        boss.is_admin = True
        await s.commit()
        out = boss.id
    await engine.dispose()
    return out


def test_the_update_check_and_joining_the_fedisport_network(web, monkeypatch):
    import anyio
    import httpx

    from fedisport import jobs
    from fedisport.domain import network

    hub = _Hub()
    monkeypatch.setattr(network, "_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(hub), headers={"User-Agent": "Fedisport"}))  # fmt: skip
    boss = anyio.run(_seed_network_admin)

    # the daily check: only our version goes, and admins see what's new
    anyio.run(jobs.network_check)
    method, path, headers = hub.calls[0]
    assert path == "/update-check" and headers["user-agent"] == "Fedisport"
    login_as(web, boss)
    page = web.get("/admin/site").text
    assert "Fedisport 9.1.0 is out, with a security fix" in page
    assert "Join the network" in page

    def csrf():
        return web.get("/admin/site").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    # joining needs the consent tick
    web.post("/admin/network/join", data={"csrf": csrf(), "email": "me@x.example"},
             follow_redirects=False)  # fmt: skip
    assert "Tick the box" in web.get("/admin/site").text and hub.state is None
    web.post("/admin/network/join", data={"csrf": csrf(), "email": "me@x.example",
                                          "listed": "true", "consent": "true"},
             follow_redirects=False)  # fmt: skip
    assert hub.state == "pending" and hub.listed and len(hub.proof) >= 32
    assert web.get("/.well-known/fedisport-hub").status_code == 404  # proven: no longer served
    assert "open the link emailed to" in web.get("/admin/site").text

    # the owner opens the email link; the page notices
    hub.state = "joined"
    page = web.get("/admin/site").text
    assert "This server is in the network" in page and "joinfedisport.org" in page
    patches = sum(1 for m, p, _ in hub.calls if m == "PATCH")
    web.post("/admin/site", data={"csrf": csrf(), "name": "Fedisport", "signups": "invite",
                                  "invites_per_user": 5, "invite_days": 14,
                                  "default_profile_mode": "approval",
                                  "registrations": "invite"})  # fmt: skip
    assert sum(1 for m, p, _ in hub.calls if m == "PATCH") == patches + 1  # the hub re-reads
    web.post("/admin/network/listing", data={"csrf": csrf(), "listed": "false"})
    assert hub.listed is False
    web.post("/admin/network/leave", data={"csrf": csrf()})
    assert hub.state is None and "Join the network" in web.get("/admin/site").text
    assert "left the Fedisport network" in web.get("/admin/audit").text

    # the proof is served only while joining
    async def set_proof(value):
        from sqlalchemy import update
        from sqlalchemy.ext.asyncio import create_async_engine

        from fedisport.config import get_settings
        from fedisport.db.models import InstanceSettings

        engine = create_async_engine(get_settings().database_url)
        async with engine.begin() as c:
            await c.execute(update(InstanceSettings).values(hub_proof=value, update_latest=None))
        await engine.dispose()

    anyio.run(set_proof, "proof-token-0123456789-abcdefghij")
    assert web.get("/.well-known/fedisport-hub").text == "proof-token-0123456789-abcdefghij"
    anyio.run(set_proof, None)

    # NodeInfo says whether people can join (the public list reads it)
    info = web.get("/nodeinfo/2.1").json()
    assert info["openRegistrations"] is False and info["metadata"]["registrations"] == "invite"


def test_many_block_suggestions_can_be_ticked_together(web, monkeypatch):
    import json as _json
    import re

    import anyio

    from fedisport.federation import fetch

    async def seed():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from fedisport.config import get_settings

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            boss = await make_user(s, "bulk_boss")
            boss.is_admin = True
            await s.commit()
            out = boss.id
        await engine.dispose()
        return out

    boss = anyio.run(seed)
    served = [{"domain": f"spam{i}.example", "severity": "suspend" if i % 2 else "silence",
               "comment": ""} for i in range(6)]  # fmt: skip

    async def get_text(url, accept, max_bytes=None):
        return _json.dumps(served).encode(), "application/json"

    monkeypatch.setattr(fetch, "get_text", get_text)
    login_as(web, boss)

    def csrf():
        return web.get("/admin/blocks").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    try:
        web.post("/admin/blocks/sources", data={"csrf": csrf(), "url": "biglist.example",
                                                "mode": "review"})  # fmt: skip
        page = web.get("/admin/blocks").text
        assert "Block selected" in page and page.count('name="ids"') == 6
        ids = re.findall(r'name="ids" value="(\d+)" data-severity="suspend"', page)
        assert len(ids) == 3  # the suspends, as the "suspends" pick would tick them
        r = web.post("/admin/blocks/suggestions/selected",
                     data={"csrf": csrf(), "action": "apply", "ids": ids},
                     follow_redirects=False)  # fmt: skip
        assert r.status_code == 303
        page = web.get("/admin/blocks").text
        assert "3 blocked" in page and page.count('name="ids"') == 3
        none = web.post("/admin/blocks/suggestions/selected",
                        data={"csrf": csrf(), "action": "apply"},
                        follow_redirects=False)  # fmt: skip
        assert none.status_code == 303 and "Tick the servers" in web.get("/admin/blocks").text

        # trusting the list afterwards applies what it still has waiting
        sid = re.search(r"/admin/blocks/sources/(\d+)/sync", page).group(1)
        web.post(f"/admin/blocks/sources/{sid}/auto", data={"csrf": csrf()},
                 follow_redirects=False)  # fmt: skip
        page = web.get("/admin/blocks").text
        assert "3 waiting blocked" in page and 'name="ids"' not in page
        assert all(f"spam{i}.example" in page for i in range(6))
    finally:
        anyio.run(_clear_blocks)
        from fedisport.domain import blocks

        blocks.invalidate()


def test_after_an_upgrade_a_listed_server_tells_the_hub_once(monkeypatch):
    import anyio

    from fedisport import jobs
    from fedisport.domain import network

    calls = []

    async def told(db, site):
        calls.append(site.id)

    async def checked(db, site):
        calls.append("update check")

    monkeypatch.setattr(network, "settings_changed", told)
    monkeypatch.setattr(network, "check_updates", checked)
    monkeypatch.setattr(jobs, "_hub_told", False)
    anyio.run(jobs.network_after_start)
    anyio.run(jobs.network_after_start)
    assert len(calls) == 2 and calls[0] == "update check"  # once each


async def test_garmin_history_downloads_get_no_default_gear(db):
    from datetime import timedelta

    from fedisport.db.models import Gear
    from fedisport.domain.ingest import accept_upload, process_source_file

    from .conftest import straight_line, to_gpx

    user = await make_user(db, "historian")
    db.add(Gear(user_id=user.id, type="shoes", name="Today's shoes", default_for_sports=["run"]))
    await db.flush()
    old = await accept_upload(db, user.id, "garmin-1.gpx", to_gpx(straight_line(101)),
                              import_meta={"source": "garmin", "title": "2014 run"})  # fmt: skip
    a = await process_source_file(db, old.source_file.id)
    assert await a.awaitable_attrs.gear == []  # history: not today's shoes
    later = straight_line(120)
    for x in later:  # another run, a day later (same start would be the same activity)
        x.time += timedelta(days=1)
    new = await accept_upload(db, user.id, "today.gpx", to_gpx(later))
    b = await process_source_file(db, new.source_file.id)
    assert [g.name for g in await b.awaitable_attrs.gear] == ["Today's shoes"]


def test_deliveries_keep_trying_for_days_but_not_for_final_answers(monkeypatch):
    from types import SimpleNamespace

    import anyio
    import pytest

    from fedisport import jobs
    from fedisport.federation import fetch, outbox

    def decide(n):
        job = SimpleNamespace(attempts=n)
        return jobs.DELIVERY_RETRY.get_retry_decision(exception=Exception(), job=job)

    attempts = 0
    while decide(attempts) is not None:
        attempts += 1
    assert attempts == len(jobs.DELIVERY_WAITS_S)
    assert 2.5 * 86400 < sum(jobs.DELIVERY_WAITS_S) < 3.5 * 86400  # about three days

    def refusing(status):
        async def deliver_now(db, inbox, activity, sender_id):
            raise fetch.DeliveryRefused(status, f"x answered {status}")

        return deliver_now

    for status in (404, 410, 401):  # final: logged, not retried
        monkeypatch.setattr(outbox, "deliver_now", refusing(status))
        anyio.run(lambda: jobs.deliver.func("https://x.example/inbox", {"type": "Like"}, 1))
    for status in (429, 500, 503):  # may change: raised, so tried again later
        monkeypatch.setattr(outbox, "deliver_now", refusing(status))
        with pytest.raises(fetch.DeliveryRefused):
            anyio.run(lambda: jobs.deliver.func("https://x.example/inbox", {"type": "Like"}, 1))


def test_the_owner_turns_the_temperature_off_in_settings(web):
    import anyio

    async def seed():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from fedisport.config import get_settings

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            u = await make_user(s, "thermo_owner")
            await s.commit()
            out = u.id
        await engine.dispose()
        return out

    async def shown(uid):
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from fedisport.config import get_settings
        from fedisport.db.models import User

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine)() as s:
            out = (await s.get(User, uid)).show_temperature
        await engine.dispose()
        return out

    uid = anyio.run(seed)
    login_as(web, uid)
    page = web.get("/settings").text
    assert 'id="temperature"' in page and anyio.run(shown, uid) is True  # on by default
    csrf = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post("/settings/temperature", data={"csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303 and anyio.run(shown, uid) is False
    web.post("/settings/temperature", data={"csrf": csrf, "show": "yes"})
    assert anyio.run(shown, uid) is True


def test_edits_reach_those_who_boosted_liked_or_commented(web, monkeypatch):
    """Like Mastodon: an edit (or a deletion) goes to followers' servers and to the servers
    of everyone who boosted, liked or commented, with the Note's `updated`, without which
    Mastodon drops an edit. A new photo is an edit."""
    import anyio

    from fedisport import db as dbmod
    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.db.models import Activity, Boost
    from fedisport.federation import fetch, notes

    from .conftest import make_jpeg

    ids = anyio.run(_seed_fed)
    far = _FarServer()
    monkeypatch.setattr(fetch, "get_json", far.get_json)
    sent, synced = [], []

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity))

    async def queued(*args):
        synced.append(args[0])

    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    monkeypatch.setattr(jobs, "enqueue_welcome", queued)
    base = get_settings().public_url
    follow = {"id": "https://far.example/f/ed", "type": "Follow", "actor": far.uri,
              "object": f"{base}/users/fed_open"}  # fmt: skip
    far.post(web, "/inbox", follow)  # rita follows; max on masto.example doesn't
    acts = anyio.run(_activities_for, ids["fed_open"])
    note = f"{base}/activities/{acts['pub']}"

    async def sync(change=None):
        async with dbmod.get_sessionmaker()() as s:
            if change:
                a = await s.get(Activity, acts["pub"])
                for k, v in change.items():
                    setattr(a, k, v)
            r = await notes.sync(s, acts["pub"])
            await s.commit()
            return r

    async def boosts():
        from sqlalchemy import func as _func
        from sqlalchemy import select as _select

        async with dbmod.get_sessionmaker()() as s:
            return await s.scalar(_select(_func.count(Boost.id)))

    assert anyio.run(sync) == "Create"
    assert "updated" not in sent.pop()[1]["object"]  # not edited: no "Edited" mark

    masto = {"key": _masto_key(), "key_id": far.masto["publicKey"]["id"]}
    boost = {"id": "https://masto.example/users/max/statuses/1/activity", "type": "Announce",
             "actor": far.masto["id"], "object": note,
             "to": ["https://www.w3.org/ns/activitystreams#Public"]}  # fmt: skip
    assert far.post(web, "/inbox", boost, **masto).status_code == 202
    assert far.post(web, "/inbox", boost, **masto).status_code == 202  # once is enough
    assert anyio.run(boosts) == 1
    sent.clear()

    assert anyio.run(sync, {"title": "Fedrun renamed"}) == "Update"
    to = {inbox: act for inbox, act in sent}
    assert set(to) == {"https://far.example/inbox", "https://masto.example/users/max/inbox"}
    edited = to["https://masto.example/users/max/inbox"]["object"]
    assert edited["workout"]["name"] == "Fedrun renamed" and edited["updated"] > edited["published"]
    fetched = web.get(f"/activities/{acts['pub']}", headers={"Accept": "application/activity+json"})
    assert fetched.json()["updated"] == edited["updated"]  # a fetch says the same

    # a new photo is an edit: the activity is synced again
    synced.clear()
    monkeypatch.setattr(jobs, "enqueue_sync", queued)
    login_as(web, ids["fed_open"])
    r = web.post(f"/activities/{acts['pub']}/photos", data={"csrf": _token(web)},
                 files={"photos": ("p.jpg", make_jpeg(), "image/jpeg")})  # fmt: skip
    assert r.status_code == 200 and synced == [acts["pub"]]  # back on the edit page

    undo = {"id": boost["id"] + "#undo", "type": "Undo", "actor": far.masto["id"], "object": boost}
    assert far.post(web, "/inbox", undo, **masto).status_code == 202
    assert anyio.run(boosts) == 0
    sent.clear()
    assert anyio.run(sync, {"title": "Fedrun again"}) == "Update"
    assert [inbox for inbox, _ in sent] == ["https://far.example/inbox"]


# --- skiing ---------------------------------------------------------------------------


def test_garmin_ski_export_and_the_owner_can_change_the_sport(web):
    import anyio

    from .conftest import straight_line, to_gpx

    async def seed():
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from fedisport.config import get_settings
        from fedisport.domain.ingest import accept_upload, process_source_file

        engine = create_async_engine(get_settings().database_url)
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            u = await make_user(s, "skier")
            down = to_gpx(straight_line(101, ele=lambda i: 900 - 3 * i), "resort_skiing")
            up = await accept_upload(s, u.id, "day.gpx", down)
            a = await process_source_file(s, up.source_file.id)
            await s.commit()
            ids = u.id, a.id
        await engine.dispose()
        return ids

    uid, aid = anyio.run(seed)
    login_as(web, uid)
    page = web.get(f"/activities/{aid}").text
    assert "Alpine ski" in page
    edit = web.get(f"/activities/{aid}/edit").text
    assert 'name="sport"' in edit and 'value="strength"' not in edit  # sports with a distance
    form = {"csrf": edit.split('name="csrf" value="', 1)[1].split('"', 1)[0],
            "title": "Day", "visibility": "private"}  # fmt: skip
    assert web.post(f"/activities/{aid}/edit", data={**form, "sport": "ski"}).status_code == 200
    page = web.get(f"/activities/{aid}").text
    assert "Cross-country ski" in page
    web.post(f"/activities/{aid}/edit", data={**form, "sport": "strength"})  # not offered
    assert "Cross-country ski" in web.get(f"/activities/{aid}").text


def test_photos_on_the_edit_page_come_back_alone(web):
    """Adding a photo from the edit page (htmx) answers with the Photos card, so what was
    typed above it isn't lost to a new page; without JS the forms still post."""
    import re

    import anyio

    from .conftest import make_jpeg

    owner = anyio.run(_seed_profile, "keeper", "open")
    login_as(web, owner)
    aid = re.search(r'href="/activities/(\d+)" class="feed-card">.*?Shared run',
                    web.get("/you").text, re.S).group(1)  # fmt: skip
    edit = web.get(f"/activities/{aid}/edit").text
    assert f'action="/activities/{aid}/photos"' in edit  # works without JS too
    assert 'hx-select="#photos"' in edit and 'hx-encoding="multipart/form-data"' in edit
    csrf = edit.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post(
        f"/activities/{aid}/photos",
        data={"csrf": csrf},
        files=[("photos", ("p.jpg", make_jpeg()))],
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200 and 'id="photos"' in r.text
    photo = re.search(r"/photos/(\d+)/thumb.webp", r.text).group(1)
    assert f'hx-post="/photos/{photo}/delete"' in r.text
    web.cookies.clear()


def test_a_sign_in_sent_back_with_an_error_gets_a_page_not_a_crash(web, monkeypatch):
    from authlib.integrations.starlette_client import OAuth

    from fedisport.auth import oidc

    stand_in = OAuth()
    stand_in.register("idp", client_id="x", client_secret="y",
                      authorize_url="https://idp.invalid/auth",
                      access_token_url="https://idp.invalid/token")  # fmt: skip
    monkeypatch.setattr(oidc, "oauth", stand_in)
    r = web.get("/auth/callback?error=access_denied&state=nothing-we-sent",
                follow_redirects=False)  # fmt: skip
    assert r.status_code == 400 and "Signing in didn" in r.text
    r = web.get("/auth/callback?error=x&kc_action_status=cancelled", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings#sign-in"


def test_a_changed_profile_is_sent_to_followers_servers(web, monkeypatch):
    """An Update of the Person goes to each server where someone follows (once per shared
    inbox), carrying the new picture; nothing for a private profile or a pending follow."""
    import anyio

    from fedisport import jobs
    from fedisport.config import get_settings
    from fedisport.db import get_sessionmaker
    from fedisport.db.models import Actor, Follow, User
    from fedisport.domain import social

    owner = anyio.run(_seed_profile, "repainter", "open")
    hidden = anyio.run(_seed_profile, "hermit", "private")

    async def followers():
        async with get_sessionmaker()() as s:
            mine = await social.local_actor(s, await s.get(User, owner))
            theirs = await social.local_actor(s, await s.get(User, hidden))
            for i, (state, who) in enumerate(
                [("accepted", mine), ("accepted", mine), ("pending", mine), ("accepted", theirs)]
            ):
                host = f"https://pf{i % 2}.example"
                far = Actor(
                    uri=f"{host}/users/u{i}",
                    username=f"u{i}",
                    domain=f"pf{i % 2}.example",
                    inbox=f"{host}/u{i}/inbox",
                    shared_inbox=None if i == 3 else f"{host}/inbox",
                )
                s.add(far)
                await s.flush()
                s.add(Follow(follower_id=far.id, followed_id=who.id, state=state))
            u = await s.get(User, owner)
            u.display_name, u.avatar_key, u.avatar_version = "New Name", f"{owner}/avatar-7.webp", 7
            await s.commit()

    anyio.run(followers)
    sent = []

    async def capture(inbox, activity, sender_id):
        sent.append((inbox, activity, sender_id))

    monkeypatch.setattr(jobs, "enqueue_delivery", capture)
    anyio.run(lambda: jobs.profile_update(user_id=owner))
    base = get_settings().public_url
    assert sorted(i for i, _, _ in sent) == [
        "https://pf0.example/inbox",
        "https://pf1.example/inbox",
    ]
    _, update, sender = sent[0]
    assert sender == owner and update["type"] == "Update"
    assert update["actor"] == update["object"]["id"] == f"{base}/users/repainter"
    assert update["object"]["type"] == "Person" and update["object"]["name"] == "New Name"
    assert update["object"]["icon"]["url"] == f"{base}/@repainter/avatar.webp?v=7"
    assert "@context" not in update["object"] and "#Public" in update["to"][0]

    sent.clear()
    anyio.run(lambda: jobs.profile_update(user_id=hidden))
    assert sent == []  # a private profile doesn't exist to other servers


def test_saving_the_profile_queues_an_update_only_when_it_changed(web, monkeypatch):
    import anyio

    from fedisport import jobs

    uid = anyio.run(_seed_profile, "renamer", "open")
    queued = []

    async def capture(user_id):
        queued.append(user_id)

    monkeypatch.setattr(jobs, "enqueue_profile_update", capture)
    login_as(web, uid)
    csrf = web.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    form = {"csrf": csrf, "display_name": "Renamed", "profile_mode": "open", "timezone": "UTC"}
    assert web.post("/settings/profile", data=form, follow_redirects=False).status_code == 303
    assert queued == [uid]
    web.post("/settings/profile", data=form, follow_redirects=False)  # nothing new
    assert queued == [uid]
    web.cookies.clear()


def test_everyone_who_liked_an_activity_can_be_listed(web):
    import re

    import anyio

    from fedisport.db import get_sessionmaker
    from fedisport.db.models import Activity, Actor, Like

    owner = anyio.run(_seed_profile, "popular", "open")

    async def five_likes():
        async with get_sessionmaker()() as s:
            a = await s.scalar(
                __import__("sqlalchemy")
                .select(Activity)
                .where(Activity.user_id == owner, Activity.title == "Shared run")
            )
            for i in range(5):
                far = Actor(
                    uri=f"https://likes.example/users/fan{i}",
                    username=f"fan{i}",
                    domain="likes.example",
                    inbox=f"https://likes.example/users/fan{i}/inbox",
                    display_name=f"Fan Number{i}",
                )
                s.add(far)
                await s.flush()
                s.add(Like(activity_id=a.id, actor_id=far.id))
            await s.commit()
            return a.id

    aid = anyio.run(five_likes)
    login_as(web, owner)
    page = web.get(f"/activities/{aid}").text
    summary = re.search(r'<summary class="like-line">([^<]+)</summary>', page).group(1)
    assert "and 2 others liked this" in summary
    listed = re.search(r'<ul class="likers-list".*?</ul>', page, re.S).group(0)
    assert all(f"Fan Number{i}" in listed for i in range(5))
    assert "@fan4@likes.example" in listed
    web.cookies.clear()
