import hashlib
import json
import logging
import uuid

from fastapi import APIRouter, Body, Depends, Header, HTTPException

from .. import commerce, config, db, orders_service, payment_providers
from ..currencies import convert, DEFAULT_CURRENCY, is_paystack_currency, is_valid_currency, normalize_currency, USD_RATES
from ..datetime_util import parse_iso, utc_now
from ..deps import require_admin, require_user
from ..email import send_notification_email
from ..notifications import notify
from .payment_events import log_payment_event
from ..paystack import (
    PAYSTACK_PUBLIC_KEY,
    PaystackError,
    is_paystack_configured,
    paystack,
    to_major_units,
    to_minor_units,
)
from ..plans import get_effective_plan, get_plan
from ..promotions import consume_promo, release_promo, validate_and_apply_promo
from ..referrals import credit_first_purchase

logger = logging.getLogger("tradehub")

router = APIRouter()

ALLOW_DEMO_PAYMENTS = config.DEMO_MODE and not config.IS_PRODUCTION

# Paystack's NGN minimum for card charges is ₦50 (5000 kobo); a ₦1 charge is
# rejected with a 400. The nominal amount is refunded after the card is saved.
CARD_SAVE_AMOUNT_MINOR = 5000


class IdempotentReplay(Exception):
    def __init__(self, response):
        self.response = response


class CheckoutIdempotency:
    def __init__(self, key, fingerprint):
        self.key = key
        self.fingerprint = fingerprint

    def complete(self, response):
        db.run(
            "UPDATE checkout_idempotency SET status = 'completed', response_json = ?, completed_at = ? "
            "WHERE user_id = ? AND key = ?",
            (json.dumps(response), utc_now(), self._user_id, self.key),
        )

    def fail(self):
        db.run(
            "DELETE FROM checkout_idempotency WHERE user_id = ? AND key = ? AND status = 'in_progress'",
            (self._user_id, self.key),
        )

    def bind_user(self, user_id):
        self._user_id = user_id
        return self


def _checkout_fingerprint(endpoint, user_id, body):
    payload = json.dumps(
        {"endpoint": endpoint, "userId": user_id, "body": body},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


CHECKOUT_IDEMPOTENCY_STALE_SECONDS = 120


def begin_checkout_idempotency(key, user_id, endpoint, body):
    key = str(key or "").strip()
    if not key:
        return None
    if len(key) > 200:
        raise HTTPException(status_code=400, detail={"error": "Idempotency key is too long"})

    fingerprint = _checkout_fingerprint(endpoint, user_id, body)
    existing = db.get(
        "SELECT * FROM checkout_idempotency WHERE user_id = ? AND key = ?",
        (user_id, key),
    )
    if not existing:
        claimed = db.run(
            "INSERT OR IGNORE INTO checkout_idempotency "
            "(user_id, key, endpoint, request_hash, status) VALUES (?, ?, ?, ?, 'in_progress')",
            (user_id, key, endpoint, fingerprint),
        )
        if claimed.get("changes"):
            return CheckoutIdempotency(key, fingerprint).bind_user(user_id)
        existing = db.get(
            "SELECT * FROM checkout_idempotency WHERE user_id = ? AND key = ?",
            (user_id, key),
        )

    if existing["request_hash"] != fingerprint:
        raise HTTPException(
            status_code=409,
            detail={"error": "Idempotency key was already used for a different checkout request"},
        )
    if existing["status"] == "completed" and existing["response_json"]:
        raise IdempotentReplay(json.loads(existing["response_json"]))
    if existing["status"] == "in_progress":
        stale = db.run(
            "DELETE FROM checkout_idempotency WHERE user_id = ? AND key = ? AND status = 'in_progress' "
            "AND created_at <= datetime('now', ?)",
            (user_id, key, f"-{CHECKOUT_IDEMPOTENCY_STALE_SECONDS} seconds"),
        )
        if stale.get("changes"):
            claimed = db.run(
                "INSERT OR IGNORE INTO checkout_idempotency "
                "(user_id, key, endpoint, request_hash, status) VALUES (?, ?, ?, ?, 'in_progress')",
                (user_id, key, endpoint, fingerprint),
            )
            if claimed.get("changes"):
                return CheckoutIdempotency(key, fingerprint).bind_user(user_id)
            existing = db.get(
                "SELECT * FROM checkout_idempotency WHERE user_id = ? AND key = ?",
                (user_id, key),
            )
            if existing and existing["status"] == "completed" and existing["response_json"]:
                raise IdempotentReplay(json.loads(existing["response_json"]))
        raise HTTPException(
            status_code=409,
            detail={"error": "Checkout with this idempotency key is already in progress"},
        )
    # Unknown/failed status: allow a clean retry.
    db.run("DELETE FROM checkout_idempotency WHERE user_id = ? AND key = ?", (user_id, key))
    claimed = db.run(
        "INSERT OR IGNORE INTO checkout_idempotency "
        "(user_id, key, endpoint, request_hash, status) VALUES (?, ?, ?, ?, 'in_progress')",
        (user_id, key, endpoint, fingerprint),
    )
    if claimed.get("changes"):
        return CheckoutIdempotency(key, fingerprint).bind_user(user_id)
    raise HTTPException(
        status_code=409,
        detail={"error": "Checkout with this idempotency key is already in progress"},
    )


def _run_idempotent_checkout(key, user_id, endpoint, body, impl):
    try:
        idem = begin_checkout_idempotency(key, user_id, endpoint, body)
    except IdempotentReplay as replay:
        return replay.response
    if idem is None:
        return impl(None)
    try:
        result = impl(idem.key)
    except Exception:
        idem.fail()
        raise
    idem.complete(result)
    return result


def checkout_reference(key, prefix):
    if not key:
        return str(uuid.uuid4())
    digest = hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


# ---- Public helpers (shared with scheduler/admin in the Node service) ---------


def channels_for_method(method):
    if method in ("bank", "paystack_bank"):
        return ["bank_transfer", "card"]
    if method == "bank_transfer":
        return ["bank_transfer"]
    if method == "ussd":
        return ["ussd"]
    if method == "qr":
        return ["qr"]
    if method == "mobile_money":
        return ["mobile_money"]
    return ["card"]


def normalize_payment_method(method):
    raw = str(method or "card").lower()
    if raw in ("bank", "paystack_bank"):
        return "bank"
    if raw in ("bank_transfer", "ussd", "qr", "mobile_money"):
        return raw
    return "card"


def external_payment_provider(method):
    if normalize_payment_method(method) != "mobile_money":
        return None
    preferred = str(
        platform_setting("mobile_money_provider", getattr(config, "PAYMENT_MOBILE_MONEY_PROVIDER", "auto")) or "auto"
    ).lower()
    if preferred == "flutterwave" and payment_providers.flutterwave.configured():
        return payment_providers.flutterwave
    if preferred == "fincra" and payment_providers.fincra.configured():
        return payment_providers.fincra
    if preferred != "auto":
        return None
    return payment_providers.provider_for(method)


def initialize_external_checkout(provider, *, amount_cents, currency, email, reference, meta):
    try:
        return provider.initialize(
            amount=round(amount_cents / 100, 2),
            currency=currency,
            email=email,
            reference=reference,
            redirect_url=_paystack_callback_url(),
            payment_options=["mobile_money"] if provider.name == "fincra" else "mobilemoney",
            meta=meta,
            customer={"email": email},
        )
    except payment_providers.ProviderError as err:
        raise HTTPException(status_code=err.status or 502, detail={"error": str(err)})


GIFT_CARD_CATEGORIES = {c.lower() for c in (getattr(config, "GIFT_CARD_CATEGORIES", None) or ["gift_card", "gift_cards", "gift card", "gift cards", "giftcard", "digital_gift_card"])}


def is_gift_card_item(item):
    cat = str((item or {}).get("category") or "").strip().lower()
    return cat in GIFT_CARD_CATEGORIES


def platform_setting(key, default):
    try:
        row = db.get("SELECT value FROM platform_settings WHERE key = ?", (key,))
        return row["value"] if row else str(default)
    except Exception:
        return str(default)


def platform_setting_float(key, default):
    try:
        return float(platform_setting(key, default))
    except Exception:
        return float(default)


def platform_setting_int(key, default):
    try:
        return int(float(platform_setting(key, default)))
    except Exception:
        return int(default)


def platform_setting_bool(key, default):
    raw = platform_setting(key, "1" if default else "0").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return bool(default)


def platform_fee_percent():
    try:
        v = platform_setting_float("platform_fee_percent", 10)
        if v >= 0:
            return v
    except Exception:
        pass
    return 10


def get_fee_rate_for_seller(seller_id, item=None):
    admin_percent = platform_fee_percent()
    platform_rate = admin_percent / 100 if admin_percent >= 0 else 0.10
    effective_plan = "free"
    try:
        sub = db.get(
            "SELECT plan, status, trial_end, current_period_end FROM subscriptions WHERE user_id = ? LIMIT 1",
            (seller_id,),
        )
        effective_plan = get_effective_plan(sub)
        if effective_plan != "free":
            platform_rate = min(platform_rate, get_plan(effective_plan)["fee"])
    except Exception:
        pass
    if is_gift_card_item(item):
        default = 0.015 if effective_plan != "free" else 0.02
        key = "gift_card_fee_percent_premium" if effective_plan != "free" else "gift_card_fee_percent_basic"
        gift_rate = platform_setting_float(key, default * 100) / 100
        return min(platform_rate, max(0.0, gift_rate))
    return platform_rate


def usd_settlement_enabled():
    env_enabled = bool(getattr(config, "PAYSTACK_USD_SETTLEMENT_ENABLED", False))
    env_forced = str(getattr(config, "PAYSTACK_SETTLEMENT_CURRENCY", "") or "").upper().strip() == "USD"
    admin_enabled = platform_setting_bool("usd_settlement_enabled", env_enabled or env_forced)
    return env_enabled or env_forced or admin_enabled


def _settlement_currency(item_currency, wants_credit, uses_promo):
    forced = str(getattr(config, "PAYSTACK_SETTLEMENT_CURRENCY", "") or "").upper().strip()
    if forced and is_paystack_currency(forced):
        return forced
    if not wants_credit and not uses_promo and usd_settlement_enabled() and is_paystack_currency(item_currency):
        return item_currency
    return DEFAULT_CURRENCY


def _is_local_ngn_card(method, currency):
    m = normalize_payment_method(method)
    return currency == "NGN" and m in ("card", "saved_card", "bank", "bank_transfer", "ussd", "qr")


def _is_international_card(method, currency, item_currency=None):
    m = normalize_payment_method(method)
    if m not in ("card", "saved_card"):
        return False
    # Cross-border card: buyer settles in non-local currency or card flow outside NGN/local rail.
    if currency != "NGN":
        return True
    return bool(item_currency and item_currency != "NGN")


def compute_processing_fees(*, merchandise_cents, shipping_cents, tax_cents, charge_cents, method, currency, item_currency=None, international_card=False):
    """Return buyer-visible fees. Local NGN rails are absorbed (promise kept).

    International card surcharge is passed to buyer. Processing-fee pass-through is
    applied only when not explicitly local-absorbed (international/cross-border) so
    local NGN card/bank remains fee-free to buyer.
    """
    total_before_fees = merchandise_cents + shipping_cents + tax_cents
    if charge_cents <= 0:
        return {
            "processingFeeCents": 0,
            "surchargeCents": 0,
            "fxSpreadCents": 0,
            "feeAbsorbedByPlatform": True,
            "feeNote": "Covered by store credit/gift card.",
        }

    international_card = bool(international_card) or _is_international_card(method, currency, item_currency)
    local_absorbed = _is_local_ngn_card(method, currency) and not international_card
    m = normalize_payment_method(method)
    processing_fee_cents = 0
    surcharge_cents = 0
    fx_spread_cents = 0

    if local_absorbed:
        # Absorb Paystack local fee; cap awareness is handled in reporting/reconciliation.
        processing_fee_cents = 0
    elif international_card:
        # International card: pass uncapped cross-border cost through (no double-count).
        pct = platform_setting_float("international_card_fee_percent", platform_setting_float("international_card_surcharge_percent", getattr(config, "PAYSTACK_INTERNATIONAL_CARD_SURCHARGE_PERCENT", 3.9)))
        processing_fee_cents = int(round(charge_cents * (pct / 100)))
        surcharge_cents = 0
    else:
        # Pass through provider cost on non-local/non-card-international flows.
        if m == "bank_transfer":
            pct = float(getattr(config, "PAYSTACK_TRANSFER_FEE_PERCENT", 1.5))
            cap = int(round(float(getattr(config, "PAYSTACK_TRANSFER_FEE_CAP_NGN", 100)) * 100))
            processing_fee_cents = int(round(charge_cents * (pct / 100)))
            if currency == "NGN":
                processing_fee_cents = min(processing_fee_cents, cap)
        else:
            pct = float(getattr(config, "PAYSTACK_LOCAL_CARD_FEE_PERCENT", 1.5))
            processing_fee_cents = int(round(charge_cents * (pct / 100)))
            if currency == "NGN":
                cap = int(round(float(getattr(config, "PAYSTACK_LOCAL_CARD_FEE_CAP_NGN", 2000)) * 100))
                processing_fee_cents = min(processing_fee_cents, cap)

    return {
        "processingFeeCents": max(0, processing_fee_cents),
        "surchargeCents": max(0, surcharge_cents),
        "fxSpreadCents": max(0, fx_spread_cents),
        "feeAbsorbedByPlatform": local_absorbed,
        "feeNote": "Local fees absorbed by TradeHub." if local_absorbed else "Cross-border/payment processing fees apply.",
    }


def compute_fx_spread_cents(*, amount_cents, item_currency, settlement_currency, enabled):
    if not enabled or not item_currency or not settlement_currency:
        return 0
    if normalize_currency(item_currency) == normalize_currency(settlement_currency):
        return 0
    pct = platform_setting_float("fx_spread_percent", getattr(config, "FX_SPREAD_PERCENT", 2.0))
    return max(0, int(round(amount_cents * (pct / 100))))


def risk_hold_for_items(items, *, method, currency, is_international, buyer_id=None):
    has_gift = any(is_gift_card_item(i) for i in (items or []))
    card = normalize_payment_method(method) in ("card", "saved_card")
    if has_gift and is_international and card:
        hours = max(24, int(getattr(config, "INTERNATIONAL_DIGITAL_HOLD_HOURS", 48)))
        return hours, "international_gift_card_hold"
    if buyer_id and is_international and card:
        completed = db.get(
            "SELECT COUNT(*) AS c FROM transactions WHERE buyer_id = ? AND status = 'completed'",
            (buyer_id,),
        )
        if not completed or not completed["c"]:
            hours = max(
                1,
                platform_setting_int(
                    "first_time_international_hold_hours",
                    getattr(config, "FIRST_TIME_INTERNATIONAL_HOLD_HOURS", 48),
                ),
            )
            return hours, "first_time_international_hold"
    return 0, ""


def amount_in_usd_cents(amount_cents, currency):
    code = normalize_currency(currency)
    rate = USD_RATES.get(code)
    if not rate:
        return int(amount_cents or 0)
    return int(round((amount_cents or 0) / rate))


def three_ds_required(*, method, currency, item_currency, amount_cents):
    if not platform_setting_bool("three_ds_enabled", getattr(config, "PAYSTACK_3DS_ENABLED", True)):
        return False
    if normalize_payment_method(method) not in ("card", "saved_card"):
        return False
    minimum_usd = platform_setting_int("three_ds_min_cents_usd", getattr(config, "PAYSTACK_3DS_MIN_CENTS_USD", 10000))
    amount_usd_cents = amount_in_usd_cents(amount_cents, currency)
    return amount_usd_cents >= minimum_usd or _is_international_card(method, currency, item_currency)


def kyc_gate_enabled():
    return platform_setting_bool("kyc_gate_enabled", getattr(config, "KYC_GATE_ENABLED", True))


def kyc_gate_required(items, *, method, currency, amount_cents, item_currency=None):
    if not kyc_gate_enabled():
        return False
    min_usd_cents = platform_setting_int(
        "kyc_gate_min_cents_usd",
        getattr(config, "KYC_GATE_MIN_CENTS_USD", 100000),
    )
    amount_usd_cents = amount_in_usd_cents(amount_cents, currency)
    sensitive = any(is_gift_card_item(i) for i in (items or []))
    cross_border = _is_international_card(method, currency, item_currency) or (
        item_currency and normalize_currency(item_currency) != normalize_currency(currency)
    )
    return bool(amount_usd_cents >= min_usd_cents or (sensitive and cross_border))


def check_kyc_gate(user_id, items, *, method, currency, amount_cents, item_currency=None):
    if not kyc_gate_required(items, method=method, currency=currency, amount_cents=amount_cents, item_currency=item_currency):
        return False
    user = db.get("SELECT identity_verified FROM users WHERE id = ?", (user_id,))
    if not user or not user.get("identity_verified"):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "Identity verification is required for this checkout",
                "kycRequired": True,
            },
        )
    return True


def fee_breakdown(checkout):
    return {
        "subtotalCents": checkout.get("subtotal_cents", checkout.get("merchandise_cents", 0)),
        "merchandiseCents": checkout.get("merchandise_cents", 0),
        "shippingCents": checkout.get("shipping_cents", 0),
        "taxCents": checkout.get("tax_cents", 0),
        "discountCents": round((checkout.get("promo_discount") or 0) * 100),
        "creditCents": checkout.get("credit_cents", 0),
        "fxSpreadCents": checkout.get("fx_spread_cents", 0),
        "processingFeeCents": checkout.get("processing_fee_cents", 0),
        "surchargeCents": checkout.get("surcharge_cents", 0),
        "totalCents": checkout.get("amount_cents", checkout.get("total_cents", 0)),
        "chargeCents": checkout.get("charge_cents", 0),
        "currency": checkout.get("currency", DEFAULT_CURRENCY),
    }


def reserve_item(item_id, variant_option_id=None, quantity=1):
    """Atomically reserve ``quantity`` units of a listing.

    Returns False when the requested units are no longer available. Variant
    listings decrement the variant's stock; non-variant listings decrement the
    item's ``quantity`` column. A listing only flips to 'sold' once its
    remaining stock reaches zero, so a single purchase no longer oversells a
    multi-quantity listing.
    """
    if not item_id:
        return False
    qty = max(1, int(quantity or 1))
    if variant_option_id:
        claimed = db.run(
            "UPDATE item_variant_options SET stock = stock - ? "
            "WHERE id = ? AND item_id = ? AND stock >= ?",
            (qty, variant_option_id, item_id, qty),
        )
        if not claimed.get("changes"):
            return False
        db.run(
            "UPDATE items SET status = 'sold' WHERE id = ? AND NOT EXISTS ("
            "SELECT 1 FROM item_variant_options WHERE item_id = ? AND stock > 0)",
            (item_id, item_id),
        )
        return True
    claimed = db.run(
        "UPDATE items SET quantity = quantity - ? "
        "WHERE id = ? AND status = 'active' AND quantity >= ?",
        (qty, item_id, qty),
    )
    if not claimed.get("changes"):
        return False
    db.run("UPDATE items SET status = 'sold' WHERE id = ? AND quantity <= 0", (item_id,))
    return True


def restore_item_stock(item_id, variant_option_id=None, quantity=1):
    """Return previously reserved units to the listing (refunds/cancellations)."""
    if not item_id:
        return
    qty = max(1, int(quantity or 1))
    if variant_option_id:
        db.run(
            "UPDATE item_variant_options SET stock = stock + ? WHERE id = ? AND item_id = ?",
            (qty, variant_option_id, item_id),
        )
    else:
        db.run("UPDATE items SET quantity = quantity + ? WHERE id = ?", (qty, item_id))


def restore_variant_stock(item_id, variant_option_id=None, quantity=1):
    restore_item_stock(item_id, variant_option_id, quantity)


def get_variant_option(item_id, option_id):
    if not option_id:
        return None
    option = db.get(
        "SELECT * FROM item_variant_options WHERE id = ? AND item_id = ?",
        (option_id, item_id),
    )
    if not option:
        raise HTTPException(status_code=400, detail={"error": "Selected variant is not available"})
    return option


def variant_label(option):
    if not option:
        return ""
    return f"{option['variant_name']}: {option['value']}"


def unit_price_cents(item, option=None):
    if option and option.get("price_cents") is not None:
        return int(option["price_cents"])
    return round((item.get("sale_price") or item["price"]) * 100)


def check_variant_stock(option, quantity):
    if option and option.get("stock") is not None and int(option["stock"]) < quantity:
        raise HTTPException(
            status_code=400,
            detail={"error": f"Only {int(option['stock'])} left for {variant_label(option)}"},
        )


def get_wallet(user_id):
    w = db.get("SELECT * FROM wallets WHERE user_id = ?", (user_id,))
    if not w:
        db.run("INSERT INTO wallets (user_id) VALUES (?)", (user_id,))
        w = db.get("SELECT * FROM wallets WHERE user_id = ?", (user_id,))
    return w


def insert_transaction(*, txn_id, item, amount, currency, buyer_id, seller_id, method, status,
                       paystack_ref, payment_method_id, promo_code, discount_amount, original_amount,
                       credit_cents=0, provider_ref, bank=None, variant_option_id="",
                       variant_label_value="", quantity=1, processing_fee_cents=0, surcharge_cents=0,
                        fx_spread_cents=0, fee_rate=0.0, release_available_at=None, risk_hold_reason="",
                        payment_country="", is_international=0, settlement_currency="",
                        payment_provider="paystack", requires_three_ds=0, three_ds_status="",
                        kyc_gate_required=0, kyc_gate_passed=0, fraud_flags_json="[]"):
    image = db.get(
        "SELECT url FROM item_images WHERE item_id = ? ORDER BY sort_order LIMIT 1", (item["id"],)
    )
    image = image["url"] if image else ""
    bank = bank or {}
    if status == "pending" and not reserve_item(item["id"], variant_option_id, quantity):
        raise HTTPException(
            status_code=409,
            detail={"error": "This item is no longer available"},
        )
    db.run(
        """
        INSERT INTO transactions (id, item_id, item_title, item_image, amount, currency, buyer_id,
            seller_id, payment_method_id, paystack_reference, method, provider_ref, status,
            promo_code, discount_amount, original_amount, credit_cents,
            bank_account_number, bank_account_name, bank_name, bank_expires_at,
            variant_option_id, variant_label, quantity,
            processing_fee_cents, surcharge_cents, fx_spread_cents, fee_rate,
            release_available_at, risk_hold_reason, payment_country, is_international, settlement_currency,
            payment_provider, requires_three_ds, three_ds_status, kyc_gate_required, kyc_gate_passed, fraud_flags_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            txn_id, item["id"], item["title"], image, amount, currency, buyer_id, seller_id,
            payment_method_id or None, paystack_ref or None,
            method, provider_ref or paystack_ref or "", status,
            promo_code or "", discount_amount or 0, original_amount or amount,
            credit_cents or 0,
            bank.get("accountNumber") or None, bank.get("accountName") or None,
            bank.get("bankName") or None, bank.get("expiresAt") or None,
            variant_option_id or "", variant_label_value or "", max(1, int(quantity or 1)),
            int(processing_fee_cents or 0), int(surcharge_cents or 0), int(fx_spread_cents or 0), float(fee_rate or 0),
            release_available_at, risk_hold_reason or "", payment_country or "", 1 if is_international else 0, settlement_currency or currency,
            payment_provider or "paystack", 1 if requires_three_ds else 0, three_ds_status or "",
            1 if kyc_gate_required else 0, 1 if kyc_gate_passed else 0, fraud_flags_json or "[]",
        ),
    )
    log_payment_event(
        txn_id, buyer_id, "transaction_created",
        f"Transaction created with {method} ({status})", "info",
        {"itemId": item["id"], "amount": amount, "currency": currency, "status": status},
    )


def attach_bank_details(txn_id, charge):
    charge = charge or {}
    bank = (charge.get("bank") or {}).get("name") or charge.get("bank_name")
    db.run(
        """
        UPDATE transactions
        SET bank_account_number = ?, bank_account_name = ?, bank_name = ?, bank_expires_at = ?, transaction_reference = ?
        WHERE id = ?
        """,
        (
            charge.get("account_number") or None,
            charge.get("account_name") or None,
            bank or None,
            charge.get("account_expires_at") or None,
            charge.get("transaction_reference") or None,
            txn_id,
        ),
    )


def public_bank_transfer(txn):
    if not txn or not txn.get("bank_account_number"):
        return None
    return {
        "accountNumber": txn["bank_account_number"],
        "accountName": txn.get("bank_account_name"),
        "bankName": txn.get("bank_name"),
        "expiresAt": txn.get("bank_expires_at"),
        "amount": txn.get("amount"),
        "currency": txn.get("currency"),
        "transactionReference": txn.get("transaction_reference"),
        "reference": txn.get("paystack_reference"),
    }


def get_gift_card(code):
    card = db.get(
        "SELECT * FROM gift_cards WHERE UPPER(code) = ?", (str(code or "").strip().upper(),)
    )
    if not card:
        raise HTTPException(status_code=400, detail={"error": "Invalid gift card code"})
    if card["status"] == "redeemed":
        raise HTTPException(status_code=400, detail={"error": "Gift card already redeemed"})
    if card["status"] == "voided":
        raise HTTPException(status_code=400, detail={"error": "Gift card has been voided"})
    if card["balance_cents"] <= 0:
        raise HTTPException(status_code=400, detail={"error": "Gift card has no balance"})
    if card.get("expires_at") and parse_iso(card["expires_at"]) and parse_iso(card["expires_at"]) < utc_now():
        raise HTTPException(status_code=400, detail={"error": "Gift card has expired"})
    return card


def calculate_credit(user_id, gift_card_code, amount_cents):
    wallet = get_wallet(user_id)
    available_cents = wallet["credit_cents"]
    gift_card = None
    if gift_card_code:
        gift_card = get_gift_card(gift_card_code)
        available_cents += gift_card["balance_cents"]
    credit_cents = min(available_cents, amount_cents)
    return {"credit_cents": credit_cents, "gift_card": gift_card}


def apply_credit(user_id, gift_card, credit_cents):
    if not credit_cents or credit_cents <= 0:
        return
    with db.transaction():
        remaining = credit_cents
        if gift_card:
            card_use = min(int(gift_card["balance_cents"]), remaining)
            if card_use > 0:
                claimed = db.run(
                    "UPDATE gift_cards SET balance_cents = balance_cents - ?, updated_at = datetime('now') "
                    "WHERE id = ? AND status = 'active' AND balance_cents >= ?",
                    (card_use, gift_card["id"], card_use),
                )
                if not claimed.get("changes"):
                    raise HTTPException(
                        status_code=402,
                        detail={"error": "Gift card balance is no longer available"},
                    )
                remaining -= card_use
                after = db.get(
                    "SELECT balance_cents FROM gift_cards WHERE id = ?", (gift_card["id"],)
                )
                if after and int(after["balance_cents"]) <= 0:
                    db.run(
                        "UPDATE gift_cards SET status = 'redeemed', balance_cents = 0, "
                        "redeemed_by = ?, redeemed_at = datetime('now') WHERE id = ? AND status = 'active'",
                        (user_id, gift_card["id"]),
                    )
        if remaining > 0:
            get_wallet(user_id)
            claimed = db.run(
                "UPDATE wallets SET credit_cents = credit_cents - ?, updated_at = datetime('now') "
                "WHERE user_id = ? AND credit_cents >= ?",
                (remaining, user_id, remaining),
            )
            if not claimed.get("changes"):
                raise HTTPException(
                    status_code=402, detail={"error": "Insufficient store credit"}
                )


def restore_credit(user_id, credit_cents):
    if not credit_cents or credit_cents <= 0:
        return
    get_wallet(user_id)
    db.run(
        "UPDATE wallets SET credit_cents = credit_cents + ?, updated_at = datetime('now') WHERE user_id = ?",
        (credit_cents, user_id),
    )


def save_authorization(user_id, auth):
    try:
        brand = auth.get("brand") or auth.get("card_type") or ""
        card_type = auth.get("card_type") or ""
        existing = db.get(
            "SELECT id FROM payment_methods WHERE user_id = ? AND last4 = ? AND brand = ?",
            (user_id, auth.get("last4"), brand),
        )
        if existing:
            db.run(
                "UPDATE payment_methods SET paystack_authorization_code = ?, card_type = ? WHERE id = ?",
                (auth.get("authorization_code"), card_type, existing["id"]),
            )
            return existing["id"]
        method_id = str(uuid.uuid4())
        db.run(
            """
            INSERT INTO payment_methods (id, user_id, paystack_authorization_code, brand, card_type, last4, exp_month, exp_year, is_default)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                method_id, user_id, auth.get("authorization_code"), brand,
                card_type, auth.get("last4"), auth.get("exp_month"), auth.get("exp_year"),
            ),
        )
        return method_id
    except Exception as err:
        logger.warning("Could not save payment method: %s", err)
        return None


def get_cart(user_id):
    return db.all(
        """
        SELECT c.item_id, c.quantity, c.created_at, c.variant_option_id,
          i.title, i.price, i.sale_price, i.currency, i.category, i.condition, i.status,
          i.seller_id, i.quantity AS stock, i.shipping_fee_cents,
          i.free_shipping_threshold_cents, i.pickup_available, i.processing_days,
          o.variant_name, o.value AS variant_value, o.sku AS variant_sku,
          o.stock AS variant_stock, o.price_cents AS variant_price_cents,
          CASE WHEN o.price_cents IS NOT NULL THEN o.price_cents / 100.0
            ELSE COALESCE(i.sale_price, i.price) END AS unit_price,
          CASE WHEN o.id IS NOT NULL THEN o.price_cents
            ELSE ROUND(COALESCE(i.sale_price, i.price) * 100) END AS unit_price_cents,
          (SELECT url FROM item_images WHERE item_id = i.id ORDER BY sort_order LIMIT 1) AS image,
          u.name AS seller_name, u.avatar AS seller_avatar
        FROM carts c
        JOIN items i ON i.id = c.item_id
        LEFT JOIN item_variant_options o ON o.id = c.variant_option_id AND o.item_id = i.id
        LEFT JOIN users u ON u.id = i.seller_id
        WHERE c.user_id = ?
        ORDER BY c.created_at DESC
        """,
        (user_id,),
    )


def cart_subtotal(items):
    return sum(
        int(it.get("unit_price_cents") or round((it["sale_price"] or it["price"]) * 100))
        * it["quantity"]
        for it in items
    )


def insert_cart_line(line, index, txn_ids, method, status, paystack_ref, payment_method_id,
                     promo_code_used, currency, buyer_id, fee_rate=0.0, risk=None):
    risk = risk or {}
    insert_transaction(
        txn_id=txn_ids[index],
        item=line["item"],
        amount=line["line_net_cents"] / 100,
        currency=currency,
        buyer_id=buyer_id,
        seller_id=line["item"]["seller_id"],
        method=method,
        status=status,
        paystack_ref=paystack_ref,
        payment_method_id=payment_method_id,
        promo_code=promo_code_used,
        discount_amount=line["line_discount_cents"] / 100,
        original_amount=line["line_subtotal_cents"] / 100,
        credit_cents=line["line_credit_cents"],
        provider_ref=None,
        variant_option_id=line.get("variant_option_id") or "",
        variant_label_value=line.get("variant_label") or "",
        quantity=line.get("quantity") or 1,
        fee_rate=fee_rate,
        release_available_at=risk.get("release_available_at"),
        risk_hold_reason=risk.get("risk_hold_reason", risk.get("hold_reason", "")),
        payment_country=risk.get("payment_country", ""),
        is_international=1 if risk.get("is_international") else 0,
        settlement_currency=currency,
        payment_provider=risk.get("payment_provider", "paystack"),
        requires_three_ds=risk.get("requires_three_ds", 0),
        three_ds_status=risk.get("three_ds_status", ""),
        kyc_gate_required=risk.get("kyc_gate_required", 0),
        kyc_gate_passed=risk.get("kyc_gate_passed", 0),
        fraud_flags_json=risk.get("fraud_flags_json") or json.dumps(risk.get("fraud_flags", [])),
    )

def attach_checkout_order(*, buyer_id, lines, txn_ids, method, status,
                          currency, total_cents, payment_reference,
                          shipping_address_id=None, shipping_cents=0, tax_cents=0,
                          fulfillment_method="shipping", shipping_breakdown=None,
                          tax_breakdown=None, tax_label="", tax_rate=0,
                          processing_fee_cents=0, surcharge_cents=0, fx_spread_cents=0):
    order_id = orders_service.create_order(
        buyer_id=buyer_id,
        currency=currency,
        lines=lines,
        status=status,
        payment_reference=payment_reference,
        payment_method=method,
        shipping_cents=shipping_cents,
        tax_cents=tax_cents,
        fulfillment_method=fulfillment_method,
        shipping_breakdown=shipping_breakdown,
        tax_breakdown=tax_breakdown,
        tax_label=tax_label,
        tax_rate=tax_rate,
        shipping_address_id=shipping_address_id,
        processing_fee_cents=processing_fee_cents,
        surcharge_cents=surcharge_cents,
        fx_spread_cents=fx_spread_cents,
    )
    for txn_id in txn_ids:
        db.run("UPDATE transactions SET order_id = ? WHERE id = ?", (order_id, txn_id))
    return order_id


def direct_order_line(checkout):
    return {
        "item": checkout["item"],
        "quantity": checkout.get("quantity") or 1,
        "variant_option_id": checkout.get("variant_option_id") or "",
        "variant_label": checkout.get("variant_label") or "",
        "line_subtotal_cents": round(checkout["base_amount"] * 100),
        "line_discount_cents": round((checkout.get("promo_discount") or 0) * 100),
        "line_net_cents": checkout["merchandise_cents"],
    }


def build_checkout(body, user_id):
    item_id = body.get("itemId")
    offer_id = body.get("offerId")
    gift_card_code = body.get("giftCardCode")
    promo_code = body.get("promoCode")
    use_credit = body.get("useCredit")

    offer = db.get("SELECT * FROM offers WHERE id = ?", (offer_id,)) if offer_id else None
    actual_item_id = offer["item_id"] if offer else item_id
    item = db.get("SELECT * FROM items WHERE id = ?", (actual_item_id,))
    if not item:
        raise HTTPException(status_code=404, detail={"error": "Item not found"})
    if item["seller_id"] == user_id:
        raise HTTPException(status_code=400, detail={"error": "Cannot buy your own item"})
    if offer:
        if offer["buyer_id"] != user_id:
            raise HTTPException(status_code=403, detail={"error": "Not authorized to purchase with this offer"})
        if offer["status"] != "accepted":
            raise HTTPException(status_code=400, detail={"error": "Offer has not been accepted yet"})
        if offer["item_id"] != item["id"]:
            raise HTTPException(status_code=400, detail={"error": "Offer does not match this item"})
    else:
        if item["status"] == "sold":
            raise HTTPException(status_code=400, detail={"error": "Item is already sold"})

    item_currency = (
        offer["currency"] if offer and is_valid_currency(offer.get("currency"))
        else (item["currency"] if is_valid_currency(item.get("currency")) else DEFAULT_CURRENCY)
    )

    raw_method = str(body.get("method") or "card").lower()
    method = normalize_payment_method(raw_method)
    wants_credit = raw_method in ("credit", "gift_card") or bool(gift_card_code) or use_credit is True
    uses_promo = bool(promo_code) and str(promo_code).strip() != ""
    settlement_currency = _settlement_currency(item_currency, wants_credit, uses_promo)

    variant = get_variant_option(item["id"], body.get("variantOptionId"))
    quantity = max(1, int(body.get("quantity") or 1))
    check_variant_stock(variant, quantity)
    if variant is None and item.get("quantity") is not None and item["quantity"] > 0 and quantity > item["quantity"]:
        raise HTTPException(status_code=400, detail={"error": f"Only {item['quantity']} available"})
    fulfillment_method, fulfillment_error = commerce.validate_fulfillment(
        [item], body.get("fulfillmentMethod")
    )
    if fulfillment_error:
        raise HTTPException(status_code=400, detail={"error": fulfillment_error})

    base_amount_item = (
        offer["amount_cents"] / 100
        if offer else unit_price_cents(item, variant) / 100 * quantity
    )
    base_amount = convert(base_amount_item, item_currency, settlement_currency)

    promo_discount = 0.0
    promo_code_used = None
    if promo_code:
        applied = validate_and_apply_promo(promo_code, base_amount)
        promo_discount = applied["discount"]
        promo_code_used = str(promo_code).strip().upper()
    merchandise_cents = round((base_amount - promo_discount) * 100)
    amount = merchandise_cents / 100
    promo_info = {"code": promo_code_used, "discount": promo_discount} if promo_code_used else None

    line = {
        "item": item,
        "quantity": quantity,
        "line_subtotal_cents": round(base_amount * 100),
        "line_discount_cents": round(promo_discount * 100),
        "line_net_cents": merchandise_cents,
    }
    shipping_cents, shipping_breakdown = commerce.calculate_shipping([line], fulfillment_method)
    tax_cents, tax_breakdown, tax_config = commerce.calculate_tax(merchandise_cents)
    pre_fee_total_cents = merchandise_cents + shipping_cents + tax_cents

    credit_cents = 0
    gift_card = None
    if wants_credit:
        calc = calculate_credit(user_id, gift_card_code, pre_fee_total_cents)
        credit_cents = calc["credit_cents"]
        gift_card = calc["gift_card"]

    if raw_method in ("credit", "gift_card") and credit_cents < pre_fee_total_cents:
        raise HTTPException(
            status_code=402,
            detail={"error": "Insufficient store credit", "creditCents": credit_cents, "amountCents": pre_fee_total_cents},
        )

    charge_cents_before_fees = pre_fee_total_cents - credit_cents
    fx_spread_cents = compute_fx_spread_cents(
        amount_cents=merchandise_cents,
        item_currency=item_currency,
        settlement_currency=settlement_currency,
        enabled=charge_cents_before_fees > 0,
    )
    fees = compute_processing_fees(
        merchandise_cents=merchandise_cents, shipping_cents=shipping_cents, tax_cents=tax_cents,
        charge_cents=charge_cents_before_fees + fx_spread_cents, method=method, currency=settlement_currency,
        item_currency=item_currency, international_card=bool(body.get("internationalCard")),
    )
    processing_fee_cents = fees["processingFeeCents"]
    surcharge_cents = fees["surchargeCents"]
    # Recompute surcharge/processing on final charge base including fx spread.
    total_cents = pre_fee_total_cents + fx_spread_cents + processing_fee_cents + surcharge_cents
    charge_cents = total_cents - credit_cents
    if charge_cents < 0:
        charge_cents = 0
    is_international = bool(body.get("internationalCard")) or _is_international_card(method, settlement_currency, item_currency) or (item_currency != settlement_currency)
    hold_hours, hold_reason = risk_hold_for_items(
        [item], method=method, currency=settlement_currency, is_international=is_international, buyer_id=user_id
    )
    kyc_gate_required_flag = kyc_gate_required(
        [item], method=method, currency=settlement_currency, amount_cents=total_cents, item_currency=item_currency
    )
    check_kyc_gate(
        user_id, [item], method=method, currency=settlement_currency,
        amount_cents=total_cents, item_currency=item_currency,
    )
    requires_three_ds = three_ds_required(
        method=method, currency=settlement_currency, item_currency=item_currency, amount_cents=total_cents
    )
    return {
        "item": item, "amount": amount, "amount_cents": total_cents,
        "merchandise_cents": merchandise_cents, "shipping_cents": shipping_cents,
        "tax_cents": tax_cents, "total_cents": total_cents, "currency": settlement_currency,
        "base_amount": base_amount, "item_currency": item_currency, "promo_discount": promo_discount,
        "promo_code_used": promo_code_used, "promo_info": promo_info, "credit_cents": credit_cents,
        "gift_card": gift_card, "charge_cents": charge_cents, "offer_id": offer["id"] if offer else None,
        "variant_option_id": variant["id"] if variant else None,
        "variant_label": variant_label(variant),
        "quantity": quantity,
        "fulfillment_method": fulfillment_method,
        "shipping_breakdown": shipping_breakdown,
        "tax_breakdown": tax_breakdown,
        "tax_label": tax_config["label"],
        "tax_rate": tax_config["percent"],
        "processing_fee_cents": processing_fee_cents,
        "surcharge_cents": surcharge_cents,
        "fx_spread_cents": fx_spread_cents,
        "fee_absorbed_by_platform": fees["feeAbsorbedByPlatform"],
        "fee_note": fees["feeNote"],
        "is_international": is_international,
        "hold_hours": hold_hours,
        "hold_reason": hold_reason,
        "kyc_gate_required": kyc_gate_required_flag,
        "requires_three_ds": requires_three_ds,
        "fee_breakdown": fee_breakdown({
            "merchandise_cents": merchandise_cents,
            "shipping_cents": shipping_cents,
            "tax_cents": tax_cents,
            "promo_discount": promo_discount,
            "credit_cents": credit_cents,
            "fx_spread_cents": fx_spread_cents,
            "processing_fee_cents": processing_fee_cents,
            "surcharge_cents": surcharge_cents,
            "amount_cents": total_cents,
            "charge_cents": charge_cents,
            "currency": settlement_currency,
        }),
    }


def _check(txn, user):
    if not txn:
        raise HTTPException(status_code=404, detail={"error": "Transaction not found"})
    if txn["buyer_id"] != user["id"] and not user.get("isAdmin"):
        raise HTTPException(status_code=403, detail={"error": "Not authorized"})
    return txn


def ensure_charge_succeeded(charge):
    # Paystack answers charge_authorization with a top-level `status: true` even
    # when the underlying charge needs extra verification or has failed, so the
    # real outcome lives in the unwrapped payload's `status` field.
    status = (charge or {}).get("status")
    if status == "success":
        return charge
    if status in ("send_otp", "pay_offline", "open_url"):
        message = (charge or {}).get("message") or "This card needs additional verification before the payment can complete"
        raise HTTPException(status_code=402, detail={"error": message, "requiresAction": status})
    raise HTTPException(status_code=502, detail={"error": f"Card charge was not successful ({status or 'unknown'})"})


# ---- Saved payment methods ----------------------------------------------------


@router.get("/methods")
def list_payment_methods(user: dict = Depends(require_user)):
    methods = db.all(
        "SELECT id, brand, card_type, last4, exp_month, exp_year, is_default, created_at "
        "FROM payment_methods WHERE user_id = ? ORDER BY is_default DESC",
        (user["id"],),
    )
    return {"methods": methods}


@router.post("/methods", status_code=201)
def add_payment_method(user: dict = Depends(require_user), body: dict = Body(...)):
    brand = body.get("brand")
    last4 = body.get("last4")
    authorization_code = body.get("authorizationCode")
    card_type = body.get("card_type") or ""
    is_default = body.get("isDefault")
    if (not brand or not last4) and not authorization_code:
        raise HTTPException(status_code=400, detail={"error": "Card details required"})
    if is_default:
        db.run("UPDATE payment_methods SET is_default = 0 WHERE user_id = ?", (user["id"],))
    method_id = str(uuid.uuid4())
    db.run(
        """
        INSERT INTO payment_methods (id, user_id, paystack_authorization_code, brand, card_type, last4, exp_month, exp_year, is_default)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            method_id, user["id"], authorization_code or None, brand, card_type, last4,
            body.get("exp_month") or None, body.get("exp_year") or None, 1 if is_default else 0,
        ),
    )
    method = db.get("SELECT * FROM payment_methods WHERE id = ?", (method_id,))
    return {"method": method}


@router.post("/methods/tokenize")
def tokenize_card(user: dict = Depends(require_user)):
    try:
        if not is_paystack_configured():
            raise HTTPException(status_code=503, detail={"error": "Saving a card requires Paystack to be configured"})
        usr = db.get("SELECT email FROM users WHERE id = ?", (user["id"],))
        if not usr or not usr["email"]:
            raise HTTPException(status_code=400, detail={"error": "Add an email to your account before saving a card"})
        reference = f"save_{uuid.uuid4()}"
        initialized = paystack.initialize_transaction(
            amount_minor=CARD_SAVE_AMOUNT_MINOR,
            currency=DEFAULT_CURRENCY,
            email=usr["email"],
            reference=reference,
            channels=["card"],
            metadata={"type": "card_save", "purpose": "saved_payment_method", "user_id": user["id"]},
        )
        return {
            "reference": reference,
            "accessCode": initialized.get("access_code"),
            "publicKey": PAYSTACK_PUBLIC_KEY,
            "currency": DEFAULT_CURRENCY,
            "amountMinor": CARD_SAVE_AMOUNT_MINOR,
            "email": usr["email"],
        }
    except PaystackError as err:
        logger.error("Tokenize card error: %s %s", err, err.paystack or "")
        paystack_msg = (err.paystack or {}).get("message") if isinstance(err.paystack, dict) else None
        if err.status == 503:
            raise HTTPException(status_code=503, detail={"error": str(err)})
        if paystack_msg:
            raise HTTPException(status_code=err.status or 500, detail={"error": paystack_msg})
        if err.status == 400:
            raise HTTPException(status_code=400, detail={"error": "Paystack rejected the card-save request. Check server logs."})
        raise HTTPException(status_code=err.status or 500, detail={"error": str(err) or "Could not start card verification"})


@router.post("/methods/tokenize/{reference}")
def confirm_tokenized_card(reference: str, user: dict = Depends(require_user), body: dict = Body(...)):
    try:
        if not is_paystack_configured():
            raise HTTPException(status_code=503, detail={"error": "Paystack is not configured"})
        if not reference.startswith("save_"):
            raise HTTPException(status_code=400, detail={"error": "Invalid card verification reference"})
        verified = paystack.verify_transaction(reference)
        metadata = verified.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        if metadata.get("type") != "card_save" or str(metadata.get("user_id")) != str(user["id"]):
            raise HTTPException(status_code=403, detail={"error": "This card verification does not belong to your account"})
        if verified.get("status") != "success" or not (verified.get("authorization") or {}).get("authorization_code"):
            raise HTTPException(
                status_code=400,
                detail={"error": f"Card verification not successful ({verified.get('status') or 'unknown'})"},
            )
        if int(verified.get("amount") or 0) != CARD_SAVE_AMOUNT_MINOR:
            raise HTTPException(status_code=400, detail={"error": "Unexpected card verification amount"})
        method_id = save_authorization(user["id"], verified.get("authorization") or {})
        if not method_id:
            raise HTTPException(status_code=500, detail={"error": "Could not save card"})
        if body.get("isDefault"):
            db.run("UPDATE payment_methods SET is_default = 0 WHERE user_id = ?", (user["id"],))
            db.run("UPDATE payment_methods SET is_default = 1 WHERE id = ?", (method_id,))
        try:
            paystack.refund_transaction(reference)
            logger.info("Refunded card-save charge %s", reference)
        except Exception as refund_err:
            logger.warning("Card-save refund for %s failed: %s", reference, refund_err)
        method = db.get(
            "SELECT id, brand, card_type, last4, exp_month, exp_year, is_default, created_at "
            "FROM payment_methods WHERE id = ?",
            (method_id,),
        )
        return {"method": method}
    except PaystackError as err:
        raise HTTPException(status_code=err.status or 500, detail={"error": str(err)})


@router.put("/methods/{method_id}/default")
def set_default_method(method_id: str, user: dict = Depends(require_user)):
    db.run("UPDATE payment_methods SET is_default = 0 WHERE user_id = ?", (user["id"],))
    db.run("UPDATE payment_methods SET is_default = 1 WHERE id = ? AND user_id = ?", (method_id, user["id"]))
    return {"success": True}


@router.delete("/methods/{method_id}")
def remove_payment_method(method_id: str, user: dict = Depends(require_user)):
    db.run("DELETE FROM payment_methods WHERE id = ? AND user_id = ?", (method_id, user["id"]))
    return {"success": True}


# ---- Micro-transactions ---------------------------------------------------------


def usd_cents_to_currency_cents(usd_cents, currency):
    return max(1, round(convert((usd_cents or 0) / 100, "USD", currency or DEFAULT_CURRENCY) * 100))


def spend_wallet_cents(user_id, amount_cents):
    wallet = get_wallet(user_id)
    amount = max(0, int(amount_cents or 0))
    use_credit = min(amount, int(wallet["credit_cents"] or 0))
    use_available = amount - use_credit
    if use_available > int(wallet["available_cents"] or 0):
        raise HTTPException(
            status_code=402,
            detail={"error": "Insufficient wallet balance", "requiredCents": amount, "balanceCents": int(wallet["credit_cents"] or 0) + int(wallet["available_cents"] or 0)},
        )
    db.run(
        "UPDATE wallets SET credit_cents = credit_cents - ?, available_cents = available_cents - ?, updated_at = datetime('now') WHERE user_id = ?",
        (use_credit, use_available, user_id),
    )


def log_micro_transaction(user_id, kind, amount_cents, currency, item_id=None, reference=None, metadata=None):
    db.run(
        "INSERT INTO micro_transactions (id, user_id, type, item_id, amount_cents, currency, status, reference, metadata_json) "
        "VALUES (?, ?, ?, ?, ?, ?, 'completed', ?, ?)",
        (
            str(uuid.uuid4()), user_id, kind, item_id, int(amount_cents or 0),
            currency or DEFAULT_CURRENCY, reference or str(uuid.uuid4()),
            json.dumps(metadata or {}),
        ),
    )


@router.get("/micro/options")
def micro_options(user: dict = Depends(require_user)):
    currency = DEFAULT_CURRENCY
    boost_usd_cents = platform_setting_int(
        "micro_boost_price_cents_usd",
        getattr(config, "BOOST_PRICE_CENTS_USD", 200),
    )
    badge_usd_cents = platform_setting_int(
        "trusted_badge_price_cents_usd",
        getattr(config, "KYC_BADGE_FEE_CENTS_USD", 500),
    )
    return {
        "currency": currency,
        "boostPriceUsdCents": boost_usd_cents,
        "boostPriceCents": usd_cents_to_currency_cents(boost_usd_cents, currency),
        "boostHours": platform_setting_int("micro_boost_hours", getattr(config, "BOOST_DURATION_HOURS", 24)),
        "trustedBadgePriceUsdCents": badge_usd_cents,
        "trustedBadgePriceCents": usd_cents_to_currency_cents(badge_usd_cents, currency),
    }


@router.post("/micro/boost")
def purchase_boost(user: dict = Depends(require_user), body: dict = Body(...)):
    item_id = body.get("itemId")
    item = db.get("SELECT * FROM items WHERE id = ?", (item_id,)) if item_id else None
    if not item:
        raise HTTPException(status_code=404, detail={"error": "Item not found"})
    if item["seller_id"] != user["id"]:
        raise HTTPException(status_code=403, detail={"error": "Only the seller can boost this item"})
    options = micro_options(user)
    amount_cents = options["boostPriceCents"]
    hours = options["boostHours"]
    spend_wallet_cents(user["id"], amount_cents)
    from datetime import timedelta
    existing = db.get("SELECT boost_expires_at FROM items WHERE id = ?", (item_id,))
    current = parse_iso(existing.get("boost_expires_at")) if existing and existing.get("boost_expires_at") else None
    start = current if current and current > utc_now() else utc_now()
    expires_at = (start + timedelta(hours=hours)).isoformat()
    db.run("UPDATE items SET boosted = 1, boost_expires_at = ?, updated_at = datetime('now') WHERE id = ?", (expires_at, item_id))
    reference = f"boost_{uuid.uuid4()}"
    log_micro_transaction(
        user["id"], "boost", amount_cents, options["currency"], item_id=item_id,
        reference=reference, metadata={"hours": hours, "expiresAt": expires_at},
    )
    notify(user["id"], "boost", "Listing Boosted", f'Your listing "{item["title"]}" is boosted.')
    return {"success": True, "boosted": True, "boostExpiresAt": expires_at, "chargeCents": amount_cents, "reference": reference}


@router.post("/micro/trusted-badge")
def purchase_trusted_badge(user: dict = Depends(require_user)):
    user_row = db.get("SELECT identity_verified, trusted_badge FROM users WHERE id = ?", (user["id"],))
    if not user_row or not user_row.get("identity_verified"):
        raise HTTPException(status_code=403, detail={"error": "Identity verification is required before purchasing the trusted badge"})
    if user_row.get("trusted_badge"):
        return {"success": True, "alreadyOwned": True, "trustedBadge": True}
    options = micro_options(user)
    amount_cents = options["trustedBadgePriceCents"]
    spend_wallet_cents(user["id"], amount_cents)
    db.run("UPDATE users SET trusted_badge = 1, updated_at = datetime('now') WHERE id = ?", (user["id"],))
    reference = f"trusted_{uuid.uuid4()}"
    log_micro_transaction(
        user["id"], "trusted_badge", amount_cents, options["currency"],
        reference=reference, metadata={"trustedBadge": True},
    )
    notify(user["id"], "verification", "Trusted Badge Activated", "Your trusted badge is now visible on your profile.")
    return {"success": True, "trustedBadge": True, "chargeCents": amount_cents, "reference": reference}


# ---- Wallet / options ----------------------------------------------------------


@router.get("/wallet")
def wallet(user: dict = Depends(require_user)):
    return {"wallet": get_wallet(user["id"])}


@router.get("/options")
def payment_options(user: dict = Depends(require_user)):
    wallet = get_wallet(user["id"])
    configured = is_paystack_configured()
    bank_enabled = configured and config.PAYSTACK_BANK_TRANSFER_ENABLED
    settlement_currencies = ["NGN"] + (["USD"] if usd_settlement_enabled() else [])
    free_plan = get_plan("free")
    premium_plan = get_plan("premium")
    return {
        "feePercent": platform_fee_percent(),
        "publicKey": PAYSTACK_PUBLIC_KEY,
        "live": configured,
        "currency": DEFAULT_CURRENCY,
        "settlementCurrencies": settlement_currencies,
        "feePolicy": {
            "localNgnAbsorbed": True,
            "internationalCardSurchargePercent": platform_setting_float(
                "international_card_surcharge_percent",
                getattr(config, "PAYSTACK_INTERNATIONAL_CARD_SURCHARGE_PERCENT", 3.9),
            ),
            "fxSpreadPercent": platform_setting_float("fx_spread_percent", getattr(config, "FX_SPREAD_PERCENT", 2.0)),
            "giftCardCommission": {
                "basic": round(free_plan["fee"] * 100, 2),
                "premium": round(premium_plan.get("giftCardFee", premium_plan["fee"]) * 100, 2),
            },
            "threeDsEnabled": platform_setting_bool("three_ds_enabled", getattr(config, "PAYSTACK_3DS_ENABLED", True)),
            "kycGateEnabled": kyc_gate_enabled(),
            "note": "Local NGN card/bank fees absorbed by TradeHub. International card surcharge and cross-border FX spread are passed to buyer at checkout.",
        },
        "methods": [
            {
                "id": "card",
                "name": "Paystack Card" if configured else "Card",
                "enabled": True,
                "channels": ["card"],
                "description": "Pay instantly with any debit or credit card (Visa, Mastercard, Verve) inside TradeHub.",
                "live": configured,
            },
            {
                "id": "bank_transfer",
                "name": "Dedicated Bank Transfer",
                "enabled": bank_enabled,
                "channels": ["bank_transfer"],
                "inApp": True,
                "description": "Get a dedicated account number for this order and pay by transfer from any bank app.",
                "live": configured,
            },
            {
                "id": "paystack_bank",
                "name": "Paystack Bank Transfer",
                "enabled": bank_enabled,
                "channels": ["bank_transfer", "card"],
                "description": "Pay via a dedicated Paystack bank account generated for this order. Funds are auto-confirmed.",
                "live": configured,
            },
            {
                "id": "ussd",
                "name": "USSD",
                "enabled": configured,
                "channels": ["ussd"],
                "description": "Dial a USSD code on your phone to complete the payment.",
                "live": configured,
            },
            {
                "id": "mobile_money",
                "name": "Mobile Money",
                "enabled": configured,
                "channels": ["mobile_money"],
                "description": "Pay with MTN, Airtel or other mobile money wallets.",
                "live": configured,
            },
            {
                "id": "qr",
                "name": "QR Code",
                "enabled": configured,
                "channels": ["qr"],
                "description": "Scan a QR code with your banking app to pay.",
                "live": configured,
            },
            {
                "id": "gift_card",
                "name": "Gift Card / Store Credit",
                "enabled": True,
                "channels": [],
                "description": "Use gift card credit or your store credit balance at checkout.",
                "creditCents": wallet["credit_cents"],
            },
        ],
    }


# ---- Checkout (single item) ----------------------------------------------------


@router.post("/create-intent")
def create_intent(
    user: dict = Depends(require_user),
    body: dict = Body(...),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return _run_idempotent_checkout(
        idempotency_key or body.get("idempotencyKey"),
        user["id"],
        "create-intent",
        body,
        lambda checkout_key: _create_intent(user, body, checkout_key),
    )


def _create_intent(user: dict, body: dict, idempotency_key: str | None = None):
    try:
        b = build_checkout(body, user["id"])
        method = normalize_payment_method(body.get("method"))
        txn_id = checkout_reference(idempotency_key, "txn")

        risk = {
            "release_available_at": None,
            "risk_hold_reason": b.get("hold_reason", ""),
            "payment_country": "",
            "is_international": b.get("is_international"),
            "payment_provider": "paystack",
            "requires_three_ds": 1 if b.get("requires_three_ds") else 0,
            "three_ds_status": "required" if b.get("requires_three_ds") else "",
            "kyc_gate_required": 1 if b.get("kyc_gate_required") else 0,
            "kyc_gate_passed": 1 if b.get("kyc_gate_required") else 0,
            "fraud_flags_json": json.dumps([b["hold_reason"]] if b.get("hold_reason") else []),
        }
        if b.get("hold_hours"):
            from datetime import timedelta
            risk["release_available_at"] = (utc_now() + timedelta(hours=int(b["hold_hours"]))).isoformat()
        common_fee = dict(processing_fee_cents=b.get("processing_fee_cents",0), surcharge_cents=b.get("surcharge_cents",0), fx_spread_cents=b.get("fx_spread_cents",0), fee_rate=get_fee_rate_for_seller(b["item"]["seller_id"], b["item"]))
        order_fee = dict(processing_fee_cents=b.get("processing_fee_cents",0), surcharge_cents=b.get("surcharge_cents",0), fx_spread_cents=b.get("fx_spread_cents",0))

        if b["charge_cents"] == 0:
            with db.transaction():
                apply_credit(user["id"], b["gift_card"], b["credit_cents"])
                insert_transaction(
                    txn_id=txn_id, item=b["item"], amount=b["amount"], currency=b["currency"],
                    buyer_id=user["id"], seller_id=b["item"]["seller_id"], method="credit", status="pending",
                    paystack_ref=None, payment_method_id=None, promo_code=b["promo_code_used"],
                    discount_amount=b["promo_discount"], original_amount=b["base_amount"],
                    credit_cents=b["credit_cents"], provider_ref=None,
                    variant_option_id=b["variant_option_id"] or "", variant_label_value=b["variant_label"],
                    quantity=b["quantity"], **common_fee, **risk,
                )
                order_id = attach_checkout_order(
                    buyer_id=user["id"], lines=[direct_order_line(b)], txn_ids=[txn_id],
                    method="credit", status="processing", currency=b["currency"],
                    total_cents=b["amount_cents"], payment_reference=txn_id,
                    shipping_address_id=body.get("shippingAddressId"),
                    shipping_cents=b["shipping_cents"], tax_cents=b["tax_cents"],
                    fulfillment_method=b["fulfillment_method"],
                    shipping_breakdown=b["shipping_breakdown"], tax_breakdown=b["tax_breakdown"],
                    tax_label=b["tax_label"], tax_rate=b["tax_rate"], **order_fee,
                )
            return {
                "transactionId": txn_id, "orderId": order_id, "status": "pending", "method": "credit", "paid": True,
                "amountCents": b["amount_cents"], "merchandiseCents": b["merchandise_cents"], "creditCents": b["credit_cents"],
                "shippingCents": b["shipping_cents"], "taxCents": b["tax_cents"],
                "fxCents": b.get("fx_cents", b.get("fx_spread_cents", 0)),
                "processingFeeCents": b.get("processing_fee_cents",0), "surchargeCents": b.get("surcharge_cents",0), "fxSpreadCents": b.get("fx_spread_cents",0),
                "promo": b["promo_info"], "currency": b["currency"], "feeNote": b.get("fee_note"),
                "feeBreakdown": b.get("fee_breakdown"), "requires3DS": bool(b.get("requires_three_ds")),
                "kycGateRequired": bool(b.get("kyc_gate_required")),
            }

        if body.get("paymentMethodId"):
            saved_method = db.get(
                "SELECT * FROM payment_methods WHERE id = ? AND user_id = ?",
                (body["paymentMethodId"], user["id"]),
            )
            if not saved_method:
                raise HTTPException(status_code=400, detail={"error": "Saved card not found"})
            if not saved_method.get("paystack_authorization_code"):
                raise HTTPException(status_code=400, detail={"error": "This saved card cannot be charged yet"})
            if not is_paystack_configured():
                raise HTTPException(status_code=503, detail={"error": "Payments are not configured"})
            try:
                charge = paystack.charge_authorization(
                    amount_minor=to_minor_units(b["charge_cents"] / 100, b["currency"]),
                    currency=b["currency"],
                    email=user["email"],
                    authorization_code=saved_method["paystack_authorization_code"],
                    reference=txn_id,
                    metadata={
                        "itemId": b["item"]["id"], "buyerId": user["id"],
                        "sellerId": b["item"]["seller_id"], "tradehub_transaction": txn_id,
                        "threeDS": "required" if b.get("requires_three_ds") else "optional",
                        "kycGate": "passed" if b.get("kyc_gate_required") else "not_required",
                    },
                )
            except PaystackError as err:
                raise HTTPException(status_code=err.status or 500, detail={"error": str(err)})
            ensure_charge_succeeded(charge)
            try:
                with db.transaction():
                    apply_credit(user["id"], b["gift_card"], b["credit_cents"])
                    insert_transaction(
                        txn_id=txn_id, item=b["item"], amount=b["amount"], currency=b["currency"],
                        buyer_id=user["id"], seller_id=b["item"]["seller_id"], method="saved_card", status="pending",
                        paystack_ref=txn_id, payment_method_id=saved_method["id"], promo_code=b["promo_code_used"],
                        discount_amount=b["promo_discount"], original_amount=b["base_amount"],
                        credit_cents=b["credit_cents"], provider_ref=None,
                        variant_option_id=b["variant_option_id"] or "", variant_label_value=b["variant_label"],
                        quantity=b["quantity"], **common_fee, **risk,
                    )
                    order_id = attach_checkout_order(
                        buyer_id=user["id"], lines=[direct_order_line(b)], txn_ids=[txn_id],
                        method="saved_card", status="processing", currency=b["currency"],
                        total_cents=b["amount_cents"], payment_reference=txn_id,
                        shipping_address_id=body.get("shippingAddressId"),
                        shipping_cents=b["shipping_cents"], tax_cents=b["tax_cents"],
                        fulfillment_method=b["fulfillment_method"],
                        shipping_breakdown=b["shipping_breakdown"], tax_breakdown=b["tax_breakdown"],
                        tax_label=b["tax_label"], tax_rate=b["tax_rate"], **order_fee,
                    )
            except Exception:
                try:
                    paystack.refund(txn_id, amount_minor=to_minor_units(b["charge_cents"] / 100, b["currency"]), currency=b["currency"])
                except Exception:
                    logger.exception("Auto-refund failed after DB error for charged saved-card checkout %s", txn_id)
                raise
            notify(user["id"], "payment", "Payment Received",
                   f"Payment of {b['amount']} {b['currency']} for \"{b['item']['title']}\" was received and is held in escrow.")
            return {
                "paid": True, "transactionId": txn_id, "orderId": order_id, "status": "pending", "method": "saved_card",
                "amountCents": b["amount_cents"], "merchandiseCents": b["merchandise_cents"], "chargeCents": b["charge_cents"],
                "shippingCents": b["shipping_cents"], "taxCents": b["tax_cents"],
                "fxCents": b.get("fx_cents", b.get("fx_spread_cents", 0)),
                "creditCents": b["credit_cents"], "processingFeeCents": b.get("processing_fee_cents",0), "surchargeCents": b.get("surcharge_cents",0), "fxSpreadCents": b.get("fx_spread_cents",0),
                "promo": b["promo_info"], "currency": b["currency"], "feeNote": b.get("fee_note"),
                "feeBreakdown": b.get("fee_breakdown"), "requires3DS": bool(b.get("requires_three_ds")),
                "kycGateRequired": bool(b.get("kyc_gate_required")),
            }

        external_provider = external_payment_provider(method)
        if external_provider:
            initialized = initialize_external_checkout(
                external_provider,
                amount_cents=b["charge_cents"],
                currency=b["currency"],
                email=user["email"],
                reference=txn_id,
                meta={
                    "itemId": b["item"]["id"],
                    "buyerId": user["id"],
                    "sellerId": b["item"]["seller_id"],
                    "tradehub_transaction": txn_id,
                },
            )
            external_risk = {**risk, "payment_provider": external_provider.name}
            with db.transaction():
                apply_credit(user["id"], b["gift_card"], b["credit_cents"])
                insert_transaction(
                    txn_id=txn_id, item=b["item"], amount=b["amount"], currency=b["currency"],
                    buyer_id=user["id"], seller_id=b["item"]["seller_id"], method=method, status="awaiting_payment",
                    paystack_ref=txn_id, payment_method_id=None, promo_code=b["promo_code_used"],
                    discount_amount=b["promo_discount"], original_amount=b["base_amount"],
                    credit_cents=b["credit_cents"], provider_ref=txn_id,
                    variant_option_id=b["variant_option_id"] or "", variant_label_value=b["variant_label"],
                    quantity=b["quantity"], **common_fee, **external_risk,
                )
                order_id = attach_checkout_order(
                    buyer_id=user["id"], lines=[direct_order_line(b)], txn_ids=[txn_id],
                    method=method, status="awaiting_payment", currency=b["currency"],
                    total_cents=b["amount_cents"], payment_reference=txn_id,
                    shipping_address_id=body.get("shippingAddressId"),
                    shipping_cents=b["shipping_cents"], tax_cents=b["tax_cents"],
                    fulfillment_method=b["fulfillment_method"],
                    shipping_breakdown=b["shipping_breakdown"], tax_breakdown=b["tax_breakdown"],
                    tax_label=b["tax_label"], tax_rate=b["tax_rate"], **order_fee,
                )
            return {
                "transactionId": txn_id, "orderId": order_id, "reference": txn_id,
                "authorizationUrl": initialized.get("authorization_url"),
                "provider": external_provider.name, "status": "awaiting_payment", "method": method,
                "amountCents": b["amount_cents"], "merchandiseCents": b["merchandise_cents"], "chargeCents": b["charge_cents"],
                "shippingCents": b["shipping_cents"], "taxCents": b["tax_cents"],
                "fxCents": b.get("fx_cents", b.get("fx_spread_cents", 0)),
                "creditCents": b["credit_cents"], "processingFeeCents": b.get("processing_fee_cents", 0),
                "surchargeCents": b.get("surcharge_cents", 0), "fxSpreadCents": b.get("fx_spread_cents", 0),
                "promo": b["promo_info"], "currency": b["currency"], "feeNote": b.get("fee_note"),
                "feeBreakdown": b.get("fee_breakdown"), "requires3DS": bool(b.get("requires_three_ds")),
                "kycGateRequired": bool(b.get("kyc_gate_required")),
            }

        if not is_paystack_configured():
            if not ALLOW_DEMO_PAYMENTS:
                raise HTTPException(
                    status_code=503,
                    detail={"error": "Payments are not configured. Set PAYSTACK_SECRET_KEY or enable DEMO_MODE."},
                )
            with db.transaction():
                apply_credit(user["id"], b["gift_card"], b["credit_cents"])
                insert_transaction(
                    txn_id=txn_id, item=b["item"], amount=b["amount"], currency=b["currency"],
                    buyer_id=user["id"], seller_id=b["item"]["seller_id"], method=method, status="pending",
                    paystack_ref=f"demo_{txn_id}", payment_method_id=None, promo_code=b["promo_code_used"],
                    discount_amount=b["promo_discount"], original_amount=b["base_amount"],
                    credit_cents=b["credit_cents"], provider_ref=None,
                    variant_option_id=b["variant_option_id"] or "", variant_label_value=b["variant_label"],
                    quantity=b["quantity"], **common_fee, **risk,
                )
                order_id = attach_checkout_order(
                    buyer_id=user["id"], lines=[direct_order_line(b)], txn_ids=[txn_id],
                    method=method, status="processing", currency=b["currency"],
                    total_cents=b["amount_cents"], payment_reference=txn_id,
                    shipping_address_id=body.get("shippingAddressId"),
                    shipping_cents=b["shipping_cents"], tax_cents=b["tax_cents"],
                    fulfillment_method=b["fulfillment_method"],
                    shipping_breakdown=b["shipping_breakdown"], tax_breakdown=b["tax_breakdown"],
                    tax_label=b["tax_label"], tax_rate=b["tax_rate"], **order_fee,
                )
            return {
                "demo": True, "transactionId": txn_id, "orderId": order_id, "status": "pending", "paid": True,
                "amountCents": b["amount_cents"], "merchandiseCents": b["merchandise_cents"], "creditCents": b["credit_cents"],
                "shippingCents": b["shipping_cents"], "taxCents": b["tax_cents"],
                "fxCents": b.get("fx_cents", b.get("fx_spread_cents", 0)),
                "processingFeeCents": b.get("processing_fee_cents",0), "surchargeCents": b.get("surcharge_cents",0), "fxSpreadCents": b.get("fx_spread_cents",0),
                "promo": b["promo_info"], "currency": b["currency"], "feeNote": b.get("fee_note"),
                "feeBreakdown": b.get("fee_breakdown"), "requires3DS": bool(b.get("requires_three_ds")),
                "kycGateRequired": bool(b.get("kyc_gate_required")),
            }

        if method == "bank_transfer":
            try:
                charge = paystack.charge_bank_transfer(
                    amount_minor=to_minor_units(b["charge_cents"] / 100, b["currency"]),
                    currency=b["currency"],
                    email=user["email"],
                    reference=txn_id,
                    metadata={
                        "itemId": b["item"]["id"], "buyerId": user["id"],
                        "sellerId": b["item"]["seller_id"], "tradehub_transaction": txn_id,
                    },
                    expires_at=_bank_transfer_expires(),
                )
            except PaystackError as err:
                raise HTTPException(status_code=err.status or 500, detail={"error": str(err)})
            with db.transaction():
                apply_credit(user["id"], b["gift_card"], b["credit_cents"])
                insert_transaction(
                    txn_id=txn_id, item=b["item"], amount=b["amount"], currency=b["currency"],
                    buyer_id=user["id"], seller_id=b["item"]["seller_id"], method=method, status="awaiting_payment",
                    paystack_ref=txn_id, payment_method_id=None, promo_code=b["promo_code_used"],
                    discount_amount=b["promo_discount"], original_amount=b["base_amount"],
                    credit_cents=b["credit_cents"], provider_ref=None,
                    variant_option_id=b["variant_option_id"] or "", variant_label_value=b["variant_label"],
                    quantity=b["quantity"], **common_fee, **risk,
                )
                attach_bank_details(txn_id, charge)
                order_id = attach_checkout_order(
                    buyer_id=user["id"], lines=[direct_order_line(b)], txn_ids=[txn_id],
                    method=method, status="awaiting_payment", currency=b["currency"],
                    total_cents=b["amount_cents"], payment_reference=txn_id,
                    shipping_address_id=body.get("shippingAddressId"),
                    shipping_cents=b["shipping_cents"], tax_cents=b["tax_cents"],
                    fulfillment_method=b["fulfillment_method"],
                    shipping_breakdown=b["shipping_breakdown"], tax_breakdown=b["tax_breakdown"],
                    tax_label=b["tax_label"], tax_rate=b["tax_rate"], **order_fee,
                )
            txn = db.get("SELECT * FROM transactions WHERE id = ?", (txn_id,))
            return {
                "transactionId": txn_id, "orderId": order_id, "reference": txn_id,
                "status": "awaiting_payment", "method": method,
                "amountCents": b["amount_cents"], "merchandiseCents": b["merchandise_cents"], "chargeCents": b["charge_cents"],
                "shippingCents": b["shipping_cents"], "taxCents": b["tax_cents"],
                "fxCents": b.get("fx_cents", b.get("fx_spread_cents", 0)),
                "creditCents": b["credit_cents"], "processingFeeCents": b.get("processing_fee_cents",0), "surchargeCents": b.get("surcharge_cents",0), "fxSpreadCents": b.get("fx_spread_cents",0),
                "currency": b["currency"], "feeNote": b.get("fee_note"),
                "promo": b["promo_info"], "bankTransfer": public_bank_transfer(txn),
                "feeBreakdown": b.get("fee_breakdown"), "requires3DS": bool(b.get("requires_three_ds")),
                "kycGateRequired": bool(b.get("kyc_gate_required")),
            }

        channels = channels_for_method(method)
        try:
            initialized = paystack.initialize_transaction(
                amount_minor=to_minor_units(b["charge_cents"] / 100, b["currency"]),
                currency=b["currency"],
                email=user["email"],
                reference=txn_id,
                channels=channels,
                metadata={
                    "itemId": b["item"]["id"], "buyerId": user["id"],
                    "sellerId": b["item"]["seller_id"], "tradehub_transaction": txn_id,
                    "threeDS": "required" if b.get("requires_three_ds") else "optional",
                    "kycGate": "passed" if b.get("kyc_gate_required") else "not_required",
                },
                callback_url=_paystack_callback_url(),
            )
        except PaystackError as err:
            raise HTTPException(status_code=err.status or 500, detail={"error": str(err)})
        with db.transaction():
            apply_credit(user["id"], b["gift_card"], b["credit_cents"])
            insert_transaction(
                txn_id=txn_id, item=b["item"], amount=b["amount"], currency=b["currency"],
                buyer_id=user["id"], seller_id=b["item"]["seller_id"], method=method, status="awaiting_payment",
                paystack_ref=txn_id, payment_method_id=None, promo_code=b["promo_code_used"],
                discount_amount=b["promo_discount"], original_amount=b["base_amount"],
                credit_cents=b["credit_cents"], provider_ref=None,
                variant_option_id=b["variant_option_id"] or "", variant_label_value=b["variant_label"],
                quantity=b["quantity"], **common_fee, **risk,
            )
            order_id = attach_checkout_order(
                buyer_id=user["id"], lines=[direct_order_line(b)], txn_ids=[txn_id],
                method=method, status="awaiting_payment", currency=b["currency"],
                total_cents=b["amount_cents"], payment_reference=txn_id,
                shipping_address_id=body.get("shippingAddressId"),
                shipping_cents=b["shipping_cents"], tax_cents=b["tax_cents"],
                fulfillment_method=b["fulfillment_method"],
                shipping_breakdown=b["shipping_breakdown"], tax_breakdown=b["tax_breakdown"],
                tax_label=b["tax_label"], tax_rate=b["tax_rate"], **order_fee,
            )
        return {
            "transactionId": txn_id, "orderId": order_id, "reference": txn_id,
            "accessCode": initialized.get("access_code"), "authorizationUrl": initialized.get("authorization_url"),
            "publicKey": PAYSTACK_PUBLIC_KEY, "status": "awaiting_payment", "method": method, "channels": channels,
            "amountCents": b["amount_cents"], "merchandiseCents": b["merchandise_cents"], "chargeCents": b["charge_cents"],
            "shippingCents": b["shipping_cents"], "taxCents": b["tax_cents"],
            "fxCents": b.get("fx_cents", b.get("fx_spread_cents", 0)),
            "creditCents": b["credit_cents"], "processingFeeCents": b.get("processing_fee_cents",0), "surchargeCents": b.get("surcharge_cents",0), "fxSpreadCents": b.get("fx_spread_cents",0),
            "currency": b["currency"], "promo": b["promo_info"], "feeNote": b.get("fee_note"),
            "feeBreakdown": b.get("fee_breakdown"), "requires3DS": bool(b.get("requires_three_ds")),
            "kycGateRequired": bool(b.get("kyc_gate_required")),
        }
    except PaystackError as err:
        raise HTTPException(status_code=err.status or 500, detail={"error": str(err)})


# ---- Cart ----------------------------------------------------------------------


@router.get("/cart")
def get_cart_route(user: dict = Depends(require_user)):
    items = get_cart(user["id"])
    return {"items": items, "count": len(items), "subtotalCents": cart_subtotal(items)}


@router.post("/cart/quote")
def cart_quote(user: dict = Depends(require_user), body: dict = Body(...)):
    raw_method = body.get("method", "card")
    method = normalize_payment_method(raw_method)
    gift_card_code = body.get("giftCardCode")
    promo_code = body.get("promoCode")
    cart_items = get_cart(user["id"])
    if not cart_items:
        return {"quote": {"subtotalCents": 0, "totalCents": 0, "chargeCents": 0, "currency": DEFAULT_CURRENCY, "lines": []}}
    fulfillment_method, fulfillment_error = commerce.validate_fulfillment(cart_items, body.get("fulfillmentMethod"))
    if fulfillment_error:
        raise HTTPException(status_code=400, detail={"error": fulfillment_error})
    raw_lines = []
    for line in cart_items:
        item = db.get("SELECT * FROM items WHERE id = ?", (line["item_id"],))
        if not item:
            continue
        option = get_variant_option(item["id"], line.get("variant_option_id"))
        raw_lines.append({
            "item": item,
            "quantity": line["quantity"],
            "variant_option_id": option["id"] if option else "",
            "variant_label": variant_label(option),
            "item_currency": item["currency"] if is_valid_currency(item.get("currency")) else DEFAULT_CURRENCY,
            "base_amount_item": unit_price_cents(item, option) / 100 * line["quantity"],
        })
    if not raw_lines:
        return {"quote": {"subtotalCents": 0, "totalCents": 0, "chargeCents": 0, "currency": DEFAULT_CURRENCY, "lines": []}}
    wants_credit = method in ("credit", "gift_card") or bool(gift_card_code)
    uses_promo = bool(promo_code) and str(promo_code).strip() != ""
    line_currencies = sorted({l["item_currency"] for l in raw_lines})
    settlement_candidate = line_currencies[0] if len(line_currencies) == 1 else DEFAULT_CURRENCY
    currency = _settlement_currency(settlement_candidate, wants_credit, uses_promo)
    lines = [{"item": l["item"], "quantity": l["quantity"], "variant_option_id": l["variant_option_id"], "variant_label": l["variant_label"], "base_amount": convert(l["base_amount_item"], l["item_currency"], currency)} for l in raw_lines]
    subtotal_cents = round(sum(l["base_amount"] for l in lines) * 100)
    promo_discount = 0.0
    if promo_code:
        try:
            applied = validate_and_apply_promo(promo_code, subtotal_cents / 100)
            promo_discount = applied["discount"]
        except Exception:
            promo_discount = 0.0
    allocated = []
    for l in lines:
        line_subtotal_cents = round(l["base_amount"] * 100)
        line_discount_cents = round((line_subtotal_cents / subtotal_cents) * round(promo_discount * 100)) if promo_discount > 0 and subtotal_cents > 0 else 0
        allocated.append({**l, "line_subtotal_cents": line_subtotal_cents, "line_discount_cents": line_discount_cents, "line_net_cents": line_subtotal_cents - line_discount_cents})
    merchandise_cents = sum(l["line_net_cents"] for l in allocated)
    if promo_discount > 0:
        drift = round((subtotal_cents / 100 - promo_discount) * 100) - merchandise_cents
        if drift != 0 and allocated:
            allocated[-1]["line_net_cents"] += drift
            allocated[-1]["line_discount_cents"] -= drift
            merchandise_cents += drift
    shipping_cents, shipping_breakdown = commerce.calculate_shipping(allocated, fulfillment_method)
    tax_cents, tax_breakdown, tax_config = commerce.calculate_tax(merchandise_cents)
    pre_fee_total_cents = merchandise_cents + shipping_cents + tax_cents
    credit_cents = 0
    if wants_credit and gift_card_code:
        try:
            credit_cents = calculate_credit(user["id"], gift_card_code, pre_fee_total_cents)["credit_cents"]
        except Exception:
            credit_cents = 0
    elif wants_credit:
        credit_cents = min(get_wallet(user["id"])["credit_cents"], pre_fee_total_cents)
    charge_cents_before_fees = pre_fee_total_cents - credit_cents
    item_currency = line_currencies[0] if len(line_currencies) == 1 else currency
    fx_spread_cents = compute_fx_spread_cents(amount_cents=merchandise_cents, item_currency=item_currency, settlement_currency=currency, enabled=charge_cents_before_fees > 0)
    fees = compute_processing_fees(merchandise_cents=merchandise_cents, shipping_cents=shipping_cents, tax_cents=tax_cents, charge_cents=charge_cents_before_fees + fx_spread_cents, method=method, currency=currency, item_currency=item_currency, international_card=bool(body.get("internationalCard")))
    total_cents = pre_fee_total_cents + fx_spread_cents + fees["processingFeeCents"] + fees["surchargeCents"]
    charge_cents = max(0, total_cents - credit_cents)
    is_international = _is_international_card(method, currency, item_currency) or bool(body.get("internationalCard")) or (item_currency != currency)
    hold_hours, hold_reason = risk_hold_for_items(
        [l["item"] for l in allocated], method=method, currency=currency,
        is_international=is_international, buyer_id=user["id"],
    )
    quote_fee_breakdown = fee_breakdown({
        "merchandise_cents": merchandise_cents,
        "shipping_cents": shipping_cents,
        "tax_cents": tax_cents,
        "promo_discount": promo_discount,
        "credit_cents": credit_cents,
        "fx_spread_cents": fx_spread_cents,
        "processing_fee_cents": fees["processingFeeCents"],
        "surcharge_cents": fees["surchargeCents"],
        "amount_cents": total_cents,
        "charge_cents": charge_cents,
        "currency": currency,
    })
    return {"quote": {
        "subtotalCents": subtotal_cents,
        "merchandiseCents": merchandise_cents,
        "shippingCents": shipping_cents,
        "taxCents": tax_cents,
        "discountCents": round(promo_discount * 100),
        "creditCents": credit_cents,
        "fxSpreadCents": fx_spread_cents,
        "processingFeeCents": fees["processingFeeCents"],
        "surchargeCents": fees["surchargeCents"],
        "totalCents": total_cents,
        "chargeCents": charge_cents,
        "currency": currency,
        "feeAbsorbedByPlatform": fees["feeAbsorbedByPlatform"],
        "feeNote": fees["feeNote"],
        "isInternational": is_international,
        "holdHours": hold_hours,
        "holdReason": hold_reason,
        "kycGateRequired": kyc_gate_required(
            [l["item"] for l in allocated], method=method, currency=currency,
            amount_cents=total_cents, item_currency=item_currency,
        ),
        "requires3DS": three_ds_required(
            method=method, currency=currency, item_currency=item_currency, amount_cents=total_cents
        ),
        "feeBreakdown": quote_fee_breakdown,
    }}


@router.post("/cart", status_code=201)
def add_to_cart(user: dict = Depends(require_user), body: dict = Body(...)):
    quantity = body.get("quantity", 1)
    qty = max(1, int(quantity or 1))
    item_id = body.get("itemId")
    if not item_id:
        raise HTTPException(status_code=400, detail={"error": "Item required"})

    item = db.get("SELECT * FROM items WHERE id = ?", (item_id,))
    if not item:
        raise HTTPException(status_code=404, detail={"error": "Item not found"})
    if item["seller_id"] == user["id"]:
        raise HTTPException(status_code=400, detail={"error": "Cannot add your own item to cart"})
    if item["status"] == "sold":
        raise HTTPException(status_code=400, detail={"error": "Item is already sold"})
    if item["quantity"] is not None and item["quantity"] > 0 and qty > item["quantity"]:
        raise HTTPException(status_code=400, detail={"error": f"Only {item['quantity']} available"})

    db.run(
        """
        INSERT INTO carts (user_id, item_id, quantity) VALUES (?, ?, ?)
        ON CONFLICT(user_id, item_id) DO UPDATE SET quantity = quantity + excluded.quantity, updated_at = datetime('now')
        """,
        (user["id"], item_id, qty),
    )
    cart = get_cart(user["id"])
    return {"items": cart, "count": len(cart), "subtotalCents": cart_subtotal(cart)}


@router.put("/cart/{item_id}")
def update_cart(item_id: str, user: dict = Depends(require_user), body: dict = Body(...)):
    quantity = body.get("quantity")
    qty = max(1, int(quantity or 1))
    item = db.get("SELECT * FROM items WHERE id = ?", (item_id,))
    if item and item["quantity"] is not None and item["quantity"] > 0 and qty > item["quantity"]:
        raise HTTPException(status_code=400, detail={"error": f"Only {item['quantity']} available"})
    db.run(
        "UPDATE carts SET quantity = ?, updated_at = datetime('now') WHERE user_id = ? AND item_id = ?",
        (qty, user["id"], item_id),
    )
    cart = get_cart(user["id"])
    return {"items": cart, "count": len(cart), "subtotalCents": cart_subtotal(cart)}


@router.delete("/cart/{item_id}")
def remove_cart_item(item_id: str, user: dict = Depends(require_user)):
    db.run("DELETE FROM carts WHERE user_id = ? AND item_id = ?", (user["id"], item_id))
    cart = get_cart(user["id"])
    return {"items": cart, "count": len(cart), "subtotalCents": cart_subtotal(cart)}


@router.delete("/cart")
def clear_cart(user: dict = Depends(require_user)):
    db.run("DELETE FROM carts WHERE user_id = ?", (user["id"],))
    return {"success": True, "items": [], "count": 0, "subtotalCents": 0}


@router.post("/cart/checkout")
def cart_checkout(
    user: dict = Depends(require_user),
    body: dict = Body(...),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    return _run_idempotent_checkout(
        idempotency_key or body.get("idempotencyKey"),
        user["id"],
        "cart-checkout",
        body,
        lambda checkout_key: _cart_checkout(user, body, checkout_key),
    )


def _cart_checkout(user: dict, body: dict, idempotency_key: str | None = None):
    try:
        raw_method = body.get("method", "card")
        method = normalize_payment_method(raw_method)
        gift_card_code = body.get("giftCardCode")
        promo_code = body.get("promoCode")
        shipping_address_id = body.get("shippingAddressId")
        cart_items = get_cart(user["id"])
        if not cart_items:
            raise HTTPException(status_code=400, detail={"error": "Your cart is empty"})
        fulfillment_method, fulfillment_error = commerce.validate_fulfillment(
            cart_items, body.get("fulfillmentMethod")
        )
        if fulfillment_error:
            raise HTTPException(status_code=400, detail={"error": fulfillment_error})

        raw_lines = []
        for line in cart_items:
            item = db.get("SELECT * FROM items WHERE id = ?", (line["item_id"],))
            if not item:
                raise HTTPException(status_code=400, detail={"error": "Item no longer exists"})
            if item["seller_id"] == user["id"]:
                raise HTTPException(status_code=400, detail={"error": "Cannot buy your own item"})
            if item["status"] == "sold":
                raise HTTPException(status_code=400, detail={"error": f"\"{item['title']}\" is already sold"})
            option = get_variant_option(item["id"], line.get("variant_option_id"))
            check_variant_stock(option, line["quantity"])
            if option is None and item["quantity"] is not None and item["quantity"] > 0 \
                    and line["quantity"] > item["quantity"]:
                raise HTTPException(
                    status_code=400,
                    detail={"error": f"Only {item['quantity']} of \"{item['title']}\" available"},
                )
            raw_lines.append({
                "item": item,
                "quantity": line["quantity"],
                "variant_option_id": option["id"] if option else "",
                "variant_label": variant_label(option),
                "item_currency": item["currency"] if is_valid_currency(item.get("currency")) else DEFAULT_CURRENCY,
                "base_amount_item": unit_price_cents(item, option) / 100 * line["quantity"],
            })

        wants_credit = method in ("credit", "gift_card") or bool(gift_card_code)
        uses_promo = bool(promo_code) and str(promo_code).strip() != ""
        line_currencies = sorted({l["item_currency"] for l in raw_lines})
        settlement_candidate = line_currencies[0] if len(line_currencies) == 1 else DEFAULT_CURRENCY
        currency = _settlement_currency(settlement_candidate, wants_credit, uses_promo)

        lines = [
            {"item": l["item"], "quantity": l["quantity"],
             "variant_option_id": l["variant_option_id"], "variant_label": l["variant_label"],
             "base_amount": convert(l["base_amount_item"], l["item_currency"], currency)}
            for l in raw_lines
        ]

        subtotal_cents = round(sum(l["base_amount"] for l in lines) * 100)
        subtotal = subtotal_cents / 100

        promo_discount = 0.0
        promo_code_used = None
        if promo_code:
            applied = validate_and_apply_promo(promo_code, subtotal)
            promo_discount = applied["discount"]
            promo_code_used = str(promo_code).strip().upper()
        promo_info = {"code": promo_code_used, "discount": promo_discount} if promo_code_used else None

        allocated = []
        for l in lines:
            line_subtotal_cents = round(l["base_amount"] * 100)
            line_discount_cents = 0
            if promo_discount > 0:
                line_discount_cents = round((line_subtotal_cents / subtotal_cents) * round(promo_discount * 100))
            line_net_cents = line_subtotal_cents - line_discount_cents
            allocated.append({**l, "line_subtotal_cents": line_subtotal_cents,
                              "line_discount_cents": line_discount_cents, "line_net_cents": line_net_cents})

        merchandise_cents = sum(l["line_net_cents"] for l in allocated)
        if promo_discount > 0:
            expected = round((subtotal - promo_discount) * 100)
            drift = expected - merchandise_cents
            if drift != 0:
                allocated[-1]["line_net_cents"] += drift
                allocated[-1]["line_discount_cents"] -= drift
                merchandise_cents = expected

        shipping_cents, shipping_breakdown = commerce.calculate_shipping(
            allocated, fulfillment_method
        )
        tax_cents, tax_breakdown, tax_config = commerce.calculate_tax(merchandise_cents)
        pre_fee_total_cents = merchandise_cents + shipping_cents + tax_cents

        calc = calculate_credit(user["id"], gift_card_code, pre_fee_total_cents)
        credit_cents = calc["credit_cents"]
        gift_card = calc["gift_card"]
        charge_cents_before_fees = pre_fee_total_cents - credit_cents
        item_currency = line_currencies[0] if len(line_currencies) == 1 else currency
        fx_spread_cents = compute_fx_spread_cents(amount_cents=merchandise_cents, item_currency=item_currency, settlement_currency=currency, enabled=charge_cents_before_fees > 0)
        fees = compute_processing_fees(merchandise_cents=merchandise_cents, shipping_cents=shipping_cents, tax_cents=tax_cents, charge_cents=charge_cents_before_fees + fx_spread_cents, method=method, currency=currency, item_currency=item_currency, international_card=bool(body.get("internationalCard")))
        processing_fee_cents = fees["processingFeeCents"]
        surcharge_cents = fees["surchargeCents"]
        total_cents = pre_fee_total_cents + fx_spread_cents + processing_fee_cents + surcharge_cents
        charge_cents = max(0, total_cents - credit_cents)
        remaining_credit = credit_cents
        for l in allocated:
            use = min(remaining_credit, l["line_net_cents"])
            l["line_credit_cents"] = use
            remaining_credit -= use
        if shipping_cents > 0 or tax_cents > 0:
            remaining_credit = max(0, credit_cents - merchandise_cents)
            for group in shipping_breakdown + tax_breakdown:
                amount = int(group.get("amountCents") or 0)
                remaining_credit -= min(remaining_credit, amount)
            if remaining_credit > 0 and allocated:
                allocated[-1]["line_credit_cents"] += remaining_credit
        if method in ("credit", "gift_card") and credit_cents < total_cents:
            raise HTTPException(
                status_code=402,
                detail={"error": "Insufficient store credit",
                        "creditCents": credit_cents, "amountCents": total_cents},
            )
        is_international = _is_international_card(method, currency, item_currency) or bool(body.get("internationalCard")) or (item_currency != currency)
        hold_hours, hold_reason = risk_hold_for_items(
            [l["item"] for l in allocated], method=method, currency=currency,
            is_international=is_international, buyer_id=user["id"],
        )
        kyc_gate_required_flag = kyc_gate_required(
            [l["item"] for l in allocated], method=method, currency=currency,
            amount_cents=total_cents, item_currency=item_currency,
        )
        check_kyc_gate(
            user["id"], [l["item"] for l in allocated], method=method,
            currency=currency, amount_cents=total_cents, item_currency=item_currency,
        )
        requires_three_ds = three_ds_required(
            method=method, currency=currency, item_currency=item_currency, amount_cents=total_cents
        )
        from datetime import timedelta
        risk = {
            "release_available_at": (utc_now() + timedelta(hours=hold_hours)).isoformat() if hold_hours else None,
            "risk_hold_reason": hold_reason,
            "payment_country": "",
            "is_international": is_international,
            "payment_provider": "paystack",
            "requires_three_ds": 1 if requires_three_ds else 0,
            "three_ds_status": "required" if requires_three_ds else "",
            "kyc_gate_required": 1 if kyc_gate_required_flag else 0,
            "kyc_gate_passed": 1 if kyc_gate_required_flag else 0,
            "fraud_flags_json": json.dumps([hold_reason] if hold_reason else []),
        }
        order_fee = dict(processing_fee_cents=processing_fee_cents, surcharge_cents=surcharge_cents, fx_spread_cents=fx_spread_cents)
        checkout_breakdown = fee_breakdown({
            "merchandise_cents": merchandise_cents,
            "shipping_cents": shipping_cents,
            "tax_cents": tax_cents,
            "promo_discount": promo_discount,
            "credit_cents": credit_cents,
            "fx_spread_cents": fx_spread_cents,
            "processing_fee_cents": processing_fee_cents,
            "surcharge_cents": surcharge_cents,
            "amount_cents": total_cents,
            "charge_cents": charge_cents,
            "currency": currency,
        })

        txn_ids = [
            checkout_reference(idempotency_key, f"txn_{i}") for i in range(len(allocated))
        ]
        paystack_ref = checkout_reference(idempotency_key, "chk") if charge_cents > 0 else None
        order_args = {
            "shipping_cents": shipping_cents,
            "tax_cents": tax_cents,
            "fulfillment_method": fulfillment_method,
            "shipping_breakdown": shipping_breakdown,
            "tax_breakdown": tax_breakdown,
            "tax_label": tax_config["label"],
            "tax_rate": tax_config["percent"],
        }

        if charge_cents == 0:
            with db.transaction():
                apply_credit(user["id"], gift_card, credit_cents)
                for i, l in enumerate(allocated):
                    insert_cart_line(l, i, txn_ids, "credit", "pending", None, None, promo_code_used, currency, user["id"], fee_rate=get_fee_rate_for_seller(l["item"]["seller_id"], l["item"]), risk=risk)
                order_id = attach_checkout_order(
                    buyer_id=user["id"], lines=allocated, txn_ids=txn_ids,
                    method="credit", status="processing", currency=currency,
                    total_cents=total_cents, payment_reference=txn_ids[0],
                    shipping_address_id=shipping_address_id, **order_args, **order_fee,
                )
                db.run("DELETE FROM carts WHERE user_id = ?", (user["id"],))
            return {"paid": True, "status": "pending", "method": "credit", "transactionIds": txn_ids,
                    "orderId": order_id, "totalCents": total_cents, "creditCents": credit_cents,
                    "processingFeeCents": processing_fee_cents, "surchargeCents": surcharge_cents, "fxSpreadCents": fx_spread_cents,
                    "count": len(allocated), "promo": promo_info, "currency": currency, "feeNote": fees["feeNote"],
                    "feeBreakdown": checkout_breakdown, "requires3DS": bool(requires_three_ds),
                    "kycGateRequired": bool(kyc_gate_required_flag)}

        if body.get("paymentMethodId"):
            saved_method = db.get(
                "SELECT * FROM payment_methods WHERE id = ? AND user_id = ?",
                (body["paymentMethodId"], user["id"]),
            )
            if not saved_method:
                raise HTTPException(status_code=400, detail={"error": "Saved card not found"})
            if not saved_method.get("paystack_authorization_code"):
                raise HTTPException(status_code=400, detail={"error": "This saved card cannot be charged yet"})
            if not is_paystack_configured():
                raise HTTPException(status_code=503, detail={"error": "Payments are not configured"})
            try:
                charge = paystack.charge_authorization(
                    amount_minor=to_minor_units(charge_cents / 100, currency),
                    currency=currency,
                    email=user["email"],
                    authorization_code=saved_method["paystack_authorization_code"],
                    reference=paystack_ref,
                    metadata={"itemIds": [l["item"]["id"] for l in allocated], "buyerId": user["id"],
                              "tradehub_transaction": paystack_ref,
                              "threeDS": "required" if requires_three_ds else "optional",
                              "kycGate": "passed" if kyc_gate_required_flag else "not_required"},
                )
            except PaystackError as err:
                raise HTTPException(status_code=err.status or 500, detail={"error": str(err)})
            ensure_charge_succeeded(charge)
            try:
                with db.transaction():
                    apply_credit(user["id"], gift_card, credit_cents)
                    for i, l in enumerate(allocated):
                        insert_cart_line(l, i, txn_ids, "saved_card", "pending", paystack_ref, saved_method["id"],
                                         promo_code_used, currency, user["id"], fee_rate=get_fee_rate_for_seller(l["item"]["seller_id"], l["item"]), risk=risk)
                    order_id = attach_checkout_order(
                        buyer_id=user["id"], lines=allocated, txn_ids=txn_ids,
                        method="saved_card", status="processing", currency=currency,
                        total_cents=total_cents, payment_reference=paystack_ref or txn_ids[0],
                        shipping_address_id=shipping_address_id, **order_args, **order_fee,
                    )
                    db.run("DELETE FROM carts WHERE user_id = ?", (user["id"],))
            except Exception:
                try:
                    paystack.refund(paystack_ref, amount_minor=to_minor_units(charge_cents / 100, currency), currency=currency)
                except Exception:
                    logger.exception("Auto-refund failed after DB error for charged cart checkout %s", paystack_ref)
                raise
            for l in allocated:
                notify(user["id"], "payment", "Payment Received",
                       f"Payment for \"{l['item']['title']}\" was received and is held in escrow.")
            return {"paid": True, "status": "pending", "method": "saved_card", "transactionIds": txn_ids,
                    "orderId": order_id, "totalCents": total_cents, "chargeCents": charge_cents,
                    "creditCents": credit_cents, "processingFeeCents": processing_fee_cents, "surchargeCents": surcharge_cents, "fxSpreadCents": fx_spread_cents,
                    "count": len(allocated), "promo": promo_info,
                    "currency": currency, "feeNote": fees["feeNote"],
                    "feeBreakdown": checkout_breakdown, "requires3DS": bool(requires_three_ds),
                    "kycGateRequired": bool(kyc_gate_required_flag)}

        external_provider = external_payment_provider(method)
        if external_provider:
            initialized = initialize_external_checkout(
                external_provider,
                amount_cents=charge_cents,
                currency=currency,
                email=user["email"],
                reference=paystack_ref,
                meta={
                    "itemIds": [l["item"]["id"] for l in allocated],
                    "buyerId": user["id"],
                    "tradehub_transaction": paystack_ref,
                },
            )
            external_risk = {**risk, "payment_provider": external_provider.name}
            with db.transaction():
                apply_credit(user["id"], gift_card, credit_cents)
                for i, l in enumerate(allocated):
                    insert_cart_line(
                        l, i, txn_ids, method, "awaiting_payment", paystack_ref, None,
                        promo_code_used, currency, user["id"],
                        fee_rate=get_fee_rate_for_seller(l["item"]["seller_id"], l["item"]), risk=external_risk,
                    )
                order_id = attach_checkout_order(
                    buyer_id=user["id"], lines=allocated, txn_ids=txn_ids,
                    method=method, status="awaiting_payment", currency=currency,
                    total_cents=total_cents, payment_reference=paystack_ref,
                    shipping_address_id=shipping_address_id, **order_args, **order_fee,
                )
                db.run("DELETE FROM carts WHERE user_id = ?", (user["id"],))
            return {
                "transactionIds": txn_ids, "orderId": order_id, "reference": paystack_ref,
                "authorizationUrl": initialized.get("authorization_url"),
                "provider": external_provider.name, "status": "awaiting_payment", "method": method,
                "totalCents": total_cents, "chargeCents": charge_cents, "creditCents": credit_cents,
                "processingFeeCents": processing_fee_cents, "surchargeCents": surcharge_cents,
                "fxSpreadCents": fx_spread_cents, "count": len(allocated), "promo": promo_info,
                "currency": currency, "feeNote": fees["feeNote"],
                "feeBreakdown": checkout_breakdown, "requires3DS": bool(requires_three_ds),
                "kycGateRequired": bool(kyc_gate_required_flag),
            }

        if not is_paystack_configured():
            if not ALLOW_DEMO_PAYMENTS:
                raise HTTPException(
                    status_code=503,
                    detail={"error": "Payments are not configured. Set PAYSTACK_SECRET_KEY or enable DEMO_MODE."},
                )
            with db.transaction():
                apply_credit(user["id"], gift_card, credit_cents)
                for i, l in enumerate(allocated):
                    insert_cart_line(l, i, txn_ids, method, "pending", f"demo_{txn_ids[i]}", None,
                                     promo_code_used, currency, user["id"], fee_rate=get_fee_rate_for_seller(l["item"]["seller_id"], l["item"]), risk=risk)
                order_id = attach_checkout_order(
                    buyer_id=user["id"], lines=allocated, txn_ids=txn_ids,
                    method=method, status="processing", currency=currency,
                    total_cents=total_cents, payment_reference=txn_ids[0],
                    shipping_address_id=shipping_address_id, **order_args, **order_fee,
                )
                db.run("DELETE FROM carts WHERE user_id = ?", (user["id"],))
            return {"demo": True, "paid": True, "status": "pending", "transactionIds": txn_ids,
                    "orderId": order_id, "totalCents": total_cents, "creditCents": credit_cents,
                    "merchandiseCents": merchandise_cents, "shippingCents": shipping_cents,
                    "taxCents": tax_cents, "fxCents": fx_spread_cents,
                    "processingFeeCents": processing_fee_cents, "surchargeCents": surcharge_cents, "fxSpreadCents": fx_spread_cents,
                    "count": len(allocated), "promo": promo_info, "currency": currency, "feeNote": fees["feeNote"],
                    "feeBreakdown": checkout_breakdown, "requires3DS": bool(requires_three_ds),
                    "kycGateRequired": bool(kyc_gate_required_flag)}

        if method == "bank_transfer":
            try:
                charge = paystack.charge_bank_transfer(
                    amount_minor=to_minor_units(charge_cents / 100, currency),
                    currency=currency,
                    email=user["email"],
                    reference=paystack_ref,
                    metadata={"itemIds": [l["item"]["id"] for l in allocated], "buyerId": user["id"],
                              "tradehub_transaction": paystack_ref,
                              "threeDS": "required" if requires_three_ds else "optional",
                              "kycGate": "passed" if kyc_gate_required_flag else "not_required"},
                    expires_at=_bank_transfer_expires(),
                )
            except PaystackError as err:
                raise HTTPException(status_code=err.status or 500, detail={"error": str(err)})
            with db.transaction():
                apply_credit(user["id"], gift_card, credit_cents)
                for i, l in enumerate(allocated):
                    insert_cart_line(l, i, txn_ids, method, "awaiting_payment", paystack_ref, None,
                                     promo_code_used, currency, user["id"], fee_rate=get_fee_rate_for_seller(l["item"]["seller_id"], l["item"]), risk=risk)
                for each_id in txn_ids:
                    attach_bank_details(each_id, charge)
                order_id = attach_checkout_order(
                    buyer_id=user["id"], lines=allocated, txn_ids=txn_ids,
                    method=method, status="awaiting_payment", currency=currency,
                    total_cents=total_cents, payment_reference=paystack_ref,
                    shipping_address_id=shipping_address_id, **order_args, **order_fee,
                )
                db.run("DELETE FROM carts WHERE user_id = ?", (user["id"],))
            txn = db.get("SELECT * FROM transactions WHERE id = ?", (txn_ids[0],))
            return {"transactionIds": txn_ids, "orderId": order_id, "reference": paystack_ref,
                    "status": "awaiting_payment", "method": method,
                    "totalCents": total_cents, "chargeCents": charge_cents,
                    "creditCents": credit_cents, "processingFeeCents": processing_fee_cents, "surchargeCents": surcharge_cents, "fxSpreadCents": fx_spread_cents,
                    "count": len(allocated), "promo": promo_info,
                    "currency": currency, "bankTransfer": public_bank_transfer(txn), "feeNote": fees["feeNote"],
                    "feeBreakdown": checkout_breakdown, "requires3DS": bool(requires_three_ds),
                    "kycGateRequired": bool(kyc_gate_required_flag)}

        channels = channels_for_method(method)
        try:
            initialized = paystack.initialize_transaction(
                amount_minor=to_minor_units(charge_cents / 100, currency),
                currency=currency,
                email=user["email"],
                reference=paystack_ref,
                channels=channels,
                metadata={"itemIds": [l["item"]["id"] for l in allocated], "buyerId": user["id"],
                          "tradehub_transaction": paystack_ref},
                callback_url=_paystack_callback_url(),
            )
        except PaystackError as err:
            raise HTTPException(status_code=err.status or 500, detail={"error": str(err)})
        with db.transaction():
            apply_credit(user["id"], gift_card, credit_cents)
            for i, l in enumerate(allocated):
                insert_cart_line(l, i, txn_ids, method, "awaiting_payment", paystack_ref, None,
                                 promo_code_used, currency, user["id"], fee_rate=get_fee_rate_for_seller(l["item"]["seller_id"], l["item"]), risk=risk)
            order_id = attach_checkout_order(
                buyer_id=user["id"], lines=allocated, txn_ids=txn_ids,
                method=method, status="awaiting_payment", currency=currency,
                total_cents=total_cents, payment_reference=paystack_ref,
                shipping_address_id=shipping_address_id, **order_args, **order_fee,
            )
            db.run("DELETE FROM carts WHERE user_id = ?", (user["id"],))
        return {
            "transactionIds": txn_ids, "orderId": order_id, "reference": paystack_ref,
            "accessCode": initialized.get("access_code"), "authorizationUrl": initialized.get("authorization_url"),
            "publicKey": PAYSTACK_PUBLIC_KEY, "status": "awaiting_payment", "method": method, "channels": channels,
            "totalCents": total_cents, "chargeCents": charge_cents, "creditCents": credit_cents,
            "processingFeeCents": processing_fee_cents, "surchargeCents": surcharge_cents, "fxSpreadCents": fx_spread_cents,
            "count": len(allocated), "promo": promo_info, "currency": currency, "feeNote": fees["feeNote"],
            "feeBreakdown": checkout_breakdown, "requires3DS": bool(requires_three_ds),
            "kycGateRequired": bool(kyc_gate_required_flag),
        }
    except PaystackError as err:
        raise HTTPException(status_code=err.status or 500, detail={"error": str(err)})


# ---- Verification ---------------------------------------------------------------


def _expected_payment_minor_units(txns):
    currency = str(txns[0].get("currency") or DEFAULT_CURRENCY).upper()
    if any(str(t.get("currency") or DEFAULT_CURRENCY).upper() != currency for t in txns):
        return None, None

    credit_total = sum(int(t.get("credit_cents") or 0) for t in txns)
    order_id = txns[0].get("order_id")
    order = db.get("SELECT total_cents FROM orders WHERE id = ?", (order_id,)) if order_id else None
    if order is not None:
        expected = int(order["total_cents"] or 0) - credit_total
    else:
        expected = sum(int(round(float(t["amount"]) * 100)) - int(t.get("credit_cents") or 0) for t in txns)
    return max(0, expected), currency


@router.post("/verify/{reference}")
def verify_payment(reference: str, user: dict = Depends(require_user)):
    try:
        txns = db.all(
            "SELECT * FROM transactions WHERE paystack_reference = ? ORDER BY created_at",
            (reference,),
        )
        if not txns:
            raise HTTPException(status_code=404, detail={"error": "Transaction not found"})
        # A cart checkout shares one Paystack reference across every line, so
        # all of the rows behind it must be settled together.
        for txn in txns:
            _check(txn, user)

        active = [t for t in txns if t["status"] == "awaiting_payment"]
        if not active:
            status = txns[0]["status"]
            return {
                "status": status,
                "alreadyProcessed": True,
                "success": True,
                "transactionId": txns[0]["id"],
                "transactionIds": [t["id"] for t in txns],
            }

        demo = (
            ALLOW_DEMO_PAYMENTS
            and not is_paystack_configured()
            and str(txns[0].get("paystack_reference") or "").startswith("demo_")
        )
        if demo:
            won, lost = settle_awaiting_transactions(active)
            for txn in won:
                notify(txn["buyer_id"], "payment", "Payment Received",
                       f"Demo payment for \"{txn['item_title']}\" is held in escrow.")
            for txn in lost:
                refund_oversold(txn)
            if won:
                orders_service.mark_order_paid(reference=reference)
            else:
                return {
                    "status": "refunded", "success": True, "demo": True, "refunded": True,
                    "transactionId": active[0]["id"],
                    "transactionIds": [t["id"] for t in active],
                }
            return {
                "status": "pending", "success": True, "demo": True,
                "transactionId": active[0]["id"], "transactionIds": [t["id"] for t in won],
            }

        try:
            verified = paystack.verify_transaction(reference)
        except PaystackError as err:
            raise HTTPException(status_code=err.status or 500, detail={"error": str(err)})
        status = verified.get("status")
        if status != "success":
            raise HTTPException(status_code=400, detail={"error": f"Payment not successful ({status})"})

        expected_minor, expected_currency = _expected_payment_minor_units(active)
        try:
            paid_minor = int(verified.get("amount"))
        except (TypeError, ValueError):
            paid_minor = None
        paid_currency = str(verified.get("currency") or "").upper()
        if expected_minor is None or paid_minor != expected_minor or paid_currency != expected_currency:
            raise HTTPException(
                status_code=400,
                detail={"error": "Verified payment amount or currency does not match the transaction"},
            )

        won, lost = settle_awaiting_transactions(active)
        for txn in won:
            notify(txn["buyer_id"], "payment", "Payment Received",
                   f"Payment of {txn['amount']} {txn['currency']} for \"{txn['item_title']}\" is held in escrow.")
        for txn in lost:
            refund_oversold(txn)
        if won:
            orders_service.mark_order_paid(reference=reference)
        else:
            return {
                "status": "refunded", "success": True, "refunded": True,
                "transactionId": active[0]["id"],
                "transactionIds": [t["id"] for t in active],
            }

        auth = verified.get("authorization") or {}
        if auth.get("authorization_code") and auth.get("reusable"):
            save_authorization(user["id"], auth)

        return {
            "status": "pending", "success": True,
            "transactionId": active[0]["id"], "transactionIds": [t["id"] for t in active],
            "currency": active[0]["currency"],
            "amount": sum(t["amount"] for t in active),
        }
    except PaystackError as err:
        raise HTTPException(status_code=err.status or 500, detail={"error": str(err)})


@router.get("/bank-transfer/{reference}")
def get_bank_transfer(reference: str, user: dict = Depends(require_user)):
    txn = db.get(
        "SELECT * FROM transactions WHERE paystack_reference = ? AND method = 'bank_transfer' ORDER BY created_at LIMIT 1",
        (reference,),
    )
    if not txn:
        raise HTTPException(status_code=404, detail={"error": "Bank transfer not found"})
    if txn["buyer_id"] != user["id"] and not user.get("isAdmin"):
        raise HTTPException(status_code=403, detail={"error": "Not authorized"})
    return {
        "status": txn["status"],
        "paid": txn["status"] in ("pending", "completed"),
        "bankTransfer": public_bank_transfer(txn),
    }


# ---- Transaction lifecycle ------------------------------------------------------


def expire_awaiting_payment(txn):
    if not txn or txn["status"] != "awaiting_payment":
        return False
    restore_credit(txn["buyer_id"], txn.get("credit_cents") or 0)
    db.run("UPDATE transactions SET status = 'expired', completed_at = NULL WHERE id = ?", (txn["id"],))
    notify(txn["buyer_id"], "payment", "Payment Expired",
           f"Your pending payment for \"{txn['item_title']}\" expired and was cancelled. Any store credit used has been returned.")
    return True


def _has_open_dispute(transaction_id):
    return db.get(
        "SELECT 1 FROM disputes WHERE transaction_id = ? AND status = 'open' LIMIT 1",
        (transaction_id,),
    ) is not None


def _has_open_return(txn):
    order_id = txn.get("order_id")
    if not order_id:
        return False
    return db.get(
        "SELECT 1 FROM returns WHERE order_id = ? AND status IN ('requested', 'approved') LIMIT 1",
        (order_id,),
    ) is not None


def finalize_completed(txn):
    if not txn or txn["status"] != "pending":
        return False
    if txn.get("method") == "auction":
        logger.error("Refusing to release unpaid auction transaction %s", txn["id"])
        return False
    if _has_open_dispute(txn["id"]) or _has_open_return(txn):
        logger.warning("Refusing to release escrow for %s: open dispute/return", txn["id"])
        return False
    hold_until = parse_iso(txn.get("release_available_at")) if txn.get("release_available_at") else None
    if hold_until and hold_until > utc_now():
        logger.info("Escrow hold active for %s until %s (%s)", txn["id"], txn.get("release_available_at"), txn.get("risk_hold_reason"))
        return False
    claimed = db.run(
        "UPDATE transactions SET status = 'completed', completed_at = datetime('now') "
        "WHERE id = ? AND status = 'pending'",
        (txn["id"],),
    )
    if not claimed.get("changes"):
        return False
    db.run("UPDATE items SET status = 'sold' WHERE id = ? AND quantity <= 0", (txn["item_id"],))
    log_payment_event(txn["id"], txn["buyer_id"], "escrow_released", "Payment released to seller", "info")

    amount_cents = round(convert(txn["amount"], txn.get("currency") or DEFAULT_CURRENCY, DEFAULT_CURRENCY) * 100)
    item = db.get("SELECT category FROM items WHERE id = ?", (txn["item_id"],))
    fee_rate = float(txn.get("fee_rate") or 0) or get_fee_rate_for_seller(txn["seller_id"], item)
    fee_cents = round(amount_cents * fee_rate)
    net_cents = amount_cents - fee_cents
    db.run("UPDATE transactions SET fee_amount = ?, net_amount = ?, fee_rate = ? WHERE id = ?", (fee_cents / 100, net_cents / 100, fee_rate, txn["id"]))

    get_wallet(txn["seller_id"])
    db.run(
        "UPDATE wallets SET available_cents = available_cents + ?, lifetime_cents = lifetime_cents + ?, updated_at = datetime('now') WHERE user_id = ?",
        (net_cents, net_cents, txn["seller_id"]),
    )

    if txn.get("promo_code"):
        consume_promo(txn["promo_code"])

    credit_first_purchase(txn["buyer_id"])

    notify(txn["buyer_id"], "payment", "Payment Released",
           f"Payment of {txn['amount']} {txn['currency']} for \"{txn['item_title']}\" has been released.")
    notify(txn["seller_id"], "sale", "Item Sold",
           f"\"{txn['item_title']}\" has been sold for {txn['amount']} {txn['currency']}!")

    try:
        buyer = db.get("SELECT email FROM users WHERE id = ?", (txn["buyer_id"],))
        seller = db.get("SELECT email FROM users WHERE id = ?", (txn["seller_id"],))
        if buyer and buyer.get("email"):
            send_notification_email(buyer["email"], "Your order is complete",
                                    f"Your payment of {txn['amount']} {txn['currency']} for \"{txn['item_title']}\" has been released to the seller. Thank you for shopping on TradeHub!")
        if seller and seller.get("email"):
            send_notification_email(seller["email"], "You made a sale!",
                                    f"Congratulations! \"{txn['item_title']}\" was sold for {txn['amount']} {txn['currency']}. The funds are now in your wallet.")
    except Exception:
        pass
    if txn.get("order_id"):
        orders_service.sync_order_payment_state(txn["order_id"])
    return True


def refund_gateway_cents(txn):
    """Cash amount (excluding store credit) to return through Paystack for this line.

    The order's shipping + tax are added once, when the last line of a multi-item
    order is refunded, so a full refund returns exactly what was charged.
    """
    line_cash = max(0, round(txn["amount"] * 100) - (txn.get("credit_cents") or 0))
    order_id = txn.get("order_id")
    if not order_id:
        return line_cash
    order = db.get("SELECT * FROM orders WHERE id = ?", (order_id,))
    if not order:
        return line_cash
    siblings = db.all(
        "SELECT id, amount, credit_cents, status FROM transactions WHERE order_id = ?",
        (order_id,),
    )
    remaining_cash = sum(
        max(0, round(s["amount"] * 100) - (s.get("credit_cents") or 0))
        for s in siblings
        if s["id"] != txn["id"] and s["status"] != "refunded"
    )
    if remaining_cash > 0:
        return line_cash
    line_total_cents = sum(round(s["amount"] * 100) for s in siblings)
    extras = max(0, int(order["total_cents"] or 0) - line_total_cents)
    return line_cash + extras


def refund_txn(txn, opts=None):
    opts = opts or {}
    if not txn or txn["status"] == "refunded":
        return False

    credit_cents = txn.get("credit_cents") or 0
    was_completed = txn["status"] == "completed"
    currency = txn.get("currency") or DEFAULT_CURRENCY
    gateway_cents = 0

    if not opts.get("skip_gateway") and txn.get("paystack_reference") \
            and not str(txn["paystack_reference"]).startswith("demo_") and is_paystack_configured():
        gateway_cents = refund_gateway_cents(txn)
        amount_minor = to_minor_units(gateway_cents / 100, currency)
        if amount_minor > 0:
            try:
                paystack.refund(
                    txn["paystack_reference"],
                    amount_minor=amount_minor,
                    currency=currency,
                )
            except Exception as err:
                logger.error("Paystack refund failed for %s: %s", txn["id"], err)
                log_payment_event(txn["id"], txn["buyer_id"], "refund_gateway_error", str(err), "error")
                raise

    with db.transaction():
        fresh = db.get("SELECT status FROM transactions WHERE id = ?", (txn["id"],))
        if not fresh or fresh["status"] == "refunded":
            return False
        claim = db.run(
            "UPDATE transactions SET status = 'refunded' WHERE id = ? AND status != 'refunded'",
            (txn["id"],),
        )
        if not claim.get("changes"):
            return False

        if credit_cents > 0:
            restore_credit(txn["buyer_id"], credit_cents)
        elif txn["method"] in ("credit", "gift_card"):
            credit_cents = round(txn["amount"] * 100)
            restore_credit(txn["buyer_id"], credit_cents)

        if was_completed:
            w = db.get("SELECT * FROM wallets WHERE user_id = ?", (txn["seller_id"],))
            if w and (w["lifetime_cents"] > 0 or w["available_cents"] > 0):
                amount_cents = round(convert(txn["amount"], currency, DEFAULT_CURRENCY) * 100)
                item = db.get("SELECT category FROM items WHERE id = ?", (txn["item_id"],))
                fee_rate = float(txn.get("fee_rate") or 0) or get_fee_rate_for_seller(txn["seller_id"], item)
                fee_cents = round(amount_cents * fee_rate)
                net_cents = amount_cents - fee_cents
                available = max(0, w["available_cents"] - net_cents)
                lifetime = max(0, w["lifetime_cents"] - net_cents)
                db.run(
                    "UPDATE wallets SET available_cents = ?, lifetime_cents = ?, updated_at = datetime('now') WHERE user_id = ?",
                    (available, lifetime, txn["seller_id"]),
                )
            if txn.get("promo_code"):
                release_promo(txn["promo_code"])

        db.run(
            "UPDATE transactions SET status = 'refunded', completed_at = NULL, refunded_cents = ? WHERE id = ?",
            (credit_cents + gateway_cents, txn["id"]),
        )
        if not opts.get("keep_item_sold"):
            restore_item_stock(txn["item_id"], txn.get("variant_option_id"), txn.get("quantity") or 1)
            db.run("UPDATE items SET status = 'active' WHERE id = ?", (txn["item_id"],))
        log_payment_event(
            txn["id"], txn["buyer_id"], "refund_completed", "Transaction refunded", "info",
            {"creditCents": credit_cents, "gatewayCents": gateway_cents, "reason": opts.get("reason", "")},
        )

    return True


def settle_awaiting_transactions(txns):
    """Move awaiting_payment transactions to pending while atomically claiming
    each listing. When two buyers pay for the same item, only the first claim
    wins; the rest are returned as losers to be refunded instead of being
    marked pending, which would let the seller be paid twice."""
    won, lost = [], []
    for txn in txns:
        claim = db.run(
            "UPDATE transactions SET status = 'pending' WHERE id = ? AND status = 'awaiting_payment'",
            (txn["id"],),
        )
        if not claim.get("changes"):
            continue
        if reserve_item(txn["item_id"], txn.get("variant_option_id"), txn.get("quantity") or 1):
            won.append(txn)
        else:
            db.run("UPDATE transactions SET status = 'awaiting_payment' WHERE id = ?", (txn["id"],))
            lost.append(txn)
    return won, lost


def refund_oversold(txn):
    try:
        refund_txn(txn, {"keep_item_sold": True, "reason": "Item was sold to another buyer"})
    except Exception as err:
        logger.error("Oversold refund failed for %s: %s", txn["id"], err)
        log_payment_event(txn["id"], txn["buyer_id"], "oversold_refund_failed", str(err), "error")
        return False
    notify(
        txn["buyer_id"],
        "payment",
        "Payment Refunded",
        f"\"{txn['item_title']}\" was sold to another buyer, so your payment has been refunded.",
    )
    return True


# ---- Transactions list / receipts -----------------------------------------------


@router.post("/confirm/{txn_id}")
def confirm_payment(txn_id: str, user: dict = Depends(require_user)):
    txn = db.get("SELECT * FROM transactions WHERE id = ?", (txn_id,))
    if not txn:
        raise HTTPException(status_code=404, detail={"error": "Transaction not found"})
    if txn["buyer_id"] != user["id"] and not user.get("isAdmin"):
        raise HTTPException(status_code=403, detail={"error": "Not authorized"})
    if txn["status"] != "pending":
        raise HTTPException(status_code=400, detail={"error": "Payment is not in escrow"})
    if not finalize_completed(txn):
        raise HTTPException(
            status_code=409,
            detail={"error": "Escrow cannot be released while a dispute or return is open"},
        )
    return {"success": True}


@router.get("/transactions")
def list_transactions(user: dict = Depends(require_user), filter: str = "all"):
    flt = filter or "all"
    if flt == "received":
        query = "SELECT * FROM transactions WHERE seller_id = ?"
        params = (user["id"],)
    elif flt == "sent":
        query = "SELECT * FROM transactions WHERE buyer_id = ?"
        params = (user["id"],)
    else:
        query = "SELECT * FROM transactions WHERE (buyer_id = ? OR seller_id = ?)"
        params = (user["id"], user["id"])
    query += " ORDER BY created_at DESC"
    return {"transactions": db.all(query, params)}


@router.get("/transactions/{txn_id}")
def get_receipt(txn_id: str, user: dict = Depends(require_user)):
    txn = db.get("SELECT * FROM transactions WHERE id = ?", (txn_id,))
    if not txn:
        raise HTTPException(status_code=404, detail={"error": "Transaction not found"})
    if txn["buyer_id"] != user["id"] and txn["seller_id"] != user["id"] and not user.get("isAdmin"):
        raise HTTPException(status_code=403, detail={"error": "Not authorized"})
    item = db.get("SELECT * FROM items WHERE id = ?", (txn["item_id"],)) or None
    buyer = db.get("SELECT id, name, email, avatar, rating, review_count FROM users WHERE id = ?", (txn["buyer_id"],)) or None
    seller = db.get("SELECT id, name, email, avatar, rating, review_count FROM users WHERE id = ?", (txn["seller_id"],)) or None
    return {"receipt": {**txn, "item": item, "buyer": buyer, "seller": seller}}


@router.post("/transactions/{txn_id}/confirm-receipt")
def confirm_receipt(txn_id: str, user: dict = Depends(require_user)):
    txn = db.get("SELECT * FROM transactions WHERE id = ?", (txn_id,))
    if not txn:
        raise HTTPException(status_code=404, detail={"error": "Transaction not found"})
    if txn["buyer_id"] != user["id"]:
        raise HTTPException(status_code=403, detail={"error": "Only the buyer can confirm receipt"})
    if txn["status"] != "pending":
        raise HTTPException(status_code=400, detail={"error": "Payment is not in escrow"})
    if not finalize_completed(txn):
        raise HTTPException(
            status_code=409,
            detail={"error": "Escrow cannot be released while a dispute or return is open"},
        )
    return {"success": True}


@router.post("/refund/{txn_id}")
def refund_payment(txn_id: str, user: dict = Depends(require_user)):
    txn = db.get("SELECT * FROM transactions WHERE id = ?", (txn_id,))
    if not txn:
        raise HTTPException(status_code=404, detail={"error": "Transaction not found"})
    is_admin = bool(user.get("isAdmin"))
    is_seller = txn["seller_id"] == user["id"]
    is_buyer = txn["buyer_id"] == user["id"]
    if not (is_admin or is_seller or is_buyer):
        raise HTTPException(status_code=403, detail={"error": "Not authorized"})
    if txn["status"] not in ("pending", "awaiting_payment", "completed"):
        raise HTTPException(status_code=400, detail={"error": "This transaction cannot be refunded"})
    if is_buyer and not (is_seller or is_admin) and txn["status"] == "completed":
        raise HTTPException(
            status_code=403,
            detail={"error": "Completed payments can only be refunded by the seller or an admin"},
        )
    try:
        refunded = refund_txn(txn)
    except PaystackError as err:
        raise HTTPException(status_code=err.status or 500, detail={"error": str(err)})
    if refunded:
        notify(txn["buyer_id"], "system", "Payment Refunded", f"Payment for \"{txn['item_title']}\" has been refunded.")
    return {"success": True}


@router.post("/admin/fund-confirmed/{txn_id}")
def admin_fund_confirmed(txn_id: str, user: dict = Depends(require_admin)):
    txn = db.get("SELECT * FROM transactions WHERE id = ?", (txn_id,))
    if not txn:
        raise HTTPException(status_code=404, detail={"error": "Transaction not found"})
    if txn["status"] != "awaiting_payment":
        raise HTTPException(status_code=400, detail={"error": "Transaction is not awaiting payment"})
    claim = db.run(
        "UPDATE transactions SET status = 'pending' WHERE id = ? AND status = 'awaiting_payment'",
        (txn["id"],),
    )
    if not claim.get("changes"):
        raise HTTPException(status_code=400, detail={"error": "Transaction is not awaiting payment"})
    if not reserve_item(txn["item_id"], txn.get("variant_option_id"), txn.get("quantity") or 1):
        db.run("UPDATE transactions SET status = 'awaiting_payment' WHERE id = ?", (txn["id"],))
        refund_oversold(txn)
        raise HTTPException(status_code=409, detail={"error": "Item was already sold; the payment has been refunded"})
    orders_service.mark_order_paid(
        order_id=txn.get("order_id"), reference=txn.get("paystack_reference")
    )
    notify(txn["buyer_id"], "payment", "Payment Received",
           f"We received your {txn['method']} payment for \"{txn['item_title']}\". It is now held in escrow.")
    return {"success": True}


# ---- Seller analytics ------------------------------------------------------------


@router.get("/analytics/seller")
def seller_analytics(user: dict = Depends(require_user)):
    uid = user["id"]
    per_item = db.all(
        """
        SELECT i.id, i.title, i.views, i.favorites, i.status, i.created_at,
          (SELECT url FROM item_images WHERE item_id = i.id ORDER BY sort_order LIMIT 1) AS image,
          COALESCE(SUM(CASE WHEN t.status = 'completed' THEN 1 ELSE 0 END), 0) AS sold_count,
          COALESCE(SUM(CASE WHEN t.status = 'completed' THEN t.net_amount ELSE 0 END), 0) AS revenue,
          MAX(CASE WHEN t.status = 'completed' THEN t.completed_at END) AS last_sale,
          (SELECT COUNT(*) FROM offers o WHERE o.item_id = i.id) AS offer_count
        FROM items i
        LEFT JOIN transactions t ON t.item_id = i.id AND t.seller_id = i.seller_id
        WHERE i.seller_id = ?
        GROUP BY i.id
        ORDER BY i.created_at DESC
        """,
        (uid,),
    )
    totals = db.get(
        """
        SELECT
          COALESCE(SUM(views), 0) AS views,
          COALESCE(SUM(favorites), 0) AS favorites,
          COUNT(*) AS listings,
          SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active,
          (SELECT COUNT(*) FROM offers o WHERE o.seller_id = ?) AS offers
        FROM items WHERE seller_id = ?
        """,
        (uid, uid),
    )
    sales = db.all(
        """
        SELECT t.*, u.name AS buyer_name, o.fulfillment_method,
          (SELECT s.status FROM shipments s
           WHERE s.order_id = o.id AND s.seller_id = t.seller_id
           ORDER BY s.created_at DESC LIMIT 1) AS shipment_status
        FROM transactions t
        LEFT JOIN users u ON u.id = t.buyer_id
        LEFT JOIN orders o ON o.id = t.order_id
        WHERE t.seller_id = ? AND t.status = 'completed'
        ORDER BY t.completed_at DESC LIMIT 20
        """,
        (uid,),
    )
    revenue_totals = db.get(
        """
        SELECT
          COALESCE(SUM(CASE WHEN status = 'completed' THEN net_amount ELSE 0 END), 0) AS completed,
          COALESCE(SUM(CASE WHEN status IN ('pending','awaiting_payment') THEN net_amount ELSE 0 END), 0) AS pending,
          COUNT(CASE WHEN status = 'completed' THEN 1 END) AS sold
        FROM transactions WHERE seller_id = ?
        """,
        (uid,),
    )
    fulfillment = db.get(
        """
        SELECT
          COUNT(DISTINCT CASE WHEN oi.status IN ('pending', 'processing') THEN o.id END) AS to_ship,
          COUNT(DISTINCT CASE WHEN s.status = 'shipped' THEN s.id END) AS shipped,
          COUNT(DISTINCT CASE WHEN s.status = 'in_transit' THEN s.id END) AS in_transit,
          COUNT(DISTINCT CASE WHEN s.status = 'delivered' THEN s.id END) AS delivered,
          COUNT(DISTINCT CASE WHEN o.fulfillment_method = 'pickup' THEN o.id END) AS pickup,
          COUNT(DISTINCT CASE WHEN o.fulfillment_method = 'shipping' THEN o.id END) AS shipping
        FROM order_items oi
        JOIN orders o ON o.id = oi.order_id
        LEFT JOIN shipments s ON s.order_id = o.id AND s.seller_id = oi.seller_id
        WHERE oi.seller_id = ?
        """,
        (uid,),
    ) or {}
    revenue_by_day = db.all(
        """
        SELECT date(completed_at) AS day,
          COALESCE(SUM(net_amount), 0) AS revenue, COUNT(*) AS sales
        FROM transactions
        WHERE seller_id = ? AND status = 'completed' AND completed_at IS NOT NULL
        GROUP BY date(completed_at)
        ORDER BY day DESC LIMIT 14
        """,
        (uid,),
    )
    return {
        "perItem": per_item,
        "totals": {
            "views": totals["views"] if totals else 0,
            "favorites": totals["favorites"] if totals else 0,
            "listings": totals["listings"] if totals else 0,
            "active": totals["active"] if totals else 0,
            "offers": totals["offers"] if totals else 0,
            "conversion": round(
                ((revenue_totals["sold"] or 0) / totals["listings"] * 100) if totals and totals["listings"] else 0,
                1,
            ),
        },
        "revenue": {
            "completed": revenue_totals["completed"] if revenue_totals else 0,
            "pending": revenue_totals["pending"] if revenue_totals else 0,
            "sold": revenue_totals["sold"] if revenue_totals else 0,
            "byDay": revenue_by_day,
        },
        "fulfillment": {
            "toShip": fulfillment.get("to_ship") or 0,
            "shipped": fulfillment.get("shipped") or 0,
            "inTransit": fulfillment.get("in_transit") or 0,
            "delivered": fulfillment.get("delivered") or 0,
            "pickup": fulfillment.get("pickup") or 0,
            "shipping": fulfillment.get("shipping") or 0,
        },
        "sales": sales,
    }


def _bank_transfer_expires():
    return config.PAYSTACK_BANK_TRANSFER_EXPIRES_AT or None


def _paystack_callback_url():
    return config.PAYSTACK_CALLBACK_URL or None