"""Optional conveniences that need an identity provider's admin API.

The core only speaks standard OpenID Connect. Anything provider-specific lives
behind this interface; with `NullAdmin` the person running the provider does
these steps by hand, and Fedisport still works.
"""

from typing import Protocol


class IdpAdmin(Protocol):
    supports_invites: bool

    async def invite(self, email: str, redirect_uri: str) -> None:
        """Create the account at the provider and email a set-password link."""

    async def delete_user(self, subject: str) -> None:
        """Remove the account at the provider when the user deletes their Fedisport account."""


class NullAdmin:
    supports_invites = False

    async def invite(self, email: str, redirect_uri: str) -> None:
        raise NotImplementedError("this identity provider has no admin integration")

    async def delete_user(self, subject: str) -> None:
        return None  # nothing to do; the provider's admin removes the account if wanted


def get_idp_admin(kind: str) -> IdpAdmin:
    if kind == "none":
        return NullAdmin()
    if kind == "keycloak":
        raise NotImplementedError("KeycloakAdmin arrives with M2 (invites)")
    raise ValueError(f"unknown FEDISPORT_IDP_ADMIN: {kind!r}")
