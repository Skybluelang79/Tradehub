"""Lightweight request throttling for sensitive endpoints.

In-memory sliding windows are per-process, so a multi-instance deployment
should move counters to a shared store (e.g. Redis). This still closes the
wide-open gap on single-instance hosts and is disabled during tests (DEMO_MODE)
so the suite is not throttled.
"""

import os
import threading
import time
from collections import defaultdict, deque

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from . import config

# (path prefixes, bucket name, limit, window seconds)
_RULES = (
    (
        (
            "/api/auth/login",
            "/api/auth/signup",
            "/api/auth/forgot-password",
            "/api/auth/reset-password",
            "/api/auth/verify",
            "/api/auth/resend",
        ),
        "auth",
        10,
        900,
    ),
    (("/api/phone-auth/",), "otp", 6, 900),
    (("/api/upload",), "upload", 20,
     3600),
)


class SlidingWindowLimiter:
    def __init__(self):
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key, limit, window):
        now = time.monotonic()
        cutoff = now - window
        with self._lock:
            hits = self._hits[key]
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now)
            return True


def _enabled():
    override = os.environ.get("RATE_LIMIT_ENABLED")
    if override is not None:
        return override.strip().lower() == "true"
    if config.DEMO_MODE:
        return False
    return os.environ.get("RATE_LIMIT_DISABLED", "false").strip().lower() != "true"


def _bucket_for(path):
    for prefixes, name, limit, window in _RULES:
        if any(path.startswith(prefix) for prefix in prefixes):
            return name, limit, window
    return None


def _client_ip(request):
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, enabled=None):
        super().__init__(app)
        self.enabled = _enabled() if enabled is None else enabled
        self.limiter = SlidingWindowLimiter()

    async def dispatch(self, request, call_next):
        if self.enabled:
            bucket = _bucket_for(request.url.path)
            if bucket:
                name, limit, window = bucket
                key = f"{name}:{_client_ip(request)}"
                if not self.limiter.allow(key, limit, window):
                    return JSONResponse(
                        status_code=429,
                        content={"error": "Too many requests. Try again later."},
                    )
        return await call_next(request)
