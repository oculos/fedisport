"""Outbound HTTP for federation. Every request to a URL that came from outside (a search,
an actor document, a delivery to an inbox) goes through here, never through httpx directly.

The guard against server-side request forgery: the server sits on a private network,
so a URL from outside must never reach anything but the public internet.
- https only, on port 443, to a hostname (no IP literals, no userinfo)
- the hostname must resolve only to public addresses, and the connection goes to the
  address that was checked (TLS still verifies the certificate for the hostname), so a
  DNS answer can't change between the check and the connection
- GET follows a few redirects by hand, each one checked again; POST follows none
- bounded time and size
"""

import asyncio
import ipaddress
import json
import re
import socket
from importlib.metadata import PackageNotFoundError, version
from urllib.parse import urljoin, urlsplit

import httpx

from fedisport.config import get_settings
from fedisport.federation.signing import Signer

AP_ACCEPT = 'application/activity+json, application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
AP_JSON = "application/activity+json"
JRD_ACCEPT = "application/jrd+json, application/json"
MAX_BYTES = 1_000_000
MAX_REDIRECTS = 3
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_HOST = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}$")


class FetchError(Exception):
    """A remote request that failed or was refused; the message is fit to show a user."""


class DeliveryRefused(FetchError):
    """The inbox answered, with something other than 2xx."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status

    @property
    def final(self) -> bool:
        """4xx won't change by asking again (gone, not found, our signature refused),
        except "too many requests", a timeout and "too early"; 5xx may."""
        return 400 <= self.status < 500 and self.status not in (408, 425, 429)


class Blocked(FetchError):
    """A server this one suspended: no requests either way."""


class SignatureRequired(FetchError):
    """The server only answers signed requests (Mastodon's authorized fetch, and others)."""


def user_agent() -> str:
    try:
        v = version("fedisport")
    except PackageNotFoundError:
        v = "dev"
    return f"Fedisport/{v} (+{get_settings().public_url})"


_user_agent = user_agent  # older name


def public_address(ip: str) -> bool:
    a = ipaddress.ip_address(ip)
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_global and not a.is_multicast


def check_url(url: str) -> tuple[str, str]:
    """(hostname, url) for a URL we may fetch, or FetchError. No network."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https":
        raise FetchError("Only https:// addresses can be looked up")
    if parts.username or parts.password:
        raise FetchError("That address isn't allowed")
    try:
        port = parts.port
    except ValueError:
        raise FetchError("That address isn't valid") from None
    if port not in (None, 443):
        raise FetchError("Only servers on the standard https port can be looked up")
    if not _HOST.match(host):
        raise FetchError("That isn't a server name")
    return host, url


async def _resolve(host: str) -> str:
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM), timeout=5
        )
    except (TimeoutError, socket.gaierror, UnicodeError):
        raise FetchError(f"{host} wasn't found") from None
    ips = list(dict.fromkeys(info[4][0] for info in infos))
    if not ips or not all(public_address(ip) for ip in ips):
        raise FetchError(f"{host} isn't on the public internet")
    v4 = [ip for ip in ips if ":" not in ip]
    return (v4 or ips)[0]


async def _once(
    method: str, url: str, headers: dict, body: bytes | None, max_bytes: int | None = None
) -> tuple[int, dict, bytes]:
    """One request to the checked address of url's host: (status, headers, body)."""
    host, url = check_url(url)
    from fedisport.domain import blocks

    if blocks.suspended(host):
        raise Blocked(f"{host} is blocked on this server")
    ip = await _resolve(host)
    target = urlsplit(url)._replace(netloc=f"[{ip}]" if ":" in ip else ip).geturl()
    headers = {"Host": host, "User-Agent": user_agent(), **headers}
    try:
        async with (
            httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False, trust_env=False) as c,
            c.stream(
                method, target, headers=headers, content=body, extensions={"sni_hostname": host}
            ) as r,
        ):
            data = bytearray()
            async for chunk in r.aiter_bytes():
                data += chunk
                if len(data) > (max_bytes or MAX_BYTES):
                    raise FetchError(f"{host} sent too much")
            return r.status_code, dict(r.headers), bytes(data)
    except httpx.HTTPError as e:
        raise FetchError(f"Couldn't reach {host}") from e


async def get_json(
    url: str, accept: str = AP_ACCEPT, signer: Signer | None = None
) -> tuple[dict, str]:
    """GET a JSON document: (document, the URL it finally came from). With a signer,
    each request (redirects too) is signed."""
    for _ in range(MAX_REDIRECTS + 1):
        host, url = check_url(url)
        headers = {"Accept": accept}
        if signer:
            headers.update(signer("GET", url, host))
        status, rh, data = await _once("GET", url, headers, None)
        if status in (301, 302, 303, 307, 308):
            location = rh.get("location")
            if not location:
                raise FetchError(f"{host} sent a redirect without a target")
            url = urljoin(url, location)
            continue
        if status in (401, 403):
            raise SignatureRequired(
                f"{host} refused the request" if signer else f"{host} only answers signed requests"
            )
        if status in (404, 410):
            raise FetchError(f"{host} doesn't know that address")
        if status != 200:
            raise FetchError(f"{host} answered {status}")
        try:
            doc = json.loads(data)
        except ValueError:
            raise FetchError(f"{host} didn't answer with ActivityPub data") from None
        if not isinstance(doc, dict):
            raise FetchError(f"{host} didn't answer with ActivityPub data")
        return doc, url
    raise FetchError("Too many redirects")


MAX_LIST_BYTES = 8_000_000


async def get_text(url: str, accept: str, max_bytes: int = MAX_LIST_BYTES) -> tuple[bytes, str]:
    """GET anything (a block list): (body, content type). Redirects followed and checked."""
    for _ in range(MAX_REDIRECTS + 1):
        host, url = check_url(url)
        status, rh, data = await _once("GET", url, {"Accept": accept}, None, max_bytes)
        if status in (301, 302, 303, 307, 308) and rh.get("location"):
            url = urljoin(url, rh["location"])
            continue
        if status in (401, 403):
            raise FetchError(f"{host} doesn't share that list publicly")
        if status != 200:
            raise FetchError(f"{host} answered {status}")
        return data, rh.get("content-type", "").split(";")[0].strip().lower()
    raise FetchError("Too many redirects")


IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif", "image/avif")


async def get_image(url: str) -> tuple[bytes, str]:
    """GET a raster image: (bytes, content type)."""
    for _ in range(MAX_REDIRECTS + 1):
        host, url = check_url(url)
        status, rh, data = await _once("GET", url, {"Accept": ", ".join(IMAGE_TYPES)}, None)
        if status in (301, 302, 303, 307, 308) and rh.get("location"):
            url = urljoin(url, rh["location"])
            continue
        if status != 200:
            raise FetchError(f"{host} answered {status}")
        ctype = rh.get("content-type", "").split(";")[0].strip().lower()
        if ctype not in IMAGE_TYPES:
            raise FetchError(f"{host} didn't send an image")
        return data, ctype
    raise FetchError("Too many redirects")


async def post_activity(inbox: str, activity: dict, signer: Signer) -> int:
    """Deliver an activity to an inbox, signed. Returns the status; raises FetchError on
    anything but 2xx (the job queue retries those)."""
    host, inbox = check_url(inbox)
    body = json.dumps(activity, separators=(",", ":")).encode()
    headers = {"Content-Type": AP_JSON, "Accept": AP_ACCEPT}
    headers.update(signer("POST", inbox, host, body))
    status, _, data = await _once("POST", inbox, headers, body)
    if not 200 <= status < 300:
        raise DeliveryRefused(status, f"{host} answered {status}: "
                              f"{data[:200].decode(errors='replace')}")  # fmt: skip
    return status
