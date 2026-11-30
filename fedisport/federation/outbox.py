"""Activities we send, and the queue that delivers them.

Deliveries go through the job queue (jobs.deliver, queue federation_out), signed as the
local person they're from, and are retried with backoff when the other server is down.
"""

from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.crypto import load_private_key
from fedisport.db.models import Actor, User
from fedisport.domain import social
from fedisport.federation import fetch
from fedisport.federation.publish import AS
from fedisport.federation.signing import signer_for


def new_id(actor_uri: str, kind: str) -> str:
    return f"{actor_uri}#{kind}/{uuid4().hex}"


def follow(me: str, them: str, ap_id: str) -> dict:
    return {"@context": AS, "id": ap_id, "type": "Follow", "actor": me, "object": them}


def undo_follow(me: str, them: str, follow_id: str) -> dict:
    return {
        "@context": AS,
        "id": new_id(me, "undo"),
        "type": "Undo",
        "actor": me,
        "object": {"id": follow_id, "type": "Follow", "actor": me, "object": them},
    }


def answer(kind: str, me: str, them: str, follow_id: str | None) -> dict:
    """Accept or Reject of their Follow (embedded, as Mastodon expects)."""
    obj = {"type": "Follow", "actor": them, "object": me}
    if follow_id:
        obj["id"] = follow_id
    return {
        "@context": AS,
        "id": new_id(me, kind.lower()),
        "type": kind,
        "actor": me,
        "object": obj,
    }


async def send(sender: User, to: Actor, activity: dict) -> None:
    """Queue a delivery to one remote actor's inbox (the shared one when it has one)."""
    from fedisport import jobs

    await jobs.enqueue_delivery(to.shared_inbox or to.inbox, activity, sender.id)


def user_signer(user: User):
    key = load_private_key(
        get_settings().key_encryption_key.get_secret_value(), user.encrypted_private_key
    )
    return signer_for(key, f"{social.actor_uri(user.username)}#main-key")


async def deliver_now(db: AsyncSession, inbox: str, activity: dict, sender_id: int) -> None:
    """Run by the job: sign as the sender and POST. A sender deleted meanwhile: dropped."""
    from fedisport.domain import blocks

    await blocks.fresh(db)
    if blocks.suspended(inbox):
        return  # blocked since it was queued
    if sender_id < 0:  # someone who deleted their account: their goodbye
        from fedisport.db.models import DepartedActor

        gone = await db.get(DepartedActor, -sender_id)
        if gone is None or not gone.encrypted_private_key:
            return
        key = load_private_key(get_settings().key_encryption_key.get_secret_value(),
                               gone.encrypted_private_key)  # fmt: skip
        await fetch.post_activity(inbox, activity, signer_for(key, f"{gone.uri}#main-key"))
        return
    if sender_id == 0:  # from the server itself (a report passed on)
        from fedisport.federation import instance

        await fetch.post_activity(inbox, activity, await instance.signer(db))
        return
    sender = await db.get(User, sender_id)
    if sender is None:
        return
    await fetch.post_activity(inbox, activity, user_signer(sender))
