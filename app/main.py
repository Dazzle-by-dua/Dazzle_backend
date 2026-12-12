import asyncio
import logging
import secrets
from typing import Optional
from contextlib import asynccontextmanager
from urllib.parse import urlparse
from fastapi import FastAPI, Request, Depends
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from app.config import CORS_ORIGINS, UPLOAD_DIR, IS_PRODUCTION, EXPOSE_API_DOCS
from app.database import init_db, close_db, check_db_health
from app.security import decode_access_token, hash_secret_hmac, get_current_admin
from app.routers import (
    auth,
    products,
    categories,
    orders,
    customers,
    reviews,
    offers,
    homepage,
    settings,
    navigation,
    pages,
    media,
    upload,
    dashboard,
    backup,
    webhooks,
    customer_auth
)

logger = logging.getLogger("dazzle.app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    from app.cloudinary_service import verify_cloudinary_connection
    from app.razorpay_service import verify_razorpay_configuration
    await asyncio.to_thread(verify_cloudinary_connection)
    await asyncio.to_thread(verify_razorpay_configuration)
    yield
    await close_db()


_show_docs = (not IS_PRODUCTION) or EXPOSE_API_DOCS

app = FastAPI(
    title="Dazzle by Dua - Fine Jewellery REST API",
    description="REST API backend for Dazzle by Dua fine jewellery e-commerce platform.",
    version="1.3.0",
    docs_url="/docs" if _show_docs else None,
    redoc_url="/redoc" if _show_docs else None,
    openapi_url="/openapi.json" if _show_docs else None,
    lifespan=lifespan
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Prevent leaking stack traces, database details, or environment variables."""
    logger.error(f"Unhandled exception on {request.method} {request.url.path}: {type(exc).__name__}")
    resp = JSONResponse(status_code=500, content={"detail": "An internal server error occurred."})
    return _apply_security_headers(resp, request.url.path)


SENSITIVE_NO_STORE_PREFIXES = (
    "/api/auth",
    "/api/customer",
    "/api/orders",
    "/api/customers",
    "/api/backup",
    "/api/dashboard",
)

CATALOG_NO_CACHE_PREFIXES = (
    "/api/products",
    "/api/settings",
)


def _apply_security_headers(response, path: str):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"

    if IS_PRODUCTION:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    norm_path = (path or "/").lower()
    if norm_path.startswith("/uploads/"):
        response.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; sandbox"
        response.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    elif _show_docs and norm_path in ("/docs", "/redoc", "/openapi.json"):
        response.headers["Content-Security-Policy"] = "default-src 'self' https://cdn.jsdelivr.net 'unsafe-inline'; img-src 'self' data: https://fastapi.tiangolo.com; frame-ancestors 'none'"
    else:
        response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"

    if any(norm_path.startswith(p) for p in SENSITIVE_NO_STORE_PREFIXES):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    elif any(norm_path == p or norm_path.startswith(f"{p}/") for p in CATALOG_NO_CACHE_PREFIXES):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"

    return response


# Public unauthenticated endpoints exempt from CSRF checks
CSRF_EXEMPT_PATHS = {
    "/api/auth/login",
    "/api/auth/login/2fa",
    "/api/auth/session/migrate",
    "/api/customer/auth/signup/initiate",
    "/api/customer/auth/signup/verify-otp",
    "/api/customer/auth/signup/resend-otp",
    "/api/customer/auth/signup/complete",
    "/api/customer/auth/login",
    "/api/customer/auth/session/migrate",
    "/api/customer/auth/forgot-password",
    "/api/customer/auth/verify-reset-token",
    "/api/customer/auth/reset-password",
    "/api/orders/delivery-charge",
    "/api/delivery-charge",
    "/api/offers/coupons/validate",
    "/api/orders/razorpay/verify",
    "/api/orders/razorpay/verify-payment",
}


def _active_cookies_for_path(request: Request) -> tuple[str, ...]:
    """Return cookie names that actually authenticate the requested path."""
    path = request.url.path.rstrip("/").lower() or "/"
    if path in ("/api/orders", "/api/orders/razorpay/create-order", "/api/orders/razorpay/payment-failed") or path.startswith("/api/customer/"):
        return ("customer_token",)
    return ("admin_token", "customer_token")


def is_cookie_authenticated_request(request: Request) -> bool:
    """
    Determine if the incoming mutation request is authenticating via ambient browser cookies
    and thus subject to CSRF Origin/Referer + CSRF-token verification.
    """
    path = request.url.path.rstrip("/").lower() or "/"
    if path in CSRF_EXEMPT_PATHS or path.startswith("/api/webhooks"):
        return False

    auth_header = request.headers.get("authorization")
    if auth_header and auth_header.lower().startswith("bearer "):
        return False

    return any(bool(request.cookies.get(name)) for name in _active_cookies_for_path(request))


def _extract_token_csrf_hash(request: Request) -> str:
    """If the active cookie JWT carries a bound csrf hash, return it."""
    for cookie_name in _active_cookies_for_path(request):
        tok = request.cookies.get(cookie_name)
        if tok:
            payload = decode_access_token(tok)
            if payload and payload.get("csrf"):
                return str(payload["csrf"])
    return ""


def _get_active_csrf_cookie(request: Request) -> Optional[str]:
    """Return the CSRF cookie paired with the active session context (isolating admin vs customer)."""
    active_cookies = _active_cookies_for_path(request)
    if "admin_token" in active_cookies and request.cookies.get("admin_token"):
        return request.cookies.get("admin_csrf_token") or request.cookies.get("csrf_token")
    if "customer_token" in active_cookies and request.cookies.get("customer_token"):
        return request.cookies.get("customer_csrf_token") or request.cookies.get("csrf_token")
    return (
        request.cookies.get("csrf_token")
        or request.cookies.get("admin_csrf_token")
        or request.cookies.get("customer_csrf_token")
    )


# Security Headers Middleware (outermost custom middleware so all responses including 403/500 receive headers)
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    return _apply_security_headers(response, request.url.path)


# CSRF, Origin, and Double-Submit CSRF Token Verification for Cookie-Authenticated Mutations
@app.middleware("http")
async def verify_csrf_and_origin(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        if is_cookie_authenticated_request(request):
            origin = request.headers.get("origin")
            referer = request.headers.get("referer")

            if not origin and not referer:
                return _apply_security_headers(
                    JSONResponse(
                        status_code=403,
                        content={"detail": "Cross-Origin Request Blocked: Missing Origin and Referer headers."}
                    ),
                    request.url.path
                )

            if origin:
                clean_origin = origin.strip().rstrip("/")
                if clean_origin.lower() == "null" or clean_origin not in CORS_ORIGINS:
                    return _apply_security_headers(
                        JSONResponse(
                            status_code=403,
                            content={"detail": "Cross-Origin Request Blocked: Unauthorized Origin."}
                        ),
                        request.url.path
                    )

            if referer:
                try:
                    ref_parts = urlparse(referer)
                    if not ref_parts.scheme or not ref_parts.netloc:
                        return _apply_security_headers(
                            JSONResponse(
                                status_code=403,
                                content={"detail": "Cross-Origin Request Blocked: Malformed Referer."}
                            ),
                            request.url.path
                        )
                    ref_origin = f"{ref_parts.scheme}://{ref_parts.netloc}"
                    if ref_origin not in CORS_ORIGINS:
                        return _apply_security_headers(
                            JSONResponse(
                                status_code=403,
                                content={"detail": "Cross-Origin Request Blocked: Unauthorized Referer."}
                            ),
                            request.url.path
                        )
                except Exception:
                    return _apply_security_headers(
                        JSONResponse(
                            status_code=403,
                            content={"detail": "Cross-Origin Request Blocked: Malformed Referer."}
                        ),
                        request.url.path
                    )

            # Enforce X-CSRF-Token when session was issued with a CSRF cookie or bound JWT csrf hash
            csrf_cookie = _get_active_csrf_cookie(request)
            token_csrf_hash = _extract_token_csrf_hash(request)
            if csrf_cookie or token_csrf_hash:
                header_csrf = request.headers.get("x-csrf-token") or ""
                if not header_csrf:
                    return _apply_security_headers(
                        JSONResponse(
                            status_code=403,
                            content={"detail": "CSRF verification failed: Missing X-CSRF-Token header."}
                        ),
                        request.url.path
                    )
                if csrf_cookie and not secrets.compare_digest(header_csrf, csrf_cookie):
                    return _apply_security_headers(
                        JSONResponse(
                            status_code=403,
                            content={"detail": "CSRF verification failed: Invalid X-CSRF-Token."}
                        ),
                        request.url.path
                    )
                if token_csrf_hash and not secrets.compare_digest(hash_secret_hmac(header_csrf), token_csrf_hash):
                    return _apply_security_headers(
                        JSONResponse(
                            status_code=403,
                            content={"detail": "CSRF verification failed: Session CSRF mismatch."}
                        ),
                        request.url.path
                    )

    return await call_next(request)


# CORS Configuration (registered after HTTP middlewares so CORS runs outermost)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-CSRF-Token", "X-Auth-Mode", "X-Admin-Password", "X-Admin-Confirm"],
)

# Serve uploaded static images
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")

# Include all modular routers
app.include_router(auth.router)
app.include_router(customer_auth.router)
app.include_router(products.router)
app.include_router(categories.router)
app.include_router(orders.router)
app.include_router(customers.router)
app.include_router(reviews.router)
app.include_router(offers.router)
app.include_router(homepage.router)
app.include_router(settings.router)
app.include_router(navigation.router)
app.include_router(pages.router)
app.include_router(media.router)
app.include_router(upload.router)
app.include_router(dashboard.router)
app.include_router(backup.router)
app.include_router(webhooks.router)


@app.get("/", tags=["Root"])
def root():
    return {
        "brand": "Dazzle by Dua",
        "tagline": "Fine Jewellery",
        "api_status": "Online & Operational",
        "database": "MongoDB (Motor)",
        "version": "1.3.0"
    }


@app.get("/health", tags=["Health"])
async def health():
    """Minimal public health-check endpoint."""
    db_health = await check_db_health()
    db_status = "connected" if db_health.get("connected", False) else "disconnected"
    return {
        "status": "ok",
        "database": db_status
    }


@app.get("/api/health", tags=["Health"])
async def health_check():
    """Safe service health check without exposing internal credentials or error strings."""
    from app.cloudinary_service import get_cloudinary_health
    from app.razorpay_service import get_razorpay_status
    db_health = await check_db_health()
    cloud_health = get_cloudinary_health()
    rzp_health = get_razorpay_status()
    return {
        "status": "ok",
        "service": "dazzle-backend",
        "database": {
            "status": db_health.get("status"),
            "connected": db_health.get("connected", False),
        },
        "cloudinary": {
            "status": cloud_health.get("status"),
            "configured": cloud_health.get("configured", False),
            "verified": cloud_health.get("verified", False),
        },
        "razorpay": {
            "configured": rzp_health.get("configured", False),
            "verified": rzp_health.get("verified", False),
            "status": rzp_health.get("status"),
        }
    }


@app.get("/api/health/cloudinary", tags=["Health"])
async def cloudinary_health(admin: dict = Depends(get_current_admin)):
    """Admin-only detailed Cloudinary health check."""
    from app.cloudinary_service import get_cloudinary_health
    return get_cloudinary_health()


@app.get("/api/health/razorpay", tags=["Health"])
async def razorpay_health(admin: dict = Depends(get_current_admin)):
    """Admin-only detailed Razorpay health check."""
    from app.razorpay_service import get_razorpay_status
    return get_razorpay_status()
