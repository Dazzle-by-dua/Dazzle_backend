import datetime
import pytest
from starlette.testclient import TestClient

from app.main import app
from app.database import get_database
from app.security import create_access_token
from app.routers.reviews import recalculate_all_product_ratings

from tests.conftest import TEST_ADMIN_USERNAME, TEST_ADMIN_PASSWORD

client = TestClient(app)


@pytest.fixture(scope="session", autouse=True)
def app_lifespan():
    with client:
        yield


@pytest.fixture(autouse=True)
def reset_db_between_tests():
    login_res = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
    )
    if login_res.status_code == 200:
        token = login_res.json().get("token")
        if token:
            client.post("/api/backup/reset", headers={"Authorization": f"Bearer {token}"})


def get_admin_headers():
    client.cookies.clear()
    res = client.post(
        "/api/auth/login",
        json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD},
    )
    token = res.json()["token"]
    client.cookies.clear()
    return {"Authorization": f"Bearer {token}"}


def create_customer_headers(customer_id: str, email: str, name: str):
    token = create_access_token({
        "sub": email,
        "email": email,
        "name": name,
        "role": "customer",
        "token_version": 1,
    })
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.anyio
async def test_product_rating_recalculation_lifecycle():
    db = get_database()
    admin_headers = get_admin_headers()

    # 1. New product without reviews defaults to rating=0.0, reviews=0
    res_create = client.post(
        "/api/products",
        json={"name": "Test Sapphire Choker", "price": 5499, "category": "necklaces"},
        headers=admin_headers,
    )
    assert res_create.status_code == 201
    prod = res_create.json()
    pid = prod["id"]
    assert prod["rating"] == 0.0
    assert prod["reviews"] == 0

    # Setup two eligible customers with delivered orders
    for idx in (1, 2):
        email = f"buyer{idx}@example.com"
        cid = f"cust_rating_{idx}"
        await db.customers.delete_many({"email": email})
        await db.customers.insert_one({
            "id": cid,
            "name": f"Buyer {idx}",
            "email": email,
            "token_version": 1,
            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        })
        await db.orders.insert_one({
            "id": f"DBD-ORD-{idx}",
            "customer": f"Buyer {idx}",
            "email": email,
            "customer_id": cid,
            "customer_email": email,
            "status": "Delivered",
            "paymentStatus": "Paid",
            "paymentMethod": "Razorpay Online",
            "items": [{"id": pid, "name": "Test Sapphire Choker", "price": 5499}],
        })

    # 2. Customer adds an approved review (rating 5) -> product becomes 5.0 (1)
    cust1_headers = create_customer_headers("cust_rating_1", "buyer1@example.com", "Buyer 1")
    r1 = client.post(
        "/api/reviews",
        json={"product_id": pid, "rating": 5, "text": "Loved it!"},
        headers=cust1_headers,
    )
    assert r1.status_code == 201
    r1_id = r1.json()["id"]

    p_after_r1 = client.get(f"/api/products/{pid}").json()
    assert p_after_r1["rating"] == 5.0
    assert p_after_r1["reviews"] == 1

    # 3. Second customer adds an approved review (rating 4) -> product becomes 4.5 (2)
    cust2_headers = create_customer_headers("cust_rating_2", "buyer2@example.com", "Buyer 2")
    r2 = client.post(
        "/api/reviews",
        json={"product_id": pid, "rating": 4, "text": "Very pretty."},
        headers=cust2_headers,
    )
    assert r2.status_code == 201
    r2_id = r2.json()["id"]

    p_after_r2 = client.get(f"/api/products/{pid}").json()
    assert p_after_r2["rating"] == 4.5
    assert p_after_r2["reviews"] == 2

    # 4. Admin adds an unapproved (rejected) review (rating 1) -> excluded from calculation
    r_unapproved = client.post(
        "/api/reviews",
        json={
            "name": "Pending User",
            "product_id": pid,
            "product": "Test Sapphire Choker",
            "rating": 1,
            "text": "Should not count while unapproved",
            "approved": False,
        },
        headers=admin_headers,
    )
    assert r_unapproved.status_code == 201
    r_unapp_id = r_unapproved.json()["id"]

    p_still_45 = client.get(f"/api/products/{pid}").json()
    assert p_still_45["rating"] == 4.5
    assert p_still_45["reviews"] == 2

    # 5. Customer edits existing review (4 -> 2) -> avg (5+2)/2 = 3.5 (2)
    r2_edit = client.put(
        f"/api/reviews/{r2_id}",
        json={"rating": 2, "text": "Updated review rating"},
        headers=cust2_headers,
    )
    assert r2_edit.status_code == 200
    p_after_edit = client.get(f"/api/products/{pid}").json()
    assert p_after_edit["rating"] == 3.5
    assert p_after_edit["reviews"] == 2

    # 6. Admin rejects r1 (approved=False) -> only r2 (rating 2) remains -> 2.0 (1)
    r1_reject = client.patch(
        f"/api/reviews/{r1_id}/status",
        json={"approved": False},
        headers=admin_headers,
    )
    assert r1_reject.status_code == 200
    p_after_reject = client.get(f"/api/products/{pid}").json()
    assert p_after_reject["rating"] == 2.0
    assert p_after_reject["reviews"] == 1

    # 7. Admin approves r_unapp_id (rating 1) -> avg (2+1)/2 = 1.5 (2)
    r_approve = client.patch(
        f"/api/reviews/{r_unapp_id}/status",
        json={"approved": True},
        headers=admin_headers,
    )
    assert r_approve.status_code == 200
    p_after_approve = client.get(f"/api/products/{pid}").json()
    assert p_after_approve["rating"] == 1.5
    assert p_after_approve["reviews"] == 2

    # 8. Admin deletes all remaining approved reviews -> resets to 0.0 (0)
    assert client.delete(f"/api/reviews/{r2_id}", headers=admin_headers).status_code == 200
    p_one_left = client.get(f"/api/products/{pid}").json()
    assert p_one_left["rating"] == 1.0
    assert p_one_left["reviews"] == 1

    assert client.delete(f"/api/reviews/{r_unapp_id}", headers=admin_headers).status_code == 200
    p_none_left = client.get(f"/api/products/{pid}").json()
    assert p_none_left["rating"] == 0.0
    assert p_none_left["reviews"] == 0


@pytest.mark.anyio
async def test_backend_rating_sorting_and_existing_recalc():
    db = get_database()
    await db.products.delete_many({})
    await db.reviews.delete_many({})

    # Insert products covering: different ratings, equal ratings w/ diff reviews,
    # equal ratings & reviews w/ diff IDs, and unreviewed w/ stale rating 5.0
    await db.products.insert_many([
        {"id": 10, "name": "Unreviewed Stale", "price": 1000, "category": "rings", "rating": 5.0, "reviews": 0, "inStock": True},
        {"id": 20, "name": "Mid Rated", "price": 3000, "category": "rings", "rating": 4.2, "reviews": 10, "inStock": True},
        {"id": 30, "name": "Tied Low Count", "price": 2000, "category": "rings", "rating": 4.8, "reviews": 3, "inStock": True},
        {"id": 40, "name": "Tied High Count", "price": 4000, "category": "rings", "rating": 4.8, "reviews": 12, "inStock": True},
        {"id": 50, "name": "Same Tie Older", "price": 2500, "category": "rings", "rating": 4.9, "reviews": 5, "inStock": True},
        {"id": 60, "name": "Same Tie Newer", "price": 1500, "category": "rings", "rating": 4.9, "reviews": 5, "inStock": True},
    ])

    res_rating = client.get("/api/products?sort=rating")
    assert res_rating.status_code == 200
    ordered_ids = [p["id"] for p in res_rating.json()]
    # Expected:
    # 4.9 (5, id 60), 4.9 (5, id 50), 4.8 (12, id 40), 4.8 (3, id 30), 4.2 (10, id 20), unreviewed (0, id 10)
    assert ordered_ids == [60, 50, 40, 30, 20, 10]

    # Verify other sorts remain functional
    assert [p["id"] for p in client.get("/api/products?sort=price_asc").json()] == [10, 60, 30, 50, 20, 40]
    assert [p["id"] for p in client.get("/api/products?sort=price_desc").json()] == [40, 20, 50, 30, 60, 10]
    assert [p["id"] for p in client.get("/api/products?sort=newest").json()] == [60, 50, 40, 30, 20, 10]

    # Verify recalculate_all_product_ratings sets unreviewed products to 0.0 and computes averages
    await db.reviews.insert_many([
        {"id": 1, "product_id": 20, "product": "Mid Rated", "rating": 5, "approved": True, "text": "Great", "name": "A"},
        {"id": 2, "product_id": 20, "product": "Mid Rated", "rating": 4, "approved": True, "text": "Good", "name": "B"},
        {"id": 3, "product_id": 20, "product": "Mid Rated", "rating": 1, "approved": False, "text": "Hidden", "name": "C"},
    ])
    await recalculate_all_product_ratings(db)
    p20 = await db.products.find_one({"id": 20})
    p10 = await db.products.find_one({"id": 10})
    assert p20["rating"] == 4.5
    assert p20["reviews"] == 2
    assert p10["rating"] == 0.0
    assert p10["reviews"] == 0
