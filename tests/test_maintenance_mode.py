import asyncio
import datetime
import hashlib
import hmac
import json
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from app.database import get_database, init_db
from app.main import app
from app.routers.settings import is_maintenance_mode_enabled
from app.security import JWT_AUDIENCE_CUSTOMER, create_access_token
from tests.conftest import TEST_ADMIN_PASSWORD, TEST_ADMIN_USERNAME


client = TestClient(app)


def _compute_signature(order_id: str, payment_id: str, secret: str = "rzp_test_secret_mock_12345") -> str:
    msg = f"{order_id}|{payment_id}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _compute_webhook_signature(raw_body: bytes, secret: str = "rzp_webhook_secret_mock_12345") -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def _login_admin_cookie():
    res = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
        headers={"X-Auth-Mode": "cookie"},
    )
    assert res.status_code == 200
    return res.json()["csrf_token"]


@pytest.fixture(autouse=True)
def reset_maintenance_db():
    asyncio.run(init_db())
    client.cookies.clear()

    async def _clean():
        db = get_database()
        await db.settings.delete_many({})
        await db.admin_login_attempts.delete_many({})
        await db.rate_limits.delete_many({})
        await db.processed_webhooks.delete_many({})

    asyncio.run(_clean())
    yield
    client.cookies.clear()


def test_default_maintenance_mode_off_and_no_cache_headers():
    res_m = client.get("/api/settings/maintenance")
    assert res_m.status_code == 200
    body_m = res_m.json()
    assert body_m["maintenanceMode"] is False
    assert body_m["maintenanceTemplate"] == "default"
    assert "polishing things up" in body_m["maintenanceMessage"]["heading"].lower()
    assert body_m["maintenanceCustomMessage"] is None
    cache_hdr = res_m.headers.get("cache-control", "").lower()
    assert "no-store" in cache_hdr and "no-cache" in cache_hdr

    res_s = client.get("/api/settings")
    assert res_s.status_code == 200
    assert res_s.json()["maintenanceMode"] is False
    assert res_s.json()["maintenanceTemplate"] == "default"
    assert "no-store" in res_s.headers.get("cache-control", "").lower()


def test_unauthenticated_and_customer_cannot_change_maintenance_mode():
    # Unauthenticated requests rejected
    r_patch = client.patch("/api/settings/maintenance", json={"maintenanceMode": True})
    assert r_patch.status_code == 401

    r_put = client.put("/api/settings/maintenance", json={"maintenanceMode": True})
    assert r_put.status_code == 401

    r_settings = client.put(
        "/api/settings",
        json={"siteName": "Dazzle by Dua", "maintenanceMode": True},
    )
    assert r_settings.status_code == 401

    # Customer Bearer JWT rejected
    cust_token = create_access_token(
        data={"sub": "cust@example.com", "role": "customer", "token_version": 1},
        audience=JWT_AUDIENCE_CUSTOMER,
    )
    r_cust = client.patch(
        "/api/settings/maintenance",
        json={"maintenanceMode": True},
        headers={"Authorization": f"Bearer {cust_token}"},
    )
    assert r_cust.status_code == 401

    # Customer cookie rejected
    client.cookies.set("customer_token", cust_token)
    r_cust_cookie = client.patch(
        "/api/settings/maintenance",
        json={"maintenanceMode": True},
        headers={"Origin": "https://dazzlebydua.com", "X-CSRF-Token": "fake"},
    )
    assert r_cust_cookie.status_code in (401, 403)
    client.cookies.clear()

    # Maintenance Mode remains OFF
    assert client.get("/api/settings/maintenance").json()["maintenanceMode"] is False

    # Unauthenticated and customer cannot overwrite custom template/message either
    assert client.patch("/api/settings/maintenance", json={
        "maintenanceTemplate": "custom",
        "maintenanceCustomMessage": {
            "heading": "Hacked",
            "description": "Hijacked notice",
        },
    }).status_code == 401
    assert client.patch(
        "/api/settings/maintenance",
        json={"maintenanceTemplate": "custom"},
        headers={"Authorization": f"Bearer {cust_token}"},
    ).status_code == 401
    assert client.get("/api/settings/maintenance").json()["maintenanceTemplate"] == "default"


def test_admin_csrf_enforced_and_toggle_persists_without_losing_other_settings():
    csrf_tok = _login_admin_cookie()

    # Cookie-authenticated admin request missing CSRF token rejected (403)
    r_no_csrf = client.patch(
        "/api/settings/maintenance",
        json={"maintenanceMode": True},
        headers={"Origin": "https://dazzlebydua.com"},
    )
    assert r_no_csrf.status_code == 403

    # Update custom Store Settings first so we can verify enabling maintenance preserves them
    put_res = client.put(
        "/api/settings",
        json={
            "siteName": "Dazzle by Dua",
            "tagline": "Fine Jewellery",
            "email": "vip@dazzlebydua.com",
            "phone": "+91 63091 39498",
            "address": "Luxury Arcade, Bandra West",
            "currency": "₹",
            "freeShippingThreshold": 3000,
            "social": {"whatsapp": "https://wa.me/916309139498"},
        },
        headers={"Origin": "https://dazzlebydua.com", "X-CSRF-Token": csrf_tok},
    )
    assert put_res.status_code == 200

    # Enable Maintenance Mode cleanly
    on_res = client.patch(
        "/api/settings/maintenance",
        json={"maintenanceMode": True},
        headers={"Origin": "https://dazzlebydua.com", "X-CSRF-Token": csrf_tok},
    )
    assert on_res.status_code == 200
    assert on_res.json()["maintenanceMode"] is True

    # Verify DB persistence & intact settings
    db = get_database()
    row = asyncio.run(db.settings.find_one({"key": "main"}))
    assert row is not None
    assert row["data"]["maintenanceMode"] is True
    assert row["data"]["email"] == "vip@dazzlebydua.com"
    assert row["data"]["freeShippingThreshold"] == 3000

    # Public endpoints reflect ON immediately with no-store headers
    assert client.get("/api/settings/maintenance").json()["maintenanceMode"] is True
    assert client.get("/api/settings").json()["maintenanceMode"] is True

    # Updating other settings without specifying maintenanceMode preserves ON state
    put_res_2 = client.put(
        "/api/settings",
        json={
            "siteName": "Dazzle by Dua",
            "tagline": "Fine Jewellery Atelier",
            "email": "vip@dazzlebydua.com",
            "phone": "+91 63091 39498",
            "address": "Luxury Arcade, Bandra West",
            "currency": "₹",
            "freeShippingThreshold": 3000,
        },
        headers={"Origin": "https://dazzlebydua.com", "X-CSRF-Token": csrf_tok},
    )
    assert put_res_2.status_code == 200
    assert put_res_2.json()["maintenanceMode"] is True

    # Disable Maintenance Mode
    off_res = client.patch(
        "/api/settings/maintenance",
        json={"maintenanceMode": False},
        headers={"Origin": "https://dazzlebydua.com", "X-CSRF-Token": csrf_tok},
    )
    assert off_res.status_code == 200
    assert off_res.json()["maintenanceMode"] is False
    assert client.get("/api/settings/maintenance").json()["maintenanceMode"] is False
    assert client.get("/api/settings").json()["email"] == "vip@dazzlebydua.com"


def test_custom_maintenance_template_save_switch_reuse_and_restore_default():
    csrf_tok = _login_admin_cookie()
    headers = {"Origin": "https://dazzlebydua.com", "X-CSRF-Token": csrf_tok}

    # Switching to custom before saving any custom message fails with 400
    no_custom = client.patch(
        "/api/settings/maintenance",
        json={"maintenanceTemplate": "custom"},
        headers=headers,
    )
    assert no_custom.status_code == 400

    # Save custom message persistently and activate Custom template
    custom_payload = {
        "heading": "Curating Festive Bridal Drops",
        "description": "Our flagship showcase is refreshing with limited-edition pieces.",
        "additionalMessage": "Check back at 6:00 PM IST for early access.",
        "closingText": "With warmth, Dua & Atelier Team",
    }
    save_res = client.patch(
        "/api/settings/maintenance",
        json={
            "maintenanceTemplate": "custom",
            "maintenanceCustomMessage": custom_payload,
        },
        headers=headers,
    )
    assert save_res.status_code == 200
    saved_body = save_res.json()
    assert saved_body["maintenanceMode"] is False
    assert saved_body["maintenanceTemplate"] == "custom"
    assert saved_body["maintenanceMessage"] == custom_payload
    assert saved_body["maintenanceCustomMessage"] == custom_payload

    # Restore Default Template -> built-in wording served while custom message stays saved in DB
    restore_res = client.patch(
        "/api/settings/maintenance",
        json={"maintenanceTemplate": "default"},
        headers=headers,
    )
    assert restore_res.status_code == 200
    restored = restore_res.json()
    assert restored["maintenanceTemplate"] == "default"
    assert "polishing things up" in restored["maintenanceMessage"]["heading"].lower()
    assert restored["maintenanceCustomMessage"] == custom_payload

    # Enable maintenance, turn OFF, enable ON again and reuse saved custom message without re-posting text
    assert client.patch("/api/settings/maintenance", json={"maintenanceMode": True}, headers=headers).status_code == 200
    assert client.patch("/api/settings/maintenance", json={"maintenanceMode": False}, headers=headers).status_code == 200
    reuse_res = client.patch(
        "/api/settings/maintenance",
        json={"maintenanceMode": True, "maintenanceTemplate": "custom"},
        headers=headers,
    )
    assert reuse_res.status_code == 200
    reused = reuse_res.json()
    assert reused["maintenanceMode"] is True
    assert reused["maintenanceTemplate"] == "custom"
    assert reused["maintenanceMessage"] == custom_payload
    assert reused["maintenanceCustomMessage"] == custom_payload

    # Updating other store identity fields must preserve active maintenance template & saved custom content
    id_res = client.put(
        "/api/settings",
        json={
            "siteName": "Dazzle by Dua",
            "tagline": "Fine Jewellery",
            "email": "contact@dazzlebydua.com",
            "phone": "+91 63091 39498",
            "address": "Bandra West, Mumbai",
            "currency": "₹",
            "freeShippingThreshold": 2500,
        },
        headers=headers,
    )
    assert id_res.status_code == 200
    assert id_res.json()["maintenanceMode"] is True
    assert id_res.json()["maintenanceTemplate"] == "custom"
    assert id_res.json()["maintenanceCustomMessage"] == custom_payload

    # Turn back OFF cleanly
    assert client.patch("/api/settings/maintenance", json={"maintenanceMode": False}, headers=headers).status_code == 200


def test_maintenance_blocks_new_orders_but_preserves_verification_webhooks_and_admin():
    csrf_tok = _login_admin_cookie()
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    async def _count_orders():
        return await get_database().orders.count_documents({})

    # 1. Pre-create two pending Razorpay orders BEFORE Maintenance Mode turns ON
    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.RAZORPAY_KEY_ID", "rzp_test_mock_123"), \
         patch("app.razorpay_service.RAZORPAY_KEY_SECRET", "rzp_test_secret_mock_12345"), \
         patch("app.razorpay_service.RAZORPAY_WEBHOOK_SECRET", "rzp_webhook_secret_mock_12345"), \
         patch("app.routers.webhooks.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.get_razorpay_client") as mock_client, \
         patch("app.routers.orders.fetch_payment_details") as mock_fetch_payment:

        mock_client.return_value.order.create.side_effect = [
            {"id": "order_maint_verify_1", "amount": 504000, "currency": "INR", "receipt": "R1", "status": "created"},
            {"id": "order_maint_wh_2", "amount": 504000, "currency": "INR", "receipt": "R2", "status": "created"},
        ]

        order_payload = {
            "items": [{"id": 1, "qty": 1}],
            "customer": "Meera",
            "email": "meera@example.com",
            "phone": "+91 98765 43210",
            "address": "Road 12, Banjara Hills",
            "landmark": "Near Park",
            "city": "Hyderabad",
            "state": "Telangana",
            "postal_code": "500034",
        }
        r1 = client.post("/api/orders/razorpay/create-order", json=order_payload)
        assert r1.status_code == 200
        o1_id = r1.json()["order_id"]
        o1_rzp = r1.json()["razorpay_order_id"]

        r2 = client.post("/api/orders/razorpay/create-order", json=order_payload)
        assert r2.status_code == 200
        o2_id = r2.json()["order_id"]
        o2_rzp = r2.json()["razorpay_order_id"]

        count_before_maint = asyncio.run(_count_orders())

        # 2. Admin enables Maintenance Mode
        on_res = client.patch(
            "/api/settings/maintenance",
            json={"maintenanceMode": True},
            headers={"Origin": "https://dazzlebydua.com", "X-CSRF-Token": csrf_tok},
        )
        assert on_res.status_code == 200
        assert on_res.json()["maintenanceMode"] is True

        # 3. New customer orders MUST be blocked (503) without inserting draft orders
        blocked_rzp = client.post("/api/orders/razorpay/create-order", json=order_payload)
        assert blocked_rzp.status_code == 503
        assert "maintenance" in blocked_rzp.json()["detail"].lower()

        blocked_direct = client.post("/api/orders", json={
            "items": [{"id": 1, "name": "Flower Pendant Necklace", "price": 4990, "qty": 1}],
            "customer": "Blocked User",
            "email": "blocked@example.com",
            "phone": "+91 98765 11111",
            "address": "Street 1",
            "total": 4990,
            "paymentMethod": "Razorpay Online",
        })
        assert blocked_direct.status_code == 503
        assert asyncio.run(_count_orders()) == count_before_maint

        # 4. Pre-existing pending order #1 MUST STILL verify payment cleanly
        mock_fetch_payment.return_value = {
            "id": "pay_maint_verify_1",
            "order_id": o1_rzp,
            "amount": 5040.0,
            "currency": "INR",
            "status": "captured",
            "method": "upi",
        }
        verify_res = client.post("/api/orders/razorpay/verify", json={
            "order_id": o1_id,
            "razorpay_order_id": o1_rzp,
            "razorpay_payment_id": "pay_maint_verify_1",
            "razorpay_signature": _compute_signature(o1_rzp, "pay_maint_verify_1"),
        })
        assert verify_res.status_code == 200
        assert verify_res.json()["success"] is True
        assert verify_res.json()["order"]["paymentStatus"] == "Paid"

        # 5. Pre-existing pending order #2 MUST STILL confirm via Razorpay webhook cleanly
        webhook_body = json.dumps({
            "event_id": f"evt_maint_{now_iso}",
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_maint_wh_2",
                        "order_id": o2_rzp,
                        "amount": 504000,
                        "currency": "INR",
                        "status": "captured",
                        "method": "card",
                        "notes": {"order_id": o2_id},
                    }
                }
            },
        }).encode("utf-8")
        wh_sig = _compute_webhook_signature(webhook_body)
        wh_res = client.post(
            "/api/webhooks/razorpay",
            content=webhook_body,
            headers={"X-Razorpay-Signature": wh_sig, "Content-Type": "application/json"},
        )
        assert wh_res.status_code == 200
        db_o2 = asyncio.run(get_database().orders.find_one({"id": o2_id}))
        assert db_o2["paymentStatus"] == "Paid"

        # 6. Payment status lookup, admin orders, and products remain completely intact
        ps_res = client.get(f"/api/orders/{o1_id}/payment-status?rzp_order_id={o1_rzp}")
        assert ps_res.status_code == 200
        assert ps_res.json()["paymentStatus"] == "Paid"

        adm_orders = client.get("/api/orders")
        assert adm_orders.status_code == 200
        assert len(adm_orders.json()) >= count_before_maint

        prods_res = client.get("/api/products")
        assert prods_res.status_code == 200
        assert len(prods_res.json()) >= 8


def test_db_error_fails_open_without_enabling_maintenance():
    class BrokenSettings:
        async def find_one(self, *_args, **_kwargs):
            raise RuntimeError("Simulated DB connection timeout")

    class BrokenDB:
        settings = BrokenSettings()

    assert asyncio.run(is_maintenance_mode_enabled(BrokenDB())) is False


def test_maintenance_head_and_get_uptime_monitoring():
    """Verify HEAD returns 200 with an empty body while GET preserves its JSON payload."""
    # Maintenance Mode OFF (default)
    res_head = client.head("/api/settings/maintenance")
    assert res_head.status_code == 200
    assert res_head.content == b""
    assert res_head.text == ""
    head_cache = res_head.headers.get("cache-control", "").lower()
    assert "no-store" in head_cache and "no-cache" in head_cache

    res_get = client.get("/api/settings/maintenance")
    assert res_get.status_code == 200
    get_body = res_get.json()
    assert get_body["maintenanceMode"] is False
    assert get_body["maintenanceTemplate"] == "default"
    assert "polishing things up" in get_body["maintenanceMessage"]["heading"].lower()
    assert get_body["maintenanceCustomMessage"] is None

    # Maintenance Mode ON: HEAD still returns 200 with empty body; GET returns maintenanceMode=True
    csrf_tok = _login_admin_cookie()
    on_res = client.patch(
        "/api/settings/maintenance",
        json={"maintenanceMode": True},
        headers={"Origin": "https://dazzlebydua.com", "X-CSRF-Token": csrf_tok},
    )
    assert on_res.status_code == 200

    res_head_on = client.head("/api/settings/maintenance")
    assert res_head_on.status_code == 200
    assert res_head_on.content == b""
    assert res_head_on.text == ""

    res_get_on = client.get("/api/settings/maintenance")
    assert res_get_on.status_code == 200
    assert res_get_on.json()["maintenanceMode"] is True

    # Unsupported methods remain rejected with 405
    client.cookies.clear()
    assert client.post("/api/settings/maintenance").status_code == 405
    assert client.delete("/api/settings/maintenance").status_code == 405
