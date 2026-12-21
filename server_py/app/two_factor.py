"""Two-factor authentication shared by user and admin accounts.

Factors supported:
  * TOTP (authenticator app) using the stdlib implementation in totp.py
  * one-time codes emailed to the account address (email_otp_codes table)
  * single-use backup codes (hashed at rest)

Challenge state between the password step and the code step is a short-lived
JWT with a `purpose` claim, so it cannot be replayed as an access token.
"""

import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from datetime import timedelta

import jwt

from . import config, db, email as mailer, security, totp

logger = logging.getLogger("tradehub")

CHALLENGE_TTL_SECONDS = 5 * 60
EMAIL_CODE_TTL_MINUTES = 10
EMAIL_CODE_MAX_ATTEMPTS = 5
EMAIL_CODE_PURPOSE = "2fa_login"

USER_LOGIN_PURPOSE = "2fa_login"
USER_ENROLL_PURPOSE = "2fa_enroll"
ADMIN_LOGIN_PURPOSE = "admin_2fa_login"
ADMIN_SETUP_PURPOSE = "admin_2fa_setup"


def _pepper() -> str:
    return config.OTP_PEPPER or f"{config.JWT_SECRET}:2fa"


def _hash_code(code: str) -> str:
    return hmac.new(
        _pepper().encode("utf-8"), str(code or "").strip().encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _dev_email_codes() -> bool:
    return bool(config.ALLOW_DEV_TOKENS and not config.IS_PRODUCTION)


def email_available() -> bool:
    return bool(config.EMAIL_CONFIGURED or _dev_email_codes())


def create_challenge(user_id: str, purpose: str) -> str:
    payload = {
        "userId": user_id,
        "purpose": purpose,
        "exp": int(time.time()) + CHALLENGE_TTL_SECONDS,
    }
    return jwt.encode(payload, config.JWT_SECRET, algorithm="HS256")


def decode_challenge(token: str, purpose: str) -> str | None:
    try:
        payload = jwt.decode(token or "", config.JWT_SECRET, algorithms=["HS256"])
    except Exception:
        return None
    if payload.get("purpose") != purpose or not payload.get("userId"):
        return None
    return payload["userId"]


def user_enabled(user: dict | None) -> bool:
    return bool((user or {}).get("two_factor_enabled"))


def strip_secrets(user: dict) -> dict:
    user.pop("password", None)
    user.pop("two_factor_secret", None)
    user.pop("two_factor_backup_codes", None)
    return user


def _load_backup_hashes(raw) -> list[str]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def backup_codes_remaining(user: dict | None) -> int:
    return len(_load_backup_hashes((user or {}).get("two_factor_backup_codes")))


def methods(user: dict | None) -> list[str]:
    available = ["totp", "backup"]
    if email_available() and (user or {}).get("email"):
        available.insert(1, "email")
    return available


def login_gate(user: dict) -> dict | None:
    """Return a challenge payload when this login still needs a second step."""
    if user_enabled(user):
        return {
            "twoFactorRequired": True,
            "challengeToken": create_challenge(user["id"], USER_LOGIN_PURPOSE),
            "methods": methods(user),
        }
    if config.REQUIRE_USER_2FA:
        return {
            "twoFactorEnrollRequired": True,
            "enrollToken": create_challenge(user["id"], USER_ENROLL_PURPOSE),
        }
    return None


def status(user: dict) -> dict:
    return {
        "enabled": user_enabled(user),
        "backupCodesRemaining": backup_codes_remaining(user),
        "emailAvailable": email_available(),
        "required": bool(config.REQUIRE_USER_2FA),
    }


def start_setup(user: dict) -> dict:
    if user_enabled(user):
        raise ValueError("Two-factor authentication is already enabled")
    secret = totp.generate_secret()
    db.run(
        "UPDATE users SET two_factor_secret = ?, updated_at = datetime('now') WHERE id = ?",
        (secret, user["id"]),
    )
    url = totp.otpauth_url(secret, account=user.get("email") or user["id"])
    return {
        "secret": secret,
        "otpauthUrl": url,
        "qrDataUrl": totp.qr_data_url(url),
        "issuer": totp.ISSUER,
        "account": user.get("email") or user["id"],
    }


def enable(user_id: str, code: str) -> dict:
    user = db.get("SELECT * FROM users WHERE id = ?", (user_id,))
    if not user:
        raise ValueError("Account not found")
    secret = user.get("two_factor_secret") or ""
    if not secret:
        raise ValueError("Start two-factor setup first")
    if not totp.verify_totp(secret, code):
        raise ValueError("Invalid authentication code")
    plain_codes = totp.generate_backup_codes()
    hashed = json.dumps(totp.hash_backup_codes(plain_codes))
    db.run(
        "UPDATE users SET two_factor_enabled = 1, two_factor_backup_codes = ?, "
        "updated_at = datetime('now') WHERE id = ?",
        (hashed, user_id),
    )
    return {"enabled": True, "backupCodes": plain_codes}


def disable(user_id: str) -> None:
    db.run(
        "UPDATE users SET two_factor_enabled = 0, two_factor_secret = '', "
        "two_factor_backup_codes = '[]', updated_at = datetime('now') WHERE id = ?",
        (user_id,),
    )
    db.run(
        "UPDATE email_otp_codes SET consumed = 1 WHERE user_id = ? AND consumed = 0",
        (user_id,),
    )


def regenerate_backup_codes(user_id: str) -> list[str]:
    plain_codes = totp.generate_backup_codes()
    db.run(
        "UPDATE users SET two_factor_backup_codes = ?, updated_at = datetime('now') WHERE id = ?",
        (json.dumps(totp.hash_backup_codes(plain_codes)), user_id),
    )
    return plain_codes


def verify_password(user: dict, password: str) -> bool:
    return bool(password) and security.verify_password(password, user.get("password") or "")


def issue_email_code(user: dict) -> dict | None:
    """Create and email a login code. None means email is unavailable."""
    if not email_available() or not user.get("email"):
        return None
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.run(
        "UPDATE email_otp_codes SET consumed = 1 WHERE user_id = ? AND purpose = ? AND consumed = 0",
        (user["id"], EMAIL_CODE_PURPOSE),
    )
    db.run(
        "INSERT INTO email_otp_codes (id, user_id, email, purpose, code_hash, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            str(uuid.uuid4()),
            user["id"],
            user.get("email") or "",
            EMAIL_CODE_PURPOSE,
            _hash_code(code),
            security.sql_timestamp(timedelta(minutes=EMAIL_CODE_TTL_MINUTES)),
        ),
    )
    sent = mailer.send_two_factor_code_email(user["email"], code)
    if not sent and not _dev_email_codes():
        return None
    return {"sent": sent, "devCode": code if _dev_email_codes() else None}


def consume_email_code(user_id: str, code: str) -> bool:
    candidate = str(code or "").strip()
    if not candidate.isdigit():
        return False
    row = db.get(
        "SELECT * FROM email_otp_codes WHERE user_id = ? AND purpose = ? AND consumed = 0 "
        "ORDER BY created_at DESC LIMIT 1",
        (user_id, EMAIL_CODE_PURPOSE),
    )
    if not row:
        return False
    if str(row["expires_at"]) <= security.sql_timestamp():
        db.run("UPDATE email_otp_codes SET consumed = 1 WHERE id = ?", (row["id"],))
        return False
    attempts = int(row["attempts"] or 0)
    if attempts >= EMAIL_CODE_MAX_ATTEMPTS:
        db.run("UPDATE email_otp_codes SET consumed = 1 WHERE id = ?", (row["id"],))
        return False
    if not hmac.compare_digest(row["code_hash"], _hash_code(candidate)):
        attempts += 1
        db.run(
            "UPDATE email_otp_codes SET attempts = ?, consumed = ? WHERE id = ?",
            (attempts, 1 if attempts >= EMAIL_CODE_MAX_ATTEMPTS else 0, row["id"]),
        )
        return False
    db.run("UPDATE email_otp_codes SET consumed = 1 WHERE id = ?", (row["id"],))
    return True


def consume_code(user: dict, code: str) -> bool:
    """Accept a TOTP code, emailed code, or single-use backup code."""
    candidate = str(code or "").strip()
    if not candidate:
        return False
    secret = user.get("two_factor_secret") or ""
    if secret and totp.verify_totp(secret, candidate):
        return True
    if candidate.isdigit() and consume_email_code(user["id"], candidate):
        return True
    remaining = totp.consume_backup_code(
        _load_backup_hashes(user.get("two_factor_backup_codes")), candidate
    )
    if remaining is not None:
        db.run(
            "UPDATE users SET two_factor_backup_codes = ?, updated_at = datetime('now') WHERE id = ?",
            (json.dumps(remaining), user["id"]),
        )
        return True
    return False
