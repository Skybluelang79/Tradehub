import logging
import re
import uuid
from datetime import timedelta
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, HTTPException

from .. import config, db, email as mailer, security, two_factor
from ..deps import require_user
from ..referrals import apply_referral
from ..validation import EMAIL_RE, username_error, raise_validation

logger = logging.getLogger("tradehub")

router = APIRouter()

PHONE_RE = re.compile(r"^\+?[0-9()\-\s]{7,20}$")

LOGIN_PROFILE = "id, name, username, email, avatar, bio, phone, verified, rating, review_count, created_at"


def _iso(delta):
    return security.sql_timestamp(delta)


def _dev_mode():
    return config.ALLOW_DEV_TOKENS and config.IS_PRODUCTION is False and not config.EMAIL_CONFIGURED


def _validate_profile_fields(*, name=None, username=None, bio=None, phone=None, avatar=None, location=None):
    details = []
    if name is not None:
        name = str(name).strip()
        if not name or len(name) > 100:
            details.append("name: Name must be 1-100 characters")
    if username is not None:
        username = str(username).strip()
        if username:
            err = username_error(username)
            if err:
                details.append(f"username: {err}")
    if bio is not None and len(str(bio)) > 500:
        details.append("bio: Bio must be at most 500 characters")
    if phone is not None:
        phone = str(phone).strip()
        if phone and not PHONE_RE.match(phone):
            details.append("phone: Invalid phone number")
    if avatar is not None:
        avatar = str(avatar).strip()
        if avatar and not (avatar.startswith("https://") or avatar.startswith("http://") or avatar.startswith("/uploads/")):
            details.append("avatar: Avatar must be an uploaded image URL")
        if len(avatar) > 500:
            details.append("avatar: Avatar URL is too long")
    if location is not None:
        if not isinstance(location, dict):
            details.append("location: Location must be an object")
        else:
            addr = str(location.get("address") or "")
            if len(addr) > 200:
                details.append("location.address: Address is too long")
            for key in ("lat", "lng"):
                if key in location and location[key] is not None and location[key] != "":
                    try:
                        val = float(location[key])
                    except (TypeError, ValueError):
                        details.append(f"location.{key}: Must be a number")
                        continue
                    if key == "lat" and not (-90 <= val <= 90):
                        details.append("location.lat: Must be between -90 and 90")
                    if key == "lng" and not (-180 <= val <= 180):
                        details.append("location.lng: Must be between -180 and 180")
    if details:
        raise_validation(details)


def _ensure_username_available(username, *, exclude_user_id=None):
    username = str(username or "").strip()
    if not username:
        return
    row = db.get("SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (username,))
    if row and row["id"] != exclude_user_id:
        raise HTTPException(status_code=409, detail={"error": "Username already taken"})


@router.post("/signup", status_code=201)
def signup(body: dict = Body(...)):
    name = (body.get("name") or "").strip()
    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    username = (body.get("username") or "").strip()
    referral_code = body.get("referralCode") or ""

    details = []
    if not name or len(name) > 100:
        details.append("name: Name is required")
    if not EMAIL_RE.match(email):
        details.append("email: Invalid email address")
    if len(password) < 6 or len(password) > 128:
        details.append("password: Password must be at least 6 characters")
    if len(referral_code) > 30:
        details.append("referralCode: must be at most 30 characters")
    if details:
        raise_validation(details)
    _validate_profile_fields(name=name, username=username or None)

    if db.get("SELECT id FROM users WHERE email = ?", (email,)):
        raise HTTPException(status_code=409, detail={"error": "Email already registered"})
    _ensure_username_available(username)

    user_id = str(uuid.uuid4())
    avatar = f"https://api.dicebear.com/7.x/avataaars/svg?seed={quote(name, safe='')}"
    try:
        db.run(
            "INSERT INTO users (id, name, username, email, password, avatar) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, name, username, email, security.hash_password(password), avatar),
        )
    except Exception as err:
        if "UNIQUE" in str(err).upper():
            raise HTTPException(status_code=409, detail={"error": "Email or username already registered"})
        raise

    if referral_code:
        try:
            apply_referral(user_id, referral_code)
        except Exception as err:
            logger.warning("Referral apply failed: %s", err)

    verify_token = str(uuid.uuid4())
    db.run(
        "INSERT INTO email_verifications (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
        (str(uuid.uuid4()), user_id, verify_token, _iso(timedelta(days=1))),
    )
    mailer.send_verification_email(email, verify_token)

    db.run("INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (user_id,))
    db.run(
        "INSERT OR IGNORE INTO subscriptions (id, user_id, plan, status, trial_end) VALUES (?, ?, 'premium', 'trial', datetime('now', '+90 days'))",
        (str(uuid.uuid4()), user_id),
    )

    token = security.generate_token(user_id)
    refresh_token = security.generate_refresh_token(user_id)
    user = db.get(f"SELECT {LOGIN_PROFILE} FROM users WHERE id = ?", (user_id,))

    payload = {"token": token, "refreshToken": refresh_token, "user": user}
    if _dev_mode():
        payload["devVerifyToken"] = verify_token
    return payload


@router.post("/login")
def login(body: dict = Body(...)):
    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""

    details = []
    if not EMAIL_RE.match(email):
        details.append("email: Invalid email address")
    if not password:
        details.append("password: Password is required")
    if details:
        raise_validation(details)

    user = db.get("SELECT * FROM users WHERE email = ?", (email,))
    if not user or not security.verify_password(password, user["password"]):
        raise HTTPException(status_code=401, detail={"error": "Invalid email or password"})

    if user["status"] == "banned":
        raise HTTPException(status_code=403, detail={"error": "Your account has been banned", "reason": user.get("banned_reason", "")})
    if user["status"] == "suspended":
        raise HTTPException(status_code=403, detail={"error": "Your account has been suspended", "reason": user.get("banned_reason", "")})

    gate = two_factor.login_gate(user)
    if gate:
        return gate
    return _session_payload(user)


def _session_payload(user):
    token = security.generate_token(user["id"])
    refresh_token = security.generate_refresh_token(user["id"])
    safe_user = two_factor.strip_secrets(dict(user))
    return {"token": token, "refreshToken": refresh_token, "user": safe_user}


def _challenge_user(token, purpose):
    user_id = two_factor.decode_challenge(token, purpose)
    if not user_id:
        raise HTTPException(
            status_code=401,
            detail={"error": "Your verification session expired. Please sign in again."},
        )
    user = db.get("SELECT * FROM users WHERE id = ?", (user_id,))
    if not user:
        raise HTTPException(
            status_code=401,
            detail={"error": "Your verification session expired. Please sign in again."},
        )
    if user["status"] == "banned":
        raise HTTPException(status_code=403, detail={"error": "Your account has been banned", "reason": user.get("banned_reason", "")})
    if user["status"] == "suspended":
        raise HTTPException(status_code=403, detail={"error": "Your account has been suspended", "reason": user.get("banned_reason", "")})
    return user


@router.post("/2fa/verify-login")
def verify_two_factor_login(body: dict = Body(...)):
    user = _challenge_user(body.get("challengeToken"), two_factor.USER_LOGIN_PURPOSE)
    code = (body.get("code") or "").strip()
    if not user["two_factor_enabled"]:
        return _session_payload(user)
    if not code:
        raise HTTPException(status_code=400, detail={"error": "Enter your authentication code"})
    if not two_factor.consume_code(user, code):
        raise HTTPException(status_code=401, detail={"error": "Invalid authentication code"})
    return _session_payload(user)


@router.post("/2fa/request-email")
def request_two_factor_email(body: dict = Body(...)):
    user = _challenge_user(body.get("challengeToken"), two_factor.USER_LOGIN_PURPOSE)
    if not user["two_factor_enabled"]:
        raise HTTPException(status_code=400, detail={"error": "Two-factor authentication is not enabled"})
    result = two_factor.issue_email_code(user)
    if result is None:
        raise HTTPException(status_code=503, detail={"error": "Email verification is not available right now"})
    payload = {"message": "We emailed you a 6-digit code"}
    if result.get("devCode"):
        payload["devCode"] = result["devCode"]
    return payload


@router.post("/2fa/enroll-setup")
def enroll_setup(body: dict = Body(...)):
    user = _challenge_user(body.get("enrollToken"), two_factor.USER_ENROLL_PURPOSE)
    try:
        return two_factor.start_setup(user)
    except ValueError as err:
        raise HTTPException(status_code=400, detail={"error": str(err)})


@router.post("/2fa/enroll-confirm")
def enroll_confirm(body: dict = Body(...)):
    user = _challenge_user(body.get("enrollToken"), two_factor.USER_ENROLL_PURPOSE)
    code = (body.get("code") or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail={"error": "Enter your authentication code"})
    try:
        result = two_factor.enable(user["id"], code)
    except ValueError as err:
        raise HTTPException(status_code=401, detail={"error": str(err)})
    user = db.get("SELECT * FROM users WHERE id = ?", (user["id"],))
    payload = _session_payload(user)
    payload["backupCodes"] = result["backupCodes"]
    return payload


@router.get("/2fa/status")
def two_factor_status(user: dict = Depends(require_user)):
    row = db.get("SELECT * FROM users WHERE id = ?", (user["id"],))
    return two_factor.status(row)


@router.post("/2fa/setup")
def two_factor_setup(user: dict = Depends(require_user)):
    row = db.get("SELECT * FROM users WHERE id = ?", (user["id"],))
    try:
        return two_factor.start_setup(row)
    except ValueError as err:
        raise HTTPException(status_code=400, detail={"error": str(err)})


@router.post("/2fa/enable")
def two_factor_enable(user: dict = Depends(require_user), body: dict = Body(...)):
    code = (body.get("code") or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail={"error": "Enter your authentication code"})
    try:
        return two_factor.enable(user["id"], code)
    except ValueError as err:
        raise HTTPException(status_code=401, detail={"error": str(err)})


@router.post("/2fa/disable")
def two_factor_disable(user: dict = Depends(require_user), body: dict = Body(...)):
    row = db.get("SELECT * FROM users WHERE id = ?", (user["id"],))
    if not two_factor.user_enabled(row):
        raise HTTPException(status_code=400, detail={"error": "Two-factor authentication is not enabled"})
    if not two_factor.verify_password(row, body.get("password") or ""):
        raise HTTPException(status_code=401, detail={"error": "Incorrect password"})
    if not two_factor.consume_code(row, (body.get("code") or "").strip()):
        raise HTTPException(status_code=401, detail={"error": "Invalid authentication code"})
    two_factor.disable(user["id"])
    return {"success": True, "enabled": False}


@router.post("/2fa/backup-codes")
def two_factor_backup_codes(user: dict = Depends(require_user), body: dict = Body(...)):
    row = db.get("SELECT * FROM users WHERE id = ?", (user["id"],))
    if not two_factor.user_enabled(row):
        raise HTTPException(status_code=400, detail={"error": "Two-factor authentication is not enabled"})
    if not two_factor.verify_password(row, body.get("password") or ""):
        raise HTTPException(status_code=401, detail={"error": "Incorrect password"})
    if not two_factor.consume_code(row, (body.get("code") or "").strip()):
        raise HTTPException(status_code=401, detail={"error": "Invalid authentication code"})
    return {"backupCodes": two_factor.regenerate_backup_codes(user["id"])}


@router.post("/refresh")
def refresh(body: dict = Body(...)):
    refresh_token = body.get("refreshToken")
    if not refresh_token:
        raise HTTPException(status_code=400, detail={"error": "Refresh token required"})

    with db.transaction():
        stored = db.get(
            'SELECT rt.id, rt.user_id, u.status FROM refresh_tokens rt '
            'JOIN users u ON u.id = rt.user_id '
            'WHERE rt.token = ? AND rt.revoked = 0 AND rt.expires_at > datetime("now")',
            (refresh_token,),
        )
        if not stored:
            raise HTTPException(status_code=401, detail={"error": "Invalid or expired refresh token"})
        if stored["status"] == "banned":
            raise HTTPException(status_code=403, detail={"error": "Your account has been banned"})
        if stored["status"] == "suspended":
            raise HTTPException(status_code=403, detail={"error": "Your account has been suspended"})
        claim = db.run(
            "UPDATE refresh_tokens SET revoked = 1 WHERE id = ? AND revoked = 0",
            (stored["id"],),
        )
        if not claim.get("changes"):
            raise HTTPException(status_code=401, detail={"error": "Invalid or expired refresh token"})
        access_token = security.generate_token(stored["user_id"])
        new_refresh = security.generate_refresh_token(stored["user_id"])
    return {"token": access_token, "refreshToken": new_refresh}


@router.post("/logout")
def logout(user: dict = Depends(require_user), body: dict = Body(default={})):
    refresh_token = body.get("refreshToken")
    if refresh_token:
        db.run("UPDATE refresh_tokens SET revoked = 1 WHERE token = ?", (refresh_token,))
    return {"success": True}


@router.get("/search")
def search_users(q: str = "", page: int = 1, limit: int = 20):
    if not q or len(q.strip()) < 2:
        raise HTTPException(status_code=400, detail={"error": "Search query must be at least 2 characters"})
    offset = (page - 1) * limit
    users = db.all(
        "SELECT id, name, avatar, bio, verified, rating, review_count FROM users WHERE name LIKE ? ORDER BY rating DESC LIMIT ? OFFSET ?",
        (f"%{q.strip()}%", limit, offset),
    )
    total = db.get("SELECT COUNT(*) as count FROM users WHERE name LIKE ?", (f"%{q.strip()}%",))
    return {"users": users, "total": total["count"]}


@router.get("/batch")
def batch_users(ids: str = ""):
    if not ids:
        raise HTTPException(status_code=400, detail={"error": "ids query parameter required (comma-separated)"})
    id_list = [x.strip() for x in ids.split(",") if x.strip()]
    if not id_list:
        return {"users": []}
    if len(id_list) > 100:
        raise HTTPException(status_code=400, detail={"error": "Too many ids (max 100)"})
    placeholders = ",".join("?" for _ in id_list)
    users = db.all(
        f"SELECT id, name, avatar, bio, verified, rating, review_count FROM users WHERE id IN ({placeholders})",
        tuple(id_list),
    )
    return {"users": users}


@router.get("/me")
def me(user: dict = Depends(require_user)):
    return {"user": user}


@router.put("/me")
def update_me(user: dict = Depends(require_user), body: dict = Body(...)):
    updates = []
    params = []
    _validate_profile_fields(
        name=body.get("name") if "name" in body else None,
        username=body.get("username") if "username" in body else None,
        bio=body.get("bio") if "bio" in body else None,
        phone=body.get("phone") if "phone" in body else None,
        avatar=body.get("avatar") if "avatar" in body else None,
        location=body.get("location") if "location" in body else None,
    )

    for field in ("name", "username", "bio", "phone", "avatar"):
        if field in body:
            value = body[field]
            if field in ("name", "username", "bio", "phone", "avatar"):
                value = "" if value is None else str(value).strip()
            if field == "username" and value:
                _ensure_username_available(value, exclude_user_id=user["id"])
            updates.append(f"{field} = ?")
            params.append(value)

    location = body.get("location")
    if location is not None:
        if "address" in location:
            updates.append("location_address = ?")
            params.append(str(location.get("address") or "").strip())
        if "lat" in location:
            updates.append("location_lat = ?")
            params.append(None if location["lat"] in (None, "") else float(location["lat"]))
        if "lng" in location:
            updates.append("location_lng = ?")
            params.append(None if location["lng"] in (None, "") else float(location["lng"]))

    if not updates:
        raise HTTPException(status_code=400, detail={"error": "No fields to update"})

    updates.append("updated_at = datetime('now')")
    params.append(user["id"])
    try:
        db.run(f"UPDATE users SET {', '.join(updates)} WHERE id = ?", tuple(params))
    except Exception as err:
        if "UNIQUE" in str(err).upper():
            raise HTTPException(status_code=409, detail={"error": "Username already taken"})
        raise

    updated = db.get("SELECT id, name, username, email, avatar, bio, phone, verified, identity_verified, rating, review_count, location_lat, location_lng, location_address, created_at FROM users WHERE id = ?", (user["id"],))
    return {"user": updated}


@router.put("/change-password")
def change_password(user: dict = Depends(require_user), body: dict = Body(...)):
    current = body.get("currentPassword")
    new_password = body.get("newPassword")
    if not current:
        raise_validation(["currentPassword: Current password is required"])
    if not new_password or len(new_password) < 6:
        raise_validation(["newPassword: New password must be at least 6 characters"])

    stored = db.get("SELECT password FROM users WHERE id = ?", (user["id"],))
    if not security.verify_password(current, stored["password"]):
        raise HTTPException(status_code=401, detail={"error": "Current password is incorrect"})

    db.run("UPDATE users SET password = ?, token_version = COALESCE(token_version, 0) + 1, updated_at = datetime('now') WHERE id = ?", (security.hash_password(new_password), user["id"]))
    db.run("UPDATE refresh_tokens SET revoked = 1 WHERE user_id = ?", (user["id"],))
    token = security.generate_token(user["id"])
    refresh_token = security.generate_refresh_token(user["id"])
    return {"message": "Password updated", "token": token, "refreshToken": refresh_token}


@router.post("/forgot-password")
def forgot_password(body: dict = Body(...)):
    email = (body.get("email") or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise_validation(["email: Invalid email address"])

    if not config.EMAIL_CONFIGURED and not _dev_mode():
        raise HTTPException(status_code=503, detail={"error": "Password reset email is not configured"})

    dev_token = None
    user = db.get("SELECT id FROM users WHERE email = ?", (email,))
    if user:
        token = str(uuid.uuid4())
        db.run("UPDATE password_resets SET used = 1 WHERE email = ? AND used = 0", (email,))
        db.run(
            "INSERT INTO password_resets (id, email, token, expires_at) VALUES (?, ?, ?, ?)",
            (str(uuid.uuid4()), email, token, _iso(timedelta(hours=1))),
        )
        mailer.send_password_reset_email(email, token)
        if _dev_mode():
            dev_token = token

    result = {"message": "If an account exists with this email, you will receive reset instructions"}
    if dev_token:
        result["devResetToken"] = dev_token
    return result


@router.post("/reset-password")
def reset_password(body: dict = Body(...)):
    token = body.get("token") or ""
    new_password = body.get("password") or ""
    if not token:
        raise_validation(["token: Token is required"])
    if not new_password or len(new_password) < 6:
        raise_validation(["password: Password must be at least 6 characters"])

    with db.transaction():
        reset = db.get(
            'SELECT * FROM password_resets WHERE token = ? AND used = 0 AND expires_at > datetime("now")',
            (token,),
        )
        if not reset:
            raise HTTPException(status_code=400, detail={"error": "Invalid or expired reset token"})
        claimed = db.run(
            'UPDATE password_resets SET used = 1 WHERE id = ? AND used = 0 AND expires_at > datetime("now")',
            (reset["id"],),
        )
        if not claimed.get("changes"):
            raise HTTPException(status_code=400, detail={"error": "Invalid or expired reset token"})
        updated = db.run(
            'UPDATE users SET password = ?, token_version = COALESCE(token_version, 0) + 1, updated_at = datetime("now") WHERE email = ?',
            (security.hash_password(new_password), reset["email"]),
        )
        if not updated.get("changes"):
            raise HTTPException(status_code=400, detail={"error": "Invalid or expired reset token"})
        target = db.get("SELECT id FROM users WHERE email = ?", (reset["email"],))
        if target:
            db.run("UPDATE refresh_tokens SET revoked = 1 WHERE user_id = ?", (target["id"],))
    return {"message": "Password reset successfully"}


@router.post("/verify-email")
def verify_email(body: dict = Body(...)):
    token = body.get("token") or ""
    if not token:
        raise HTTPException(status_code=400, detail={"error": "Token required"})

    with db.transaction():
        verification = db.get(
            'SELECT * FROM email_verifications WHERE token = ? AND used = 0 AND expires_at > datetime("now")',
            (token,),
        )
        if not verification:
            raise HTTPException(status_code=400, detail={"error": "Invalid or expired verification token"})
        claimed = db.run(
            'UPDATE email_verifications SET used = 1 WHERE id = ? AND used = 0 AND expires_at > datetime("now")',
            (verification["id"],),
        )
        if not claimed.get("changes"):
            raise HTTPException(status_code=400, detail={"error": "Invalid or expired verification token"})
        db.run("UPDATE users SET verified = 1 WHERE id = ?", (verification["user_id"],))
    return {"message": "Email verified successfully"}


@router.delete("/me")
def delete_me(user: dict = Depends(require_user), body: dict = Body(...)):
    password = body.get("password")
    if not password:
        raise HTTPException(status_code=400, detail={"error": "Password required to delete account"})

    stored = db.get("SELECT password FROM users WHERE id = ?", (user["id"],))
    if not security.verify_password(password, stored["password"]):
        raise HTTPException(status_code=401, detail={"error": "Invalid password"})

    user_id = user["id"]
    wallet = db.get("SELECT available_cents, pending_cents, credit_cents FROM wallets WHERE user_id = ?", (user_id,))
    if wallet and any(int(wallet.get(k) or 0) > 0 for k in ("available_cents", "pending_cents", "credit_cents")):
        raise HTTPException(status_code=400, detail={"error": "Withdraw or use remaining wallet/store credit before deleting your account"})
    pending_txn = db.get(
        """
        SELECT id FROM transactions
        WHERE (buyer_id = ? OR seller_id = ?)
          AND status IN ('pending', 'awaiting_payment', 'paid', 'shipped', 'delivered', 'disputed')
        LIMIT 1
        """,
        (user_id, user_id),
    )
    if pending_txn:
        raise HTTPException(status_code=400, detail={"error": "Resolve pending orders/transactions before deleting your account"})
    open_dispute = db.get(
        "SELECT id FROM disputes WHERE (opened_by = ? OR against_user_id = ?) AND status NOT IN ('resolved','closed','rejected') LIMIT 1",
        (user_id, user_id),
    )
    if open_dispute:
        raise HTTPException(status_code=400, detail={"error": "Resolve open disputes before deleting your account"})

    with db.transaction():
        db.run("DELETE FROM refresh_tokens WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM notifications WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM favorites WHERE user_id = ? OR item_id IN (SELECT id FROM items WHERE seller_id = ?)", (user_id, user_id))
        db.run("DELETE FROM follows WHERE follower_id = ? OR following_id = ?", (user_id, user_id))
        db.run("DELETE FROM blocked_users WHERE blocker_id = ? OR blocked_id = ?", (user_id, user_id))
        db.run("DELETE FROM carts WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM saved_searches WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM saved_search_alerts WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM addresses WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM offers WHERE buyer_id = ? OR seller_id = ?", (user_id, user_id))
        db.run("DELETE FROM bids WHERE bidder_id = ?", (user_id,))
        db.run("DELETE FROM message_attachments WHERE sender_id = ?", (user_id,))
        db.run("DELETE FROM messages WHERE sender_id = ? OR conversation_id IN (SELECT id FROM conversations WHERE buyer_id = ? OR seller_id = ?)", (user_id, user_id, user_id))
        db.run("DELETE FROM conversation_settings WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM call_logs WHERE caller_id = ? OR callee_id = ?", (user_id, user_id))
        db.run("DELETE FROM conversations WHERE buyer_id = ? OR seller_id = ?", (user_id, user_id))
        db.run("DELETE FROM item_images WHERE item_id IN (SELECT id FROM items WHERE seller_id = ?)", (user_id,))
        db.run("DELETE FROM item_variants WHERE item_id IN (SELECT id FROM items WHERE seller_id = ?)", (user_id,))
        db.run("DELETE FROM item_variant_options WHERE item_id IN (SELECT id FROM items WHERE seller_id = ?)", (user_id,))
        db.run("DELETE FROM listing_attributes WHERE item_id IN (SELECT id FROM items WHERE seller_id = ?)", (user_id,))
        db.run("DELETE FROM reports WHERE reporter_id = ? OR item_id IN (SELECT id FROM items WHERE seller_id = ?)", (user_id, user_id))
        db.run("DELETE FROM items WHERE seller_id = ?", (user_id,))
        db.run("DELETE FROM reviews WHERE reviewer_id = ? OR reviewee_id = ?", (user_id, user_id))
        db.run("DELETE FROM payment_methods WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM templates WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM user_settings WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM user_reports WHERE reported_user_id = ? OR reporter_id = ?", (user_id, user_id))
        db.run("DELETE FROM disputes WHERE opened_by = ? OR transaction_id IN (SELECT id FROM transactions WHERE buyer_id = ? OR seller_id = ?)", (user_id, user_id, user_id))
        db.run("DELETE FROM returns WHERE buyer_id = ? OR seller_id = ?", (user_id, user_id))
        db.run("DELETE FROM payouts WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM wallets WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM subscriptions WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM gift_card_designs WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM gift_card_purchases WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM gift_cards WHERE redeemed_by = ? OR issued_by = ? OR sold_to = ?", (user_id, user_id, user_id))
        db.run("DELETE FROM referrals WHERE referrer_id = ? OR referred_id = ?", (user_id, user_id))
        db.run("DELETE FROM verification_requests WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM strikes WHERE user_id = ? OR issued_by = ?", (user_id, user_id))
        db.run("DELETE FROM appeals WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM support_messages WHERE sender_id = ?", (user_id,))
        db.run("DELETE FROM support_tickets WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM webauthn_credentials WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM webauthn_challenges WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM phone_otp_codes WHERE phone IN (SELECT phone FROM users WHERE id = ?)", (user_id,))
        db.run("DELETE FROM payment_events WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM order_events WHERE actor_id = ?", (user_id,))
        db.run("DELETE FROM shipments WHERE seller_id = ? OR order_id IN (SELECT id FROM orders WHERE buyer_id = ?)", (user_id, user_id))
        db.run("DELETE FROM order_items WHERE seller_id = ? OR order_id IN (SELECT id FROM orders WHERE buyer_id = ?)", (user_id, user_id))
        db.run("DELETE FROM orders WHERE buyer_id = ?", (user_id,))
        db.run("DELETE FROM transactions WHERE buyer_id = ? OR seller_id = ?", (user_id, user_id))
        db.run("DELETE FROM email_verifications WHERE user_id = ?", (user_id,))
        db.run("DELETE FROM password_resets WHERE email = ?", (user.get("email", ""),))
        db.run("DELETE FROM users WHERE id = ?", (user_id,))

    return {"success": True, "message": "Account permanently deleted"}


@router.post("/resend-verification")
def resend_verification(user: dict = Depends(require_user)):
    row = db.get("SELECT id, email, verified FROM users WHERE id = ?", (user["id"],))
    if row["verified"]:
        return {"message": "Email already verified"}

    if not config.EMAIL_CONFIGURED and not _dev_mode():
        raise HTTPException(status_code=503, detail={"error": "Verification email is not configured"})

    recent = db.get(
        "SELECT id FROM email_verifications WHERE user_id = ? AND used = 0 AND created_at > datetime('now', '-60 seconds')",
        (row["id"],),
    )
    if recent:
        raise HTTPException(status_code=429, detail={"error": "Please wait before requesting another verification email"})

    token = str(uuid.uuid4())
    db.run("UPDATE email_verifications SET used = 1 WHERE user_id = ? AND used = 0", (row["id"],))
    db.run(
        "INSERT INTO email_verifications (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
        (str(uuid.uuid4()), row["id"], token, _iso(timedelta(days=1))),
    )
    mailer.send_verification_email(row["email"], token)
    return {"message": "Verification email sent"}


@router.get("/{user_id}/profile")
def get_profile(user_id: str):
    user = db.get("SELECT id, name, avatar, bio, verified, identity_verified, rating, review_count, created_at FROM users WHERE id = ?", (user_id,))
    if not user:
        raise HTTPException(status_code=404, detail={"error": "User not found"})

    stats = db.get(
        """
        SELECT
          COUNT(*) as total_listings,
          SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) as active_listings,
          SUM(CASE WHEN status = 'sold' THEN 1 ELSE 0 END) as sold_listings
        FROM items WHERE seller_id = ?
        """,
        (user_id,),
    )
    return {"user": user, "stats": stats}