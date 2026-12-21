import uuid

from fastapi.testclient import TestClient

from app import db
from app.main import app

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


def make_item(seller_headers, pickup_available=True):
    res = client.post(
        "/api/items",
        json={
            "title": f"Fulfillment Item {uuid.uuid4().hex[:6]}",
            "description": "fulfillment analytics test item",
            "price": 100,
            "category": "Electronics",
            "condition": "good",
            "images": ["https://example.com/a.jpg"],
            "quantity": 5,
            "pickup_available": pickup_available,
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


def test_seller_analytics_reports_pickup_fulfillment_and_revenue_trend():
    buyer_headers, buyer = signup("FulfillmentBuyer")
    seller_headers, _ = signup("FulfillmentSeller")
    item = make_item(seller_headers)
    seed_wallet(buyer["id"], 100000)

    checkout = client.post(
        "/api/payments/create-intent",
        json={"itemId": item["id"], "method": "credit", "fulfillmentMethod": "pickup"},
        headers=buyer_headers,
    )
    assert checkout.status_code == 200, checkout.text
    order_id = checkout.json()["orderId"]

    shipment = client.post(
        f"/api/orders/{order_id}/shipments",
        json={},
        headers=seller_headers,
    )
    assert shipment.status_code == 201, shipment.text
    shipment_row = shipment.json()["order"]["shipments"][0]
    assert shipment_row["carrier"] == "Pickup"
    assert shipment_row["service"] == "Local pickup"

    confirmed = client.post(f"/api/orders/{order_id}/confirm-delivery", headers=buyer_headers)
    assert confirmed.status_code == 200, confirmed.text

    res = client.get("/api/payments/analytics/seller", headers=seller_headers)
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["fulfillment"]["pickup"] >= 1
    assert data["fulfillment"]["delivered"] >= 1
    assert any(sale["fulfillment_method"] == "pickup" for sale in data["sales"])
    assert any(sale["shipment_status"] == "delivered" for sale in data["sales"])
    assert len(data["revenue"]["byDay"]) >= 1
    assert data["revenue"]["byDay"][0]["sales"] >= 1


def test_checkout_rejects_pickup_when_item_disallows_it():
    buyer_headers, buyer = signup("NoPickupBuyer")
    seller_headers, _ = signup("NoPickupSeller")
    item = make_item(seller_headers, pickup_available=False)
    seed_wallet(buyer["id"], 100000)

    res = client.post(
        "/api/payments/create-intent",
        json={"itemId": item["id"], "method": "credit", "fulfillmentMethod": "pickup"},
        headers=buyer_headers,
    )
    assert res.status_code == 400, res.text
    assert "pickup" in str(res.json()["error"]).lower()
