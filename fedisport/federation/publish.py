"""What other servers can read about this one: people's actor documents, WebFinger and
NodeInfo. The same visibility rules as the web pages (domain/social.py):

- a private or suspended profile doesn't exist to other servers (404, like the page)
- an approval profile is published (its header shows to strangers on the web too) and
  says manuallyApprovesFollowers, so their servers send a request, not a follow
- nothing here reveals activities, routes, heart rate or who follows whom; the
  followers and following collections carry totals only
"""

from html import escape
from importlib.metadata import PackageNotFoundError, version

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.db.models import User
from fedisport.domain import social
from fedisport.domain.avatars import avatar_url
from fedisport.federation.workout_note import FEDISPORT_NS

AS = "https://www.w3.org/ns/activitystreams"
SECURITY = "https://w3id.org/security/v1"
NODEINFO_REL = "http://nodeinfo.diaspora.software/ns/schema/2.1"
SOFTWARE = "fedisport"
CONTEXT = [
    AS,
    SECURITY,
    {
        "fedisport": FEDISPORT_NS,
        "manuallyApprovesFollowers": "as:manuallyApprovesFollowers",
        "toot": "http://joinmastodon.org/ns#",
        "discoverable": "toot:discoverable",
    },
]


def software_version() -> str:
    try:
        return version("fedisport")
    except PackageNotFoundError:
        return "dev"


def published(user: User) -> bool:
    """Whether other servers may see this person at all."""
    return social.profile_exists(user, social.Access())


async def by_username(db: AsyncSession, username: str) -> User | None:
    user = await db.scalar(select(User).where(User.username == username.lower()))
    return user if user is not None and published(user) else None


def _summary_html(text: str | None) -> str:
    if not text:
        return ""
    return "".join(f"<p>{escape(p.strip())}</p>" for p in text.split("\n\n") if p.strip())


def person(user: User) -> dict:
    s = get_settings()
    uri = social.actor_uri(user.username)
    doc = {
        "@context": CONTEXT,
        "id": uri,
        "type": "Person",
        "preferredUsername": user.username,
        "name": user.display_name,
        "summary": _summary_html(user.summary),
        "url": f"{s.public_url}/@{user.username}",
        "inbox": f"{uri}/inbox",
        "outbox": f"{uri}/outbox",
        "followers": f"{uri}/followers",
        "following": f"{uri}/following",
        "endpoints": {"sharedInbox": f"{s.public_url}/inbox"},
        "manuallyApprovesFollowers": user.profile_mode != "open",
        "discoverable": False,
        "publicKey": {"id": f"{uri}#main-key", "owner": uri, "publicKeyPem": user.public_key_pem},
    }
    if user.also_known_as:
        doc["alsoKnownAs"] = list(user.also_known_as)
    if user.moved_to:
        doc["movedTo"] = user.moved_to
    if user.created_at:
        doc["published"] = user.created_at.isoformat().replace("+00:00", "Z")
    if avatar_url(user):
        doc["icon"] = {
            "type": "Image",
            "mediaType": "image/webp",
            "url": f"{s.public_url}{avatar_url(user)}",
        }
    return doc


def update_person(user: User) -> dict:
    """Tell other servers the profile changed (name, bio, picture, who may follow,
    aliases). Without it, Pixelfed keeps an old picture for months: it only fetches one
    again on an Update, or once a profile it keeps reading has gone three months unread."""
    import time

    doc = person(user)
    uri = doc.pop("id")
    doc.pop("@context")
    return {
        "@context": CONTEXT,
        "id": f"{uri}#update/{int(time.time() * 1000)}",
        "type": "Update",
        "actor": uri,
        "to": [f"{AS}#Public"],
        "cc": [f"{uri}/followers"],
        "object": {"id": uri, **doc},
    }


def collection(uri: str, total: int) -> dict:
    """A collection that says how many, and not who or what."""
    return {"@context": AS, "id": uri, "type": "OrderedCollection", "totalItems": total}


def webfinger(user: User) -> dict:
    s = get_settings()
    uri = social.actor_uri(user.username)
    return {
        "subject": f"acct:{user.username}@{s.domain}",
        "aliases": [uri, f"{s.public_url}/@{user.username}"],
        "links": [
            {"rel": "self", "type": "application/activity+json", "href": uri},
            {
                "rel": "http://webfinger.net/rel/profile-page",
                "type": "text/html",
                "href": f"{s.public_url}/@{user.username}",
            },
        ],
    }


def nodeinfo_links() -> dict:
    return {"links": [{"rel": NODEINFO_REL, "href": f"{get_settings().public_url}/nodeinfo/2.1"}]}


async def nodeinfo(db: AsyncSession) -> dict:
    from fedisport.domain.admin import site

    users = await db.scalar(select(func.count(User.id)).where(User.suspended_at.is_(None)))
    s = await site(db)
    return {
        "version": "2.1",
        "software": {"name": SOFTWARE, "version": software_version()},
        "protocols": ["activitypub"],
        "services": {"inbound": [], "outbound": []},
        "openRegistrations": s.registrations != "invite",  # approval counts: anyone can ask
        "usage": {"users": {"total": users}},
        "metadata": {
            "nodeName": s.name,
            "nodeDescription": s.description or "",
            "registrations": s.registrations,
        },  # fmt: skip
    }
