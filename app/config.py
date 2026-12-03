import os
import hashlib
import secrets
import logging
from pathlib import Path
from dotenv import load_dotenv

# Base Paths (load .env BEFORE reading any environment variables)
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", str(BASE_DIR / "uploads")))

# MongoDB Settings
MONGODB_URI = os.getenv("MONGODB_URI", "").strip()
MONGODB_DB = (os.getenv("MONGODB_DB") or "dazzle_by_dua").strip()

# Environment Mode
ENVIRONMENT = os.getenv("ENVIRONMENT", "development").strip().lower()
IS_PRODUCTION = (
    ENVIRONMENT in ("production", "prod")
    or os.getenv("RENDER", "").strip().lower() == "true"
    or os.getenv("NODE_ENV", "").strip().lower() == "production"
)

# Known insecure default keys that must never be used
INSECURE_SECRET_KEYS = {
    "dazzle_fine_jewellery_dua_jwt_secret_key_2025_prod_secure",
    "your_secure_jwt_secret_key_here",
    "generate_a_cryptographically_secure_random_key_here",
    "secret",
    "secret123",
    "changeme",
    "admin",
    "admin123",
}

# Security & JWT
raw_secret = os.getenv("SECRET_KEY", "").strip()
if IS_PRODUCTION:
    if not raw_secret or raw_secret in INSECURE_SECRET_KEYS or len(raw_secret) < 32:
        raise RuntimeError(
            "CRITICAL SECURITY CONFIGURATION ERROR: SECRET_KEY is missing, insecure, or using a known default in production. "
            "Set a cryptographically strong SECRET_KEY (minimum 32 characters) in your environment variables."
        )
    SECRET_KEY = raw_secret
else:
    if raw_secret and raw_secret not in INSECURE_SECRET_KEYS and len(raw_secret) >= 32:
        SECRET_KEY = raw_secret
    else:
        logging.getLogger("dazzle.config").warning(
            "WARNING: SECRET_KEY is missing, weak (<32 chars), or uses an insecure default in development. "
            "Generated an ephemeral development key. Set a strong 32+ char SECRET_KEY in .env for persistent sessions."
        )
        SECRET_KEY = secrets.token_urlsafe(32)

# Separate HMAC key for OTPs, reset tokens, and recovery codes (never reuse raw JWT signing key directly)
_raw_hmac_secret = os.getenv("HMAC_SECRET_KEY", "").strip()
if _raw_hmac_secret and _raw_hmac_secret not in INSECURE_SECRET_KEYS and len(_raw_hmac_secret) >= 32:
    HMAC_SECRET_KEY = _raw_hmac_secret
else:
    HMAC_SECRET_KEY = hashlib.sha256(b"dazzle-hmac-v1:" + SECRET_KEY.encode("utf-8")).hexdigest()

# Enforce strict HS256 JWT signing algorithm (prevents algorithm confusion attacks)
ALGORITHM = "HS256"
JWT_ISSUER = os.getenv("JWT_ISSUER", "dazzle-by-dua-api").strip() or "dazzle-by-dua-api"
JWT_AUDIENCE_ADMIN = "dazzle-admin"
JWT_AUDIENCE_CUSTOMER = "dazzle-customer"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "1440"))  # 24 hours

# API Documentation exposure (disabled in production unless explicitly enabled)
EXPOSE_API_DOCS = os.getenv("EXPOSE_API_DOCS", "false").strip().lower() == "true"

# Proxy header trust for rate limiting (only trust reverse proxy headers when explicitly behind a trusted proxy)
TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "true" if IS_PRODUCTION else "false").strip().lower() == "true"
TRUSTED_PROXY_HOPS = max(1, int(os.getenv("TRUSTED_PROXY_HOPS", "1")))

# Server Host & Port (0.0.0.0 binds to all network interfaces on Render)
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))

# CORS Configuration: Explicit origins required for credentialed (cookie) authentication
PRODUCTION_CORS_ORIGINS = [
    "https://dazzlebydua.com",
    "https://www.dazzlebydua.com",
    "https://dazzle-by-dua.github.io",
]
DEV_CORS_ORIGINS = [
    "http://localhost:5500",
    "http://127.0.0.1:5500",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]

cors_raw = os.getenv("CORS_ORIGINS", "").strip()
if IS_PRODUCTION:
    if cors_raw and cors_raw != "*":
        parsed = [orig.strip().rstrip("/") for orig in cors_raw.split(",") if orig.strip()]
        CORS_ORIGINS = [
            orig for orig in parsed
            if orig != "*" and orig.startswith("https://")
            and "localhost" not in orig and "127.0.0.1" not in orig
        ]
        if not CORS_ORIGINS:
            CORS_ORIGINS = list(PRODUCTION_CORS_ORIGINS)
    else:
        CORS_ORIGINS = list(PRODUCTION_CORS_ORIGINS)
else:
    CORS_ORIGINS = list(PRODUCTION_CORS_ORIGINS) + list(DEV_CORS_ORIGINS)
    if cors_raw and cors_raw != "*":
        for orig in cors_raw.split(","):
            clean_orig = orig.strip().rstrip("/")
            if clean_orig and clean_orig != "*" and clean_orig not in CORS_ORIGINS:
                CORS_ORIGINS.append(clean_orig)

# Cloudinary Image Storage
CLOUDINARY_CLOUD_NAME = os.getenv("CLOUDINARY_CLOUD_NAME", "").strip()
CLOUDINARY_API_KEY = os.getenv("CLOUDINARY_API_KEY", "").strip()
CLOUDINARY_API_SECRET = os.getenv("CLOUDINARY_API_SECRET", "").strip()
CLOUDINARY_URL = os.getenv("CLOUDINARY_URL", "").strip()

# Razorpay Payment Gateway
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "").strip()
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()

# Resend Email Service (Admin Order Notifications & Customer Auth)
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip()
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "").strip() or "Dazzle by Dua <onboarding@resend.dev>"

# Customer Authentication & Frontend Configuration
FRONTEND_BASE_URL = os.getenv("FRONTEND_BASE_URL", "https://dazzle-by-dua.github.io/Dazzle_frontend").strip().rstrip("/")
CUSTOMER_ACCESS_TOKEN_EXPIRE_DAYS = int(os.getenv("CUSTOMER_ACCESS_TOKEN_EXPIRE_DAYS", "7"))
OTP_EXPIRE_MINUTES = int(os.getenv("OTP_EXPIRE_MINUTES", "5"))
RESET_TOKEN_EXPIRE_MINUTES = int(os.getenv("RESET_TOKEN_EXPIRE_MINUTES", "20"))

# Fixed Location-Based Delivery Charges (INR)
# Hyderabad: ₹50, Telangana: ₹70, All other Indian States/UTs: ₹90
DELIVERY_FEE_HYDERABAD = float(os.getenv("DELIVERY_FEE_HYDERABAD", "50.0"))
DELIVERY_FEE_TELANGANA = float(os.getenv("DELIVERY_FEE_TELANGANA", "70.0"))
DELIVERY_FEE_REST_OF_INDIA = float(os.getenv("DELIVERY_FEE_REST_OF_INDIA", "90.0"))

# Public Business WhatsApp Number (international digits without +, e.g. 916309139498)
WHATSAPP_BUSINESS_NUMBER = os.getenv("WHATSAPP_BUSINESS_NUMBER", "").strip()


