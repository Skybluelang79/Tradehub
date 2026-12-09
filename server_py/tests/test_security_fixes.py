import uuid

from fastapi.testclient import TestClient

from app import config, db
from app.main import app
from app.routers import payments as payments_module
from app.routers import phone_auth
from app.routers.payments import finalize_completed
from app.scheduler import run_auction_finalize

client = TestClient(app)


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def signup(name, email):
    res = client.post(
        "/api/auth/signup",
        json={"name": name, "email": email, "password": "secret123"},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    return body["token"], body["user"]["id"]


def test_dev_tokens_not_leaked_when_disabled(monkeypatch):
    monkeypatch.setattr(config, "ALLOW_DEV_TOKENS", False)

    email = f"nodev-{uuid.uuid4()}@example.com"
    res = client.post(
        "/api/auth/signup",
        json={"name": "No Dev", "email": email, "password": "secret123"},
    )
    assert res.status_code == 201
    assert "devVerifyToken" not in res.json()

    reset = client.post("/api/auth/forgot-password", json={"email": email})
    assert "devResetToken" not in reset.json()


def test_phone_dev_code_not_leaked_when_disabled(monkeypatch):
    monkeypatch.setattr(phone_auth, "DEV_MODE", False)
    res = client.post(
        "/api/phone-auth/request-code",
        json={"phone": "+2348012345678"},
    )
    assert res.status_code == 200
    assert "devCode" not in res.json()


def test_tokenize_rejects_foreign_or_non_card_save_reference(monkeypatch):
    token, _ = signup("Card Holder", f"card-{uuid.uuid4()}@example.com")
    monkeypatch.setattr(payments_module, "is_paystack_configured", lambda: True)

    other_user_meta = {
        "status": "success",
        "amount": 5000,
        "authorization": {"authorization_code": "AUTH_x", "brand": "visa", "last4": "4242"},
        "metadata": {"type": "card_save", "user_id": "someone-else"},
    }
    monkeypatch.setattr(payments_module.paystack, "verify_transaction", lambda ref: other_user_meta)

    res = client.post(
        "/api/payments/methods/tokenize/save_abc",
        json={},
        headers=auth(token),
    )
    assert res.status_code == 403

    not_card_save = dict(other_user_meta, metadata={"type": "purchase"})
    monkeypatch.setattr(payments_module.paystack, "verify_transaction", lambda ref: not_card_save)
    res = client.post(
        "/api/payments/methods/tokenize/save_abc",
        json={},
        headers=auth(token),
    )
    assert res.status_code == 403

    res = client.post(
        "/api/payments/methods/tokenize/buyer_purchase_ref",
        json={},
        headers=auth(token),
    )
    assert res.status_code == 400


def test_tokenize_accepts_own_card_save_reference(monkeypatch):
    token, uid = signup("Card Owner", f"cardowner-{uuid.uuid4()}@example.com")
    monkeypatch.setattr(payments_module, "is_paystack_configured", lambda: True)
    monkeypatch.setattr(payments_module.paystack, "refund_transaction", lambda ref: {"status": True})
    monkeypatch.setattr(
        payments_module.paystack,
        "verify_transaction",
        lambda ref: {
            "status": "success",
            "amount": 5000,
            "authorization": {
                "authorization_code": "AUTH_own",
                "brand": "visa",
                "card_type": "visa",
                "last4": "1111",
            },
            "metadata": {"type": "card_save", "user_id": uid},
        },
    )

    res = client.post(
        "/api/payments/methods/tokenize/save_own",
        json={},
        headers=auth(token),
    )
    assert res.status_code == 200, res.text
    assert res.json()["method"]["last4"] == "1111"


def test_dispute_does_not_overwrite_transaction_status():
    buyer_token, buyer_id = signup("Dispute Buyer", f"dbuyer-{uuid.uuid4()}@example.com")
    _, seller_id = signup("Dispute Seller", f"dseller-{uuid.uuid4()}@example.com")

    txn_id = str(uuid.uuid4())
    db.run(
        "INSERT INTO transactions (id, item_id, item_title, amount, currency, buyer_id, seller_id, method, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (txn_id, "item-d", "Disputed Thing", 1000, "NGN", buyer_id, seller_id, "credit", "completed"),
    )

    res = client.post(
        "/api/disputes",
        json={"transactionId": txn_id, "reason": "Item never arrived"},
        headers=auth(buyer_token),
    )
    assert res.status_code == 201, res.text
    assert db.get("SELECT status FROM transactions WHERE id = ?", (txn_id,))["status"] == "completed"

    db.run("UPDATE transactions SET status = 'refunded' WHERE id = ?", (txn_id,))
    res = client.post(
        "/api/disputes",
        json={"transactionId": txn_id, "reason": "Again"},
        headers=auth(buyer_token),
    )
    assert res.status_code == 400


def test_auction_sale_is_not_auto_releasable():
    _, seller_id = signup("Auction Seller", f"aseller-{uuid.uuid4()}@example.com")
    _, buyer_id = signup("Auction Buyer", f"abuyer-{uuid.uuid4()}@example.com")

    item_id = str(uuid.uuid4())
    db.run(
        "INSERT INTO items (id, title, price, category, seller_id, status, is_auction, auction_status, "
        "auction_ends_at, current_bid, current_bidder_id) "
        "VALUES (?, 'Auction item', 1000, 'Misc', ?, 'active', 1, 'active', "
        "datetime('now', '-1 hour'), 1500, ?)",
        (item_id, seller_id, buyer_id),
    )

    run_auction_finalize()

    txn = db.get(
        "SELECT * FROM transactions WHERE item_id = ? AND method = 'auction'",
        (item_id,),
    )
    assert txn is not None
    assert txn["status"] == "awaiting_payment"
    assert finalize_completed(txn) is False
    assert db.get("SELECT status FROM transactions WHERE id = ?", (txn["id"],))["status"] == "awaiting_payment"
