import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import config, db, scheduler, security
from .ratelimit import RateLimitMiddleware
from .routers import (
    addresses,
    admin,
    ai,
    auth,
    auth_social,
    blocking,
    chat,
    disputes,
    fcm,
    firebase,
    follows,
    giftcards,
    health,
    items,
    listing_attributes,
    meetups,
    notifications,
    offers,
    orders,
    payment_events,
    payouts,
    payments,
    phone_auth,
    promotions,
    referrals,
    reports,
    returns,
    reviews,
    searches,
    settings,
    store,
    subscriptions,
    support,
    templates,
    trust,
    upload,
    verification,
    vision,
    webauthn,
    webhooks,
)

logger = logging.getLogger("tradehub")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Seed the admin account before serving traffic. Routes guarded by
    # require_user (e.g. GET /api/disputes) return 401 "User not found" for a
    # valid admin token when the users row is missing, which signs the admin
    # out of the panel.
    try:
        admin.ensure_admin_row()
    except Exception:
        logger.exception("Failed to seed admin account")
    if not config.IS_PRODUCTION or config.RUN_SCHEDULER:
        scheduler.start_scheduler()
    yield


app = FastAPI(title="TradeHub API", version="py-0.1.0", lifespan=lifespan)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    if isinstance(exc.detail, dict):
        return JSONResponse(status_code=exc.status_code, content=exc.detail)
    return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    details = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", []) if p not in ("body", "query", "path", "header"))
        msg = err.get("msg", "Invalid value")
        details.append(f"{loc}: {msg}" if loc else msg)
    return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"error": "Validation failed", "details": details})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"error": "Internal server error"})


@app.middleware("http")
async def csrf_protect(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        path = request.url.path
        csrf_exempt = path.startswith("/api/webhooks/") or path in {
            "/api/admin/login", "/api/auth/login", "/api/auth/signup", "/api/auth/refresh", "/api/auth/logout",
            "/api/auth/forgot-password", "/api/auth/reset-password", "/api/auth/verify-email",
            "/api/auth/resend-verification", "/api/auth/social", "/api/firebase/signup",
            "/api/auth/2fa/verify-login", "/api/auth/2fa/request-email",
            "/api/auth/2fa/enroll-setup", "/api/auth/2fa/enroll-confirm",
            "/api/phone-auth/request-code", "/api/phone-auth/verify",
            "/api/phone-auth/signup/request-code", "/api/phone-auth/signup/verify",
            "/api/webauthn/login/options", "/api/webauthn/login/verify",
        }
        if path.startswith("/api/") and not csrf_exempt:
            auth_cookie = request.cookies.get(security.ACCESS_COOKIE)
            auth_header = request.headers.get("authorization")
            if auth_cookie and not auth_header:
                csrf_cookie = request.cookies.get(security.CSRF_COOKIE)
                csrf_header = request.headers.get("x-csrf-token")
                if not csrf_cookie or not csrf_header or csrf_cookie != csrf_header:
                    return JSONResponse(status_code=403, content={"error": "Invalid CSRF token"})
    response = await call_next(request)
    if not request.cookies.get(security.CSRF_COOKIE):
        response.set_cookie(security.CSRF_COOKIE, __import__("secrets").token_urlsafe(24), httponly=False, secure=config.IS_PRODUCTION, samesite="lax", path="/")
    return response


class SessionScopeMiddleware:
    """Pure-ASGI per-request database session scope (same task context as endpoints)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with db.session_scope():
            await self.app(scope, receive, send)


app.add_middleware(SessionScopeMiddleware)
app.add_middleware(RateLimitMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.allowed_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router, prefix="/api")
app.include_router(auth.router, prefix="/api/auth")
app.include_router(addresses.router, prefix="/api/addresses")
app.include_router(items.router, prefix="/api/items")
app.include_router(listing_attributes.router, prefix="/api/items")
app.include_router(reviews.router, prefix="/api/reviews")
app.include_router(offers.router, prefix="/api/offers")
app.include_router(searches.router, prefix="/api/searches")
app.include_router(follows.router, prefix="/api/follows")
app.include_router(store.router, prefix="/api/store")
app.include_router(payments.router, prefix="/api/payments")
app.include_router(payment_events.router, prefix="/api/payments")
app.include_router(orders.router, prefix="/api/orders")
app.include_router(meetups.router, prefix="/api/meetups")
app.include_router(returns.router, prefix="/api/returns")
app.include_router(trust.router, prefix="/api/trust")
app.include_router(verification.router, prefix="/api/verification")
app.include_router(chat.router, prefix="/api/chat")
app.include_router(notifications.router, prefix="/api/notifications")
app.include_router(support.router, prefix="/api/support")

app.include_router(auth_social.router, prefix="/api/auth")
app.include_router(upload.router, prefix="/api/upload")
app.include_router(templates.router, prefix="/api/templates")
app.include_router(settings.router, prefix="/api/settings")
app.include_router(fcm.router, prefix="/api/fcm")
app.include_router(firebase.router, prefix="/api/firebase")
app.include_router(subscriptions.router, prefix="/api/subscription")
app.include_router(webhooks.router, prefix="/api/webhooks")
app.include_router(payouts.router, prefix="/api/payouts")
app.include_router(giftcards.router, prefix="/api/payments/gift-cards")
app.include_router(referrals.router, prefix="/api/referrals")
app.include_router(promotions.router, prefix="/api/promotions")
app.include_router(disputes.router, prefix="/api/disputes")
app.include_router(reports.router, prefix="/api/reports")
app.include_router(blocking.router, prefix="/api/blocking")
app.include_router(phone_auth.router, prefix="/api/phone-auth")
app.include_router(webauthn.router, prefix="/api/webauthn")
app.include_router(admin.router, prefix="/api/admin")
app.include_router(support.admin_router, prefix="/api/admin/support")
app.include_router(ai.router, prefix="/api/ai")
app.include_router(vision.router, prefix="/api/vision")

_SAFE_INLINE_UPLOAD_EXTS = (
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
    ".mp4", ".mov", ".webm", ".mp3", ".wav", ".ogg", ".m4a", ".aac", ".opus",
)


@app.middleware("http")
async def harden_uploads(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/uploads/"):
        response.headers["X-Content-Type-Options"] = "nosniff"
        if not request.url.path.lower().endswith(_SAFE_INLINE_UPLOAD_EXTS):
            response.headers["Content-Disposition"] = "attachment"
            response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


# Uploaded media is served from the same origin so the relative /uploads/...
# URLs stored in the database keep working in every deployment.
os.makedirs(config.UPLOADS_DIR, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=config.UPLOADS_DIR), name="uploads")

# The Docker image builds the React app into ./dist and lets FastAPI serve it,
# so the SPA and API share an origin (no CORS or /uploads proxy required).
FRONTEND_DIST = Path(
    os.environ.get("FRONTEND_DIST", str(config.BASE_DIR.parent / "dist"))
)
if (FRONTEND_DIST / "index.html").is_file():
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        if full_path.startswith(("api/", "socket.io")):
            raise HTTPException(status_code=404, detail={"error": "Not found"})
        root = FRONTEND_DIST.resolve()
        candidate = (root / full_path).resolve()
        if full_path and root in candidate.parents and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(root / "index.html")


from . import realtime as _realtime  # noqa: E402

app = _realtime.wrap(app)