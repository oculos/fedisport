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
            select(func.ST_NPoints(Activity.route_public)).where(Activity.id == activity.id)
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

    web.cookies.set("fedisport_session", session_cookie(open_uid))
    r = web.get("/@openrunner")
    assert "Secret run" in r.text and "Edit profile" in r.text  # the owner sees everything
    web.cookies.clear()


def test_signed_in_theme_is_stored_on_the_user(web):
    import anyio

    uid = anyio.run(_seed_profile, "themer", "open")
    web.cookies.set("fedisport_session", session_cookie(uid))
    page = web.get("/settings")
    assert page.status_code == 200 and "Route privacy" in page.text
    csrf = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
    r = web.post(
        "/prefs/theme", data={"csrf": csrf, "theme": "light"}, headers={"X-Fedisport-JS": "1"}
    )
    assert r.status_code == 204 and "set-cookie" not in r.headers  # saved on the account
    assert 'data-theme="light"' in web.get("/settings").text
    web.cookies.clear()
