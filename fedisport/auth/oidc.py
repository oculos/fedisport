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


async def current_user(request: Request, db: AsyncSession) -> User | None:
    uid = request.session.get("uid")
    return await db.get(User, uid) if uid else None


# --- invites -----------------------------------------------------------------------


def hash_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode()).hexdigest()


async def create_invite(
    db: AsyncSession, created_by: int | None, note: str | None = None, days: int = 14
) -> str:
    """Returns the code once; only its hash is stored."""
    code = "-".join(secrets.token_hex(3) for _ in range(3))  # e.g. 3f9a1c-77b2e0-0c4d91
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
) -> User:
    username = username.strip().lower()
    if not USERNAME_RE.match(username) or username in RESERVED:
        raise OnboardingError("Choose a handle of 1–30 lowercase letters, digits or _")
    if await db.scalar(select(User.id).where(User.username == username)):
        raise OnboardingError("That handle is taken")

    invite = await db.scalar(
        select(Invite)
        .where(Invite.code_hash == hash_code(invite_code), Invite.used_at.is_(None))
        .with_for_update()
    )
    if invite is None or invite.expires_at < datetime.now(UTC):
        raise OnboardingError("That invite code is not valid (or was already used)")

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
    )
    db.add(user)
    await db.flush()
    invite.used_by, invite.used_at = user.id, datetime.now(UTC)
    return user


async def require_user(request: Request) -> int:
    uid = request.session.get("uid")
    if not uid:
        raise HTTPException(status_code=303, headers={"Location": "/auth/login"})
    return uid


RequireUser = Depends(require_user)
