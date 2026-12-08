"""
Backend regression tests verifying immediate MongoDB visibility and targeted
cache-prevention headers for newly added products on public product endpoints.
"""

from unittest.mock import patch
import pytest
from starlette.testclient import TestClient

from app.main import app
from tests.conftest import TEST_ADMIN_USERNAME, TEST_ADMIN_PASSWORD

client = TestClient(app)


@pytest.fixture(scope="session", autouse=True)
def app_lifespan():
    with client:
        yield


@pytest.fixture(autouse=True)
def reset_state():
    login_res = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
    )
    if login_res.status_code == 200:
        token = login_res.json().get("token")
        if token:
            client.post("/api/backup/reset", headers={"Authorization": f"Bearer {token}"})
    client.cookies.clear()
    yield
    client.cookies.clear()


def _admin_headers():
    res = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
    )
    assert res.status_code == 200
    token = res.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_newly_added_product_visible_immediately_with_no_cache_headers():
    """Verify POST /api/products immediately shows in GET /api/products with no-store headers."""
    headers = _admin_headers()

    new_prod = {
        "name": "Royal Kundan Choker",
        "price": 7490,
        "oldPrice": 8990,
        "category": "necklaces",
        "img": "https://cdn.example.com/royal-kundan.webp",
        "badges": ["new"],
        "inStock": True,
        "description": "Newly added luxury necklace.",
    }
    add_res = client.post("/api/products", json=new_prod, headers=headers)
    assert add_res.status_code == 201, add_res.text
    created = add_res.json()
    created_id = created["id"]

    # Immediate public fetch (including frontend cache-buster _t query parameter)
    list_res = client.get("/api/products?_t=1700000000123")
    assert list_res.status_code == 200
    assert "no-store" in list_res.headers.get("Cache-Control", "").lower()
    assert "no-cache" in list_res.headers.get("Cache-Control", "").lower()
    assert "must-revalidate" in list_res.headers.get("Cache-Control", "").lower()
    assert list_res.headers.get("Pragma") == "no-cache"
    assert list_res.headers.get("Expires") == "0"

    products = list_res.json()
    assert len(products) > 0
    assert products[0]["id"] == created_id
    assert products[0]["name"] == "Royal Kundan Choker"

    # Single product detail endpoint and details/map also include no-store headers and new item
    detail_res = client.get(f"/api/products/{created_id}?_t=1700000000124")
    assert detail_res.status_code == 200
    assert detail_res.json()["name"] == "Royal Kundan Choker"
    assert "no-store" in detail_res.headers.get("Cache-Control", "").lower()

    map_res = client.get("/api/products/details/map?_t=1700000000125")
    assert map_res.status_code == 200
    assert str(created_id) in map_res.json()
    assert "no-store" in map_res.headers.get("Cache-Control", "").lower()


def test_cache_prevention_is_targeted_not_global():
    """Ensure targeted no-cache headers apply to /api/products without disabling caching globally."""
    root_res = client.get("/")
    assert root_res.status_code == 200
    assert root_res.headers.get("Cache-Control") is None


def test_product_update_stock_and_delete_reflect_immediately():
    """Verify product edit, stock toggle, and deletion appear immediately on subsequent fetches."""
    headers = _admin_headers()

    add_res = client.post(
        "/api/products",
        json={
            "name": "Emerald Glow Ring",
            "price": 2990,
            "category": "rings",
            "inStock": True,
        },
        headers=headers,
    )
    assert add_res.status_code == 201
    pid = add_res.json()["id"]

    # Update price immediately
    upd_res = client.put(f"/api/products/{pid}", json={"price": 3290}, headers=headers)
    assert upd_res.status_code == 200
    list_after_upd = client.get("/api/products?_t=1700000000200").json()
    matched = next(p for p in list_after_upd if p["id"] == pid)
    assert matched["price"] == 3290

    # Toggle stock immediately
    stock_res = client.patch(f"/api/products/{pid}/stock", json={"inStock": False}, headers=headers)
    assert stock_res.status_code == 200
    list_after_stock = client.get("/api/products?_t=1700000000300").json()
    matched_stock = next(p for p in list_after_stock if p["id"] == pid)
    assert matched_stock["inStock"] is False

    # Delete immediately
    del_res = client.delete(f"/api/products/{pid}", headers=headers)
    assert del_res.status_code == 200
    list_after_del = client.get("/api/products?_t=1700000000400").json()
    assert all(p["id"] != pid for p in list_after_del)
