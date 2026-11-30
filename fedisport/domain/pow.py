"""A proof-of-work check for forms bots love (Join): no third party, nothing tracked.

The server hands out a puzzle: a salt, and the SHA-256 of salt + a secret number below
`maxnumber`, signed with the server's key. The browser finds the number by trying them
(static/js/pow-worker.js, a few seconds); the server checks the signature, the answer,
the deadline, and that the puzzle wasn't used before. A script signing up thousands of
times pays for each one; a person waits while they type. The same scheme as ALTCHA.

Harder while sign-ups are busy: `difficulty()` grows with how many puzzles were solved
in the last hour.
"""

import hashlib
import hmac
import secrets
import time
from collections import OrderedDict

from fedisport.config import get_settings

VALID_S = 600  # a puzzle lasts ten minutes
_used: OrderedDict[str, float] = OrderedDict()  # salt -> when it expires
_recent: list[float] = []  # when puzzles were solved (the last hour)


def _key() -> bytes:
    return (get_settings().session_secret.get_secret_value() or "dev").encode() + b":pow"


def _sign(text: str) -> str:
    return hmac.new(_key(), text.encode(), hashlib.sha256).hexdigest()


def difficulty(now: float | None = None) -> int:
    """The largest number the browser may have to try: the configured base, doubled for
    every 10 sign-ups solved in the last hour (at most 16 times as hard)."""
    now = time.time() if now is None else now
    base = get_settings().signup_pow
    while _recent and _recent[0] < now - 3600:
        _recent.pop(0)
    return base * (2 ** min(4, len(_recent) // 10))


def challenge(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    expires = int(now) + VALID_S
    salt = f"{secrets.token_hex(12)}.{expires}"
    maxnumber = difficulty(now)
    number = secrets.randbelow(maxnumber + 1)
    digest = hashlib.sha256(f"{salt}{number}".encode()).hexdigest()
    return {"algorithm": "SHA-256", "salt": salt, "challenge": digest,
            "maxnumber": maxnumber, "signature": _sign(digest)}  # fmt: skip


def verify(salt: str, number: str, digest: str, signature: str, now: float | None = None) -> bool:
    """True once per puzzle, for the right number before its deadline."""
    now = time.time() if now is None else now
    try:
        expires = int(salt.rsplit(".", 1)[1])
        n = int(number)
    except (ValueError, IndexError, AttributeError):
        return False
    if expires < now or n < 0 or not (signature and digest):
        return False
    if not hmac.compare_digest(_sign(digest), signature):
        return False  # not a puzzle we made
    if not hmac.compare_digest(hashlib.sha256(f"{salt}{n}".encode()).hexdigest(), digest):
        return False
    while _used and next(iter(_used.values())) < now:
        _used.popitem(last=False)
    if salt in _used:
        return False  # solved once already
    _used[salt] = expires
    _recent.append(now)
    return True


def reset() -> None:
    _used.clear()
    _recent.clear()
