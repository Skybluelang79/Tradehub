import uuid

from fastapi.testclient import TestClient

from app import config, db, totp
from app.main import app

client = TestClient(app)


def _signup(prefix="twofactor"):
    email = f"{prefix}-{uuid.uuid4().hex[:10]}@example.com"
    password = "secret123"
    res = client.post(
        "/api/auth/signup",
        json={"name": "Two Factor", "email": email, "password": password},
    )
    assert res.status_code == 201, res.text
    return email, password, res.json()["token"]


def _enable_totp(token):
    setup = client.post("/api/auth/2fa/setup", headers={"Authorization": f"Bearer {token}"})
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]
    assert setup.json()["otpauthUrl"].startswith("otpauth://totp/")
    assert setup.json()["qrDataUrl"].startswith("data:image/png;base64,")
    enable = client.post(
        "/api/auth/2fa/enable",
        json={"code": totp.generate_totp(secret)},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert enable.status_code == 200, enable.text
    body = enable.json()
    assert body["enabled"] is True
    assert len(body["backupCodes"]) == 8
    return secret, body["backupCodes"]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_totp_module_accepts_clock_drift():
    secret = totp.generate_secret()
    code = totp.generate_totp(secret)
    assert totp.verify_totp(secret, code)
    assert not totp.verify_totp(secret, "000000" if code != "000000" else "111111")
    # One step either side still verifies, two steps away does not.
    assert totp.verify_totp(secret, totp.generate_totp(secret, timestamp=_now() + 30))
    assert not totp.verify_totp(secret, totp.generate_totp(secret, timestamp=_now() + 120))


def _now():
    import time

    return int(time.time())


def test_user_two_factor_lifecycle():
    email, password, token = _signup()

    status = client.get("/api/auth/2fa/status", headers=_auth(token))
    assert status.status_code == 200
    assert status.json()["enabled"] is False

    secret, backup_codes = _enable_totp(token)

    status = client.get("/api/auth/2fa/status", headers=_auth(token))
    assert status.json()["enabled"] is True
    assert status.json()["backupCodesRemaining"] == 8

    login = client.post("/api/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200
    body = login.json()
    assert body["twoFactorRequired"] is True
    assert body["challengeToken"]
    assert "token" not in body
    challenge = body["challengeToken"]

    bad = client.post(
        "/api/auth/2fa/verify-login",
        json={"challengeToken": challenge, "code": "123456" if totp.generate_totp(secret) != "123456" else "654321"},
    )
    assert bad.status_code == 401

    good = client.post(
        "/api/auth/2fa/verify-login",
        json={"challengeToken": challenge, "code": totp.generate_totp(secret)},
    )
    assert good.status_code == 200, good.text
    assert good.json()["token"]
    assert "two_factor_secret" not in good.json()["user"]
    assert "two_factor_backup_codes" not in good.json()["user"]

    # A backup code works exactly once.
    challenge = client.post(
        "/api/auth/login", json={"email": email, "password": password}
    ).json()["challengeToken"]
    with_backup = client.post(
        "/api/auth/2fa/verify-login",
        json={"challengeToken": challenge, "code": backup_codes[0]},
    )
    assert with_backup.status_code == 200, with_backup.text
    fresh_token = with_backup.json()["token"]
    remaining = client.get("/api/auth/2fa/status", headers=_auth(fresh_token)).json()
    assert remaining["backupCodesRemaining"] == 7

    # Email fallback: request a code for the pending challenge, then use it.
    challenge = client.post(
        "/api/auth/login", json={"email": email, "password": password}
    ).json()["challengeToken"]
    emailed = client.post("/api/auth/2fa/request-email", json={"challengeToken": challenge})
    assert emailed.status_code == 200, emailed.text
    dev_code = emailed.json()["devCode"]
    by_email = client.post(
        "/api/auth/2fa/verify-login",
        json={"challengeToken": challenge, "code": dev_code},
    )
    assert by_email.status_code == 200, by_email.text
    verify_token = by_email.json()["token"]

    disable = client.post(
        "/api/auth/2fa/disable",
        json={"password": password, "code": totp.generate_totp(secret)},
        headers=_auth(verify_token),
    )
    assert disable.status_code == 200, disable.text
    assert disable.json()["enabled"] is False

    direct = client.post("/api/auth/login", json={"email": email, "password": password})
    assert direct.status_code == 200
    assert direct.json()["token"]


def test_backup_codes_regenerate_requires_password_and_code():
    email, password, token = _signup("regenerate")
    secret, _ = _enable_totp(token)

    wrong_password = client.post(
        "/api/auth/2fa/backup-codes",
        json={"password": "nope", "code": totp.generate_totp(secret)},
        headers=_auth(token),
    )
    assert wrong_password.status_code == 401

    regenerated = client.post(
        "/api/auth/2fa/backup-codes",
        json={"password": password, "code": totp.generate_totp(secret)},
        headers=_auth(token),
    )
    assert regenerated.status_code == 200
    assert len(regenerated.json()["backupCodes"]) == 8


def test_payout_requires_two_factor():
    email, password, token = _signup("payout")
    secret, _ = _enable_totp(token)
    login = client.post("/api/auth/login", json={"email": email, "password": password})
    challenge = login.json()["challengeToken"]
    token = client.post(
        "/api/auth/2fa/verify-login",
        json={"challengeToken": challenge, "code": totp.generate_totp(secret)},
    ).json()["token"]

    payload = {
        "amountCents": 5000,
        "method": "bank",
        "details": {"bankName": "Test", "accountNumber": "0000000000", "accountName": "Tester"},
    }
    missing = client.post("/api/payouts", json=payload, headers=_auth(token))
    assert missing.status_code == 403
    assert missing.json()["code"] == "2fa_required"

    wrong = client.post(
        "/api/payouts",
        json={**payload, "twoFactorCode": "000000" if totp.generate_totp(secret) != "000000" else "111111"},
        headers=_auth(token),
    )
    assert wrong.status_code == 401
    assert wrong.json()["code"] == "invalid_2fa"

    valid = client.post(
        "/api/payouts",
        json={**payload, "twoFactorCode": totp.generate_totp(secret)},
        headers=_auth(token),
    )
    # The 2FA check passed and the request reached the balance check.
    assert valid.status_code == 400
    assert "balance" in valid.json()["error"].lower()


def test_required_user_2fa_enrollment(monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_USER_2FA", True)
    email, password, _ = _signup("enroll")

    login = client.post("/api/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200
    body = login.json()
    assert body["twoFactorEnrollRequired"] is True
    enroll_token = body["enrollToken"]

    setup = client.post("/api/auth/2fa/enroll-setup", json={"enrollToken": enroll_token})
    assert setup.status_code == 200, setup.text
    code = totp.generate_totp(setup.json()["secret"])
    confirm = client.post(
        "/api/auth/2fa/enroll-confirm", json={"enrollToken": enroll_token, "code": code}
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["token"]
    assert len(confirm.json()["backupCodes"]) == 8


def test_admin_two_factor_enrollment_and_login(monkeypatch):
    monkeypatch.setattr(config, "ADMIN_2FA_REQUIRED", True)
    creds = {"email": "admin@tradehub.com", "password": config.ADMIN_PASSWORD}

    try:
        start = client.post("/api/admin/login", json=creds)
        assert start.status_code == 200, start.text
        assert start.json()["adminSetupRequired"] is True
        setup_token = start.json()["setupToken"]

        setup = client.post("/api/admin/2fa/setup", json={"setupToken": setup_token})
        assert setup.status_code == 200, setup.text
        secret = setup.json()["secret"]

        enable = client.post(
            "/api/admin/2fa/enable",
            json={"setupToken": setup_token, "code": totp.generate_totp(secret)},
        )
        assert enable.status_code == 200, enable.text
        assert enable.json()["token"]
        assert len(enable.json()["backupCodes"]) == 8

        login = client.post("/api/admin/login", json=creds)
        assert login.status_code == 200
        assert login.json()["twoFactorRequired"] is True
        challenge = login.json()["challengeToken"]

        verified = client.post(
            "/api/admin/2fa/verify-login",
            json={"challengeToken": challenge, "code": totp.generate_totp(secret)},
        )
        assert verified.status_code == 200, verified.text
        assert verified.json()["token"]

        challenge = client.post("/api/admin/login", json=creds).json()["challengeToken"]
        emailed = client.post("/api/admin/2fa/request-email", json={"challengeToken": challenge})
        assert emailed.status_code == 200, emailed.text
        by_email = client.post(
            "/api/admin/2fa/verify-login",
            json={"challengeToken": challenge, "code": emailed.json()["devCode"]},
        )
        assert by_email.status_code == 200, by_email.text
        assert by_email.json()["token"]
    finally:
        db.run(
            "UPDATE users SET two_factor_enabled = 0, two_factor_secret = '', "
            "two_factor_backup_codes = '[]' WHERE id = 'admin-1'"
        )
        db.run("UPDATE email_otp_codes SET consumed = 1 WHERE consumed = 0")
