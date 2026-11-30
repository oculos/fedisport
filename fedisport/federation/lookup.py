"""Finding someone from what a person types: @user@domain, a profile URL or a post URL.

Our own handles and URLs resolve to local users and activities without any fetch.
Everything else goes out through federation.fetch (WebFinger, then the actor document)
and lands in `actors`, the same rows follows will use once federation delivers.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import unescape
from urllib.parse import quote, urlsplit

import nh3
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.db.models import Actor
from fedisport.federation import fetch
from fedisport.federation.fetch import FetchError
from fedisport.federation.signing import Signer

ACTOR_TYPES = {"Person", "Service", "Application", "Group", "Organization"}
FRESH = timedelta(days=1)  # re-fetch a remote actor at most this often from search
_USER = re.compile(r"^[A-Za-z0-9_.~-]{1,64}$")


@dataclass(frozen=True)
class Query:
    kind: str  # "acct", "url" or "text"
    value: str  # the text, the URL, or the user part
    domain: str = ""


@dataclass(frozen=True)
class RemoteObject:
    """A post someone looked up by URL: enough to say what it is and link to it."""

    type: str
    url: str
    excerpt: str
    published: str | None
    doc: dict | None = None  # as fetched


def parse(q: str) -> Query:
    q = q.strip()
    if re.match(r"^https?://", q, re.I):
        return Query("url", q)
    s = q.removeprefix("acct:").lstrip("@")
    if s.count("@") == 1:
        user, domain = s.split("@")
        domain = domain.lower().rstrip(".")
        if _USER.match(user) and fetch._HOST.match(domain):
            return Query("acct", user, domain)
    return Query("text", s if s else q)


def our_host() -> str:
    return (urlsplit(get_settings().public_url).hostname or "").lower()


def is_ours(domain: str) -> bool:
    return domain in {our_host(), get_settings().domain.lower()}


def local_path(url: str) -> str | None:
    """For a URL on this server, the path of the page it names (or None)."""
    parts = urlsplit(url)
    if not is_ours((parts.hostname or "").lower()):
        return None
    m = re.match(r"^/(?:@|users/)([a-z0-9_]{3,30})/?$", parts.path)
    if m:
        return f"/@{m.group(1)}"
    m = re.match(r"^/activities/(\d+)/?$", parts.path)
    if m:
        return f"/activities/{m.group(1)}"
    return None


def _first(value):
    """ActivityStreams allows a string, an object or a list wherever one link goes."""
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("id") or value.get("href") or value.get("url")
    return value if isinstance(value, str) else None


def _text(html: str | None, limit: int) -> str:
    """Remote HTML as plain text: tags dropped, entities decoded, one line, cut to limit."""
    html = re.sub(r"(?i)</p>|<br\s*/?>", " ", html if isinstance(html, str) else "")
    text = re.sub(r"\s+", " ", unescape(nh3.clean(html, tags=set()))).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


async def _webfinger(user: str, domain: str, signer: Signer | None = None) -> str:
    resource = f"acct:{user}@{domain}"
    jrd, _ = await fetch.get_json(
        f"https://{domain}/.well-known/webfinger?resource={quote(resource)}",
        fetch.JRD_ACCEPT,
        signer=signer,
    )
    for link in jrd.get("links") or []:
        if (
            isinstance(link, dict)
            and link.get("rel") == "self"
            and str(link.get("type", "")).split(";")[0].strip()
            in ("application/activity+json", "application/ld+json")
            and isinstance(link.get("href"), str)
        ):
            return link["href"]
    raise FetchError(f"{domain} has no fediverse account {user}")


async def _actor_doc(
    url: str, doc: dict | None = None, came_from: str = "", signer: Signer | None = None
) -> tuple[dict, str]:
    """The actor document and its id. A document only counts for the server it was
    fetched from: if its id is elsewhere, fetch it from there and check it agrees."""
    if doc is None:
        doc, came_from = await fetch.get_json(url, signer=signer)
    uri = doc.get("id")
    if not isinstance(uri, str) or doc.get("type") not in ACTOR_TYPES:
        raise FetchError("That address isn't a fediverse account")
    if urlsplit(uri).hostname != urlsplit(came_from).hostname:
        doc, came_from = await fetch.get_json(uri, signer=signer)
        if doc.get("id") != uri or doc.get("type") not in ACTOR_TYPES:
            raise FetchError("That account's server gave conflicting answers")
    return doc, uri


async def remember(db: AsyncSession, doc: dict, uri: str) -> Actor:
    """Insert or refresh a remote actor from its (verified) document."""
    inbox = doc.get("inbox")
    username = doc.get("preferredUsername")
    if not isinstance(inbox, str) or not isinstance(username, str) or not username:
        raise FetchError("That account is missing what federation needs")
    host = (urlsplit(uri).hostname or "").lower()
    actor = await db.scalar(select(Actor).where(Actor.uri == uri))
    if actor is None:
        actor = Actor(uri=uri, inbox=inbox, username=username, domain=host)
        db.add(actor)
    elif actor.user_id is not None:
        return actor  # one of ours: never overwritten from outside
    key = doc.get("publicKey")
    if isinstance(key, list):
        key = next((k for k in key if isinstance(k, dict)), None)
    actor.inbox = inbox
    actor.shared_inbox = _first((doc.get("endpoints") or {}).get("sharedInbox"))
    actor.username = username[:200]
    actor.domain = host
    actor.display_name = _text(doc.get("name"), 200) or None
    actor.public_key_pem = key.get("publicKeyPem") if isinstance(key, dict) else None
    actor.software = await software_of(db, host, actor)
    actor.is_fedisport = actor.software == "fedisport"
    actor.data = {
        k: doc.get(k)
        for k in (
            "id",
            "type",
            "preferredUsername",
            "name",
            "summary",
            "url",
            "icon",
            "outbox",
            "alsoKnownAs",
            "movedTo",
        )  # fmt: skip
        if k in doc
    }
    actor.fetched_at = datetime.now(UTC)
    await db.flush()
    return actor


async def software_of(db: AsyncSession, host: str, actor: Actor | None = None) -> str | None:
    """What a server runs, from its NodeInfo (lower-case name, "fedisport" for ours).
    Asked once a week per server; another account there already knows."""
    known = await db.scalar(
        select(Actor.software).where(
            Actor.domain == host,
            Actor.software.is_not(None),
            Actor.fetched_at > datetime.now(UTC) - timedelta(days=7),
        )
    )
    if known:
        return known
    try:
        links, _ = await fetch.get_json(f"https://{host}/.well-known/nodeinfo", fetch.JRD_ACCEPT)
        hrefs = [
            link.get("href")
            for link in links.get("links") or []
            if isinstance(link, dict)
            and str(link.get("rel", "")).startswith("http://nodeinfo.diaspora.software/ns/schema/")
        ]
        href = next((h for h in reversed(hrefs) if isinstance(h, str)), None)
        if not href or (urlsplit(href).hostname or "").lower() != host:
            return actor.software if actor else None
        info, _ = await fetch.get_json(href, "application/json")
        name = (info.get("software") or {}).get("name")
        return str(name).lower()[:60] if name else None
    except FetchError:
        return actor.software if actor else None


async def cached_account(db: AsyncSession, user: str, domain: str) -> Actor | None:
    """A remote account looked up recently enough to show without fetching."""
    return await db.scalar(
        select(Actor).where(
            Actor.user_id.is_(None),
            Actor.username.ilike(user),
            Actor.domain == domain,
            Actor.fetched_at > datetime.now(UTC) - FRESH,
        )
    )


async def find_account(
    db: AsyncSession, user: str, domain: str, signer: Signer | None = None
) -> Actor:
    cached = await cached_account(db, user, domain)
    if cached:
        return cached
    href = await _webfinger(user, domain, signer)
    doc, uri = await _actor_doc(href, signer=signer)
    return await remember(db, doc, uri)


async def find_url(
    db: AsyncSession, url: str, signer: Signer | None = None
) -> tuple[Actor, RemoteObject | None]:
    """A profile URL gives its actor; a post URL gives the post and its author."""
    doc, came_from = await fetch.get_json(url, signer=signer)
    if doc.get("type") in ACTOR_TYPES:
        doc, uri = await _actor_doc(url, doc, came_from, signer)
        return await remember(db, doc, uri), None
    author = _first(doc.get("attributedTo")) or _first(doc.get("actor"))
    if not author:
        raise FetchError("That address isn't a fediverse account or post")
    obj_id = doc.get("id") if isinstance(doc.get("id"), str) else came_from
    if urlsplit(obj_id).hostname != urlsplit(came_from).hostname:
        raise FetchError("That post's server gave conflicting answers")
    if urlsplit(author).hostname != urlsplit(obj_id).hostname:
        raise FetchError("That post claims an author on another server")
    actor_doc, uri = await _actor_doc(author, signer=signer)
    actor = await remember(db, actor_doc, uri)
    obj = RemoteObject(
        type=str(doc.get("type") or "Object"),
        url=_first(doc.get("url")) or obj_id,
        excerpt=_text(doc.get("name") or doc.get("content") or doc.get("summary"), 280),
        published=doc.get("published") if isinstance(doc.get("published"), str) else None,
        doc=doc,
    )
    return actor, obj


def web_url(value) -> str | None:
    """A link from another server, fit for an href: https only (no javascript:, data:…)."""
    v = _first(value)
    return v if isinstance(v, str) and v.lower().startswith("https://") else None


def profile_url(actor: Actor) -> str:
    return web_url((actor.data or {}).get("url")) or actor.uri


def summary(actor: Actor) -> str:
    return _text((actor.data or {}).get("summary"), 240)
