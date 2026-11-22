"""Profile pictures."""

import io

import anyio
import pytest
from PIL import Image

from .conftest import make_jpeg
from .test_db import ADMIN_URL, login_as, make_user, test_db_url, web  # noqa: F401, I001 - fixtures

pytestmark = [pytest.mark.skipif(not ADMIN_URL, reason="set FEDISPORT_TEST_DATABASE_URL")]


async def _user(username: str, mode: str = "open") -> int:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        u = await make_user(s, username)
        u.profile_mode = mode
        await s.commit()
        uid = u.id
    await engine.dispose()
    return uid


async def _avatar_key(uid: int):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from fedisport.config import get_settings
    from fedisport.db.models import User

    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(engine)() as s:
        key = (await s.get(User, uid)).avatar_key
    await engine.dispose()
    return key


def _csrf(web) -> str:  # noqa: F811
    page = web.get("/settings")
    return page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]


def _upload(web, data: bytes):  # noqa: F811
    return web.post(
        "/settings/avatar",
        data={"csrf": _csrf(web)},
        files={"picture": ("me.jpg", data, "image/jpeg")},
        follow_redirects=False,
    )


def test_avatar_upload_replace_remove(web):  # noqa: F811
    from fedisport import storage

    uid = anyio.run(_user, "pictured")
    login_as(web, uid)
    assert web.get("/@pictured/avatar.webp").status_code == 404  # none yet

    r = _upload(web, make_jpeg(800, 500, gps=True))
    assert r.status_code == 303 and "saved=profile" in r.headers["location"]
    first = anyio.run(_avatar_key, uid)
    profile = web.get("/@pictured").text
    assert "/@pictured/avatar.webp?v=1" in profile  # shown in place of the initial

    web.cookies.clear()  # an open profile: anyone sees the picture
    pic = web.get("/@pictured/avatar.webp?v=1")
    assert pic.status_code == 200 and pic.headers["content-type"] == "image/webp"
    img = Image.open(io.BytesIO(pic.content))
    assert img.size == (400, 400)  # cropped square
    assert not img.getexif() and "exif" not in img.info  # GPS and camera details gone
    assert b"GPS" not in pic.content

    login_as(web, uid)
    _upload(web, make_jpeg(300, 300, colour=(10, 120, 200)))
    second = anyio.run(_avatar_key, uid)
    assert second != first
    with pytest.raises(FileNotFoundError):
        storage.get(first)  # the old picture is deleted, not just unlinked from the user
    assert "?v=2" in web.get("/settings").text

    web.post("/settings/avatar/delete", data={"csrf": _csrf(web)}, follow_redirects=False)
    assert anyio.run(_avatar_key, uid) is None
    with pytest.raises(FileNotFoundError):
        storage.get(second)
    assert web.get("/@pictured/avatar.webp").status_code == 404


def test_avatar_rejects_non_images(web):  # noqa: F811
    uid = anyio.run(_user, "notapic")
    login_as(web, uid)
    r = _upload(web, b"%PDF-1.7 definitely not a picture")
    assert r.status_code == 303 and "saved" not in r.headers["location"]
    assert anyio.run(_avatar_key, uid) is None
    settings = web.get("/settings").text
    assert "isn&#39;t a photo we can read" in settings  # told why, on the settings page
    assert "isn&#39;t a photo" not in web.get("/settings").text  # shown once


def test_private_profile_picture_stays_private(web):  # noqa: F811
    uid = anyio.run(_user, "hermit", "private")
    other = anyio.run(_user, "neighbour")
    login_as(web, uid)
    _upload(web, make_jpeg())
    assert web.get("/@hermit/avatar.webp?v=1").status_code == 200
    assert "private" in web.get("/@hermit/avatar.webp?v=1").headers["cache-control"]
    login_as(web, other)
    assert web.get("/@hermit/avatar.webp?v=1").status_code == 404
    web.cookies.clear()
    assert web.get("/@hermit/avatar.webp?v=1").status_code == 404
