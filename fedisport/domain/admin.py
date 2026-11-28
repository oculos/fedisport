"""Running the server: site settings, people, invites, and the audit log.

Admins moderate accounts; they don't read training data. Nothing here gives an admin a
way into anyone's private activities.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from fedisport.auth.idp_admin import IdpAdmin, IdpError
from fedisport.auth.oidc import RESERVED, USERNAME_RE, hash_code, new_invite_code
from fedisport.db.models import (
    PROFILE_MODES,
    SIGNUP_MODES,
    Activity,
    AdminAudit,
    InstanceSettings,
    Invite,
    User,
)


class AdminError(Exception):
    """Shown to the user as is."""


async def site(db: AsyncSession) -> InstanceSettings:
    row = await db.get(InstanceSettings, 1)
    if row is None:
        row = InstanceSettings(id=1, rules=[])
        db.add(row)
        await db.flush()
    return row


async def audit(db: AsyncSession, admin: User, action: str, target: User | None = None, **detail):
    db.add(
        AdminAudit(
            admin_id=admin.id,
            action=action,
            target_user_id=target.id if target else None,
            detail=detail or None,
        )
    )
    await db.flush()


def _need_admin(user: User) -> None:
    if not user.is_admin:
        raise AdminError("Only admins can do that")


# --- site -----------------------------------------------------------------------------


async def save_site(
    db: AsyncSession,
    admin: User,
    *,
    name: str,
    description: str,
    about: str,
    contact_email: str,
    rules: str,
    signups: str,
    invites_per_user: int,
    invite_days: int,
    default_profile_mode: str,
) -> None:
    _need_admin(admin)
    if signups not in SIGNUP_MODES or default_profile_mode not in PROFILE_MODES:
        raise AdminError("Pick one of the options")
    s = await site(db)
    new_rules = [line.strip()[:300] for line in rules.splitlines() if line.strip()][:20]
    values = {
        "name": name.strip()[:60] or "Fedisport",
        "description": description.strip()[:200] or None,
        "about": about.strip()[:5000] or None,
        "contact_email": contact_email.strip()[:200] or None,
        "rules": new_rules,
        "signups": signups,
        "invites_per_user": max(0, min(invites_per_user, 100)),
        "invite_days": max(1, min(invite_days, 90)),
        "default_profile_mode": default_profile_mode,
    }
    changed = sorted(k for k, v in values.items() if getattr(s, k) != v)
    for k in changed:
        setattr(s, k, values[k])
    if changed:
        await audit(db, admin, "site_settings", fields=changed)


# --- people ---------------------------------------------------------------------------


@dataclass
class Person:
    user: User
    activities: int
    invited_by: str | None


async def people(db: AsyncSession) -> list[Person]:
    counts = dict(
        (await db.execute(select(Activity.user_id, func.count()).group_by(Activity.user_id))).all()
    )
    inviter = {}
    for used_by, username in (
        await db.execute(
            select(Invite.used_by, User.username)
            .join(User, User.id == Invite.created_by)
            .where(Invite.used_by.is_not(None))
        )
    ).all():
        inviter[used_by] = username
    users = (await db.scalars(select(User).order_by(User.created_at))).all()
    return [Person(u, counts.get(u.id, 0), inviter.get(u.id)) for u in users]


async def set_suspended(db: AsyncSession, admin: User, target: User, suspended: bool) -> None:
    _need_admin(admin)
    if target.id == admin.id:
        raise AdminError("You can't suspend yourself")
    if suspended and target.is_admin:
        raise AdminError("Remove their admin role first")
    if bool(target.suspended_at) == suspended:
        return
    target.suspended_at = datetime.now(UTC) if suspended else None
    await audit(db, admin, "suspend" if suspended else "unsuspend", target)


async def set_admin(db: AsyncSession, admin: User, target: User, make_admin: bool) -> None:
    _need_admin(admin)
    if target.id == admin.id and not make_admin:
        raise AdminError("Ask another admin to remove your admin role")
    if make_admin and target.suspended_at:
        raise AdminError("Unsuspend them first")
    if target.is_admin == make_admin:
        return
    target.is_admin = make_admin
    await audit(db, admin, "promote" if make_admin else "demote", target)


async def audit_log(db: AsyncSession, limit: int = 200):
    t = aliased(User)
    target = select(t.username).where(t.id == AdminAudit.target_user_id).scalar_subquery()
    rows = await db.execute(
        select(AdminAudit, User.username, target)
        .outerjoin(User, User.id == AdminAudit.admin_id)
        .order_by(AdminAudit.created_at.desc(), AdminAudit.id.desc())
        .limit(limit)
    )
    return rows.all()


# --- invites --------------------------------------------------------------------------


def invite_state(inv: Invite) -> str:
    if inv.used_at:
        return "used"
    if inv.revoked_at:
        return "revoked"
    if inv.expires_at < datetime.now(UTC):
        return "expired"
    return "open"


async def invites_left(db: AsyncSession, user: User) -> int | None:
    """None: no limit (admins). Otherwise how many more this person may create."""
    if user.is_admin:
        return None
    s = await site(db)
    if s.signups == "closed":
        return 0
    made = await db.scalar(
        select(func.count(Invite.id)).where(
            Invite.created_by == user.id, Invite.revoked_at.is_(None)
        )
    )
    return max(0, s.invites_per_user - made)


@dataclass(frozen=True)
class CreatedInvite:
    invite: Invite
    code: str  # shown once; only its hash is stored
    temporary_password: str | None
    emailed: bool


async def create_invite(
    db: AsyncSession,
    inviter: User,
    idp: IdpAdmin,
    *,
    handle: str = "",
    email: str = "",
    note: str = "",
    public_url: str,
) -> CreatedInvite:
    """With an identity-provider integration, also makes the friend's sign-in account:
    the handle is their login name, so it's their Fedisport handle too."""
    left = await invites_left(db, inviter)
    if left == 0:
        raise AdminError("You have no invites left")
    handle, email = handle.strip().lower(), email.strip()
    if idp.supports_invites:
        if not USERNAME_RE.match(handle) or len(handle) < 3 or handle in RESERVED:
            raise AdminError("Pick a handle of 3–30 lowercase letters, digits or _")
        if await db.scalar(select(User.id).where(User.username == handle)):
            raise AdminError("That handle is taken")
        if email and ("@" not in email or len(email) > 200):
            raise AdminError("That email address doesn't look right")
    s = await site(db)
    code = new_invite_code()
    inv = Invite(
        code_hash=hash_code(code),
        created_by=inviter.id,
        note=note.strip()[:200] or None,
        expires_at=datetime.now(UTC) + timedelta(days=s.invite_days),
        handle=handle or None,
        email=email or None,
    )
    password, emailed = None, False
    if idp.supports_invites:
        try:
            account = await idp.create_account(handle, email or None, f"{public_url}/invite/{code}")
        except IdpError as exc:
            raise AdminError(str(exc)) from exc
        inv.idp_subject, password, emailed = (
            account.subject,
            account.temporary_password,
            account.emailed,
        )
    db.add(inv)
    await db.flush()
    return CreatedInvite(inv, code, password, emailed)


async def revoke_invite(db: AsyncSession, user: User, inv: Invite, idp: IdpAdmin) -> None:
    """Its creator or an admin; an unused invite only. The account made for it goes too."""
    if inv.created_by != user.id and not user.is_admin:
        raise AdminError("That isn't your invite")
    if inv.used_at or inv.revoked_at:
        return
    inv.revoked_at = datetime.now(UTC)
    if inv.idp_subject:
        try:
            await idp.delete_account(inv.idp_subject)
        except Exception as exc:  # the invite is dead anyway; say what's left behind
            raise AdminError(
                "Revoked, but the sign-in account couldn't be removed: delete it in Keycloak"
            ) from exc
    if user.is_admin and inv.created_by != user.id:
        await audit(db, user, "revoke_invite", handle=inv.handle, invite=inv.id)


async def invites_of(db: AsyncSession, user: User | None):
    """Someone's invites (or all of them, for None), newest first, with whom they let in."""
    joined = aliased(User)
    used = select(joined.username).where(joined.id == Invite.used_by).scalar_subquery()
    q = (
        select(Invite, User.username, used)
        .outerjoin(User, User.id == Invite.created_by)
        .order_by(Invite.created_at.desc())
    )
    if user is not None:
        q = q.where(Invite.created_by == user.id)
    return (await db.execute(q)).all()


async def valid_invite(db: AsyncSession, code: str) -> Invite | None:
    inv = await db.scalar(select(Invite).where(Invite.code_hash == hash_code(code)))
    return inv if inv is not None and invite_state(inv) == "open" else None
