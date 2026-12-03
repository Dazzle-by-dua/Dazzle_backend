import asyncio
import hmac
import hashlib
import uuid
import pytest
from unittest.mock import patch
from starlette.testclient import TestClient

from app.main import app
from app.config import RAZORPAY_KEY_SECRET
from app.database import init_db, reset_all_data, db_manager

from tests.conftest import (
    TEST_ADMIN_USERNAME,
    TEST_ADMIN_PASSWORD,
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_NAME
)

client = TestClient(app)

@pytest.fixture(scope="session", autouse=True)
def app_lifespan():
    with client:
        yield

@pytest.fixture(autouse=True)
def reset_db_between_tests():
    login_res = client.post("/api/auth/login", json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD})
    if login_res.status_code == 200:
        token = login_res.json().get("token")
        if token:
            client.post("/api/backup/reset", headers={"Authorization": f"Bearer {token}"})

# 1. Health & Root
def test_root_and_health():
    res = client.get("/")
    assert res.status_code == 200
    assert res.json()["brand"] == "Dazzle by Dua"
    assert "MongoDB" in res.json()["database"]

    # Production GET /health endpoint reflects database connectivity
    # (connected for live MongoDB clusters, disconnected when running isolated in-memory mock)
    expected_db_status = "disconnected" if db_manager.is_mock else "connected"
    expected_connected = not db_manager.is_mock

    res_health = client.get("/health")
    assert res_health.status_code == 200
    health_json = res_health.json()
    assert health_json["status"] == "ok"
    assert health_json["database"] == expected_db_status

    # Extended GET /api/health
    res_api_health = client.get("/api/health")
    assert res_api_health.status_code == 200
    data = res_api_health.json()
    assert data["status"] == "ok"
    assert "database" in data
    assert data["database"]["connected"] is expected_connected
    assert data["database"]["status"] == expected_db_status

# 2. Authentication
def test_admin_auth_success_and_failure():
    # Invalid password
    res = client.post("/api/auth/login", json={"username": TEST_ADMIN_USERNAME, "password": "wrongpassword"})
    assert res.status_code == 401

    # Valid login with test admin
    res = client.post("/api/auth/login", json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD})
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert "token" in data
    assert data["user"]["user"] == TEST_ADMIN_NAME

    token = data["token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Verify /api/auth/me
    res_me = client.get("/api/auth/me", headers=headers)
    assert res_me.status_code == 200
    assert res_me.json()["email"] == TEST_ADMIN_EMAIL

    # Logout (from legitimate frontend origin with matching double-submit X-CSRF-Token)
    res_logout = client.post(
        "/api/auth/logout",
        headers={"Origin": "https://dazzlebydua.com", "X-CSRF-Token": data.get("csrf_token", "")}
    )
    assert res_logout.status_code == 200
    client.cookies.clear()

# Helper to get admin headers (clear cookies so subsequent guest tests remain unauthenticated)
def get_auth_headers():
    res = client.post("/api/auth/login", json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD})
    token = res.json()["token"]
    client.cookies.clear()
    return {"Authorization": f"Bearer {token}"}

# 3. Products Endpoints
def test_products_crud():
    headers = get_auth_headers()

    # Get initial products
    res = client.get("/api/products")
    assert res.status_code == 200
    products = res.json()
    assert len(products) == 8

    # Filter by category
    res_cat = client.get("/api/products?category=necklaces")
    assert res_cat.status_code == 200
    assert all(p["category"] == "necklaces" for p in res_cat.json())

    # Filter by inStock
    res_stock = client.get("/api/products?inStock=false")
    assert res_stock.status_code == 200
    assert len(res_stock.json()) >= 1

    # Add product
    new_prod_payload = {
        "name": "Emerald Solitaire Pendant",
        "price": 7990,
        "oldPrice": 9990,
        "category": "necklaces",
        "inStock": True,
        "sku": "DBD-NC-009",
        "material": "18K Gold Vermeil & Lab Emerald",
        "description": "Timeless radiant green emerald pendant.",
        "badges": ["new"],
        "variants": ["18K Champagne Gold"],
        "images": ["product_flower_necklace.jpg"]
    }
    res_add = client.post("/api/products", json=new_prod_payload, headers=headers)
    assert res_add.status_code == 201
    new_prod = res_add.json()
    new_id = new_prod["id"]
    assert new_prod["name"] == "Emerald Solitaire Pendant"

    # Toggle stock
    res_toggle = client.patch(f"/api/products/{new_id}/stock", json={"inStock": False}, headers=headers)
    assert res_toggle.status_code == 200
    assert res_toggle.json()["inStock"] is False

    # Update product
    res_update = client.put(f"/api/products/{new_id}", json={"price": 8490}, headers=headers)
    assert res_update.status_code == 200
    assert res_update.json()["price"] == 8490

    # Get details map
    res_details = client.get("/api/products/details/map")
    assert res_details.status_code == 200
    assert str(new_id) in res_details.json()

    # Delete product
    res_del = client.delete(f"/api/products/{new_id}", headers=headers)
    assert res_del.status_code == 200

# 4. Categories Endpoints
def test_categories_crud():
    headers = get_auth_headers()

    res = client.get("/api/categories")
    assert res.status_code == 200
    assert len(res.json()) >= 4

    # Add category
    new_cat = {
        "id": "anklets",
        "name": "Anklets",
        "desc": "Dainty handcrafted anklets",
        "img": "product_bracelet.jpg"
    }
    res_add = client.post("/api/categories", json=new_cat, headers=headers)
    assert res_add.status_code == 201
    assert res_add.json()["name"] == "Anklets"

    # Update category
    res_up = client.put("/api/categories/anklets", json={"name": "Fine Anklets"}, headers=headers)
    assert res_up.status_code == 200
    assert res_up.json()["name"] == "Fine Anklets"

    # Delete category
    res_del = client.delete("/api/categories/anklets", headers=headers)
    assert res_del.status_code == 200

# 5. Orders Endpoints
def test_orders_flow():
    headers = get_auth_headers()

    # Verify COD and unverified direct order creation on POST /api/orders are rejected
    res_cod = client.post("/api/orders", json={
        "customer": "Rania Al-Noor",
        "email": "rania@example.com",
        "phone": "+91 99887 76655",
        "address": "404 Sky Towers, Worli, Mumbai",
        "city": "Mumbai",
        "state": "Maharashtra",
        "total": 5080,
        "paymentMethod": "Cash on Delivery",
        "items": [{"id": 1, "name": "Flower Pendant Necklace", "price": 4990, "qty": 1, "variant": "18K Gold"}]
    })
    assert res_cod.status_code == 400
    assert "unavailable" in res_cod.json()["detail"].lower()

    # Place online Razorpay order (storefront)
    order_data = {
        "customer": "Rania Al-Noor",
        "email": "rania@example.com",
        "phone": "+91 99887 76655",
        "address": "404 Sky Towers, Worli, Mumbai",
        "city": "Mumbai",
        "state": "Maharashtra",
        "items": [
            {"id": 1, "name": "Flower Pendant Necklace", "price": 4990, "qty": 1, "variant": "18K Gold"}
        ]
    }
    rzp_id = f"order_api_{uuid.uuid4().hex[:8]}"
    pay_id = f"pay_api_{uuid.uuid4().hex[:8]}"
    sec_key = RAZORPAY_KEY_SECRET or "test_secret_key"
    sig = hmac.new(sec_key.encode("utf-8"), f"{rzp_id}|{pay_id}".encode("utf-8"), hashlib.sha256).hexdigest()

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.RAZORPAY_KEY_SECRET", sec_key), \
         patch("app.razorpay_service.get_razorpay_client") as mock_client:
        mock_client.return_value.order.create.side_effect = lambda p: {
            "id": rzp_id, "amount": p["amount"], "currency": "INR", "receipt": p.get("receipt", "R"), "status": "created"
        }
        res_create = client.post("/api/orders/razorpay/create-order", json=order_data)
    assert res_create.status_code == 200
    created_data = res_create.json()
    order_id = created_data["order_id"]

    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.RAZORPAY_KEY_SECRET", sec_key), \
         patch("app.routers.orders.fetch_payment_details", return_value={
             "id": pay_id, "order_id": rzp_id, "amount": created_data["total"], "currency": "INR", "status": "captured", "method": "upi"
         }):
        res_verify = client.post("/api/orders/razorpay/verify", json={
            "order_id": order_id, "razorpay_order_id": rzp_id, "razorpay_payment_id": pay_id, "razorpay_signature": sig
        })
    assert res_verify.status_code == 200
    created_order = res_verify.json()["order"]
    assert created_order["status"] == "Processing"
    assert created_order["paymentStatus"] == "Paid"

    # Update status (admin)
    res_stat = client.patch(f"/api/orders/{order_id}/status", json={"status": "Shipped"}, headers=headers)
    assert res_stat.status_code == 200
    assert res_stat.json()["status"] == "Shipped"

    # Verify GET /api/orders requires authentication (using unauthenticated client without session cookies)
    unauth_client = TestClient(app)
    res_unauth_orders = unauth_client.get("/api/orders")
    assert res_unauth_orders.status_code == 401

    res_unauth_order_id = unauth_client.get(f"/api/orders/{order_id}")
    assert res_unauth_order_id.status_code == 401

    # Authenticated admin order retrieval succeeds
    res_auth_orders = client.get("/api/orders", headers=headers)
    assert res_auth_orders.status_code == 200
    assert any(o["id"] == order_id for o in res_auth_orders.json())

    res_auth_order_id = client.get(f"/api/orders/{order_id}", headers=headers)
    assert res_auth_order_id.status_code == 200
    assert res_auth_order_id.json()["customer"] == "Rania Al-Noor"

    # Verify unauthenticated anonymous payment-status lookup without Razorpay order ID fails (401),
    # while authenticated lookup succeeds
    res_unauth_status = unauth_client.get(f"/api/orders/{order_id}/payment-status")
    assert res_unauth_status.status_code == 401
    res_auth_status = client.get(f"/api/orders/{order_id}/payment-status", headers=headers)
    assert res_auth_status.status_code == 200
    assert res_auth_status.json()["order_id"] == order_id

    # Customer analytics should now have rania
    res_cust = client.get("/api/customers", headers=headers)
    assert res_cust.status_code == 200
    assert any(c["email"].lower() == "rania@example.com" for c in res_cust.json())

# 6. Reviews Endpoints
def test_reviews_flow():
    headers = get_auth_headers()

    # Submit review (storefront)
    rev_payload = {
        "name": "Kavita S.",
        "rating": 5,
        "text": "Stunning piece of jewellery, highly recommended!",
        "product": "Flower Pendant Necklace"
    }
    res_rev = client.post("/api/reviews", json=rev_payload, headers=headers)
    assert res_rev.status_code == 201
    rev_id = res_rev.json()["id"]

    # Approve/hide review (admin)
    res_hide = client.patch(f"/api/reviews/{rev_id}/status", json={"approved": False}, headers=headers)
    assert res_hide.status_code == 200
    assert res_hide.json()["approved"] is False

    # Storefront query approved only
    res_approved = client.get("/api/reviews?approved_only=true")
    assert res_approved.status_code == 200
    assert all(r["approved"] is True for r in res_approved.json())

# 7. Offers & Coupons Validation
def test_offers_and_coupon_validation():
    headers = get_auth_headers()

    # Validate coupon DAZZLE10 with order total 5000 (10% off -> 500)
    res_val = client.post("/api/offers/coupons/validate", json={"code": "DAZZLE10", "orderTotal": 5000})
    assert res_val.status_code == 200
    data = res_val.json()
    assert data["valid"] is True
    assert data["discountAmount"] == 500.0

    # Validate with order below minimum (DAZZLE10 requires 1500)
    res_low = client.post("/api/offers/coupons/validate", json={"code": "DAZZLE10", "orderTotal": 500})
    assert res_low.status_code == 200
    assert res_low.json()["valid"] is False

    # Validate non-existing code
    res_none = client.post("/api/offers/coupons/validate", json={"code": "FAKECODE", "orderTotal": 5000})
    assert res_none.status_code == 200
    assert res_none.json()["valid"] is False

# 8. Homepage, Settings, Navigation, Pages
def test_cms_configurations():
    headers = get_auth_headers()

    # Homepage
    res_hp = client.get("/api/homepage")
    assert res_hp.status_code == 200
    assert "hero" in res_hp.json()
    assert "announcement" in res_hp.json()

    # Update section
    res_up_hp = client.patch("/api/homepage/announcement", json={"text": "Exclusive Holiday Sale Live Now!"}, headers=headers)
    assert res_up_hp.status_code == 200
    assert res_up_hp.json()["announcement"]["text"] == "Exclusive Holiday Sale Live Now!"

    # Settings
    res_set = client.get("/api/settings")
    assert res_set.status_code == 200
    assert res_set.json()["siteName"] == "Dazzle by Dua"

    # Navigation
    res_nav = client.get("/api/navigation")
    assert res_nav.status_code == 200
    assert len(res_nav.json()["header"]) >= 6

    # Pages
    res_pages = client.get("/api/pages")
    assert res_pages.status_code == 200
    assert "care_guide" in res_pages.json()

# 9. Dashboard Stats
def test_dashboard_stats():
    headers = get_auth_headers()
    res = client.get("/api/dashboard/stats", headers=headers)
    assert res.status_code == 200
    stats = res.json()
    assert stats["totalProducts"] >= 8
    assert stats["totalOrders"] >= 3
    assert stats["totalRevenue"] > 0
    assert len(stats["recentOrders"]) >= 1

# 10. Backup Export, Reset & Import
def test_backup_and_restore():
    headers = get_auth_headers()

    # Export
    res_exp = client.get("/api/backup/export", headers=headers)
    assert res_exp.status_code == 200
    backup_data = res_exp.json()

    # Verify all 8 frontend keys exist
    expected_keys = ["products", "categories", "reviews", "offers", "homepage", "orders", "settings", "navigation"]
    for k in expected_keys:
        assert k in backup_data

    # Modify one product and import
    backup_data["products"][0]["name"] = "Imported Royal Pearl Necklace"
    res_imp = client.post("/api/backup/import", json=backup_data, headers=headers)
    assert res_imp.status_code == 200

    # Verify product updated
    res_prods = client.get("/api/products")
    assert any(p["name"] == "Imported Royal Pearl Necklace" for p in res_prods.json())

    # Reset
    res_reset = client.post("/api/backup/reset", headers=headers)
    assert res_reset.status_code == 200

# 11. Image Upload & Validation
def test_upload_validation_and_cloudinary():
    headers = get_auth_headers()

    # Reject non-image MIME type
    res_bad_type = client.post(
        "/api/upload/image",
        headers=headers,
        files={"file": ("test.txt", b"plain text", "text/plain")}
    )
    assert res_bad_type.status_code == 400

    # Reject file exceeding 10MB
    large_payload = b"0" * (11 * 1024 * 1024)
    res_large = client.post(
        "/api/upload/image",
        headers=headers,
        files={"file": ("large.jpg", large_payload, "image/jpeg")}
    )
    assert res_large.status_code == 413

    # Upload valid image to Cloudinary (mock Cloudinary SDK when running offline without credentials)
    from unittest.mock import patch
    from app.cloudinary_service import is_cloudinary_configured
    gif_bytes = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
    if is_cloudinary_configured():
        res_ok = client.post(
            "/api/upload/image",
            headers=headers,
            data={"folder": "dazzle_by_dua/products"},
            files={"file": ("secondary_test.gif", gif_bytes, "image/gif")}
        )
    else:
        with patch("app.cloudinary_service.is_cloudinary_configured", return_value=True), \
             patch("cloudinary.uploader.upload", return_value={
                 "secure_url": "https://res.cloudinary.com/demo/image/upload/v1/dazzle_by_dua/products/secondary_test.gif",
                 "public_id": "dazzle_by_dua/products/secondary_test",
                 "format": "gif",
                 "bytes": len(gif_bytes),
                 "width": 1,
                 "height": 1,
                 "created_at": "2026-12-01T00:00:00Z"
             }):
            res_ok = client.post(
                "/api/upload/image",
                headers=headers,
                data={"folder": "dazzle_by_dua/products"},
                files={"file": ("secondary_test.gif", gif_bytes, "image/gif")}
            )
    assert res_ok.status_code == 200
    data = res_ok.json()
    assert data["success"] is True
    assert "secure_url" in data
    assert data["secure_url"].startswith("http")
    assert "public_id" in data
