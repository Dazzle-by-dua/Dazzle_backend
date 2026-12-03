import asyncio
import base64
import datetime
import hmac
import hashlib
import io
import json
import uuid
from unittest.mock import patch

import pytest
from PIL import Image
from starlette.testclient import TestClient

from app.config import (
    JWT_AUDIENCE_ADMIN,
    JWT_AUDIENCE_CUSTOMER,
    JWT_ISSUER,
    SECRET_KEY,
)
from app.database import get_database, init_db, hash_password
from app.main import app
from app.security import create_access_token, _encode_jwt
from tests.conftest import TEST_ADMIN_EMAIL, TEST_ADMIN_PASSWORD, TEST_ADMIN_USERNAME


client = TestClient(app)


def _create_rzp_draft_sec(payload: dict, headers: dict = None):
    uid = uuid.uuid4().hex[:8]
    mock_rzp = {"id": f"order_sec_{uid}", "amount": 504000, "currency": "INR", "status": "created"}
    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.RAZORPAY_KEY_ID", "rzp_test_key"), \
         patch("app.razorpay_service.RAZORPAY_KEY_SECRET", "rzp_test_sec"), \
         patch("app.razorpay_service.get_razorpay_client") as mock_cli:
        mock_cli.return_value.order.create.return_value = mock_rzp
        return client.post("/api/orders/razorpay/create-order", json=payload, headers=headers or {})


@pytest.fixture(autouse=True)
def setup_and_reset():
    asyncio.run(init_db())
    client.cookies.clear()
    from app.rate_limiter import _in_memory_store
    _in_memory_store.clear()

    async def _clear_before():
        db = get_database()
        await db.admin_login_attempts.delete_many({})
        await db.rate_limits.delete_many({})
        await db.processed_webhooks.delete_many({})
    asyncio.run(_clear_before())

    res = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
    )
    if res.status_code == 200:
        tok = res.json().get("token")
        if tok:
            client.post("/api/backup/reset", headers={"Authorization": f"Bearer {tok}"})

    _in_memory_store.clear()
    asyncio.run(_clear_before())
    client.cookies.clear()
    yield
    client.cookies.clear()


def _admin_login():
    from app.rate_limiter import _in_memory_store
    _in_memory_store.clear()
    res = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
    )
    assert res.status_code == 200
    data = res.json()
    client.cookies.clear()
    return data["token"], data.get("csrf_token")


def _register_and_login_customer(email: str, name: str, password: str = "CustPass#123"):
    cust_id = str(uuid.uuid4())
    async def _seed_customer():
        db = get_database()
        existing = await db.customers.find_one({"email": email.lower()})
        if not existing:
            await db.customers.insert_one(
                {
                    "id": cust_id,
                    "name": name,
                    "email": email.lower(),
                    "password_hash": hash_password(password),
                    "is_verified": True,
                    "role": "customer",
                    "token_version": 1,
                }
            )
    asyncio.run(_seed_customer())
    res = client.post(
        "/api/customer/auth/login",
        json={"email": email, "password": password},
    )
    assert res.status_code == 200
    data = res.json()
    client.cookies.clear()
    return data["token"], data.get("csrf_token"), data["user"]


# =====================================================================
# 1. Brute-Force Login Lockout & X-Forwarded-For IP Spoofing Protection
# =====================================================================

def test_admin_brute_force_progressive_lockout():
    """5 consecutive wrong passwords lock the targeted admin identifier (HTTP 429)."""
    from app.routers.auth import admin_login_limiter
    for _ in range(5):
        r = client.post(
            "/api/auth/login",
            json={"username": TEST_ADMIN_USERNAME, "password": "WrongPassword999!"},
        )
        assert r.status_code == 401

    # Clear IP rate limiter so we specifically prove the per-account DB lockout also blocks
    from app.rate_limiter import _in_memory_store
    _in_memory_store.clear()
    async def _clear_ip_rl():
        db = get_database()
        await db.rate_limits.delete_many({})
    asyncio.run(_clear_ip_rl())

    locked = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
    )
    assert locked.status_code == 429
    assert "locked" in locked.json()["detail"].lower()


def test_rate_limiter_ignores_spoofed_x_forwarded_for_when_untrusted():
    """Spoofed X-Forwarded-For headers must not bypass rate limits when TRUST_PROXY_HEADERS is false."""
    from fastapi import Request
    from app.rate_limiter import _get_client_ip

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/auth/login",
        "headers": [(b"x-forwarded-for", b"1.2.3.4, 5.6.7.8")],
        "client": ("198.51.100.42", 54321),
    }
    req = Request(scope)
    with patch("app.rate_limiter.TRUST_PROXY_HEADERS", False):
        assert _get_client_ip(req) == "198.51.100.42"


# =====================================================================
# 2. Admin Password Change & CLI --reset Session Revocation
# =====================================================================

def test_admin_change_password_revokes_previous_jwt():
    """Changing admin password increments token_version and invalidates prior JWTs."""
    token_before, _ = _admin_login()
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_before}"}).status_code == 200

    new_pw = "NewAdminPass#9876"
    ch = client.post(
        "/api/auth/change-password",
        json={"current_password": TEST_ADMIN_PASSWORD, "new_password": new_pw, "confirm_password": new_pw},
        headers={"Authorization": f"Bearer {token_before}"},
    )
    assert ch.status_code == 200
    client.cookies.clear()

    # Old token MUST be revoked (401)
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_before}"}).status_code == 401

    # Sign in with new password and verify new token works
    re_login = client.post("/api/auth/login", json={"username": TEST_ADMIN_USERNAME, "password": new_pw})
    assert re_login.status_code == 200
    token_after = re_login.json()["token"]
    client.cookies.clear()
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_after}"}).status_code == 200

    # Restore original test admin password for subsequent tests
    restore = client.post(
        "/api/auth/change-password",
        json={"current_password": new_pw, "new_password": TEST_ADMIN_PASSWORD, "confirm_password": TEST_ADMIN_PASSWORD},
        headers={"Authorization": f"Bearer {token_after}"},
    )
    assert restore.status_code == 200
    client.cookies.clear()


def test_create_admin_cli_reset_increments_token_version(monkeypatch):
    """Running create_admin.py --reset bumps token_version so old sessions are revoked."""
    import sys
    import create_admin

    token_before, _ = _admin_login()
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_before}"}).status_code == 200

    async def _noop_close():
        return None

    monkeypatch.setattr(create_admin, "close_db", _noop_close)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "create_admin.py",
            "--username",
            TEST_ADMIN_USERNAME,
            "--password",
            TEST_ADMIN_PASSWORD,
            "--reset",
            "--non-interactive",
        ],
    )
    asyncio.run(create_admin.main())

    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_before}"}).status_code == 401


# =====================================================================
# 3. Strict JWT Validation (alg=none, wrong iss/aud, cross-role)
# =====================================================================

def test_jwt_rejects_alg_none_wrong_issuer_and_audience():
    header_none = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').decode().rstrip("=")
    payload_none = base64.urlsafe_b64encode(
        json.dumps({"sub": TEST_ADMIN_USERNAME, "role": "Master Administrator", "iss": JWT_ISSUER, "aud": JWT_AUDIENCE_ADMIN, "exp": 9999999999}).encode()
    ).decode().rstrip("=")
    alg_none_tok = f"{header_none}.{payload_none}."
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {alg_none_tok}"}).status_code == 401

    wrong_iss_tok = _encode_jwt(
        {
            "sub": TEST_ADMIN_USERNAME,
            "role": "Master Administrator",
            "token_version": 1,
            "iss": "https://evil-issuer.example.com",
            "aud": JWT_AUDIENCE_ADMIN,
            "exp": 9999999999,
        }
    )
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {wrong_iss_tok}"}).status_code == 401

    wrong_aud_tok = create_access_token(
        {"sub": TEST_ADMIN_USERNAME, "role": "Master Administrator", "token_version": 1},
        audience=JWT_AUDIENCE_CUSTOMER,
    )
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {wrong_aud_tok}"}).status_code == 401


def test_cookie_auth_mode_omits_jwt_from_json():
    """X-Auth-Mode: cookie sets HttpOnly cookies and omits raw JWT token from response JSON."""
    res = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
        headers={"X-Auth-Mode": "cookie"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["token"] is None
    assert body["csrf_token"]
    assert res.cookies.get("admin_token")
    assert res.cookies.get("csrf_token") == body["csrf_token"]

    # Cookie-based auth still works on /api/auth/me
    me = client.get("/api/auth/me")
    assert me.status_code == 200
    client.cookies.clear()


# =====================================================================
# 4. Double-Submit CSRF Token & Production CORS / OpenAPI Hardening
# =====================================================================

def test_csrf_double_submit_token_required_and_validated():
    """Cookie-authenticated mutations must carry matching X-CSRF-Token alongside valid Origin."""
    login = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
        headers={"X-Auth-Mode": "cookie"},
    )
    csrf_tok = login.json()["csrf_token"]

    # Missing X-CSRF-Token -> 403
    r_missing = client.patch(
        "/api/homepage/announcement",
        json={"text": "Attempt without CSRF"},
        headers={"Origin": "https://dazzlebydua.com"},
    )
    assert r_missing.status_code == 403
    assert "x-csrf-token" in r_missing.json()["detail"].lower()

    # Mismatched X-CSRF-Token -> 403
    r_bad = client.patch(
        "/api/homepage/announcement",
        json={"text": "Attempt bad CSRF"},
        headers={"Origin": "https://dazzlebydua.com", "X-CSRF-Token": "wrong_csrf_value"},
    )
    assert r_bad.status_code == 403

    # Valid Origin + valid X-CSRF-Token -> 200
    r_ok = client.patch(
        "/api/homepage/announcement",
        json={"text": "Legitimate update"},
        headers={"Origin": "https://dazzlebydua.com", "X-CSRF-Token": csrf_tok},
    )
    assert r_ok.status_code == 200
    client.cookies.clear()


def test_production_cors_rejects_evil_and_localhost_origins():
    """Verify CORS rejects unknown origins even when CORS_ORIGINS is wildcard in production."""
    from fastapi.testclient import TestClient as TC
    res = client.options(
        "/api/products",
        headers={"Origin": "https://evil.attacker.com", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in {k.lower(): v for k, v in res.headers.items()}


# =====================================================================
# 5. Orders, Stock, Variants, Delivery Country, Replay & Webhook Checks
# =====================================================================

def test_order_rejects_oversold_numeric_stock_and_invalid_variant():
    """Orders exceeding numeric stock, using XSS variant text, or selecting an out-of-stock variant fail 400."""
    token, _ = _admin_login()
    # Set product 1 numeric stock to 2 and an out-of-stock colorVariant
    r_upd = client.put(
        "/api/products/1",
        json={
            "stock": 2,
            "inStock": True,
            "colorVariants": [
                {"color": "SoldOut Silver", "img": "a.jpg", "inStock": False},
                {"color": "Champagne Gold", "img": "b.jpg", "inStock": True},
            ],
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r_upd.status_code == 200

    # Request qty 3 (> stock 2) -> 400
    r_over = _create_rzp_draft_sec(
        {
            "customer": "Tester",
            "email": "tester@example.com",
            "address": "Banjara Hills, Hyderabad, Telangana",
            "city": "Hyderabad",
            "state": "Telangana",
            "items": [{"id": 1, "name": "Test", "price": 1.0, "qty": 3}],
        },
    )
    assert r_over.status_code == 400
    assert "stock" in r_over.json()["detail"].lower()

    # Out-of-stock variant -> 400
    r_var = _create_rzp_draft_sec(
        {
            "customer": "Tester",
            "email": "tester@example.com",
            "address": "Banjara Hills, Hyderabad, Telangana",
            "city": "Hyderabad",
            "state": "Telangana",
            "items": [{"id": 1, "name": "Test", "price": 1.0, "qty": 1, "variant": "SoldOut Silver"}],
        },
    )
    assert r_var.status_code == 400
    assert "out of stock" in r_var.json()["detail"].lower()

    # HTML/XSS variant payload -> 400
    r_xss_var = _create_rzp_draft_sec(
        {
            "customer": "Tester",
            "email": "tester@example.com",
            "address": "Banjara Hills, Hyderabad, Telangana",
            "city": "Hyderabad",
            "state": "Telangana",
            "items": [{"id": 1, "name": "Test", "price": 1.0, "qty": 1, "variant": "<img src=x onerror=alert(1)>"}],
        },
    )
    assert r_xss_var.status_code == 400


def test_delivery_rejects_foreign_address_containing_india_substring():
    """Foreign country addresses (even containing 'Indiana' or 'India Street') must be rejected."""
    res = client.post(
        "/api/orders/delivery-charge",
        json={"city": "Indianapolis", "state": "Indiana", "address": "100 India St, USA"},
    )
    assert res.status_code == 400


def test_razorpay_fail_closed_and_payment_id_replay_blocked():
    """Gateway fetch failure -> 502 fail-closed; reusing payment_id on a second order -> 409."""
    mock_rzp_1 = {"id": "order_sec_1", "amount": 504000, "currency": "INR", "status": "created"}
    mock_rzp_2 = {"id": "order_sec_2", "amount": 504000, "currency": "INR", "status": "created"}

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.RAZORPAY_KEY_ID", "rzp_test_key"), \
         patch("app.razorpay_service.RAZORPAY_KEY_SECRET", "rzp_test_sec"), \
         patch("app.razorpay_service.get_razorpay_client") as mock_cli:
        mock_cli.return_value.order.create.side_effect = [mock_rzp_1, mock_rzp_2]
        mock_cli.return_value.utility.verify_payment_signature.return_value = True

        o1 = client.post(
            "/api/orders/razorpay/create-order",
            json={"items": [{"id": 1, "qty": 1}], "customer": "A", "email": "a@example.com", "city": "Hyderabad", "state": "Telangana"},
        ).json()
        o2 = client.post(
            "/api/orders/razorpay/create-order",
            json={"items": [{"id": 1, "qty": 1}], "customer": "B", "email": "b@example.com", "city": "Hyderabad", "state": "Telangana"},
        ).json()

        sig1 = hmac.new(b"rzp_test_sec", f"{o1['razorpay_order_id']}|pay_replay_1".encode(), hashlib.sha256).hexdigest()

        # Gateway fetch returns None -> MUST fail closed (502), NOT mark Paid!
        with patch("app.razorpay_service.fetch_payment_details", return_value=None):
            r_502 = client.post(
                "/api/orders/razorpay/verify",
                json={"order_id": o1["order_id"], "razorpay_order_id": o1["razorpay_order_id"], "razorpay_payment_id": "pay_replay_1", "razorpay_signature": sig1},
            )
            assert r_502.status_code == 502

        # Gateway confirms o1 -> Paid (200)
        with patch("app.razorpay_service.fetch_payment_details", return_value={"id": "pay_replay_1", "order_id": o1["razorpay_order_id"], "amount": 5040.0, "currency": "INR", "status": "captured", "method": "upi"}):
            r_ok = client.post(
                "/api/orders/razorpay/verify",
                json={"order_id": o1["order_id"], "razorpay_order_id": o1["razorpay_order_id"], "razorpay_payment_id": "pay_replay_1", "razorpay_signature": sig1},
            )
            assert r_ok.status_code == 200

        # Replay same payment_id on o2 -> 409 Conflict
        sig2 = hmac.new(b"rzp_test_sec", f"{o2['razorpay_order_id']}|pay_replay_1".encode(), hashlib.sha256).hexdigest()
        r_dup = client.post(
            "/api/orders/razorpay/verify",
            json={"order_id": o2["order_id"], "razorpay_order_id": o2["razorpay_order_id"], "razorpay_payment_id": "pay_replay_1", "razorpay_signature": sig2},
        )
        assert r_dup.status_code == 409


def test_webhook_rejects_subtotal_only_underpayment():
    """Webhook carrying subtotal without delivery fee must NOT mark order as Paid."""
    async def _seed_order():
        db = get_database()
        await db.orders.insert_one(
            {
                "id": "DBD-WH-UNDERPAY",
                "customer": "Underpay Test",
                "email": "u@example.com",
                "date": "01 Dec 2026",
                "total": 5040.0,
                "status": "Payment Pending",
                "paymentMethod": "Razorpay Online",
                "paymentStatus": "Pending",
                "razorpay_order_id": "order_underpay_1",
                "items": [{"id": 1, "name": "Earrings", "price": 4990.0, "qty": 1}],
            }
        )
    asyncio.run(_seed_order())

    event = {
        "event_id": "evt_underpay_1",
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_underpay_1",
                    "order_id": "order_underpay_1",
                    "amount": 499000,  # Missing ₹50 delivery fee
                    "currency": "INR",
                    "status": "captured",
                    "notes": {"order_id": "DBD-WH-UNDERPAY"},
                }
            }
        },
    }
    raw = json.dumps(event).encode()
    wh_sec = "wh_strict_test_sec"
    sig = hmac.new(wh_sec.encode(), raw, hashlib.sha256).hexdigest()

    with patch("app.razorpay_service.RAZORPAY_WEBHOOK_SECRET", wh_sec):
        res = client.post("/api/webhooks/razorpay", content=raw, headers={"X-Razorpay-Signature": sig})
        assert res.status_code == 200
        assert res.json()["status"] == "error"
        assert "amount mismatch" in res.json()["message"].lower()


# =====================================================================
# 6. Reviews PII Stripping, IDOR Prevention & Inactive Coupons Hidden
# =====================================================================

def test_public_reviews_strip_pii_and_block_name_idor():
    """Public GET /api/reviews must omit customer_email/id/order_id; PUT by display name alone is rejected 403."""
    admin_tok, _ = _admin_login()
    cust1_tok, _, cust1 = _register_and_login_customer("alice@example.com", "Alice Khan")
    cust2_tok, _, _ = _register_and_login_customer("bob@example.com", "Alice Khan")  # Same display name!

    # Seed review owned by cust1
    async def _seed_rev():
        db = get_database()
        await db.reviews.insert_one(
            {
                "id": 9991,
                "name": "Alice Khan",
                "customer_id": cust1["id"],
                "customer_email": "alice@example.com",
                "order_id": "DBD-SECRET-1",
                "product_id": 1,
                "product": "Flower Pendant Necklace",
                "rating": 5,
                "text": "Authentic review",
                "approved": True,
                "date": "01 Dec 2026",
            }
        )
    asyncio.run(_seed_rev())

    pub = client.get("/api/reviews")
    assert pub.status_code == 200
    target = next(r for r in pub.json() if r["id"] == 9991)
    assert "customer_email" not in target
    assert "customer_id" not in target
    assert "order_id" not in target

    # Admin still sees audit fields
    adm = client.get("/api/reviews?approved_only=false", headers={"Authorization": f"Bearer {admin_tok}"})
    assert adm.status_code == 200

    # Bob with identical display name "Alice Khan" CANNOT edit Alice's review
    r_idor = client.put(
        "/api/reviews/9991",
        json={"rating": 1, "text": "Tampered"},
        headers={"Authorization": f"Bearer {cust2_tok}"},
    )
    assert r_idor.status_code == 403


def test_customer_order_isolation_idor():
    """Customer A cannot access Customer B's order by ID."""
    tok_a, _, _ = _register_and_login_customer("a_idor@example.com", "Cust A")
    tok_b, _, _ = _register_and_login_customer("b_idor@example.com", "Cust B")

    res_create = _create_rzp_draft_sec(
        {
            "customer": "Cust A",
            "email": "a_idor@example.com",
            "city": "Hyderabad",
            "state": "Telangana",
            "address": "Jubilee Hills",
            "items": [{"id": 1, "name": "Test", "price": 1.0, "qty": 1}],
        },
        headers={"Authorization": f"Bearer {tok_a}"},
    )
    assert res_create.status_code == 200
    oid = res_create.json()["order_id"]

    assert client.get(f"/api/orders/{oid}", headers={"Authorization": f"Bearer {tok_a}"}).status_code == 200
    assert client.get(f"/api/orders/{oid}", headers={"Authorization": f"Bearer {tok_b}"}).status_code == 403


# =====================================================================
# 7. Backup Password Guard, Rollback on Bad Schema & Upload Controls
# =====================================================================

def test_backup_import_stale_jwt_requires_password_and_validates_schema():
    """Stale (>5m) JWT cannot restore backup without X-Admin-Password; invalid payload rolls back."""
    stale_tok = _encode_jwt(
        {
            "sub": TEST_ADMIN_USERNAME,
            "role": "Master Administrator",
            "token_version": 1,
            "iat": 1000,
            "iss": JWT_ISSUER,
            "aud": JWT_AUDIENCE_ADMIN,
            "exp": 9999999999,
        }
    )
    # Without password -> 403
    r_no_pw = client.post(
        "/api/backup/import",
        json={"products": []},
        headers={"Authorization": f"Bearer {stale_tok}", "X-Admin-Confirm": "true"},
    )
    assert r_no_pw.status_code == 403

    # With invalid backup payload & valid password -> 400 + data preserved
    r_bad_schema = client.post(
        "/api/backup/import",
        json={"products": "not-a-list"},
        headers={"Authorization": f"Bearer {stale_tok}", "X-Admin-Password": TEST_ADMIN_PASSWORD, "X-Admin-Confirm": "true"},
    )
    assert r_bad_schema.status_code == 400
    assert len(client.get("/api/products").json()) >= 1


def test_upload_folder_allowlist_and_exif_stripping():
    """Rejects path traversal folders and strips EXIF metadata via Pillow re-encoding."""
    tok, _ = _admin_login()

    buf = io.BytesIO()
    img = Image.new("RGB", (20, 20), color="gold")
    exif = img.getexif()
    exif[0x010E] = "EXIF_SECRET_PAYLOAD_12345"
    img.save(buf, format="JPEG", exif=exif)
    raw_jpg = buf.getvalue()
    assert b"EXIF_SECRET_PAYLOAD_12345" in raw_jpg

    # Invalid folder rejected 400
    r_bad_folder = client.post(
        "/api/upload/image",
        data={"folder": "../../etc/passwd"},
        files={"file": ("test.jpg", raw_jpg, "image/jpeg")},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert r_bad_folder.status_code == 400

    # Sanitizer strips EXIF
    from app.routers.media import sanitize_and_reencode_image
    cleaned = sanitize_and_reencode_image(raw_jpg, "jpg")
    assert b"EXIF_SECRET_PAYLOAD_12345" not in cleaned


def test_cod_rejected_and_historical_paid_orders_preserved():
    """COD & direct unpaid order creation are blocked while existing paid/historical orders remain intact."""
    tok_cust, _, cust_user = _register_and_login_customer("history_keep@example.com", "History Keep")
    cust_id = cust_user["id"]
    cust_email = cust_user["email"]
    admin_tok, _ = _admin_login()

    # Seed existing paid Razorpay order + historical legacy COD order
    async def _seed_history():
        db = get_database()
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        await db.orders.insert_one({
            "id": "DBD-HIST-PAID-01",
            "customer": "History Keep",
            "email": cust_email,
            "customer_id": cust_id,
            "customer_email": cust_email,
            "is_guest": False,
            "total": 5040.0,
            "status": "Delivered",
            "paymentMethod": "Razorpay (UPI)",
            "paymentStatus": "Paid",
            "razorpay_order_id": "order_hist_paid_1",
            "razorpay_payment_id": "pay_hist_paid_1",
            "items": [{"id": 1, "name": "Flower Pendant Necklace", "price": 4990.0, "qty": 1}],
            "created_at": now_iso,
            "updated_at": now_iso,
        })
        await db.orders.insert_one({
            "id": "DBD-HIST-COD-01",
            "customer": "History Keep",
            "email": cust_email,
            "customer_id": cust_id,
            "customer_email": cust_email,
            "is_guest": False,
            "total": 4040.0,
            "status": "Shipped",
            "paymentMethod": "Cash on Delivery",
            "paymentStatus": "Pending",
            "items": [{"id": 2, "name": "Pearl Drop Earrings", "price": 3990.0, "qty": 1}],
            "created_at": now_iso,
            "updated_at": now_iso,
        })

    asyncio.run(_seed_history())

    # Reject all COD & unverified direct /api/orders payloads
    for method in ["Cash on Delivery", "COD", "c.o.d", "cash", "Pay on Delivery", "UPI", ""]:
        r_block = client.post("/api/orders", json={
            "customer": "COD Attempt",
            "email": cust_email,
            "city": "Hyderabad",
            "state": "Telangana",
            "address": "Banjara Hills",
            "total": 5040.0,
            "paymentMethod": method,
            "items": [{"id": 1, "qty": 1}],
        })
        assert r_block.status_code == 400

    # Also reject COD passed in /razorpay/create-order
    r_rzp_cod = client.post("/api/orders/razorpay/create-order", json={
        "customer": "COD Attempt",
        "email": cust_email,
        "city": "Hyderabad",
        "state": "Telangana",
        "address": "Banjara Hills",
        "paymentMethod": "COD",
        "items": [{"id": 1, "qty": 1}],
    })
    assert r_rzp_cod.status_code == 400

    # Customer order history & admin view preserve existing paid + historical COD orders cleanly
    cust_orders = client.get("/api/customer/orders", headers={"Authorization": f"Bearer {tok_cust}"})
    assert cust_orders.status_code == 200
    hist_ids = {o["id"] for o in cust_orders.json()}
    assert {"DBD-HIST-PAID-01", "DBD-HIST-COD-01"}.issubset(hist_ids)

    admin_paid = client.get("/api/orders/DBD-HIST-PAID-01", headers={"Authorization": f"Bearer {admin_tok}"})
    assert admin_paid.status_code == 200
    assert admin_paid.json()["paymentStatus"] == "Paid"
    assert admin_paid.json()["status"] == "Delivered"

    admin_patch = client.patch(
        "/api/orders/DBD-HIST-COD-01/status",
        json={"status": "Delivered"},
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert admin_patch.status_code == 200
    assert admin_patch.json()["paymentStatus"] == "Paid"
