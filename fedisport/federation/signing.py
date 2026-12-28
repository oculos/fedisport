"""HTTP Signatures (draft-cavage-http-signatures-12, the dialect Mastodon and most of the
fediverse speak): signing our requests, and checking the ones that reach our inbox."""

import base64
import hashlib
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import formatdate, parsedate_to_datetime
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key

# (method, url, host, body or None) -> headers to add
Signer = Callable[..., dict[str, str]]
CLOCK_SKEW = timedelta(hours=12)  # Mastodon's window


class SignatureError(Exception):
    """An inbound request whose signature doesn't hold; the message is for our logs."""


def digest(body: bytes) -> str:
    return "SHA-256=" + base64.b64encode(hashlib.sha256(body).digest()).decode()


def _target(method: str, url: str) -> str:
    parts = urlsplit(url)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return f"(request-target): {method.lower()} {path}"


def signing_string(method: str, url: str, host: str, date: str, body_digest: str = "") -> str:
    lines = [_target(method, url), f"host: {host}", f"date: {date}"]
    if body_digest:
        lines.append(f"digest: {body_digest}")
    return "\n".join(lines)


def signer_for(key: RSAPrivateKey, key_id: str) -> Signer:
    """Headers that sign a request as key_id: GETs over (request-target) host date, and
    POSTs over the body's digest too."""

    def sign(method: str, url: str, host: str, body: bytes | None = None) -> dict[str, str]:
        date = formatdate(usegmt=True)
        d = digest(body) if body is not None else ""
        sig = key.sign(
            signing_string(method, url, host, date, d).encode(), padding.PKCS1v15(), hashes.SHA256()
        )
        names = "(request-target) host date" + (" digest" if d else "")
        headers = {
            "Date": date,
            "Signature": (
                f'keyId="{key_id}",algorithm="rsa-sha256",headers="{names}",'
                f'signature="{base64.b64encode(sig).decode()}"'
            ),
        }
        if d:
            headers["Digest"] = d
        return headers

    return sign


def parse(header: str) -> dict[str, str]:
    fields = dict(re.findall(r'(\w+)="([^"]*)"', header or ""))
    for name in ("keyId", "signature"):
        if not fields.get(name):
            raise SignatureError(f"Signature header has no {name}")
    return fields


def check(
    method: str,
    path: str,
    headers: dict[str, str],
    body: bytes,
    public_key_pem: str,
    host: str,
    now: datetime | None = None,
    max_skew: timedelta = CLOCK_SKEW,
) -> None:
    """Raise SignatureError unless the request is signed by this key, recently, over the
    request line, the host, the date and (with a body) the body's digest.

    headers: lower-cased request headers. host: ours, whatever the proxies put in Host;
    a sender that reached us signed our name."""
    fields = parse(headers.get("signature", ""))
    if fields.get("algorithm", "rsa-sha256").lower() not in ("rsa-sha256", "hs2019"):
        raise SignatureError(f"unsupported algorithm {fields.get('algorithm')}")
    names = (fields.get("headers") or "date").lower().split()
    needed = {"(request-target)", "host", "date"} | ({"digest"} if body else set())
    if not needed <= set(names):
        raise SignatureError(f"signature doesn't cover {sorted(needed - set(names))}")
    try:
        when = parsedate_to_datetime(headers.get("date", ""))
    except (TypeError, ValueError):
        raise SignatureError("bad Date header") from None
    if abs((now or datetime.now(UTC)) - when) > max_skew:
        raise SignatureError("Date too far from now")
    if body:
        sent = [p.strip() for p in headers.get("digest", "").split(",")]
        if digest(body) not in [
            s[:8].upper() + s[8:] if s.lower().startswith("sha-256=") else s for s in sent
        ]:
            raise SignatureError("Digest doesn't match the body")
    lines = []
    for name in names:
        if name == "(request-target)":
            lines.append(f"(request-target): {method.lower()} {path}")
        elif name == "host":
            lines.append(f"host: {host}")
        elif name in headers:
            lines.append(f"{name}: {headers[name]}")
        else:
            raise SignatureError(f"signed header {name} is missing")
    key = load_pem_public_key(public_key_pem.encode())
    if not isinstance(key, RSAPublicKey):
        raise SignatureError("not an RSA key")
    try:
        key.verify(
            base64.b64decode(fields["signature"]),
            "\n".join(lines).encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except (InvalidSignature, ValueError):
        raise SignatureError("signature doesn't verify") from None
