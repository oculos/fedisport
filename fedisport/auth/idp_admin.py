"""Optional conveniences that need an identity provider's admin API.

The core only speaks standard OpenID Connect. Anything provider-specific lives
behind this interface; with `NullAdmin` the person running the provider does
these steps by hand (make the account, hand out an invite code), and Fedisport
still works.
"""

import logging
import secrets
from dataclasses import dataclass
from typing import Protocol

import httpx

log = logging.getLogger(__name__)


class IdpError(Exception):
    """Shown to the user as is."""


@dataclass(frozen=True, slots=True)
class NewAccount:
    subject: str  # the provider's id for the account
    temporary_password: str | None  # to pass on, when no email could be sent
    emailed: bool  # a set-your-password email went out instead


class IdpAdmin(Protocol):
    supports_invites: bool

    async def create_account(
        self, username: str, email: str | None, redirect_uri: str
    ) -> NewAccount:
        """Make the account for an invited friend: by email when the provider can send
        one, otherwise with a one-time password they must change at first sign-in."""

    async def delete_account(self, subject: str) -> None:
        """Remove an account (a revoked invite, or a deleted Fedisport account)."""

    async def credentials(self, subject: str) -> list["Credential"]:
        """How someone signs in (password, passkeys, an authenticator app)."""


@dataclass(frozen=True, slots=True)
class Credential:
    id: str
    kind: str  # password, passkey, otp (an authenticator app), security-key
    label: str | None
    created: int | None  # ms since the epoch

    @property
    def added(self):
        from datetime import UTC, datetime

        return datetime.fromtimestamp(self.created / 1000, UTC) if self.created else None


KINDS = {"password": "password", "webauthn-passwordless": "passkey", "otp": "otp",
         "webauthn": "security-key"}  # fmt: skip


class NullAdmin:
    supports_invites = False

    async def credentials(self, subject: str) -> list[Credential]:
        return []

    async def create_account(self, username, email, redirect_uri) -> NewAccount:
        raise IdpError("This server can't create sign-in accounts itself")

    async def delete_account(self, subject: str) -> None:
        return None  # the provider's admin removes the account if wanted


class KeycloakAdmin:
    """Keycloak's admin REST API, through a client of its own whose service account
    may only manage users (realm-management: manage-users, view-users, query-users,
    view-realm). Never the sign-in client."""

    supports_invites = True

    def __init__(self, base_url: str, realm: str, client_id: str, client_secret: str):
        self.base = base_url.rstrip("/")
        self.realm = realm
        self.client_id = client_id
        self.client_secret = client_secret

    async def _client(self) -> httpx.AsyncClient:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(
                f"{self.base}/realms/{self.realm}/protocol/openid-connect/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
            )
        if r.status_code != 200:
            raise IdpError("Fedisport couldn't reach Keycloak's admin API (check the admin client)")
        token = r.json()["access_token"]
        return httpx.AsyncClient(
            base_url=f"{self.base}/admin/realms/{self.realm}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )

    async def create_account(self, username, email, redirect_uri) -> NewAccount:
        async with await self._client() as c:
            realm = (await c.get("")).json()
            can_email = bool(email) and bool((realm.get("smtpServer") or {}).get("host"))
            password = None if can_email else _one_time_password()
            # say which one is taken (Keycloak answers 409 for either)
            for field, value, why in (
                ("username", username, "That handle is taken"),
                ("email", email, "That email address already has an account here: sign in instead"),
            ):
                if value:
                    found = await c.get("/users", params={field: value, "exact": "true", "max": 1})
                    if found.status_code == 200 and found.json():
                        raise IdpError(why)
            body = {
                "username": username,
                "enabled": True,
                "requiredActions": ["UPDATE_PASSWORD"],
            }
            if email:
                body |= {"email": email, "emailVerified": False}
            if password:
                body["credentials"] = [{"type": "password", "value": password, "temporary": True}]
            r = await c.post("/users", json=body)
            if r.status_code == 409:
                raise IdpError("That handle or email is already taken")
            if r.status_code == 400:
                msg = (r.json() or {}).get("errorMessage") or "Keycloak refused that account"
                raise IdpError(msg)
            r.raise_for_status()
            subject = r.headers["Location"].rstrip("/").rsplit("/", 1)[-1]
            if can_email:
                sent = await c.put(
                    f"/users/{subject}/execute-actions-email",
                    params={
                        "client_id": "fedisport",
                        "redirect_uri": redirect_uri,
                        "lifespan": 7 * 86400,
                    },  # fmt: skip
                    json=["UPDATE_PASSWORD"],
                )
                if sent.status_code >= 400:  # the account exists: fall back to a password
                    log.warning("Keycloak didn't send the set-password email for %s: %s %s",
                                username, sent.status_code, sent.text[:300])  # fmt: skip
                    password = _one_time_password()
                    await c.put(
                        f"/users/{subject}/reset-password",
                        json={"type": "password", "value": password, "temporary": True},
                    )
                    can_email = False
            return NewAccount(subject, password, can_email)

    async def credentials(self, subject: str) -> list[Credential]:
        async with await self._client() as c:
            r = await c.get(f"/users/{subject}/credentials")
            r.raise_for_status()
        return [
            Credential(x["id"], KINDS[x["type"]], x.get("userLabel"), x.get("createdDate"))
            for x in r.json()
            if x.get("type") in KINDS
        ]

    async def delete_account(self, subject: str) -> None:
        async with await self._client() as c:
            r = await c.delete(f"/users/{subject}")
            if r.status_code not in (204, 404):
                r.raise_for_status()


def _one_time_password() -> str:
    # easy to read out loud or type from a message; replaced at first sign-in anyway
    words = secrets.token_hex(2), secrets.token_hex(2), secrets.token_hex(2)
    return "-".join(words) + "-" + str(secrets.randbelow(90) + 10)


def get_idp_admin(settings=None) -> IdpAdmin:
    from fedisport.config import get_settings

    s = settings or get_settings()
    if s.idp_admin == "none":
        return NullAdmin()
    if s.idp_admin == "keycloak":
        return KeycloakAdmin(
            s.idp_admin_url,
            s.idp_admin_realm,
            s.idp_admin_client_id,
            s.idp_admin_client_secret.get_secret_value(),
        )
    raise ValueError(f"unknown FEDISPORT_IDP_ADMIN: {s.idp_admin!r}")
