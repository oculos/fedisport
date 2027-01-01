"""`fedisport setup-keycloak`: make the bundled Keycloak match this instance's settings.

One command instead of a realm file edited by hand. It reads the same environment as
the app (FEDISPORT_PUBLIC_URL, the client secrets, KEYCLOAK_SMTP_*…) plus the server's
name from Admin → Site, signs in to Keycloak's master realm as the bootstrap admin, and
creates or updates:

- the realm: name on the sign-in pages and in emails, themes, passkeys, email login,
  no self-registration, no renaming; on creation also the password policy and brute-force
  protection (after that they're the admin's to tune in the console);
- the email server, when KEYCLOAK_SMTP_HOST is set (else left as the console has it);
- the `fedisport` sign-in client: its secret, and the redirect URIs from the public URL;
- the `fedisport-admin` service account (invites, deletions), with only the roles it
  needs: manage-users, view-users, query-users, view-realm;
- the username rules: 3–30 characters, a-z 0-9 _ (a username is the Fedisport handle).

Run it after the first start and after any change to these settings; on compose the
`keycloak-setup` service runs it on every `up`. `--check` only says what would change.
Nothing secret is ever printed.
"""

import json
import os
from dataclasses import dataclass, field

import httpx

from fedisport.config import get_settings

ADMIN_ROLES = ("manage-users", "view-users", "query-users", "view-realm")
USERNAME_RULES = {
    "length": {"min": 3, "max": 30},
    "username-prohibited-characters": {},
    "up-username-not-idn-homograph": {},
    "pattern": {
        "pattern": "^[a-z0-9_]+$",
        "error-message": "Use lowercase letters, digits and _ only: your username is also "
        "your handle.",
    },
}


class SetupError(Exception):
    pass


@dataclass
class Plan:
    """What the realm should look like, from the settings."""

    realm: str
    name: str
    public_url: str
    client_id: str
    client_secret: str
    admin_client_id: str | None
    admin_client_secret: str | None
    smtp: dict | None
    force_smtp: bool = False
    changes: list[str] = field(default_factory=list)

    def managed(self) -> dict:
        """Realm settings kept as Fedisport needs them on every run."""
        return {
            "enabled": True,
            "displayName": self.name,
            "loginTheme": "fedisport",
            "accountTheme": "fedisport",
            "registrationAllowed": False,
            "editUsernameAllowed": False,
            "resetPasswordAllowed": True,
            "loginWithEmailAllowed": True,
            "sslRequired": "external",
            "webAuthnPolicyPasswordlessPasskeysEnabled": True,
            "webAuthnPolicyPasswordlessRpEntityName": self.name,
            "webAuthnPolicyPasswordlessRequireResidentKey": "Yes",
            "webAuthnPolicyPasswordlessUserVerificationRequirement": "required",
        }

    def on_create(self) -> dict:
        """Only for a new realm; afterwards the admin may tune them."""
        return {
            "realm": self.realm,
            "verifyEmail": self.smtp is not None,
            "bruteForceProtected": True,
            "failureFactor": 10,
            "permanentLockout": False,
            "passwordPolicy": "length(12) and notUsername",
        }

    def sign_in_client(self) -> dict:
        u = self.public_url.rstrip("/")
        return {
            "clientId": self.client_id,
            "name": self.name,
            "enabled": True,
            "protocol": "openid-connect",
            "publicClient": False,
            "clientAuthenticatorType": "client-secret",
            "secret": self.client_secret,
            "standardFlowEnabled": True,
            "directAccessGrantsEnabled": False,
            "implicitFlowEnabled": False,
            "serviceAccountsEnabled": False,
            # /invite/*: where the "set your password" email brings invited people back
            "redirectUris": [f"{u}/auth/callback", f"{u}/invite/*"],
            "webOrigins": [u],
            "attributes": {
                "pkce.code.challenge.method": "S256",
                "post.logout.redirect.uris": f"{u}/",
            },
        }

    def admin_client(self) -> dict:
        return {
            "clientId": self.admin_client_id,
            "name": f"{self.name} account management",
            "description": "Service account Fedisport uses to create invited accounts and "
            "delete closed ones",
            "enabled": True,
            "protocol": "openid-connect",
            "publicClient": False,
            "clientAuthenticatorType": "client-secret",
            "secret": self.admin_client_secret,
            "standardFlowEnabled": False,
            "directAccessGrantsEnabled": False,
            "implicitFlowEnabled": False,
            "serviceAccountsEnabled": True,
        }


def smtp_from_env(name: str) -> dict | None:
    host = os.environ.get("KEYCLOAK_SMTP_HOST", "").strip()
    if not host:
        return None
    port = os.environ.get("KEYCLOAK_SMTP_PORT", "587").strip()
    security = os.environ.get("KEYCLOAK_SMTP_SECURITY", "starttls").strip().lower()
    user = os.environ.get("KEYCLOAK_SMTP_USER", "").strip()
    sender = os.environ.get("KEYCLOAK_SMTP_FROM", "").strip()
    if not sender:
        raise SetupError("KEYCLOAK_SMTP_FROM is needed with KEYCLOAK_SMTP_HOST")
    smtp = {
        "host": host,
        "port": port,
        "from": sender,
        "fromDisplayName": name,
        "starttls": str(security == "starttls").lower(),
        "ssl": str(security == "ssl").lower(),
        "auth": str(bool(user)).lower(),
    }
    if user:
        smtp["user"] = user
        smtp["password"] = os.environ.get("KEYCLOAK_SMTP_PASSWORD", "")
    return smtp


def plan_from_settings(name: str) -> Plan:
    s = get_settings()
    secret = s.oidc_client_secret.get_secret_value()
    if not secret:
        raise SetupError("FEDISPORT_OIDC_CLIENT_SECRET isn't set")
    admin_secret = s.idp_admin_client_secret.get_secret_value()
    with_admin = s.idp_admin == "keycloak"
    if with_admin and not admin_secret:
        raise SetupError("FEDISPORT_IDP_ADMIN_CLIENT_SECRET isn't set")
    return Plan(
        realm=s.idp_admin_realm,
        name=name,
        public_url=s.public_url,
        client_id=s.oidc_client_id,
        client_secret=secret,
        admin_client_id=s.idp_admin_client_id if with_admin else None,
        admin_client_secret=admin_secret if with_admin else None,
        smtp=smtp_from_env(name),
    )


# --- talking to Keycloak -------------------------------------------------------------------


class Keycloak:
    def __init__(self, base: str, user: str, password: str, check: bool):
        self.base, self.check = base.rstrip("/"), check
        try:
            r = httpx.post(
                f"{self.base}/realms/master/protocol/openid-connect/token",
                data={"grant_type": "password", "client_id": "admin-cli",
                      "username": user, "password": password},
                timeout=20,
            )  # fmt: skip
        except httpx.HTTPError as exc:
            raise SetupError(f"can't reach Keycloak at {self.base}: {exc}") from None
        if r.status_code != 200:
            raise SetupError(f"Keycloak refused the admin sign-in ({r.status_code}): check "
                             "KEYCLOAK_ADMIN_USER and KEYCLOAK_ADMIN_PASSWORD")  # fmt: skip
        self.http = httpx.Client(
            base_url=f"{self.base}/admin/realms",
            headers={"Authorization": f"Bearer {r.json()['access_token']}"},
            timeout=30,
        )

    def get(self, path: str):
        r = self.http.get(path)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def write(self, method: str, path: str, body) -> httpx.Response | None:
        if self.check:
            return None
        r = self.http.request(method, path, json=body)
        if r.status_code >= 400:
            raise SetupError(f"{method} {path}: {r.status_code} {r.text[:300]}")
        return r


SECRET_KEYS = {"secret", "password"}


def _diff(prefix: str, have: dict, want: dict) -> list[str]:
    out = []
    for k, v in want.items():
        h = have.get(k)
        if isinstance(v, dict) and isinstance(h, dict):
            out += _diff(f"{prefix}.{k}", h, v)
        elif h != v and k not in SECRET_KEYS:
            out.append(f"{prefix}.{k}: {json.dumps(h)} → {json.dumps(v)}")
    return out


def _client(kc: Keycloak, plan: Plan, realm: str, want: dict) -> str | None:
    """Create or update a client; returns its id."""
    found = kc.get(f"/{realm}/clients?clientId={want['clientId']}") or []
    if not found:
        plan.changes.append(f"client {want['clientId']}: created")
        r = kc.write("POST", f"/{realm}/clients", want)
        if r is None:
            return None
        found = kc.get(f"/{realm}/clients?clientId={want['clientId']}")
        return found[0]["id"]
    have = found[0]
    changes = _diff(f"client {want['clientId']}", have, want)
    secret = kc.get(f"/{realm}/clients/{have['id']}/client-secret") or {}
    if secret.get("value") != want["secret"]:
        changes.append(f"client {want['clientId']}.secret: set from the environment")
    if changes:
        plan.changes += changes
        merged = {**have, **want, "attributes": {**have.get("attributes", {}),
                                                  **want.get("attributes", {})}}  # fmt: skip
        kc.write("PUT", f"/{realm}/clients/{have['id']}", merged)
    return have["id"]


def _admin_roles(kc: Keycloak, plan: Plan, realm: str, client_uuid: str) -> None:
    user = kc.get(f"/{realm}/clients/{client_uuid}/service-account-user")
    rm = (kc.get(f"/{realm}/clients?clientId=realm-management") or [None])[0]
    if not user or not rm:
        raise SetupError("no service account user or realm-management client")
    path = f"/{realm}/users/{user['id']}/role-mappings/clients/{rm['id']}"
    have = {r["name"] for r in kc.get(path) or []}
    missing = [n for n in ADMIN_ROLES if n not in have]
    extra = sorted(have - set(ADMIN_ROLES))
    if missing:
        plan.changes.append(f"fedisport-admin roles: + {', '.join(missing)}")
        kc.write("POST", path, [kc.get(f"/{realm}/clients/{rm['id']}/roles/{n}") for n in missing])
    if extra:
        plan.changes.append(f"fedisport-admin roles: - {', '.join(extra)} (more than it needs)")
        kc.write("DELETE", path, [kc.get(f"/{realm}/clients/{rm['id']}/roles/{n}") for n in extra])


ADMIN_API_SCOPE = "kc-admin-api"


def _admin_api_scope(kc: Keycloak, plan: Plan, realm: str, client_uuid: str) -> None:
    """From Keycloak 26.8 the Admin API takes only tokens carrying the kc-admin-api scope,
    and a service account doesn't get it by itself: without it, Fedisport's admin client
    is refused (401) however many roles it holds. Older Keycloaks have no such scope."""
    scopes = kc.get(f"/{realm}/client-scopes") or []
    scope = next((s for s in scopes if s.get("name") == ADMIN_API_SCOPE), None)
    if scope is None:
        return
    have = kc.get(f"/{realm}/clients/{client_uuid}/default-client-scopes") or []
    if any(s.get("name") == ADMIN_API_SCOPE for s in have):
        return
    plan.changes.append(f"fedisport-admin: + default scope {ADMIN_API_SCOPE} (Keycloak 26.8)")
    kc.write("PUT", f"/{realm}/clients/{client_uuid}/default-client-scopes/{scope['id']}", None)


def _username_rules(kc: Keycloak, plan: Plan, realm: str) -> None:
    profile = kc.get(f"/{realm}/users/profile")
    if not profile:
        return
    for attr in profile.get("attributes", []):
        if attr.get("name") == "username":
            if attr.get("validations") != USERNAME_RULES:
                plan.changes.append("user profile: username rules (3–30, a-z 0-9 _)")
                attr["validations"] = USERNAME_RULES
                kc.write("PUT", f"/{realm}/users/profile", profile)
            return


def apply(kc: Keycloak, plan: Plan) -> list[str]:
    realm = plan.realm
    have = kc.get(f"/{realm}")
    if have is None:
        plan.changes.append(f"realm {realm}: created")
        kc.write("POST", "", {**plan.on_create(), **plan.managed()})
        have = kc.get(f"/{realm}") or {}
    want = plan.managed()
    if plan.smtp:
        want["smtpServer"] = plan.smtp
    # (the SMTP password can't be compared: Keycloak never shows it. It's sent with any
    # other change; to change only it, run with --smtp-password)
    changes = _diff("realm", have, want)
    if changes or plan.force_smtp:
        plan.changes += changes or ["realm.smtpServer.password: set from the environment"]
        kc.write("PUT", f"/{realm}", want)
    if not kc.check or have:
        _client(kc, plan, realm, plan.sign_in_client())
        if plan.admin_client_id:
            uuid = _client(kc, plan, realm, plan.admin_client())
            if uuid:
                _admin_roles(kc, plan, realm, uuid)
                _admin_api_scope(kc, plan, realm, uuid)
        _username_rules(kc, plan, realm)
    return plan.changes


async def site_name() -> str:
    """The name from Admin → Site, or FEDISPORT_NAME before the site has one."""
    from sqlalchemy import select

    from fedisport.db import get_sessionmaker
    from fedisport.db.models import InstanceSettings

    fallback = get_settings().name
    try:
        async with get_sessionmaker()() as db:
            name = await db.scalar(select(InstanceSettings.name).where(InstanceSettings.id == 1))
    except Exception:  # noqa: BLE001 (no database yet: the configured name will do)
        return fallback
    return name or fallback
