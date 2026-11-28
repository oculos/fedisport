"""HTTP Signatures (draft-cavage-http-signatures-12, as Mastodon and most of the
fediverse use them) for our outbound requests."""

import base64
from collections.abc import Callable
from email.utils import formatdate
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

Signer = Callable[[str, str, str], dict[str, str]]  # (method, url, host) -> extra headers


def signing_string(method: str, url: str, host: str, date: str) -> str:
    parts = urlsplit(url)
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return f"(request-target): {method.lower()} {target}\nhost: {host}\ndate: {date}"


def signer_for(key: RSAPrivateKey, key_id: str) -> Signer:
    """Headers that sign a body-less request (GET) as key_id."""

    def sign(method: str, url: str, host: str) -> dict[str, str]:
        date = formatdate(usegmt=True)
        sig = key.sign(
            signing_string(method, url, host, date).encode(), padding.PKCS1v15(), hashes.SHA256()
        )
        return {
            "Date": date,
            "Signature": (
                f'keyId="{key_id}",algorithm="rsa-sha256",headers="(request-target) host date",'
                f'signature="{base64.b64encode(sig).decode()}"'
            ),
        }

    return sign
