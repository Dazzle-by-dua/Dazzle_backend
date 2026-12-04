import hmac
import hashlib
import uuid
import asyncio
import pytest
from unittest.mock import patch
from starlette.testclient import TestClient

from app.main import app
from app.config import RAZORPAY_KEY_SECRET, RAZORPAY_WEBHOOK_SECRET
from app.database import get_database
from tests.conftest import TEST_ADMIN_USERNAME, TEST_ADMIN_PASSWORD

client = TestClient(app)


@pytest.fixture(scope="session", autouse=True)
def app_lifespan():
    with client:
        yield


@pytest.fixture(autouse=True)
def reset_db_state():
    login_res = client.post("/api/auth/login", json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD})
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


def compute_sig(rzp_order_id: str, rzp_payment_id: str, secret: str = None) -> str:
    sec = secret or RAZORPAY_KEY_SECRET or "test_secret_key"
    msg = f"{rzp_order_id}|{rzp_payment_id}".encode("utf-8")
    return hmac.new(sec.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _create_rzp_order(rzp_order_id: str, amount_paise: int = 504000, coupon_code: str = None):
    mock_rzp_order = {
        "id": rzp_order_id,
        "amount": amount_paise,
        "currency": "INR",
        "receipt": f"RCPT-{rzp_order_id}",
        "status": "created"
    }
    payload = {
        "items": [{"id": 1, "qty": 1}],
        "customer": "Amina UPI",
        "email": "amina.upi@example.com",
        "phone": "+91 98765 43210",
        "address": "Road 12, Banjara Hills",
        "landmark": "Near City Center",
        "city": "Hyderabad",
        "state": "Telangana",
        "postal_code": "500034",
    }
    if coupon_code:
        payload["coupon_code"] = coupon_code

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.get_razorpay_client") as mock_client:
        mock_client.return_value.order.create.return_value = mock_rzp_order
        res = client.post("/api/orders/razorpay/create-order", json=payload)
        assert res.status_code == 200
        return res.json()


def test_upi_redirect_verify_without_internal_order_id():
    """Scenario 1 & 2: Successful UPI redirect verification when internal order_id is omitted."""
    uid = uuid.uuid4().hex[:6]
    rzp_order_id = f"order_upi_redir_{uid}"
    created = _create_rzp_order(rzp_order_id)
    internal_id = created["order_id"]

    pay_id = f"pay_upi_{uid}"
    sig = compute_sig(rzp_order_id, pay_id)

    mock_pay_details = {
        "id": pay_id,
        "order_id": rzp_order_id,
        "amount": 5040.0,
        "currency": "INR",
        "status": "captured",
        "method": "upi"
    }

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.routers.orders.fetch_payment_details", return_value=mock_pay_details):
        res = client.post("/api/orders/razorpay/verify", json={
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": sig
        })

    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert data["order"]["id"] == internal_id
    assert data["order"]["paymentStatus"] == "Paid"
    assert data["order"]["paymentMethod"] == "Razorpay (UPI)"
    assert data["order"]["status"] == "Processing"
    assert data["order"]["razorpay_order_id"] == rzp_order_id
    assert data["order"]["razorpay_payment_id"] == pay_id


def test_upi_redirect_verify_with_mismatched_internal_order_id_rejected():
    """Verify cross-order spoofing is rejected even if signature is valid for rzp_order_id."""
    uid = uuid.uuid4().hex[:6]
    rzp_a = f"order_a_{uid}"
    rzp_b = f"order_b_{uid}"
    order_a = _create_rzp_order(rzp_a)
    _create_rzp_order(rzp_b)

    pay_b = f"pay_b_{uid}"
    sig_b = compute_sig(rzp_b, pay_b)

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True):
        res = client.post("/api/orders/razorpay/verify", json={
            "order_id": order_a["order_id"],
            "razorpay_order_id": rzp_b,
            "razorpay_payment_id": pay_b,
            "razorpay_signature": sig_b
        })
    assert res.status_code == 400
    assert "mismatch" in res.json()["detail"].lower()


def test_duplicate_upi_callback_idempotency():
    """Scenario 3 & 4: Duplicate verification callbacks do not duplicate updates or emails."""
    uid = uuid.uuid4().hex[:6]
    rzp_order_id = f"order_dup_{uid}"
    created = _create_rzp_order(rzp_order_id, amount_paise=499000, coupon_code="FREEDEL")
    internal_id = created["order_id"]

    pay_id = f"pay_dup_{uid}"
    sig = compute_sig(rzp_order_id, pay_id)
    mock_pay_details = {
        "id": pay_id,
        "order_id": rzp_order_id,
        "amount": 4990.0,
        "currency": "INR",
        "status": "captured",
        "method": "upi"
    }

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.routers.orders.fetch_payment_details", return_value=mock_pay_details), \
         patch("app.resend_service.RESEND_API_KEY", "re_mock"), \
         patch("app.resend_service.ADMIN_EMAIL", "owner@dazzlebydua.com"), \
         patch("app.resend_service.resend.Emails.send", return_value={"id": "mail_1"}) as mock_mail:
        r1 = client.post("/api/orders/razorpay/verify-payment", json={
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": sig
        })
        assert r1.status_code == 200
        assert r1.json()["order"]["id"] == internal_id
        assert r1.json()["order"]["total"] == 4990.0

        r2 = client.post("/api/orders/razorpay/verify", json={
            "order_id": internal_id,
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": sig
        })
        assert r2.status_code == 200
        assert "already verified" in r2.json()["message"].lower()
        assert mock_mail.call_count == 2

        # Different payment ID against already-paid order must be blocked
        sig_other = compute_sig(rzp_order_id, f"pay_other_{uid}")
        r3 = client.post("/api/orders/razorpay/verify", json={
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": f"pay_other_{uid}",
            "razorpay_signature": sig_other
        })
        assert r3.status_code == 409


def test_invalid_signature_and_amount_mismatch_rejected():
    """Scenario 5 & 6: Invalid signature and amount mismatch leave order Pending."""
    uid = uuid.uuid4().hex[:6]
    rzp_order_id = f"order_bad_{uid}"
    created = _create_rzp_order(rzp_order_id)
    internal_id = created["order_id"]

    # Invalid signature
    with patch("app.razorpay_service.is_razorpay_configured", return_value=True):
        res_sig = client.post("/api/orders/razorpay/verify", json={
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": f"pay_bad_{uid}",
            "razorpay_signature": "forged_signature"
        })
    assert res_sig.status_code == 400

    # Valid signature, wrong amount on gateway
    pay_id = f"pay_amt_{uid}"
    sig = compute_sig(rzp_order_id, pay_id)
    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.routers.orders.fetch_payment_details", return_value={
             "id": pay_id,
             "order_id": rzp_order_id,
             "amount": 100.0,
             "currency": "INR",
             "status": "captured",
             "method": "upi"
         }):
        res_amt = client.post("/api/orders/razorpay/verify", json={
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": sig
        })
    assert res_amt.status_code == 400
    assert "amount mismatch" in res_amt.json()["detail"].lower()

    db = get_database()
    db_order = asyncio.run(db.orders.find_one({"id": internal_id}))
    assert db_order["paymentStatus"] == "Pending"


def test_cancelled_and_failed_payment_without_order_id():
    """Scenario 7 & 8: Cancelled/failed redirect callback resolves via razorpay_order_id."""
    uid = uuid.uuid4().hex[:6]
    rzp_order_id = f"order_cancel_{uid}"
    created = _create_rzp_order(rzp_order_id)
    internal_id = created["order_id"]

    res_fail = client.post("/api/orders/razorpay/payment-failed", json={
        "razorpay_order_id": rzp_order_id,
        "error_code": "BAD_REQUEST_ERROR",
        "error_reason": "payment_cancelled",
        "error_description": "User cancelled UPI payment"
    })
    assert res_fail.status_code == 200
    assert res_fail.json()["order_id"] == internal_id

    with patch("app.razorpay_service.is_razorpay_configured", return_value=False):
        st = client.get(f"/api/orders/{internal_id}/payment-status?rzp_order_id={rzp_order_id}")
    assert st.status_code == 200
    assert st.json()["paymentStatus"] == "Failed"


def test_payment_status_gateway_reconciliation_for_upi_app_switch_reload():
    """
    Scenario 10: Mobile browser reloaded checkout.html without query params after UPI payment.
    GET /payment-status reconciles against Razorpay order.payments() API and confirms order.
    """
    uid = uuid.uuid4().hex[:6]
    rzp_order_id = f"order_rec_{uid}"
    created = _create_rzp_order(rzp_order_id)
    internal_id = created["order_id"]
    pay_id = f"pay_rec_{uid}"

    gw_payments = [{
        "id": pay_id,
        "order_id": rzp_order_id,
        "amount": 5040.0,
        "currency": "INR",
        "status": "captured",
        "method": "upi"
    }]

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.routers.orders.fetch_order_payments", return_value=gw_payments):
        st = client.get(f"/api/orders/{internal_id}/payment-status?rzp_order_id={rzp_order_id}")

    assert st.status_code == 200
    data = st.json()
    assert data["paymentStatus"] == "Paid"
    assert data["paymentMethod"] == "Razorpay (UPI)"
    assert data["razorpay_payment_id"] == pay_id
    assert data["order"]["id"] == internal_id
    assert data["order"]["paymentStatus"] == "Paid"
    assert data["order"]["status"] == "Processing"


def test_cod_and_card_netbanking_regression():
    """Scenario 11 & 12: COD checkout is blocked (400) while Card/Netbanking Razorpay verification succeeds."""
    # COD attempts must be rejected
    for bad_method in ["Cash on Delivery", "COD", "cod", "cash", None]:
        payload = {
            "customer": "Zara COD",
            "email": "zara.cod@example.com",
            "phone": "9876543210",
            "city": "Hyderabad",
            "state": "Telangana",
            "address": "Road 1, Jubilee Hills",
            "total": 5040.0,
            "items": [{"id": 1, "qty": 1}]
        }
        if bad_method is not None:
            payload["paymentMethod"] = bad_method
        cod_res = client.post("/api/orders", json=payload)
        assert cod_res.status_code == 400
        assert "unavailable" in cod_res.json()["detail"].lower()

    # Sneaking COD into /razorpay/create-order must also fail cleanly
    rzp_cod_res = client.post("/api/orders/razorpay/create-order", json={
        "customer": "Zara COD",
        "email": "zara.cod@example.com",
        "city": "Hyderabad",
        "state": "Telangana",
        "address": "Road 1, Jubilee Hills",
        "paymentMethod": "Cash on Delivery",
        "items": [{"id": 1, "qty": 1}]
    })
    assert rzp_cod_res.status_code == 400

    # Card & Netbanking
    for idx, method in enumerate(["card", "netbanking"]):
        uid = uuid.uuid4().hex[:6]
        rzp_id = f"order_{method}_{idx}_{uid}"
        created = _create_rzp_order(rzp_id)
        pay_id = f"pay_{method}_{uid}"
        sig = compute_sig(rzp_id, pay_id)
        with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
             patch("app.routers.orders.fetch_payment_details", return_value={
                 "id": pay_id,
                 "order_id": rzp_id,
                 "amount": 5040.0,
                 "currency": "INR",
                 "status": "captured",
                 "method": method
             }):
            v_res = client.post("/api/orders/razorpay/verify", json={
                "order_id": created["order_id"],
                "razorpay_order_id": rzp_id,
                "razorpay_payment_id": pay_id,
                "razorpay_signature": sig
            })
        assert v_res.status_code == 200
        assert v_res.json()["order"]["paymentStatus"] == "Paid"
        assert v_res.json()["order"]["paymentMethod"] == f"Razorpay ({method.upper()})"
