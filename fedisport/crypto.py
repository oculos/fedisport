"""ActivityPub actor keys, encrypted at rest.

Ported from the 2025 prototype (utils/crypto.py), simplified:
- the Fernet key is used as-is (the prototype base64-wrapped it twice),
- private keys are serialized as PKCS#8,
- password hashing is gone: login is delegated to an OIDC provider.

RSA-2048 is what Mastodon and most of the fediverse verify for HTTP Signatures.
"""

from dataclasses import dataclass

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey


@dataclass(frozen=True)
class ActorKeyPair:
    public_pem: str
    encrypted_private: str  # Fernet token; safe to store in the database


def generate_secret() -> str:
    """A fresh Fernet key, for FEDISPORT_KEY_ENCRYPTION_KEY."""
    return Fernet.generate_key().decode()


def generate_actor_keypair(kek: str) -> ActorKeyPair:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return ActorKeyPair(
        public_pem=public_pem.decode(),
        encrypted_private=Fernet(kek.encode()).encrypt(private_pem).decode(),
    )


def load_private_key(kek: str, encrypted_private: str) -> RSAPrivateKey:
    pem = Fernet(kek.encode()).decrypt(encrypted_private.encode())
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, RSAPrivateKey):
        raise TypeError("actor key is not RSA")
    return key
