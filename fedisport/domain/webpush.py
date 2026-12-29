"""Web Push: notifications on people's phones and computers, also when Fedisport is closed.

A browser that allows it gives us a *subscription*: an https address at its maker's push
service (Apple, Google, Mozilla, Microsoft) and two keys. We POST each notification
there, encrypted to the browser's key (RFC 8291, aes128gcm), so the push service carries
it without being able to read it; and signed with this server's VAPID key (RFC 8292), so
only we can send to the subscription we were given.

The VAPID key is made once and kept in instance_settings, encrypted with the KEK. A
new key would silently orphan every subscription, so it is never rotated by itself.

No library: what's needed is ~60 lines over `cryptography`, which is here anyway.
"""

import base64
import json
import logging
import os
import struct
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.db.models import (
    Activity,
    Actor,
    Comment,
    InstanceSettings,
    Notification,
    PushSubscription,
    RemoteActivity,
    User,
)

log = logging.getLogger(__name__)

MAX_PER_USER = 10  # devices; the oldest goes when an eleventh is added
MAX_ENDPOINT = 1024
TTL_S = 24 * 3600  # a phone that is off for a day doesn't get yesterday's likes
FRESH_S = 3600  # notifications older than this are never pushed (a worker was down)
RECORD_SIZE = 4096
MAX_BODY = 180


class PushError(Exception):
    """Shown as is."""


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# --- the server's key ---------------------------------------------------------------


def _fernet() -> Fernet:
    return Fernet(get_settings().key_encryption_key.get_secret_value().encode())


async def vapid_key(db: AsyncSession) -> ec.EllipticCurvePrivateKey:
    """Made on first use, by whichever process gets there first: the others wait on the
    row and read that one. Not cached: every process must sign with the stored key, and
    reading it is cheap. The caller commits."""
    from fedisport.domain import admin

    site = await admin.site(db)
    if not site.vapid_private_key:
        new = ec.generate_private_key(ec.SECP256R1())
        pem = new.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        await db.execute(
            update(InstanceSettings)
            .where(InstanceSettings.id == site.id, InstanceSettings.vapid_private_key.is_(None))
            .values(vapid_private_key=_fernet().encrypt(pem).decode())
        )
        await db.refresh(site, ["vapid_private_key"])
    key = serialization.load_pem_private_key(
        _fernet().decrypt(site.vapid_private_key.encode()), password=None
    )
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise TypeError("the VAPID key is not EC")
    return key


def _raw_public(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


async def public_key(db: AsyncSession) -> str:
    """For the browser's subscribe call (applicationServerKey)."""
    return b64url(_raw_public((await vapid_key(db)).public_key()))


def vapid_header(key: ec.EllipticCurvePrivateKey, endpoint: str, now: float | None = None) -> str:
    parts = urlsplit(endpoint)
    claims = {
        "aud": f"{parts.scheme}://{parts.netloc}",
        "exp": int((now or time.time()) + 12 * 3600),
        "sub": get_settings().public_url,  # RFC 8292: a mailto: or https: contact
    }
    signing_input = (
        b64url(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
        + "."
        + b64url(json.dumps(claims, separators=(",", ":")).encode())
    )
    der = key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    jwt = signing_input + "." + b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={jwt}, k={b64url(_raw_public(key.public_key()))}"


# --- encryption (RFC 8291) ------------------------------------------------------------


def _hmac(key: bytes, data: bytes) -> bytes:
    h = hmac.HMAC(key, hashes.SHA256())
    h.update(data)
    return h.finalize()


def encrypt(
    payload: bytes,
    p256dh: str,
    auth: str,
    salt: bytes | None = None,
    server_key: ec.EllipticCurvePrivateKey | None = None,
) -> bytes:
    """One aes128gcm record: header (salt, record size, our ephemeral key) + ciphertext.
    salt and server_key are for tests (RFC 8291's example)."""
    ua_raw = unb64url(p256dh)
    auth_secret = unb64url(auth)
    if len(ua_raw) != 65 or len(auth_secret) != 16:
        raise PushError("That subscription's keys aren't valid")
    ua_public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_raw)
    as_key = server_key or ec.generate_private_key(ec.SECP256R1())
    as_raw = _raw_public(as_key.public_key())
    salt = salt or os.urandom(16)

    shared = as_key.exchange(ec.ECDH(), ua_public)
    prk_key = _hmac(auth_secret, shared)
    ikm = _hmac(prk_key, b"WebPush: info\x00" + ua_raw + as_raw + b"\x01")
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]

    if len(payload) + 1 + 16 > RECORD_SIZE:
        raise PushError("Too long for one push")
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)  # 0x02: the last record
    return salt + struct.pack("!IB", RECORD_SIZE, len(as_raw)) + as_raw + body


# --- subscriptions --------------------------------------------------------------------


def check_endpoint(endpoint: str) -> str:
    """Only an https address on the standard port, at a public host (checked again when
    sending: federation.fetch refuses private addresses and redirects)."""
    from fedisport.federation import fetch

    if not endpoint or len(endpoint) > MAX_ENDPOINT:
        raise PushError("That isn't a push address")
    try:
        fetch.check_url(endpoint)
    except fetch.FetchError:
        raise PushError("That isn't a push address") from None
    return endpoint


async def subscribe(
    db: AsyncSession, user: User, endpoint: str, p256dh: str, auth: str
) -> PushSubscription:
    check_endpoint(endpoint)
    try:
        encrypt(b"x", p256dh, auth)  # the keys work
    except (ValueError, PushError):
        raise PushError("That subscription's keys aren't valid") from None
    row = await db.scalar(select(PushSubscription).where(PushSubscription.endpoint == endpoint))
    if row is None:
        row = PushSubscription(endpoint=endpoint)
        db.add(row)
    # an address belongs to one browser; whoever signs in there last gets its pushes
    row.user_id, row.p256dh, row.auth = user.id, p256dh, auth
    row.failures = 0
    await db.flush()
    extra = (
        await db.scalars(
            select(PushSubscription.id)
            .where(PushSubscription.user_id == user.id)
            .order_by(PushSubscription.created_at.desc(), PushSubscription.id.desc())
            .offset(MAX_PER_USER)
        )
    ).all()
    if extra:
        await db.execute(delete(PushSubscription).where(PushSubscription.id.in_(extra)))
    return row


async def unsubscribe(db: AsyncSession, user: User, endpoint: str) -> bool:
    gone = await db.execute(
        delete(PushSubscription).where(
            PushSubscription.user_id == user.id, PushSubscription.endpoint == endpoint
        )
    )
    return bool(gone.rowcount)


async def devices(db: AsyncSession, user_id: int) -> int:
    return await db.scalar(
        select(func.count(PushSubscription.id)).where(PushSubscription.user_id == user_id)
    )


# --- what goes to devices --------------------------------------------------------------


@dataclass(frozen=True)
class Category:
    name: str
    label: str
    kinds: tuple[str, ...]
    default: bool = True
    hint: str = ""
    admins: bool = False  # shown to admins only


CATEGORIES = (
    Category("follows", "New followers", ("follow",)),
    Category("follow_requests", "Follow requests", ("follow_request",)),
    Category("follow_accepted", "Accepted follow requests", ("follow_accepted",)),
    Category("likes", "Likes", ("like", "comment_like")),
    Category("comments", "Comments and replies", ("comment", "reply")),
    Category(
        "following_activity", "New activities from people you follow", ("activity",),
        default=False, hint="These also show in Notifications while this is on.",
    ),
    Category(
        "own_activity", "My new activities", ("own_activity",),
        hint="When a connected service sends one in.",
    ),
    Category(
        "account", "My account and connected services", ("moved", "garmin_key", "connector"),
        hint="A connection that stopped, an account you follow that moved.",
    ),
    Category("reports", "Reports", ("report",), admins=True),
)  # fmt: skip
_BY_KIND = {k: c for c in CATEGORIES for k in c.kinds}


def choices(user: User) -> dict[str, bool]:
    saved = user.push_prefs or {}
    return {c.name: bool(saved.get(c.name, c.default)) for c in CATEGORIES}


def wants(user: User, kind: str) -> bool:
    """Whether this kind of notification goes to their devices. Kinds outside every
    category always do."""
    c = _BY_KIND.get(kind)
    return c is None or choices(user)[c.name]


def shown_categories(user: User) -> list[dict]:
    mine = choices(user)
    return [
        {"name": c.name, "label": c.label, "hint": c.hint, "on": mine[c.name]}
        for c in CATEGORIES
        if not c.admins or user.is_admin
    ]


def save_choices(user: User, on: list[str]) -> None:
    """From the Settings form: the ticked categories are on, the others shown are off
    (an admin-only one stays as it was for someone who isn't shown it)."""
    keep = choices(user)
    user.push_prefs = {
        c.name: (c.name in on) if (not c.admins or user.is_admin) else keep[c.name]
        for c in CATEGORIES
    }


# --- what a notification says ---------------------------------------------------------


@dataclass
class Message:
    title: str
    body: str
    url: str
    tag: str


def _short(text: str | None, n: int = MAX_BODY) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def message_for(
    kind: str, who: str, activity_title: str | None, comment: str | None,
    activity_id: int | None, remote_activity_id: int | None, who_href: str,
) -> Message:  # fmt: skip
    """The same words as the notifications page (notifications.html), shorter."""
    what = _short(activity_title, 60) or "your activity"
    anchor = "#comments" if kind in ("comment", "reply", "comment_like") else ""
    if activity_id:
        url = f"/activities/{activity_id}{anchor}"
    elif remote_activity_id:
        url = f"/remote/{remote_activity_id}{anchor}"
    else:
        url = who_href
    quote = _short(comment)
    title, body = {
        "follow": (who, "started following you"),
        "follow_request": (who, "asked to follow you"),
        "activity": (f"{who} has a new activity", what),
        "own_activity": ("Your new activity is in", f"{what}: add notes and photos if you like"),
        "follow_accepted": (who, "accepted your follow request"),
        "like": (who, f"liked {what}"),
        "comment": (f"{who} commented on {what}", quote),
        "reply": (f"{who} replied on {what}", quote),
        "comment_like": (who, f"liked your comment on {what}"),
        "moved": (who, "is the new account of someone you followed: you follow it now"),
        "report": ("New report", f"from {who}: see Admin → Reports"),
        "garmin_key": ("Garmin", "stopped accepting your key: paste a new one in Settings"),
        "connector": ("A connected service", "paused or ended your connection"),
    }.get(kind, (who, "something new"))
    if kind == "report":
        url = "/admin/reports"
    elif kind == "garmin_key":
        url = "/settings#garmin"
    elif kind == "connector":
        url = "/settings#connectors"
    elif kind == "follow_request":
        url = "/follows?tab=requests"
    return Message(title=title, body=body, url=url, tag=f"{kind}-{activity_id or ''}")


# --- sending --------------------------------------------------------------------------


async def _pending(db: AsyncSession, user_id: int) -> list[tuple[Notification, Message]]:
    """This person's notifications not pushed yet (and not already read), newest last."""
    from fedisport.domain import social

    since = datetime.now(UTC) - timedelta(seconds=FRESH_S)
    rows = await db.execute(
        select(
            Notification,
            Actor,
            User,
            func.coalesce(Activity.title, RemoteActivity.title),
            Comment.body,
            Comment.deleted_at,
        )
        .join(Actor, Actor.id == Notification.actor_id)
        .outerjoin(User, User.id == Actor.user_id)
        .outerjoin(Activity, Activity.id == Notification.activity_id)
        .outerjoin(RemoteActivity, RemoteActivity.id == Notification.remote_activity_id)
        .outerjoin(Comment, Comment.id == Notification.comment_id)
        .where(
            Notification.user_id == user_id,
            Notification.pushed_at.is_(None),
            Notification.read_at.is_(None),
            Notification.created_at > since,
        )
        .order_by(Notification.created_at, Notification.id)
        .with_for_update(of=Notification, skip_locked=True)
    )
    out = []
    for n, actor, who, title, body, deleted in rows.all():
        p = social.person_of(actor, who)
        out.append(
            (
                n,
                message_for(
                    n.kind,
                    p.name,
                    title,
                    None if deleted else body,
                    n.activity_id,
                    n.remote_activity_id,
                    p.href,
                ),
            )  # fmt: skip
        )
    return out


async def _post(sub: PushSubscription, payload: dict, key, urgency: str = "normal") -> int:
    from fedisport.federation import fetch

    body = encrypt(json.dumps(payload, separators=(",", ":")).encode(), sub.p256dh, sub.auth)
    headers = {
        "Authorization": vapid_header(key, sub.endpoint),
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(TTL_S),
        "Urgency": urgency,
    }
    status, _, _ = await fetch._once("POST", sub.endpoint, headers, body, max_bytes=64 * 1024)
    return status


async def _deliver(
    db: AsyncSession, subs: list[PushSubscription], payload: dict, gone: set[int]
) -> int:
    """To each of this person's devices; the ones the push service says are gone are
    forgotten (their ids added to gone). How many took it."""
    from fedisport.federation import fetch

    key = await vapid_key(db)
    ok = 0
    for sub in subs:
        if sub.id in gone:
            continue
        try:
            status = await _post(sub, payload, key)
        except (fetch.FetchError, PushError) as e:
            log.info("push to %s: %s", urlsplit(sub.endpoint).hostname, e)
            sub.failures += 1
            continue
        host = urlsplit(sub.endpoint).hostname
        if status in (404, 410):  # unsubscribed, or the browser data was cleared
            log.info("push to %s: gone (%s), forgetting it", host, status)
            gone.add(sub.id)
            await db.delete(sub)
        elif 200 <= status < 300:
            ok += 1
            sub.failures, sub.last_used_at = 0, datetime.now(UTC)
        else:  # 400/403: our fault or a key the service no longer accepts; 413/429/5xx
            log.warning("push to %s: %s", host, status)
            sub.failures += 1
        if sub.failures >= 20 and sub.id not in gone:  # weeks of refusals: stop trying
            gone.add(sub.id)
            await db.delete(sub)
    return ok


async def push_pending(db: AsyncSession, user_id: int) -> int:
    """Push what's new for this person: one notification each, or one summary when a
    burst came in. Marks them pushed even when nobody has a device (they're not pushed
    later either way). The caller commits."""
    pending = await _pending(db, user_id)
    if not pending:
        return 0
    now = datetime.now(UTC)
    await db.execute(
        update(Notification)
        .where(Notification.id.in_([n.id for n, _ in pending]))
        .values(pushed_at=now)
    )
    mine = select(PushSubscription).where(PushSubscription.user_id == user_id)
    subs = list((await db.scalars(mine)).all())
    user = await db.get(User, user_id)
    pending = [(n, m) for n, m in pending if user is not None and wants(user, n.kind)]
    if not subs or not pending:
        return 0
    from fedisport.domain import interactions

    unread = await interactions.unread_count(db, user_id)
    if len(pending) > 3:
        payloads = [
            {
                "title": f"{len(pending)} new notifications",
                "body": "Likes, comments and more",
                "url": "/notifications",
                "tag": "summary",
                "unread": unread,
            }  # fmt: skip
        ]
    else:
        payloads = [
            {"title": m.title, "body": m.body, "url": m.url, "tag": m.tag, "unread": unread}
            for _, m in pending
        ]
    sent, gone = 0, set()
    for p in payloads:
        sent += await _deliver(db, subs, p, gone)
    return sent


async def push_test(db: AsyncSession, user: User, endpoint: str) -> bool:
    sub = await db.scalar(
        select(PushSubscription).where(
            PushSubscription.user_id == user.id, PushSubscription.endpoint == endpoint
        )
    )
    if sub is None:
        raise PushError("This device isn't set up for notifications")
    payload = {"title": "Notifications work", "body": "This is how Fedisport tells you news.",
               "url": "/settings#push", "tag": "test"}  # fmt: skip
    return bool(await _deliver(db, [sub], payload, set()))


# --- when ---------------------------------------------------------------------------------


def push_after_commit(db: AsyncSession, user_id: int) -> None:
    """Queue a push for this person once the notification is committed (a job that ran
    before would not see it). Nothing is queued if the transaction rolls back."""
    from sqlalchemy import event

    s = db.sync_session
    if not s.info.get("push_hooked"):
        s.info["push_hooked"] = True
        event.listen(s, "after_commit", _fire)
        event.listen(s, "after_rollback", lambda sess: sess.info.pop("push_users", None))
    s.info.setdefault("push_users", set()).add(user_id)


_tasks: set = set()


def _fire(sess) -> None:
    import asyncio

    users = sess.info.pop("push_users", None)
    if not users:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # a script without a loop: the sweep sends it
    from fedisport import jobs

    for uid in users:
        t = loop.create_task(jobs.enqueue_push(uid))
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)


async def subscribed(db: AsyncSession, user_id: int) -> bool:
    return bool(
        await db.scalar(
            select(PushSubscription.id).where(PushSubscription.user_id == user_id).limit(1)
        )
    )


async def waiting_users(db: AsyncSession) -> list[int]:
    """People with a device and a fresh notification not pushed yet (the sweep)."""
    since = datetime.now(UTC) - timedelta(seconds=FRESH_S)
    return list(
        (
            await db.scalars(
                select(Notification.user_id)
                .distinct()
                .join(PushSubscription, PushSubscription.user_id == Notification.user_id)
                .where(
                    Notification.pushed_at.is_(None),
                    Notification.read_at.is_(None),
                    Notification.created_at > since,
                    Notification.created_at < datetime.now(UTC) - timedelta(seconds=60),
                )
            )
        ).all()
    )
