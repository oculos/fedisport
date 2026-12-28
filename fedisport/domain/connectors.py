"""Connectors: services that send activities in for the people who link them.

A connector is run by someone the admin trusts, for a service this code knows nothing
about. The protocol is in
docs/admin/connectors.md. In short:

- The admin adds a connector by its descriptor URL: its name, its public key, and
  where to send people to link and unlink.
- Someone links it from Settings: we keep a pending link with a random token and send
  them to the connector with a ticket, signed with this server's instance key, that
  names only the token. The connector does its own sign-in, then tells us (signed with
  its key) that the link is active, and later if it pauses or ends.
- The connector delivers activities for a token: a file, a summary, or both. Each is
  made with the visibility and sharing chosen when linking; the connector's id for it
  makes a second delivery a no-op.
- Disconnecting here, or deleting the account, tells the connector to unlink (signed
  with the instance key), so it can let go at its end.
"""

import base64
import binascii
import json
import re
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.crypto import load_private_key
from fedisport.db.models import (
    SHARES,
    VISIBILITIES,
    Activity,
    Connector,
    ConnectorItem,
    ConnectorLink,
    Gear,
    Notification,
    User,
)
from fedisport.domain import sports

SOURCE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
TICKET_TTL = timedelta(minutes=10)
PENDING_TTL = timedelta(hours=1)  # a link not confirmed by then is forgotten
SIGNATURE_SKEW = timedelta(minutes=5)  # machine to machine: clocks are close
MAX_TITLE, MAX_NOTES, MAX_DEVICE = 120, 5000, 80
LINK_REPORTS = ("active", "paused", "ended")


class ConnectorError(ValueError):
    """The message is safe to show (to the admin, or in a response to the connector)."""

    def __init__(self, msg: str, status: int = 422):
        super().__init__(msg)
        self.status = status


# --- the admin's side ------------------------------------------------------------------


def parse_descriptor(doc: dict, url: str) -> dict:
    """The fields we keep from a connector's descriptor, checked."""
    from fedisport.federation.fetch import FetchError, check_url

    if not isinstance(doc, dict) or doc.get("type") != "fedisport-connector":
        raise ConnectorError("That address doesn't describe a Fedisport connector")
    if doc.get("version") != 1:
        raise ConnectorError("This connector speaks a version of the protocol we don't")
    source = str(doc.get("source") or "")
    if not SOURCE.match(source):
        raise ConnectorError("The connector's source name isn't valid")
    name = str(doc.get("name") or "").strip()[:60]
    if not name:
        raise ConnectorError("The connector has no name")
    out = {"source": source, "name": name, "descriptor_url": url}
    for field in ("key_id", "link_url", "unlink_url"):
        value = doc.get(field)
        if not isinstance(value, str) or not value.startswith("https://"):
            raise ConnectorError(f"The connector's {field} must be an https address")
        try:
            check_url(value)
        except FetchError as exc:
            raise ConnectorError(f"The connector's {field}: {exc}") from None
        out[field] = value
    pem = doc.get("public_key_pem")
    try:
        key = load_pem_public_key(str(pem).encode())
    except (ValueError, TypeError):
        raise ConnectorError("The connector's public key can't be read") from None
    if not isinstance(key, RSAPublicKey) or key.key_size < 2048:
        raise ConnectorError("The connector's key must be RSA, 2048 bits or more")
    out["public_key_pem"] = str(pem)
    return out


async def add(db: AsyncSession, descriptor_url: str) -> Connector:
    """Fetch the descriptor and keep the connector (an existing one is updated: a new
    key, say). Raises ConnectorError."""
    from fedisport.federation.fetch import FetchError, get_json

    url = descriptor_url.strip()
    if not url.startswith("https://"):
        raise ConnectorError("The connector's address must start with https://")
    try:
        doc, _ = await get_json(url, accept="application/json")
    except FetchError as exc:
        raise ConnectorError(f"Couldn't read the connector: {exc}") from None
    fields = parse_descriptor(doc, url)
    row = await db.scalar(
        select(Connector).where(
            (Connector.descriptor_url == url) | (Connector.source == fields["source"])
        )
    )
    if row is not None and row.descriptor_url != url:
        raise ConnectorError(f"Another connector already uses the name {fields['source']}")
    if row is None:
        row = Connector(**fields)
        db.add(row)
    else:
        for k, v in fields.items():
            setattr(row, k, v)
    await db.flush()
    return row


def fingerprint(pem: str) -> str:
    """A short SHA-256 of the key, for the admin to compare with what the operator says."""
    import hashlib

    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    der = load_pem_public_key(pem.encode()).public_bytes(
        Encoding.DER, PublicFormat.SubjectPublicKeyInfo
    )
    h = hashlib.sha256(der).hexdigest()
    return ":".join(h[i : i + 4] for i in range(0, 32, 4))


async def remove(db: AsyncSession, connector: Connector) -> list[tuple[str, str]]:
    """Forget a connector and its links. Returns the unlinks to send once committed."""
    links = await live_links(db, connector_id=connector.id)
    todo = [(connector.unlink_url, link.token) for link in links]
    await db.delete(connector)
    await db.flush()
    return todo


# --- linking -----------------------------------------------------------------------------


async def _instance_key(db: AsyncSession):
    from fedisport.federation import instance

    row = await instance._keys(db)
    return load_private_key(get_settings().key_encryption_key.get_secret_value(),
                            row.actor_private_key)  # fmt: skip


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


async def ticket(db: AsyncSession, connector: Connector, link: ConnectorLink) -> str:
    """What the connector gets when someone arrives to link: who we are (and the key to
    check that with), the link's token, and where to send them back. No handle."""
    from fedisport.federation import instance

    s = get_settings()
    payload = {
        "site": s.public_url,
        "key_id": f"{instance.actor_id()}#main-key",
        "connector": connector.descriptor_url,
        "link": link.token,
        "return": f"{s.public_url}/settings?connector={connector.source}#connectors",
        "exp": int(time.time() + TICKET_TTL.total_seconds()),
    }
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    key = await _instance_key(db)
    sig = key.sign(body.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{body}.{_b64(sig)}"


def read_ticket(ticket_text: str, public_key_pem: str, now: float | None = None) -> dict:
    """The connector's side of a ticket, here for the tests and as the reference."""
    body, _, sig = ticket_text.partition(".")
    key = load_pem_public_key(public_key_pem.encode())
    key.verify(_unb64(sig), body.encode(), padding.PKCS1v15(), hashes.SHA256())
    payload = json.loads(_unb64(body))
    if payload["exp"] < (now or time.time()):
        raise ValueError("ticket expired")
    return payload


async def start_link(db: AsyncSession, user: User, connector: Connector,
                     visibility: str, shares: str) -> ConnectorLink:  # fmt: skip
    """A pending link (any earlier pending one is replaced). Raises ConnectorError when
    there's already a live one."""
    if not connector.enabled:
        raise ConnectorError("This connection isn't offered here any more", 404)
    if visibility not in VISIBILITIES or shares not in SHARES:
        raise ConnectorError("Choose who sees new activities")
    await db.execute(
        delete(ConnectorLink).where(
            ConnectorLink.connector_id == connector.id,
            ConnectorLink.user_id == user.id,
            ConnectorLink.state == "pending",
        )
    )
    live = await db.scalar(
        select(ConnectorLink.id).where(
            ConnectorLink.connector_id == connector.id,
            ConnectorLink.user_id == user.id,
            ConnectorLink.state != "ended",
        )
    )
    if live:
        raise ConnectorError(f"{connector.name} is already connected: disconnect it first", 409)
    link = ConnectorLink(connector_id=connector.id, user_id=user.id, state="pending",
                         token=secrets.token_urlsafe(32), visibility=visibility,
                         shares=shares)  # fmt: skip
    db.add(link)
    await db.flush()
    return link


async def find_link(db: AsyncSession, connector: Connector, token: str) -> ConnectorLink | None:
    return await db.scalar(
        select(ConnectorLink)
        .where(ConnectorLink.connector_id == connector.id, ConnectorLink.token == token)
        .with_for_update()
    )


async def report_link(db: AsyncSession, connector: Connector, token: str, state: str,
                      reason: str | None) -> ConnectorLink:  # fmt: skip
    """The connector says a link is active, paused or ended. An ended link stays ended;
    a pending one left too long is gone. The owner hears of a pause or an end that
    they didn't ask for here."""
    if state not in LINK_REPORTS:
        raise ConnectorError("state must be active, paused or ended")
    link = await find_link(db, connector, token)
    if link is None:
        raise ConnectorError("No such link", 404)
    now = datetime.now(UTC)
    if link.state == "pending" and link.created_at < now - PENDING_TTL:
        await db.delete(link)
        await db.flush()
        raise ConnectorError("No such link", 404)
    if link.state == "ended":
        if state == "ended":
            return link  # told twice
        raise ConnectorError("This link has ended; the person has to connect again", 410)
    if link.state == state:
        return link
    before = link.state
    link.state, link.updated_at = state, now
    link.reason = ((reason or "").strip()[:200] or None) if state != "active" else None
    if state in ("paused", "ended") and before in ("active", "paused"):
        await _notify(db, link.user_id)
    await db.flush()
    return link


async def _notify(db: AsyncSession, user_id: int) -> None:
    from fedisport.domain import social

    user = await db.get(User, user_id)
    db.add(Notification(user_id=user_id, kind="connector",
                        actor_id=(await social.local_actor(db, user)).id))  # fmt: skip


async def disconnect(db: AsyncSession, user_id: int, connector: Connector) -> list[tuple[str, str]]:
    """They disconnected here: the link ends, and the connector is told to let go."""
    todo = []
    for link in await live_links(db, connector_id=connector.id, user_id=user_id):
        if link.state != "pending":
            todo.append((connector.unlink_url, link.token))
        link.state, link.reason, link.updated_at = "ended", None, datetime.now(UTC)
    await db.flush()
    return todo


async def live_links(db: AsyncSession, connector_id: int | None = None,
                     user_id: int | None = None) -> list[ConnectorLink]:  # fmt: skip
    q = select(ConnectorLink).where(ConnectorLink.state != "ended")
    if connector_id is not None:
        q = q.where(ConnectorLink.connector_id == connector_id)
    if user_id is not None:
        q = q.where(ConnectorLink.user_id == user_id)
    return list((await db.scalars(q)).all())


async def unlinks_for_user(db: AsyncSession, user_id: int) -> list[tuple[str, str]]:
    """Before an account is deleted: every connector that has to let go of them."""
    rows = await db.execute(
        select(Connector.unlink_url, ConnectorLink.token)
        .join(Connector, Connector.id == ConnectorLink.connector_id)
        .where(ConnectorLink.user_id == user_id, ConnectorLink.state.in_(("active", "paused")))
    )
    return [(url, token) for url, token in rows.all()]


async def send_unlink(db: AsyncSession, unlink_url: str, token: str) -> None:
    """Run by the job: POST {site, link} to the connector, signed as the server."""
    from fedisport.federation import fetch, instance

    body = {"site": get_settings().public_url, "link": token}
    await fetch.post_activity(unlink_url, body, await instance.signer(db))


async def queue_unlinks(todo: list[tuple[str, str]]) -> None:
    from fedisport import jobs

    for url, token in todo:
        await jobs.enqueue_connector_unlink(url, token)


# --- deliveries ----------------------------------------------------------------------


@dataclass
class Delivery:
    link: str
    external_id: str
    file_name: str | None
    file_data: bytes | None
    sport: str | None
    title: str | None
    notes: str | None
    start: datetime | None
    duration_s: float | None
    distance_m: float | None
    device: str | None


def _text(v, limit: int) -> str | None:
    return v.strip()[:limit] or None if isinstance(v, str) else None


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def parse_delivery(doc: dict) -> Delivery:
    if not isinstance(doc, dict):
        raise ConnectorError("Send a JSON object")
    link, ext = doc.get("link"), doc.get("id")
    if not isinstance(link, str) or not link or not isinstance(ext, (str, int)) or ext == "":
        raise ConnectorError("link and id are required")
    name = data = None
    if (f := doc.get("file")) is not None:
        if not isinstance(f, dict) or not isinstance(f.get("data"), str):
            raise ConnectorError("file must have name and data (base64)")
        name = (_text(f.get("name"), 200) or "activity.fit").rsplit("/", 1)[-1]
        try:
            data = base64.b64decode(f["data"], validate=True)
        except (binascii.Error, ValueError):
            raise ConnectorError("file data isn't base64") from None
    s = doc.get("summary") or {}
    if not isinstance(s, dict):
        raise ConnectorError("summary must be an object")
    start = None
    if s.get("start") is not None:
        try:
            start = datetime.fromisoformat(str(s["start"]).replace("Z", "+00:00"))
        except ValueError:
            raise ConnectorError("summary.start must be an ISO 8601 time") from None
        if start.tzinfo is None:
            raise ConnectorError("summary.start needs a time zone")
    sport = s.get("sport") if s.get("sport") in sports.SPORTS else None
    d = Delivery(link=link, external_id=str(ext)[:200], file_name=name, file_data=data,
                 sport=sport, title=_text(s.get("title"), MAX_TITLE),
                 notes=_text(s.get("notes"), MAX_NOTES), start=start,
                 duration_s=_num(s.get("duration_s")), distance_m=_num(s.get("distance_m")),
                 device=_text(s.get("device"), MAX_DEVICE))  # fmt: skip
    if d.file_data is None and (d.start is None or d.duration_s is None):
        raise ConnectorError("Without a file, summary.start and summary.duration_s are needed")
    return d


@dataclass
class Received:
    status: str  # "accepted" | "duplicate"
    source_file_id: int | None = None  # to process
    activity_id: int | None = None  # made from the summary: to announce


async def receive(db: AsyncSession, connector: Connector, d: Delivery) -> Received:
    """Make an activity from a delivery. Raises ConnectorError (404 unknown link, 410
    ended, 409 not active)."""
    from fedisport.domain.ingest import UploadRejected, accept_upload

    link = await find_link(db, connector, d.link)
    if link is None:
        raise ConnectorError("No such link", 404)
    if link.state == "ended":
        raise ConnectorError("This link has ended", 410)
    if link.state != "active":
        raise ConnectorError(f"This link is {link.state}", 409)
    seen = await db.scalar(
        select(ConnectorItem.id).where(
            ConnectorItem.connector_id == connector.id,
            ConnectorItem.user_id == link.user_id,
            ConnectorItem.external_id == d.external_id,
        )
    )
    if seen:
        return Received("duplicate")
    item = ConnectorItem(connector_id=connector.id, user_id=link.user_id,
                         external_id=d.external_id)  # fmt: skip
    db.add(item)
    try:  # claim the id first: the same delivery at the same moment makes nothing twice
        async with db.begin_nested():
            await db.flush()
    except IntegrityError:
        return Received("duplicate")
    meta = {"visibility": link.visibility, "shares": link.shares, "via": connector.name}
    meta.update({k: v for k, v in (("title", d.title), ("notes", d.notes), ("sport", d.sport),
                                   ("device", d.device)) if v})  # fmt: skip
    result = Received("accepted")
    if d.file_data is not None:
        try:
            up = await accept_upload(db, link.user_id, d.file_name or "activity.fit",
                                     d.file_data, import_meta=meta)  # fmt: skip
        except UploadRejected as exc:
            raise ConnectorError(str(exc), 413 if "large" in str(exc) else 422) from None
        item.source_file_id = up.source_file.id
        if up.duplicate:
            result = Received("duplicate")
        else:
            result.source_file_id = up.source_file.id
    else:
        a = await _from_summary(db, link, d, meta)
        item.activity_id = result.activity_id = a.id
    await db.flush()
    return result


async def _from_summary(db: AsyncSession, link: ConnectorLink, d: Delivery, meta: dict) -> Activity:
    """No recording behind it (typed in at the source): a manual entry from its summary."""
    sport = d.sport or "other"
    extra = {"via": meta["via"]}
    if d.device:
        extra["device"] = d.device
    a = Activity(
        user_id=link.user_id,
        source="manual",
        sport=sport,
        title=d.title or sports.label(sport),
        notes=d.notes,
        visibility=link.visibility,
        shares=link.shares,
        start_time=d.start,
        elapsed_s=d.duration_s,
        moving_s=d.duration_s,
        distance_m=d.distance_m if sports.get(sport).distance != "none" else None,
        totals_source="manual",
        extra=extra,
    )
    a.gear = list(
        await db.scalars(
            select(Gear).where(
                Gear.user_id == link.user_id,
                Gear.retired_on.is_(None),
                Gear.default_for_sports.any(sport),
            )
        )  # fmt: skip
    )
    db.add(a)
    await db.flush()
    return a


# --- Settings ------------------------------------------------------------------------


async def for_settings(
    db: AsyncSession, user_id: int
) -> list[tuple[Connector, ConnectorLink | None]]:
    """Each connector offered here, with their live link to it, if any."""
    rows = []
    for c in (
        await db.scalars(select(Connector).where(Connector.enabled).order_by(Connector.name))
    ).all():
        link = await db.scalar(
            select(ConnectorLink).where(
                ConnectorLink.connector_id == c.id,
                ConnectorLink.user_id == user_id,
                ConnectorLink.state.in_(("active", "paused")),
            )  # fmt: skip
        )
        rows.append((c, link))
    return rows
