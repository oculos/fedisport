"""Login with any OpenID Connect provider (authorization code + PKCE).

Nothing here is Keycloak-specific: the provider is described entirely by its discovery
document. Users are identified by (issuer, subject); the fediverse handle is chosen in
Fedisport at onboarding, gated by an invite code.
"""

import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta

from authlib.integrations.starlette_client import OAuth
from fastapi import Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.crypto import generate_actor_keypair
from fedisport.db.models import Invite, User
from fedisport.domain.localtime import valid_timezone
from fedisport.domain.privacy import TRIM_CHOICES

oauth = OAuth()


def enabled() -> bool:
    return bool(get_settings().oidc_issuer)


def configure_oauth() -> None:
    s = get_settings()
    if not s.oidc_issuer:
        return
    oauth.register(
        name="idp",
        client_id=s.oidc_client_id,
        client_secret=s.oidc_client_secret.get_secret_value(),
        server_metadata_url=s.oidc_discovery_url
        or s.oidc_issuer.rstrip("/") + "/.well-known/openid-configuration",
        client_kwargs={"scope": "openid profile email", "code_challenge_method": "S256"},
    )


# --- sessions & CSRF -------------------------------------------------------------


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = request.session["csrf"] = secrets.token_urlsafe(32)
    return token


def check_csrf(request: Request, submitted: str | None) -> None:
    expected = request.session.get("csrf")
    if not expected or not submitted or not secrets.compare_digest(expected, submitted):
        raise HTTPException(status_code=403, detail="Form expired, please try again")


def sign_in(request: Request, user: User) -> None:
    """The session is this person's, at their current epoch."""
    request.session["uid"] = user.id
    request.session["epoch"] = user.session_epoch or 0


def _session_valid(request: Request, suspended_at, epoch) -> bool:
    return suspended_at is None and request.session.get("epoch", 0) == (epoch or 0)


async def current_user(request: Request, db: AsyncSession) -> User | None:
    uid = request.session.get("uid")
    user = await db.get(User, uid) if uid else None
    if user is not None and not _session_valid(request, user.suspended_at, user.session_epoch):
        # suspended, or signed out everywhere since: this session is over
        request.session.pop("uid", None)
        return None
    if user is not None:  # for the People link in the nav
        from fedisport.domain.interactions import unread_count
        from fedisport.domain.social import pending_count

        request.state.follow_requests = await pending_count(db, user.id)
        request.state.notifications = await unread_count(db, user.id)
        if user.is_admin:
            from fedisport.domain import reports, signups

            request.state.admin_reports = await reports.open_count(db)
            asking = await signups.waiting_count(db)
            request.state.admin_waiting = request.state.admin_reports + asking
        from fedisport.domain import garmin

        waiting, asked = await garmin.maybe_check(db, user.id)
        request.state.garmin_waiting, request.state.garmin_asked = waiting, asked
        await _consent_gate(request, db, user)
    return user


CONSENT_FREE = ("/consent", "/terms", "/about", "/auth/", "/settings", "/goodbye", "/static/")


async def _consent_gate(request: Request, db: AsyncSession, user: User) -> None:
    """Terms changed (or never agreed to): ask before anything else. Their data stays
    theirs meanwhile: Settings (export, delete the account) is always reachable."""
    if request.method != "GET" or request.url.path.startswith(CONSENT_FREE):
        return
    from fedisport.domain import terms
    from fedisport.domain.admin import site as site_settings

    if terms.needs_consent(user, await site_settings(db)):
        raise HTTPException(status_code=303, headers={"Location": "/consent"})


# --- invites -----------------------------------------------------------------------


def hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode()).hexdigest()


def new_invite_code() -> str:
    return "-".join(secrets.token_hex(3) for _ in range(3))  # e.g. 3f9a1c-77b2e0-0c4d91


async def create_invite(
    db: AsyncSession, created_by: int | None, note: str | None = None, days: int = 14
) -> str:
    """Returns the code once; only its hash is stored."""
    code = new_invite_code()
    db.add(
        Invite(
            code_hash=hash_code(code),
            created_by=created_by,
            note=note,
            expires_at=datetime.now(UTC) + timedelta(days=days),
        )
    )
    await db.flush()
    return code


# --- onboarding ----------------------------------------------------------------------

USERNAME_RE = re.compile(r"^[a-z0-9_]{1,30}$")
RESERVED = {"admin", "root", "inbox", "outbox", "users", "api", "auth", "static", "about"}


def suggest_username(claims: dict) -> str:
    raw = (claims.get("preferred_username") or claims.get("email", "").split("@")[0] or "").lower()
    return re.sub(r"[^a-z0-9_]", "", raw)[:30]


async def handle_from_idp(db: AsyncSession, claims: dict) -> str | None:
    """The login name from the identity provider, when it can be the handle as is: one
    name for signing in and for being found, with nothing to pick. None when it can't
    (other characters, reserved, or taken), and then the welcome page asks instead."""
    name = (claims.get("preferred_username") or "").strip().lower()
    if not USERNAME_RE.match(name) or name in RESERVED:
        return None
    if await db.scalar(select(User.id).where(User.username == name)):
        return None
    from fedisport.db.models import DepartedActor

    if await db.scalar(select(DepartedActor.id).where(DepartedActor.username == name)):
        return None
    return name


class OnboardingError(ValueError):
    pass


async def complete_onboarding(
    db: AsyncSession,
    identity: dict,
    invite_code: str,
    username: str,
    display_name: str,
    privacy_trim_m: float = 500.0,
    tz: str = "UTC",
    accepted_rules: bool = False,
    accepted_terms: bool = True,
    hr_consent: bool = False,
    profile_mode: str | None = None,
) -> User:
    username = username.strip().lower()
    if not USERNAME_RE.match(username) or username in RESERVED:
        raise OnboardingError("Choose a handle of 1–30 lowercase letters, digits or _")
    if await db.scalar(select(User.id).where(User.username == username)):
        raise OnboardingError("That handle is taken")
    from fedisport.db.models import DepartedActor

    if await db.scalar(select(DepartedActor.id).where(DepartedActor.username == username)):
        raise OnboardingError("That handle isn't available")

    invite = await db.scalar(
        select(Invite)
        .where(
            # the code, or (no code: they came by email, or on another device) the
            # invite their sign-in account was made for
            Invite.code_hash == hash_code(invite_code)
            if invite_code.strip()
            else Invite.idp_subject == identity["sub"],
            Invite.used_at.is_(None),
            Invite.revoked_at.is_(None),
        )
        .with_for_update()
    )
    if invite is None or invite.expires_at < datetime.now(UTC):
        raise OnboardingError("That invite code is not valid (or was already used)")
    if invite.handle and invite.handle != username:
        raise OnboardingError(f"This invite is for @{invite.handle}")
    from fedisport.domain.admin import site as site_settings

    site = await site_settings(db)
    if site.rules and not accepted_rules:
        raise OnboardingError("Please read and accept the rules")
    if not accepted_terms:
        raise OnboardingError("Please read and agree to the terms and privacy notice")

    first_user = not await db.scalar(select(func.count(User.id)))
    keys = generate_actor_keypair(get_settings().key_encryption_key.get_secret_value())
    user = User(
        oidc_issuer=identity["iss"],
        oidc_subject=identity["sub"],
        username=username,
        display_name=display_name.strip()[:80] or username,
        public_key_pem=keys.public_pem,
        encrypted_private_key=keys.encrypted_private,
        is_admin=first_user,  # the person who sets up the instance
        privacy_trim_m=privacy_trim_m if privacy_trim_m in TRIM_CHOICES else 500.0,
        timezone=tz if valid_timezone(tz) else "UTC",
        profile_mode=profile_mode
        if profile_mode in ("open", "approval", "private")
        else site.default_profile_mode,
        rules_accepted_at=datetime.now(UTC) if site.rules else None,
        terms_version=site.terms_version,
        terms_accepted_at=datetime.now(UTC),
        hr_consent=hr_consent,
    )
    db.add(user)
    await db.flush()
    invite.used_by, invite.used_at = user.id, datetime.now(UTC)
    return user


async def invite_for_account(db: AsyncSession, subject: str | None) -> Invite | None:
    """The open invite (or sign-up) a sign-in account was made for, if any."""
    if not subject:
        return None
    return await db.scalar(
        select(Invite).where(Invite.idp_subject == subject, Invite.used_at.is_(None),
                             Invite.revoked_at.is_(None))
    )  # fmt: skip


async def require_user(request: Request) -> int:
    """The signed-in user's id. Checked against the database, not only the session
    cookie: a suspended (or deleted) account is signed out on its next request."""
    uid = request.session.get("uid")
    if uid:
        from fedisport.db import get_sessionmaker

        async with get_sessionmaker()() as db:
            row = (
                await db.execute(
                    select(User.suspended_at, User.session_epoch).where(User.id == uid)
                )
            ).first()
        if row is not None and _session_valid(request, row[0], row[1]):
            return uid
        request.session.pop("uid", None)
    raise HTTPException(status_code=303, headers={"Location": "/auth/login"})


RequireUser = Depends(require_user)
