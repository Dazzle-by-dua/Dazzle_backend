import re
import logging
import secrets
import datetime
from typing import Optional
from fastapi import APIRouter, HTTPException, status, Depends, Response, Request, Header
from app.config import IS_PRODUCTION, JWT_AUDIENCE_ADMIN
from app.database import get_database
from app.rate_limiter import RateLimiter, _get_client_ip
from app.security import (
    DUMMY_PASSWORD_HASH,
    verify_password,
    get_password_hash,
    hash_secret_hmac,
    create_access_token,
    decode_access_token,
    get_current_admin,
    get_current_admin_optional,
    generate_totp_secret,
    get_totp_uri,
    verify_totp_code_with_step,
    encrypt_totp_secret,
    generate_recovery_codes,
    verify_and_consume_recovery_code,
)
from app.models.schemas import (
    AdminLoginRequest,
    AdminLoginResponse,
    AdminProfile,
    Admin2FASetupResponse,
    Admin2FASetupRequest,
    Admin2FAVerifyRequest,
    Admin2FALoginRequest,
    Admin2FADisableRequest,
    AdminChangePasswordRequest,
)

router = APIRouter(prefix="/api/auth", tags=["Admin Authentication"])
security_logger = logging.getLogger("dazzle.security")

admin_login_limiter = RateLimiter(max_requests=5, window_seconds=900, key_prefix="admin_login")
admin_2fa_limiter = RateLimiter(max_requests=5, window_seconds=900, key_prefix="admin_2fa")


def set_admin_cookie(
    response: Response,
    token: str,
    days: int = 1,
    csrf_token: Optional[str] = None,
    max_age_seconds: Optional[int] = None,
) -> str:
    """Set secure, HttpOnly session cookie and paired CSRF cookies for admin authentication."""
    samesite_policy = "none" if IS_PRODUCTION else "lax"
    max_age = max_age_seconds if max_age_seconds is not None else (days * 86400)
    response.set_cookie(
        key="admin_token",
        value=token,
        httponly=True,
        secure=IS_PRODUCTION,
        samesite=samesite_policy,
        max_age=max_age,
        path="/"
    )
    csrf_val = csrf_token or secrets.token_urlsafe(32)
    for cookie_key in ("admin_csrf_token", "csrf_token"):
        response.set_cookie(
            key=cookie_key,
            value=csrf_val,
            httponly=True,
            secure=IS_PRODUCTION,
            samesite=samesite_policy,
            max_age=max_age,
            path="/"
        )
    return csrf_val


def clear_admin_cookie(response: Response, request: Optional[Request] = None):
    """Cleanly delete admin session and admin CSRF cookies without disrupting customer sessions."""
    samesite_policy = "none" if IS_PRODUCTION else "lax"
    for cookie_key in ("admin_token", "admin_csrf_token"):
        response.delete_cookie(
            key=cookie_key,
            path="/",
            secure=IS_PRODUCTION,
            samesite=samesite_policy
        )
    if not (request and request.cookies.get("customer_token")):
        response.delete_cookie(
            key="csrf_token",
            path="/",
            secure=IS_PRODUCTION,
            samesite=samesite_policy
        )


async def _check_admin_account_lockout(db, identifier: str):
    """Enforce progressive per-account temporary lockout after repeated failed admin logins."""
    now = datetime.datetime.now(datetime.timezone.utc)
    rec = await db.admin_login_attempts.find_one({"identifier": identifier})
    if not rec:
        return
    lockout_until = rec.get("lockout_until")
    if lockout_until:
        try:
            lock_dt = datetime.datetime.fromisoformat(lockout_until)
            if lock_dt.tzinfo is None:
                lock_dt = lock_dt.replace(tzinfo=datetime.timezone.utc)
            if now < lock_dt:
                wait_secs = max(1, int((lock_dt - now).total_seconds()))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Account temporarily locked due to repeated failed login attempts. Try again in {wait_secs} seconds.",
                    headers={"Retry-After": str(wait_secs)}
                )
        except HTTPException:
            raise
        except (ValueError, TypeError):
            pass


async def _record_admin_failed_attempt(db, identifier: str, client_ip: str):
    """Atomically record failed admin login and apply progressive lockout delays."""
    now = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now.isoformat()
    res = await db.admin_login_attempts.find_one_and_update(
        {"identifier": identifier},
        {
            "$inc": {"count": 1},
            "$set": {
                "last_ip": client_ip,
                "updated_at": now_iso,
                "expires_at": now + datetime.timedelta(minutes=30)
            }
        },
        upsert=True,
        return_document=True,
    )
    count = int((res or {}).get("count", 1))
    lockout_seconds = 0
    if count >= 15:
        lockout_seconds = 1800  # 30 minutes
    elif count >= 10:
        lockout_seconds = 900   # 15 minutes
    elif count >= 5:
        lockout_seconds = 300   # 5 minutes
    if lockout_seconds > 0:
        lock_until = (now + datetime.timedelta(seconds=lockout_seconds)).isoformat()
        await db.admin_login_attempts.update_one(
            {"identifier": identifier},
            {"$set": {"lockout_until": lock_until}}
        )
    security_logger.warning(f"Failed admin login attempt #{count} for identifier '{identifier}' from IP {client_ip}.")


@router.post("/login", response_model=AdminLoginResponse)
async def login(
    payload: AdminLoginRequest,
    response: Response,
    request: Request,
    x_auth_mode: Optional[str] = Header(None, alias="X-Auth-Mode"),
):
    await admin_login_limiter.check_request(request)

    clean_id = payload.username.strip().lower()
    raw_password = payload.password
    db = get_database()
    client_ip = _get_client_ip(request)

    await _check_admin_account_lockout(db, clean_id)

    escaped_id = re.escape(clean_id)
    admin = await db.admins.find_one({"$or": [
        {"username": {"$regex": f"^{escaped_id}$", "$options": "i"}},
        {"email": {"$regex": f"^{escaped_id}$", "$options": "i"}}
    ]})

    if not admin:
        # Constant-time mitigation against account enumeration
        verify_password(raw_password, DUMMY_PASSWORD_HASH)
        await _record_admin_failed_attempt(db, clean_id, client_ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin credentials. Please check your username/email and password."
        )

    stored_hash = admin.get("password_hash", "")
    pass_ok = verify_password(raw_password, stored_hash)
    # Backward-compatible check if legacy password had accidental leading/trailing whitespace
    if not pass_ok and raw_password != raw_password.strip():
        pass_ok = verify_password(raw_password.strip(), stored_hash)

    if not pass_ok:
        await _record_admin_failed_attempt(db, clean_id, client_ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin credentials. Please check your username/email and password."
        )

    # Reset rate limiter & account lockout on successful credential verification
    await admin_login_limiter.reset_request(request)
    await db.admin_login_attempts.delete_one({"identifier": clean_id})

    # Transparently upgrade legacy bcrypt hash to Argon2id
    if stored_hash.startswith("$2"):
        new_argon2 = get_password_hash(raw_password)
        await db.admins.update_one(
            {"_id": admin["_id"]},
            {"$set": {"password_hash": new_argon2}}
        )

    # Check if Two-Factor Authentication (2FA) is enabled for this admin
    two_factor = admin.get("two_factor", {})
    if two_factor.get("enabled", False):
        challenge_jti = secrets.token_hex(16)
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        await db.admin_2fa_challenges.insert_one({
            "jti_hash": hash_secret_hmac(challenge_jti),
            "username": admin["username"],
            "expires_at": now_utc + datetime.timedelta(minutes=5),
            "created_at": now_utc.isoformat(),
        })
        temp_token = create_access_token(
            data={
                "sub": admin["username"],
                "purpose": "admin_2fa_pending",
                "rememberMe": bool(payload.rememberMe),
                "jti": challenge_jti,
            },
            expires_delta=datetime.timedelta(minutes=5)
        )
        return {
            "success": True,
            "requires_2fa": True,
            "temp_token": temp_token,
            "message": "Two-factor authentication code required."
        }

    days = 7 if payload.rememberMe else 1
    token_expires = datetime.timedelta(days=days)
    token_version = int(admin.get("token_version") if admin.get("token_version") is not None else 1)
    if admin.get("token_version") is None:
        await db.admins.update_one({"username": admin["username"]}, {"$set": {"token_version": 1}})

    csrf_val = secrets.token_urlsafe(32)
    token = create_access_token(
        data={
            "sub": admin["username"],
            "email": admin["email"],
            "role": admin["role"],
            "token_version": token_version,
            "csrf": hash_secret_hmac(csrf_val),
        },
        expires_delta=token_expires
    )

    set_admin_cookie(response, token, days=days, csrf_token=csrf_val)
    security_logger.info(f"Admin '{admin['username']}' logged in from IP {client_ip}.")

    cookie_only = (x_auth_mode or "").strip().lower() == "cookie"
    return {
        "success": True,
        "user": {
            "user": admin["name"],
            "email": admin["email"],
            "role": admin["role"]
        },
        "token": None if cookie_only else token,
        "csrf_token": csrf_val,
        "loginTime": datetime.datetime.now(datetime.timezone.utc).isoformat()
    }


@router.post("/login/2fa", response_model=AdminLoginResponse)
async def login_2fa(
    payload: Admin2FALoginRequest,
    response: Response,
    request: Request,
    x_auth_mode: Optional[str] = Header(None, alias="X-Auth-Mode"),
):
    await admin_2fa_limiter.check_request(request)

    decoded = decode_access_token(payload.temp_token)
    if not decoded or decoded.get("purpose") != "admin_2fa_pending":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Verification session has expired. Please log in again."
        )

    username = decoded.get("sub")
    challenge_jti = decoded.get("jti")
    db = get_database()
    client_ip = _get_client_ip(request)

    if challenge_jti:
        challenge_doc = await db.admin_2fa_challenges.find_one({"jti_hash": hash_secret_hmac(challenge_jti), "username": username})
        if not challenge_doc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Verification session has already been used or expired. Please log in again."
            )

    admin = await db.admins.find_one({"username": username})
    if not admin:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin account not found."
        )

    two_factor = admin.get("two_factor", {})
    secret = two_factor.get("secret", "")
    last_used_step = two_factor.get("last_used_step")
    code = payload.code.strip()

    is_valid = False
    ok_totp, matched_step = verify_totp_code_with_step(secret, code, last_used_step=last_used_step)
    if ok_totp:
        is_valid = True
        await db.admins.update_one(
            {"username": username},
            {"$set": {"two_factor.last_used_step": matched_step}}
        )
    else:
        stored_recovery_hashes = two_factor.get("recovery_codes", [])
        code_matched, updated_hashes = verify_and_consume_recovery_code(code, stored_recovery_hashes)
        if code_matched:
            is_valid = True
            await db.admins.update_one(
                {"username": username},
                {"$set": {"two_factor.recovery_codes": updated_hashes}}
            )

    if not is_valid:
        security_logger.warning(f"Failed admin 2FA verification for '{username}' from IP {client_ip}.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication code or recovery code. Please try again."
        )

    # Consume single-use 2FA challenge JTI atomically
    if challenge_jti:
        await db.admin_2fa_challenges.delete_one({"jti_hash": hash_secret_hmac(challenge_jti)})

    await admin_2fa_limiter.reset_request(request)

    days = 7 if decoded.get("rememberMe") else 1
    token_expires = datetime.timedelta(days=days)
    token_version = int(admin.get("token_version") if admin.get("token_version") is not None else 1)

    csrf_val = secrets.token_urlsafe(32)
    token = create_access_token(
        data={
            "sub": admin["username"],
            "email": admin["email"],
            "role": admin["role"],
            "token_version": token_version,
            "csrf": hash_secret_hmac(csrf_val),
        },
        expires_delta=token_expires
    )

    set_admin_cookie(response, token, days=days, csrf_token=csrf_val)
    security_logger.info(f"Admin '{admin['username']}' completed 2FA login from IP {client_ip}.")

    cookie_only = (x_auth_mode or "").strip().lower() == "cookie"
    return {
        "success": True,
        "user": {
            "user": admin["name"],
            "email": admin["email"],
            "role": admin["role"]
        },
        "token": None if cookie_only else token,
        "csrf_token": csrf_val,
        "loginTime": datetime.datetime.now(datetime.timezone.utc).isoformat()
    }


@router.post("/2fa/setup", response_model=Admin2FASetupResponse)
async def setup_2fa(
    payload: Optional[Admin2FASetupRequest] = None,
    current_admin: dict = Depends(get_current_admin)
):
    """
    Generate a new TOTP secret key, otpauth URI, and 8 one-time recovery codes.
    If 2FA is already enabled, requires password + current TOTP verification to prevent silent overwrite.
    """
    username = current_admin["username"]
    db = get_database()
    admin = await db.admins.find_one({"username": username})
    if not admin:
        raise HTTPException(status_code=404, detail="Admin account not found.")

    existing_2fa = admin.get("two_factor", {})
    if existing_2fa.get("enabled", False):
        if not payload or not payload.password or not payload.code:
            raise HTTPException(
                status_code=400,
                detail="Two-factor authentication is already enabled. Disable it first or supply current password and code."
            )
        if not verify_password(payload.password, admin.get("password_hash", "")):
            raise HTTPException(status_code=400, detail="Incorrect password.")
        ok_curr, _ = verify_totp_code_with_step(existing_2fa.get("secret", ""), payload.code)
        if not ok_curr:
            raise HTTPException(status_code=400, detail="Invalid current two-factor authentication code.")

    secret = generate_totp_secret()
    otpauth_url = get_totp_uri(username=username, secret=secret)
    plain_codes, hashed_codes = generate_recovery_codes(count=8)

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    await db.admins.update_one(
        {"username": username},
        {
            "$set": {
                "two_factor_pending": {
                    "secret": encrypt_totp_secret(secret),
                    "recovery_codes": hashed_codes,
                    "created_at": now_iso
                }
            }
        }
    )

    return {
        "success": True,
        "secret": secret,
        "otpauth_url": otpauth_url,
        "recovery_codes": plain_codes,
        "message": "Scan the QR code or enter the secret key into your authenticator app, then confirm with a 6-digit code."
    }


@router.post("/2fa/verify-and-enable")
async def verify_and_enable_2fa(
    payload: Admin2FAVerifyRequest,
    request: Request,
    current_admin: dict = Depends(get_current_admin)
):
    """Confirm 6-digit TOTP code and activate Two-Factor Authentication."""
    await admin_2fa_limiter.check_request(request)

    username = current_admin["username"]
    db = get_database()
    admin = await db.admins.find_one({"username": username})
    if not admin:
        raise HTTPException(status_code=404, detail="Admin account not found.")

    if admin.get("two_factor", {}).get("enabled", False):
        raise HTTPException(status_code=400, detail="Two-factor authentication is already enabled.")

    pending = admin.get("two_factor_pending")
    if not pending or not pending.get("secret"):
        raise HTTPException(
            status_code=400,
            detail="No pending 2FA enrollment found. Please initiate setup first."
        )

    # Check 10-minute expiration on pending enrollment
    created_at_str = pending.get("created_at")
    if created_at_str:
        try:
            created_dt = datetime.datetime.fromisoformat(created_at_str)
            if created_dt.tzinfo is None:
                created_dt = created_dt.replace(tzinfo=datetime.timezone.utc)
            if (datetime.datetime.now(datetime.timezone.utc) - created_dt).total_seconds() > 600:
                await db.admins.update_one({"username": username}, {"$unset": {"two_factor_pending": ""}})
                raise HTTPException(status_code=400, detail="Pending 2FA enrollment expired. Please initiate setup again.")
        except HTTPException:
            raise
        except (ValueError, TypeError):
            pass

    ok_totp, matched_step = verify_totp_code_with_step(pending["secret"], payload.code)
    if not ok_totp:
        raise HTTPException(
            status_code=400,
            detail="Invalid 6-digit verification code. Please check your authenticator app and try again."
        )

    await admin_2fa_limiter.reset_request(request)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    await db.admins.update_one(
        {"username": username},
        {
            "$set": {
                "two_factor": {
                    "enabled": True,
                    "secret": pending["secret"],
                    "recovery_codes": pending.get("recovery_codes", []),
                    "last_used_step": matched_step,
                    "enabled_at": now_iso
                }
            },
            "$unset": {"two_factor_pending": ""}
        }
    )
    security_logger.info(f"Admin '{username}' enabled 2FA.")

    return {
        "success": True,
        "message": "Two-factor authentication has been enabled successfully."
    }


@router.post("/2fa/disable")
async def disable_2fa(
    payload: Admin2FADisableRequest,
    request: Request,
    current_admin: dict = Depends(get_current_admin)
):
    """Disable Two-Factor Authentication with current password and TOTP confirmation."""
    await admin_2fa_limiter.check_request(request)
    username = current_admin["username"]
    db = get_database()
    admin = await db.admins.find_one({"username": username})
    if not admin:
        raise HTTPException(status_code=404, detail="Admin account not found.")

    if not verify_password(payload.password, admin.get("password_hash", "")):
        raise HTTPException(
            status_code=400,
            detail="Incorrect password. Cannot disable two-factor authentication."
        )

    two_factor = admin.get("two_factor", {})
    if not two_factor.get("enabled", False):
        return {"success": True, "message": "Two-factor authentication is already disabled."}

    secret = two_factor.get("secret", "")
    ok_totp, _ = verify_totp_code_with_step(secret, payload.code)
    if not ok_totp:
        raise HTTPException(
            status_code=400,
            detail="Invalid 6-digit verification code. Cannot disable two-factor authentication."
        )

    await admin_2fa_limiter.reset_request(request)
    await db.admins.update_one(
        {"username": username},
        {
            "$set": {"two_factor": {"enabled": False}},
            "$unset": {"two_factor_pending": ""}
        }
    )
    security_logger.info(f"Admin '{username}' disabled 2FA.")

    return {
        "success": True,
        "message": "Two-factor authentication has been disabled."
    }


@router.post("/change-password")
async def change_admin_password(
    payload: AdminChangePasswordRequest,
    response: Response,
    request: Request,
    current_admin: dict = Depends(get_current_admin)
):
    """Change admin password and immediately revoke all prior sessions."""
    if payload.new_password != payload.confirm_password:
        raise HTTPException(status_code=400, detail="New passwords do not match.")
    if not payload.new_password.strip() or len(payload.new_password) < 8:
        raise HTTPException(status_code=400, detail="New password must be at least 8 non-whitespace characters.")

    db = get_database()
    admin = await db.admins.find_one({"username": current_admin["username"]})
    if not admin:
        raise HTTPException(status_code=404, detail="Admin account not found.")

    if not verify_password(payload.current_password, admin.get("password_hash", "")):
        raise HTTPException(status_code=400, detail="Current password is incorrect.")

    new_hash = get_password_hash(payload.new_password)
    new_ver = int(admin.get("token_version") if admin.get("token_version") is not None else 1) + 1
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    await db.admins.update_one(
        {"username": admin["username"]},
        {"$set": {"password_hash": new_hash, "token_version": new_ver, "updated_at": now_iso}}
    )
    clear_admin_cookie(response, request=request)
    security_logger.info(f"Admin '{admin['username']}' changed password and revoked all sessions (IP {_get_client_ip(request)}).")

    return {"success": True, "message": "Password changed successfully. Please sign in again."}


@router.post("/session/migrate")
async def migrate_legacy_admin_session(
    response: Response,
    current_admin: dict = Depends(get_current_admin)
):
    """
    Controlled migration endpoint: exchanges a legacy Bearer token (previously stored in browser storage)
    into an HttpOnly, Secure cookie session + CSRF token so frontend storage tokens can be wiped cleanly.
    """
    db = get_database()
    admin = await db.admins.find_one({"username": current_admin["username"]})
    if not admin:
        raise HTTPException(status_code=401, detail="Admin account not found.")

    token_version = int(admin.get("token_version") if admin.get("token_version") is not None else 1)
    csrf_val = secrets.token_urlsafe(32)
    token = create_access_token(
        data={
            "sub": admin["username"],
            "email": admin["email"],
            "role": admin["role"],
            "token_version": token_version,
            "csrf": hash_secret_hmac(csrf_val),
        },
        expires_delta=datetime.timedelta(days=1)
    )
    set_admin_cookie(response, token, days=1, csrf_token=csrf_val)
    return {
        "success": True,
        "user": {
            "user": admin["name"],
            "email": admin["email"],
            "role": admin["role"]
        },
        "csrf_token": csrf_val
    }


@router.get("/csrf")
async def get_csrf_token(response: Response, request: Request, scope: Optional[str] = None):
    """Ensure a scoped CSRF cookie is present and synced with the active session."""
    samesite_policy = "none" if IS_PRODUCTION else "lax"
    norm_scope = (scope or "").strip().lower()
    has_admin = bool(request.cookies.get("admin_token"))
    has_customer = bool(request.cookies.get("customer_token"))

    is_customer_scope = norm_scope == "customer" or (not norm_scope and has_customer and not has_admin)
    if is_customer_scope:
        existing_cust = request.cookies.get("customer_csrf_token") or (
            None if has_admin else request.cookies.get("csrf_token")
        )
        csrf_val = existing_cust or secrets.token_urlsafe(32)
        response.set_cookie(
            key="customer_csrf_token",
            value=csrf_val,
            httponly=True,
            secure=IS_PRODUCTION,
            samesite=samesite_policy,
            max_age=7 * 86400,
            path="/"
        )
        if not has_admin:
            response.set_cookie(
                key="csrf_token",
                value=csrf_val,
                httponly=True,
                secure=IS_PRODUCTION,
                samesite=samesite_policy,
                max_age=7 * 86400,
                path="/"
            )
        return {"csrf_token": csrf_val}

    # Admin or default scope
    admin_tok = request.cookies.get("admin_token")
    existing_admin_csrf = request.cookies.get("admin_csrf_token") or (
        None if (has_customer and not request.cookies.get("admin_csrf_token") and request.cookies.get("customer_csrf_token") == request.cookies.get("csrf_token"))
        else request.cookies.get("csrf_token")
    )

    if admin_tok:
        payload = decode_access_token(admin_tok, expected_audience=JWT_AUDIENCE_ADMIN)
        if payload:
            bound_hash = str(payload.get("csrf") or "")
            if existing_admin_csrf and (
                not bound_hash or secrets.compare_digest(hash_secret_hmac(existing_admin_csrf), bound_hash)
            ):
                for cookie_key in ("admin_csrf_token", "csrf_token"):
                    response.set_cookie(
                        key=cookie_key,
                        value=existing_admin_csrf,
                        httponly=True,
                        secure=IS_PRODUCTION,
                        samesite=samesite_policy,
                        max_age=7 * 86400,
                        path="/"
                    )
                return {"csrf_token": existing_admin_csrf}

            # Admin session is valid, but CSRF cookie was missing or desynchronized (e.g. legacy overwrite);
            # repair cleanly by re-binding a fresh CSRF token with the remaining JWT lifetime.
            db = get_database()
            admin_doc = await db.admins.find_one({"username": payload.get("sub")})
            if (
                admin_doc
                and admin_doc.get("is_active", True)
                and int(admin_doc.get("token_version", 1)) == int(payload.get("token_version", 1))
            ):
                csrf_val = secrets.token_urlsafe(32)
                now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
                remaining_secs = max(60, int(payload.get("exp", now_ts + 86400)) - now_ts)
                refreshed_token = create_access_token(
                    data={
                        "sub": admin_doc["username"],
                        "email": admin_doc.get("email", payload.get("email", "")),
                        "role": admin_doc.get("role", payload.get("role", "")),
                        "token_version": int(admin_doc.get("token_version", 1)),
                        "csrf": hash_secret_hmac(csrf_val),
                    },
                    expires_delta=datetime.timedelta(seconds=remaining_secs),
                )
                set_admin_cookie(
                    response,
                    refreshed_token,
                    days=1,
                    csrf_token=csrf_val,
                    max_age_seconds=remaining_secs,
                )
                return {"csrf_token": csrf_val}

    csrf_val = existing_admin_csrf or request.cookies.get("csrf_token") or secrets.token_urlsafe(32)
    cookie_keys = ("admin_csrf_token", "csrf_token") if norm_scope == "admin" else ("csrf_token",)
    for cookie_key in cookie_keys:
        response.set_cookie(
            key=cookie_key,
            value=csrf_val,
            httponly=True,
            secure=IS_PRODUCTION,
            samesite=samesite_policy,
            max_age=7 * 86400,
            path="/"
        )
    return {"csrf_token": csrf_val}


@router.get("/me", response_model=AdminProfile)
async def get_current_admin_profile(current_admin: dict = Depends(get_current_admin)):
    return {
        "user": current_admin["name"],
        "email": current_admin["email"],
        "role": current_admin["role"]
    }


@router.post("/logout")
async def logout(
    response: Response,
    request: Request,
    current_admin: Optional[dict] = Depends(get_current_admin_optional)
):
    # Invalidate session in database by incrementing token_version
    if current_admin:
        db = get_database()
        current_ver = int(current_admin.get("token_version", 1))
        await db.admins.update_one(
            {"username": current_admin["username"]},
            {"$set": {"token_version": current_ver + 1}}
        )
        security_logger.info(f"Admin '{current_admin['username']}' logged out from IP {_get_client_ip(request)}.")

    clear_admin_cookie(response, request=request)
    return {"success": True, "message": "Logged out successfully."}
