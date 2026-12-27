"""Password hashing (Argon2id), opaque tokens, digests, CSRF, rate limits, and log redaction."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import defaultdict, deque

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError, InvalidHashError

_HASHER = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=2, hash_len=32, salt_len=16)


def hash_password(password: str) -> str:
    return _HASHER.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    if not password_hash or not password:
        return False
    try:
        return _HASHER.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def generate_token(nbytes: int = 32) -> str:
    """Generate a URL-safe opaque random token (default 32 bytes)."""
    return secrets.token_urlsafe(nbytes)


def hash_token(raw_token: str) -> str:
    """SHA-256 hex digest of an opaque token or confirmation ID."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def constant_time_equal(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class SlidingWindowRateLimiter:
    """In-memory per-key sliding window rate limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, limit: int, window_seconds: float) -> bool:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            dq = self._buckets[key]
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return False
            dq.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


_SECRET_PATTERNS = [
    re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
    re.compile(r"(gsk_[A-Za-z0-9]+)"),
    re.compile(r'("?(?:token|confirmation_id|password|api_key|secret)"?\s*[:=]\s*"?)[^"\s,&}]+', re.IGNORECASE),
]


def redact_text(value: str) -> str:
    """Redact credentials, bearer tokens, confirmation IDs, and API keys from log strings."""
    if not value:
        return value
    out = value
    for pat in _SECRET_PATTERNS:
        out = pat.sub(r"\1[REDACTED]" if pat.groups >= 1 and "gsk_" not in pat.pattern else "[REDACTED]", out)
    return out
