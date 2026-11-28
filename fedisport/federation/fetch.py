"""Outbound HTTP for federation. Every fetch of a URL that came from outside (a search,
an actor document, an inbox later) goes through get_json, never through httpx directly.

The guard against server-side request forgery: the server sits on a private network,
so a URL typed into search must never reach anything but the public internet.
- https only, on port 443, to a hostname (no IP literals, no userinfo)
- the hostname must resolve only to public addresses, and the connection goes to the
  address that was checked (TLS still verifies the certificate for the hostname), so a
  DNS answer can't change between the check and the connection
- redirects are followed by hand, a few at most, each one checked again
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
JRD_ACCEPT = "application/jrd+json, application/json"
MAX_BYTES = 1_000_000
MAX_REDIRECTS = 3
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_HOST = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}$")


class FetchError(Exception):
    """A remote fetch that failed or was refused; the message is fit to show a user."""


class SignatureRequired(FetchError):
    """The server only answers signed requests (Mastodon's authorized fetch, and others)."""


def _user_agent() -> str:
    try:
        v = version("fedisport")
    except PackageNotFoundError:
        v = "dev"
    return f"Fedisport/{v} (+{get_settings().public_url})"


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


async def get_json(
    url: str, accept: str = AP_ACCEPT, signer: Signer | None = None
) -> tuple[dict, str]:
    """GET a JSON document: (document, the URL it finally came from). With a signer,
    each request (redirects too) is signed as the instance actor."""
    for _ in range(MAX_REDIRECTS + 1):
        host, url = check_url(url)
        ip = await _resolve(host)
        parts = urlsplit(url)
        target = parts._replace(netloc=f"[{ip}]" if ":" in ip else ip).geturl()
        headers = {"Host": host, "Accept": accept, "User-Agent": _user_agent()}
        if signer:
            headers.update(signer("GET", url, host))
        try:
            async with (
                httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False, trust_env=False) as c,
                c.stream("GET", target, headers=headers, extensions={"sni_hostname": host}) as r,
            ):
                if r.status_code in (301, 302, 303, 307, 308):
                    location = r.headers.get("location")
                    if not location:
                        raise FetchError(f"{host} sent a redirect without a target")
                    url = urljoin(url, location)
                    continue
                if r.status_code in (401, 403):
                    raise SignatureRequired(
                        f"{host} refused the request"
                        if signer
                        else f"{host} only answers signed requests"
                    )
                if r.status_code == 404 or r.status_code == 410:
                    raise FetchError(f"{host} doesn't know that address")
                if r.status_code != 200:
                    raise FetchError(f"{host} answered {r.status_code}")
                body = bytearray()
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise FetchError(f"{host} sent too much")
        except httpx.HTTPError as e:
            raise FetchError(f"Couldn't reach {host}") from e
        try:
            doc = json.loads(body)
        except ValueError:
            raise FetchError(f"{host} didn't answer with ActivityPub data") from None
        if not isinstance(doc, dict):
            raise FetchError(f"{host} didn't answer with ActivityPub data")
        return doc, url
    raise FetchError("Too many redirects")
