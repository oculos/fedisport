"""Joining without an invite, when the admin allows it (Admin → Site → Who can join).

- "invite" (the default): an invite link is the only way in.
- "approval": anyone can ask, with a few words about themselves; an admin approves or
  declines in Admin → People. Approving makes their account and emails them a link.
- "open": the account is made at once, and its email link is the check: until they
  set a password from it, they can't sign in.

Either way it's the invite flow underneath: a one-person invite is made for them, so
the account, the email link back to /invite/{code}, the welcome page, the rules and the
terms are the same. Both need the bundled Keycloak with email set up. Against bots:
a hidden field people don't fill in, sign-ups per address and per hour, and the email
link. Unclaimed accounts are removed when their invite expires (jobs.expire_invites).
"""

import hashlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.auth.idp_admin import IdpAdmin
from fedisport.db.models import Invite, SignupRequest, User
from fedisport.domain import admin
from fedisport.federation.ratelimit import Bucket

MODES = ("invite", "approval", "open")
MAX_REASON = 1000
PER_ADDRESS = Bucket(per_minute=3 / 60, burst=3)  # 3 an hour from one address
EVERYONE = Bucket(per_minute=30 / 60, burst=10)  # 30 an hour in all


class SignupError(Exception):
    """Shown to the person as is."""


def address_key(ip: str) -> str:
    """Kept only as a hash: enough to spot many sign-ups from one place."""
    return hashlib.sha256(f"signup:{ip}".encode()).hexdigest()[:32]


def throttle(ip: str) -> None:
    if PER_ADDRESS.take(address_key(ip)) or EVERYONE.take("all"):
        raise SignupError("Lots of people are signing up right now. Try again in an hour.")


async def handle_problem(db: AsyncSession, handle: str) -> str | None:
    why = await admin.handle_problem(db, handle)
    if why:
        return why
    waiting = await db.scalar(
        select(SignupRequest.id).where(SignupRequest.handle == handle,
                                       SignupRequest.state == "pending")
    )  # fmt: skip
    return "That handle is taken" if waiting else None


def _email_ok(email: str) -> bool:
    return "@" in email and len(email) <= 200 and not any(c.isspace() for c in email)


async def _invite_for(db: AsyncSession, note: str) -> tuple[Invite, str]:
    site = await admin.site(db)
    code = admin.new_invite_code()
    expires = datetime.now(UTC) + timedelta(days=min(site.invite_days, 7))
    inv = Invite(code_hash=admin.hash_code(code), created_by=None, note=note[:200],
                 expires_at=expires)  # fmt: skip
    db.add(inv)
    await db.flush()
    return inv, code


async def join_now(db: AsyncSession, idp: IdpAdmin, handle: str, email: str,
                   public_url: str) -> admin.Claimed:  # fmt: skip
    """Open sign-up: the account at once; the email link proves the address."""
    handle, email = handle.strip().lower(), email.strip()
    why = await handle_problem(db, handle)
    if why:
        raise SignupError(why)
    if not _email_ok(email):
        raise SignupError("That email address doesn't look right")
    inv, code = await _invite_for(db, "Signed up")
    try:
        claimed = await admin.claim_invite(db, code, idp, handle=handle, email=email,
                                           public_url=public_url)  # fmt: skip
    except admin.AdminError as exc:
        raise SignupError(str(exc)) from exc
    if not claimed.emailed:  # no email, no check: the account goes again
        await idp.delete_account(inv.idp_subject)
        raise SignupError("This server can't send email right now, so it can't take sign-ups")
    return claimed


async def ask(db: AsyncSession, handle: str, email: str, reason: str, ip: str) -> SignupRequest:
    """Approval sign-up: waits for an admin."""
    handle, email, reason = handle.strip().lower(), email.strip(), reason.strip()[:MAX_REASON]
    why = await handle_problem(db, handle)
    if why:
        raise SignupError(why)
    if not _email_ok(email):
        raise SignupError("That email address doesn't look right")
    if not reason:
        raise SignupError("Tell the admins a little about yourself")
    if await db.scalar(select(User.id).where(func.lower(User.username) == handle)):
        raise SignupError("That handle is taken")
    r = SignupRequest(handle=handle, email=email, reason=reason, address=address_key(ip))
    db.add(r)
    await db.flush()
    return r


async def waiting(db: AsyncSession) -> list[SignupRequest]:
    return list(
        (await db.scalars(select(SignupRequest).where(SignupRequest.state == "pending")
                          .order_by(SignupRequest.created_at))).all()
    )  # fmt: skip


async def waiting_count(db: AsyncSession) -> int:
    return (
        await db.scalar(
            select(func.count(SignupRequest.id)).where(SignupRequest.state == "pending")
        )
        or 0
    )


async def approve(db: AsyncSession, who: User, r: SignupRequest, idp: IdpAdmin,
                  public_url: str) -> admin.Claimed:  # fmt: skip
    if r.state != "pending":
        raise SignupError("That request was already handled")
    inv, code = await _invite_for(db, f"Approved by @{who.username}")
    inv.created_by = who.id
    r.state = "approved"  # first, so handle_problem doesn't count it against itself
    await db.flush()
    try:
        claimed = await admin.claim_invite(db, code, idp, handle=r.handle, email=r.email,
                                           public_url=public_url)  # fmt: skip
    except admin.AdminError as exc:
        r.state = "pending"
        raise SignupError(str(exc)) from exc
    r.invite_id, r.decided_by, r.decided_at = inv.id, who.id, datetime.now(UTC)
    await admin.audit(db, who, "signup_approved", handle=r.handle)
    return claimed


async def decline(db: AsyncSession, who: User, r: SignupRequest) -> None:
    if r.state != "pending":
        return
    r.state, r.decided_by, r.decided_at = "declined", who.id, datetime.now(UTC)
    r.email = None  # nothing kept about someone who isn't joining
    await admin.audit(db, who, "signup_declined", handle=r.handle)
    await db.flush()
