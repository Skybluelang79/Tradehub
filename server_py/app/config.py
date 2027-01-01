import os
import secrets
import warnings
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")
load_dotenv(BASE_DIR.parent / "server" / ".env")


def _env(name, default=""):
    value = os.environ.get(name)
    if value:
        return value
    if os.environ.get("NODE_ENV") == "production":
        raise RuntimeError(f"Missing required environment variable: {name}")
    return default


def _secret(name):
    """Resolve a secret without ever falling back to a checked-in literal.

    A published default secret is a public key: anyone who reaches a
    deployment that forgot to set NODE_ENV (or the variable itself) could
    forge tokens. A random development value stays convenient locally while
    being useless to an attacker.
    """
    value = os.environ.get(name)
    if value:
        return value
    if os.environ.get("NODE_ENV") == "production":
        raise RuntimeError(
            f"Missing required secret {name}. Set it in the host environment."
        )
    warnings.warn(
        f"{name} is not set; using a random development-only value. "
        "Tokens will not survive a server restart.",
        stacklevel=2,
    )
    return secrets.token_hex(32)


JWT_SECRET = _secret("JWT_SECRET")
REFRESH_SECRET = _secret("REFRESH_SECRET")
DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
DB_BACKEND = "postgres" if DATABASE_URL.startswith(("postgresql://", "postgresql+", "postgres+")) else "sqlite"
DB_PATH = (
    _env("DB_PATH", str(BASE_DIR.parent / "server" / "tradehub.db"))
    if DB_BACKEND == "sqlite"
    else (os.environ.get("DB_PATH") or str(BASE_DIR.parent / "server" / "tradehub.db"))
)


def alembic_database_url():
    if DB_BACKEND == "postgres":
        if DATABASE_URL.startswith("postgresql://"):
            return DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)
        return DATABASE_URL
    return "sqlite:///" + Path(DB_PATH).resolve().as_posix()
UPLOADS_DIR = os.environ.get(
    "UPLOADS_DIR", str(BASE_DIR.parent / "server" / "uploads")
)
UPLOAD_IMAGE_MAX_MB = float(os.environ.get("UPLOAD_IMAGE_MAX_MB", "5"))
UPLOAD_VIDEO_MAX_MB = float(os.environ.get("UPLOAD_VIDEO_MAX_MB", "20"))
UPLOAD_AUDIO_MAX_MB = float(os.environ.get("UPLOAD_AUDIO_MAX_MB", "10"))
UPLOAD_DOC_MAX_MB = float(os.environ.get("UPLOAD_DOC_MAX_MB", "20"))
UPLOAD_ARCHIVE_MAX_MB = float(os.environ.get("UPLOAD_ARCHIVE_MAX_MB", "20"))
S3_BUCKET = os.environ.get("S3_BUCKET", "")
STORAGE_BACKEND = os.environ.get("STORAGE_BACKEND", "").strip().lower() or ("s3" if S3_BUCKET else "local")
S3_REGION = (
    os.environ.get("S3_REGION")
    or os.environ.get("AWS_DEFAULT_REGION")
    or os.environ.get("AWS_REGION")
    or "us-east-1"
)
S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL", "")
S3_PUBLIC_URL = os.environ.get("S3_PUBLIC_URL", "")
S3_ACCESS_KEY_ID = os.environ.get("S3_ACCESS_KEY_ID") or os.environ.get("AWS_ACCESS_KEY_ID", "")
S3_SECRET_ACCESS_KEY = os.environ.get("S3_SECRET_ACCESS_KEY") or os.environ.get("AWS_SECRET_ACCESS_KEY", "")
S3_PREFIX = os.environ.get("S3_PREFIX", "uploads").strip("/")

AZURE_DOC_INTELLIGENCE_ENDPOINT = os.environ.get("AZURE_DOC_INTELLIGENCE_ENDPOINT", "")
AZURE_DOC_INTELLIGENCE_KEY = os.environ.get("AZURE_DOC_INTELLIGENCE_KEY", "")
AZURE_FACE_ENDPOINT = os.environ.get("AZURE_FACE_ENDPOINT", "")
AZURE_FACE_KEY = os.environ.get("AZURE_FACE_KEY", "")
VERIFY_AUTO_APPROVE_MIN_CONFIDENCE = float(os.environ.get("VERIFY_AUTO_APPROVE_MIN_CONFIDENCE", "0.85"))

IS_PRODUCTION = os.environ.get("NODE_ENV") == "production"
# Dev-only conveniences (returning OTP / verification / reset tokens in API
# responses) stay off unless explicitly opted in. Being "not production" is not
# enough, so a misconfigured deployment cannot leak account-takeover tokens.
ALLOW_DEV_TOKENS = os.environ.get("ALLOW_DEV_TOKENS", "false").lower() == "true"

PAYSTACK_SECRET_KEY = os.environ.get("PAYSTACK_SECRET_KEY", "")
if "placeholder" in PAYSTACK_SECRET_KEY:
    PAYSTACK_SECRET_KEY = ""
PAYSTACK_PUBLIC_KEY = os.environ.get("PAYSTACK_PUBLIC_KEY", "")
PAYSTACK_CURRENCY = os.environ.get("PAYSTACK_CURRENCY", "NGN")
PAYSTACK_CALLBACK_URL = os.environ.get("PAYSTACK_CALLBACK_URL", "")
PAYSTACK_WEBHOOK_SECRET = os.environ.get("PAYSTACK_WEBHOOK_SECRET", "")
PAYSTACK_BANK_TRANSFER_ENABLED = os.environ.get("PAYSTACK_BANK_TRANSFER_ENABLED", "true") != "false"
PAYSTACK_BANK_TRANSFER_EXPIRES_AT = os.environ.get("PAYSTACK_BANK_TRANSFER_EXPIRES_AT", "")
PAYSTACK_BANK_COUNTRY = os.environ.get("PAYSTACK_BANK_COUNTRY", "nigeria")
PAYSTACK_SETTLEMENT_CURRENCY = os.environ.get("PAYSTACK_SETTLEMENT_CURRENCY", "")
PAYSTACK_USD_SETTLEMENT_ENABLED = os.environ.get("PAYSTACK_USD_SETTLEMENT_ENABLED", "false").lower() == "true" or PAYSTACK_SETTLEMENT_CURRENCY.upper() == "USD"
PAYSTACK_3DS_ENABLED = os.environ.get("PAYSTACK_3DS_ENABLED", "true").lower() != "false"
PAYSTACK_3DS_MIN_CENTS_USD = int(os.environ.get("PAYSTACK_3DS_MIN_CENTS_USD", "10000"))
KYC_GATE_ENABLED = os.environ.get("KYC_GATE_ENABLED", "true").lower() != "false"
KYC_GATE_MIN_CENTS_USD = int(os.environ.get("KYC_GATE_MIN_CENTS_USD", "100000"))
FIRST_TIME_INTERNATIONAL_HOLD_HOURS = int(os.environ.get("FIRST_TIME_INTERNATIONAL_HOLD_HOURS", "48"))
PAYMENT_MOBILE_MONEY_PROVIDER = os.environ.get("PAYMENT_MOBILE_MONEY_PROVIDER", "auto").lower()
KYC_PROVIDER = os.environ.get("KYC_PROVIDER", "auto").lower()
PAYSTACK_INTERNATIONAL_CARD_SURCHARGE_PERCENT = float(os.environ.get("PAYSTACK_INTERNATIONAL_CARD_SURCHARGE_PERCENT", "3.9"))
PAYSTACK_LOCAL_CARD_FEE_PERCENT = float(os.environ.get("PAYSTACK_LOCAL_CARD_FEE_PERCENT", "1.5"))
PAYSTACK_LOCAL_CARD_FEE_CAP_NGN = float(os.environ.get("PAYSTACK_LOCAL_CARD_FEE_CAP_NGN", "2000"))
PAYSTACK_TRANSFER_FEE_PERCENT = float(os.environ.get("PAYSTACK_TRANSFER_FEE_PERCENT", "1.5"))
PAYSTACK_TRANSFER_FEE_CAP_NGN = float(os.environ.get("PAYSTACK_TRANSFER_FEE_CAP_NGN", "100"))
FX_SPREAD_PERCENT = float(os.environ.get("FX_SPREAD_PERCENT", "2.0"))
INTERNATIONAL_DIGITAL_HOLD_HOURS = int(os.environ.get("INTERNATIONAL_DIGITAL_HOLD_HOURS", "48"))
GIFT_CARD_CATEGORIES = [s.strip().lower() for s in os.environ.get("GIFT_CARD_CATEGORIES", "gift_card,gift_cards,gift card,gift cards,giftcard,giftcards,digital_gift_card").split(",") if s.strip()]

FLUTTERWAVE_SECRET_KEY = os.environ.get("FLUTTERWAVE_SECRET_KEY", "")
FLUTTERWAVE_PUBLIC_KEY = os.environ.get("FLUTTERWAVE_PUBLIC_KEY", "")
FLUTTERWAVE_WEBHOOK_SECRET = os.environ.get("FLUTTERWAVE_WEBHOOK_SECRET", "")
FLUTTERWAVE_BASE_URL = os.environ.get("FLUTTERWAVE_BASE_URL", "https://api.flutterwave.com/v3")

FINCRA_SECRET_KEY = os.environ.get("FINCRA_SECRET_KEY", "")
FINCRA_PUBLIC_KEY = os.environ.get("FINCRA_PUBLIC_KEY", "")
FINCRA_WEBHOOK_SECRET = os.environ.get("FINCRA_WEBHOOK_SECRET", "")
FINCRA_BASE_URL = os.environ.get("FINCRA_BASE_URL", "https://api.fincra.com")

SMILE_ID_PARTNER_ID = os.environ.get("SMILE_ID_PARTNER_ID", "")
SMILE_ID_API_KEY = os.environ.get("SMILE_ID_API_KEY", "")
SMILE_ID_CALLBACK_URL = os.environ.get("SMILE_ID_CALLBACK_URL", "")
DOJAH_APP_ID = os.environ.get("DOJAH_APP_ID", "")
DOJAH_API_KEY = os.environ.get("DOJAH_API_KEY", "")
DOJAH_BASE_URL = os.environ.get("DOJAH_BASE_URL", "https://api.dojah.io")

INSTANT_PAYOUT_FEE_PERCENT = float(os.environ.get("INSTANT_PAYOUT_FEE_PERCENT", "1.5"))
BOOST_PRICE_CENTS_USD = int(os.environ.get("BOOST_PRICE_CENTS_USD", "200"))
BOOST_DURATION_HOURS = int(os.environ.get("BOOST_DURATION_HOURS", "24"))
KYC_BADGE_FEE_CENTS_USD = int(os.environ.get("KYC_BADGE_FEE_CENTS_USD", "500"))
DEMO_MODE = os.environ.get("DEMO_MODE", "false").lower() == "true"

APP_URL = os.environ.get("APP_URL", "http://localhost:5173")
# A published default (e.g. "admin123") is a public password: any deployment
# that forgot to set it would expose the admin panel. Use a random dev-only
# value instead and require an explicit secret in production.
ADMIN_PASSWORD = _secret("ADMIN_PASSWORD")

# Admin 2FA is on in production by default (the first login walks the admin
# through enrollment), while dev/test keeps the password-only path so existing
# suites and local demos keep working. Users can opt in from their profile, and
# REQUIRE_USER_2FA turns enrollment into a gate for every account.
ADMIN_2FA_REQUIRED = os.environ.get(
    "ADMIN_2FA_REQUIRED", "true" if IS_PRODUCTION else "false"
).lower() == "true"
REQUIRE_USER_2FA = os.environ.get("REQUIRE_USER_2FA", "false").lower() == "true"

OTP_PEPPER = os.environ.get("OTP_PEPPER", "")
SMS_API_KEY = os.environ.get("SMS_API_KEY", "")
SMS_SENDER = os.environ.get("SMS_SENDER", "TradeHub")

WEBAUTHN_RP_NAME = os.environ.get("WEBAUTHN_RP_NAME", "TradeHub")
WEBAUTHN_RP_ID = os.environ.get("WEBAUTHN_RP_ID", "")
WEBAUTHN_ORIGINS = os.environ.get("WEBAUTHN_ORIGINS", "")

FIREBASE_PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID", "")
FIREBASE_CLIENT_EMAIL = os.environ.get("FIREBASE_CLIENT_EMAIL", "")
FIREBASE_PRIVATE_KEY = os.environ.get("FIREBASE_PRIVATE_KEY", "")
FIREBASE_SERVICE_ACCOUNT = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "")
FIREBASE_STORAGE = os.environ.get("FIREBASE_STORAGE", "false").lower() == "true"
FIREBASE_STORAGE_BUCKET = os.environ.get("FIREBASE_STORAGE_BUCKET", "")

# Social login
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
FACEBOOK_APP_ID = os.environ.get("FACEBOOK_APP_ID", "")
FACEBOOK_APP_SECRET = os.environ.get("FACEBOOK_APP_SECRET", "")

USE_BLOB = (
    os.environ.get("NETLIFY") == "true"
    or os.environ.get("DB_BLOB") == "true"
    or bool(os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))
)

AUTO_RELEASE_DAYS = int(os.environ.get("AUTO_RELEASE_DAYS", "7"))
ABANDON_PAYMENT_HOURS = int(os.environ.get("ABANDON_PAYMENT_HOURS", "24"))
RUN_SCHEDULER = os.environ.get("RUN_SCHEDULER", "true").lower() == "true"

SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_SECURE = os.environ.get("SMTP_SECURE", "false").lower() == "true"
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
EMAIL_FROM = os.environ.get("EMAIL_FROM", "noreply@tradehub.app")
EMAIL_FROM_NAME = os.environ.get("EMAIL_FROM_NAME", "TradeHub")


def allowed_origins():
    if os.environ.get("APP_URL"):
        return [s.strip() for s in os.environ["APP_URL"].split(",") if s.strip()]
    if IS_PRODUCTION:
        return []
    return ["http://localhost:5173", "http://localhost:5174", "http://localhost:3001"]


# Mirrors the Node implementation: host, user and password are all required
# before the app attempts to send mail.
EMAIL_CONFIGURED = bool(SMTP_HOST and SMTP_USER and SMTP_PASS)