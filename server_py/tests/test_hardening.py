import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from app import db
from app.main import app
from app.routers import giftcards, payments
from app.ratelimit import RateLimitMiddleware, SlidingWindowLimiter

client = TestClient(app)


def _make_item_row(quantity, seller_id="seller-x"):
    item_id = str(uuid.uuid4())
    db.run(
        "INSERT INTO items (id, title, price, category, seller_id, status, quantity) "
        "VALUES (?, ?, ?, ?, ?, 'active', ?)",
        (item_id, "Quantity Item", 1000, "Misc", seller_id, quantity),
    )
    return item_id


def _signup_with_token():
    res = client.post(
        "/api/auth/signup",
        json={
            "name": "Hardening User",
            "email": f"h{uuid.uuid4().hex[:10]}@test.dev",
            "password": "secret123",
            "username": "h" + uuid.uuid4().hex[:8],
        },
    )
    assert res.status_code == 201, res.text
    body = res.json()
    return body["user"]["id"], body["token"]


def _signup():
    user_id, _ = _signup_with_token()
    return user_id


# ---- C4: quantity-aware reservation ------------------------------------------


def test_reserve_item_is_quantity_aware():
    item_id = _make_item_row(3)
    assert payments.reserve_item(item_id) is True
    row = db.get("SELECT status, quantity FROM items WHERE id = ?", (item_id,))
    assert row["status"] == "active"
    assert row["quantity"] == 2

    assert payments.reserve_item(item_id, quantity=2) is True
    row = db.get("SELECT status, quantity FROM items WHERE id = ?", (item_id,))
    assert row["status"] == "sold"
    assert row["quantity"] == 0

    assert payments.reserve_item(item_id) is False


def test_reserve_item_rejects_oversell():
    item_id = _make_item_row(1)
    assert payments.reserve_item(item_id, quantity=2) is False
    row = db.get("SELECT status, quantity FROM items WHERE id = ?", (item_id,))
    assert row["status"] == "active"
    assert row["quantity"] == 1


def test_refund_restores_reserved_stock():
    item_id = _make_item_row(2)
    assert payments.reserve_item(item_id) is True
    txn_id = str(uuid.uuid4())
    buyer_id = str(uuid.uuid4())
    seller_id = str(uuid.uuid4())
    db.run(
        "INSERT INTO transactions (id, item_id, item_title, amount, currency, buyer_id, seller_id, method, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'card', 'pending')",
        (txn_id, item_id, "Reserved Item", 1000, "NGN", buyer_id, seller_id),
    )
    txn = db.get("SELECT * FROM transactions WHERE id = ?", (txn_id,))
    assert payments.refund_txn(txn) is True
    row = db.get("SELECT status, quantity FROM items WHERE id = ?", (item_id,))
    assert row["status"] == "active"
    assert row["quantity"] == 2


def test_insert_transaction_rejects_oversell_before_creating_row():
    item_id = _make_item_row(0)
    item = db.get("SELECT * FROM items WHERE id = ?", (item_id,))
    txn_id = str(uuid.uuid4())
    with pytest.raises(HTTPException) as exc:
        payments.insert_transaction(
            txn_id=txn_id,
            item=item,
            amount=1000,
            currency="NGN",
            buyer_id=str(uuid.uuid4()),
            seller_id=item["seller_id"],
            method="card",
            status="pending",
            paystack_ref=None,
            payment_method_id=None,
            promo_code="",
            discount_amount=0,
            original_amount=1000,
            provider_ref="",
        )
    assert exc.value.status_code == 409
    assert db.get("SELECT id FROM transactions WHERE id = ?", (txn_id,)) is None


def test_apply_credit_rejects_stale_gift_card_balance():
    user_id = _signup()
    payments.get_wallet(user_id)
    card_id = str(uuid.uuid4())
    db.run(
        "INSERT INTO gift_cards (id, code, original_cents, purchase_cents, balance_cents, status) "
        "VALUES (?, ?, ?, ?, ?, 'active')",
        (card_id, "STALE-" + uuid.uuid4().hex[:8].upper(), 5000, 5000, 5000),
    )
    db.run("UPDATE gift_cards SET balance_cents = 0 WHERE id = ?", (card_id,))
    stale_card = {"id": card_id, "balance_cents": 5000}
    with pytest.raises(HTTPException) as exc:
        payments.apply_credit(user_id, stale_card, 5000)
    assert exc.value.status_code == 402
    assert db.get("SELECT status FROM gift_cards WHERE id = ?", (card_id,))["status"] == "active"


def test_refund_txn_is_idempotent_with_stale_row():
    item_id = _make_item_row(2)
    assert payments.reserve_item(item_id) is True
    txn_id = str(uuid.uuid4())
    buyer_id = _signup()
    seller_id = str(uuid.uuid4())
    db.run(
        "INSERT INTO transactions (id, item_id, item_title, amount, currency, buyer_id, seller_id, method, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'card', 'pending')",
        (txn_id, item_id, "Refund Item", 1000, "NGN", buyer_id, seller_id),
    )
    txn = db.get("SELECT * FROM transactions WHERE id = ?", (txn_id,))
    assert payments.refund_txn(dict(txn)) is True
    assert payments.refund_txn(dict(txn)) is False
    row = db.get("SELECT status, quantity FROM items WHERE id = ?", (item_id,))
    assert row["status"] == "active"
    assert row["quantity"] == 2


def test_buyer_cannot_refund_completed_payment():
    buyer_id, token = _signup_with_token()
    seller_id = str(uuid.uuid4())
    item_id = _make_item_row(1, seller_id=seller_id)
    txn_id = str(uuid.uuid4())
    db.run(
        "INSERT INTO transactions (id, item_id, item_title, amount, currency, buyer_id, seller_id, method, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'card', 'completed')",
        (txn_id, item_id, "Completed Item", 1000, "NGN", buyer_id, seller_id),
    )
    res = client.post(
        f"/api/payments/refund/{txn_id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res.status_code == 403
    assert db.get("SELECT status FROM transactions WHERE id = ?", (txn_id,))["status"] == "completed"


# ---- H3: escrow blocked while a dispute is open ------------------------------


def test_finalize_blocked_by_open_dispute():
    item_id = _make_item_row(1)
    txn_id = str(uuid.uuid4())
    buyer = str(uuid.uuid4())
    seller = str(uuid.uuid4())
    db.run(
        "INSERT INTO transactions (id, item_id, item_title, amount, currency, buyer_id, seller_id, method, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
        (txn_id, item_id, "Disputed Item", 1000, "NGN", buyer, seller, "card"),
    )
    db.run(
        "INSERT INTO disputes (id, transaction_id, opened_by, reason, status) "
        "VALUES (?, ?, ?, ?, 'open')",
        (str(uuid.uuid4()), txn_id, buyer, "Item never arrived"),
    )

    txn = db.get("SELECT * FROM transactions WHERE id = ?", (txn_id,))
    assert payments.finalize_completed(txn) is False
    assert db.get("SELECT status FROM transactions WHERE id = ?", (txn_id,))["status"] == "pending"


# ---- H5: gift card redemption is single-use ---------------------------------


def test_gift_card_redeem_claim_is_single_use():
    user_id = _signup()
    code = "TEST-" + uuid.uuid4().hex[:8].upper()
    db.run(
        "INSERT INTO gift_cards (id, code, original_cents, purchase_cents, balance_cents, status) "
        "VALUES (?, ?, ?, ?, ?, 'active')",
        (str(uuid.uuid4()), code, 5000, 5000, 5000),
    )
    giftcards.get_wallet(user_id)
    before = db.get("SELECT credit_cents FROM wallets WHERE user_id = ?", (user_id,))["credit_cents"]

    assert giftcards.redeem_gift_card(code, user_id) == 5000
    with pytest.raises(ValueError):
        giftcards.redeem_gift_card(code, user_id)

    after = db.get("SELECT credit_cents FROM wallets WHERE user_id = ?", (user_id,))["credit_cents"]
    assert after - before == 5000


# ---- H1: rate limiting -------------------------------------------------------


def test_sliding_window_limiter():
    limiter = SlidingWindowLimiter()
    assert limiter.allow("k", 2, 60) is True
    assert limiter.allow("k", 2, 60) is True
    assert limiter.allow("k", 2, 60) is False
    assert limiter.allow("other", 2, 60) is True


def test_rate_limit_middleware_returns_429():
    async def ok(_request):
        return JSONResponse({"ok": True})

    small = Starlette(routes=[Route("/api/auth/login", ok, methods=["POST"])])
    small.add_middleware(RateLimitMiddleware, enabled=True)
    limited = TestClient(small)
    codes = [limited.post("/api/auth/login").status_code for _ in range(12)]
    assert codes[0] == 200
    assert 429 in codes


# ---- Phase 0: critical routes still exist -----------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/health"),
        ("POST", "/api/auth/login"),
        ("POST", "/api/auth/signup"),
        ("GET", "/api/items"),
        ("POST", "/api/payments/create-intent"),
        ("POST", "/api/payments/gift-cards/redeem"),
        ("POST", "/api/webhooks/paystack"),
        ("POST", "/api/disputes"),
    ],
)
def test_critical_route_exists(method, path):
    res = TestClient(app).request(method, path, json={})
    assert res.status_code != 404, f"{method} {path} is missing"
