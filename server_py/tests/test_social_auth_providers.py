import uuid

from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.routers import auth_social

client = TestClient(app)


def test_firebase_social_login_creates_and_reuses_user(monkeypatch):
    email = f"firebase_{uuid.uuid4().hex[:8]}@test.dev"
    profile = {
        "email": email,
        "name": "Firebase Buyer",
        "avatar": "https://example.com/avatar.jpg",
        "verified": 1,
    }
    monkeypatch.setattr(auth_social, "_firebase_profile", lambda token: profile)

    first = client.post(
        "/api/auth/social",
        json={"provider": "github", "token": "firebase-id-token", "via": "firebase"},
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["token"]
    assert body["user"]["email"] == email

    second = client.post(
        "/api/auth/social",
        json={"provider": "github", "token": "another-firebase-token", "via": "firebase"},
    )
    assert second.status_code == 200, second.text
    assert second.json()["user"]["id"] == body["user"]["id"]

    count = db.get("SELECT COUNT(*) AS n FROM users WHERE email = ?", (email,))
    assert count["n"] == 1


def test_firebase_social_login_requires_project_id(monkeypatch):
    monkeypatch.delenv("FIREBASE_PROJECT_ID", raising=False)
    res = client.post(
        "/api/auth/social",
        json={"provider": "microsoft", "token": "firebase-id-token", "via": "firebase"},
    )
    assert res.status_code == 503, res.text
    assert "firebase" in str(res.json()["error"]).lower()


def test_direct_social_login_still_rejects_unsupported_providers():
    res = client.post(
        "/api/auth/social",
        json={"provider": "github", "token": "opaque-token"},
    )
    assert res.status_code == 400, res.text
    assert "unsupported" in str(res.json()["error"]).lower()
