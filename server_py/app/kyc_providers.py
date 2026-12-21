import hashlib
import hmac
import logging

import httpx

from . import config

logger = logging.getLogger("tradehub")


class KycProviderError(Exception):
    pass


class SmileIdentityProvider:
    name = "smile_id"

    def configured(self):
        return bool(config.SMILE_ID_PARTNER_ID and config.SMILE_ID_API_KEY)

    def submit(self, *, user_id, id_type, id_number, id_image_url, selfie_url=None):
        if not self.configured():
            raise KycProviderError("Smile Identity is not configured")
        reference = f"smile_{user_id}_{id_number[-6:]}"
        payload = {
            "user_id": user_id,
            "job_id": reference,
            "job_type": 2 if selfie_url else 1,
            "partner_id": config.SMILE_ID_PARTNER_ID,
            "id_type": id_type,
            "id_number": id_number,
            "id_image_url": id_image_url,
            "selfie_image_url": selfie_url,
            "callback_url": config.SMILE_ID_CALLBACK_URL,
        }
        response = httpx.post(
            "https://api.smileidentity.com/v1/job",
            json=payload,
            headers={"Authorization": f"Bearer {config.SMILE_ID_API_KEY}"},
            timeout=20,
        )
        if response.status_code >= 400:
            raise KycProviderError(f"Smile Identity submission failed ({response.status_code})")
        data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        return {
            "provider": self.name,
            "reference": data.get("job_id") or reference,
            "status": str(data.get("status") or "pending").lower(),
            "sessionUrl": data.get("webhook_url") or data.get("url") or "",
        }

    def verify_webhook(self, payload: bytes, signature: str):
        if not config.SMILE_ID_API_KEY or not signature:
            return False
        digest = hmac.new(config.SMILE_ID_API_KEY.encode("utf-8"), payload, hashlib.sha512).hexdigest()
        return hmac.compare_digest(digest, signature)


class DojahProvider:
    name = "dojah"

    def configured(self):
        return bool(config.DOJAH_APP_ID and config.DOJAH_API_KEY)

    def submit(self, *, user_id, id_type, id_number, id_image_url, selfie_url=None):
        if not self.configured():
            raise KycProviderError("Dojah is not configured")
        reference = f"dojah_{user_id}_{id_number[-6:]}"
        payload = {
            "reference": reference,
            "type": id_type,
            "id_number": id_number,
            "document_url": id_image_url,
            "selfie_url": selfie_url,
            "callback_url": config.SMILE_ID_CALLBACK_URL,
        }
        response = httpx.post(
            f"{config.DOJAH_BASE_URL}/v1/kyc/verify",
            json=payload,
            headers={"AppId": config.DOJAH_APP_ID, "Authorization": f"Bearer {config.DOJAH_API_KEY}"},
            timeout=20,
        )
        if response.status_code >= 400:
            raise KycProviderError(f"Dojah submission failed ({response.status_code})")
        data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        return {
            "provider": self.name,
            "reference": data.get("reference") or reference,
            "status": str(data.get("status") or "pending").lower(),
            "sessionUrl": data.get("url") or "",
        }

    def verify_webhook(self, payload: bytes, signature: str):
        if not config.DOJAH_API_KEY or not signature:
            return False
        digest = hmac.new(config.DOJAH_API_KEY.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(digest, signature)


smile_id = SmileIdentityProvider()
dojah = DojahProvider()
PROVIDERS = {smile_id.name: smile_id, dojah.name: dojah}


def provider_for(preference=None):
    preference = str(preference or getattr(config, "KYC_PROVIDER", "auto") or "auto").lower()
    if preference in PROVIDERS:
        return PROVIDERS[preference] if PROVIDERS[preference].configured() else None
    if preference != "auto":
        return None
    for provider in PROVIDERS.values():
        if provider.configured():
            return provider
    return None
