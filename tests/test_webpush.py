"""Web Push (domain/webpush.py) and the home-screen app (web/push.py): the encryption
against RFC 8291's own example, the VAPID signature, and a device that turns
notifications on, gets one, and is forgotten when its push service says it's gone."""

import base64
import json
import os

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .test_db import anyio_backend, login_as, make_user, test_db_url, web  # noqa: F401

needs_db = pytest.mark.skipif(
    not os.environ.get("FEDISPORT_TEST_DATABASE_URL"), reason="set FEDISPORT_TEST_DATABASE_URL"
)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def raw(key) -> bytes:
    return key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def private(d_b64: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(unb64(d_b64), "big"), ec.SECP256R1())


def decrypt(body: bytes, ua_key: ec.EllipticCurvePrivateKey, auth: bytes) -> bytes:
    """What the browser does, written from RFC 8291 with cryptography's own HKDF (so not
    the code under test)."""
    salt, idlen = body[:16], body[20]
    as_raw, ct = body[21 : 21 + idlen], body[21 + idlen :]
    shared = ua_key.exchange(
        ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_raw)
    )
    info = b"WebPush: info\x00" + raw(ua_key.public_key()) + as_raw
    ikm = HKDF(hashes.SHA256(), 32, salt=auth, info=info).derive(shared)
    cek = HKDF(hashes.SHA256(), 16, salt=salt, info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(hashes.SHA256(), 12, salt=salt, info=b"Content-Encoding: nonce\x00").derive(ikm)
    plain = AESGCM(cek).decrypt(nonce, ct, None)
    assert plain.endswith(b"\x02")  # the last (only) record
    return plain[:-1]


def test_encryption_matches_rfc_8291s_example():
    from fedisport.domain import webpush

    ua = private("q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94")
    assert b64(raw(ua.public_key())) == (
        "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
    )
    body = webpush.encrypt(
        b"When I grow up, I want to be a watermelon",
        b64(raw(ua.public_key())),
        "BTBZMqHH6r4Tts7J_aSIgg",
        salt=unb64("DGv6ra1nlYgDCS1FRnbzlw"),
        server_key=private("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"),
    )
    assert b64(body) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAm"
        "S6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj"
        "_Qulcy4a-fN"
    )


def test_encryption_round_trip_and_limits():
    from fedisport.domain import webpush

    ua = ec.generate_private_key(ec.SECP256R1())
    auth = os.urandom(16)
    body = webpush.encrypt(b'{"title":"hi"}', b64(raw(ua.public_key())), b64(auth))
    assert decrypt(body, ua, auth) == b'{"title":"hi"}'
    with pytest.raises(webpush.PushError):
        webpush.encrypt(b"x" * 4096, b64(raw(ua.public_key())), b64(auth))
    with pytest.raises(webpush.PushError):
        webpush.encrypt(b"x", b64(raw(ua.public_key())), b64(b"short"))


def test_vapid_header_is_a_jwt_for_the_push_service():
    from fedisport.domain import webpush

    key = ec.generate_private_key(ec.SECP256R1())
    header = webpush.vapid_header(key, "https://web.push.apple.com/QGuQyavXutnMH/abc", now=1000)
    t, k = header.removeprefix("vapid t=").split(", k=")
    assert unb64(k) == raw(key.public_key())
    head, claims, sig = t.split(".")
    assert json.loads(unb64(head)) == {"typ": "JWT", "alg": "ES256"}
    c = json.loads(unb64(claims))
    assert c["aud"] == "https://web.push.apple.com" and c["exp"] == 1000 + 12 * 3600
    assert c["sub"].startswith("http")
    r, s = unb64(sig)[:32], unb64(sig)[32:]
    der = encode_dss_signature(int.from_bytes(r, "big"), int.from_bytes(s, "big"))
    key.public_key().verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))


def test_what_a_push_says():
    from fedisport.domain import webpush

    m = webpush.message_for("like", "Ana", "Morning run", None, 7, None, "/@ana")
    assert (m.title, m.body, m.url) == ("Ana", "liked Morning run", "/activities/7")
    m = webpush.message_for("comment", "Ana", "Ride", "  nice\n one ", 7, None, "/@ana")
    assert (m.title, m.body, m.url) == (
        "Ana commented on Ride",
        "nice one",
        "/activities/7#comments",
    )
    m = webpush.message_for("follow", "Bo", None, None, None, None, "/@bo")
    assert (m.title, m.body, m.url) == ("Bo", "started following you", "/@bo")
    m = webpush.message_for("report", "Bo", None, None, None, None, "/@bo")
    assert m.url == "/admin/reports"


def _run(fn, *args):
    import anyio

    from fedisport import db as dbmod

    async def go():
        async with dbmod.get_sessionmaker()() as s, s.begin():
            return await fn(s, *args)

    return anyio.run(go)


def _csrf(client) -> str:
    return client.get("/settings").text.split('name="csrf" value="', 1)[1].split('"', 1)[0]


@needs_db
def test_the_app_installs_and_a_device_gets_notifications(web, monkeypatch):  # noqa: F811
    from sqlalchemy import func, select

    from fedisport import jobs
    from fedisport.db.models import Notification, PushSubscription
    from fedisport.domain import interactions, webpush
    from fedisport.federation import fetch

    # the home-screen app: a manifest with icons, and the worker at the root
    m = web.get("/manifest.webmanifest")
    assert m.status_code == 200 and m.headers["content-type"].startswith(
        "application/manifest+json"
    )
    app = m.json()
    assert app["display"] == "standalone" and app["start_url"] == "/"
    for icon in app["icons"]:
        r = web.get(icon["src"])
        assert r.status_code == 200 and r.headers["content-type"] == "image/png", icon
    assert any(i.get("purpose") == "maskable" for i in app["icons"])
    sw = web.get("/sw.js")
    assert sw.status_code == 200 and "showNotification" in sw.text
    assert sw.headers["cache-control"] == "no-cache"
    assert 'rel="manifest"' in web.get("/").text

    async def seed(s):
        a = await make_user(s, "push_ana")
        b = await make_user(s, "push_bo")
        return a.id, b.id

    ana, bo = _run(seed)
    queued = []

    async def enqueue_push(uid):
        queued.append(uid)

    monkeypatch.setattr(jobs, "enqueue_push", enqueue_push)

    # Ana's phone turns them on
    login_as(web, ana)
    page = web.get("/settings")
    assert 'id="push"' in page.text
    key = page.text.split('id="push" data-key="', 1)[1].split('"', 1)[0]
    assert len(unb64(key)) == 65  # an uncompressed P-256 point
    ua = ec.generate_private_key(ec.SECP256R1())
    auth = os.urandom(16)
    endpoint = "https://push.example/send/abc123"
    form = {"csrf": _csrf(web), "endpoint": endpoint, "p256dh": b64(raw(ua.public_key())),
            "auth": b64(auth)}  # fmt: skip
    assert web.post("/push/subscribe", data=form).status_code == 204
    assert web.post("/push/subscribe", data=form).status_code == 204  # again: still one
    assert "1 device gets your notifications" in web.get("/settings").text
    bad = web.post("/push/subscribe", data={**form, "endpoint": "http://push.example/x"})
    assert bad.status_code == 422
    assert web.post("/push/subscribe", data={**form, "csrf": "nope"}).status_code == 403

    # Bo follows her: the push is queued only once that's committed
    async def follow():
        import anyio

        from fedisport import db as dbmod
        from fedisport.db.models import User

        async with dbmod.get_sessionmaker()() as s:
            async with s.begin():
                await interactions.notify(s, ana, "follow", await s.get(User, bo))
                await anyio.sleep(0.05)
                assert queued == []  # not before the commit
            await anyio.sleep(0.05)

    import anyio

    anyio.run(follow)
    assert queued == [ana]

    sent = []

    async def once(method, url, headers, body, max_bytes=None):
        sent.append((url, headers, body))
        return 201, {}, b""

    monkeypatch.setattr(fetch, "_once", once)
    assert _run(webpush.push_pending, ana) == 1
    url, headers, body = sent[0]
    assert url == endpoint
    assert headers["Content-Encoding"] == "aes128gcm" and headers["Authorization"].startswith(
        "vapid t="
    )
    assert unb64(headers["Authorization"].split(", k=")[1]) == unb64(key)  # the page's key
    got = json.loads(decrypt(body, ua, auth))
    assert got["title"] == "Push_Bo" and got["body"] == "started following you"
    assert got["url"] == "/@push_bo" and got["unread"] == 1
    assert _run(webpush.push_pending, ana) == 0  # each notification once

    async def unpushed(s):
        return await s.scalar(
            select(func.count(Notification.id)).where(
                Notification.user_id == ana, Notification.pushed_at.is_(None)
            )
        )

    assert _run(unpushed) == 0

    # a test from Settings; then the push service says the subscription is gone
    assert (
        web.post("/push/test", data={"csrf": _csrf(web), "endpoint": endpoint}).status_code == 204
    )

    async def gone(method, url, headers, body, max_bytes=None):
        return 410, {}, b""

    monkeypatch.setattr(fetch, "_once", gone)
    r = web.post("/push/test", data={"csrf": _csrf(web), "endpoint": endpoint})
    assert r.status_code == 422

    async def count(s):
        return await s.scalar(select(func.count(PushSubscription.id)))

    assert _run(count) == 0

    # turning off on the device forgets it too
    assert web.post("/push/subscribe", data={**form, "csrf": _csrf(web)}).status_code == 204
    r = web.post("/push/unsubscribe", data={"csrf": _csrf(web), "endpoint": endpoint})
    assert r.status_code == 204 and _run(count) == 0


@needs_db
def test_no_push_is_queued_for_a_rolled_back_notification(web, monkeypatch):  # noqa: F811
    import anyio

    from fedisport import db as dbmod
    from fedisport import jobs
    from fedisport.db.models import PushSubscription, User
    from fedisport.domain import interactions

    queued = []

    async def enqueue_push(uid):
        queued.append(uid)

    monkeypatch.setattr(jobs, "enqueue_push", enqueue_push)

    async def go():
        async with dbmod.get_sessionmaker()() as s:
            async with s.begin():
                a, b = await make_user(s, "rb_ana"), await make_user(s, "rb_bo")
                s.add(PushSubscription(user_id=a.id, endpoint="https://push.example/rb",
                                       p256dh="x", auth="y"))  # fmt: skip
            ids = a.id, b.id
            try:
                async with s.begin():
                    await interactions.notify(s, ids[0], "follow", await s.get(User, ids[1]))
                    raise RuntimeError("the request failed")
            except RuntimeError:
                pass
            await anyio.sleep(0.05)
            assert queued == []
            async with s.begin():  # a later commit of the same session doesn't send it
                pass
            await anyio.sleep(0.05)
            assert queued == []
            async with s.begin():
                await interactions.notify(s, ids[0], "follow", await s.get(User, ids[1]))
            await anyio.sleep(0.05)
            assert queued == [ids[0]]

    anyio.run(go)


@needs_db
def test_people_choose_what_goes_to_their_devices(web, monkeypatch):  # noqa: F811
    from datetime import UTC, datetime

    from sqlalchemy import select

    from fedisport import jobs
    from fedisport.db.models import (
        Activity,
        Actor,
        Notification,
        PushSubscription,
        RemoteActivity,
        User,
    )
    from fedisport.domain import interactions, social, webpush
    from fedisport.federation import fetch, remote

    async def nothing(uid):
        pass

    monkeypatch.setattr(jobs, "enqueue_push", nothing)
    sent = []

    async def once(method, url, headers, body, max_bytes=None):
        sent.append(body)
        return 201, {}, b""

    monkeypatch.setattr(fetch, "_once", once)
    uas = {}

    async def seed(s):
        ids = {}
        for name in ("ch_ana", "ch_bo"):
            u = await make_user(s, name)
            ua = ec.generate_private_key(ec.SECP256R1())
            auth = os.urandom(16)
            s.add(PushSubscription(user_id=u.id, endpoint=f"https://push.example/{name}",
                                   p256dh=b64(raw(ua.public_key())), auth=b64(auth)))  # fmt: skip
            uas[u.id] = (ua, auth)
            ids[name] = u.id
        await s.get(User, ids["ch_ana"])
        (await s.get(User, ids["ch_ana"])).profile_mode = "approval"
        return ids["ch_ana"], ids["ch_bo"]

    ana, bo = _run(seed)

    def pushed(uid) -> list[dict]:
        out = []
        for body in sent:
            try:
                out.append(json.loads(decrypt(body, *uas[uid])))
            except Exception:  # noqa: BLE001, S112 (someone else's)
                continue
        sent.clear()
        return out

    async def kinds(s, uid):
        rows = await s.scalars(select(Notification.kind).where(Notification.user_id == uid))
        return sorted(rows.all())

    # a follow request is news, pushed; once answered, it's gone from Notifications
    async def ask(s):
        await social.follow(s, await s.get(User, bo), await s.get(User, ana))

    _run(ask)
    assert _run(kinds, ana) == ["follow_request"]
    _run(webpush.push_pending, ana)
    [p] = pushed(ana)
    assert p["body"] == "asked to follow you" and p["url"] == "/follows?tab=requests"

    async def answer(s):
        owner = await s.get(User, ana)
        await social.accept(s, owner, (await social.local_actor(s, await s.get(User, bo))).id)

    _run(answer)
    assert _run(kinds, ana) == []

    # the defaults, in Settings; Ana turns likes off (admins-only Reports isn't shown)
    login_as(web, ana)
    page = web.get("/settings").text
    assert "New activities from people you follow" in page and ">Reports<" not in page
    on = [c.name for c in webpush.CATEGORIES if c.default and c.name not in ("likes", "reports")]
    r = web.post(
        "/settings/notifications", data={"csrf": _csrf(web), "on": on}, follow_redirects=False
    )
    assert r.status_code == 303

    async def post_run(s, title):
        a = Activity(user_id=ana, source="manual", sport="run", title=title,
                     start_time=datetime.now(UTC), elapsed_s=600, moving_s=600,
                     visibility="followers")  # fmt: skip
        s.add(a)
        await s.flush()
        return a.id

    run = _run(post_run, "Evening run")

    async def like(s):
        a = await s.get(Activity, run)
        await interactions.toggle_like(s, await s.get(User, bo), a, await s.get(User, ana))

    _run(like)
    assert _run(webpush.push_pending, ana) == 0 and pushed(ana) == []  # in the list, not pushed
    assert _run(kinds, ana) == ["like"]

    # new activities from people you follow: off unless asked for, and once each
    assert _run(interactions.tell_followers, run) == 0
    login_as(web, bo)
    r = web.post("/settings/notifications",
                 data={"csrf": _csrf(web), "on": ["following_activity"]},
                 follow_redirects=False)  # fmt: skip
    assert r.status_code == 303
    assert _run(interactions.tell_followers, run) == 0  # already looked at: not news twice
    second = _run(post_run, "Second run")
    assert _run(interactions.tell_followers, second) == 1
    assert _run(interactions.tell_followers, second) == 0
    _run(webpush.push_pending, bo)
    [p] = pushed(bo)
    assert p["title"] == "Ch_Ana has a new activity" and p["body"] == "Second run"
    assert "has a new activity" in web.get("/notifications").text

    # and from someone elsewhere that Bo follows
    async def far(s):
        sender = Actor(uri="https://far.example/users/zed", inbox="https://far.example/inbox",
                       username="zed", domain="far.example")  # fmt: skip
        s.add(sender)
        await s.flush()
        ra = RemoteActivity(actor_id=sender.id, ap_id="https://far.example/w/1",
                            visibility="followers", sport="ride", title="Gravel",
                            start_time=datetime.now(UTC))  # fmt: skip
        s.add(ra)
        await s.flush()
        await remote._tell(s, ra, sender, [await s.get(User, bo), await s.get(User, ana)])
        return ra.id

    ra = _run(far)

    async def about(s, uid):
        return (
            await s.scalars(
                select(Notification.remote_activity_id).where(
                    Notification.user_id == uid, Notification.kind == "activity",
                    Notification.remote_activity_id.is_not(None),
                )
            )
        ).all()  # fmt: skip

    assert _run(about, bo) == [ra] and _run(about, ana) == []  # Ana didn't ask

    # Ana's own activity sent in by a connected service
    async def came_in(s):
        await interactions.notify_self(s, ana, "own_activity", activity_id=run)

    _run(came_in)
    _run(webpush.push_pending, ana)
    [p] = pushed(ana)
    assert p["title"] == "Your new activity is in" and p["url"] == f"/activities/{run}"
    login_as(web, ana)
    assert "came in from a connected service" in web.get("/notifications").text
