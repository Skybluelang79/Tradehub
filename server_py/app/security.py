import hashlib
import hmac
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt

from . import config, db

ACCESS_TOKEN_TTL_SECONDS = 15 * 60
REFRESH_TOKEN_TTL = timedelta(days=30)
ACCESS_COOKIE = "th_access"
REFRESH_COOKIE = "th_refresh"
CSRF_COOKIE = "th_csrf"


def utc_now_ts():
    return int(time.time())


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sql_timestamp(delta=timedelta()):
    # SQLite's datetime('now') renders as "YYYY-MM-DD HH:MM:SS", so expiry
    # columns have to use the same shape or string comparisons against
    # datetime('now') always come out true (the 'T' sorts after the space).
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%d %H:%M:%S")


def hash_password(password):
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=10)).decode("utf-8")


def verify_password(password, hashed):
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))
    except ValueError:
        return False


def generate_token(user_id, **extra):
    row = db.get("SELECT token_version FROM users WHERE id = ?", (user_id,))
    payload = {
        "userId": user_id,
        "exp": int(time.time()) + ACCESS_TOKEN_TTL_SECONDS,
        "tokenVersion": int((row or {}).get("token_version") or 0),
    }
    payload.update(extra)
    return jwt.encode(payload, config.JWT_SECRET, algorithm="HS256")


def decode_token(token):
    return jwt.decode(token, config.JWT_SECRET, algorithms=["HS256"])


def _hash_refresh_token(token: str) -> str:
    return hmac.new(config.REFRESH_SECRET.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def _refresh_row(token: str):
    token_hash = _hash_refresh_token(token)
    row = db.get(
        'SELECT * FROM refresh_tokens WHERE token = ? AND revoked = 0 AND expires_at > datetime("now")',
        (token_hash,),
    )
    if row:
        return row
    # Backward compatibility for pre-hash tokens already in the database.
    return db.get(
        'SELECT * FROM refresh_tokens WHERE token = ? AND revoked = 0 AND expires_at > datetime("now")',
        (token,),
    )


def issue_session_tokens(user_id: str, *, rotate_from: str | None = None):
    access_token = generate_token(user_id)
    refresh_token = secrets.token_urlsafe(48)
    refresh_id = str(uuid.uuid4())
    expires_at = sql_timestamp(REFRESH_TOKEN_TTL)
    with db.transaction():
        if rotate_from:
            claimed = db.run(
                "UPDATE refresh_tokens SET revoked = 1 WHERE token IN (?, ?) AND revoked = 0",
                (_hash_refresh_token(rotate_from), rotate_from),
            )
            if not claimed.get("changes"):
                raise ValueError("invalid_refresh")
        db.run(
            "INSERT INTO refresh_tokens (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            (refresh_id, user_id, _hash_refresh_token(refresh_token), expires_at),
        )
    return {"token": access_token, "refreshToken": refresh_token}


def rotate_session_tokens(refresh_token: str):
    row = _refresh_row(refresh_token)
    if not row:
        raise ValueError("invalid_refresh")
    user = db.get("SELECT id, status, token_version FROM users WHERE id = ?", (row["user_id"],))
    if not user:
        raise ValueError("invalid_refresh")
    if user["status"] in ("banned", "suspended"):
        raise PermissionError(user["status"])
    tokens = issue_session_tokens(user["id"], rotate_from=refresh_token)
    tokens["user_id"] = user["id"]
    return tokens


def revoke_refresh_token(refresh_token: str | None):
    if not refresh_token:
        return
    db.run(
        "UPDATE refresh_tokens SET revoked = 1 WHERE token IN (?, ?)",
        (_hash_refresh_token(refresh_token), refresh_token),
    )


def generate_refresh_token(user_id):
    # Legacy helper retained for compatibility; prefer issue_session_tokens().
    return issue_session_tokens(user_id)["refreshToken"]


def set_auth_cookies(response, access_token: str, refresh_token: str):
    secure = config.IS_PRODUCTION
    response.set_cookie(ACCESS_COOKIE, access_token, httponly=True, secure=secure, samesite="lax", max_age=ACCESS_TOKEN_TTL_SECONDS, path="/")
    response.set_cookie(REFRESH_COOKIE, refresh_token, httponly=True, secure=secure, samesite="lax", max_age=int(REFRESH_TOKEN_TTL.total_seconds()), path="/api/auth")
    response.set_cookie(CSRF_COOKIE, secrets.token_urlsafe(24), httponly=False, secure=secure, samesite="lax", max_age=int(REFRESH_TOKEN_TTL.total_seconds()), path="/")


def clear_auth_cookies(response):
    response.delete_cookie(ACCESS_COOKIE, path="/")
    response.delete_cookie(REFRESH_COOKIE, path="/api/auth")
    response.delete_cookie(CSRF_COOKIE, path="/")