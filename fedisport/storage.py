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


def exists(key: str) -> bool:
    return _path(key).exists()


def get(key: str) -> bytes:
    return _fernet().decrypt(_path(key).read_bytes())


def delete(key: str) -> None:
    _path(key).unlink(missing_ok=True)


# --- large files: encrypted in chunks, never whole in memory ------------------------

CHUNK = 4 * 1024 * 1024


class EncryptedWriter:
    """A write-only file for big things (exports): plaintext in, one Fernet token per
    4 MB out, a line each. Nothing unencrypted touches the disk. Not seekable, which
    zipfile handles (it writes data descriptors instead)."""

    def __init__(self, key: str):
        self.path = _path(key)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.tmp = self.path.with_suffix(".tmp")
        self._out = open(self.tmp, "wb")  # noqa: SIM115 (closed in close/abort)
        self._buf = bytearray()
        self._n = 0
        self._f = _fernet()

    def write(self, data: bytes) -> int:
        self._buf += data
        self._n += len(data)
        while len(self._buf) >= CHUNK:
            self._emit(CHUNK)
        return len(data)

    def _emit(self, size: int) -> None:
        piece = bytes(self._buf[:size])
        del self._buf[:size]
        self._out.write(self._f.encrypt(piece) + b"\n")

    def tell(self) -> int:
        return self._n

    def flush(self) -> None:
        pass

    def close(self) -> int:
        """Finish and put the file in place; returns its plaintext size."""
        if self._buf:
            self._emit(len(self._buf))
        self._out.close()
        self.tmp.replace(self.path)
        return self._n

    def abort(self) -> None:
        self._out.close()
        self.tmp.unlink(missing_ok=True)


def read_chunks(key: str):
    """The plaintext of an EncryptedWriter file, 4 MB at a time (for streaming out)."""
    f = _fernet()
    with open(_path(key), "rb") as fh:
        for line in fh:
            line = line.rstrip(b"\n")
            if line:
                yield f.decrypt(line)
