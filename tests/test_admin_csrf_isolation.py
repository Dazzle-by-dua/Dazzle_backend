import asyncio
import datetime
import uuid

import pytest
from starlette.testclient import TestClient

from app.database import get_database, init_db, hash_password
from app.main import app
from tests.conftest import TEST_ADMIN_PASSWORD, TEST_ADMIN_USERNAME


client = TestClient(app)
ORIGIN = "https://dazzlebydua.com"


@pytest.fixture(autouse=True)
def setup_csrf_test_db():
    asyncio.run(init_db())
    client.cookies.clear()
    from app.rate_limiter import _in_memory_store
    _in_memory_store.clear()

    async def _clean():
        db = get_database()
        await db.admin_login_attempts.delete_many({})
        await db.rate_limits.delete_many({})

    asyncio.run(_clean())
    yield
    client.cookies.clear()


def _seed_cod_order() -> str:
    order_id = f"ORD-CSRF-{uuid.uuid4().hex[:6].upper()}"
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    async def _insert():
        db = get_database()
        await db.orders.insert_one(
            {
                "id": order_id,
                "customer": "CSRF Test Customer",
                "email": "csrf-customer@example.com",
                "phone": "9876543210",
                "address": "123 Pearl Street",
                "city": "Hyderabad",
                "state": "Telangana",
                "pincode": "500034",
                "items": [{"id": 1, "name": "Test Ring", "price": 999.0, "qty": 1}],
                "subtotal": 999.0,
                "deliveryCharge": 0.0,
                "discount": 0.0,
                "total": 999.0,
                "status": "Processing",
                "paymentMethod": "Cash on Delivery",
                "paymentStatus": "Pending",
                "date": "2026-12-03",
                "created_at": now_iso,
                "updated_at": now_iso,
            }
        )

    asyncio.run(_insert())
    return order_id


def _seed_customer(email: str, password: str = "CustPass#123"):
    async def _insert():
        db = get_database()
        await db.customers.delete_many({"email": email.lower()})
        await db.customers.insert_one(
            {
                "id": str(uuid.uuid4()),
                "name": "Same Browser Customer",
                "email": email.lower(),
                "password_hash": hash_password(password),
                "is_verified": True,
                "role": "customer",
                "token_version": 1,
            }
        )

    asyncio.run(_insert())


def test_admin_order_status_delivered_csrf_validation():
    order_id = _seed_cod_order()

    login = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
        headers={"X-Auth-Mode": "cookie"},
    )
    assert login.status_code == 200
    admin_csrf = login.json()["csrf_token"]
    assert client.cookies.get("admin_csrf_token") == admin_csrf
    assert client.cookies.get("csrf_token") == admin_csrf

    # Missing X-CSRF-Token must still fail 403
    r_missing = client.patch(
        f"/api/orders/{order_id}/status",
        json={"status": "Delivered"},
        headers={"Origin": ORIGIN},
    )
    assert r_missing.status_code == 403
    assert "x-csrf-token" in r_missing.json()["detail"].lower()

    # Invalid X-CSRF-Token must still fail 403
    r_invalid = client.patch(
        f"/api/orders/{order_id}/status",
        json={"status": "Delivered"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": "stale_wrong_token"},
    )
    assert r_invalid.status_code == 403
    assert "invalid x-csrf-token" in r_invalid.json()["detail"].lower()

    # Valid X-CSRF-Token succeeds and marks COD order Delivered + Paid
    r_ok = client.patch(
        f"/api/orders/{order_id}/status",
        json={"status": "Delivered"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": admin_csrf},
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["status"] == "Delivered"
    assert body["paymentStatus"] == "Paid"


def test_customer_login_and_logout_do_not_clobber_admin_csrf_cookie():
    order_id = _seed_cod_order()
    cust_email = f"samebrowser-{uuid.uuid4().hex[:6]}@example.com"
    _seed_customer(cust_email)

    # 1. Admin logs in via cookies
    admin_login = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
        headers={"X-Auth-Mode": "cookie"},
    )
    assert admin_login.status_code == 200
    admin_csrf = admin_login.json()["csrf_token"]

    # 2. Same browser session logs in as customer on storefront
    cust_login = client.post(
        "/api/customer/auth/login",
        json={"email": cust_email, "password": "CustPass#123"},
        headers={"Origin": ORIGIN, "X-Auth-Mode": "cookie"},
    )
    assert cust_login.status_code == 200
    cust_csrf = cust_login.json()["csrf_token"]
    assert cust_csrf != admin_csrf

    # 3. Admin order status mutation still succeeds with admin CSRF token!
    r_delivered = client.patch(
        f"/api/orders/{order_id}/status",
        json={"status": "Delivered"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": admin_csrf},
    )
    assert r_delivered.status_code == 200
    assert r_delivered.json()["status"] == "Delivered"

    # 4. Customer logs out on same browser — must not break admin CSRF
    cust_logout = client.post(
        "/api/customer/auth/logout",
        headers={"Origin": ORIGIN, "X-CSRF-Token": cust_csrf},
    )
    assert cust_logout.status_code == 200

    r_shipped = client.patch(
        f"/api/orders/{order_id}/status",
        json={"status": "Shipped"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": admin_csrf},
    )
    assert r_shipped.status_code == 200
    assert r_shipped.json()["status"] == "Shipped"


def test_admin_csrf_endpoint_repairs_desynced_cookie_and_allows_retry():
    order_id = _seed_cod_order()

    admin_login = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
        headers={"X-Auth-Mode": "cookie"},
    )
    assert admin_login.status_code == 200

    # Simulate legacy overwritten/corrupted CSRF cookies in browser while admin_token remains valid
    # Preserve existing admin_token and replace cookies cleanly in the jar
    saved_admin_tok = client.cookies.get("admin_token")
    client.cookies.clear()
    client.cookies.set("admin_token", saved_admin_tok)
    client.cookies.set("csrf_token", "corrupted_old_cookie")

    # Stale client fails first with 403
    r_fail = client.patch(
        f"/api/orders/{order_id}/status",
        json={"status": "Delivered"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": "stale_session_storage_val"},
    )
    assert r_fail.status_code == 403

    # Frontend calls GET /api/auth/csrf?scope=admin to sync/repair CSRF cookie + JWT binding
    csrf_sync = client.get("/api/auth/csrf?scope=admin")
    assert csrf_sync.status_code == 200
    repaired_csrf = csrf_sync.json()["csrf_token"]
    assert repaired_csrf

    # Retry succeeds
    r_retry = client.patch(
        f"/api/orders/{order_id}/status",
        json={"status": "Delivered"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": repaired_csrf},
    )
    assert r_retry.status_code == 200, f"detail={r_retry.text} repaired={repaired_csrf}"
    assert r_retry.json()["status"] == "Delivered"
