"""Self-contained RFC 6238 TOTP helpers.

The Node backend implemented this with a small dependency; here it is a few
lines of stdlib so the Python service does not need another package. Secrets
are base32 (what authenticator apps and otpauth:// URIs expect), codes are
SHA-1 / 6 digits / 30 second steps, matching Google Authenticator, Authy, etc.
"""

import base64
import hashlib
import hmac
import io
import secrets
import struct
import time
from urllib.parse import quote

ISSUER = "TradeHub"
STEP_SECONDS = 30
DIGITS = 6


def base32_encode(data: bytes) -> str:
    return base64.b32encode(data).decode("ascii").rstrip("=")


def base32_decode(secret: str) -> bytes:
    s = (secret or "").strip().replace(" ", "").upper()
    pad = "=" * ((8 - len(s) % 8) % 8)
    return base64.b32decode(s + pad)


def generate_secret(length: int = 20) -> str:
    return base32_encode(secrets.token_bytes(length))


def _hotp(key: bytes, counter: int) -> str:
    message = struct.pack(">Q", counter)
    digest = hmac.new(key, message, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** DIGITS)).zfill(DIGITS)


def generate_totp(secret: str, timestamp: int | float | None = None) -> str:
    ts = int(timestamp if timestamp is not None else time.time())
    return _hotp(base32_decode(secret), ts // STEP_SECONDS)


def verify_totp(secret: str, code: str, window: int = 1, timestamp=None) -> bool:
    """Accept the current step and +/- `window` steps to absorb clock drift."""
    if not secret:
        return False
    candidate = str(code or "").strip().replace(" ", "")
    if not candidate.isdigit():
        return False
    try:
        key = base32_decode(secret)
    except Exception:
        return False
    ts = int(timestamp if timestamp is not None else time.time())
    counter = ts // STEP_SECONDS
    for offset in range(-window, window + 1):
        if hmac.compare_digest(_hotp(key, counter + offset), candidate):
            return True
    return False


def otpauth_url(secret: str, account: str = "user", issuer: str = ISSUER) -> str:
    label = quote(f"{issuer}:{account or 'user'}", safe="")
    return (
        f"otpauth://totp/{label}?secret={secret}"
        f"&issuer={quote(issuer)}&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}"
    )


def qr_data_url(otpauth: str) -> str:
    """Render the otpauth URI as a PNG data URL for an <img> tag.

    qrcode/Pillow are optional at import time so a missing optional dependency
    degrades to the manual secret instead of breaking the whole 2FA module.
    """
    if not otpauth:
        return ""
    try:
        import qrcode

        image = qrcode.make(otpauth)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        return f"data:image/png;base64,{encoded}"
    except Exception:
        return ""


def generate_backup_codes(count: int = 8) -> list[str]:
    codes = []
    for _ in range(count):
        raw = secrets.token_hex(5)
        codes.append(f"{raw[:5]}-{raw[5:]}")
    return codes


def hash_backup_code(code: str) -> str:
    normalized = "".join((code or "").lower().split()).replace("-", "")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def hash_backup_codes(codes: list[str]) -> list[str]:
    return [hash_backup_code(code) for code in codes]


def consume_backup_code(hashed_codes: list[str], code: str) -> list[str] | None:
    """Return the remaining hashes when `code` matches, otherwise None."""
    digest = hash_backup_code(code)
    for index, stored in enumerate(hashed_codes):
        if hmac.compare_digest(stored, digest):
            return hashed_codes[:index] + hashed_codes[index + 1:]
    return None
