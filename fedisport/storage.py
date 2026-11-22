"""Original uploads, encrypted at rest. Never served over HTTP.

Local disk for now; an S3-compatible backend can implement the same three functions.
"""

import hashlib
from pathlib import Path

from cryptography.fernet import Fernet

from fedisport.config import get_settings


def _fernet() -> Fernet:
    return Fernet(get_settings().key_encryption_key.get_secret_value().encode())


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _path(key: str) -> Path:
    root = Path(get_settings().upload_dir).resolve()
    p = (root / key).resolve()
    if root not in p.parents:
        raise ValueError("storage key escapes the upload directory")
    return p


def put(key: str, data: bytes) -> None:
    p = _path(key)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_bytes(_fernet().encrypt(data))
    tmp.replace(p)


def get(key: str) -> bytes:
    return _fernet().decrypt(_path(key).read_bytes())


def delete(key: str) -> None:
    _path(key).unlink(missing_ok=True)
