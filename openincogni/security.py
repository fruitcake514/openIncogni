"""Security primitives: password hashing, encrypted secrets, TOTP, CSRF and rate limiting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import struct
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken
from werkzeug.security import check_password_hash, generate_password_hash

# A small blocklist of the passwords people actually pick. Length does most of the work.
COMMON_PASSWORDS = {
    'password', 'password1', 'password123', '1234567890', '12345678', '123456789', 'qwertyuiop',
    'qwerty123', 'letmein123', 'welcome123', 'admin12345', 'iloveyou123', 'changeme123',
    'abc1234567', 'football123', 'monkey12345', 'dragon12345', 'sunshine123', 'princess123',
    'openincogni', 'incogni12345', 'delteme12345', 'passw0rd123', 'qwerty12345', '1q2w3e4r5t',
}


def hash_password(password: str) -> str:
    return generate_password_hash(password, method='scrypt', salt_length=16)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return check_password_hash(password_hash, password)
    except (ValueError, TypeError):
        return False


def password_problem(password: str) -> str | None:
    """Return a human-readable reason the password is not acceptable, or None."""
    password = password or ''
    if len(password) < 10:
        return 'Use at least 10 characters.'
    if len(password) > 200:
        return 'Use at most 200 characters.'
    if password.lower() in COMMON_PASSWORDS:
        return 'That password is too common. Pick something less predictable.'
    if len(set(password)) < 4:
        return 'Use a less repetitive password.'
    return None


def password_strength(password: str) -> int:
    """A rough 0-100 strength indicator for the sign-up form."""
    password = password or ''
    if not password:
        return 0
    pools = sum(
        1
        for pattern in (r'[a-z]', r'[A-Z]', r'\d', r'[^A-Za-z0-9]')
        if re.search(pattern, password)
    )
    score = min(55, len(password) * 4) + pools * 10
    if len(password) >= 16:
        score += 10
    return min(100, score)


class SecretBox:
    """Authenticated encryption at rest for API keys, mailbox passwords and TOTP secrets."""

    def __init__(self, secret_key: str):
        material = (secret_key or '').encode('utf-8')
        key = hashlib.sha256(material + b'\0openincogni-secretbox-v1').digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(key))

    def encrypt(self, value: str | None) -> str | None:
        if value is None or value == '':
            return None
        return self._fernet.encrypt(str(value).encode('utf-8')).decode('ascii')

    def decrypt(self, token: str | None) -> str | None:
        if not token:
            return None
        try:
            return self._fernet.decrypt(token.encode('ascii')).decode('utf-8')
        except (InvalidToken, ValueError, TypeError):
            return None


def new_token(nbytes: int = 24) -> str:
    return secrets.token_urlsafe(nbytes)


def new_identity_id() -> str:
    return secrets.token_hex(8)


def new_session_id() -> str:
    return secrets.token_urlsafe(32)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


# --- TOTP (RFC 6238) -------------------------------------------------------------------------

def generate_totp_secret() -> str:
    return base64.b32encode(os.urandom(20)).decode('ascii').rstrip('=')


def _b32decode(secret: str) -> bytes:
    clean = re.sub(r'\s+', '', secret).upper()
    padding = '=' * ((8 - len(clean) % 8) % 8)
    return base64.b32decode(clean + padding)


def totp_at(secret: str, for_time: float | None = None, step: int = 30, digits: int = 6) -> str:
    moment = time.time() if for_time is None else for_time
    counter = int(moment // step)
    digest = hmac.new(_b32decode(secret), struct.pack('>Q', counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10 ** digits)).zfill(digits)


def verify_totp(secret: str, code: str, window: int = 1, now: float | None = None) -> bool:
    code = re.sub(r'\s+', '', str(code or ''))
    if not secret or not re.fullmatch(r'\d{6}', code):
        return False
    moment = time.time() if now is None else now
    try:
        return any(
            hmac.compare_digest(totp_at(secret, moment + offset * 30), code)
            for offset in range(-window, window + 1)
        )
    except Exception:
        return False


def totp_uri(secret: str, email: str, issuer: str = 'OpenIncogni') -> str:
    from urllib.parse import quote

    label = quote(issuer + ':' + email)
    return (
        'otpauth://totp/' + label
        + '?secret=' + secret + '&issuer=' + quote(issuer)
        + '&algorithm=SHA1&digits=6&period=30'
    )


def generate_recovery_codes(count: int = 8) -> list[str]:
    codes = []
    for _ in range(count):
        raw = secrets.token_hex(4).upper()
        codes.append(raw[:4] + '-' + raw[4:])
    return codes


# --- Rate limiting ---------------------------------------------------------------------------

class SlidingWindowLimiter:
    """In-process limiter for login, registration and other sensitive endpoints."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window: float) -> bool:
        now = time.monotonic()
        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] <= now - window:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(now)
            return True

    def retry_after(self, key: str, window: float) -> int:
        now = time.monotonic()
        with self._lock:
            bucket = self._hits.get(key)
            if not bucket:
                return 0
            remaining = window - (now - bucket[0])
            return max(0, int(remaining + 0.999))

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


limiter = SlidingWindowLimiter()


# --- Redirects / URLs ------------------------------------------------------------------------

def safe_next_url(target: str | None, fallback: str = '/app') -> str:
    if not target:
        return fallback
    target = str(target).strip()
    if not target.startswith('/') or target.startswith('//') or '\\' in target:
        return fallback
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return fallback
    return target


def valid_http_url(value: str) -> bool:
    try:
        parsed = urlparse(str(value or '').strip())
    except ValueError:
        return False
    return parsed.scheme in ('http', 'https') and bool(parsed.netloc) and not any(c.isspace() for c in str(value))
