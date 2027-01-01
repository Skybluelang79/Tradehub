import logging
import uuid

import httpx
import jwt
from fastapi import APIRouter, Body, HTTPException, Response

from .. import config, db, security, two_factor

logger = logging.getLogger("tradehub")

router = APIRouter()

PROFILE_SELECT = "id, name, username, email, avatar, bio, phone, verified, rating, review_count, created_at"
FIREBASE_PROVIDERS = ("google", "facebook", "apple", "github", "x", "microsoft", "firebase")
FIREBASE_JWKS_URL = "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com"
_firebase_jwk_client = None


def _firebase_profile(token: str) -> dict:
    global _firebase_jwk_client
    project_id = config.FIREBASE_PROJECT_ID
    if not project_id:
        raise HTTPException(status_code=503, detail={"error": "Firebase login is not configured"})

    try:
        if _firebase_jwk_client is None:
            _firebase_jwk_client = jwt.PyJWKClient(FIREBASE_JWKS_URL)
        signing_key = _firebase_jwk_client.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=project_id,
            issuer=f"https://securetoken.google.com/{project_id}",
            options={"require": ["exp", "iat", "aud", "iss", "sub"]},
        )
    except Exception:
        raise HTTPException(status_code=401, detail={"error": "Invalid Firebase token"})

    email = str(claims.get("email") or "").lower()
    if not email:
        raise HTTPException(status_code=401, detail={"error": "Firebase account has no email"})
    if claims.get("email_verified") is False:
        raise HTTPException(
            status_code=403,
            detail={"error": "Your email is not verified with the social provider"},
        )
    return {
        "email": email,
        "name": claims.get("name") or email.split("@")[0],
        "avatar": claims.get("picture") or "",
        "verified": 1,
    }


def _provider_profile(provider: str, token: str) -> dict:
    if provider == "google":
        client_id = config.GOOGLE_CLIENT_ID
        if not client_id:
            raise HTTPException(status_code=503, detail={"error": "Google login is not configured"})

        try:
            r = httpx.get(
                "https://oauth2.googleapis.com/tokeninfo",
                params={"id_token": token},
                timeout=10.0,
            )
        except httpx.HTTPError:
            raise HTTPException(status_code=401, detail={"error": "Invalid Google token"})
        if r.status_code != 200:
            raise HTTPException(status_code=401, detail={"error": "Invalid Google token"})
        data = r.json()
        # tokeninfo verifies the signature and expiry but does NOT check that the
        # token was minted for this application, so without this an ID token
        # issued to any other Google client would be accepted.
        if data.get("aud") != client_id:
            raise HTTPException(
                status_code=401,
                detail={"error": "Google token was issued for a different application"},
            )
        email = (data.get("email") or "").lower()
        if not email:
            raise HTTPException(status_code=401, detail={"error": "Google account has no email"})
        return {
            "email": email,
            "name": data.get("name") or email.split("@")[0],
            "avatar": data.get("picture") or "",
            "verified": 1 if data.get("email_verified") else 0,
        }

    app_id = config.FACEBOOK_APP_ID
    app_secret = config.FACEBOOK_APP_SECRET
    if not app_id or not app_secret:
        raise HTTPException(status_code=503, detail={"error": "Facebook login is not configured"})

    try:
        r = httpx.get(
            "https://graph.facebook.com/debug_token",
            params={"input_token": token, "access_token": f"{app_id}|{app_secret}"},
            timeout=10.0,
        )
    except httpx.HTTPError:
        raise HTTPException(status_code=401, detail={"error": "Invalid Facebook token"})
    debug_data = (r.json().get("data") or {}) if r.status_code == 200 else {}
    if not debug_data.get("is_valid") or str(debug_data.get("app_id")) != str(app_id):
        raise HTTPException(status_code=401, detail={"error": "Invalid Facebook token"})

    try:
        p = httpx.get(
            "https://graph.facebook.com/me",
            params={
                "fields": "id,name,email,picture.type(large)",
                "access_token": token,
            },
            timeout=10.0,
        )
    except httpx.HTTPError:
        raise HTTPException(status_code=401, detail={"error": "Invalid Facebook token"})
    fb = p.json()
    picture = (fb.get("picture") or {}).get("data") or {}
    return {
        "email": (fb.get("email") or "").lower(),
        "name": fb.get("name") or "TradeHub User",
        "avatar": picture.get("url") or "",
        "verified": 1,
    }


def _ensure_subscription(user_id: str) -> None:
    db.run("INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)", (user_id,))
    db.run(
        "INSERT OR IGNORE INTO subscriptions (id, user_id, plan, status, trial_end) VALUES (?, ?, 'premium', 'trial', datetime('now', '+90 days'))",
        (str(uuid.uuid4()), user_id),
    )


@router.post("/social")
def social_login(response: Response, body: dict = Body(...)):
    provider = (body.get("provider") or "").lower()
    token = body.get("token")
    via = str(body.get("via") or body.get("mode") or "").lower()

    if not token:
        raise HTTPException(status_code=400, detail={"error": "Token required"})
    if via == "firebase":
        if provider not in FIREBASE_PROVIDERS:
            raise HTTPException(status_code=400, detail={"error": "Unsupported provider"})
        profile = _firebase_profile(token)
    else:
        if provider not in ("google", "facebook"):
            raise HTTPException(status_code=400, detail={"error": "Unsupported provider"})
        profile = _provider_profile(provider, token)
    if not profile["email"]:
        raise HTTPException(status_code=401, detail={"error": "Email is required from social provider"})
    if not profile.get("verified"):
        raise HTTPException(
            status_code=403,
            detail={"error": "Your email is not verified with the social provider"},
        )

    user = db.get("SELECT * FROM users WHERE email = ?", (profile["email"],))
    if not user:
        user_id = str(uuid.uuid4())
        password = security.hash_password(f"{uuid.uuid4()}{security.now_iso()}")
        db.run(
            "INSERT INTO users (id, name, email, password, avatar, verified) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, profile["name"], profile["email"], password, profile["avatar"], profile["verified"]),
        )
        _ensure_subscription(user_id)
        user = db.get("SELECT * FROM users WHERE email = ?", (profile["email"],))

    if user["status"] == "banned":
        raise HTTPException(status_code=403, detail={"error": "Your account has been banned", "reason": user.get("banned_reason") or ""})
    if user["status"] == "suspended":
        raise HTTPException(status_code=403, detail={"error": "Your account has been suspended", "reason": user.get("banned_reason") or ""})

    gate = two_factor.login_gate(user)
    if gate:
        return gate
    tokens = security.issue_session_tokens(user["id"])
    security.set_auth_cookies(response, tokens["token"], tokens["refreshToken"])
    two_factor.strip_secrets(user)
    return {"token": tokens["token"], "refreshToken": tokens["refreshToken"], "user": user}

