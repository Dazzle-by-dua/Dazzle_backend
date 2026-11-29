import io
from unittest.mock import patch, AsyncMock
from starlette.testclient import TestClient

from app.main import app
from tests.conftest import TEST_ADMIN_USERNAME, TEST_ADMIN_PASSWORD

client = TestClient(app)


def _get_admin_headers():
    res = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
    )
    assert res.status_code == 200
    token = res.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_edit_product_details_images_and_no_duplicates():
    headers = _get_admin_headers()
    client.post("/api/backup/reset", headers=headers)

    before_res = client.get("/api/products")
    assert before_res.status_code == 200
    initial_products = before_res.json()
    initial_count = len(initial_products)
    target_id = initial_products[0]["id"]

    update_payload = {
        "name": "Pearl Drop Earrings — Royal Edition",
        "price": 4490.5,
        "oldPrice": None,
        "category": "earrings",
        "sku": "DBD-ER-002-REV",
        "inStock": False,
        "img": "https://res.cloudinary.com/demo/image/upload/v1/primary_new.jpg",
        "images": [
            "https://res.cloudinary.com/demo/image/upload/v1/primary_new.jpg",
            "https://res.cloudinary.com/demo/image/upload/v1/angle_2.jpg",
        ],
        "badges": ["bestseller", "new"],
        "material": "22K Gold Vermeil & Freshwater Pearls",
        "dimensions": "Drop length: 35mm",
        "description": "Updated handcrafted pearl drop earrings.",
        "variants": ["22K Gold", "Rose Gold"],
        "colorVariants": [
            {
                "color": "22K Gold",
                "img": "https://res.cloudinary.com/demo/image/upload/v1/primary_new.jpg",
                "images": ["https://res.cloudinary.com/demo/image/upload/v1/angle_2.jpg"],
            },
            {
                "color": "Rose Gold",
                "img": "https://res.cloudinary.com/demo/image/upload/v1/rose.jpg",
                "images": [],
            },
        ],
    }

    res_put = client.put(f"/api/products/{target_id}", json=update_payload, headers=headers)
    assert res_put.status_code == 200
    updated = res_put.json()
    assert updated["id"] == target_id
    assert updated["name"] == "Pearl Drop Earrings — Royal Edition"
    assert updated["price"] == 4490.5
    assert updated["oldPrice"] is None
    assert updated["inStock"] is False
    assert updated["img"] == "https://res.cloudinary.com/demo/image/upload/v1/primary_new.jpg"
    assert len(updated["images"]) == 2
    assert len(updated["colorVariants"]) == 2

    # Confirm no duplicate products were created and changes persist on fresh GET
    after_res = client.get("/api/products")
    assert after_res.status_code == 200
    after_products = after_res.json()
    assert len(after_products) == initial_count
    assert sum(1 for p in after_products if p["id"] == target_id) == 1

    single_res = client.get(f"/api/products/{target_id}")
    assert single_res.status_code == 200
    persisted = single_res.json()
    assert persisted["name"] == "Pearl Drop Earrings — Royal Edition"
    assert persisted["oldPrice"] is None
    assert persisted["images"] == update_payload["images"]


def test_upload_and_delete_product_image_flow():
    headers = _get_admin_headers()
    gif_bytes = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"

    mock_upload = AsyncMock(
        return_value={
            "secure_url": "https://res.cloudinary.com/demo/image/upload/v1/dazzle_by_dua/products/test_img.gif",
            "public_id": "dazzle_by_dua/products/test_img",
            "format": "gif",
            "bytes": len(gif_bytes),
            "width": 1,
            "height": 1,
        }
    )
    mock_delete = AsyncMock(return_value={"result": "ok"})

    with patch("app.routers.upload.upload_image_to_cloudinary", mock_upload), patch(
        "app.routers.upload.delete_image_from_cloudinary", mock_delete
    ):
        res_up = client.post(
            "/api/upload/image",
            headers=headers,
            data={"folder": "dazzle_by_dua/products"},
            files={"file": ("test_img.gif", io.BytesIO(gif_bytes), "image/gif")},
        )
        assert res_up.status_code == 200
        up_data = res_up.json()
        assert up_data["success"] is True
        assert up_data["secure_url"].startswith("https://")
        assert up_data["public_id"] == "dazzle_by_dua/products/test_img"

        res_del = client.request(
            "DELETE",
            "/api/upload/image",
            headers=headers,
            json={"public_id": up_data["public_id"]},
        )
        assert res_del.status_code == 200
        assert res_del.json()["success"] is True
