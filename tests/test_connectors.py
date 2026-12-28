"""Connectors (domain/connectors.py, docs/admin/connectors.md), end to end through the web:
an admin adds one, someone links it, the connector reports the link and delivers."""

import base64
import json
import os
import re
from datetime import UTC, datetime

import pytest

from .test_db import anyio_backend, login_as, make_user, test_db_url, web  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.environ.get("FEDISPORT_TEST_DATABASE_URL"), reason="set FEDISPORT_TEST_DATABASE_URL"
)

DESCRIPTOR = "https://bridge.example/connectors/example"
KEY_ID = "https://bridge.example/connectors/example#key"


def _key():
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    return key, pem.decode()


def _descriptor(pem: str) -> dict:
    return {
        "type": "fedisport-connector",
        "version": 1,
        "source": "example",
        "name": "Example Sync",
        "key_id": KEY_ID,
        "public_key_pem": pem,
        "link_url": "https://bridge.example/connectors/example/link",
        "unlink_url": "https://bridge.example/connectors/example/unlink",
    }


def _signed_post(client, key, path: str, doc: dict, key_id: str = KEY_ID):
    from fedisport.federation import lookup
    from fedisport.federation.signing import signer_for

    body = json.dumps(doc).encode()
    host = lookup.our_host()
    headers = signer_for(key, key_id)("POST", f"https://{host}{path}", host, body)
    headers["Content-Type"] = "application/json"
    return client.post(path, content=body, headers=headers)


def _run(fn, *args):
    import anyio

    from fedisport import db as dbmod

    async def go():
        async with dbmod.get_sessionmaker()() as s, s.begin():
            return await fn(s, *args)

    return anyio.run(go)


def _csrf(client, page: str = "/settings") -> str:
    return client.get(page).text.split('name="csrf" value="', 1)[1].split('"', 1)[0]


def test_a_connector_links_people_and_sends_activities_in(web, monkeypatch):  # noqa: F811
    from sqlalchemy import select

    from fedisport import jobs
    from fedisport.db.models import Activity, ConnectorLink, Notification, SourceFile
    from fedisport.domain import connectors
    from fedisport.domain.ingest import process_source_file
    from fedisport.federation import fetch

    from .conftest import straight_line, to_gpx

    key, pem = _key()

    async def get_json(url, accept=None, signer=None):
        assert url == DESCRIPTOR
        return _descriptor(pem), url

    monkeypatch.setattr(fetch, "get_json", get_json)
    queued = []

    async def q(name, *a):
        queued.append((name, *a))

    monkeypatch.setattr(jobs, "enqueue_connector_unlink", lambda u, t: q("unlink", u, t))
    monkeypatch.setattr(jobs, "enqueue_upload", lambda sid: q("upload", sid))
    monkeypatch.setattr(jobs, "enqueue_sync", lambda aid: q("sync", aid))
    monkeypatch.setattr(jobs, "enqueue_analyze", lambda: q("analyze"))

    async def seed(s):
        boss = await make_user(s, "conn_boss")
        boss.is_admin = True
        rider = await make_user(s, "conn_rider")
        return boss.id, rider.id

    boss, rider = _run(seed)

    # the admin adds it; nobody sees anything before
    login_as(web, rider)
    r = web.get("/settings")
    assert 'id="connectors"' not in r.text
    assert r.headers["content-security-policy"].endswith("form-action 'self'")
    login_as(web, boss)
    r = web.post(
        "/admin/connectors", data={"csrf": _csrf(web, "/admin/connectors"), "url": DESCRIPTOR}
    )
    assert r.status_code == 200 and "Example Sync" in r.text
    assert connectors.fingerprint(pem) in r.text

    # someone links it: a pending link, and off to the connector with a signed ticket
    login_as(web, rider)
    r = web.get("/settings")
    assert "Connect Example Sync" in r.text
    # the Connect form ends in a redirect to the connector: the page allows exactly that
    assert r.headers["content-security-policy"].endswith(
        "form-action 'self' https://bridge.example"
    )
    r = web.post(
        "/settings/connectors/example/connect",
        data={"csrf": _csrf(web), "visibility": "public", "shares": "map"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith("https://bridge.example/connectors/example/link?ticket=")
    instance_pem = web.get("/actor").json()["publicKey"]["publicKeyPem"]
    ticket = connectors.read_ticket(loc.split("ticket=", 1)[1], instance_pem)
    token = ticket["link"]
    assert ticket["connector"] == DESCRIPTOR and ticket["return"].endswith("#connectors")
    assert "conn_rider" not in json.dumps(ticket)  # the connector never learns the handle

    # not active yet: deliveries wait
    run = {
        "link": token,
        "id": "a1",
        "summary": {
            "sport": "ride",
            "title": "Typed-in ride",
            "start": "2026-12-20T08:00:00Z",
            "duration_s": 3600,
            "distance_m": 30000,
            "device": "Bike computer",
        },
    }
    assert _signed_post(web, key, "/connectors/example/activities", run).status_code == 409

    # only the connector's key counts
    other, _ = _key()
    path = f"/connectors/example/links/{token}"
    assert _signed_post(web, other, path, {"state": "active"}).status_code == 401
    assert (
        _signed_post(web, key, path, {"state": "active"}, key_id="https://x.example/k").status_code
        == 401
    )
    assert _signed_post(web, key, path, {"state": "active"}).json() == {"state": "active"}
    assert "Connected. New activities come in by themselves" in web.get("/settings").text

    # a summary only: a manual entry, shared as chosen, via the connector
    assert _signed_post(web, key, "/connectors/example/activities", run).json() == {
        "status": "accepted"
    }
    assert _signed_post(web, key, "/connectors/example/activities", run).json() == {
        "status": "duplicate"
    }

    async def typed(s):
        a = await s.scalar(
            select(Activity).where(Activity.user_id == rider, Activity.title == "Typed-in ride")
        )
        return a.id, a.visibility, a.shares, a.sport, a.extra, a.distance_m

    aid, vis, shares, sport, extra, dist = _run(typed)
    assert (vis, shares, sport, dist) == ("public", "map", "ride", 30000)
    assert extra == {"via": "Example Sync", "device": "Bike computer"}
    assert ("sync", aid) in queued
    assert "via Example Sync · Bike computer" in web.get(f"/activities/{aid}").text

    # a file: queued like an upload, and made with the connector's title
    gpx = to_gpx(straight_line(200))
    ride = {
        "link": token,
        "id": "a2",
        "file": {"name": "a2.gpx", "data": base64.b64encode(gpx).decode()},
        "summary": {"title": "Morning loop", "device": "Watch"},
    }
    assert _signed_post(web, key, "/connectors/example/activities", ride).json() == {
        "status": "accepted"
    }
    sid = next(x[1] for x in queued if x[0] == "upload")

    async def process(s):
        a = await process_source_file(s, sid)
        return a.title, a.visibility, a.extra

    assert _run(process) == ("Morning loop", "public", {"via": "Example Sync", "device": "Watch"})
    ride["id"] = "a2-again"  # the same file under another id is still the same file
    assert _signed_post(web, key, "/connectors/example/activities", ride).json() == {
        "status": "duplicate"
    }
    bad = {**ride, "id": "a3", "file": {"name": "x.fit", "data": "not base64!"}}
    assert _signed_post(web, key, "/connectors/example/activities", bad).status_code == 422

    # paused at the connector's end: they're told, and deliveries wait
    r = _signed_post(web, key, path, {"state": "paused", "reason": "Sharing is off there"})
    assert r.json() == {"state": "paused"}
    assert "Paused: Sharing is off there" in web.get("/settings").text
    run["id"] = "a4"
    assert _signed_post(web, key, "/connectors/example/activities", run).status_code == 409

    async def notes(s):
        return await s.scalar(
            select(Notification.id).where(
                Notification.user_id == rider, Notification.kind == "connector"
            )
        )

    assert _run(notes)
    assert "paused or ended your connection" in web.get("/notifications").text

    # they disconnect: the link ends, the connector is told, and later sends are refused
    web.post("/settings/connectors/example/disconnect", data={"csrf": _csrf(web)})
    assert ("unlink", "https://bridge.example/connectors/example/unlink", token) in queued
    assert _signed_post(web, key, "/connectors/example/activities", run).status_code == 410
    assert _signed_post(web, key, path, {"state": "active"}).status_code == 410
    assert _signed_post(web, key, path, {"state": "ended"}).json() == {"state": "ended"}
    assert "Connect Example Sync" in web.get("/settings").text  # a new link is possible

    # what was sent stays theirs
    async def kept(s):
        return (
            await s.scalar(select(SourceFile.status).where(SourceFile.id == sid)),
            await s.get(Activity, aid) is not None,
        )

    assert _run(kept) == ("parsed", True)

    # a link left pending too long is forgotten
    login_as(web, rider)
    r = web.post(
        "/settings/connectors/example/connect", data={"csrf": _csrf(web)}, follow_redirects=False
    )
    stale = connectors.read_ticket(r.headers["location"].split("ticket=", 1)[1], instance_pem)

    async def age(s):
        link = await s.scalar(select(ConnectorLink).where(ConnectorLink.token == stale["link"]))
        link.created_at = datetime(2026, 1, 1, tzinfo=UTC)

    _run(age)
    stale_path = f"/connectors/example/links/{stale['link']}"
    assert _signed_post(web, key, stale_path, {"state": "active"}).status_code == 404

    # removing the connector unlinks whoever is linked
    r = web.post(
        "/settings/connectors/example/connect", data={"csrf": _csrf(web)}, follow_redirects=False
    )
    fresh = connectors.read_ticket(r.headers["location"].split("ticket=", 1)[1], instance_pem)
    _signed_post(web, key, f"/connectors/example/links/{fresh['link']}", {"state": "active"})
    login_as(web, boss)
    page = web.get("/admin/connectors").text
    cid = re.search(r'action="/admin/connectors/(\d+)/', page).group(1)
    r = web.post(
        f"/admin/connectors/{cid}/remove",
        data={"csrf": _csrf(web, "/admin/connectors"), "confirm": "1"},
    )
    assert r.status_code == 200
    assert ("unlink", "https://bridge.example/connectors/example/unlink", fresh["link"]) in queued
    assert _signed_post(web, key, "/connectors/example/activities", run).status_code == 404
    assert "added the connector" in web.get("/admin/audit").text


def test_descriptors_are_checked_before_anything_is_kept():
    from fedisport.domain import connectors

    _, pem = _key()
    good = _descriptor(pem)
    assert connectors.parse_descriptor(good, DESCRIPTOR)["source"] == "example"
    for broken in (
        {**good, "type": "something-else"},
        {**good, "version": 2},
        {**good, "source": "Not Valid"},
        {**good, "name": ""},
        {**good, "link_url": "http://bridge.example/link"},
        {**good, "unlink_url": "https://bridge.example:8443/unlink"},
        {**good, "public_key_pem": "nonsense"},
    ):
        with pytest.raises(connectors.ConnectorError):
            connectors.parse_descriptor(broken, DESCRIPTOR)
    with pytest.raises(connectors.ConnectorError, match="start and summary.duration_s"):
        connectors.parse_delivery({"link": "t", "id": "1", "summary": {"title": "x"}})
    d = connectors.parse_delivery(
        {
            "link": "t",
            "id": 7,
            "summary": {
                "sport": "kitesurf",
                "start": "2026-12-20T08:00:00+01:00",
                "duration_s": 60,
            },
        }
    )
    assert d.external_id == "7" and d.sport is None  # an unknown sport: the file decides


def test_deleting_an_account_tells_its_connectors(web, monkeypatch):  # noqa: F811
    import anyio
    from sqlalchemy import select

    from fedisport import db as dbmod
    from fedisport import jobs
    from fedisport.auth.idp_admin import NullAdmin
    from fedisport.db.models import Connector, ConnectorLink, User
    from fedisport.domain.account import delete_account

    queued = []

    async def q(u, t):
        queued.append((u, t))

    monkeypatch.setattr(jobs, "enqueue_connector_unlink", q)
    _, pem = _key()

    async def go():
        async with dbmod.get_sessionmaker()() as s, s.begin():
            u = await make_user(s, "conn_leaver")
            c = Connector(
                source="leaving",
                name="Leaving",
                descriptor_url="https://l.example/d",
                key_id="https://l.example/k",
                public_key_pem=pem,
                link_url="https://l.example/link",
                unlink_url="https://l.example/unlink",
            )
            s.add(c)
            await s.flush()
            s.add(
                ConnectorLink(
                    connector_id=c.id,
                    user_id=u.id,
                    token="tok-leaver",
                    state="active",
                    visibility="followers",
                    shares="both",
                )
            )
            s.add(
                ConnectorLink(
                    connector_id=c.id,
                    user_id=u.id,
                    token="tok-old",
                    state="ended",
                    visibility="followers",
                    shares="both",
                )
            )
            await s.flush()
            await delete_account(s, u, NullAdmin())
            assert await s.scalar(select(User.id).where(User.username == "conn_leaver")) is None
            await s.delete(c)

    anyio.run(go)
    assert queued == [("https://l.example/unlink", "tok-leaver")]  # not the ended one
