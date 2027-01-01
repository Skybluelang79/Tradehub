from fastapi import Depends, Header, HTTPException, Request

from . import db, security

USER_SELECT = (
    "id, name, username, email, avatar, bio, phone, verified, rating, review_count, "
    "location_lat, location_lng, location_address, status, is_admin AS isAdmin, "
    "token_version, created_at"
)


def _extract_token(request: Request, authorization: str | None) -> str:
    if authorization:
        parts = authorization.split(" ")
        if len(parts) == 2 and parts[1]:
            token = parts[1]
            try:
                security.decode_token(token)
            except Exception:
                raise HTTPException(status_code=403, detail={"error": "Invalid or expired token"})
            return token
    cookie_token = request.cookies.get(security.ACCESS_COOKIE)
    if cookie_token:
        try:
            security.decode_token(cookie_token)
        except Exception:
            raise HTTPException(status_code=401, detail={"error": "Invalid or expired token"})
        return cookie_token
    raise HTTPException(status_code=401, detail={"error": "Access token required"})


def bearer_token(request: Request, authorization: str | None = Header(default=None)) -> str:
    return _extract_token(request, authorization)


def current_user(token: str) -> dict:
    decoded = security.decode_token(token)
    user = db.get(f"SELECT {USER_SELECT} FROM users WHERE id = ?", (decoded.get("userId"),))
    if not user:
        raise HTTPException(status_code=401, detail={"error": "User not found"})
    if user["status"] == "banned":
        raise HTTPException(status_code=403, detail={"error": "Your account has been banned"})
    if user["status"] == "suspended":
        raise HTTPException(status_code=403, detail={"error": "Your account has been suspended"})
    if int(user.get("token_version") or 0) != int(decoded.get("tokenVersion") or 0):
        raise HTTPException(status_code=403, detail={"error": "Session has been revoked, please sign in again"})
    return user


def require_user(token: str = Depends(bearer_token)) -> dict:
    return current_user(token)


def require_admin(user: dict = Depends(require_user)) -> dict:
    if not user.get("isAdmin"):
        raise HTTPException(status_code=403, detail={"error": "Admin access required"})
    return user


def optional_user(request: Request, authorization: str | None = Header(default=None)) -> dict | None:
    token = None
    if authorization:
        parts = authorization.split(" ")
        if len(parts) == 2 and parts[1]:
            token = parts[1]
    if not token:
        token = request.cookies.get(security.ACCESS_COOKIE)
    if not token:
        return None
    try:
        security.decode_token(token)
    except Exception:
        return None
    try:
        return current_user(token)
    except Exception:
        return None