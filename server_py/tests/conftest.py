import os
import tempfile

os.environ["DB_PATH"] = os.environ.get(
    "TEST_DB_PATH", os.path.join(tempfile.gettempdir(), "tradehub_py_test.db")
)
os.environ["NODE_ENV"] = "development"
os.environ.setdefault("ALLOW_DEV_TOKENS", "true")
os.environ.setdefault("DEMO_MODE", "true")
os.environ.setdefault("RUN_SCHEDULER", "false")

if os.path.exists(os.environ["DB_PATH"]):
    os.remove(os.environ["DB_PATH"])

from fastapi.testclient import TestClient as _FastAPITestClient
import fastapi.testclient as _ft


class CookieAwareTestClient(_FastAPITestClient):
    def request(self, method, url, **kwargs):
        headers = dict(kwargs.get("headers") or {})
        method_upper = str(method).upper()
        if method_upper not in ("GET", "HEAD", "OPTIONS"):
            has_bearer = any(k.lower() == "authorization" for k in headers)
            has_csrf = any(k.lower() == "x-csrf-token" for k in headers)
            csrf_cookie = self.cookies.get("th_csrf")
            if csrf_cookie and not has_bearer and not has_csrf:
                headers["X-CSRF-Token"] = csrf_cookie
                kwargs["headers"] = headers
        return super().request(method, url, **kwargs)


_ft.TestClient = CookieAwareTestClient