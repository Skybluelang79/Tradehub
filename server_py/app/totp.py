import base64
import hashlib
import hmac
import os
import time
from urllib.parse import quote

DEFAULT_ISSUER = "TradeHub"


def _b32_decode(value):
    cleaned = "".join(ch for ch in str(value or "").upper() if ch.isalnum())
    padding = "=" * ((8 - len(cleaned) % 8) % 8)
    return base64.b32decode(cleaned + padding, casefold=True)


def _b32_encode(raw):
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def generate_secret(nbytes=20):
    return _b32_encode(os.urandom(nbytes))


def _totp(secret, counter, digits=6):
    key = _b32_decode(secret)
    msg = counter.to_bytes(8, "big")
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = int.from_bytes(digest[offset:offset + 4], "big") & 0x7FFFFFFF
    return str(code % (10 ** digits)).zfill(digits)


def generate_totp(secret, timestamp=None, step=30, digits=6):
    ts = int(time.time() if timestamp is None else timestamp)
    return _totp(secret, ts // step, digits)


def verify_totp(secret, token, window=1, step=30, digits=6):
    value = "".join(ch for ch in str(token or "") if ch.isdigit())
    if not secret or len(value) != digits:
        return False
    now = int(time.time())
    counter = now // step
    for offset in range(-window, window + 1):
        candidate = _totp(secret, counter + offset, digits)
        if hmac.compare_digest(candidate, value):
            return True
    return False


def otpauth_url(secret, label, issuer=DEFAULT_ISSUER):
    account = label or "account"
    return (
        f"otpauth://totp/{quote(f'{issuer}:{account}')}?"
        f"secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30"
    )


def generate_backup_codes(count=8):
    plain = []
    hashed = []
    for _ in range(count):
        raw = os.urandom(5).hex().upper()
        code = f"{raw[:5]}-{raw[5:10]}"
        plain.append(code)
        hashed.append(hash_backup_code(code))
    return {"plain": plain, "hashed": hashed}


def normalize_backup_code(code):
    return "".join(ch for ch in str(code or "").upper() if ch.isalnum())


def hash_backup_code(code):
    return hashlib.sha256(normalize_backup_code(code).encode("utf-8")).hexdigest()


def consume_backup_code(hashed_json, code):
    import json
    try:
        hashes = json.loads(hashed_json or "[]")
    except Exception:
        hashes = []
    target = hash_backup_code(code)
    if target not in hashes:
        return None
    hashes.remove(target)
    return hashes
