"""
Dazzle by Dua - Customer Order Confirmation Email Service Tests
Covers email content, verified Razorpay flows (popup, UPI redirect, gateway
reconciliation, webhooks), idempotency, legacy order exclusion, COD blocking,
missing/invalid customer emails, and Resend API failure/retry handling.
"""

import asyncio
import hashlib
import hmac
import json
import uuid
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from app.main import app
from app.config import RAZORPAY_KEY_SECRET, RAZORPAY_WEBHOOK_SECRET
from app.database import get_database
from app.resend_service import (
    generate_customer_order_confirmation_email,
    send_customer_order_confirmation,
)
from tests.conftest import TEST_ADMIN_USERNAME, TEST_ADMIN_PASSWORD

client = TestClient(app)


@pytest.fixture(scope="session", autouse=True)
def app_lifespan():
    with client:
        yield


@pytest.fixture(autouse=True)
def reset_db_state():
    login_res = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
    )
    if login_res.status_code == 200:
        token = login_res.json().get("token")
        if token:
            client.post("/api/backup/reset", headers={"Authorization": f"Bearer {token}"})
    client.cookies.clear()
    sec_key = RAZORPAY_KEY_SECRET or "test_secret_key"
    wh_sec = RAZORPAY_WEBHOOK_SECRET or "test_secret_key"
    with patch("app.razorpay_service.RAZORPAY_KEY_SECRET", sec_key), \
         patch("app.razorpay_service.RAZORPAY_WEBHOOK_SECRET", wh_sec):
        yield
    client.cookies.clear()


def compute_sig(rzp_order_id: str, rzp_payment_id: str) -> str:
    sec = RAZORPAY_KEY_SECRET or "test_secret_key"
    msg = f"{rzp_order_id}|{rzp_payment_id}".encode("utf-8")
    return hmac.new(sec.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def compute_webhook_sig(raw_body: bytes) -> str:
    sec = RAZORPAY_WEBHOOK_SECRET or "test_secret_key"
    return hmac.new(sec.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def _create_pending_razorpay_order(
    rzp_order_id: str,
    customer_email: str = "ayesha@example.com",
    amount_paise: int = 504000,
    coupon_code: str = None,
):
    payload = {
        "items": [{"id": 1, "qty": 1, "variant": "Rose Gold"}],
        "customer": "Ayesha Siddiqui",
        "email": customer_email,
        "phone": "+91 98765 43210",
        "address": "House 14, Jubilee Hills",
        "landmark": "Near Lotus Pond",
        "city": "Hyderabad",
        "state": "Telangana",
        "postal_code": "500033",
    }
    if coupon_code:
        payload["coupon_code"] = coupon_code

    mock_rzp = {
        "id": rzp_order_id,
        "amount": amount_paise,
        "currency": "INR",
        "receipt": f"RCPT-{rzp_order_id}",
        "status": "created",
    }
    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.get_razorpay_client") as mock_cli:
        mock_cli.return_value.order.create.return_value = mock_rzp
        res = client.post("/api/orders/razorpay/create-order", json=payload)
    assert res.status_code == 200, res.text
    return res.json()


def test_customer_confirmation_email_content_and_security():
    """Verify template includes all required luxury details and redacts/escapes unsafe values."""
    sample_order = {
        "id": "DBD-CUST-9001",
        "customer": "Ayesha <script>alert(1)</script> Khan",
        "email": "ayesha@example.com",
        "phone": "+91 98765 00001",
        "address": "42B Crescent Towers, MG Road",
        "landmark": "Opposite Clock Tower",
        "city": "Bengaluru",
        "state": "Karnataka",
        "postal_code": "560001",
        "paymentMethod": "Razorpay (UPI)",
        "paymentStatus": "Paid",
        "status": "Processing",
        "razorpay_payment_id": "pay_safe_ref_9001",
        "paymentDetails": {
            "card": {"last4": "4242", "network": "Visa"},
            "vpa": "secret-vpa@okaxis",
            "cvv": "999",
        },
        "subtotal": 3500.0,
        "discount": 350.0,
        "coupon_code": "DAZZLE10",
        "delivery_fee": 90.0,
        "total": 3240.0,
        "created_at": "2026-12-01T10:30:00+00:00",
        "items": [
            {
                "id": 1,
                "name": "Golden Pearl Bangle",
                "qty": 2,
                "price": 1250.0,
                "variant": "Antique Gold",
                "img": "https://cdn.example.com/bangle.webp",
            },
            {
                "id": 2,
                "name": "Bridal Combo",
                "qty": 1,
                "price": 1000.0,
                "isCombo": True,
                "comboItems": ["Choker", "Jhumka"],
                "img": "javascript:alert(1)",
            },
        ],
    }

    content = generate_customer_order_confirmation_email(sample_order)

    assert "DBD-CUST-9001" in content["subject"]
    assert "Dazzle by Dua" in content["html"]
    assert "Thank you for your order!" in content["html"]
    assert "Order Confirmed" in content["html"]
    assert "#DBD-CUST-9001" in content["html"]
    assert "IST" in content["html"]

    # Escaped customer name (no raw script injection)
    assert "<script>alert(1)</script>" not in content["html"]
    assert "&lt;script&gt;" in content["html"]

    # Items, safe image rendered, unsafe javascript image stripped
    assert "Golden Pearl Bangle" in content["html"]
    assert "https://cdn.example.com/bangle.webp" in content["html"]
    assert "javascript:alert(1)" not in content["html"]
    assert "Antique Gold" in content["html"]
    assert "Bridal Combo" in content["html"]
    assert "Choker, Jhumka" in content["html"]
    assert "1,250.00" in content["html"]
    assert "2,500.00" in content["html"]

    # Financial breakdown & coupon
    assert "3,500.00" in content["html"]
    assert "DAZZLE10" in content["html"]
    assert "-&#8377;350.00" in content["html"]
    assert "90.00" in content["html"]
    assert "3,240.00" in content["html"]

    # Complete delivery address & dispatch notice
    assert "42B Crescent Towers, MG Road" in content["html"]
    assert "Bengaluru" in content["html"]
    assert "Karnataka" in content["html"]
    assert "560001" in content["html"]
    assert "Opposite Clock Tower" in content["html"]
    assert "Razorpay (UPI)" in content["html"]
    assert "Tracking details will be shared soon after dispatch through our courier/postal partners." in content["html"]
    assert "Tracking details will be shared soon after dispatch through our courier/postal partners." in content["text"]

    # Sensitive payment metadata must never leak
    assert "4242" not in content["html"]
    assert "secret-vpa@okaxis" not in content["html"]
    assert "999" not in content["text"]


def test_customer_email_sent_on_verified_payment_and_idempotent():
    """Verified Razorpay payment sends 1 customer email; replay does not send another."""
    uid = uuid.uuid4().hex[:6]
    rzp_order_id = f"order_cust_ok_{uid}"
    created = _create_pending_razorpay_order(rzp_order_id, customer_email="sana.verified@example.com")
    order_id = created["order_id"]
    pay_id = f"pay_cust_ok_{uid}"
    sig = compute_sig(rzp_order_id, pay_id)

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.routers.orders.fetch_payment_details", return_value={
             "id": pay_id,
             "order_id": rzp_order_id,
             "amount": 5040.0,
             "currency": "INR",
             "status": "captured",
             "method": "upi",
         }), \
         patch("app.resend_service.RESEND_API_KEY", "re_test_cust_123"), \
         patch("app.resend_service.ADMIN_EMAIL", "owner@dazzlebydua.com"), \
         patch("app.resend_service.resend.Emails.send", return_value={"id": "msg_cust_ok_1"}) as mock_send:

        # Order is pending -> 0 emails so far
        assert mock_send.call_count == 0

        res1 = client.post("/api/orders/razorpay/verify", json={
            "order_id": order_id,
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": sig,
        })
        assert res1.status_code == 200
        assert res1.json()["order"]["paymentStatus"] == "Paid"

        customer_calls = [
            c[0][0] for c in mock_send.call_args_list if c[0][0]["to"] == ["sana.verified@example.com"]
        ]
        assert len(customer_calls) == 1
        assert f"#{order_id}" in customer_calls[0]["subject"]
        assert "Thank you for your order!" in customer_calls[0]["html"]

        # Second verification callback -> still only 1 customer email
        res2 = client.post("/api/orders/razorpay/verify", json={
            "order_id": order_id,
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": sig,
        })
        assert res2.status_code == 200
        customer_calls_after = [
            c[0][0] for c in mock_send.call_args_list if c[0][0]["to"] == ["sana.verified@example.com"]
        ]
        assert len(customer_calls_after) == 1

    async def _check_db():
        db = get_database()
        saved = await db.orders.find_one({"id": order_id})
        notif = saved.get("notifications", {})
        assert notif.get("customer_order_confirmation_sent") is True
        assert notif.get("customer_order_confirmation_id") == "msg_cust_ok_1"
        assert notif.get("customer_order_confirmation_pending") is False

    asyncio.run(_check_db())


def test_customer_email_works_even_if_admin_email_unset():
    """Customer confirmation only requires RESEND_API_KEY, not ADMIN_EMAIL."""
    uid = uuid.uuid4().hex[:6]
    rzp_order_id = f"order_no_adm_{uid}"
    created = _create_pending_razorpay_order(rzp_order_id, customer_email="only.cust@example.com")
    order_id = created["order_id"]
    pay_id = f"pay_no_adm_{uid}"
    sig = compute_sig(rzp_order_id, pay_id)

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.routers.orders.fetch_payment_details", return_value={
             "id": pay_id,
             "order_id": rzp_order_id,
             "amount": 5040.0,
             "currency": "INR",
             "status": "captured",
             "method": "card",
         }), \
         patch("app.resend_service.RESEND_API_KEY", "re_test_cust_only"), \
         patch("app.resend_service.ADMIN_EMAIL", ""), \
         patch("app.resend_service.resend.Emails.send", return_value={"id": "msg_only_cust"}) as mock_send:

        res = client.post("/api/orders/razorpay/verify", json={
            "order_id": order_id,
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": sig,
        })
        assert res.status_code == 200
        assert mock_send.call_count == 1
        assert mock_send.call_args[0][0]["to"] == ["only.cust@example.com"]


def test_no_customer_email_for_pending_failed_cancelled_or_cod():
    """Pending, failed, cancelled orders and COD checkout must never trigger customer emails."""
    uid = uuid.uuid4().hex[:6]

    with patch("app.resend_service.RESEND_API_KEY", "re_test_block"), \
         patch("app.resend_service.resend.Emails.send") as mock_send:

        # 1. Pending order created
        rzp_order_id = f"order_fail_case_{uid}"
        created = _create_pending_razorpay_order(rzp_order_id, customer_email="pending@example.com")
        order_id = created["order_id"]
        assert mock_send.call_count == 0

        # 2. Failed payment reported from frontend + webhook payment.failed
        fail_res = client.post("/api/orders/razorpay/payment-failed", json={
            "order_id": order_id,
            "razorpay_order_id": rzp_order_id,
            "error_description": "Bank declined",
        })
        assert fail_res.status_code == 200
        assert mock_send.call_count == 0

        fail_wh = {
            "event_id": f"evt_fail_{uid}",
            "event": "payment.failed",
            "payload": {
                "payment": {
                    "entity": {
                        "id": f"pay_fail_{uid}",
                        "order_id": rzp_order_id,
                        "error_description": "Insufficient funds",
                        "notes": {"order_id": order_id},
                    }
                }
            },
        }
        raw_fail = json.dumps(fail_wh).encode("utf-8")
        wh_fail_res = client.post(
            "/api/webhooks/razorpay",
            content=raw_fail,
            headers={"X-Razorpay-Signature": compute_webhook_sig(raw_fail), "Content-Type": "application/json"},
        )
        assert wh_fail_res.status_code == 200
        assert mock_send.call_count == 0

        # 3. Direct call on Pending / Failed / Cancelled / COD dicts blocked
        for bad_order in [
            {"id": "O-P", "email": "a@b.com", "paymentStatus": "Pending", "status": "Payment Pending", "paymentMethod": "Razorpay Online"},
            {"id": "O-F", "email": "a@b.com", "paymentStatus": "Failed", "status": "Payment Failed", "paymentMethod": "Razorpay Online"},
            {"id": "O-C", "email": "a@b.com", "paymentStatus": "Paid", "status": "Cancelled", "paymentMethod": "Razorpay Online"},
            {"id": "O-COD", "email": "a@b.com", "paymentStatus": "Paid", "status": "Processing", "paymentMethod": "Cash on Delivery"},
        ]:
            result = asyncio.run(send_customer_order_confirmation(bad_order, db=None))
            assert result["status"] == "skipped"
            assert result["reason"] == "payment_not_paid"
        assert mock_send.call_count == 0

        # 4. COD checkout endpoint remains disabled (400)
        cod_res = client.post("/api/orders", json={
            "customer": "No COD",
            "email": "nocod@example.com",
            "phone": "9876543210",
            "city": "Hyderabad",
            "state": "Telangana",
            "address": "Road 1",
            "paymentMethod": "Cash on Delivery",
            "total": 5040.0,
            "items": [{"id": 1, "qty": 1}],
        })
        assert cod_res.status_code == 400
        assert mock_send.call_count == 0


def test_customer_email_sent_on_upi_redirect_and_gateway_reconciliation():
    """Verify UPI redirect endpoint and payment-status reconciliation each send 1 customer email."""
    uid1 = uuid.uuid4().hex[:6]
    rzp_1 = f"order_upi_redir_{uid1}"
    created_1 = _create_pending_razorpay_order(rzp_1, customer_email="upi.redir@example.com")
    pay_1 = f"pay_upi_redir_{uid1}"

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.routers.orders.fetch_payment_details", return_value={
             "id": pay_1,
             "order_id": rzp_1,
             "amount": 5040.0,
             "currency": "INR",
             "status": "captured",
             "method": "upi",
         }), \
         patch("app.resend_service.RESEND_API_KEY", "re_test_upi"), \
         patch("app.resend_service.ADMIN_EMAIL", "owner@dazzlebydua.com"), \
         patch("app.resend_service.resend.Emails.send", return_value={"id": "msg_upi_1"}) as mock_send:

        r_upi = client.post("/api/orders/razorpay/verify-payment", json={
            "razorpay_order_id": rzp_1,
            "razorpay_payment_id": pay_1,
            "razorpay_signature": compute_sig(rzp_1, pay_1),
        })
        assert r_upi.status_code == 200
        assert r_upi.json()["order"]["id"] == created_1["order_id"]
        cust_1 = [c[0][0] for c in mock_send.call_args_list if c[0][0]["to"] == ["upi.redir@example.com"]]
        assert len(cust_1) == 1

    # Gateway reconciliation via GET /payment-status
    uid2 = uuid.uuid4().hex[:6]
    rzp_2 = f"order_gw_rec_{uid2}"
    created_2 = _create_pending_razorpay_order(rzp_2, customer_email="gw.rec@example.com")
    pay_2 = f"pay_gw_rec_{uid2}"

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.routers.orders.fetch_order_payments", return_value=[{
             "id": pay_2,
             "order_id": rzp_2,
             "amount": 5040.0,
             "currency": "INR",
             "status": "captured",
             "method": "upi",
         }]), \
         patch("app.resend_service.RESEND_API_KEY", "re_test_rec"), \
         patch("app.resend_service.ADMIN_EMAIL", "owner@dazzlebydua.com"), \
         patch("app.resend_service.resend.Emails.send", return_value={"id": "msg_rec_1"}) as mock_send2:

        st_res = client.get(f"/api/orders/{created_2['order_id']}/payment-status?rzp_order_id={rzp_2}")
        assert st_res.status_code == 200
        assert st_res.json()["paymentStatus"] == "Paid"
        cust_2 = [c[0][0] for c in mock_send2.call_args_list if c[0][0]["to"] == ["gw.rec@example.com"]]
        assert len(cust_2) == 1


def test_webhook_confirmation_and_duplicate_delivery_customer_email():
    """Webhook payment.captured triggers 1 customer email; duplicate webhook & order.paid trigger 0 more."""
    uid = uuid.uuid4().hex[:6]
    rzp_order_id = f"order_wh_cust_{uid}"
    created = _create_pending_razorpay_order(rzp_order_id, customer_email="wh.cust@example.com")
    order_id = created["order_id"]
    pay_id = f"pay_wh_cust_{uid}"

    cap_event = {
        "event_id": f"evt_cap_{uid}",
        "event": "payment.captured",
        "payload": {
            "payment": {
                "entity": {
                    "id": pay_id,
                    "order_id": rzp_order_id,
                    "amount": 504000,
                    "currency": "INR",
                    "status": "captured",
                    "method": "netbanking",
                    "notes": {"order_id": order_id},
                }
            }
        },
    }
    raw_cap = json.dumps(cap_event).encode("utf-8")

    paid_event = {
        "event_id": f"evt_paid_{uid}",
        "event": "order.paid",
        "payload": {
            "order": {
                "entity": {
                    "id": rzp_order_id,
                    "amount_paid": 504000,
                    "currency": "INR",
                    "status": "paid",
                    "notes": {"order_id": order_id},
                }
            },
            "payment": {
                "entity": {
                    "id": pay_id,
                    "order_id": rzp_order_id,
                    "amount": 504000,
                    "method": "netbanking",
                }
            },
        },
    }
    raw_paid = json.dumps(paid_event).encode("utf-8")

    with patch("app.resend_service.RESEND_API_KEY", "re_test_wh"), \
         patch("app.resend_service.ADMIN_EMAIL", "owner@dazzlebydua.com"), \
         patch("app.resend_service.resend.Emails.send", return_value={"id": "msg_wh_cust_1"}) as mock_send:

        r1 = client.post(
            "/api/webhooks/razorpay",
            content=raw_cap,
            headers={"X-Razorpay-Signature": compute_webhook_sig(raw_cap), "Content-Type": "application/json"},
        )
        assert r1.status_code == 200

        # Duplicate webhook event + follow-up order.paid webhook
        r2 = client.post(
            "/api/webhooks/razorpay",
            content=raw_cap,
            headers={"X-Razorpay-Signature": compute_webhook_sig(raw_cap), "Content-Type": "application/json"},
        )
        assert r2.status_code == 200
        r3 = client.post(
            "/api/webhooks/razorpay",
            content=raw_paid,
            headers={"X-Razorpay-Signature": compute_webhook_sig(raw_paid), "Content-Type": "application/json"},
        )
        assert r3.status_code == 200

        cust_calls = [c[0][0] for c in mock_send.call_args_list if c[0][0]["to"] == ["wh.cust@example.com"]]
        assert len(cust_calls) == 1
        assert "Razorpay (NETBANKING)" in cust_calls[0]["html"]


def test_existing_historical_paid_order_not_reemailed():
    """Pre-existing historical Paid orders must never receive customer emails upon replay."""
    uid = uuid.uuid4().hex[:6]
    legacy_id = f"DBD-LEGACY-{uid}"
    rzp_id = f"order_legacy_{uid}"
    pay_id = f"pay_legacy_{uid}"

    async def _seed_legacy():
        db = get_database()
        await db.orders.insert_one({
            "id": legacy_id,
            "customer": "Legacy Customer",
            "email": "legacy@example.com",
            "phone": "9999999999",
            "date": "01 Jan 2026",
            "total": 4990.0,
            "subtotal": 4990.0,
            "discount": 0.0,
            "status": "Processing",
            "paymentMethod": "Razorpay (UPI)",
            "paymentStatus": "Paid",
            "razorpay_order_id": rzp_id,
            "razorpay_payment_id": pay_id,
            "address": "Old Address",
            "items": [{"id": 1, "name": "Flower Pendant Necklace", "price": 4990.0, "qty": 1}],
            "notifications": {
                "admin_new_order_sent": True,
                "admin_new_order_id": "msg_old_admin",
            },
        })

    asyncio.run(_seed_legacy())

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.resend_service.RESEND_API_KEY", "re_test_legacy"), \
         patch("app.resend_service.ADMIN_EMAIL", "owner@dazzlebydua.com"), \
         patch("app.resend_service.resend.Emails.send") as mock_send:

        # Duplicate verification replay on historical paid order
        res = client.post("/api/orders/razorpay/verify", json={
            "order_id": legacy_id,
            "razorpay_order_id": rzp_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": compute_sig(rzp_id, pay_id),
        })
        assert res.status_code == 200
        assert mock_send.call_count == 0

        # Late webhook on historical paid order
        wh_payload = {
            "event_id": f"evt_legacy_{uid}",
            "event": "order.paid",
            "payload": {
                "order": {"entity": {"id": rzp_id, "amount_paid": 499000, "currency": "INR", "notes": {"order_id": legacy_id}}},
                "payment": {"entity": {"id": pay_id, "order_id": rzp_id, "amount": 499000}},
            },
        }
        raw = json.dumps(wh_payload).encode("utf-8")
        wh_res = client.post(
            "/api/webhooks/razorpay",
            content=raw,
            headers={"X-Razorpay-Signature": compute_webhook_sig(raw), "Content-Type": "application/json"},
        )
        assert wh_res.status_code == 200
        assert mock_send.call_count == 0


def test_missing_or_invalid_customer_email_skipped_safely():
    """Missing/invalid customer email must skip without failing payment or marking sent."""
    uid = uuid.uuid4().hex[:6]
    rzp_order_id = f"order_bad_email_{uid}"
    created = _create_pending_razorpay_order(rzp_order_id, customer_email="valid-temp@example.com")
    order_id = created["order_id"]

    # Simulate an order doc with corrupted/missing email before verification
    async def _clear_email():
        db = get_database()
        await db.orders.update_one({"id": order_id}, {"$set": {"email": "not-an-email"}})

    asyncio.run(_clear_email())
    pay_id = f"pay_bad_email_{uid}"

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.routers.orders.fetch_payment_details", return_value={
             "id": pay_id,
             "order_id": rzp_order_id,
             "amount": 5040.0,
             "currency": "INR",
             "status": "captured",
             "method": "upi",
         }), \
         patch("app.resend_service.RESEND_API_KEY", "re_test_skip"), \
         patch("app.resend_service.ADMIN_EMAIL", "owner@dazzlebydua.com"), \
         patch("app.resend_service.resend.Emails.send", return_value={"id": "msg_adm_only"}) as mock_send:

        res = client.post("/api/orders/razorpay/verify", json={
            "order_id": order_id,
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": compute_sig(rzp_order_id, pay_id),
        })
        assert res.status_code == 200
        assert res.json()["order"]["paymentStatus"] == "Paid"
        # Only admin notification attempted; no customer email sent
        assert mock_send.call_count == 1
        assert mock_send.call_args[0][0]["to"] == ["owner@dazzlebydua.com"]

    async def _check_not_sent():
        db = get_database()
        saved = await db.orders.find_one({"id": order_id})
        notif = saved.get("notifications", {})
        assert notif.get("customer_order_confirmation_sent") is not True

    asyncio.run(_check_not_sent())


def test_resend_failure_keeps_paid_order_and_supports_safe_retry():
    """Resend failure never invalidates Paid order, scrubs secrets, does not mark sent, and retries."""
    uid = uuid.uuid4().hex[:6]
    rzp_order_id = f"order_retry_cust_{uid}"
    created = _create_pending_razorpay_order(rzp_order_id, customer_email="retry.cust@example.com")
    order_id = created["order_id"]
    pay_id = f"pay_retry_cust_{uid}"
    sig = compute_sig(rzp_order_id, pay_id)

    def _flaky_send(params):
        if params["to"] == ["retry.cust@example.com"]:
            raise RuntimeError("Resend timeout for key re_secret_test_key_999 to retry.cust@example.com")
        return {"id": "msg_adm_ok"}

    # Attempt 1: Customer email raises transient Resend error
    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.routers.orders.fetch_payment_details", return_value={
             "id": pay_id,
             "order_id": rzp_order_id,
             "amount": 5040.0,
             "currency": "INR",
             "status": "captured",
             "method": "upi",
         }), \
         patch("app.resend_service.RESEND_API_KEY", "re_secret_test_key_999"), \
         patch("app.resend_service.ADMIN_EMAIL", "owner@dazzlebydua.com"), \
         patch("app.resend_service.resend.Emails.send", side_effect=_flaky_send):

        res1 = client.post("/api/orders/razorpay/verify", json={
            "order_id": order_id,
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": sig,
        })
        assert res1.status_code == 200
        assert res1.json()["order"]["paymentStatus"] == "Paid"
        assert res1.json()["order"]["status"] == "Processing"

    async def _check_after_failure():
        db = get_database()
        saved = await db.orders.find_one({"id": order_id})
        notif = saved.get("notifications", {})
        assert notif.get("customer_order_confirmation_sent") is not True
        assert notif.get("customer_order_confirmation_pending") is False
        err = notif.get("customer_order_confirmation_error", "")
        assert err != ""
        assert "re_secret_test_key_999" not in err
        assert "retry.cust@example.com" not in err

    asyncio.run(_check_after_failure())

    # Attempt 2: Resend recovers -> duplicate verify safely retries customer email and marks sent
    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.resend_service.RESEND_API_KEY", "re_secret_test_key_999"), \
         patch("app.resend_service.ADMIN_EMAIL", "owner@dazzlebydua.com"), \
         patch("app.resend_service.resend.Emails.send", return_value={"id": "msg_cust_recovered"}) as mock_retry:

        res2 = client.post("/api/orders/razorpay/verify", json={
            "order_id": order_id,
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": sig,
        })
        assert res2.status_code == 200
        assert mock_retry.call_count == 1
        assert mock_retry.call_args[0][0]["to"] == ["retry.cust@example.com"]

    async def _check_after_recovery():
        db = get_database()
        saved = await db.orders.find_one({"id": order_id})
        notif = saved.get("notifications", {})
        assert notif.get("customer_order_confirmation_sent") is True
        assert notif.get("customer_order_confirmation_id") == "msg_cust_recovered"
        assert "customer_order_confirmation_error" not in notif

    asyncio.run(_check_after_recovery())
