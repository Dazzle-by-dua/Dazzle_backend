import re
import secrets
import asyncio
import logging
import datetime
from typing import List, Optional
from fastapi import APIRouter, HTTPException, Query, Depends, status, Request
from app.database import get_database, clean_doc, clean_docs
from app.rate_limiter import RateLimiter

logger = logging.getLogger("dazzle.orders")

from app.models.schemas import (
    OrderOut,
    OrderCreate,
    OrderStatusUpdate,
    RazorpayOrderCreateRequest,
    RazorpayPaymentVerifyRequest,
    RazorpayPaymentFailedRequest,
    DeliveryChargeRequest,
    DeliveryChargeResponse
)
from app.delivery_rules import calculate_delivery_charge
from app.security import (
    get_current_admin,
    get_current_admin_optional,
    get_current_customer,
    get_current_customer_optional
)
import app.razorpay_service as razorpay_service
from app.razorpay_service import (
    create_razorpay_order,
    verify_razorpay_signature,
    fetch_payment_details,
    fetch_order_payments,
    get_razorpay_status,
    is_razorpay_configured
)
_orig_fetch_payment_details = fetch_payment_details
_orig_fetch_order_payments = fetch_order_payments
_orig_is_razorpay_configured = is_razorpay_configured
_orig_verify_razorpay_signature = verify_razorpay_signature
_orig_create_razorpay_order = create_razorpay_order
from app.config import RAZORPAY_KEY_ID

router = APIRouter(prefix="/api/orders", tags=["Orders"])

order_rate_limiter = RateLimiter(max_requests=15, window_seconds=600, key_prefix="order_create")

async def _resolve_combo_component_products(db, combo: dict) -> list:
    """
    Resolve component product documents from db.products for a combo using
    explicit itemIds first, then exact case-insensitive item name matches.
    """
    resolved = []
    seen_ids = set()

    for cid in (combo.get("itemIds") or []):
        if cid is None:
            continue
        prod = None
        cid_str = str(cid).strip()
        if cid_str.isdigit():
            prod = await db.products.find_one({"id": int(cid_str)})
        if not prod and cid_str:
            prod = await db.products.find_one({"id": cid_str})
        if prod and str(prod.get("id")) not in seen_ids:
            seen_ids.add(str(prod.get("id")))
            resolved.append(prod)

    if not resolved:
        for item_name in (combo.get("items") or []):
            clean_name = str(item_name or "").strip()
            if not clean_name:
                continue
            prod = await db.products.find_one({"name": {"$regex": f"^\\s*{re.escape(clean_name)}\\s*$", "$options": "i"}})
            if prod and str(prod.get("id")) not in seen_ids:
                seen_ids.add(str(prod.get("id")))
                resolved.append(prod)

    return resolved


async def calculate_trusted_order_total(
    db,
    items: list,
    coupon_code: Optional[str] = None,
    city: Optional[str] = None,
    state: Optional[str] = None,
    address: Optional[str] = None
):
    """
    Calculate subtotal, discount, location-based shipping, and total from trusted MongoDB product and combo prices.
    Strictly validates product/combo existence, availability, and positive quantities.
    Returns (trusted_total, subtotal, discount, verified_items, shipping_fee, delivery_info, coupon_meta).
    """
    if not items or len(items) > 50:
        raise HTTPException(status_code=400, detail="Order must contain between 1 and 50 line items.")

    subtotal = 0.0
    verified_items = []
    qty_by_product = {}
    qty_by_combo = {}

    for it in items:
        item_dict = it.model_dump() if hasattr(it, "model_dump") else dict(it)
        pid = item_dict.get("id")
        if pid is None:
            raise HTTPException(status_code=400, detail="Product ID is required for each item.")

        raw_qty = item_dict.get("qty", 1)
        try:
            qty = int(raw_qty)
            if qty < 1 or qty > 100:
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail=f"Quantity for product ID '{pid}' must be a positive integer between 1 and 100.")

        # Lookup true price & availability strictly from database products or combos collection
        product = None
        pid_str = str(pid).strip()
        if isinstance(pid, int) or pid_str.isdigit():
            product = await db.products.find_one({"id": int(pid_str)})
        if not product and pid_str:
            product = await db.products.find_one({"id": pid_str})

        combo = None
        if not product and pid_str:
            combo = await db.combos.find_one({"id": pid_str})

        if not product and not combo:
            raise HTTPException(
                status_code=400,
                detail=f"Product with ID '{pid}' does not exist or is not available."
            )

        raw_variant = item_dict.get("variant")
        clean_variant = None
        if raw_variant is not None:
            clean_variant = str(raw_variant).strip()
            if len(clean_variant) > 100 or "<" in clean_variant or ">" in clean_variant:
                raise HTTPException(status_code=400, detail="Invalid product variant format.")

        if product:
            if not product.get("inStock", True):
                raise HTTPException(
                    status_code=400,
                    detail=f"Product '{product.get('name', pid)}' is currently out of stock."
                )

            prod_key = str(product.get("id"))
            qty_by_product[prod_key] = qty_by_product.get(prod_key, 0) + qty
            avail_stock = product.get("stock") if isinstance(product.get("stock"), (int, float)) else (
                product.get("stock_quantity") if isinstance(product.get("stock_quantity"), (int, float)) else None
            )
            if avail_stock is not None and qty_by_product[prod_key] > int(avail_stock):
                raise HTTPException(
                    status_code=400,
                    detail=f"Insufficient stock for product '{product.get('name', pid)}'."
                )

            if clean_variant:
                for cv in (product.get("colorVariants") or []):
                    if isinstance(cv, dict) and str(cv.get("color", "")).strip().lower() == clean_variant.lower():
                        if cv.get("inStock") is False:
                            raise HTTPException(
                                status_code=400,
                                detail=f"Variant '{clean_variant}' for '{product.get('name', pid)}' is currently out of stock."
                            )

            trusted_price = float(product.get("price", 0.0))
            if trusted_price <= 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid pricing configured for product '{product.get('name', pid)}'."
                )
            item_name = product.get("name", "Jewellery Item")
            item_img = product.get("img", "")

            line_total = trusted_price * qty
            subtotal += line_total
            verified_items.append({
                "id": pid,
                "name": item_name,
                "category": product.get("category"),
                "price": trusted_price,
                "qty": qty,
                "variant": clean_variant,
                "img": item_img
            })
        else:
            # Validated Jewellery Combo from db.combos
            if not combo.get("inStock", True):
                raise HTTPException(
                    status_code=400,
                    detail=f"Combo '{combo.get('name', pid)}' is currently out of stock."
                )

            combo_key = str(combo.get("id"))
            qty_by_combo[combo_key] = qty_by_combo.get(combo_key, 0) + qty
            combo_stock = combo.get("stock") if isinstance(combo.get("stock"), (int, float)) else None
            if combo_stock is not None and qty_by_combo[combo_key] > int(combo_stock):
                raise HTTPException(
                    status_code=400,
                    detail=f"Insufficient stock for combo '{combo.get('name', pid)}'."
                )

            comp_products = await _resolve_combo_component_products(db, combo)
            for comp in comp_products:
                if not comp.get("inStock", True):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Combo '{combo.get('name', pid)}' is currently unavailable because '{comp.get('name', comp.get('id'))}' is out of stock."
                    )
                comp_key = str(comp.get("id"))
                qty_by_product[comp_key] = qty_by_product.get(comp_key, 0) + qty
                comp_stock = comp.get("stock") if isinstance(comp.get("stock"), (int, float)) else (
                    comp.get("stock_quantity") if isinstance(comp.get("stock_quantity"), (int, float)) else None
                )
                if comp_stock is not None and qty_by_product[comp_key] > int(comp_stock):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Insufficient stock for '{comp.get('name', comp_key)}' included in combo '{combo.get('name', pid)}'."
                    )

            trusted_price = float(combo.get("price", 0.0))
            if trusted_price <= 0:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid pricing configured for combo '{combo.get('name', pid)}'."
                )

            item_name = combo.get("name", "Jewellery Combo")
            combo_images = combo.get("images") or []
            item_img = combo.get("img") or (combo_images[0] if combo_images else "product_flower_necklace.jpg")
            old_price_val = combo.get("oldPrice")

            line_total = trusted_price * qty
            subtotal += line_total
            verified_items.append({
                "id": str(combo.get("id")),
                "name": item_name,
                "category": combo.get("category") or "combos",
                "price": trusted_price,
                "oldPrice": float(old_price_val) if old_price_val is not None else None,
                "discount": combo.get("discount"),
                "qty": qty,
                "variant": clean_variant,
                "img": item_img,
                "isCombo": True,
                "comboItems": list(combo.get("items") or [])
            })

    # Location-based fixed delivery fee:
    # Hyderabad: ₹50, Telangana: ₹70, All other Indian States/UTs: ₹90
    delivery_info = calculate_delivery_charge(city=city, state=state, address=address)
    original_shipping_fee = float(delivery_info["delivery_fee"])

    # Authoritative Coupon & Discount calculation
    discount = 0.0
    delivery_discount = 0.0
    applied_coupon_code = None

    if coupon_code and str(coupon_code).strip():
        code_clean = str(coupon_code).strip().upper()
        coupon = await db.coupons.find_one({"code": code_clean, "active": True})
        if not coupon:
            coupon = await db.offers.find_one({"code": code_clean})
        if not coupon:
            from app.seed_data import DEFAULT_OFFERS
            for def_c in DEFAULT_OFFERS.get("coupons", []):
                if def_c.get("code") == code_clean and def_c.get("active", True):
                    coupon = def_c
                    break
        # Canonical fallback for built-in FREEDEL coupon
        if not coupon and code_clean == "FREEDEL":
            coupon = {
                "id": "c_freedel",
                "code": "FREEDEL",
                "title": "Free Delivery",
                "discount": 0.0,
                "type": "free_delivery",
                "minOrder": 0.0,
                "active": True
            }

        if not coupon or not coupon.get("active", True):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid or expired coupon code '{code_clean}'."
            )

        from app.routers.offers import is_coupon_expired, is_coupon_not_yet_active
        if is_coupon_expired(coupon.get("expiry")):
            raise HTTPException(
                status_code=400,
                detail=f"Coupon code '{code_clean}' expired on {coupon.get('expiry')}."
            )

        if is_coupon_not_yet_active(coupon.get("validFrom")):
            raise HTTPException(
                status_code=400,
                detail=f"Coupon code '{code_clean}' is not active yet. Valid from {coupon.get('validFrom')}."
            )

        usage_limit = coupon.get("usageLimit")
        used_count = coupon.get("usedCount", 0) or 0
        if usage_limit is not None and int(used_count) >= int(usage_limit):
            raise HTTPException(
                status_code=400,
                detail=f"Coupon code '{code_clean}' usage limit has been reached."
            )

        min_order = float(coupon.get("minOrder", 0) or 0)
        if subtotal < min_order:
            shortfall = min_order - subtotal
            raise HTTPException(
                status_code=400,
                detail=f"Order subtotal must be at least ₹{min_order:,.0f} to apply coupon '{code_clean}'. (Add ₹{shortfall:,.0f} more)"
            )

        # Category and Product restrictions
        req_cats = [c.strip().lower() for c in (coupon.get("applicableCategories") or []) if str(c).strip()]
        if req_cats:
            item_cats = [str(it.get("category", "")).strip().lower() for it in verified_items if it.get("category")]
            if not any(c in req_cats for c in item_cats):
                raise HTTPException(
                    status_code=400,
                    detail=f"Coupon code '{code_clean}' is only valid on categories: {', '.join(coupon['applicableCategories'])}."
                )

        req_prods = [str(p).strip().lower() for p in (coupon.get("applicableProducts") or []) if str(p).strip()]
        if req_prods:
            item_ids = [str(it.get("id", "")).strip().lower() for it in verified_items]
            item_names = [str(it.get("name", "")).strip().lower() for it in verified_items]
            if not any(p in item_ids or p in item_names for p in req_prods):
                raise HTTPException(
                    status_code=400,
                    detail=f"Coupon code '{code_clean}' is only valid on selected products."
                )

        applied_coupon_code = coupon.get("code", code_clean).upper()
        ctype = coupon.get("type", "percent")
        max_discount = float(coupon["maxDiscount"]) if coupon.get("maxDiscount") is not None else None

        if ctype in ["free_delivery", "free_shipping"] or applied_coupon_code == "FREEDEL":
            # 100% discount on delivery fee only; product subtotal remains untouched
            discount = 0.0
            delivery_discount = original_shipping_fee
        elif ctype == "percent":
            cval = float(coupon.get("discount", 0))
            raw_discount = round((subtotal * cval) / 100.0, 2)
            if max_discount is not None and max_discount > 0 and raw_discount > max_discount:
                discount = max_discount
            else:
                discount = raw_discount
            delivery_discount = 0.0
        elif ctype == "fixed":
            cval = float(coupon.get("discount", 0))
            raw_discount = min(cval, subtotal)
            if max_discount is not None and max_discount > 0 and raw_discount > max_discount:
                discount = max_discount
            else:
                discount = raw_discount
            delivery_discount = 0.0

    final_shipping_fee = max(0.0, round(original_shipping_fee - delivery_discount, 2))
    total = max(0.0, round(subtotal - discount + final_shipping_fee, 2))

    coupon_meta = {
        "coupon_code": applied_coupon_code,
        "discount": discount,
        "delivery_discount": delivery_discount,
        "original_delivery_charge": original_shipping_fee,
        "final_delivery_charge": final_shipping_fee
    }

    return total, subtotal, discount, verified_items, final_shipping_fee, delivery_info, coupon_meta


async def reduce_order_inventory(order: dict, db) -> bool:
    """
    Atomically deduct inventory for items in a verified paid order.
    Ensures stock is reduced exactly once per order (idempotent flag: inventory_deducted).
    """
    if not order or not db:
        return False

    order_id = order.get("id")
    if not order_id:
        return False

    res = await db.orders.update_one(
        {"id": order_id, "inventory_deducted": {"$ne": True}},
        {
            "$set": {
                "inventory_deducted": True,
                "inventory_deducted_at": datetime.datetime.now(datetime.timezone.utc).isoformat()
            }
        }
    )
    if res.modified_count == 0:
        logger.info(f"Inventory already deducted for Order #{order_id}. Skipping.")
        return False

    items = order.get("items") or []
    for it in items:
        pid = it.get("id")
        qty = int(it.get("qty", 1) or 1)
        if pid is not None:
            pid_str = str(pid).strip()
            prod_query = {"id": pid_str}
            if isinstance(pid, int) or pid_str.isdigit():
                prod_query = {"$or": [{"id": int(pid_str)}, {"id": pid_str}]}

            p = await db.products.find_one(prod_query)
            if p:
                if "stock" in p and isinstance(p["stock"], (int, float)):
                    new_stock = max(0, int(p["stock"]) - qty)
                    await db.products.update_one(
                        {"_id": p["_id"]},
                        {"$set": {"stock": new_stock, "inStock": new_stock > 0}}
                    )
                    logger.info(f"Reduced stock for product {pid}: {p['stock']} -> {new_stock}")
                elif "stock_quantity" in p and isinstance(p["stock_quantity"], (int, float)):
                    new_stock = max(0, int(p["stock_quantity"]) - qty)
                    await db.products.update_one(
                        {"_id": p["_id"]},
                        {"$set": {"stock_quantity": new_stock, "inStock": new_stock > 0}}
                    )
                    logger.info(f"Reduced stock_quantity for product {pid}: {p['stock_quantity']} -> {new_stock}")
            elif pid_str:
                combo = await db.combos.find_one({"id": pid_str})
                if combo:
                    if "stock" in combo and isinstance(combo["stock"], (int, float)):
                        new_stock = max(0, int(combo["stock"]) - qty)
                        await db.combos.update_one(
                            {"_id": combo["_id"]},
                            {"$set": {"stock": new_stock, "inStock": new_stock > 0}}
                        )
                        logger.info(f"Reduced stock for combo {pid_str}: {combo['stock']} -> {new_stock}")
                    for comp in await _resolve_combo_component_products(db, combo):
                        fresh_comp = await db.products.find_one({"_id": comp["_id"]})
                        if not fresh_comp:
                            continue
                        if "stock" in fresh_comp and isinstance(fresh_comp["stock"], (int, float)):
                            new_comp_stock = max(0, int(fresh_comp["stock"]) - qty)
                            await db.products.update_one(
                                {"_id": fresh_comp["_id"]},
                                {"$set": {"stock": new_comp_stock, "inStock": new_comp_stock > 0}}
                            )
                        elif "stock_quantity" in fresh_comp and isinstance(fresh_comp["stock_quantity"], (int, float)):
                            new_comp_stock = max(0, int(fresh_comp["stock_quantity"]) - qty)
                            await db.products.update_one(
                                {"_id": fresh_comp["_id"]},
                                {"$set": {"stock_quantity": new_comp_stock, "inStock": new_comp_stock > 0}}
                            )

    return True


async def record_coupon_usage(order: dict, db) -> bool:
    """
    Atomically records coupon usage in MongoDB when an order is paid or confirmed.
    Ensures usage is incremented exactly once per order (idempotent flag: coupon_usage_recorded).
    """
    if not order or not db:
        return False

    order_id = order.get("id")
    coupon_code = order.get("coupon_code")
    if not order_id or not coupon_code or not str(coupon_code).strip():
        return False

    res = await db.orders.update_one(
        {"id": order_id, "coupon_usage_recorded": {"$ne": True}},
        {
            "$set": {
                "coupon_usage_recorded": True,
                "coupon_usage_recorded_at": datetime.datetime.now(datetime.timezone.utc).isoformat()
            }
        }
    )
    if res.modified_count == 0:
        logger.info(f"Coupon usage already recorded for Order #{order_id}. Skipping duplicate increment.")
        return False

    code_clean = str(coupon_code).strip().upper()
    coupon_doc = await db.coupons.find_one({"code": code_clean})
    if coupon_doc and coupon_doc.get("usageLimit") is not None:
        limit_val = int(coupon_doc["usageLimit"])
        inc_res = await db.coupons.update_one(
            {"code": code_clean, "usedCount": {"$lt": limit_val}},
            {"$inc": {"usedCount": 1}}
        )
        if inc_res.modified_count == 0:
            logger.warning(f"Coupon '{code_clean}' usageLimit reached concurrently during Order #{order_id}.")
    else:
        await db.coupons.update_one(
            {"code": code_clean},
            {"$inc": {"usedCount": 1}}
        )
    logger.info(f"Incremented usedCount for coupon '{code_clean}' on Order #{order_id}.")
    return True


# ========================================================
# Delivery & Razorpay Endpoints (Declared before /{order_id})
# ========================================================

@router.post("/delivery-charge", response_model=DeliveryChargeResponse)
async def get_delivery_charge_endpoint(payload: DeliveryChargeRequest):
    """
    Public calculation endpoint for location-based delivery charges.
    Rates: Hyderabad ₹50, Telangana ₹70, All other Indian States/UTs ₹90.
    """
    return calculate_delivery_charge(city=payload.city, state=payload.state, address=payload.address)

@router.get("/razorpay/config")
async def get_razorpay_public_config():
    """Return public Razorpay configuration (Key ID, mode, currency). Secret is never exposed."""
    return get_razorpay_status()

@router.post("/razorpay/create-order")
async def create_razorpay_order_endpoint(
    payload: RazorpayOrderCreateRequest,
    request: Request,
    customer: Optional[dict] = Depends(get_current_customer_optional)
):
    """
    Create a Razorpay order with trusted backend pricing calculation.
    Drafts an order in MongoDB with status 'Payment Pending'.
    Associates the order with the authenticated customer's permanent ID so it
    appears in their My Orders section immediately after payment confirmation.
    """
    await order_rate_limiter.check_request(request)

    if not payload.items or len(payload.items) == 0:
        raise HTTPException(status_code=400, detail="Cart is empty. Cannot create order.")

    db = get_database()
    trusted_total, subtotal, discount, verified_items, shipping_fee, delivery_info, coupon_meta = await calculate_trusted_order_total(
        db=db,
        items=payload.items,
        coupon_code=payload.coupon_code,
        city=payload.city,
        state=payload.state,
        address=payload.address
    )

    if trusted_total < 1.0:
        raise HTTPException(status_code=400, detail="Total order amount must be at least ₹1.00.")

    now = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now.isoformat()
    while True:
        order_id = f"DBD-{now.year}-{secrets.token_hex(3).upper()}"
        if not await db.orders.find_one({"id": order_id}):
            break

    # Create server-side order with Razorpay
    rzp_res = create_razorpay_order(
        amount_in_rupees=trusted_total,
        receipt=order_id,
        notes={
            "order_id": order_id,
            "customer": payload.customer,
            "email": payload.email
        }
    )

    formatted_date = now.strftime("%d %b %Y")

    # Derive customer identity from the verified JWT — never trust client-supplied IDs.
    # Distinguish authenticated customer orders from unauthenticated guest checkouts.
    is_guest = not bool(customer)
    auth_customer_id = str(customer.get("id") or "").strip() if customer else None
    auth_customer_email = (customer.get("email") or "").strip().lower() if customer else None

    doc = {
        "id": order_id,
        "customer": payload.customer,
        "email": payload.email,
        "phone": payload.phone or "",
        "date": formatted_date,
        "total": trusted_total,
        "subtotal": subtotal,
        "discount": discount,
        "shipping_fee": shipping_fee,
        "delivery_fee": shipping_fee,
        "original_delivery_charge": coupon_meta["original_delivery_charge"],
        "final_delivery_charge": coupon_meta["final_delivery_charge"],
        "delivery_discount": coupon_meta["delivery_discount"],
        "coupon_code": coupon_meta["coupon_code"],
        "delivery_location_type": delivery_info["rate_type"],
        "city": delivery_info["city"],
        "state": delivery_info["state"],
        "status": "Payment Pending",
        "paymentMethod": "Razorpay Online",
        "paymentStatus": "Pending",
        "address": payload.address or "",
        "landmark": payload.landmark or "",
        "postal_code": payload.postal_code,
        "items": verified_items,
        "razorpay_order_id": rzp_res["razorpay_order_id"],
        "currency": "INR",
        "notes": payload.notes,
        "is_guest": is_guest,
        # These two fields are what GET /api/customer/orders queries against.
        "customer_id": auth_customer_id,
        "customer_email": auth_customer_email,
        "created_at": now_iso,
        "updated_at": now_iso
    }
    await db.orders.insert_one(doc)

    # Return Razorpay order details for the frontend (do NOT send admin email until payment is verified)
    return {
        "success": True,
        "order_id": order_id,
        "razorpay_order_id": rzp_res["razorpay_order_id"],
        "amount": rzp_res["amount"],
        "currency": rzp_res.get("currency", "INR"),
        "key_id": RAZORPAY_KEY_ID,
        "status": rzp_res.get("status", "created"),
        "total": trusted_total,
        "subtotal": subtotal,
        "discount": discount,
        "shipping_fee": shipping_fee,
        "delivery_fee": shipping_fee,
        "original_delivery_charge": coupon_meta["original_delivery_charge"],
        "final_delivery_charge": shipping_fee,
        "delivery_discount": coupon_meta["delivery_discount"],
        "coupon_code": coupon_meta["coupon_code"]
    }


async def _finalize_verified_razorpay_payment(
    db,
    order: dict,
    rzp_order_id: str,
    rzp_payment_id: str,
    rzp_signature: Optional[str],
    pay_details: Optional[dict],
) -> dict:
    """
    Atomically transition a verified Razorpay order to Processing/Paid,
    deduct inventory once, record coupon usage once, and dispatch admin notification once.
    """
    payment_method_label = "Razorpay Online"
    if pay_details and pay_details.get("method"):
        payment_method_label = f"Razorpay ({str(pay_details['method']).upper()})"

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    set_fields = {
        "status": "Processing",
        "paymentStatus": "Paid",
        "paymentMethod": payment_method_label,
        "razorpay_order_id": rzp_order_id,
        "razorpay_payment_id": rzp_payment_id,
        "paymentDetails": pay_details,
        "paid_at": now_iso,
        "updated_at": now_iso,
    }
    if rzp_signature:
        set_fields["razorpay_signature"] = rzp_signature

    # Backfill missing customer linkage fields so pre-fix orders become visible too (only for non-guest orders)
    if not order.get("customer_email") and order.get("email") and not order.get("is_guest"):
        set_fields["customer_email"] = order["email"].strip().lower()

    upd_res = await db.orders.update_one(
        {"id": order["id"], "paymentStatus": {"$ne": "Paid"}},
        {
            "$set": set_fields,
            "$unset": {"paymentError": ""},
        },
    )

    updated_order = await db.orders.find_one({"id": order["id"]}) or order

    if upd_res.modified_count > 0:
        try:
            await reduce_order_inventory(updated_order, db)
        except Exception as stock_err:
            logger.warning(f"Failed to deduct inventory for verified Order #{order['id']}: {stock_err}")

        try:
            await record_coupon_usage(updated_order, db)
        except Exception as cp_err:
            logger.warning(f"Failed to record coupon usage for verified Order #{order['id']}: {cp_err}")

    if not updated_order.get("notifications", {}).get("admin_new_order_sent"):
        try:
            from app.resend_service import send_new_order_admin_notification
            await send_new_order_admin_notification(updated_order, db)
        except Exception as notify_err:
            logger.warning(f"Resend notification error for order {order['id']}: {notify_err}")

    return updated_order


@router.post("/razorpay/verify")
@router.post("/razorpay/verify-payment")
async def verify_razorpay_payment_endpoint(payload: RazorpayPaymentVerifyRequest):
    """
    Verify HMAC-SHA256 signature from Razorpay.
    Resolves internal order via order_id (if provided) or verified razorpay_order_id.
    Updates the MongoDB order to 'Processing' & 'Paid' only upon cryptographic and gateway verification.
    Prevents duplicate payment confirmation.
    """
    clean_rzp_order_id = (payload.razorpay_order_id or "").strip()
    clean_rzp_payment_id = (payload.razorpay_payment_id or "").strip()
    clean_rzp_signature = (payload.razorpay_signature or "").strip()
    clean_order_id = payload.order_id.strip() if payload.order_id and str(payload.order_id).strip() else None

    # 1. Cryptographically verify signature
    verify_fn = verify_razorpay_signature if verify_razorpay_signature is not _orig_verify_razorpay_signature else razorpay_service.verify_razorpay_signature
    is_valid = verify_fn(
        razorpay_order_id=clean_rzp_order_id,
        razorpay_payment_id=clean_rzp_payment_id,
        razorpay_signature=clean_rzp_signature
    )
    if not is_valid:
        raise HTTPException(
            status_code=400,
            detail="Invalid payment signature. Verification failed."
        )

    # 2. Find order in MongoDB (supports redirect callbacks where internal order_id is omitted)
    db = get_database()
    order = None
    if clean_order_id:
        order = await db.orders.find_one({"id": clean_order_id})
        if not order:
            rzp_match = await db.orders.find_one({"razorpay_order_id": clean_rzp_order_id})
            if rzp_match:
                raise HTTPException(status_code=400, detail="Razorpay order ID mismatch with internal order.")
    else:
        order = await db.orders.find_one({"razorpay_order_id": clean_rzp_order_id})

    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    if order.get("status") == "Cancelled":
        raise HTTPException(status_code=400, detail="Cannot verify payment for a cancelled order.")

    # Strictly require matching razorpay_order_id (prevents cross-order or COD replay)
    if not order.get("razorpay_order_id") or order.get("razorpay_order_id") != clean_rzp_order_id:
        raise HTTPException(status_code=400, detail="Razorpay order ID mismatch with internal order.")

    # Prevent replaying the same razorpay_payment_id across different orders
    dup_pay = await db.orders.find_one({
        "razorpay_payment_id": clean_rzp_payment_id,
        "id": {"$ne": order["id"]}
    })
    if dup_pay:
        raise HTTPException(status_code=409, detail="This payment ID has already been applied to another order.")

    # 3. Prevent duplicate payment confirmation (Idempotent response)
    if order.get("paymentStatus") == "Paid":
        existing_pay_id = order.get("razorpay_payment_id")
        if existing_pay_id and existing_pay_id != clean_rzp_payment_id:
            raise HTTPException(status_code=409, detail="Order has already been paid with another payment.")
        if not order.get("notifications", {}).get("admin_new_order_sent"):
            try:
                from app.resend_service import send_new_order_admin_notification
                await send_new_order_admin_notification(order, db)
            except Exception as notify_err:
                logger.warning(f"Resend notification retry error for order {order['id']}: {notify_err}")
        return {
            "success": True,
            "message": "Payment already verified and confirmed.",
            "order": OrderOut(**clean_doc(order)).model_dump()
        }

    # 4. Fetch verified payment details from Razorpay API (fail closed when gateway is configured;
    #    proves payment exists on our merchant account and matches amount/currency/order)
    fetch_fn = fetch_payment_details if fetch_payment_details is not _orig_fetch_payment_details else razorpay_service.fetch_payment_details
    cfg_fn = is_razorpay_configured if is_razorpay_configured is not _orig_is_razorpay_configured else razorpay_service.is_razorpay_configured
    pay_details = fetch_fn(clean_rzp_payment_id)
    if cfg_fn() and not pay_details:
        raise HTTPException(
            status_code=502,
            detail="Unable to verify payment status with gateway. Please retry shortly."
        )

    if pay_details:
        pay_status_gw = (pay_details.get("status") or "").strip().lower()
        if pay_status_gw and pay_status_gw not in ("captured", "authorized"):
            raise HTTPException(status_code=400, detail=f"Payment is not captured (status: {pay_status_gw}).")

        if pay_details.get("order_id") and pay_details["order_id"] != clean_rzp_order_id:
            raise HTTPException(status_code=400, detail="Gateway payment order ID mismatch.")

        paid_amount = float(pay_details.get("amount") or 0.0)
        expected_amount = float(order.get("total", 0.0))
        if paid_amount <= 0 or abs(expected_amount - paid_amount) > 0.01:
            logger.error(f"Payment amount mismatch for order {order['id']}: expected {expected_amount}, got {paid_amount}")
            raise HTTPException(status_code=400, detail="Payment amount mismatch between gateway and internal order.")

        if pay_details.get("currency") and pay_details["currency"].upper() != "INR":
            raise HTTPException(status_code=400, detail="Payment currency mismatch.")

    updated_order = await _finalize_verified_razorpay_payment(
        db=db,
        order=order,
        rzp_order_id=clean_rzp_order_id,
        rzp_payment_id=clean_rzp_payment_id,
        rzp_signature=clean_rzp_signature,
        pay_details=pay_details,
    )

    return {
        "success": True,
        "message": "Payment verified and order confirmed successfully.",
        "order": OrderOut(**clean_doc(updated_order)).model_dump()
    }

@router.post("/razorpay/payment-failed")
async def record_payment_failure_endpoint(
    payload: RazorpayPaymentFailedRequest,
    admin: Optional[dict] = Depends(get_current_admin_optional),
    customer: Optional[dict] = Depends(get_current_customer_optional)
):
    """
    Record payment failure or cancellation without incorrectly marking order as paid.
    Never overwrites an already-confirmed 'Paid' status.
    Requires admin privileges, matching customer account, or matching Razorpay order ID.
    """
    db = get_database()
    order = None
    if payload.order_id and str(payload.order_id).strip():
        order = await db.orders.find_one({"id": payload.order_id.strip()})
    if not order and payload.razorpay_order_id and str(payload.razorpay_order_id).strip():
        order = await db.orders.find_one({"razorpay_order_id": payload.razorpay_order_id.strip()})

    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    # Authorization verification
    is_authorized = False
    if admin:
        is_authorized = True
    elif customer and not order.get("is_guest"):
        cust_email = (customer.get("email") or "").strip().lower()
        cust_id = str(customer.get("id") or "").strip()
        order_cust_id = str(order.get("customer_id") or "").strip()
        order_cust_email = (order.get("customer_email") or order.get("email") or "").strip().lower()
        if (cust_id and order_cust_id and cust_id == order_cust_id) or (cust_email and order_cust_email == cust_email):
            is_authorized = True
    elif payload.razorpay_order_id and order.get("razorpay_order_id") == payload.razorpay_order_id.strip():
        is_authorized = True

    if not is_authorized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. You do not have permission to update this order."
        )

    if order.get("paymentStatus") == "Paid":
        return {
            "success": True,
            "message": "Order is already paid; payment failure ignored.",
            "order_id": order["id"]
        }

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    await db.orders.update_one(
        {"id": order["id"], "paymentStatus": {"$ne": "Paid"}},
        {
            "$set": {
                "paymentStatus": "Failed",
                "paymentError": {
                    "code": payload.error_code,
                    "description": payload.error_description,
                    "reason": payload.error_reason,
                    "payment_id": payload.razorpay_payment_id
                },
                "updated_at": now_iso
            }
        }
    )

    return {
        "success": True,
        "message": "Payment failure recorded.",
        "order_id": order["id"]
    }

@router.get("/{order_id}/payment-status")
async def get_order_payment_status(
    order_id: str,
    rzp_order_id: Optional[str] = Query(None),
    admin: Optional[dict] = Depends(get_current_admin_optional),
    customer: Optional[dict] = Depends(get_current_customer_optional)
):
    """
    Retrieve payment status of an order for customer confirmation or status polling.
    If the order is still pending on a Razorpay order and Razorpay is configured,
    authoritatively reconciles with Razorpay's server API to recover UPI app-switch reloads.
    Requires admin access, matching customer session, or knowledge of the unique Razorpay order ID.
    """
    db = get_database()
    order = await db.orders.find_one({"id": order_id})
    if not order:
        order = await db.orders.find_one({"razorpay_order_id": order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    # Authorization verification
    is_authorized = False
    if admin:
        is_authorized = True
    elif customer and not order.get("is_guest"):
        cust_email = (customer.get("email") or "").strip().lower()
        cust_id = str(customer.get("id") or "").strip()
        order_cust_id = str(order.get("customer_id") or "").strip()
        order_cust_email = (order.get("customer_email") or order.get("email") or "").strip().lower()
        if (cust_id and order_cust_id and cust_id == order_cust_id) or (cust_email and order_cust_email == cust_email):
            is_authorized = True
    elif order.get("razorpay_order_id") and (
        order_id == order.get("razorpay_order_id") or rzp_order_id == order.get("razorpay_order_id")
    ):
        is_authorized = True

    if not is_authorized:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or Razorpay order confirmation credentials required to view payment status."
        )

    # Server-side gateway reconciliation for pending Razorpay orders
    if (
        order.get("paymentStatus") != "Paid"
        and order.get("status") != "Cancelled"
        and order.get("razorpay_order_id")
    ):
        cfg_fn = is_razorpay_configured if is_razorpay_configured is not _orig_is_razorpay_configured else razorpay_service.is_razorpay_configured
        order_payments_fn = fetch_order_payments if fetch_order_payments is not _orig_fetch_order_payments else razorpay_service.fetch_order_payments
        if cfg_fn():
            try:
                gw_payments = order_payments_fn(order["razorpay_order_id"]) or []
                expected_amount = float(order.get("total", 0.0))
                matched_captured = None
                for gp in gw_payments:
                    gp_status = str(gp.get("status") or "").strip().lower()
                    gp_order_id = gp.get("order_id")
                    gp_amount = float(gp.get("amount") or 0.0)
                    gp_currency = str(gp.get("currency") or "").strip().upper()
                    gp_pay_id = gp.get("id")
                    if (
                        gp_status in ("captured", "authorized")
                        and (not gp_order_id or gp_order_id == order["razorpay_order_id"])
                        and gp_currency == "INR"
                        and gp_amount > 0
                        and abs(expected_amount - gp_amount) <= 0.01
                        and gp_pay_id
                    ):
                        dup_pay = await db.orders.find_one({
                            "razorpay_payment_id": gp_pay_id,
                            "id": {"$ne": order["id"]}
                        })
                        if not dup_pay:
                            matched_captured = gp
                            break
                if matched_captured:
                    order = await _finalize_verified_razorpay_payment(
                        db=db,
                        order=order,
                        rzp_order_id=order["razorpay_order_id"],
                        rzp_payment_id=matched_captured["id"],
                        rzp_signature=None,
                        pay_details=matched_captured,
                    )
            except Exception as rec_err:
                logger.warning(f"Gateway reconciliation notice for Order #{order['id']}: {rec_err}")

    cleaned_order = OrderOut(**clean_doc(order)).model_dump()
    return {
        "id": order.get("id"),
        "order_id": order.get("id"),
        "razorpay_order_id": order.get("razorpay_order_id"),
        "razorpay_payment_id": order.get("razorpay_payment_id"),
        "paymentStatus": order.get("paymentStatus", "Pending"),
        "status": order.get("status", "Processing"),
        "paymentMethod": order.get("paymentMethod"),
        "total": order.get("total"),
        "currency": order.get("currency", "INR"),
        "paid_at": order.get("paid_at"),
        "order": cleaned_order,
    }


# ========================================================
# Standard Orders CRUD Endpoints
# ========================================================

@router.get("", response_model=List[OrderOut])
async def get_orders(
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    admin: dict = Depends(get_current_admin)
):
    db = get_database()
    query = {}

    if status and status.lower() != "all":
        query["status"] = {"$regex": f"^{re.escape(status)}$", "$options": "i"}

    if search:
        regex_term = {"$regex": re.escape(search), "$options": "i"}
        query["$or"] = [{"id": regex_term}, {"customer": regex_term}, {"email": regex_term}, {"phone": regex_term}]

    items = await db.orders.find(query).sort("created_at", -1).to_list(length=1000)
    return clean_docs(items)

@router.get("/{order_id}", response_model=OrderOut)
async def get_order_by_id(
    order_id: str,
    admin: Optional[dict] = Depends(get_current_admin_optional),
    customer: Optional[dict] = Depends(get_current_customer_optional)
):
    db = get_database()
    order = await db.orders.find_one({"id": order_id})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    # Admin has full access to inspect any order
    if admin:
        return clean_doc(order)

    # Customer can only view their own non-guest order
    if customer:
        if order.get("is_guest") is True:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied. You cannot view another customer's order."
            )
        cust_email = (customer.get("email") or "").strip().lower()
        cust_id = str(customer.get("id") or "").strip()
        order_cust_id = str(order.get("customer_id") or "").strip()
        order_email = (order.get("customer_email") or order.get("email") or "").strip().lower()
        if order_cust_id and cust_id and order_cust_id != cust_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied. You cannot view another customer's order."
            )
        if (cust_id and order_cust_id == cust_id) or (order_email and order_email == cust_email):
            return clean_doc(order)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. You cannot view another customer's order."
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required to view order details."
    )

@router.post("", response_model=OrderOut, status_code=201)
async def create_order(
    payload: OrderCreate,
    request: Request,
    customer: Optional[dict] = Depends(get_current_customer_optional)
):
    """Standard order creation (Cash on Delivery or direct record)."""
    await order_rate_limiter.check_request(request)

    db = get_database()
    now = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now.isoformat()
    formatted_date = payload.date or now.strftime("%d %b %Y")

    while True:
        order_id = f"DBD-{now.year}-{secrets.token_hex(3).upper()}"
        if not await db.orders.find_one({"id": order_id}):
            break

    # Authoritative calculation of trusted total and location-based delivery fee
    if not payload.items or len(payload.items) == 0:
        raise HTTPException(
            status_code=400,
            detail="Order must contain at least one item. Cart is empty."
        )

    trusted_total, subtotal, discount, verified_items, shipping_fee, delivery_info, coupon_meta = await calculate_trusted_order_total(
        db=db,
        items=payload.items,
        coupon_code=payload.coupon_code,
        city=payload.city,
        state=payload.state,
        address=payload.address
    )
    items_dict_list = verified_items

    # Standard storefront order creation (e.g. Cash on Delivery) must always default to Pending.
    # Never mark orders as Paid without cryptographic gateway verification.
    pay_status = "Pending"

    doc = {
        "id": order_id,
        "customer": payload.customer,
        "email": payload.email,
        "phone": payload.phone or "",
        "date": formatted_date,
        "total": trusted_total,
        "subtotal": subtotal,
        "discount": discount,
        "shipping_fee": shipping_fee,
        "delivery_fee": shipping_fee,
        "original_delivery_charge": coupon_meta["original_delivery_charge"],
        "final_delivery_charge": coupon_meta["final_delivery_charge"],
        "delivery_discount": coupon_meta["delivery_discount"],
        "coupon_code": coupon_meta["coupon_code"],
        "delivery_location_type": delivery_info["rate_type"],
        "city": delivery_info["city"],
        "state": delivery_info["state"],
        "status": "Processing",
        "paymentMethod": payload.paymentMethod or "Cash on Delivery",
        "paymentStatus": pay_status,
        "address": payload.address or "",
        "landmark": payload.landmark or "",
        "postal_code": payload.postal_code,
        "items": items_dict_list,
        "razorpay_order_id": None,
        "razorpay_payment_id": None,
        "currency": "INR",
        "notes": payload.notes,
        "is_guest": not bool(customer),
        "customer_id": str(customer.get("id")) if customer else None,
        "customer_email": customer.get("email").strip().lower() if (customer and customer.get("email")) else None,
        "created_at": now_iso,
        "updated_at": now_iso
    }
    await db.orders.insert_one(doc)

    # Reduce product stock and record coupon usage for confirmed COD order
    try:
        await reduce_order_inventory(doc, db)
    except Exception as stock_err:
        logger.warning(f"Failed to deduct inventory for COD Order #{order_id}: {stock_err}")

    try:
        await record_coupon_usage(doc, db)
    except Exception as cp_err:
        logger.warning(f"Failed to record coupon usage for COD Order #{order_id}: {cp_err}")

    try:
        from app.resend_service import send_new_order_admin_notification
        await send_new_order_admin_notification(doc, db)
    except Exception as notify_err:
        logger.warning(f"Resend notification error for order {order_id}: {notify_err}")

    return clean_doc(doc)

@router.patch("/{order_id}/status", response_model=OrderOut)
async def update_order_status(order_id: str, payload: OrderStatusUpdate, admin: dict = Depends(get_current_admin)):
    db = get_database()
    existing = await db.orders.find_one({"id": order_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Order not found.")

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    update_data = {"status": payload.status, "updated_at": now_iso}
    if payload.paymentStatus:
        update_data["paymentStatus"] = payload.paymentStatus
    elif payload.status == "Delivered":
        pay_method = str(existing.get("paymentMethod") or "").lower()
        if "cash on delivery" in pay_method or pay_method == "cod":
            update_data["paymentStatus"] = "Paid"

    await db.orders.update_one(
        {"id": order_id},
        {"$set": update_data}
    )
    updated = await db.orders.find_one({"id": order_id})
    return clean_doc(updated)

@router.delete("/{order_id}")
async def delete_order(order_id: str, admin: dict = Depends(get_current_admin)):
    db = get_database()
    existing = await db.orders.find_one({"id": order_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Order not found.")

    await db.orders.delete_one({"id": order_id})
    return {"success": True, "message": f"Order {order_id} deleted."}
