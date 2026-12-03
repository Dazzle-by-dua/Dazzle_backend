import datetime
import hashlib
import hmac
import uuid
import pytest
from unittest.mock import patch
from starlette.testclient import TestClient

from app.main import app
from app.config import RAZORPAY_KEY_SECRET, RAZORPAY_WEBHOOK_SECRET
from app.database import get_database
from app.security import create_access_token
from app.resend_service import generate_order_email_content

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


def get_auth_headers():
    res = client.post("/api/auth/login", json={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD})
    token = res.json()["token"]
    client.cookies.clear()
    return {"Authorization": f"Bearer {token}"}


def compute_payment_signature(rzp_order_id: str, rzp_payment_id: str, secret: str = None) -> str:
    sec = secret or RAZORPAY_KEY_SECRET or "test_secret_key"
    msg = f"{rzp_order_id}|{rzp_payment_id}".encode("utf-8")
    return hmac.new(sec.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _create_rzp_order_for_test(payload: dict, headers: dict = None, verify: bool = False):
    uid = uuid.uuid4().hex[:8]
    rzp_order_id = f"order_combo_{uid}"
    sec_key = RAZORPAY_KEY_SECRET or "test_secret_key"
    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.RAZORPAY_KEY_SECRET", sec_key), \
         patch("app.razorpay_service.get_razorpay_client") as mock_client:
        mock_client.return_value.order.create.side_effect = lambda p: {
            "id": rzp_order_id,
            "amount": p["amount"],
            "currency": "INR",
            "receipt": p.get("receipt", f"RCPT-{uid}"),
            "status": "created"
        }
        res = client.post("/api/orders/razorpay/create-order", json=payload, headers=headers or {})
    if res.status_code != 200 or not verify:
        return res
    created = res.json()
    pay_id = f"pay_combo_{uid}"
    sig = compute_payment_signature(rzp_order_id, pay_id, sec_key)
    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.RAZORPAY_KEY_SECRET", sec_key), \
         patch("app.routers.orders.fetch_payment_details", return_value={
             "id": pay_id,
             "order_id": rzp_order_id,
             "amount": created["total"],
             "currency": "INR",
             "status": "captured",
             "method": "upi"
         }):
        v_res = client.post("/api/orders/razorpay/verify", json={
            "order_id": created["order_id"],
            "razorpay_order_id": rzp_order_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": sig
        })
    assert v_res.status_code == 200, v_res.text
    return v_res


def test_get_combos_and_single_combo_by_id():
    res = client.get("/api/offers/combos")
    assert res.status_code == 200
    combos = res.json()
    assert len(combos) >= 3

    by_id = {c["id"]: c for c in combos}
    for cid in ("cb1", "cb2", "cb3"):
        assert cid in by_id
        combo = by_id[cid]
        assert combo["category"] == "combos"
        assert combo["inStock"] is True
        assert combo["sku"]
        assert combo["img"]
        assert combo["description"]
        assert isinstance(combo["items"], list) and len(combo["items"]) >= 2

        single = client.get(f"/api/offers/combos/{cid}")
        assert single.status_code == 200
        assert single.json()["id"] == cid
        assert single.json()["name"] == combo["name"]
        assert single.json()["price"] == combo["price"]

    missing = client.get("/api/offers/combos/cb-does-not-exist")
    assert missing.status_code == 404


def test_admin_combo_crud_unique_id_stock_and_auth():
    # Unauthenticated mutation guards
    assert client.post("/api/offers/combos", json={"name": "Unauth", "price": 5000}).status_code == 401
    assert client.put("/api/offers/combos/cb1", json={"name": "Unauth"}).status_code == 401
    assert client.patch("/api/offers/combos/cb1/stock", json={"inStock": False}).status_code == 401
    assert client.delete("/api/offers/combos/cb1").status_code == 401

    headers = get_auth_headers()

    # Reject invalid numeric ID, duplicate ID, negative/zero price, unsafe URL
    assert client.post("/api/offers/combos", json={"id": "999", "name": "Bad Num", "price": 1000}, headers=headers).status_code == 400
    assert client.post("/api/offers/combos", json={"id": "cb1", "name": "Dup", "price": 1000}, headers=headers).status_code == 400
    assert client.post("/api/offers/combos", json={"name": "Zero Price", "price": 0}, headers=headers).status_code == 422
    assert client.post("/api/offers/combos", json={"name": "Neg Price", "price": -50}, headers=headers).status_code == 422
    assert client.post("/api/offers/combos", json={"name": "Bad URL", "price": 1000, "img": "javascript:alert(1)"}, headers=headers).status_code == 422

    # Create two combos without IDs -> unique auto-generated IDs & auto discount calculation
    res1 = client.post("/api/offers/combos", json={
        "name": "Festival Sparkle Trio",
        "price": 7500,
        "oldPrice": 10000,
        "items": ["Flower Pendant Necklace", "Minimal Diamond Ring"],
        "itemIds": [1, 4],
        "description": "Festive duo in signature packaging."
    }, headers=headers)
    assert res1.status_code == 201
    c1 = res1.json()
    assert c1["id"].startswith("cb_")
    assert c1["discount"] == "25% OFF"
    assert c1["inStock"] is True

    res2 = client.post("/api/offers/combos", json={
        "name": "Festival Sparkle Trio 2",
        "price": 6000,
        "oldPrice": 8000,
        "items": ["Pearl Drop Earrings"]
    }, headers=headers)
    assert res2.status_code == 201
    c2 = res2.json()
    assert c2["id"] != c1["id"]

    # Update & stock toggle
    upd = client.put(f"/api/offers/combos/{c1['id']}", json={"price": 7200, "stock": 5}, headers=headers)
    assert upd.status_code == 200
    assert upd.json()["price"] == 7200
    assert upd.json()["stock"] == 5

    stk_off = client.patch(f"/api/offers/combos/{c1['id']}/stock", json={"inStock": False}, headers=headers)
    assert stk_off.status_code == 200
    assert stk_off.json()["inStock"] is False

    stk_on = client.patch(f"/api/offers/combos/{c1['id']}/stock", json={"inStock": True}, headers=headers)
    assert stk_on.status_code == 200
    assert stk_on.json()["inStock"] is True

    # Cleanup delete
    del_res = client.delete(f"/api/offers/combos/{c1['id']}", headers=headers)
    assert del_res.status_code == 200
    assert client.get(f"/api/offers/combos/{c1['id']}").status_code == 404


def test_cod_combo_order_enforces_server_price_and_preserves_metadata():
    # Tampered frontend unit price (1.0) & name must be ignored and overwritten with DB cb1 values (10990.0)
    payload = {
        "items": [
            {
                "id": "cb1",
                "name": "Tampered Bridal Set",
                "price": 1.0,
                "qty": 2,
                "isCombo": True
            }
        ],
        "customer": "Hina Tariq",
        "email": "hina@example.com",
        "phone": "+91 98765 00001",
        "address": "Banjara Hills, Road No 12",
        "city": "Hyderabad",
        "state": "Telangana",
        "postal_code": "500034"
    }
    res = _create_rzp_order_for_test(payload, verify=True)
    assert res.status_code == 200
    order = res.json()["order"]

    assert len(order["items"]) == 1
    item = order["items"][0]
    assert item["id"] == "cb1"
    assert item["name"] == "The Bridal Set"
    assert item["price"] == 10990.0
    assert item["oldPrice"] == 14970.0
    assert item["qty"] == 2
    assert item["isCombo"] is True
    assert item["comboItems"] == ["Flower Pendant Necklace", "Pearl Drop Earrings", "Delicate Chain Bracelet"]

    # Subtotal = 2 * 10990 = 21980, Hyderabad delivery = 50 -> total = 22030
    assert order["subtotal"] == 21980.0
    assert order["delivery_fee"] == 50.0
    assert order["total"] == 22030.0

    # Verify email helper renders combo items info cleanly
    email_payload = generate_order_email_content(order)
    assert "COMBO" in email_payload["html"]
    assert "Flower Pendant Necklace" in email_payload["html"]
    assert "Flower Pendant Necklace" in email_payload["text"]


def test_razorpay_combo_order_pricing_and_amount_mismatch_rejected():
    # cb2 price is 8540; Mumbai (Maharashtra) delivery is 90 => ₹8,630 => 863000 paise
    payload = {
        "items": [
            {"id": "cb2", "name": "Hack Duo", "price": 5.0, "qty": 1}
        ],
        "customer": "Nadia Siddiqui",
        "email": "nadia@example.com",
        "phone": "+91 91234 56789",
        "address": "Colaba, Mumbai",
        "city": "Mumbai",
        "state": "Maharashtra",
        "postal_code": "400001"
    }
    mock_rzp_order = {
        "id": "order_combo_rzp_1",
        "amount": 863000,
        "currency": "INR",
        "receipt": "DBD-COMBO-1",
        "status": "created"
    }
    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.get_razorpay_client") as mock_client:
        mock_client.return_value.order.create.return_value = mock_rzp_order
        res = client.post("/api/orders/razorpay/create-order", json=payload)
        assert res.status_code == 200
        data = res.json()
        assert data["total"] == 8630.0
        assert data["amount"] == 863000
        called_args = mock_client.return_value.order.create.call_args[0][0]
        assert called_args["amount"] == 863000

    # Tampered Razorpay gateway payment amount (e.g., ₹5.0 instead of ₹8630.0) must be rejected with 400
    sig = compute_payment_signature("order_combo_rzp_1", "pay_combo_bad_1")
    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.verify_razorpay_signature", return_value=True), \
         patch("app.routers.orders.fetch_payment_details", return_value={
             "id": "pay_combo_bad_1",
             "order_id": "order_combo_rzp_1",
             "amount": 5.0,
             "currency": "INR",
             "status": "captured",
             "method": "upi"
         }):
        bad_verify = client.post("/api/orders/razorpay/verify", json={
            "order_id": data["order_id"],
            "razorpay_order_id": "order_combo_rzp_1",
            "razorpay_payment_id": "pay_combo_bad_1",
            "razorpay_signature": sig
        })
        assert bad_verify.status_code == 400
        assert "mismatch" in bad_verify.json()["detail"].lower()

    # Valid payment verification succeeds and preserves combo line item
    good_sig = compute_payment_signature("order_combo_rzp_1", "pay_combo_ok_1")
    with patch("app.razorpay_service.is_razorpay_configured", return_value=True), \
         patch("app.razorpay_service.verify_razorpay_signature", return_value=True), \
         patch("app.routers.orders.fetch_payment_details", return_value={
             "id": "pay_combo_ok_1",
             "order_id": "order_combo_rzp_1",
             "amount": 8630.0,
             "currency": "INR",
             "status": "captured",
             "method": "upi"
         }):
        ok_verify = client.post("/api/orders/razorpay/verify", json={
            "order_id": data["order_id"],
            "razorpay_order_id": "order_combo_rzp_1",
            "razorpay_payment_id": "pay_combo_ok_1",
            "razorpay_signature": good_sig
        })
        assert ok_verify.status_code == 200
        verified = ok_verify.json()
        assert verified["success"] is True
        assert verified["order"]["paymentStatus"] == "Paid"
        assert verified["order"]["items"][0]["id"] == "cb2"
        assert verified["order"]["items"][0]["isCombo"] is True


def test_combo_and_component_availability_and_stock_validation():
    headers = get_auth_headers()

    # 1. Combo marked out of stock blocks checkout
    assert client.patch("/api/offers/combos/cb2/stock", json={"inStock": False}, headers=headers).status_code == 200
    oos_res = _create_rzp_order_for_test({
        "items": [{"id": "cb2", "qty": 1}],
        "customer": "Sara",
        "email": "sara@example.com",
        "address": "Hyderabad, Telangana",
        "city": "Hyderabad",
        "state": "Telangana"
    })
    assert oos_res.status_code == 400
    assert "out of stock" in oos_res.json()["detail"].lower()

    # 2. Component product (#2 Pearl Drop Earrings, inside cb1) out of stock blocks cb1
    assert client.put("/api/products/2", json={"inStock": False}, headers=headers).status_code == 200
    comp_oos_res = _create_rzp_order_for_test({
        "items": [{"id": "cb1", "qty": 1}],
        "customer": "Sara",
        "email": "sara@example.com",
        "address": "Hyderabad, Telangana",
        "city": "Hyderabad",
        "state": "Telangana"
    })
    assert comp_oos_res.status_code == 400
    assert "out of stock" in comp_oos_res.json()["detail"].lower()

    # 3. Limited numeric combo stock rejects qty > stock, allows qty == stock & decrements to 0 / OOS
    limited = client.post("/api/offers/combos", json={
        "name": "Limited Pearl Pairing",
        "price": 5500,
        "oldPrice": 7000,
        "items": ["Minimal Diamond Ring"],
        "itemIds": [4],
        "stock": 1,
        "inStock": True
    }, headers=headers).json()

    over_res = _create_rzp_order_for_test({
        "items": [{"id": limited["id"], "qty": 2}],
        "customer": "Sara",
        "email": "sara@example.com",
        "address": "Hyderabad, Telangana",
        "city": "Hyderabad",
        "state": "Telangana"
    })
    assert over_res.status_code == 400
    assert "insufficient stock" in over_res.json()["detail"].lower()

    ok_res = _create_rzp_order_for_test({
        "items": [{"id": limited["id"], "qty": 1}],
        "customer": "Sara",
        "email": "sara@example.com",
        "address": "Hyderabad, Telangana",
        "city": "Hyderabad",
        "state": "Telangana"
    }, verify=True)
    assert ok_res.status_code == 200

    after_combo = client.get(f"/api/offers/combos/{limited['id']}").json()
    assert after_combo["stock"] == 0
    assert after_combo["inStock"] is False


def test_combo_with_coupon_and_mixed_cart():
    # Fetch authoritative price for Product #4 (Minimal Diamond Ring) and Combo cb3 (The Gift Set)
    prod4 = client.get("/api/products/4").json()
    cb3 = client.get("/api/offers/combos/cb3").json()
    expected_subtotal = round(float(prod4["price"]) + float(cb3["price"]), 2)
    expected_discount = round(expected_subtotal * 0.20, 2)
    expected_total = round(expected_subtotal - expected_discount + 50.0, 2)

    res = _create_rzp_order_for_test({
        "items": [
            {"id": 4, "qty": 1},
            {"id": "cb3", "price": 1.0, "qty": 1}
        ],
        "customer": "Zoya Khan",
        "email": "zoya@example.com",
        "phone": "+91 98888 12345",
        "address": "Jubilee Hills",
        "city": "Hyderabad",
        "state": "Telangana",
        "coupon_code": "COMBO20"
    }, verify=True)
    assert res.status_code == 200
    order = res.json()["order"]
    assert order["subtotal"] == expected_subtotal
    assert order["discount"] == expected_discount
    assert order["delivery_fee"] == 50.0
    assert order["total"] == expected_total
    assert len(order["items"]) == 2
    assert order["items"][0]["id"] == 4
    assert order["items"][1]["id"] == "cb3"
    assert order["items"][1]["isCombo"] is True


@pytest.mark.anyio
async def test_combo_verified_buyer_review_eligibility():
    db = get_database()
    admin_headers = get_auth_headers()

    cust_email = "combo.reviewer@example.com"
    cust_id = "cust_combo_rev_1"
    cust_name = "Ayesha Reviewer"
    token = create_access_token({
        "sub": cust_email,
        "email": cust_email,
        "name": cust_name,
        "role": "customer",
        "token_version": 1
    })
    cust_headers = {"Authorization": f"Bearer {token}"}

    await db.customers.delete_many({"email": cust_email})
    await db.customers.insert_one({
        "id": cust_id,
        "name": cust_name,
        "email": cust_email,
        "token_version": 1,
        "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat()
    })

    order_res = _create_rzp_order_for_test({
        "items": [{"id": "cb1", "qty": 1}],
        "customer": cust_name,
        "email": cust_email,
        "phone": "+91 99999 00000",
        "address": "Hyderabad, Telangana",
        "city": "Hyderabad",
        "state": "Telangana"
    }, headers=cust_headers, verify=True)
    assert order_res.status_code == 200
    order_id = order_res.json()["order"]["id"]

    # Mark delivered
    st_res = client.patch(f"/api/orders/{order_id}/status", json={"status": "Delivered"}, headers=admin_headers)
    assert st_res.status_code == 200

    elig = client.get("/api/reviews/eligibility?product_id=cb1", headers=cust_headers)
    assert elig.status_code == 200
    assert elig.json()["eligible"] is True

    rev = client.post("/api/reviews", json={
        "product_id": "cb1",
        "product": "The Bridal Set",
        "rating": 5,
        "text": "Stunning bridal combo set, arrived beautifully packed.",
        "order_id": order_id
    }, headers=cust_headers)
    assert rev.status_code in (200, 201)

    cb1_after = client.get("/api/offers/combos/cb1").json()
    assert cb1_after["reviews"] >= 1
    assert cb1_after["rating"] == 5.0


def test_combo_manual_sku_persistence_and_duplicate_validation():
    headers = get_auth_headers()

    # 1. Create combo with explicit manual SKU
    create1 = client.post("/api/offers/combos", json={
        "name": "SKU Test Royal Set",
        "price": 5499,
        "oldPrice": 6999,
        "sku": "DBD-CB-SKU1",
        "items": ["Flower Pendant Necklace", "Pearl Drop Earrings"],
    }, headers=headers)
    assert create1.status_code == 201, create1.text
    c1 = create1.json()
    assert c1["sku"] == "DBD-CB-SKU1"

    # 2. Editing other combo details without modifying SKU preserves SKU in MongoDB
    upd_other = client.put(f"/api/offers/combos/{c1['id']}", json={
        "name": "SKU Test Royal Set Updated",
        "price": 5199,
    }, headers=headers)
    assert upd_other.status_code == 200
    assert upd_other.json()["sku"] == "DBD-CB-SKU1"

    # Also preserves SKU if blank/whitespace is sent on update
    upd_blank_sku = client.put(f"/api/offers/combos/{c1['id']}", json={
        "sku": "   ",
        "description": "Updated combo notes",
    }, headers=headers)
    assert upd_blank_sku.status_code == 200
    assert upd_blank_sku.json()["sku"] == "DBD-CB-SKU1"

    # 3. Editing SKU manually updates it cleanly
    upd_sku = client.put(f"/api/offers/combos/{c1['id']}", json={
        "sku": "DBD-CB-SKU1-V2",
    }, headers=headers)
    assert upd_sku.status_code == 200
    assert upd_sku.json()["sku"] == "DBD-CB-SKU1-V2"
    fetched = client.get(f"/api/offers/combos/{c1['id']}").json()
    assert fetched["sku"] == "DBD-CB-SKU1-V2"

    # 4. Duplicate SKU rejected on create (case-insensitive) against another combo
    dup_create = client.post("/api/offers/combos", json={
        "name": "Duplicate SKU Combo",
        "price": 3999,
        "sku": "dbd-cb-sku1-v2",
        "items": ["Flower Pendant Necklace"],
    }, headers=headers)
    assert dup_create.status_code == 400
    assert "already in use" in dup_create.json()["detail"].lower()

    # 5. Duplicate SKU rejected against existing product SKU
    prods = client.get("/api/products").json()
    existing_prod_sku = next((p.get("sku") for p in prods if p.get("sku")), None)
    if existing_prod_sku:
        dup_prod = client.post("/api/offers/combos", json={
            "name": "Product SKU Collision Combo",
            "price": 3999,
            "sku": existing_prod_sku.lower(),
            "items": ["Flower Pendant Necklace"],
        }, headers=headers)
        assert dup_prod.status_code == 400
        assert "already in use" in dup_prod.json()["detail"].lower()

    # 6. Create second combo with distinct SKU, then fail trying to change its SKU to c1's SKU
    create2 = client.post("/api/offers/combos", json={
        "name": "Second Unique SKU Combo",
        "price": 4500,
        "sku": "DBD-CB-SKU2",
        "items": ["Minimal Diamond Ring"],
    }, headers=headers)
    assert create2.status_code == 201
    c2 = create2.json()

    dup_update = client.put(f"/api/offers/combos/{c2['id']}", json={
        "sku": "DBD-CB-SKU1-V2",
    }, headers=headers)
    assert dup_update.status_code == 400
    assert "already in use" in dup_update.json()["detail"].lower()


def test_combo_remove_product_syncs_itemids_images_and_checkout():
    headers = get_auth_headers()
    p1 = client.get("/api/products/1").json()
    p2 = client.get("/api/products/2").json()

    created = client.post("/api/offers/combos", json={
        "name": "Removable Combo Set",
        "price": 3000,
        "oldPrice": float(p1["price"]) + float(p2["price"]),
        "items": [p1["name"], p2["name"]],
        "images": [p1["img"], p2["img"]],
        "img": p1["img"],
    }, headers=headers)
    assert created.status_code == 201, created.text
    cb = created.json()
    assert cb["items"] == [p1["name"], p2["name"]]
    assert set(cb["itemIds"]) == {p1["id"], p2["id"]}

    # Mark p1 out of stock; while p1 is in combo, checkout is blocked
    assert client.patch(f"/api/products/{p1['id']}/stock", json={"inStock": False}, headers=headers).status_code == 200
    blocked_order = _create_rzp_order_for_test({
        "customer": "Combo Removal Tester",
        "email": "combo-rem@example.com",
        "phone": "+91 9876543210",
        "address": "10 Pearl Lane",
        "city": "Hyderabad",
        "state": "Telangana",
        "postal_code": "500034",
        "items": [{"id": cb["id"], "qty": 1}],
    })
    assert blocked_order.status_code == 400
    assert "out of stock" in blocked_order.json()["detail"].lower()

    # 1. Remove p1 via DELETE /api/offers/combos/{id}/items -> itemIds, images, img & oldPrice sync cleanly
    rem_res = client.delete(f"/api/offers/combos/{cb['id']}/items?item_index=0", headers=headers)
    assert rem_res.status_code == 200, rem_res.text
    updated = rem_res.json()
    assert updated["items"] == [p2["name"]]
    assert updated["itemIds"] == [p2["id"]]
    assert updated["images"] == [p2["img"]]
    assert updated["img"] == p2["img"]
    assert updated["oldPrice"] == float(p2["price"])

    # Now checkout succeeds because out-of-stock p1 is no longer in the combo
    ok_order = _create_rzp_order_for_test({
        "customer": "Combo Removal Tester",
        "email": "combo-rem@example.com",
        "phone": "+91 9876543210",
        "address": "10 Pearl Lane",
        "city": "Hyderabad",
        "state": "Telangana",
        "postal_code": "500034",
        "items": [{"id": cb["id"], "qty": 1}],
    }, verify=True)
    assert ok_order.status_code == 200, ok_order.text

    # 2. Removing an item via PUT /api/offers/combos/{id} without itemIds also re-syncs itemIds & img cleanly
    put_res = client.put(f"/api/offers/combos/{cb['id']}", json={
        "items": ["Gift Box"],
        "images": ["featured_collection.jpg"],
    }, headers=headers)
    assert put_res.status_code == 200
    put_body = put_res.json()
    assert put_body["items"] == ["Gift Box"]
    assert put_body["itemIds"] == []
    assert put_body["img"] == "featured_collection.jpg"
