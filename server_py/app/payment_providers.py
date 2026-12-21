import hashlib
import hmac
import logging

import httpx

from . import config

logger = logging.getLogger("tradehub")


class ProviderError(Exception):
    def __init__(self, message, status=502, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload


def _json_or_text(res):
    try:
        return res.json()
    except Exception:
        return {"message": res.text}


class FlutterwaveProvider:
    name = "flutterwave"

    def configured(self):
        return bool(config.FLUTTERWAVE_SECRET_KEY)

    def _headers(self):
        return {"Authorization": f"Bearer {config.FLUTTERWAVE_SECRET_KEY}", "Content-Type": "application/json"}

    def initialize(self, *, amount, currency, email, reference, redirect_url=None, payment_options=None, meta=None, customer=None):
        if not self.configured():
            raise ProviderError("Flutterwave is not configured", 503)
        body = {
            "tx_ref": reference,
            "amount": amount,
            "currency": str(currency).upper(),
            "redirect_url": redirect_url or config.PAYSTACK_CALLBACK_URL or config.APP_URL,
            "payment_options": payment_options or "card,banktransfer,ussd,mobilemoney",
            "customer": customer or {"email": email},
            "meta": meta or {},
            "customizations": {"title": "TradeHub", "description": "TradeHub checkout"},
        }
        res = httpx.post(f"{config.FLUTTERWAVE_BASE_URL}/payments", json=body, headers=self._headers(), timeout=20)
        data = _json_or_text(res)
        if res.status_code >= 400 or data.get("status") != "success":
            raise ProviderError((data.get("message") if isinstance(data, dict) else None) or "Flutterwave init failed", res.status_code, data)
        link = ((data.get("data") or {}).get("link"))
        return {"authorization_url": link, "reference": reference, "provider": self.name, "raw": data}

    def verify(self, reference):
        if not self.configured():
            raise ProviderError("Flutterwave is not configured", 503)
        res = httpx.get(f"{config.FLUTTERWAVE_BASE_URL}/transactions/verify_by_reference?tx_ref={reference}", headers=self._headers(), timeout=20)
        data = _json_or_text(res)
        if res.status_code >= 400:
            raise ProviderError((data.get("message") if isinstance(data, dict) else None) or "Flutterwave verify failed", res.status_code, data)
        return data.get("data") or data

    def verify_webhook(self, payload: bytes, signature: str):
        secret = config.FLUTTERWAVE_WEBHOOK_SECRET
        if not secret or not signature:
            return False
        return hmac.compare_digest(signature.strip(), secret.strip())


class FincraProvider:
    name = "fincra"

    def configured(self):
        return bool(config.FINCRA_SECRET_KEY)

    def _headers(self):
        return {"api-key": config.FINCRA_SECRET_KEY, "Content-Type": "application/json"}

    def initialize(self, *, amount, currency, email, reference, redirect_url=None, payment_options=None, meta=None, customer=None):
        if not self.configured():
            raise ProviderError("Fincra is not configured", 503)
        body = {
            "amount": amount,
            "currency": str(currency).upper(),
            "customer": {"email": email, **(customer or {})},
            "reference": reference,
            "redirectUrl": redirect_url or config.PAYSTACK_CALLBACK_URL or config.APP_URL,
            "paymentMethods": payment_options or ["card", "bank_transfer", "mobile_money"],
            "metadata": meta or {},
        }
        res = httpx.post(f"{config.FINCRA_BASE_URL}/checkout/payments", json=body, headers=self._headers(), timeout=20)
        data = _json_or_text(res)
        if res.status_code >= 400 or not (data.get("success") or data.get("status") is True):
            raise ProviderError((data.get("message") if isinstance(data, dict) else None) or "Fincra init failed", res.status_code, data)
        d = data.get("data") or {}
        return {"authorization_url": d.get("link") or d.get("checkoutUrl") or d.get("paymentLink"), "reference": reference, "provider": self.name, "raw": data}

    def verify(self, reference):
        if not self.configured():
            raise ProviderError("Fincra is not configured", 503)
        res = httpx.get(f"{config.FINCRA_BASE_URL}/checkout/payments/merchant-reference/{reference}", headers=self._headers(), timeout=20)
        data = _json_or_text(res)
        if res.status_code >= 400:
            raise ProviderError((data.get("message") if isinstance(data, dict) else None) or "Fincra verify failed", res.status_code, data)
        return data.get("data") or data

    def verify_webhook(self, payload: bytes, signature: str):
        secret = config.FINCRA_WEBHOOK_SECRET
        if not secret or not signature:
            return False
        digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha512).hexdigest()
        return hmac.compare_digest(digest, signature)


flutterwave = FlutterwaveProvider()
fincra = FincraProvider()


def provider_for(method, currency=None, country=None):
    method = str(method or '').lower()
    country = str(country or '').upper()
    mobile_money_countries = {"KE", "GH", "UG", "TZ", "RW", "CI", "SN", "CM", "ZM"}
    if method in ("mobile_money", "mpesa", "momo", "ussd_local") or country in mobile_money_countries:
        providers = {"flutterwave": flutterwave, "fincra": fincra}
        preferred = str(getattr(config, "PAYMENT_MOBILE_MONEY_PROVIDER", "auto") or "auto").lower()
        if preferred in providers and providers[preferred].configured():
            return providers[preferred]
        if preferred != "auto":
            return None
        for provider in providers.values():
            if provider.configured():
                return provider
    return None
