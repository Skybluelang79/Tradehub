import uuid

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.routers import giftcards

client = TestClient(app)
TOKEN = None
USER_ID = None


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def signup():
    res = client.post(
        "/api/auth/signup",
        json={
            "name": "Gift Fx Buyer",
            "email": f"giftfx_{uuid.uuid4().hex[:8]}@test.dev",
            "password": "secret123",
            "username": f"giftfx_{uuid.uuid4().hex[:8]}",
        },
    )
    assert res.status_code == 201, res.text
    body = res.json()
    return body["token"], body["user"]["id"]


def setup_module():
    global TOKEN, USER_ID
    TOKEN, USER_ID = signup()
    mall = client.get("/api/payments/gift-cards/mall")
    assert mall.status_code == 200, mall.text
    assert any(brand.get("sellable") for brand in mall.json()["brands"])


def sellable_brand_id():
    mall = client.get("/api/payments/gift-cards/mall").json()
    return next(brand["id"] for brand in mall["brands"] if brand.get("sellable"))


def test_quote_uses_fx_spread_for_default_currency():
    key = "fx_spread_percent"
    original = db.get("SELECT value FROM platform_settings WHERE key = ?", (key,))
    try:
        db.run("INSERT OR REPLACE INTO platform_settings (key, value) VALUES (?, ?)", (key, "2"))
        res = client.post(
            "/api/payments/gift-cards/quote",
            json={"amountCents": 2000, "currency": "NGN"},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["currency"] == "NGN"
        assert body["requestedCurrency"] == "NGN"
        assert body["creditCents"] == 3000000
        assert body["baseAmountCents"] == 3000000
        assert body["fxSpreadCents"] == 60000
        assert body["chargeAmountMinor"] == 3060000
    finally:
        if original:
            db.run("INSERT OR REPLACE INTO platform_settings (key, value) VALUES (?, ?)", (key, original["value"]))
        else:
            db.run("DELETE FROM platform_settings WHERE key = ?", (key,))


@pytest.mark.parametrize(
    "currency,base_cents",
    [
        ("GHS", 21000),
        ("KES", 258000),
        ("ZAR", 36000),
        ("UGX", 7300000),
        ("USD", 2000),
    ],
)
def test_quote_supports_paystack_currencies(currency, base_cents):
    res = client.post(
        "/api/payments/gift-cards/quote",
        json={"amountCents": 2000, "currency": currency},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["currency"] == currency
    assert body["baseAmountCents"] == base_cents
    assert body["creditCents"] == 3000000
    assert body["chargeAmountMinor"] >= base_cents


def test_quote_settles_unsupported_charge_currency_in_ngn():
    res = client.post(
        "/api/payments/gift-cards/quote",
        json={"amountCents": 2000, "currency": "EUR"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["requestedCurrency"] == "EUR"
    assert body["currency"] == "NGN"
    assert body["creditCents"] == 3000000


def test_demo_purchase_credits_converted_ngn_and_charges_selected_currency():
    res = client.post(
        "/api/payments/gift-cards/purchase-intent",
        json={"brandId": sellable_brand_id(), "amountCents": 2000, "currency": "KES"},
        headers=auth(TOKEN),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["paid"] is True
    assert body["demo"] is True
    assert body["currency"] == "KES"
    assert body["chargeAmountMinor"] == 263160
    assert body["creditCents"] == 3000000
    assert body["card"]["original_cents"] == 3000000
    assert body["card"]["currency"] == "NGN"
    assert body["card"]["face_amount_cents"] == 2000
    wallet = db.get("SELECT credit_cents FROM wallets WHERE user_id = ?", (USER_ID,))
    assert wallet["credit_cents"] == 3000000


def test_verify_rejects_underpayment(monkeypatch):
    monkeypatch.setattr(giftcards, "is_paystack_configured", lambda: True)
    monkeypatch.setattr(
        giftcards.paystack,
        "initialize_transaction",
        lambda **kwargs: {"access_code": "test", "authorization_url": ""},
    )
    res = client.post(
        "/api/payments/gift-cards/purchase-intent",
        json={"brandId": sellable_brand_id(), "amountCents": 2000, "currency": "NGN"},
        headers=auth(TOKEN),
    )
    assert res.status_code == 200, res.text
    reference = res.json()["reference"]
    monkeypatch.setattr(
        giftcards.paystack,
        "verify_transaction",
        lambda ref: {"status": "success", "amount": 1000, "currency": "NGN"},
    )
    verified = client.post(
        f"/api/payments/gift-cards/purchase/verify/{reference}",
        headers=auth(TOKEN),
    )
    assert verified.status_code == 402
    assert verified.json()["error"] == "Payment amount does not match this gift card"
