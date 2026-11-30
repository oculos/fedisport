"""This server and the Fedisport network (api.joinfedisport.org, the fedisport-hub repo).

- **The update check:** once a day, the hub is asked whether there's a newer release
  than ours. Only the version goes: no domain, no identifying user agent, and the hub
  keeps no record of who asked. Admins see "Fedisport 0.2.0 is out" in Admin.
  FEDISPORT_UPDATE_CHECK=false turns it off.
- **Joining the network** is an admin's choice (Admin → Site): the server proves its
  domain (a one-time token at /.well-known/fedisport-hub), the hub emails the contact
  address a confirmation link, and the server may be listed on joinfedisport.org. The
  secret the hub returns is kept encrypted, to change the listing or leave.
"""

import logging
import secrets
from datetime import UTC, datetime

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from fedisport.config import get_settings
from fedisport.db.models import InstanceSettings

log = logging.getLogger(__name__)
TIMEOUT = httpx.Timeout(15.0, connect=5.0)


class HubError(Exception):
    """Shown to the admin as is."""


def _version() -> str:
    from fedisport.federation.publish import software_version

    return software_version()


def _url(path: str) -> str:
    return get_settings().hub_url.rstrip("/") + path


def _client() -> httpx.AsyncClient:
    # a plain user agent: the update check says nothing about which server asks
    return httpx.AsyncClient(timeout=TIMEOUT, headers={"User-Agent": "Fedisport"})


# --- the update check ------------------------------------------------------------------------


async def check_updates(db: AsyncSession, site: InstanceSettings) -> None:
    if not get_settings().update_check:
        return
    try:
        async with _client() as c:
            r = await c.get(_url("/update-check"), params={"version": _version()})
        r.raise_for_status()
        updates = r.json().get("updatesAvailable") or []
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        log.info("update check: %s", exc)
        return
    newest = updates[0] if updates and isinstance(updates[0], dict) else None
    site.update_latest = str(newest["version"])[:20] if newest else None
    site.update_urgent = any(isinstance(u, dict) and u.get("urgent") for u in updates)
    site.update_notes = (str(newest.get("releaseNotes"))[:300]
                         if newest and str(newest.get("releaseNotes", "")).startswith("https://")
                         else None)  # fmt: skip
    site.update_checked_at = datetime.now(UTC)
    await db.flush()


# --- the registry ------------------------------------------------------------------------------


def _seal(text: str) -> str:
    from fedisport.domain.garmin import seal

    return seal(text)


def _unseal(token: str) -> str:
    from fedisport.domain.garmin import unseal

    return unseal(token)


async def join(db: AsyncSession, site: InstanceSettings, email: str, listed: bool) -> None:
    """Ask to join: the hub checks /.well-known/fedisport-hub, then emails the address."""
    email = (email or "").strip()
    if "@" not in email or len(email) > 200:
        raise HubError("Give an email address the hub can reach you at")
    site.hub_proof = secrets.token_urlsafe(32)
    await db.commit()  # served from now on, for the hub to fetch
    try:
        async with _client() as c:
            r = await c.post(_url("/v1/instances"), json={
                "domain": get_settings().domain, "contact_email": email, "listed": listed,
                "proof": site.hub_proof})  # fmt: skip
    except httpx.HTTPError as exc:
        raise HubError(f"Couldn't reach the Fedisport network: {exc}") from None
    if r.status_code != 200:
        detail = (
            (r.json() or {}).get("detail") if "json" in r.headers.get("content-type", "") else ""
        )
        raise HubError(detail or f"The Fedisport network answered {r.status_code}")
    site.hub_secret = _seal(r.json()["secret"])
    site.hub_state, site.hub_email, site.hub_listed = "pending", email, listed
    site.hub_proof = None  # proven: no longer served
    await db.flush()


async def refresh(db: AsyncSession, site: InstanceSettings) -> None:
    """Pending → joined once the email link was opened; gone if they left by email."""
    if not site.hub_secret:
        return
    try:
        async with _client() as c:
            r = await c.get(_url(f"/v1/instances/{get_settings().domain}"),
                            headers=_auth(site))  # fmt: skip
    except httpx.HTTPError:
        return  # try again next time
    if r.status_code == 404:  # they left (the email link), or the hub dropped us
        _forget(site)
    elif r.status_code == 200:
        data = r.json()
        site.hub_state = "joined" if data.get("state") == "joined" else "pending"
        site.hub_listed = bool(data.get("listed"))
    await db.flush()


async def set_listed(db: AsyncSession, site: InstanceSettings, listed: bool) -> None:
    if not site.hub_secret:
        raise HubError("This server isn't in the network")
    try:
        async with _client() as c:
            r = await c.patch(_url(f"/v1/instances/{get_settings().domain}"),
                              json={"listed": listed},
                              headers=_auth(site))  # fmt: skip
    except httpx.HTTPError as exc:
        raise HubError(f"Couldn't reach the Fedisport network: {exc}") from None
    if r.status_code != 200:
        raise HubError(f"The Fedisport network answered {r.status_code}")
    site.hub_listed = listed
    await db.flush()


async def settings_changed(db: AsyncSession, site: InstanceSettings) -> None:
    """Admin → Site was saved: if this server is listed, the hub reads its NodeInfo again
    now (name, description, whether it takes sign-ups), not at its next daily check."""
    if site.hub_state != "joined" or not site.hub_listed:
        return
    try:
        await set_listed(db, site, True)
    except HubError as exc:
        log.info("hub not told about the new settings: %s", exc)


async def leave(db: AsyncSession, site: InstanceSettings) -> None:
    if site.hub_secret:
        try:
            async with _client() as c:
                await c.delete(_url(f"/v1/instances/{get_settings().domain}"),
                               headers=_auth(site))  # fmt: skip
        except httpx.HTTPError as exc:
            raise HubError(f"Couldn't reach the Fedisport network: {exc}") from None
    _forget(site)
    await db.flush()


def _auth(site: InstanceSettings) -> dict:
    return {"Authorization": f"Bearer {_unseal(site.hub_secret)}"}


def _forget(site: InstanceSettings) -> None:
    site.hub_state, site.hub_secret, site.hub_proof = "none", None, None
    site.hub_email, site.hub_listed = None, False
