import json
import hmac
import hashlib
import datetime
import base64
import struct
import time
import secrets
import urllib.parse
from typing import Optional, Tuple
from fastapi import Depends, HTTPException, status, Header, Cookie
from cryptography.fernet import Fernet, InvalidToken
import bcrypt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError, InvalidHashError
from app.config import (
    SECRET_KEY,
    HMAC_SECRET_KEY,
    ALGORITHM,
    JWT_ISSUER,
    JWT_AUDIENCE_ADMIN,
    JWT_AUDIENCE_CUSTOMER,
    ACCESS_TOKEN_EXPIRE_MINUTES,
    CUSTOMER_ACCESS_TOKEN_EXPIRE_DAYS,
)

# RFC 9106 recommended Argon2id parameters
_argon2_hasher = PasswordHasher(
    time_cost=2,
    memory_cost=65536,  # 64 MB
    parallelism=1,
    hash_len=32,
    salt_len=16
)

# Precomputed dummy hash for constant-time login mitigation when account does not exist
DUMMY_PASSWORD_HASH = _argon2_hasher.hash("dummy-constant-time-mitigation-value")

ADMIN_ALLOWED_ROLES = {
    "master administrator",
    "store owner",
    "store administrator",
    "administrator",
    "admin",
}


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(data + padding)


def _get_totp_fernet() -> Fernet:
    key_bytes = hashlib.sha256(b"dazzle-totp-enc-v1:" + HMAC_SECRET_KEY.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(key_bytes))


def encrypt_totp_secret(secret: str) -> str:
    """Encrypt a base32 TOTP secret at rest using Fernet authenticated encryption."""
    if not secret:
        return ""
    if secret.startswith("enc:v1:"):
        return secret
    token = _get_totp_fernet().encrypt(secret.encode("utf-8")).decode("ascii")
    return f"enc:v1:{token}"


def decrypt_totp_secret(stored: str) -> str:
    """Decrypt stored TOTP secret (supports legacy unencrypted values during migration)."""
    if not stored:
        return ""
    if not stored.startswith("enc:v1:"):
        return stored
    try:
        raw = stored[len("enc:v1:"):].encode("ascii")
        return _get_totp_fernet().decrypt(raw).decode("utf-8")
    except (InvalidToken, ValueError):
        return ""


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """
    Safely verify a password against its stored hash.
    Supports Argon2id hashes, with automatic fallback verification for legacy bcrypt hashes.
    """
    if not plain_password or not hashed_password:
        return False
    try:
        if hashed_password.startswith("$argon2"):
            try:
                return _argon2_hasher.verify(hashed_password, plain_password)
            except (VerifyMismatchError, VerificationError, InvalidHashError):
                return False
        elif hashed_password.startswith("$2"):
            return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))
        else:
            return False
    except Exception:
        return False


def get_password_hash(password: str) -> str:
    """Hash password using Argon2id with unique cryptographically random salt."""
    return _argon2_hasher.hash(password)


def hash_secret_hmac(value: str) -> str:
    """Generate server-side HMAC-SHA256 verifier for OTPs, recovery codes, and tokens."""
    return hmac.new(HMAC_SECRET_KEY.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()


def generate_totp_secret() -> str:
    """Generate a random 32-character base32-encoded secret for TOTP (RFC 6238)."""
    random_bytes = secrets.token_bytes(20)
    return base64.b32encode(random_bytes).decode("ascii").replace("=", "")


def get_totp_uri(username: str, secret: str, issuer: str = "Dazzle by Dua") -> str:
    """Generate otpauth URI for standard authenticator app enrollment."""
    safe_user = urllib.parse.quote(username)
    safe_issuer = urllib.parse.quote(issuer)
    return f"otpauth://totp/{safe_issuer}:{safe_user}?secret={secret}&issuer={safe_issuer}&algorithm=SHA1&digits=6&period=30"


def _compute_totp(secret: str, time_step: int) -> str:
    """Compute 6-digit TOTP code for a given 30-second time step."""
    secret_clean = secret.strip().replace(" ", "").upper()
    pad_len = (8 - len(secret_clean) % 8) % 8
    key = base64.b32decode(secret_clean + "=" * pad_len, casefold=True)
    msg = struct.pack(">Q", time_step)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{code_int % 1000000:06d}"


def verify_totp_code_with_step(
    secret: str,
    code: str,
    window: int = 1,
    last_used_step: Optional[int] = None,
) -> Tuple[bool, Optional[int]]:
    """
    Verify RFC 6238 TOTP 6-digit code and return (is_valid, matched_time_step).
    Prevents replay within the same or earlier time step when last_used_step is tracked.
    """
    plain_secret = decrypt_totp_secret(secret)
    if not plain_secret or not code:
        return False, None
    code_clean = str(code).strip().replace(" ", "")
    if len(code_clean) != 6 or not code_clean.isdigit():
        return False, None

    current_step = int(time.time() // 30)
    for step_offset in range(-window, window + 1):
        candidate_step = current_step + step_offset
        if last_used_step is not None and candidate_step <= last_used_step:
            continue
        try:
            expected = _compute_totp(plain_secret, candidate_step)
            if secrets.compare_digest(expected, code_clean):
                return True, candidate_step
        except Exception:
            pass
    return False, None


def verify_totp_code(secret: str, code: str, window: int = 1) -> bool:
    """Verify RFC 6238 TOTP 6-digit code."""
    ok, _ = verify_totp_code_with_step(secret, code, window=window)
    return ok


def generate_recovery_codes(count: int = 8) -> tuple[list[str], list[str]]:
    """
    Generate recovery codes.
    Returns (plaintext_codes_for_user, hashed_codes_for_db).
    """
    plaintext = []
    hashed = []
    for _ in range(count):
        raw = f"{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
        plaintext.append(raw)
        hashed.append(hash_secret_hmac(raw))
    return plaintext, hashed


def verify_and_consume_recovery_code(entered_code: str, hashed_codes: list[str]) -> tuple[bool, list[str]]:
    """
    Verify single-use recovery code. If matched, consume it and return updated list.
    """
    if not entered_code or not hashed_codes:
        return False, hashed_codes
    code_clean = entered_code.strip().upper().replace(" ", "")
    entered_hash = hash_secret_hmac(code_clean)
    for idx, stored_hash in enumerate(hashed_codes):
        if secrets.compare_digest(entered_hash, stored_hash):
            updated = list(hashed_codes)
            updated.pop(idx)
            return True, updated
    return False, hashed_codes


def _encode_jwt(payload: dict) -> str:
    header = {"alg": ALGORITHM, "typ": "JWT"}
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(SECRET_KEY.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"


def create_access_token(
    data: dict,
    expires_delta: Optional[datetime.timedelta] = None,
    audience: Optional[str] = None,
) -> str:
    to_encode = data.copy()
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    if expires_delta:
        expire = now_dt + expires_delta
    else:
        expire = now_dt + datetime.timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)

    resolved_aud = audience or (
        JWT_AUDIENCE_CUSTOMER if str(to_encode.get("role", "")).lower() == "customer" else JWT_AUDIENCE_ADMIN
    )
    to_encode.update({
        "iss": JWT_ISSUER,
        "aud": resolved_aud,
        "iat": int(now_dt.timestamp()),
        "exp": int(expire.timestamp()),
        "jti": to_encode.get("jti") or secrets.token_hex(16),
    })
    return _encode_jwt(to_encode)


def create_customer_access_token(customer: dict, expires_delta: Optional[datetime.timedelta] = None) -> str:
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    if expires_delta:
        expire = now_dt + expires_delta
    else:
        expire = now_dt + datetime.timedelta(days=CUSTOMER_ACCESS_TOKEN_EXPIRE_DAYS)
    payload = {
        "sub": str(customer.get("id") or customer.get("_id")),
        "email": customer["email"].strip().lower(),
        "name": customer.get("name", "Customer"),
        "role": "customer",
        "token_version": int(customer.get("token_version", 1)),
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE_CUSTOMER,
        "iat": int(now_dt.timestamp()),
        "exp": int(expire.timestamp()),
        "jti": secrets.token_hex(16),
    }
    return _encode_jwt(payload)


def decode_access_token(token: str, expected_audience: Optional[str] = None) -> Optional[dict]:
    """
    Strictly verify HS256 JWT signature, algorithm, issuer, expiration, and optional audience.
    Rejects 'alg: none', mismatched algorithms, missing exp, wrong issuer, or wrong audience.
    """
    if not token or not isinstance(token, str):
        return None
    parts = token.strip().split(".")
    if len(parts) != 3:
        return None

    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        if not isinstance(header, dict) or header.get("alg") != "HS256":
            return None
        if header.get("typ") not in (None, "JWT"):
            return None

        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(SECRET_KEY.encode("utf-8"), signing_input, hashlib.sha256).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None

        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return None

        exp = payload.get("exp")
        if not isinstance(exp, (int, float)):
            return None
        now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
        if now_ts >= float(exp):
            return None

        if payload.get("iss") != JWT_ISSUER:
            return None

        if expected_audience and payload.get("aud") != expected_audience:
            return None

        return payload
    except Exception:
        return None


async def get_current_admin(
    authorization: Optional[str] = Header(None),
    admin_token: Optional[str] = Cookie(None)
) -> dict:
    from app.database import get_database
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate admin credentials. Please log in.",
        headers={"WWW-Authenticate": "Bearer"},
    )

    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif admin_token:
        token = admin_token

    if not token:
        raise credentials_exception

    payload = decode_access_token(token, expected_audience=JWT_AUDIENCE_ADMIN)
    if not payload:
        raise credentials_exception

    # Reject intermediate or single-purpose tokens (e.g. 2FA challenge tokens)
    if payload.get("purpose"):
        raise credentials_exception

    # Enforce strict admin role allowlist & reject customer role
    token_role = str(payload.get("role") or "").strip().lower()
    if not token_role or token_role == "customer" or token_role not in ADMIN_ALLOWED_ROLES:
        raise credentials_exception

    username: str = payload.get("sub")
    if not username:
        raise credentials_exception

    db = get_database()
    admin = await db.admins.find_one({"$or": [{"username": username}, {"email": username}]})
    if not admin:
        raise credentials_exception

    admin_role = str(admin.get("role") or "").strip().lower()
    if admin_role not in ADMIN_ALLOWED_ROLES:
        raise credentials_exception

    # Check token version for immediate session revocation upon logout or password change
    token_version = payload.get("token_version")
    current_token_version = int(admin.get("token_version") if admin.get("token_version") is not None else 1)
    if token_version is None or int(token_version) != current_token_version:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin session has been revoked. Please log in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return {
        "id": admin.get("id", 1),
        "username": admin["username"],
        "email": admin["email"],
        "name": admin["name"],
        "role": admin["role"],
        "token_version": current_token_version,
        "token_iat": payload.get("iat"),
    }


async def get_current_admin_optional(
    authorization: Optional[str] = Header(None),
    admin_token: Optional[str] = Cookie(None)
) -> Optional[dict]:
    try:
        return await get_current_admin(authorization, admin_token)
    except HTTPException:
        return None


async def get_current_customer(
    authorization: Optional[str] = Header(None),
    customer_token: Optional[str] = Cookie(None)
) -> dict:
    from app.database import get_database
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate customer credentials. Please log in.",
        headers={"WWW-Authenticate": "Bearer"},
    )

    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif customer_token:
        token = customer_token

    if not token:
        raise credentials_exception

    payload = decode_access_token(token, expected_audience=JWT_AUDIENCE_CUSTOMER)
    if not payload:
        raise credentials_exception

    if payload.get("purpose"):
        raise credentials_exception

    if payload.get("role") != "customer":
        raise credentials_exception

    email: str = payload.get("email")
    if not email:
        raise credentials_exception

    db = get_database()
    customer = await db.customers.find_one({"email": email.strip().lower()})
    if not customer:
        raise credentials_exception

    if not customer.get("is_verified", True):
        raise credentials_exception

    cust_id = str(customer.get("id") or customer.get("_id"))
    sub = str(payload.get("sub") or "").strip()
    if sub and sub not in (cust_id, customer["email"].strip().lower()):
        raise credentials_exception

    # Check token version for immediate session revocation upon password reset or logout
    token_version = payload.get("token_version")
    current_token_version = int(customer.get("token_version") if customer.get("token_version") is not None else 1)
    if token_version is None or int(token_version) != current_token_version:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been revoked. Please log in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return {
        "id": cust_id,
        "name": customer.get("name", "Customer"),
        "email": customer["email"],
        "phone": customer.get("phone", ""),
        "address": customer.get("address", ""),
        "token_version": current_token_version,
        "created_at": customer.get("created_at")
    }


async def get_current_customer_optional(
    authorization: Optional[str] = Header(None),
    customer_token: Optional[str] = Cookie(None)
) -> Optional[dict]:
    try:
        return await get_current_customer(authorization, customer_token)
    except (HTTPException, ValueError, TypeError):
        return None
