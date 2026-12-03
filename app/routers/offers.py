import random
import re
import secrets
import datetime
from typing import List, Optional
from fastapi import APIRouter, HTTPException, Depends, Query, Request
from app.database import get_database, clean_doc, clean_docs
from app.rate_limiter import RateLimiter
from app.models.schemas import (
    OffersOut,
    CouponOut,
    CouponCreate,
    CouponUpdate,
    ComboOut,
    ComboCreate,
    ComboUpdate,
    ComboStockUpdate,
    ValidateCouponRequest,
    ValidateCouponResponse
)
from app.security import get_current_admin, get_current_admin_optional

router = APIRouter(prefix="/api/offers", tags=["Offers & Combos"])
coupon_validate_limiter = RateLimiter(max_requests=30, window_seconds=600, key_prefix="coupon_validate")

@router.get("", response_model=OffersOut)
async def get_all_offers(admin: Optional[dict] = Depends(get_current_admin_optional)):
    db = get_database()
    coupon_query = {} if admin else {"active": True}
    coupons = await db.coupons.find(coupon_query).to_list(length=200)
    combos = await db.combos.find({}).to_list(length=200)
    return {"coupons": clean_docs(coupons), "combos": clean_docs(combos)}

@router.put("", response_model=OffersOut)
async def update_all_offers(payload: OffersOut, admin: dict = Depends(get_current_admin)):
    db = get_database()
    coupons = [CouponCreate(**c.model_dump()).model_dump() for c in payload.coupons]
    combos = [ComboCreate(**cb.model_dump()).model_dump() for cb in payload.combos]
    if coupons:
        await db.coupons.delete_many({})
        await db.coupons.insert_many(coupons)
    if combos:
        await db.combos.delete_many({})
        await db.combos.insert_many(combos)
    fresh_coupons = await db.coupons.find({}).to_list(200)
    fresh_combos = await db.combos.find({}).to_list(200)
    return {"coupons": clean_docs(fresh_coupons), "combos": clean_docs(fresh_combos)}


def is_coupon_expired(expiry_str: Optional[str]) -> bool:
    """Check if coupon expiry date is in the past (fail closed on malformed dates)."""
    if not expiry_str or not str(expiry_str).strip():
        return False
    try:
        s = str(expiry_str).strip()[:10]
        exp_date = datetime.date.fromisoformat(s)
        return exp_date < datetime.datetime.now(datetime.timezone.utc).date()
    except Exception:
        return True


def is_coupon_not_yet_active(valid_from_str: Optional[str]) -> bool:
    """Check if coupon start date is in the future (fail closed on malformed dates)."""
    if not valid_from_str or not str(valid_from_str).strip():
        return False
    try:
        s = str(valid_from_str).strip()[:10]
        vf_date = datetime.date.fromisoformat(s)
        return vf_date > datetime.datetime.now(datetime.timezone.utc).date()
    except Exception:
        return True


# Coupons Endpoints
@router.get("/coupons", response_model=List[CouponOut])
async def get_coupons(
    active_only: bool = Query(False),
    admin: Optional[dict] = Depends(get_current_admin_optional)
):
    db = get_database()
    query = {"active": True} if (active_only or not admin) else {}
    coupons = await db.coupons.find(query).to_list(length=200)
    if not coupons:
        from app.seed_data import DEFAULT_OFFERS
        defaults = DEFAULT_OFFERS.get("coupons", [])
        if active_only or not admin:
            defaults = [c for c in defaults if c.get("active", True)]
        return defaults
    return clean_docs(coupons)


@router.get("/coupons/public", response_model=List[CouponOut])
@router.get("/coupons/available", response_model=List[CouponOut])
async def get_public_available_coupons():
    """
    Public customer-facing endpoint: returns all active, published coupons.
    Safe for storefront display; does not expose administrative actions.
    """
    db = get_database()
    coupons = await db.coupons.find({"active": True}).to_list(length=100)
    if not coupons:
        from app.seed_data import DEFAULT_OFFERS
        coupons = [c for c in DEFAULT_OFFERS.get("coupons", []) if c.get("active", True)]
    else:
        coupons = clean_docs(coupons)

    # Ensure canonical FREEDEL is included if active
    existing_codes = {c.get("code", "").upper() for c in coupons}
    if "FREEDEL" not in existing_codes:
        coupons.append({
            "id": "c_freedel",
            "code": "FREEDEL",
            "title": "Free Delivery",
            "discount": 0.0,
            "type": "free_delivery",
            "minOrder": 0.0,
            "expiry": "2030-12-31",
            "desc": "Enjoy 100% complimentary delivery on your entire order.",
            "badge": "Free Delivery",
            "active": True
        })

    return coupons


@router.post("/coupons", response_model=CouponOut, status_code=201)
async def add_coupon(payload: CouponCreate, admin: dict = Depends(get_current_admin)):
    clean_code = payload.code.strip().upper()
    db = get_database()

    existing = await db.coupons.find_one({"code": clean_code})
    if existing:
        raise HTTPException(status_code=400, detail=f"Coupon code '{clean_code}' already exists.")

    cid = payload.id or f"c_{clean_code.lower()}_{random.randint(10, 99)}"
    doc = {
        "id": cid,
        "code": clean_code,
        "title": payload.title,
        "discount": float(payload.discount),
        "type": payload.type or "percent",
        "minOrder": float(payload.minOrder or 0),
        "maxDiscount": float(payload.maxDiscount) if payload.maxDiscount is not None else None,
        "expiry": payload.expiry or "2026-12-31",
        "validFrom": payload.validFrom,
        "usageLimit": int(payload.usageLimit) if payload.usageLimit is not None else None,
        "usedCount": int(payload.usedCount or 0),
        "applicableCategories": payload.applicableCategories or [],
        "applicableProducts": payload.applicableProducts or [],
        "desc": payload.desc,
        "badge": payload.badge,
        "active": bool(payload.active)
    }
    await db.coupons.insert_one(doc)
    return clean_doc(doc)


@router.put("/coupons/{coupon_id}", response_model=CouponOut)
async def update_coupon(coupon_id: str, payload: CouponUpdate, admin: dict = Depends(get_current_admin)):
    db = get_database()
    existing = await db.coupons.find_one({"id": coupon_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Coupon not found.")

    update_data = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if "code" in update_data:
        update_data["code"] = update_data["code"].strip().upper()

    if update_data:
        await db.coupons.update_one({"id": coupon_id}, {"$set": update_data})

    updated = await db.coupons.find_one({"id": coupon_id})
    return clean_doc(updated)


@router.delete("/coupons/{coupon_id}")
async def delete_coupon(coupon_id: str, admin: dict = Depends(get_current_admin)):
    db = get_database()
    existing = await db.coupons.find_one({"id": coupon_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Coupon not found.")

    await db.coupons.delete_one({"id": coupon_id})
    return {"success": True, "message": f"Coupon {coupon_id} deleted."}


@router.post("/coupons/validate", response_model=ValidateCouponResponse)
async def validate_coupon(payload: ValidateCouponRequest, request: Request):
    await coupon_validate_limiter.check_request(request)
    code_clean = (payload.code or "").strip().upper()
    db = get_database()
    row = await db.coupons.find_one({"code": code_clean})
    if not row:
        row = await db.offers.find_one({"code": code_clean})
    if not row:
        from app.seed_data import DEFAULT_OFFERS
        for def_c in DEFAULT_OFFERS.get("coupons", []):
            if def_c.get("code") == code_clean:
                row = def_c
                break

    # Canonical fallback for built-in FREEDEL coupon
    if not row and code_clean == "FREEDEL":
        row = {
            "id": "c_freedel",
            "code": "FREEDEL",
            "title": "Free Delivery",
            "discount": 0.0,
            "type": "free_delivery",
            "minOrder": 0.0,
            "expiry": "2030-12-31",
            "desc": "Enjoy 100% complimentary delivery on your entire order.",
            "badge": "Free Delivery",
            "active": True
        }

    if not row:
        return {
            "valid": False,
            "message": f"Invalid or expired coupon code '{code_clean}'.",
            "discountAmount": 0.0,
            "deliveryDiscount": 0.0,
            "freeShipping": False
        }

    coupon = clean_doc(row)

    # 1. Active check
    if not coupon.get("active", True):
        return {
            "valid": False,
            "message": f"Coupon code '{code_clean}' is currently inactive or disabled.",
            "discountAmount": 0.0,
            "deliveryDiscount": 0.0,
            "freeShipping": False,
            "coupon": coupon
        }

    # 2. Expiry check
    if is_coupon_expired(coupon.get("expiry")):
        return {
            "valid": False,
            "message": f"Coupon code '{code_clean}' expired on {coupon.get('expiry')}.",
            "discountAmount": 0.0,
            "deliveryDiscount": 0.0,
            "freeShipping": False,
            "coupon": coupon
        }

    # 3. Valid from (start date) check
    if is_coupon_not_yet_active(coupon.get("validFrom")):
        return {
            "valid": False,
            "message": f"Coupon code '{code_clean}' is not active yet. Valid from {coupon.get('validFrom')}.",
            "discountAmount": 0.0,
            "deliveryDiscount": 0.0,
            "freeShipping": False,
            "coupon": coupon
        }

    # 4. Usage limit check
    usage_limit = coupon.get("usageLimit")
    used_count = coupon.get("usedCount", 0) or 0
    if usage_limit is not None and int(used_count) >= int(usage_limit):
        return {
            "valid": False,
            "message": f"Coupon code '{code_clean}' usage limit has been reached.",
            "discountAmount": 0.0,
            "deliveryDiscount": 0.0,
            "freeShipping": False,
            "coupon": coupon
        }

    # 5. Minimum order requirement
    min_order = float(coupon.get("minOrder", 0) or 0)
    if payload.orderTotal < min_order:
        shortfall = min_order - payload.orderTotal
        return {
            "valid": False,
            "message": f"Order total must be at least ₹{min_order:,.0f} to apply code '{code_clean}'. (Add ₹{shortfall:,.0f} more to qualify)",
            "discountAmount": 0.0,
            "deliveryDiscount": 0.0,
            "freeShipping": False,
            "coupon": coupon
        }

    # 6. Category / Product restrictions (if items provided)
    if payload.items and len(payload.items) > 0:
        req_cats = [c.strip().lower() for c in (coupon.get("applicableCategories") or []) if str(c).strip()]
        if req_cats:
            item_cats = [str(it.get("category", "")).strip().lower() for it in payload.items if it.get("category")]
            if not any(c in req_cats for c in item_cats):
                return {
                    "valid": False,
                    "message": f"Coupon code '{code_clean}' is only valid on categories: {', '.join(coupon['applicableCategories'])}.",
                    "discountAmount": 0.0,
                    "deliveryDiscount": 0.0,
                    "freeShipping": False,
                    "coupon": coupon
                }

        req_prods = [str(p).strip().lower() for p in (coupon.get("applicableProducts") or []) if str(p).strip()]
        if req_prods:
            item_ids = [str(it.get("id", "")).strip().lower() for it in payload.items]
            item_names = [str(it.get("name", "")).strip().lower() for it in payload.items]
            if not any(p in item_ids or p in item_names for p in req_prods):
                return {
                    "valid": False,
                    "message": f"Coupon code '{code_clean}' is only valid for selected jewellery pieces.",
                    "discountAmount": 0.0,
                    "deliveryDiscount": 0.0,
                    "freeShipping": False,
                    "coupon": coupon
                }

    # 7. Discount calculation with optional maximum discount cap
    discount_amount = 0.0
    delivery_discount = 0.0
    free_shipping = False
    max_discount = float(coupon["maxDiscount"]) if coupon.get("maxDiscount") is not None else None

    ctype = coupon.get("type", "percent")
    if ctype in ["free_delivery", "free_shipping"] or code_clean == "FREEDEL":
        free_shipping = True
        if payload.deliveryFee is not None and payload.deliveryFee > 0:
            delivery_discount = float(payload.deliveryFee)
        elif payload.city or payload.state or payload.address:
            from app.delivery_rules import calculate_delivery_charge
            try:
                d_info = calculate_delivery_charge(city=payload.city, state=payload.state, address=payload.address)
                delivery_discount = float(d_info.get("delivery_fee", 0.0))
            except Exception:
                delivery_discount = 0.0
        return {
            "valid": True,
            "message": f"Coupon '{coupon['code']}' applied! 100% free delivery.",
            "discountAmount": 0.0,
            "deliveryDiscount": delivery_discount,
            "discountType": ctype,
            "freeShipping": True,
            "maxDiscount": max_discount,
            "coupon": coupon
        }
    elif ctype == "percent":
        raw_discount = round(payload.orderTotal * (float(coupon.get("discount", 0)) / 100.0), 2)
        if max_discount is not None and max_discount > 0 and raw_discount > max_discount:
            discount_amount = max_discount
            success_msg = f"Coupon '{coupon['code']}' applied! {coupon.get('discount'):g}% off capped at ₹{discount_amount:,.0f}."
        else:
            discount_amount = raw_discount
            success_msg = f"Coupon '{coupon['code']}' applied successfully! You saved ₹{discount_amount:,.0f}."
    elif ctype == "fixed":
        raw_discount = min(payload.orderTotal, float(coupon.get("discount", 0)))
        if max_discount is not None and max_discount > 0 and raw_discount > max_discount:
            discount_amount = max_discount
        else:
            discount_amount = raw_discount
        success_msg = f"Coupon '{coupon['code']}' applied successfully! You saved ₹{discount_amount:,.0f}."
    else:
        discount_amount = 0.0
        success_msg = f"Coupon '{coupon['code']}' applied successfully!"

    return {
        "valid": True,
        "message": success_msg,
        "discountAmount": discount_amount,
        "deliveryDiscount": 0.0,
        "discountType": ctype,
        "freeShipping": free_shipping,
        "maxDiscount": max_discount,
        "coupon": coupon
    }

# Combos Endpoints
async def _ensure_unique_combo_sku(db, sku: str, exclude_combo_id: Optional[str] = None) -> None:
    regex_query = {"sku": {"$regex": f"^{re.escape(sku)}$", "$options": "i"}}
    combo_query = dict(regex_query)
    if exclude_combo_id is not None:
        combo_query["id"] = {"$ne": exclude_combo_id}
    if await db.combos.find_one(combo_query) or await db.products.find_one(regex_query):
        raise HTTPException(
            status_code=400,
            detail=f"SKU '{sku}' is already in use by another product or combo."
        )

async def _resolve_combo_item_ids(db, items: List[str]) -> list:
    """Resolve matching db.products IDs for included combo item names."""
    resolved_ids = []
    seen = set()
    for it_name in items:
        clean_name = str(it_name or "").strip()
        if not clean_name:
            continue
        prod = await db.products.find_one(
            {"name": {"$regex": f"^\\s*{re.escape(clean_name)}\\s*$", "$options": "i"}}
        )
        if prod and prod.get("id") is not None:
            pid = prod["id"]
            if str(pid) not in seen:
                seen.add(str(pid))
                resolved_ids.append(pid)
    return resolved_ids


@router.get("/combos", response_model=List[ComboOut])
async def get_combos():
    db = get_database()
    combos = await db.combos.find({}).to_list(length=100)
    return clean_docs(combos)

@router.get("/combos/{combo_id}", response_model=ComboOut)
async def get_combo_by_id(combo_id: str):
    db = get_database()
    combo = await db.combos.find_one({"id": combo_id})
    if not combo:
        raise HTTPException(status_code=404, detail=f"Combo with ID '{combo_id}' not found.")
    return clean_doc(combo)

@router.post("/combos", response_model=ComboOut, status_code=201)
async def add_combo(payload: ComboCreate, admin: dict = Depends(get_current_admin)):
    db = get_database()
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    if payload.id and str(payload.id).strip():
        cid = str(payload.id).strip()
        if cid.isdigit():
            raise HTTPException(status_code=400, detail="Combo ID cannot be purely numeric; use a prefixed identifier (e.g., cb_101).")
        if await db.combos.find_one({"id": cid}) or await db.products.find_one({"id": cid}):
            raise HTTPException(status_code=400, detail=f"Combo with ID '{cid}' already exists.")
    else:
        while True:
            cid = f"cb_{secrets.token_hex(4)}"
            if not await db.combos.find_one({"id": cid}) and not await db.products.find_one({"id": cid}):
                break

    images = [str(im).strip() for im in (payload.images or []) if im and str(im).strip()]
    primary_img = (payload.img or "").strip() or (images[0] if images else "product_flower_necklace.jpg")
    if not images:
        images = [primary_img]

    old_price = float(payload.oldPrice) if payload.oldPrice is not None else 0.0
    price = float(payload.price)
    discount_str = (payload.discount or "").strip()
    if not discount_str and old_price > price > 0:
        pct = round(((old_price - price) / old_price) * 100)
        if pct > 0:
            discount_str = f"{pct}% OFF"

    in_stock = True if payload.inStock is None else bool(payload.inStock)
    if payload.stock is not None and int(payload.stock) <= 0:
        in_stock = False

    clean_sku = (payload.sku or "").strip()
    if clean_sku:
        await _ensure_unique_combo_sku(db, clean_sku)
    else:
        clean_sku = f"DBD-{cid.upper()}"
        dup_query = {"sku": {"$regex": f"^{re.escape(clean_sku)}$", "$options": "i"}}
        if await db.combos.find_one(dup_query) or await db.products.find_one(dup_query):
            clean_sku = f"DBD-{cid.upper()}-{secrets.token_hex(2).upper()}"

    clean_items = [str(it).strip() for it in (payload.items or []) if str(it).strip()]
    resolved_item_ids = list(payload.itemIds) if payload.itemIds else await _resolve_combo_item_ids(db, clean_items)

    doc = {
        "id": cid,
        "name": payload.name.strip(),
        "discount": discount_str,
        "price": price,
        "oldPrice": old_price,
        "img": primary_img,
        "category": (payload.category or "combos").strip() or "combos",
        "sku": clean_sku,
        "inStock": in_stock,
        "stock": int(payload.stock) if payload.stock is not None else None,
        "badges": list(payload.badges) if payload.badges is not None else ["combo", "offer"],
        "description": payload.description.strip() if isinstance(payload.description, str) and payload.description.strip() else None,
        "items": clean_items,
        "itemIds": resolved_item_ids,
        "images": images,
        "rating": float(payload.rating or 0.0),
        "reviews": int(payload.reviews or 0),
        "created_at": now_iso,
        "updated_at": now_iso
    }
    await db.combos.insert_one(doc)
    return clean_doc(doc)

@router.put("/combos/{combo_id}", response_model=ComboOut)
async def update_combo(combo_id: str, payload: ComboUpdate, admin: dict = Depends(get_current_admin)):
    db = get_database()
    existing = await db.combos.find_one({"id": combo_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Combo not found.")

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    payload_dict = payload.model_dump(exclude_unset=True)
    nullable_fields = {"oldPrice", "stock", "description", "sku"}
    update_data = {
        k: v for k, v in payload_dict.items()
        if v is not None or k in nullable_fields
    }
    if "images" in update_data and isinstance(update_data["images"], list):
        update_data["images"] = [str(im).strip() for im in update_data["images"] if im and str(im).strip()]
        if "img" not in update_data and update_data["images"]:
            cur_img = str(existing.get("img") or "").strip()
            if not cur_img or cur_img not in update_data["images"]:
                update_data["img"] = update_data["images"][0]
    if "items" in update_data and isinstance(update_data["items"], list):
        update_data["items"] = [str(it).strip() for it in update_data["items"] if str(it).strip()]
        if "itemIds" not in payload_dict:
            update_data["itemIds"] = await _resolve_combo_item_ids(db, update_data["items"])
    if "stock" in update_data and update_data["stock"] is not None:
        if "inStock" not in update_data:
            update_data["inStock"] = int(update_data["stock"]) > 0
    if "sku" in update_data:
        clean_sku = (update_data.get("sku") or "").strip() if update_data.get("sku") is not None else ""
        if clean_sku:
            await _ensure_unique_combo_sku(db, clean_sku, exclude_combo_id=combo_id)
            update_data["sku"] = clean_sku
        else:
            update_data["sku"] = (existing.get("sku") or f"DBD-{combo_id.upper()}").strip()
    update_data["updated_at"] = now_iso

    if update_data:
        await db.combos.update_one({"id": combo_id}, {"$set": update_data})

    updated = await db.combos.find_one({"id": combo_id})
    return clean_doc(updated)

@router.patch("/combos/{combo_id}/stock", response_model=ComboOut)
async def toggle_combo_stock(combo_id: str, payload: ComboStockUpdate, admin: dict = Depends(get_current_admin)):
    db = get_database()
    existing = await db.combos.find_one({"id": combo_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Combo not found.")

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    await db.combos.update_one(
        {"id": combo_id},
        {"$set": {"inStock": bool(payload.inStock), "updated_at": now_iso}}
    )
    updated = await db.combos.find_one({"id": combo_id})
    return clean_doc(updated)

@router.delete("/combos/{combo_id}/items", response_model=ComboOut)
async def remove_combo_item(
    combo_id: str,
    item_index: Optional[int] = Query(None, ge=0),
    item_name: Optional[str] = Query(None),
    product_id: Optional[str] = Query(None),
    admin: dict = Depends(get_current_admin),
):
    """Remove an included product/item from an existing combo and sync itemIds, images, and oldPrice."""
    db = get_database()
    existing = await db.combos.find_one({"id": combo_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Combo not found.")

    items = [str(it).strip() for it in (existing.get("items") or []) if str(it).strip()]
    removed_name = None
    matched_prod = None

    if product_id is not None and str(product_id).strip():
        pid_str = str(product_id).strip()
        if pid_str.isdigit():
            matched_prod = await db.products.find_one({"id": int(pid_str)})
        if not matched_prod:
            matched_prod = await db.products.find_one({"id": pid_str})
        if matched_prod:
            target_name = str(matched_prod.get("name") or "").strip().lower()
            for idx, cur in enumerate(items):
                if cur.lower() == target_name:
                    removed_name = items.pop(idx)
                    break

    if removed_name is None and item_index is not None:
        if item_index >= len(items):
            raise HTTPException(status_code=400, detail=f"Item index {item_index} is out of range for this combo.")
        removed_name = items.pop(item_index)
    elif removed_name is None and item_name is not None and item_name.strip():
        target = item_name.strip().lower()
        for idx, cur in enumerate(items):
            if cur.lower() == target:
                removed_name = items.pop(idx)
                break
        if removed_name is None:
            raise HTTPException(status_code=404, detail=f"Item '{item_name.strip()}' not found in combo.")
    elif removed_name is None:
        raise HTTPException(status_code=400, detail="Provide item_index, item_name, or product_id to remove.")

    if not matched_prod and removed_name:
        matched_prod = await db.products.find_one(
            {"name": {"$regex": f"^\\s*{re.escape(removed_name)}\\s*$", "$options": "i"}}
        )

    new_item_ids = await _resolve_combo_item_ids(db, items)
    images = [str(im).strip() for im in (existing.get("images") or []) if im and str(im).strip()]
    new_old_price = float(existing.get("oldPrice") or 0.0)

    if matched_prod:
        prod_price = float(matched_prod.get("price") or 0.0)
        if new_old_price > 0 and prod_price > 0:
            new_old_price = max(0.0, new_old_price - prod_price)

        candidate_imgs = []
        if matched_prod.get("img"):
            candidate_imgs.append(str(matched_prod["img"]).strip())
        for im in (matched_prod.get("images") or []):
            if im and str(im).strip():
                candidate_imgs.append(str(im).strip())
        for c_img in candidate_imgs:
            if c_img in images:
                images.remove(c_img)
                break

    cur_img = str(existing.get("img") or "").strip()
    if images:
        new_img = cur_img if cur_img in images else images[0]
    else:
        new_img = "product_flower_necklace.jpg"
        images = [new_img]

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    await db.combos.update_one(
        {"id": combo_id},
        {
            "$set": {
                "items": items,
                "itemIds": new_item_ids,
                "images": images,
                "img": new_img,
                "oldPrice": new_old_price,
                "updated_at": now_iso,
            }
        },
    )
    updated = await db.combos.find_one({"id": combo_id})
    return clean_doc(updated)


@router.delete("/combos/{combo_id}")
async def delete_combo(combo_id: str, admin: dict = Depends(get_current_admin)):
    db = get_database()
    existing = await db.combos.find_one({"id": combo_id})
    if not existing:
        raise HTTPException(status_code=404, detail="Combo not found.")

    await db.combos.delete_one({"id": combo_id})
    return {"success": True, "message": f"Combo {combo_id} deleted."}
