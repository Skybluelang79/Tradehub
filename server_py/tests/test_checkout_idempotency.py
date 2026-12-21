import uuid

from fastapi.testclient import TestClient
from fastapi import HTTPException

from app import db
from app.main import app
from app.routers import payments as payments_router

client = TestClient(app)


def signup(name):
    email = f"{name}_{uuid.uuid4().hex[:8]}@test.dev"
    res = client.post(
        "/api/auth/signup",
        json={"name": name, "email": email, "password": "secret123", "username": name.lower()},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    return {"Authorization": f"Bearer {body['token']}"}, body["user"]


def auth(headers):
    return headers


def make_item(seller_headers):
    res = client.post(
        "/api/items",
        json={
            "title": f"Idempotent Item {uuid.uuid4().hex[:6]}",
            "description": "checkout idempotency test item",
            "price": 100,
            "category": "Electronics",
            "condition": "good",
            "images": ["https://example.com/a.jpg"],
            "quantity": 5,
        },
        headers=seller_headers,
    )
    assert res.status_code == 201, res.text
    return res.json()["item"]


def seed_wallet(user_id, credit_cents):
    db.run(
        "INSERT OR IGNORE INTO wallets (user_id, credit_cents) VALUES (?, ?)",
        (user_id, 0),
    )
    db.run("UPDATE wallets SET credit_cents = ? WHERE user_id = ?", (credit_cents, user_id))


def checkout_headers(key):
    return {"Idempotency-Key": key}


def test_create_intent_replays_same_key():
    buyer_headers, buyer = signup("IdemBuyer")
    seller_headers, _ = signup("IdemSeller")
    item = make_item(seller_headers)
    seed_wallet(buyer["id"], 100000)
    key = str(uuid.uuid4())
    payload = {"itemId": item["id"], "method": "credit"}

    first = client.post("/api/payments/create-intent", json=payload, headers={**buyer_headers, **checkout_headers(key)})
    assert first.status_code == 200, first.text
    assert first.json()["paid"] is True

    replay = client.post("/api/payments/create-intent", json=payload, headers={**buyer_headers, **checkout_headers(key)})
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()

    count = db.get("SELECT COUNT(*) AS n FROM transactions WHERE buyer_id = ?", (buyer["id"],))
    assert count["n"] == 1


def test_create_intent_rejects_key_reuse_with_different_payload():
    buyer_headers, buyer = signup("IdemConflictBuyer")
    seller_headers, _ = signup("IdemConflictSeller")
    first_item = make_item(seller_headers)
    second_item = make_item(seller_headers)
    seed_wallet(buyer["id"], 200000)
    key = str(uuid.uuid4())

    first = client.post(
        "/api/payments/create-intent",
        json={"itemId": first_item["id"], "method": "credit"},
        headers={**buyer_headers, **checkout_headers(key)},
    )
    assert first.status_code == 200, first.text

    conflict = client.post(
        "/api/payments/create-intent",
        json={"itemId": second_item["id"], "method": "credit"},
        headers={**buyer_headers, **checkout_headers(key)},
    )
    assert conflict.status_code == 409
    assert "different checkout" in conflict.json()["error"]


def test_cart_checkout_replays_same_key():
    buyer_headers, buyer = signup("CartIdemBuyer")
    seller_headers, _ = signup("CartIdemSeller")
    item = make_item(seller_headers)
    seed_wallet(buyer["id"], 100000)
    assert client.delete("/api/payments/cart", headers=buyer_headers).status_code == 200
    added = client.post(
        "/api/payments/cart",
        json={"itemId": item["id"], "quantity": 1},
        headers=buyer_headers,
    )
    assert added.status_code == 201, added.text

    key = str(uuid.uuid4())
    payload = {"method": "credit"}
    first = client.post(
        "/api/payments/cart/checkout",
        json=payload,
        headers={**buyer_headers, **checkout_headers(key)},
    )
    assert first.status_code == 200, first.text
    assert first.json()["paid"] is True

    cart = client.get("/api/payments/cart", headers=buyer_headers)
    assert cart.json()["count"] == 0

    replay = client.post(
        "/api/payments/cart/checkout",
        json=payload,
        headers={**buyer_headers, **checkout_headers(key)},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()

    count = db.get("SELECT COUNT(*) AS n FROM transactions WHERE buyer_id = ?", (buyer["id"],))
    assert count["n"] == 1


def test_checkout_write_failure_rolls_back_stock_and_credit(monkeypatch):
    buyer_headers, buyer = signup("AtomicBuyer")
    seller_headers, _ = signup("AtomicSeller")
    item = make_item(seller_headers)
    seed_wallet(buyer["id"], 100000)
    key = str(uuid.uuid4())

    def boom(*args, **kwargs):
        raise HTTPException(status_code=500, detail={"error": "order write failed"})

    monkeypatch.setattr(payments_router, "attach_checkout_order", boom)
    failed = client.post(
        "/api/payments/create-intent",
        json={"itemId": item["id"], "method": "credit"},
        headers={**buyer_headers, **checkout_headers(key)},
    )
    assert failed.status_code == 500

    txn_count = db.get("SELECT COUNT(*) AS n FROM transactions WHERE buyer_id = ?", (buyer["id"],))
    assert txn_count["n"] == 0

    wallet = db.get("SELECT credit_cents FROM wallets WHERE user_id = ?", (buyer["id"],))
    assert wallet["credit_cents"] == 100000

    stored_item = db.get("SELECT status, quantity FROM items WHERE id = ?", (item["id"],))
    assert stored_item["status"] != "sold"
    assert stored_item["quantity"] == 5

    idem = db.get(
        "SELECT status FROM checkout_idempotency WHERE user_id = ? AND key = ?",
        (buyer["id"], key),
    )
    assert idem is None
