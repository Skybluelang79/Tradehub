from fastapi.testclient import TestClient

from app.main import app


def _signup():
    client = TestClient(app)
    res = client.post(
        "/api/auth/signup",
        json={"name": "Cookie User", "email": "cookie_session@test.dev", "password": "secret123"},
    )
    assert res.status_code in (200, 201, 409), res.text
    return client, res


def test_login_sets_httponly_cookies_and_me_uses_cookie():
    client = TestClient(app)
    client.post(
        "/api/auth/signup",
        json={"name": "Cookie Login", "email": "cookie_login@test.dev", "password": "secret123"},
    )
    res = client.post(
        "/api/auth/login",
        json={"email": "cookie_login@test.dev", "password": "secret123"},
    )
    assert res.status_code == 200
    cookies = res.headers.get_list("set-cookie")
    set_cookie = " ".join(cookies)
    assert "th_access=" in set_cookie and "th_refresh=" in set_cookie
    access_attr = next(part for part in cookies if part.strip().startswith("th_access="))
    refresh_attr = next(part for part in cookies if part.strip().startswith("th_refresh="))
    assert "httponly" in access_attr.lower()
    assert "httponly" in refresh_attr.lower()

    client.headers.pop("Authorization", None)
    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["email"] == "cookie_login@test.dev"


def test_refresh_cookie_rotation_and_reuse_rejected():
    client = TestClient(app)
    login = client.post(
        "/api/auth/signup",
        json={"name": "Rotate User", "email": "rotate_user@test.dev", "password": "secret123"},
    )
    assert login.status_code == 201
    old_refresh = login.json()["refreshToken"]

    rotated = client.post("/api/auth/refresh", json={})
    assert rotated.status_code == 200
    assert rotated.json()["refreshToken"] != old_refresh

    replay = TestClient(app).post("/api/auth/refresh", json={"refreshToken": old_refresh})
    assert replay.status_code == 401

    me = client.get("/api/auth/me")
    assert me.status_code == 200


def test_csrf_required_for_cookie_authenticated_writes():
    client = TestClient(app)
    client.post(
        "/api/auth/signup",
        json={"name": "Csrf User", "email": "csrf_user@test.dev", "password": "secret123"},
    )
    no_csrf = client.put("/api/auth/me", json={"bio": "hello"}, headers={"X-CSRF-Token": "wrong-token"})
    assert no_csrf.status_code == 403

    csrf_cookie = client.cookies.get("th_csrf")
    with_csrf = client.put(
        "/api/auth/me",
        json={"bio": "hello"},
        headers={"X-CSRF-Token": csrf_cookie},
    )
    assert with_csrf.status_code == 200


def test_logout_clears_cookies_and_revokes_refresh():
    client = TestClient(app)
    reg = client.post(
        "/api/auth/signup",
        json={"name": "Logout User", "email": "logout_user@test.dev", "password": "secret123"},
    )
    assert reg.status_code == 201
    refresh_token = reg.json()["refreshToken"]

    out = client.post("/api/auth/logout", json={})
    assert out.status_code == 200
    assert TestClient(app).get("/api/auth/me", cookies={"th_access": ""}).status_code == 401

    client.cookies.clear()
    assert client.get("/api/auth/me").status_code == 401
    again = TestClient(app).post("/api/auth/refresh", json={"refreshToken": refresh_token})
    assert again.status_code == 401
