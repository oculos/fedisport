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
        from fedisport.config import get_settings

        row = InstanceSettings(id=1, rules=[], name=get_settings().name)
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
    registrations: str = "invite",
) -> None:
    _need_admin(admin)
    from fedisport.domain.signups import MODES

    if registrations not in MODES:
        raise AdminError("Pick one of the options")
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
        "registrations": registrations,
    }
    changed = sorted(k for k, v in values.items() if getattr(s, k) != v)
    for k in changed:
        setattr(s, k, values[k])
    if changed:
        await audit(db, admin, "site_settings", fields=changed)


async def save_terms(db: AsyncSession, admin: User, body: str, domain: str) -> None:
    """A different text is a new version: everyone agrees again at their next visit.
    Empty, or the built-in draft: back to the draft (kept up to date with the site)."""
    from fedisport.domain import terms

    _need_admin(admin)
    s = await site(db)
    body = body.replace("\r\n", "\n").strip()[:50_000]
    before = terms.current(s, domain).strip()
    new = None if not body or body == terms.default_terms(s, domain).strip() else body
    if (new or terms.default_terms(s, domain).strip()) == before:
        return
    s.terms, s.terms_version, s.terms_updated_at = new, s.terms_version + 1, datetime.now(UTC)
    await audit(db, admin, "terms", version=s.terms_version)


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
    db: AsyncSession, inviter: User, *, note: str = "", **_ignored
) -> CreatedInvite:
    """A link for one person. They choose their own handle when they open it."""
    left = await invites_left(db, inviter)
    if left == 0:
        raise AdminError("You have no invites left")
    s = await site(db)
    code = new_invite_code()
    inv = Invite(
        code_hash=hash_code(code),
        created_by=inviter.id,
        note=note.strip()[:200] or None,
        expires_at=datetime.now(UTC) + timedelta(days=s.invite_days),
    )
    db.add(inv)
    await db.flush()
    return CreatedInvite(inv, code, None, False)


async def handle_problem(db: AsyncSession, handle: str, inv: Invite | None = None) -> str | None:
    """Why this can't be someone's new handle, or None when it can."""
    if not USERNAME_RE.match(handle) or len(handle) < 3:
        return "3–30 lowercase letters, digits or _"
    if handle in RESERVED:
        return "That one is reserved"
    if await db.scalar(select(User.id).where(User.username == handle)):
        return "That handle is taken"
    from fedisport.db.models import DepartedActor

    if await db.scalar(select(DepartedActor.id).where(DepartedActor.username == handle)):
        return "That handle isn't available"  # someone had it: other servers remember
    held = await db.scalar(
        select(Invite.id).where(
            Invite.handle == handle,
            Invite.used_at.is_(None),
            Invite.revoked_at.is_(None),
            Invite.expires_at > datetime.now(UTC),
        )
    )
    if held is not None and (inv is None or held != inv.id):
        return "That handle is taken"
    return None


@dataclass(frozen=True)
class Claimed:
    handle: str
    email: str
    temporary_password: str | None  # shown to them once, when no email could be sent
    emailed: bool


async def claim_invite(
    db: AsyncSession, code: str, idp: IdpAdmin, *, handle: str, email: str, public_url: str
) -> Claimed:
    """The friend opened the link and chose a handle: make their sign-in account, with
    that handle as its login name. One account per invite; it counts as used when they
    first sign in and finish the welcome page."""
    inv = await db.scalar(
        select(Invite).where(Invite.code_hash == hash_code(code)).with_for_update()
    )
    if inv is None or invite_state(inv) != "open":
        raise AdminError("This invite isn't valid any more")
    if inv.idp_subject:
        raise AdminError(f"This invite already has an account, @{inv.handle}: sign in")
    handle, email = handle.strip().lower(), email.strip()
    why = await handle_problem(db, handle, inv)
    if why:
        raise AdminError(why)
    if "@" not in email or len(email) > 200 or any(c.isspace() for c in email):
        raise AdminError("That email address doesn't look right")
    try:
        account = await idp.create_account(handle, email, f"{public_url}/invite/{code}")
    except IdpError as exc:
        raise AdminError(str(exc)) from exc
    inv.handle, inv.email, inv.idp_subject = handle, email, account.subject
    await db.flush()
    return Claimed(handle, email, account.temporary_password, account.emailed)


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
