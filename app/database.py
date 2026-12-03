import os
import re
import datetime
import logging
from typing import Optional, Dict, Any, List
import bcrypt
from app.config import MONGODB_URI, MONGODB_DB, UPLOAD_DIR, IS_PRODUCTION
from app.seed_data import (
    DEFAULT_PRODUCTS,
    DEFAULT_CATEGORIES,
    DEFAULT_REVIEWS,
    DEFAULT_OFFERS,
    DEFAULT_HOMEPAGE,
    DEFAULT_ORDERS,
    DEFAULT_SETTINGS,
    DEFAULT_NAVIGATION,
    DEFAULT_PAGES
)

logger = logging.getLogger("dazzle.database")

def _sanitize_error(msg: Any) -> str:
    """Mask any MongoDB credentials or sensitive URI patterns from messages."""
    return re.sub(r'mongodb(?:\+srv)?://[^@\s]+@', 'mongodb+srv://***:***@', str(msg))

from app.security import get_password_hash

def hash_password(password: str) -> str:
    return get_password_hash(password)

SENSITIVE_DOC_KEYS = {
    "_id", "password_hash", "two_factor", "two_factor_pending",
    "otp_verifier", "signup_token_hash", "reset_token_hash",
    "recovery_codes", "hashed_recovery_codes"
}

def clean_doc(doc: Any) -> Any:
    """
    Recursively sanitize dictionaries and lists, stripping all sensitive internal keys
    (e.g., _id, password_hash, two_factor, otp_verifier, token hashes) from every nesting level,
    while strictly preserving all legitimate public fields.
    """
    if doc is None:
        return None

    if isinstance(doc, dict):
        cleaned = {}
        for k, v in doc.items():
            if k in SENSITIVE_DOC_KEYS:
                continue
            cleaned[k] = clean_doc(v)
        return cleaned

    if isinstance(doc, list):
        return [clean_doc(item) for item in doc]

    if isinstance(doc, tuple):
        return tuple(clean_doc(item) for item in doc)

    return doc

def clean_docs(docs: Any) -> List[Any]:
    """Recursively clean a collection or list of documents."""
    if not docs:
        return []
    if isinstance(docs, list):
        return [clean_doc(d) for d in docs if d is not None]
    return clean_doc(docs)

class DatabaseManager:
    def __init__(self):
        self.client = None
        self.db = None
        self.is_connected = False
        self.is_mock = False
        self.connection_error = None

    async def connect(self):
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        if MONGODB_URI:
            print("MongoDB configuration detected")
            logger.info("MongoDB configuration detected")
            print(f"MongoDB database: {MONGODB_DB}")
            logger.info(f"MongoDB database: {MONGODB_DB}")
            try:
                from motor.motor_asyncio import AsyncIOMotorClient
                self.client = AsyncIOMotorClient(
                    MONGODB_URI,
                    serverSelectionTimeoutMS=5000,
                    connectTimeoutMS=5000,
                    socketTimeoutMS=10000,
                    maxPoolSize=50,
                    minPoolSize=5
                )
                self.db = self.client[MONGODB_DB]
                await self.client.admin.command("ping")
                self.is_connected = True
                self.is_mock = False
                self.connection_error = None
                print("MongoDB connection successful")
                logger.info("MongoDB connection successful")
            except Exception as e:
                self.is_connected = False
                safe_err = _sanitize_error(e)
                self.connection_error = safe_err
                print(f"MongoDB connection failed: {safe_err}")
                logger.error(f"MongoDB connection failed: {safe_err}")
                if IS_PRODUCTION:
                    raise RuntimeError(f"CRITICAL PRODUCTION FAILURE: Could not connect to MongoDB database: {safe_err}")
        else:
            if IS_PRODUCTION:
                raise RuntimeError(
                    "CRITICAL PRODUCTION CONFIGURATION ERROR: MONGODB_URI is required in production. "
                    "Silent in-memory mock database fallback is strictly prohibited in production."
                )
            print("MongoDB configuration detected: None (URI not provided - using development mock)")
            logger.warning("MongoDB configuration detected: None (URI not provided - using development mock)")
            print(f"MongoDB database: {MONGODB_DB}")
            logger.info(f"MongoDB database: {MONGODB_DB}")
            from mongomock_motor import AsyncMongoMockClient
            self.client = AsyncMongoMockClient()
            self.db = self.client[MONGODB_DB]
            self.is_connected = False
            self.is_mock = True
            self.connection_error = "MONGODB_URI not provided"
            print("MongoDB connection failed: MONGODB_URI not provided")
            logger.warning("MongoDB connection failed: MONGODB_URI not provided")

        if self.is_connected or self.is_mock:
            try:
                await self._create_indexes()
                await self._seed_defaults_if_needed()
                await self._backfill_order_customer_email()
                await self.sync_category_counts()
            except Exception as e:
                logger.warning(f"Initial index/seed skipped: {_sanitize_error(e)}")

    async def close(self):
        if self.client:
            self.client.close()
            self.is_connected = False
            logger.info("MongoDB client connection pool closed.")

    async def check_health(self) -> Dict[str, Any]:
        if not self.client and MONGODB_URI:
            try:
                from motor.motor_asyncio import AsyncIOMotorClient
                self.client = AsyncIOMotorClient(
                    MONGODB_URI,
                    serverSelectionTimeoutMS=5000,
                    connectTimeoutMS=5000,
                    socketTimeoutMS=10000,
                    maxPoolSize=50,
                    minPoolSize=5
                )
                self.db = self.client[MONGODB_DB]
            except Exception as e:
                self.is_connected = False
                return {
                    "status": "disconnected",
                    "connected": False,
                    "database": MONGODB_DB,
                    "error": _sanitize_error(e)
                }

        if not self.client or self.is_mock:
            return {
                "status": "disconnected",
                "connected": False,
                "database": MONGODB_DB,
                "error": self.connection_error or "MongoDB not configured"
            }

        try:
            await self.client.admin.command("ping")
            self.is_connected = True
            return {
                "status": "connected",
                "connected": True,
                "database": MONGODB_DB
            }
        except Exception as e:
            self.is_connected = False
            return {
                "status": "disconnected",
                "connected": False,
                "database": MONGODB_DB,
                "error": _sanitize_error(e)
            }

    def get_db(self):
        if self.db is None:
            if MONGODB_URI:
                from motor.motor_asyncio import AsyncIOMotorClient
                self.client = AsyncIOMotorClient(
                    MONGODB_URI,
                    serverSelectionTimeoutMS=5000,
                    connectTimeoutMS=5000,
                    socketTimeoutMS=10000,
                    maxPoolSize=50,
                    minPoolSize=5
                )
                self.db = self.client[MONGODB_DB]
            else:
                if IS_PRODUCTION:
                    raise RuntimeError("CRITICAL PRODUCTION CONFIGURATION ERROR: MONGODB_URI is required in production.")
                from mongomock_motor import AsyncMongoMockClient
                self.client = AsyncMongoMockClient()
                self.db = self.client[MONGODB_DB]
                self.is_connected = True
                self.is_mock = True
        return self.db

    async def _create_indexes(self):
        try:
            await self.db.admins.create_index("username", unique=True)
            await self.db.admins.create_index("email", unique=True)
            await self.db.products.create_index("id", unique=True)
            await self.db.products.create_index("category")
            await self.db.categories.create_index("id", unique=True)
            await self.db.orders.create_index("id", unique=True)
            await self.db.orders.create_index("razorpay_order_id")
            await self.db.orders.create_index("razorpay_payment_id")
            # Indexes for customer order listing queries (GET /api/customer/orders)
            await self.db.orders.create_index([("customer_email", 1), ("created_at", -1)])
            await self.db.orders.create_index([("customer_id", 1), ("created_at", -1)])
            await self.db.orders.create_index([("email", 1), ("created_at", -1)])
            await self.db.processed_webhooks.create_index("event_id", unique=True)
            await self.db.reviews.create_index("id", unique=True)
            await self.db.coupons.create_index("code", unique=True)
            await self.db.combos.create_index("id", unique=True)
            await self.db.media.create_index("filename", unique=True)

            # Customer accounts & authentication indexes
            await self.db.customers.create_index("email", unique=True)
            await self.db.customers.create_index("id", unique=True)
            await self.db.customer_signups.create_index("email", unique=True)
            await self.db.customer_signups.create_index("expires_at", expireAfterSeconds=0)
            await self.db.password_resets.create_index("email")
            await self.db.password_resets.create_index("expires_at", expireAfterSeconds=0)
            await self.db.customer_login_attempts.create_index("email")
            await self.db.customer_login_attempts.create_index("expires_at", expireAfterSeconds=0)
            await self.db.rate_limits.create_index("key", unique=True)
            await self.db.rate_limits.create_index("expires_at", expireAfterSeconds=0)
        except Exception as e:
            logger.warning(f"Index creation notice: {e}")

    async def _seed_defaults_if_needed(self):
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # 1. Admins: Only provision if explicitly configured via environment variables
        # and no administrator accounts exist yet. Never use hardcoded passwords.
        if await self.db.admins.count_documents({}) == 0:
            init_username = os.getenv("INITIAL_ADMIN_USERNAME", "").strip()
            init_password = os.getenv("INITIAL_ADMIN_PASSWORD", "").strip()
            init_email = os.getenv("INITIAL_ADMIN_EMAIL", "").strip()
            init_name = os.getenv("INITIAL_ADMIN_NAME", "").strip() or init_username

            if init_username and init_password:
                if len(init_password) < 8:
                    logger.error("INITIAL_ADMIN_PASSWORD must be at least 8 characters. Admin provisioning skipped.")
                else:
                    admin_doc = {
                        "username": init_username.lower(),
                        "email": init_email.lower() if init_email else f"{init_username.lower()}@dazzlebydua.com",
                        "password_hash": hash_password(init_password),
                        "name": init_name,
                        "role": "Master Administrator",
                        "token_version": 1,
                        "created_at": now_iso
                    }
                    await self.db.admins.insert_one(admin_doc)
                    logger.info(f"Initial administrator '{init_username}' provisioned from environment variables.")
            else:
                logger.info("No administrator accounts configured. Use 'python create_admin.py' to provision an admin account.")

        # 2. Products
        if await self.db.products.count_documents({}) == 0:
            for p in DEFAULT_PRODUCTS:
                doc = {
                    "id": p["id"],
                    "name": p["name"],
                    "price": float(p["price"]),
                    "oldPrice": float(p["oldPrice"]) if p.get("oldPrice") is not None else None,
                    "category": p["category"],
                    "rating": float(p.get("rating", 5.0)),
                    "reviews": int(p.get("reviews", 0)),
                    "img": p.get("img"),
                    "badges": list(p.get("badges", [])),
                    "inStock": bool(p.get("inStock", True)),
                    "sku": p.get("sku"),
                    "material": p.get("material"),
                    "dimensions": p.get("dimensions"),
                    "description": p.get("description"),
                    "variants": list(p.get("variants", [])),
                    "colorVariants": list(p.get("colorVariants", [])),
                    "images": list(p.get("images", [])),
                    "created_at": now_iso,
                    "updated_at": now_iso
                }
                await self.db.products.insert_one(doc)

        # 3. Categories
        if await self.db.categories.count_documents({}) == 0:
            for c in DEFAULT_CATEGORIES:
                await self.db.categories.insert_one({
                    "id": c["id"],
                    "name": c["name"],
                    "count": int(c.get("count", 0)),
                    "img": c.get("img"),
                    "desc": c.get("desc")
                })

        # 4. Reviews
        if await self.db.reviews.count_documents({}) == 0:
            for r in DEFAULT_REVIEWS:
                await self.db.reviews.insert_one({
                    "id": int(r["id"]),
                    "name": r["name"],
                    "rating": int(r.get("rating", 5)),
                    "text": r.get("text", ""),
                    "date": r.get("date", ""),
                    "verified": bool(r.get("verified", True)),
                    "approved": bool(r.get("approved", True)),
                    "product": r.get("product", "General"),
                    "created_at": now_iso
                })

        # 5. Offers (Coupons & Combos)
        if await self.db.coupons.count_documents({}) == 0:
            for cp in DEFAULT_OFFERS.get("coupons", []):
                await self.db.coupons.insert_one({
                    "id": cp["id"],
                    "code": cp["code"].upper(),
                    "title": cp["title"],
                    "discount": float(cp["discount"]),
                    "type": cp.get("type", "percent"),
                    "minOrder": float(cp.get("minOrder", 0)),
                    "expiry": cp.get("expiry", "2026-12-31"),
                    "desc": cp.get("desc"),
                    "badge": cp.get("badge"),
                    "active": bool(cp.get("active", True))
                })
        else:
            # Ensure FREEDEL coupon exists in populated database
            freedel_cp = await self.db.coupons.find_one({"code": "FREEDEL"})
            if not freedel_cp:
                await self.db.coupons.insert_one({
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

        if await self.db.combos.count_documents({}) == 0:
            for cb in DEFAULT_OFFERS.get("combos", []):
                combo_images = list(cb.get("images", []))
                await self.db.combos.insert_one({
                    "id": cb["id"],
                    "name": cb["name"],
                    "discount": cb.get("discount", ""),
                    "price": float(cb["price"]),
                    "oldPrice": float(cb.get("oldPrice") or 0),
                    "img": cb.get("img") or (combo_images[0] if combo_images else "product_flower_necklace.jpg"),
                    "category": cb.get("category") or "combos",
                    "sku": cb.get("sku") or f"DBD-{str(cb['id']).upper()}",
                    "inStock": bool(cb.get("inStock", True)),
                    "stock": cb.get("stock"),
                    "badges": list(cb.get("badges", ["combo", "offer"])),
                    "description": cb.get("description"),
                    "items": list(cb.get("items", [])),
                    "itemIds": list(cb.get("itemIds", [])),
                    "images": combo_images,
                    "rating": float(cb.get("rating", 0.0)),
                    "reviews": int(cb.get("reviews", 0)),
                    "created_at": now_iso,
                    "updated_at": now_iso
                })

        # 6. Orders
        if await self.db.orders.count_documents({}) == 0:
            for o in DEFAULT_ORDERS:
                await self.db.orders.insert_one({
                    "id": o["id"],
                    "customer": o["customer"],
                    "email": o["email"],
                    "phone": o.get("phone", ""),
                    "date": o.get("date", ""),
                    "total": float(o["total"]),
                    "status": o.get("status", "Processing"),
                    "paymentMethod": o.get("paymentMethod", "Cash on Delivery"),
                    "address": o.get("address", ""),
                    "items": list(o.get("items", [])),
                    "created_at": now_iso,
                    "updated_at": now_iso
                })

        # 7. Homepage Sections
        if await self.db.homepage.count_documents({}) == 0:
            for sec_k, sec_v in DEFAULT_HOMEPAGE.items():
                await self.db.homepage.update_one(
                    {"section_key": sec_k},
                    {"$set": {"section_key": sec_k, "data": sec_v}},
                    upsert=True
                )

        # 8. Settings
        if await self.db.settings.count_documents({"key": "main"}) == 0:
            await self.db.settings.update_one(
                {"key": "main"},
                {"$set": {"key": "main", "data": DEFAULT_SETTINGS}},
                upsert=True
            )

        # 9. Navigation
        if await self.db.navigation.count_documents({"key": "main"}) == 0:
            await self.db.navigation.update_one(
                {"key": "main"},
                {"$set": {"key": "main", "data": DEFAULT_NAVIGATION}},
                upsert=True
            )

        # 10. Pages
        if await self.db.pages.count_documents({"key": "main"}) == 0:
            await self.db.pages.update_one(
                {"key": "main"},
                {"$set": {"key": "main", "data": DEFAULT_PAGES}},
                upsert=True
            )

        # 11. Media
        if await self.db.media.count_documents({}) == 0:
            initial_media = [
                {"filename": "product_flower_necklace.jpg", "title": "Flower Pendant Necklace", "type": "Product Hero"},
                {"filename": "product_pearl_earrings.jpg", "title": "Pearl Drop Earrings", "type": "Product"},
                {"filename": "product_bracelet.jpg", "title": "Delicate Chain Bracelet", "type": "Product"},
                {"filename": "product_ring.jpg", "title": "Minimal Diamond Ring", "type": "Product"},
                {"filename": "hero_necklace.jpg", "title": "Luxury Model Hero", "type": "Hero Banner"},
                {"filename": "featured_collection.jpg", "title": "Grace Collection Banner", "type": "Collection Banner"},
                {"filename": "marble_bg.jpg", "title": "Luxury Marble Texture", "type": "Background"}
            ]
            for m in initial_media:
                fpath = UPLOAD_DIR / m["filename"]
                fsize = fpath.stat().st_size if fpath.exists() else 0
                await self.db.media.insert_one({
                    "filename": m["filename"],
                    "title": m["title"],
                    "type": m["type"],
                    "url": f"/uploads/{m['filename']}",
                    "size": fsize,
                    "mime_type": "image/jpeg",
                    "created_at": now_iso
                })

    async def _backfill_order_customer_email(self):
        """
        One-time migration: for any orders that have an 'email' field but are
        missing 'customer_email', copy email -> customer_email so they appear
        in the customer's My Orders list.
        This is safe to run repeatedly — it only touches documents that need fixing.
        """
        try:
            result = await self.db.orders.update_many(
                {
                    "email": {"$exists": True, "$ne": "", "$ne": None},
                    "$or": [
                        {"customer_email": {"$exists": False}},
                        {"customer_email": ""},
                        {"customer_email": None}
                    ]
                },
                [
                    {"$set": {"customer_email": {"$toLower": {"$trim": {"input": "$email"}}}}}
                ]
            )
            if result.modified_count:
                logger.info(f"Backfilled customer_email on {result.modified_count} existing orders.")
        except Exception as e:
            logger.warning(f"Order customer_email backfill notice: {_sanitize_error(e)}")

    async def sync_category_counts(self):
        """Recalculates product count for each category"""
        cats = await self.db.categories.find({}).to_list(length=500)
        for c in cats:
            cat_id = str(c["id"])
            cnt = await self.db.products.count_documents({"category": {"$regex": f"^{re.escape(cat_id)}$", "$options": "i"}})
            await self.db.categories.update_one({"id": c["id"]}, {"$set": {"count": cnt}})

# Singleton manager
db_manager = DatabaseManager()

def get_database():
    return db_manager.get_db()

async def init_db():
    await db_manager.connect()

async def close_db():
    await db_manager.close()

async def check_db_health():
    return await db_manager.check_health()

async def sync_category_counts():
    await db_manager.sync_category_counts()

# ========================================================
# Backup / Restore / Reset operations on MongoDB
# ========================================================
async def export_all_data() -> Dict[str, Any]:
    db = get_database()
    prods = clean_docs(await db.products.find({}).sort("id", -1).to_list(length=10000))
    cats = clean_docs(await db.categories.find({}).to_list(length=500))
    revs = clean_docs(await db.reviews.find({}).sort("id", -1).to_list(length=10000))
    coupons = clean_docs(await db.coupons.find({}).to_list(length=500))
    combos = clean_docs(await db.combos.find({}).to_list(length=500))
    orders = clean_docs(await db.orders.find({}).sort("created_at", -1).to_list(length=10000))

    hp_docs = await db.homepage.find({}).to_list(length=100)
    homepage = {doc["section_key"]: doc["data"] for doc in hp_docs if "section_key" in doc and "data" in doc}

    set_doc = await db.settings.find_one({"key": "main"})
    settings = set_doc["data"] if set_doc and "data" in set_doc else DEFAULT_SETTINGS

    nav_doc = await db.navigation.find_one({"key": "main"})
    navigation = nav_doc["data"] if nav_doc and "data" in nav_doc else DEFAULT_NAVIGATION

    return {
        "products": prods,
        "categories": cats,
        "reviews": revs,
        "offers": {"coupons": coupons, "combos": combos},
        "homepage": homepage,
        "orders": orders,
        "settings": settings,
        "navigation": navigation
    }

async def import_all_data(data: Dict[str, Any]) -> bool:
    if not isinstance(data, dict):
        return False
    allowed_top_keys = {"products", "categories", "reviews", "offers", "homepage", "orders", "settings", "navigation"}
    if not any(k in data for k in allowed_top_keys):
        return False

    db = get_database()
    snapshot = await export_all_data()
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    try:
        from app.models.schemas import HomepageConfig, StoreSettings, NavigationConfig, ProductCreate, CategoryCreate

        if "products" in data:
            if not isinstance(data["products"], list):
                raise ValueError("Invalid products list")
            validated_prods = []
            for p in data["products"]:
                if not isinstance(p, dict) or "id" not in p or "name" not in p or "price" not in p:
                    raise ValueError("Invalid product entry in backup")
                validated = ProductCreate(**p).model_dump()
                validated["created_at"] = p.get("created_at") or now_iso
                validated["updated_at"] = now_iso
                validated_prods.append(validated)
            await db.products.delete_many({})
            if validated_prods:
                await db.products.insert_many(validated_prods)

        if "categories" in data:
            if not isinstance(data["categories"], list):
                raise ValueError("Invalid categories list")
            validated_cats = [CategoryCreate(**c).model_dump() for c in data["categories"]]
            await db.categories.delete_many({})
            if validated_cats:
                await db.categories.insert_many(validated_cats)

        if "reviews" in data:
            if not isinstance(data["reviews"], list):
                raise ValueError("Invalid reviews list")
            validated_revs = []
            for r in data["reviews"]:
                if not isinstance(r, dict) or "id" not in r or "name" not in r:
                    raise ValueError("Invalid review entry")
                validated_revs.append({
                    "id": int(r["id"]),
                    "name": str(r["name"]),
                    "rating": max(1, min(5, int(r.get("rating", 5)))),
                    "text": str(r.get("text", "")),
                    "date": str(r.get("date", "")),
                    "verified": bool(r.get("verified", True)),
                    "approved": bool(r.get("approved", True)),
                    "product": str(r.get("product", "General")),
                    "product_id": r.get("product_id"),
                    "created_at": r.get("created_at") or now_iso
                })
            await db.reviews.delete_many({})
            if validated_revs:
                await db.reviews.insert_many(validated_revs)

        if "offers" in data:
            if not isinstance(data["offers"], dict):
                raise ValueError("Invalid offers object")
            if "coupons" in data["offers"]:
                if not isinstance(data["offers"]["coupons"], list):
                    raise ValueError("Invalid coupons list")
                validated_coupons = []
                for cp in data["offers"]["coupons"]:
                    validated_coupons.append({
                        "id": str(cp["id"]),
                        "code": str(cp["code"]).upper(),
                        "title": str(cp["title"]),
                        "discount": float(cp["discount"]),
                        "type": cp.get("type", "percent"),
                        "minOrder": float(cp.get("minOrder", 0)),
                        "maxDiscount": float(cp["maxDiscount"]) if cp.get("maxDiscount") is not None else None,
                        "expiry": cp.get("expiry", "2026-12-31"),
                        "validFrom": cp.get("validFrom"),
                        "usageLimit": int(cp["usageLimit"]) if cp.get("usageLimit") is not None else None,
                        "usedCount": int(cp.get("usedCount", 0) or 0),
                        "applicableCategories": list(cp.get("applicableCategories") or []),
                        "applicableProducts": list(cp.get("applicableProducts") or []),
                        "desc": cp.get("desc"),
                        "badge": cp.get("badge"),
                        "active": bool(cp.get("active", True))
                    })
                await db.coupons.delete_many({})
                if validated_coupons:
                    await db.coupons.insert_many(validated_coupons)
            if "combos" in data["offers"]:
                if not isinstance(data["offers"]["combos"], list):
                    raise ValueError("Invalid combos list")
                validated_combos = []
                for cb in data["offers"]["combos"]:
                    combo_images = list(cb.get("images", []))
                    validated_combos.append({
                        "id": str(cb["id"]),
                        "name": str(cb["name"]),
                        "discount": str(cb.get("discount") or ""),
                        "price": float(cb["price"]),
                        "oldPrice": float(cb.get("oldPrice") or 0),
                        "img": cb.get("img") or (combo_images[0] if combo_images else "product_flower_necklace.jpg"),
                        "category": cb.get("category") or "combos",
                        "sku": cb.get("sku") or f"DBD-{str(cb['id']).upper()}",
                        "inStock": bool(cb.get("inStock", True)),
                        "stock": int(cb["stock"]) if cb.get("stock") is not None else None,
                        "badges": list(cb.get("badges", ["combo", "offer"])),
                        "description": cb.get("description"),
                        "items": list(cb.get("items", [])),
                        "itemIds": list(cb.get("itemIds", [])),
                        "images": combo_images,
                        "rating": float(cb.get("rating", 0.0)),
                        "reviews": int(cb.get("reviews", 0)),
                        "created_at": cb.get("created_at") or now_iso,
                        "updated_at": now_iso
                    })
                await db.combos.delete_many({})
                if validated_combos:
                    await db.combos.insert_many(validated_combos)

        if "homepage" in data:
            if not isinstance(data["homepage"], dict):
                raise ValueError("Invalid homepage object")
            hp_validated = HomepageConfig(**data["homepage"]).model_dump(exclude_none=True)
            await db.homepage.delete_many({})
            for k, v in hp_validated.items():
                await db.homepage.update_one({"section_key": k}, {"$set": {"section_key": k, "data": v}}, upsert=True)

        if "orders" in data:
            if not isinstance(data["orders"], list):
                raise ValueError("Invalid orders list")
            validated_orders = []
            for o in data["orders"]:
                if not isinstance(o, dict) or "id" not in o or "customer" not in o or "email" not in o:
                    raise ValueError("Invalid order entry")
                doc_o = {k: v for k, v in o.items() if k != "_id"}
                doc_o["total"] = float(o["total"])
                doc_o["status"] = o.get("status", "Processing")
                doc_o["paymentMethod"] = o.get("paymentMethod", "Cash on Delivery")
                doc_o["paymentStatus"] = o.get("paymentStatus", "Pending")
                doc_o["created_at"] = o.get("created_at") or now_iso
                doc_o["updated_at"] = now_iso
                validated_orders.append(doc_o)
            await db.orders.delete_many({})
            if validated_orders:
                await db.orders.insert_many(validated_orders)

        if "settings" in data:
            if not isinstance(data["settings"], dict):
                raise ValueError("Invalid settings object")
            settings_clean = StoreSettings(**data["settings"]).model_dump()
            await db.settings.update_one({"key": "main"}, {"$set": {"key": "main", "data": settings_clean}}, upsert=True)

        if "navigation" in data:
            if not isinstance(data["navigation"], dict):
                raise ValueError("Invalid navigation object")
            nav_clean = NavigationConfig(**data["navigation"]).model_dump()
            await db.navigation.update_one({"key": "main"}, {"$set": {"key": "main", "data": nav_clean}}, upsert=True)

        await db_manager.sync_category_counts()
        return True
    except Exception as e:
        logger.error(f"MongoDB import error (rolling back to pre-import snapshot): {_sanitize_error(e)}")
        try:
            # Rollback best-effort to avoid partial wipe
            if snapshot.get("products"):
                await db.products.delete_many({})
                await db.products.insert_many([{k: v for k, v in x.items() if k != "_id"} for x in snapshot["products"]])
            if snapshot.get("categories"):
                await db.categories.delete_many({})
                await db.categories.insert_many([{k: v for k, v in x.items() if k != "_id"} for x in snapshot["categories"]])
            if snapshot.get("orders"):
                await db.orders.delete_many({})
                await db.orders.insert_many([{k: v for k, v in x.items() if k != "_id"} for x in snapshot["orders"]])
        except Exception as rb_err:
            logger.error(f"Rollback notice: {_sanitize_error(rb_err)}")
        return False

async def reset_all_data():
    db = get_database()
    await db.products.delete_many({})
    await db.categories.delete_many({})
    await db.reviews.delete_many({})
    await db.coupons.delete_many({})
    await db.combos.delete_many({})
    await db.orders.delete_many({})
    await db.homepage.delete_many({})
    await db.settings.delete_many({})
    await db.navigation.delete_many({})
    await db.pages.delete_many({})
    await db.media.delete_many({})
    await db.processed_webhooks.delete_many({})
    await db_manager._seed_defaults_if_needed()
    await db_manager.sync_category_counts()

