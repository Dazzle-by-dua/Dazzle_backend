import re
import datetime
from typing import List, Optional, Any, Union
from fastapi import APIRouter, HTTPException, Query, Depends, status
from app.database import get_database, clean_doc, clean_docs
from app.models.schemas import (
    ReviewOut,
    PublicReviewOut,
    ReviewCreate,
    ReviewUpdate,
    ReviewStatusUpdate,
    ReviewEligibilityResponse
)
from app.security import (
    get_current_admin,
    get_current_admin_optional,
    get_current_customer_optional
)

router = APIRouter(prefix="/api/reviews", tags=["Reviews"])


async def compute_and_update_product_rating(db, prod: dict) -> dict:
    """Recalculate and persist a single product's rating and review count from approved reviews."""
    pid = prod.get("id")
    pname = (prod.get("name") or "").strip()

    or_clauses = []
    if pid is not None:
        or_clauses.append({"product_id": pid})
        or_clauses.append({"product_id": str(pid)})
        try:
            or_clauses.append({"product_id": int(pid)})
        except (TypeError, ValueError):
            pass

    if pname:
        or_clauses.append({
            "$and": [
                {"$or": [{"product_id": None}, {"product_id": {"$exists": False}}, {"product_id": ""}]},
                {"product": {"$regex": f"^\\s*{re.escape(pname)}\\s*$", "$options": "i"}},
            ]
        })

    if not or_clauses:
        return {"id": pid, "rating": 0.0, "reviews": 0}

    approved_reviews = await db.reviews.find({
        "approved": True,
        "$or": or_clauses,
    }).to_list(length=5000)

    valid_ratings = []
    for rev in approved_reviews:
        try:
            val = float(rev.get("rating"))
            if 1.0 <= val <= 5.0:
                valid_ratings.append(val)
        except (TypeError, ValueError):
            continue

    review_count = len(valid_ratings)
    avg_rating = round(sum(valid_ratings) / review_count, 1) if review_count > 0 else 0.0

    target_collection = db.combos if prod.get("_is_combo") else db.products
    await target_collection.update_one(
        {"id": pid},
        {"$set": {"rating": avg_rating, "reviews": review_count}},
    )
    return {"id": pid, "rating": avg_rating, "reviews": review_count}


async def recalculate_product_rating(
    db,
    product_id: Any = None,
    product_name: Optional[str] = None,
) -> None:
    """Find matching product(s) or combo(s) by ID or name and recalculate their rating and review count."""
    targets = []
    pid_str = str(product_id).strip() if product_id is not None else ""
    if pid_str:
        id_candidates: List[Any] = [pid_str]
        if pid_str.isdigit():
            id_candidates.append(int(pid_str))
        targets = await db.products.find({"id": {"$in": id_candidates}}).to_list(length=50)
        if not targets:
            combo_targets = await db.combos.find({"id": {"$in": id_candidates}}).to_list(length=50)
            for ct in combo_targets:
                ct["_is_combo"] = True
            targets = combo_targets
    elif product_name and product_name.strip() and product_name.strip().lower() != "general":
        clean_name = product_name.strip()
        targets = await db.products.find({
            "name": {"$regex": f"^\\s*{re.escape(clean_name)}\\s*$", "$options": "i"}
        }).to_list(length=50)
        if not targets:
            combo_targets = await db.combos.find({
                "name": {"$regex": f"^\\s*{re.escape(clean_name)}\\s*$", "$options": "i"}
            }).to_list(length=50)
            for ct in combo_targets:
                ct["_is_combo"] = True
            targets = combo_targets

    seen_ids = set()
    for prod in targets:
        pid = prod.get("id")
        if pid in seen_ids:
            continue
        seen_ids.add(pid)
        await compute_and_update_product_rating(db, prod)


async def recalculate_all_product_ratings(db) -> List[dict]:
    """Recalculate rating and review count for every product in db.products."""
    products = await db.products.find({}).to_list(length=5000)
    results = []
    for prod in products:
        results.append(await compute_and_update_product_rating(db, prod))
    return results


async def check_customer_review_eligibility(
    db,
    customer: dict,
    product_identifier: Any,
    order_id: Optional[str] = None
):
    """
    Authoritative backend eligibility verification.
    1. Validates that the product exists.
    2. Enforces one review per customer per product (checks pending & approved reviews).
    3. Searches customer's order records:
       - Disqualifies cancelled orders.
       - Qualifies delivered/completed orders, paid orders, or completed Cash on Delivery orders.
       - Verifies the product is in the order items.
    Returns: (eligible: bool, reason: str, message: str, product: Optional[dict], existing_review: Optional[dict])
    """
    import urllib.parse

    # 1. Locate Product
    prod = None
    target_str = str(product_identifier).strip() if product_identifier is not None else ""
    if target_str:
        target_str = urllib.parse.unquote(target_str).strip()

    if isinstance(product_identifier, int) or (isinstance(product_identifier, str) and product_identifier.isdigit()):
        prod = await db.products.find_one({"id": int(product_identifier)})
    if not prod and target_str:
        prod = await db.products.find_one({"name": {"$regex": f"^{re.escape(target_str)}$", "$options": "i"}})
    if not prod and target_str:
        prod = await db.products.find_one({"id": target_str})
    if not prod and target_str:
        try:
            from bson import ObjectId
            if ObjectId.is_valid(target_str):
                prod = await db.products.find_one({"_id": ObjectId(target_str)})
        except Exception:
            pass
    if not prod and target_str:
        prod = await db.products.find_one({"sku": {"$regex": f"^{re.escape(target_str)}$", "$options": "i"}})
    if not prod and target_str:
        prod = await db.products.find_one({"name": {"$regex": re.escape(target_str), "$options": "i"}})

    if not prod and target_str:
        combo = await db.combos.find_one({"id": target_str})
        if not combo:
            combo = await db.combos.find_one({"name": {"$regex": f"^{re.escape(target_str)}$", "$options": "i"}})
        if not combo:
            combo = await db.combos.find_one({"sku": {"$regex": f"^{re.escape(target_str)}$", "$options": "i"}})
        if not combo:
            combo = await db.combos.find_one({"name": {"$regex": re.escape(target_str), "$options": "i"}})
        if combo:
            prod = combo

    if not prod:
        return False, "product_not_found", "Product not found.", None, None

    prod_id = prod.get("id")
    prod_name = (prod.get("name") or "").strip()

    # 2. Check for duplicate / existing review by this customer for this product
    cust_id = str(customer.get("id") or "").strip()
    cust_email = (customer.get("email") or "").strip().lower()
    cust_name = (customer.get("name") or "").strip()
    cust_phone = (customer.get("phone") or "").strip()

    cust_match = []
    if cust_email:
        cust_match.append({"customer_email": {"$regex": f"^\\s*{re.escape(cust_email)}\\s*$", "$options": "i"}})
    if cust_id:
        cust_match.append({"customer_id": cust_id})

    prod_match = []
    if prod_id is not None:
        prod_match.append({"product_id": prod_id})
        prod_match.append({"product_id": str(prod_id)})
        try:
            prod_match.append({"product_id": int(prod_id)})
        except (ValueError, TypeError):
            pass
    if prod_name:
        prod_match.append({"product": {"$regex": f"^{re.escape(prod_name)}$", "$options": "i"}})
    if target_str:
        prod_match.append({"product": {"$regex": f"^{re.escape(target_str)}$", "$options": "i"}})

    if cust_match and prod_match:
        dup_query = {
            "$and": [
                {"$or": cust_match},
                {"$or": prod_match}
            ]
        }
        existing_rev = await db.reviews.find_one(dup_query)
        if existing_rev:
            safe_existing = PublicReviewOut(**clean_doc(existing_rev)).model_dump()
            return (
                False,
                "already_reviewed",
                "You have already submitted a review for this product. You can edit your existing review.",
                prod,
                safe_existing
            )

    # 3. Check Orders
    def is_order_owned_by_customer(o: dict) -> bool:
        if not o:
            return False
        # Database customer ID match (strongest association)
        order_cust_id = str(o.get("customer_id") or o.get("customerId") or o.get("user_id") or "").strip()
        if cust_id and order_cust_id and order_cust_id == cust_id:
            return True

        # Customer email match
        order_cust_email = str(o.get("customer_email") or o.get("customerEmail") or "").strip().lower()
        if cust_email and order_cust_email and order_cust_email == cust_email:
            return True

        # Order email match (for orders placed with customer's email)
        order_email = str(o.get("email") or "").strip().lower()
        if cust_email and order_email and order_email == cust_email:
            # If order was claimed by another customer_id, deny
            if order_cust_id and cust_id and order_cust_id != cust_id:
                return False
            # Do not allow unauthenticated guest orders of someone else
            if o.get("is_guest") is True:
                return False
            return True

        return False

    def order_contains_product(o: dict) -> bool:
        items = o.get("items") or o.get("order_items") or o.get("products") or []
        prod_id_str = str(prod_id).strip() if prod_id is not None else ""
        prod_name_clean = prod_name.strip().lower() if prod_name else ""
        target_clean = target_str.strip().lower() if target_str else ""

        for item in items:
            item_id = item.get("id") or item.get("productId") or item.get("product_id") or item.get("prod_id")
            item_id_str = str(item_id).strip() if item_id is not None else ""
            item_name = str(item.get("name") or item.get("product_name") or item.get("title") or item.get("product") or "").strip().lower()

            # Exact product ID match
            if prod_id_str and item_id_str and prod_id_str == item_id_str:
                return True
            if target_clean and item_id_str and target_clean == item_id_str:
                return True

            # Product name match
            if prod_name_clean and item_name:
                if prod_name_clean == item_name or prod_name_clean in item_name or item_name in prod_name_clean:
                    return True
            if target_clean and item_name:
                if target_clean == item_name or target_clean in item_name or item_name in target_clean:
                    return True

        return False

    def is_order_eligible_for_review(o: dict) -> bool:
        order_status = str(o.get("status") or o.get("order_status") or o.get("orderStatus") or "").strip().lower()
        payment_status = str(o.get("paymentStatus") or o.get("payment_status") or "").strip().lower()
        payment_method = str(o.get("paymentMethod") or o.get("payment_method") or "").strip().lower()

        # Cancelled orders never qualify
        if order_status in ["cancelled", "canceled"]:
            return False

        # Order status MUST be Delivered
        is_delivered = (order_status == "delivered" or "delivered" in order_status)
        if not is_delivered:
            return False

        # Determine COD vs Razorpay / Online
        is_cod = ("cash on delivery" in payment_method or payment_method == "cod" or "cash_on_delivery" in payment_method)

        if is_cod:
            # COD Delivered: Allow review even if payment status is Pending
            return True
        else:
            # Razorpay / Online: Payment must be successfully verified ('paid')
            return payment_status == "paid"

    orders_to_check = []
    # Direct order lookup if order_id provided
    if order_id:
        clean_order_id = str(order_id).strip()
        single_order = await db.orders.find_one({"id": {"$regex": f"^\\s*{re.escape(clean_order_id)}\\s*$", "$options": "i"}})
        if single_order and is_order_owned_by_customer(single_order):
            orders_to_check.append(single_order)

    order_clauses = []
    if cust_id:
        order_clauses.append({"customer_id": cust_id})
        order_clauses.append({"customerId": cust_id})
        order_clauses.append({"user_id": cust_id})
    if cust_email:
        escaped_email = re.escape(cust_email)
        order_clauses.append({"customer_email": {"$regex": f"^\\s*{escaped_email}\\s*$", "$options": "i"}})
        order_clauses.append({"customerEmail": {"$regex": f"^\\s*{escaped_email}\\s*$", "$options": "i"}})
        order_clauses.append({
            "email": {"$regex": f"^\\s*{escaped_email}\\s*$", "$options": "i"},
            "is_guest": {"$ne": True}
        })
    if cust_name:
        order_clauses.append({"customer": {"$regex": f"^\\s*{re.escape(cust_name)}\\s*$", "$options": "i"}})

    if order_clauses:
        found_orders = await db.orders.find({"$or": order_clauses}).sort("created_at", -1).to_list(length=500)
        for fo in found_orders:
            if not any(o.get("id") == fo.get("id") for o in orders_to_check):
                if is_order_owned_by_customer(fo):
                    orders_to_check.append(fo)

    for order in orders_to_check:
        if is_order_eligible_for_review(order):
            if order_contains_product(order):
                return True, "eligible", "Customer is eligible to write a review.", prod, None

    return False, "not_purchased", "Only customers who have purchased this product can write a review.", prod, None


@router.get("/eligibility", response_model=ReviewEligibilityResponse)
async def check_review_eligibility_endpoint(
    product_id: Optional[str] = Query(None),
    product: Optional[str] = Query(None),
    order_id: Optional[str] = Query(None),
    customer: Optional[dict] = Depends(get_current_customer_optional)
):
    """
    Check if the current authenticated customer is eligible to review the specified product.
    Returns structured eligibility status, reason code, and UI guidance.
    """
    db = get_database()
    target = product_id if product_id is not None else product
    if not target:
        raise HTTPException(status_code=400, detail="product_id or product query parameter is required.")

    if not customer:
        return ReviewEligibilityResponse(
            eligible=False,
            can_review=False,
            can_edit=False,
            reason="login_required",
            message="Only customers who have purchased this product can write a review. Please sign in to your account.",
            customer_name=None,
            customer_email=None,
            product_id=target,
            product_name=None,
            existing_review=None
        )

    eligible, reason, message, prod, existing_rev = await check_customer_review_eligibility(
        db=db,
        customer=customer,
        product_identifier=target,
        order_id=order_id
    )

    can_edit = bool(existing_rev)

    return ReviewEligibilityResponse(
        eligible=eligible,
        can_review=eligible,
        can_edit=can_edit,
        reason=reason,
        message=message,
        customer_name=customer.get("name"),
        customer_email=customer.get("email"),
        product_id=prod.get("id") if prod else target,
        product_name=prod.get("name") if prod else None,
        existing_review=existing_rev
    )


@router.get("")
async def get_reviews(
    approved_only: Optional[bool] = Query(None),
    product: Optional[str] = Query(None),
    product_id: Optional[str] = Query(None),
    admin: Optional[dict] = Depends(get_current_admin_optional)
):
    """
    Retrieve reviews.
    Public storefront callers only receive approved reviews without customer PII (customer_email, customer_id, order_id).
    Authenticated admins can view all reviews and moderation metadata.
    """
    db = get_database()
    query = {}

    if not admin or approved_only is True:
        query["approved"] = True
    elif approved_only is False:
        pass

    if product_id:
        try:
            pid_int = int(product_id)
            query["$or"] = [{"product_id": pid_int}, {"product_id": str(product_id)}]
        except ValueError:
            query["product_id"] = product_id
    elif product and product.lower() != "all":
        query["product"] = {"$regex": f"^{re.escape(product)}$", "$options": "i"}

    items = clean_docs(await db.reviews.find(query).sort("id", -1).to_list(length=1000))
    if admin:
        return [ReviewOut(**r).model_dump() for r in items]
    return [PublicReviewOut(**r).model_dump() for r in items]


@router.post("", response_model=ReviewOut, status_code=201)
async def add_review(
    payload: ReviewCreate,
    admin: Optional[dict] = Depends(get_current_admin_optional),
    customer: Optional[dict] = Depends(get_current_customer_optional)
):
    """
    Submit a review.
    - Admins can add reviews directly (approved status can be defined by admin).
    - Customers must be authenticated and have an eligible completed/paid order for the product.
    - Customer submissions always default to approved=False pending admin moderation.
    """
    db = get_database()
    now = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now.isoformat()
    formatted_date = payload.date or now.strftime("%d %b %Y")

    if not admin and not customer:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Please sign in to your customer account to submit a review."
        )

    # 1. Admin direct creation
    if admin:
        if payload.id:
            rid = payload.id
        else:
            last = await db.reviews.find({}).sort("id", -1).limit(1).to_list(1)
            rid = (last[0]["id"] + 1) if last else 1

        doc = {
            "id": rid,
            "name": payload.name or admin.get("name", "Admin"),
            "rating": max(1, min(5, int(payload.rating))) if payload.rating else 5,
            "text": payload.text.strip(),
            "date": formatted_date,
            "verified": bool(payload.verified) if payload.verified is not None else True,
            "approved": bool(payload.approved) if payload.approved is not None else True,
            "product": payload.product or "General",
            "product_id": payload.product_id,
            "customer_id": None,
            "customer_email": None,
            "order_id": payload.order_id,
            "created_at": now_iso
        }
        await db.reviews.insert_one(doc)
        await recalculate_product_rating(db, product_id=doc.get("product_id"), product_name=doc.get("product"))
        return clean_doc(doc)

    # 2. Customer submission with authoritative verification
    target_identifier = payload.product_id if payload.product_id is not None else payload.product
    if not target_identifier:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Product ID or product name is required to submit a review."
        )

    if not payload.text or not payload.text.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Review text cannot be empty."
        )

    eligible, reason, message, prod, existing_rev = await check_customer_review_eligibility(
        db=db,
        customer=customer,
        product_identifier=target_identifier,
        order_id=payload.order_id
    )

    if not eligible:
        if reason == "already_reviewed":
            # If customer provided review ID matching their existing review, treat as update
            if payload.id and existing_rev and payload.id == existing_rev.get("id"):
                return await update_review(
                    review_id=payload.id,
                    payload=ReviewUpdate(
                        id=payload.id,
                        rating=payload.rating,
                        text=payload.text,
                        name=payload.name
                    ),
                    admin=None,
                    customer=customer
                )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You have already submitted a review for this product. You can edit your existing review."
            )
        elif reason == "not_purchased":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only customers who have purchased this product can write a review."
            )
        elif reason == "product_not_found":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product not found."
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=message
            )

    # Assign next review ID
    last = await db.reviews.find({}).sort("id", -1).limit(1).to_list(1)
    rid = (last[0]["id"] + 1) if last else 1

    rating = max(1, min(5, int(payload.rating))) if payload.rating else 5
    cust_display_name = (customer.get("name") or payload.name or "Verified Customer").strip()

    doc = {
        "id": rid,
        "name": cust_display_name,
        "rating": rating,
        "text": payload.text.strip(),
        "date": formatted_date,
        "verified": True,
        "approved": True,
        "product": prod["name"],
        "product_id": prod["id"],
        "customer_id": str(customer.get("id")),
        "customer_email": customer.get("email"),
        "order_id": payload.order_id,
        "created_at": now_iso
    }
    await db.reviews.insert_one(doc)
    await recalculate_product_rating(db, product_id=prod["id"], product_name=prod["name"])
    return clean_doc(doc)


@router.put("/{review_id}", response_model=ReviewOut)
async def update_review(
    review_id: int,
    payload: ReviewUpdate,
    admin: Optional[dict] = Depends(get_current_admin_optional),
    customer: Optional[dict] = Depends(get_current_customer_optional)
):
    """
    Update a review.
    - Admins can update any review directly.
    - Logged-in customers can edit and update their own submitted reviews for delivered products.
    """
    if not admin and not customer:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required to edit a review."
        )

    db = get_database()
    existing = await db.reviews.find_one({"id": review_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Review not found.")

    now = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now.isoformat()
    formatted_date = payload.date or now.strftime("%d %b %Y")

    if customer and not admin:
        cust_email = (customer.get("email") or "").strip().lower()
        cust_id = str(customer.get("id") or "").strip()

        rev_email = str(existing.get("customer_email") or "").strip().lower()
        rev_id = str(existing.get("customer_id") or "").strip()

        is_owner = False
        if rev_email and cust_email and rev_email == cust_email:
            is_owner = True
        elif rev_id and cust_id and rev_id == cust_id:
            is_owner = True

        if not is_owner:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You can only edit your own reviews."
            )

        update_data = {
            "date": formatted_date,
            "updated_at": now_iso,
            "approved": bool(existing.get("approved", True))
        }
        if payload.rating is not None:
            update_data["rating"] = max(1, min(5, int(payload.rating)))
        if payload.text is not None:
            if not payload.text.strip():
                raise HTTPException(status_code=400, detail="Review text cannot be empty.")
            update_data["text"] = payload.text.strip()
        if payload.name:
            update_data["name"] = payload.name.strip()

        await db.reviews.update_one({"id": review_id}, {"$set": update_data})
        updated = await db.reviews.find_one({"id": review_id})
        await recalculate_product_rating(db, product_id=existing.get("product_id"), product_name=existing.get("product"))
        if (updated.get("product_id"), updated.get("product")) != (existing.get("product_id"), existing.get("product")):
            await recalculate_product_rating(db, product_id=updated.get("product_id"), product_name=updated.get("product"))
        return clean_doc(updated)

    # Admin update (prevent mass assignment of immutable/ownership fields)
    disallowed_fields = {"id", "customer_id", "customer_email"}
    update_data = {
        k: v for k, v in payload.model_dump(exclude_unset=True).items()
        if v is not None and k not in disallowed_fields
    }
    if "rating" in update_data:
        update_data["rating"] = max(1, min(5, int(update_data["rating"])))
    update_data["updated_at"] = now_iso
    if update_data:
        await db.reviews.update_one({"id": review_id}, {"$set": update_data})

    updated = await db.reviews.find_one({"id": review_id})
    await recalculate_product_rating(db, product_id=existing.get("product_id"), product_name=existing.get("product"))
    if (updated.get("product_id"), updated.get("product")) != (existing.get("product_id"), existing.get("product")):
        await recalculate_product_rating(db, product_id=updated.get("product_id"), product_name=updated.get("product"))
    return clean_doc(updated)


@router.put("", response_model=ReviewOut)
async def update_review_by_product(
    payload: ReviewUpdate,
    admin: Optional[dict] = Depends(get_current_admin_optional),
    customer: Optional[dict] = Depends(get_current_customer_optional)
):
    """
    Allow customers or admins to update a review directly by specifying the review ID
    or product ID in the request body.
    """
    if not admin and not customer:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required to edit a review."
        )

    db = get_database()
    review = None
    if payload.id:
        review = await db.reviews.find_one({"id": payload.id})

    if not review and customer:
        cust_email = (customer.get("email") or "").strip().lower()
        target_prod = payload.product_id if payload.product_id is not None else payload.product
        if target_prod:
            prod_query = [{"product_id": target_prod}, {"product_id": str(target_prod)}]
            try:
                prod_query.append({"product_id": int(target_prod)})
            except (ValueError, TypeError):
                pass
            if payload.product:
                prod_query.append({"product": {"$regex": f"^{re.escape(str(payload.product).strip())}$", "$options": "i"}})

            review = await db.reviews.find_one({
                "$and": [
                    {"customer_email": {"$regex": f"^\\s*{re.escape(cust_email)}\\s*$", "$options": "i"}},
                    {"$or": prod_query}
                ]
            })

    if not review:
        raise HTTPException(status_code=404, detail="Review to update was not found.")

    return await update_review(review_id=review["id"], payload=payload, admin=admin, customer=customer)


@router.patch("/{review_id}/status", response_model=ReviewOut)
async def toggle_review_status(review_id: int, payload: ReviewStatusUpdate, admin: dict = Depends(get_current_admin)):
    db = get_database()
    existing = await db.reviews.find_one({"id": review_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Review not found.")

    await db.reviews.update_one({"id": review_id}, {"$set": {"approved": payload.approved}})
    updated = await db.reviews.find_one({"id": review_id})
    await recalculate_product_rating(db, product_id=updated.get("product_id"), product_name=updated.get("product"))
    return clean_doc(updated)


@router.delete("/{review_id}")
async def delete_review(review_id: int, admin: dict = Depends(get_current_admin)):
    db = get_database()
    existing = await db.reviews.find_one({"id": review_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Review not found.")

    await db.reviews.delete_one({"id": review_id})
    await recalculate_product_rating(db, product_id=existing.get("product_id"), product_name=existing.get("product"))
    return {"success": True, "message": f"Review {review_id} deleted."}

