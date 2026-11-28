"""The instance actor: the server itself, as an ActivityPub `Application` at /actor.

It signs our outbound fetches. Servers that only answer signed requests (Mastodon's
authorized fetch, among others) fetch this document to check the signature, so it
must stay public. It acts for the server, never for a person, so its signature
reveals nothing about who is searching.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.crypto import generate_actor_keypair, load_private_key
from fedisport.db.models import InstanceSettings
from fedisport.federation.signing import Signer, signer_for


def actor_id() -> str:
    return f"{get_settings().public_url}/actor"


async def _keys(db: AsyncSession) -> InstanceSettings:
    """The settings row with the instance keypair, made on first use (row-locked, so two
    first requests can't both make one)."""
    row = await db.scalar(
        select(InstanceSettings).where(InstanceSettings.id == 1).with_for_update()
    )
    if row is None:
        row = InstanceSettings(id=1, rules=[])
        db.add(row)
        await db.flush()
    if not row.actor_public_key_pem:
        pair = generate_actor_keypair(get_settings().key_encryption_key.get_secret_value())
        row.actor_public_key_pem, row.actor_private_key = pair.public_pem, pair.encrypted_private
        await db.flush()
    await db.commit()
    return row


async def signer(db: AsyncSession) -> Signer:
    row = await _keys(db)
    key = load_private_key(
        get_settings().key_encryption_key.get_secret_value(), row.actor_private_key
    )
    return signer_for(key, f"{actor_id()}#main-key")


async def document(db: AsyncSession) -> dict:
    row = await _keys(db)
    s = get_settings()
    me = actor_id()
    return {
        "@context": ["https://www.w3.org/ns/activitystreams", "https://w3id.org/security/v1"],
        "id": me,
        "type": "Application",
        "preferredUsername": s.domain,
        "name": row.name or "Fedisport",
        "summary": "The server itself. It signs this server's requests; it posts nothing.",
        "url": f"{s.public_url}/about",
        "inbox": f"{me}/inbox",
        "outbox": f"{me}/outbox",
        "manuallyApprovesFollowers": True,
        "discoverable": False,
        "publicKey": {
            "id": f"{me}#main-key",
            "owner": me,
            "publicKeyPem": row.actor_public_key_pem,
        },
    }
