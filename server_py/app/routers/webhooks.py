import hashlib
import json
import logging
import uuid

from fastapi import APIRouter, HTTPException, Request

from .. import config, db, kyc_providers, orders_service, payment_providers
from ..currencies import DEFAULT_CURRENCY
from ..notifications import notify
from ..paystack import to_minor_units, verify_paystack_webhook
from .payments import refund_txn, refund_oversold, settle_awaiting_transactions
from .subscriptions import activate_plan, plan_id_for_code

logger = logging.getLogger("tradehub")

router = APIRouter()


def _obj(value):
    # Mirrors JS optional chaining on nested payload fields.
    return value if isinstance(value, dict) else {}


def _plan_code_arg(data):
    # `data.plan` is an object on most payloads but a bare code string on some.
    plan_field = data.get("plan")
    if isinstance(plan_field, dict):
        return plan_field.get("plan_code")
    if isinstance(plan_field, str):
        return plan_field
    return None


def _expected_minor_for_reference(reference):
    txns = db.all("SELECT amount, credit_cents, currency, order_id FROM transactions WHERE paystack_reference = ?", (reference,))
    if not txns:
        return None, None
    currency = str(txns[0].get("currency") or DEFAULT_CURRENCY).upper()
    if any(str(t.get("currency") or DEFAULT_CURRENCY).upper() != currency for t in txns):
        return None, None
    order_id = txns[0].get("order_id")
    order = db.get("SELECT total_cents FROM orders WHERE id = ?", (order_id,)) if order_id else None
    credit_total = sum(int(t.get("credit_cents") or 0) for t in txns)
    if order is not None:
        expected = int(order["total_cents"] or 0) - credit_total
    else:
        expected = sum(int(round(float(t["amount"]) * 100)) - int(t.get("credit_cents") or 0) for t in txns)
    return max(0, expected), currency


def _provider_reference(data):
    for key in ("tx_ref", "reference", "merchant_reference", "paymentReference"):
        value = data.get(key)
        if value:
            return str(value)
    return ""


def _provider_successful(payload):
    status = str(payload.get("status") or payload.get("paymentStatus") or "").lower()
    return status in ("success", "successful", "completed", "paid")


def _claim_webhook_event(provider, event_id, event_type, reference, raw):
    existing = db.get(
        "SELECT status, created_at FROM webhook_events WHERE provider = ? AND event_id = ?",
        (provider, event_id),
    )
    if existing and existing["status"] == "processed":
        return False
    if existing:
        claimed = db.run(
            """
            UPDATE webhook_events
            SET status = 'processing', event_type = ?, reference = ?, payload_json = ?, processed_at = NULL
            WHERE provider = ? AND event_id = ?
              AND (status = 'failed' OR (status = 'processing' AND created_at <= datetime('now', '-15 minutes')))
            """,
            (event_type, reference, raw.decode("utf-8", errors="replace")[:50000], provider, event_id),
        )
        if not claimed.get("changes"):
            return False
    else:
        db.run(
            "INSERT INTO webhook_events (id, provider, event_id, event_type, reference, payload_json, status) "
            "VALUES (?, ?, ?, ?, ?, ?, 'processing')",
            (str(uuid.uuid4()), provider, event_id, event_type, reference, raw.decode("utf-8", errors="replace")[:50000]),
        )
    return True


def _settle_provider_payment(provider_name, reference):
    txns = db.all(
        "SELECT * FROM transactions WHERE (paystack_reference = ? OR provider_ref = ?) "
        "AND status = 'awaiting_payment' AND payment_provider = ?",
        (reference, reference, provider_name),
    )
    if not txns:
        return {"received": True, "ignored": True}
    won, lost = settle_awaiting_transactions(txns)
    for txn in won:
        notify(
            txn["buyer_id"],
            "payment",
            "Payment Received",
            f'Payment for "{txn["item_title"]}" was received and is held in escrow.',
        )
    for txn in lost:
        refund_oversold(txn)
    if won:
        orders_service.mark_order_paid(reference=reference)
    return {"received": True, "settled": len(won), "refunded": len(lost)}


def _handle_paystack_event(event_type, data):
    if event_type == "charge.success":
        reference = data.get("reference")
        if not reference:
            raise RuntimeError("Missing reference in charge.success payload")

        txns = db.all(
            "SELECT * FROM transactions WHERE paystack_reference = ? AND status = 'awaiting_payment'",
            (reference,),
        )
        if txns:
            expected_minor, expected_currency = _expected_minor_for_reference(reference)
            paid_minor = data.get("amount")
            paid_currency = str(data.get("currency") or "").upper()
            try:
                paid_minor = int(paid_minor)
            except (TypeError, ValueError):
                paid_minor = None
            if expected_minor is not None and paid_minor is not None and paid_currency:
                if paid_minor != expected_minor or paid_currency != expected_currency:
                    raise RuntimeError("Paystack amount/currency mismatch for reference")

        won, lost = settle_awaiting_transactions(txns)
        for txn in won:
            notify(
                txn["buyer_id"],
                "payment",
                "Payment Received",
                f'Payment for "{txn["item_title"]}" was received and is held in escrow.',
            )
        for txn in lost:
            refund_oversold(txn)
        if won:
            orders_service.mark_order_paid(reference=reference)

        # Pending plan upgrade activated by reference. This covers callbacks
        # that omit metadata but persisted pending_plan + paystack_reference.
        pending_sub = db.get(
            "SELECT * FROM subscriptions WHERE paystack_reference = ? AND pending_plan IS NOT NULL",
            (reference,),
        )
        if pending_sub:
            activate_plan(
                pending_sub["user_id"],
                pending_sub["pending_plan"],
                {
                    "subscriptionCode": data.get("subscription_code")
                    or _obj(data.get("plan")).get("subscription_code"),
                    "emailToken": _obj(data.get("customer")).get("email_token"),
                },
            )
            logger.info("Subscription activated via webhook: %s", reference)

        # Save the reusable authorization so the buyer can check out faster next time.
        auth = _obj(data.get("authorization"))
        if auth.get("authorization_code") and auth.get("reusable") and len(txns) > 0:
            txn = txns[0]
            try:
                existing = db.get(
                    "SELECT id FROM payment_methods WHERE user_id = ? AND last4 = ? AND brand = ?",
                    (txn["buyer_id"], auth.get("last4"), auth.get("card_type")),
                )
                if existing:
                    db.run(
                        "UPDATE payment_methods SET paystack_authorization_code = ? WHERE id = ?",
                        (auth.get("authorization_code"), existing["id"]),
                    )
                else:
                    db.run(
                        """
                        INSERT INTO payment_methods (id, user_id, paystack_authorization_code, brand, card_type, last4, exp_month, exp_year, is_default)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                        """,
                        (
                            str(uuid.uuid4()),
                            txn["buyer_id"],
                            auth.get("authorization_code"),
                            auth.get("card_type"),
                            auth.get("card_type"),
                            auth.get("last4"),
                            auth.get("exp_month"),
                            auth.get("exp_year"),
                        ),
                    )
            except Exception as err:
                logger.warning("Could not save paystack auth code: %s", err)

        # Subscription purchase activation (paid plan upgrade). When the charge
        # was initialized with a plan, Paystack returns the subscription
        # identifiers we need to manage renewal/cancellation later.
        meta = _obj(data.get("metadata"))
        sub_info = {
            "subscriptionCode": data.get("subscription_code")
            or _obj(data.get("subscription")).get("subscription_code"),
            "emailToken": _obj(data.get("customer")).get("email_token")
            or _obj(data.get("subscription")).get("email_token"),
        }
        if meta.get("userId") and meta.get("plan"):
            activate_plan(meta["userId"], meta["plan"], sub_info)
        elif sub_info["subscriptionCode"]:
            # Fallback: map the returned plan code back to a tier and match the
            # buyer by the persisted subscription code or their email.
            plan_id = plan_id_for_code(_plan_code_arg(data))
            existing = db.get(
                "SELECT * FROM subscriptions WHERE paystack_subscription_code = ?",
                (sub_info["subscriptionCode"],),
            )
            user = {"id": existing["user_id"]} if existing else None
            customer_email = _obj(data.get("customer")).get("email")
            if not user and customer_email:
                user = db.get("SELECT id FROM users WHERE email = ?", (customer_email,))
            if user and plan_id:
                activate_plan(user["id"], plan_id, sub_info)

        logger.info("Paystack charge succeeded: %s", reference)

    elif event_type == "subscription.create":
        code = data.get("subscription_code")
        email_token = data.get("email_token")
        plan_id = plan_id_for_code(_plan_code_arg(data))
        if code:
            existing = db.get(
                "SELECT * FROM subscriptions WHERE paystack_subscription_code = ?", (code,)
            )
            if existing:
                db.run(
                    """
                    UPDATE subscriptions SET status = 'active',
                      paystack_email_token = COALESCE(?, paystack_email_token),
                      updated_at = datetime('now')
                    WHERE id = ?
                    """,
                    (email_token or None, existing["id"]),
                )
            elif plan_id:
                customer_email = _obj(data.get("customer")).get("email")
                user = db.get("SELECT id FROM users WHERE email = ?", (customer_email,)) if customer_email else None
                if user:
                    activate_plan(user["id"], plan_id, {"subscriptionCode": code, "emailToken": email_token})
            logger.info("Paystack subscription created: %s", code)

    elif event_type == "subscription.not_renew":
        code = data.get("subscription_code")
        sub = db.get(
            "SELECT * FROM subscriptions WHERE paystack_subscription_code = ?", (code,)
        ) if code else None
        if sub:
            # Keep access until the end of the paid period; only flag non-renewal.
            db.run(
                """
                UPDATE subscriptions SET status = 'active',
                  cancelled_at = datetime('now'), updated_at = datetime('now')
                WHERE id = ?
                """,
                (sub["id"],),
            )
            notify(
                sub["user_id"],
                "system",
                "Subscription Not Renewing",
                "Your subscription will not renew. You keep access until the end of the current period.",
            )
            logger.info("Paystack subscription not renewing: %s", code)

    elif event_type == "subscription.disable":
        code = data.get("subscription_code")
        sub = db.get(
            "SELECT * FROM subscriptions WHERE paystack_subscription_code = ?", (code,)
        ) if code else None
        if sub and sub["plan"] != "free":
            db.run(
                """
                UPDATE subscriptions SET plan = 'free', status = 'cancelled',
                  cancelled_at = datetime('now'),
                  paystack_subscription_code = NULL,
                  paystack_email_token = NULL,
                  updated_at = datetime('now')
                WHERE id = ?
                """,
                (sub["id"],),
            )
            notify(
                sub["user_id"],
                "system",
                "Plan Cancelled",
                "Your paid plan has been cancelled and moved to Free.",
            )
            logger.info("Paystack subscription disabled: %s", code)

    elif event_type == "invoice.payment_failed":
        code = _obj(data.get("subscription")).get("subscription_code") or data.get("subscription_code")
        sub = db.get(
            "SELECT * FROM subscriptions WHERE paystack_subscription_code = ?", (code,)
        ) if code else None
        customer_email = _obj(data.get("customer")).get("email")
        if not sub and customer_email:
            user = db.get("SELECT id FROM users WHERE email = ?", (customer_email,))
            if user:
                sub = db.get("SELECT * FROM subscriptions WHERE user_id = ?", (user["id"],))
        if sub:
            db.run(
                "UPDATE subscriptions SET status = 'past_due', updated_at = datetime('now') WHERE id = ?",
                (sub["id"],),
            )
            notify(
                sub["user_id"],
                "payment",
                "Subscription Payment Failed",
                "We could not charge your card for your subscription. Please update your payment method to keep your plan.",
            )
            logger.warning("Paystack subscription invoice failed: %s", code or customer_email)

    elif event_type in ("charge.failed", "charge.abandoned"):
        reference = data.get("reference")
        if reference:
            db.run(
                "UPDATE transactions SET status = 'failed' "
                "WHERE paystack_reference = ? AND status = 'awaiting_payment'",
                (reference,),
            )
            logger.warning("Paystack charge failed/abandoned: %s", reference)

    elif event_type == "refund.processed":
        txn_field = data.get("transaction")
        reference = txn_field.get("reference") if isinstance(txn_field, dict) else txn_field
        if not reference:
            return
        txn = db.get("SELECT * FROM transactions WHERE paystack_reference = ?", (reference,))
        if txn and txn["status"] != "refunded":
            # Local bookkeeping only; the Paystack refund already happened.
            refund_txn(txn, {"skip_gateway": True})
            notify(
                txn["buyer_id"],
                "system",
                "Payment Refunded",
                f'Payment for "{txn["item_title"]}" has been refunded.',
            )
            logger.info("Paystack refund processed for %s", reference)

    elif event_type == "transfer.success":
        transfer_code = data.get("transfer_code") or data.get("id")
        recipient_code = _obj(data.get("recipient")).get("recipient_code")
        if not transfer_code:
            return
        payout = db.get("SELECT * FROM payouts WHERE transfer_code = ?", (transfer_code,)) or db.get(
            "SELECT * FROM payouts WHERE recipient_code = ?", (recipient_code,)
        )
        if payout and payout["status"] != "completed":
            if payout["status"] in ("pending", "approved"):
                db.run(
                    "UPDATE wallets SET pending_cents = pending_cents - ? WHERE user_id = ?",
                    (payout["amount_cents"], payout["user_id"]),
                )
            db.run(
                "UPDATE payouts SET status = 'completed', processed_at = datetime('now') WHERE id = ?",
                (payout["id"],),
            )
            notify(
                payout["user_id"],
                "payment",
                "Payout Sent",
                f"Your payout of {payout['amount_cents'] / 100:.2f} has been sent.",
            )
            logger.info("Paystack transfer succeeded: %s", transfer_code)

    elif event_type in ("transfer.failed", "transfer.reversed"):
        transfer_code = data.get("transfer_code") or data.get("id")
        if not transfer_code:
            return
        payout = db.get("SELECT * FROM payouts WHERE transfer_code = ?", (transfer_code,))
        if payout and payout["status"] not in ("rejected", "completed"):
            net_cents = int(payout.get("net_amount_cents") or payout["amount_cents"])
            db.run(
                "UPDATE wallets SET available_cents = available_cents + ?, "
                "pending_cents = pending_cents - ? WHERE user_id = ?",
                (net_cents, payout["amount_cents"], payout["user_id"]),
            )
            db.run(
                "UPDATE payouts SET status = 'rejected', processed_at = datetime('now'), "
                "admin_notes = 'Transfer failed at Paystack' WHERE id = ?",
                (payout["id"],),
            )
            notify(
                payout["user_id"],
                "payment",
                "Payout Reverted",
                "Your payout could not be completed and has been returned to your balance.",
            )
            logger.warning("Paystack transfer %s: %s", event_type, transfer_code)

    else:
        logger.debug("Unhandled Paystack event type: %s", event_type)


# Paystack webhook handler. Requires PAYSTACK_WEBHOOK_SECRET to be configured;
# requests without a valid signature are rejected (HMAC-SHA512).
@router.post("/paystack")
async def paystack_webhook(request: Request):
    if not config.PAYSTACK_WEBHOOK_SECRET:
        logger.error("Paystack webhook rejected: PAYSTACK_WEBHOOK_SECRET not configured")
        raise HTTPException(status_code=503, detail={"error": "Paystack webhook secret not configured"})

    raw = await request.body()
    signature = request.headers.get("x-paystack-signature")
    if not verify_paystack_webhook(raw, signature):
        logger.warning("Paystack webhook rejected: invalid signature")
        raise HTTPException(status_code=400, detail={"error": "Invalid signature"})

    try:
        event = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail={"error": "Invalid JSON payload"})

    event_type = str(event.get("event") or "")
    data = event.get("data") or {}
    reference = str((_obj(data).get("reference") or ""))
    event_id = str(event.get("id") or "").strip() or hashlib.sha256(raw).hexdigest()

    with db.transaction():
        existing = db.get(
            "SELECT status, created_at FROM webhook_events WHERE provider = ? AND event_id = ?",
            ("paystack", event_id),
        )
        if existing and existing["status"] == "processed":
            return {"received": True, "duplicate": True}
        if existing:
            claimed = db.run(
                """
                UPDATE webhook_events
                SET status = 'processing', event_type = ?, reference = ?, payload_json = ?, processed_at = NULL
                WHERE provider = ? AND event_id = ?
                  AND (status = 'failed' OR (status = 'processing' AND created_at <= datetime('now', '-15 minutes')))
                """,
                (event_type, reference, json.dumps(event)[:50000], "paystack", event_id),
            )
            if not claimed.get("changes"):
                return {"received": True, "duplicate": True}
        else:
            db.run(
                "INSERT INTO webhook_events (id, provider, event_id, event_type, reference, payload_json, status) VALUES (?, 'paystack', ?, ?, ?, ?, 'processing')",
                (str(uuid.uuid4()), event_id, event_type, reference, json.dumps(event)[:50000]),
            )

    try:
        with db.transaction():
            _handle_paystack_event(event_type, data)
            db.run("UPDATE webhook_events SET status = 'processed', processed_at = datetime('now') WHERE provider = ? AND event_id = ?", ("paystack", event_id))
    except Exception:
        db.run("UPDATE webhook_events SET status = 'failed', processed_at = datetime('now') WHERE provider = ? AND event_id = ?", ("paystack", event_id))
        logger.exception("Paystack webhook handler error")
        raise HTTPException(status_code=500, detail={"error": "Webhook handler error"})

    return {"received": True}


async def _provider_webhook(request: Request, provider_name):
    provider = {"flutterwave": payment_providers.flutterwave, "fincra": payment_providers.fincra}.get(provider_name)
    if not provider or not provider.configured():
        raise HTTPException(status_code=503, detail={"error": f"{provider_name} is not configured"})
    raw = await request.body()
    header = "verif-hash" if provider_name == "flutterwave" else "x-fincra-signature"
    signature = request.headers.get(header) or ""
    if not provider.verify_webhook(raw, signature):
        raise HTTPException(status_code=400, detail={"error": "Invalid signature"})
    try:
        event = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail={"error": "Invalid JSON payload"})
    data = _obj(event.get("data"))
    reference = _provider_reference(data) or _provider_reference(_obj(event.get("payload")))
    event_type = str(event.get("event") or event.get("type") or "payment.webhook")
    event_id = str(data.get("id") or event.get("id") or "").strip() or hashlib.sha256(raw).hexdigest()
    if not reference:
        raise HTTPException(status_code=400, detail={"error": "Missing payment reference"})
    with db.transaction():
        if not _claim_webhook_event(provider_name, event_id, event_type, reference, raw):
            return {"received": True, "duplicate": True}
    try:
        verified = provider.verify(reference)
        if not _provider_successful(verified):
            raise RuntimeError(f"{provider_name} payment not successful")
        expected_minor, expected_currency = _expected_minor_for_reference(reference)
        amount = verified.get("amount") if isinstance(verified, dict) else None
        currency = str((verified.get("currency") if isinstance(verified, dict) else None) or "").upper()
        if expected_minor is not None and amount is not None and currency:
            paid_minor = int(round(float(amount) * 100))
            if paid_minor != expected_minor or currency != expected_currency:
                raise RuntimeError("Provider amount/currency mismatch for reference")
        result = _settle_provider_payment(provider_name, reference)
        with db.transaction():
            db.run(
                "UPDATE webhook_events SET status = 'processed', processed_at = datetime('now') "
                "WHERE provider = ? AND event_id = ?",
                (provider_name, event_id),
            )
        return result
    except Exception:
        db.run(
            "UPDATE webhook_events SET status = 'failed', processed_at = datetime('now') "
            "WHERE provider = ? AND event_id = ?",
            (provider_name, event_id),
        )
        logger.exception("%s webhook handler error", provider_name)
        raise HTTPException(status_code=500, detail={"error": "Webhook handler error"})


@router.post("/flutterwave")
async def flutterwave_webhook(request: Request):
    return await _provider_webhook(request, "flutterwave")


@router.post("/fincra")
async def fincra_webhook(request: Request):
    return await _provider_webhook(request, "fincra")


@router.post("/kyc/{provider_name}")
async def kyc_webhook(provider_name: str, request: Request):
    provider = kyc_providers.PROVIDERS.get(provider_name)
    if not provider or not provider.configured():
        raise HTTPException(status_code=503, detail={"error": f"{provider_name} is not configured"})
    raw = await request.body()
    signature = request.headers.get("x-kyc-signature") or request.headers.get("verif-hash") or ""
    if not provider.verify_webhook(raw, signature):
        raise HTTPException(status_code=400, detail={"error": "Invalid signature"})
    try:
        event = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail={"error": "Invalid JSON payload"})
    data = _obj(event.get("data")) or event
    reference = str(data.get("reference") or data.get("job_id") or "")
    if not reference:
        raise HTTPException(status_code=400, detail={"error": "Missing verification reference"})
    event_id = str(event.get("id") or reference or hashlib.sha256(raw).hexdigest())
    event_type = str(event.get("event") or event.get("type") or "kyc.result")
    request_row = db.get(
        "SELECT * FROM verification_requests WHERE kyc_provider = ? AND kyc_provider_reference = ?",
        (provider_name, reference),
    )
    if not request_row:
        return {"received": True, "ignored": True}
    with db.transaction():
        if not _claim_webhook_event(f"kyc_{provider_name}", event_id, event_type, reference, raw):
            return {"received": True, "duplicate": True}
    status = str(data.get("status") or "").lower()
    approved = status in ("approved", "success", "successful", "verified")
    rejected = status in ("rejected", "failed", "denied")
    if approved:
        db.run(
            "UPDATE verification_requests SET status = 'approved', kyc_provider_status = ?, reviewed_at = datetime('now') WHERE id = ?",
            (status, request_row["id"]),
        )
        db.run("UPDATE users SET identity_verified = 1 WHERE id = ?", (request_row["user_id"],))
        notify(
            request_row["user_id"],
            "verification",
            "Verification Approved",
            "Your identity verification was approved.",
        )
    elif rejected:
        db.run(
            "UPDATE verification_requests SET status = 'rejected', kyc_provider_status = ?, reviewed_at = datetime('now') WHERE id = ?",
            (status, request_row["id"]),
        )
        notify(
            request_row["user_id"],
            "verification",
            "Verification Rejected",
            "Your identity verification could not be completed. Please try again.",
        )
    else:
        db.run(
            "UPDATE verification_requests SET kyc_provider_status = ? WHERE id = ?",
            (status, request_row["id"]),
        )
    with db.transaction():
        db.run(
            "UPDATE webhook_events SET status = 'processed', processed_at = datetime('now') "
            "WHERE provider = ? AND event_id = ?",
            (f"kyc_{provider_name}", event_id),
        )
    return {"received": True, "status": status}


# Legacy Stripe webhook endpoint. Kept as a 404-safe stub so old deploy configs
# that still send to /api/webhooks/stripe don't error; it is not processed.
@router.post("/stripe")
def stripe_webhook():
    return {"received": True, "ignored": True}
