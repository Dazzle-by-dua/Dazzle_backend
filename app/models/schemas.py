import re
from typing import List, Optional, Any, Dict, Union, Literal
from pydantic import BaseModel, Field, field_validator, model_validator

DANGEROUS_URI_RE = re.compile(r"^\s*(?:javascript|vbscript|data|file)\s*:", re.IGNORECASE)

def validate_safe_url_value(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return s
    # Strip ASCII control characters / whitespace before checking scheme
    compact = re.sub(r"[\x00-\x20]+", "", s)
    if DANGEROUS_URI_RE.match(compact):
        raise ValueError("Unsafe URL scheme is not allowed.")
    return s

# ========================================================
# 1. Product Schemas
# ========================================================
class ColorVariant(BaseModel):
    color: str
    img: str
    images: Optional[List[str]] = Field(default_factory=list)
    sku: Optional[str] = None
    inStock: Optional[bool] = True
    stock: Optional[int] = Field(default=None, ge=0)

class ProductBase(BaseModel):
    name: str
    price: float
    oldPrice: Optional[float] = None
    category: str
    rating: Optional[float] = 0.0
    reviews: Optional[int] = 0
    img: Optional[str] = "product_flower_necklace.jpg"
    badges: Optional[List[str]] = Field(default_factory=list)
    inStock: Optional[bool] = True
    stock: Optional[int] = Field(default=None, ge=0)
    sku: Optional[str] = None
    material: Optional[str] = None
    dimensions: Optional[str] = None
    description: Optional[str] = None
    variants: Optional[List[str]] = Field(default_factory=list)
    images: Optional[List[str]] = Field(default_factory=list)
    colorVariants: Optional[List[ColorVariant]] = Field(default_factory=list)

class ProductCreate(ProductBase):
    id: Optional[int] = None

class ProductUpdate(BaseModel):
    name: Optional[str] = None
    price: Optional[float] = None
    oldPrice: Optional[float] = None
    category: Optional[str] = None
    rating: Optional[float] = None
    reviews: Optional[int] = None
    img: Optional[str] = None
    badges: Optional[List[str]] = None
    inStock: Optional[bool] = None
    stock: Optional[int] = Field(default=None, ge=0)
    sku: Optional[str] = None
    material: Optional[str] = None
    dimensions: Optional[str] = None
    description: Optional[str] = None
    variants: Optional[List[str]] = None
    images: Optional[List[str]] = None
    colorVariants: Optional[List[ColorVariant]] = None

class ProductStockUpdate(BaseModel):
    inStock: bool

class ProductOut(ProductBase):
    id: int

# ========================================================
# 2. Category Schemas
# ========================================================
class CategoryBase(BaseModel):
    name: str
    count: Optional[int] = 0
    img: Optional[str] = None
    desc: Optional[str] = None

class CategoryCreate(CategoryBase):
    id: str

class CategoryUpdate(BaseModel):
    name: Optional[str] = None
    count: Optional[int] = None
    img: Optional[str] = None
    desc: Optional[str] = None

class CategoryOut(CategoryBase):
    id: str

# ========================================================
# 3. Review Schemas
# ========================================================
class ReviewBase(BaseModel):
    name: str
    rating: int = 5
    text: str
    date: Optional[str] = None
    verified: Optional[bool] = True
    approved: Optional[bool] = False
    product: Optional[str] = "General"
    product_id: Optional[Union[int, str]] = None
    customer_id: Optional[str] = None
    customer_email: Optional[str] = None
    order_id: Optional[str] = None

class ReviewCreate(BaseModel):
    id: Optional[int] = None
    name: Optional[str] = None
    rating: int = 5
    text: str
    date: Optional[str] = None
    verified: Optional[bool] = None
    approved: Optional[bool] = None
    product: Optional[str] = None
    product_id: Optional[Union[int, str]] = None
    order_id: Optional[str] = None

class ReviewUpdate(BaseModel):
    id: Optional[int] = None
    name: Optional[str] = None
    rating: Optional[int] = None
    text: Optional[str] = None
    date: Optional[str] = None
    verified: Optional[bool] = None
    approved: Optional[bool] = None
    product: Optional[str] = None
    product_id: Optional[Union[int, str]] = None
    customer_id: Optional[str] = None
    customer_email: Optional[str] = None

class ReviewStatusUpdate(BaseModel):
    approved: bool

class ReviewOut(ReviewBase):
    id: int
    created_at: Optional[str] = None

class PublicReviewOut(BaseModel):
    id: int
    name: str
    rating: int = 5
    text: str
    date: Optional[str] = None
    verified: Optional[bool] = True
    approved: Optional[bool] = False
    product: Optional[str] = "General"
    product_id: Optional[Union[int, str]] = None
    created_at: Optional[str] = None

class ReviewEligibilityResponse(BaseModel):
    eligible: bool
    can_review: bool
    can_edit: bool = False
    reason: str  # "eligible", "login_required", "not_purchased", "already_reviewed", "product_not_found"
    message: str
    customer_name: Optional[str] = None
    customer_email: Optional[str] = None
    product_id: Optional[Union[int, str]] = None
    product_name: Optional[str] = None
    existing_review: Optional[Dict[str, Any]] = None

# ========================================================
# 4. Offers & Combos Schemas
# ========================================================
class CouponBase(BaseModel):
    code: str
    title: str
    discount: float
    type: str = "percent"  # 'percent', 'fixed', 'free_shipping', 'free_delivery'
    minOrder: Optional[float] = 0
    maxDiscount: Optional[float] = None
    expiry: Optional[str] = "2026-12-31"
    validFrom: Optional[str] = None
    usageLimit: Optional[int] = None
    usedCount: Optional[int] = 0
    applicableCategories: Optional[List[str]] = None
    applicableProducts: Optional[List[Union[int, str]]] = None
    desc: Optional[str] = None
    badge: Optional[str] = None
    active: Optional[bool] = True

class CouponCreate(CouponBase):
    id: Optional[str] = None

    @field_validator("discount")
    @classmethod
    def validate_discount(cls, v: float) -> float:
        if v < 0:
            raise ValueError("Discount cannot be negative.")
        return v

    @field_validator("minOrder")
    @classmethod
    def validate_min_order(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and v < 0:
            raise ValueError("Minimum order cannot be negative.")
        return v

    @field_validator("usageLimit")
    @classmethod
    def validate_usage_limit(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v < 1:
            raise ValueError("Usage limit must be at least 1.")
        return v

    @model_validator(mode="after")
    def validate_percent_cap(self):
        if self.type == "percent" and self.discount > 100:
            raise ValueError("Percentage discount cannot exceed 100%.")
        return self

class CouponUpdate(BaseModel):
    code: Optional[str] = None
    title: Optional[str] = None
    discount: Optional[float] = None
    type: Optional[str] = None
    minOrder: Optional[float] = None
    maxDiscount: Optional[float] = None
    expiry: Optional[str] = None
    validFrom: Optional[str] = None
    usageLimit: Optional[int] = None
    usedCount: Optional[int] = None
    applicableCategories: Optional[List[str]] = None
    applicableProducts: Optional[List[Union[int, str]]] = None
    desc: Optional[str] = None
    badge: Optional[str] = None
    active: Optional[bool] = None

    @field_validator("discount")
    @classmethod
    def validate_discount(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and v < 0:
            raise ValueError("Discount cannot be negative.")
        return v

    @field_validator("minOrder")
    @classmethod
    def validate_min_order(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and v < 0:
            raise ValueError("Minimum order cannot be negative.")
        return v

    @field_validator("usageLimit")
    @classmethod
    def validate_usage_limit(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v < 1:
            raise ValueError("Usage limit must be at least 1.")
        return v

    @model_validator(mode="after")
    def validate_percent_cap(self):
        if self.type == "percent" and self.discount is not None and self.discount > 100:
            raise ValueError("Percentage discount cannot exceed 100%.")
        return self

class CouponOut(CouponBase):
    id: str

class ComboBase(BaseModel):
    name: str
    discount: Optional[str] = ""
    price: float
    oldPrice: Optional[float] = 0.0
    items: List[str] = Field(default_factory=list)
    images: List[str] = Field(default_factory=list)
    img: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = "combos"
    sku: Optional[str] = None
    inStock: Optional[bool] = True
    stock: Optional[int] = Field(default=None, ge=0)
    badges: Optional[List[str]] = Field(default_factory=lambda: ["combo", "offer"])
    itemIds: Optional[List[Union[int, str]]] = Field(default_factory=list)
    rating: Optional[float] = 0.0
    reviews: Optional[int] = 0

    @field_validator("img")
    @classmethod
    def validate_combo_img(cls, v: Optional[str]) -> Optional[str]:
        return validate_safe_url_value(v)

    @field_validator("images")
    @classmethod
    def validate_combo_images(cls, v: List[str]) -> List[str]:
        return [validate_safe_url_value(im) or "" for im in (v or []) if im is not None]

class ComboCreate(ComboBase):
    id: Optional[str] = None

    @field_validator("price")
    @classmethod
    def validate_price(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("Combo selling price must be greater than zero.")
        return v

    @field_validator("oldPrice")
    @classmethod
    def validate_old_price(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and v < 0:
            raise ValueError("Original price cannot be negative.")
        return v

class ComboUpdate(BaseModel):
    name: Optional[str] = None
    discount: Optional[str] = None
    price: Optional[float] = None
    oldPrice: Optional[float] = None
    items: Optional[List[str]] = None
    images: Optional[List[str]] = None
    img: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    sku: Optional[str] = None
    inStock: Optional[bool] = None
    stock: Optional[int] = Field(default=None, ge=0)
    badges: Optional[List[str]] = None
    itemIds: Optional[List[Union[int, str]]] = None
    rating: Optional[float] = None
    reviews: Optional[int] = None

    @field_validator("price")
    @classmethod
    def validate_price(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and v <= 0:
            raise ValueError("Combo selling price must be greater than zero.")
        return v

    @field_validator("oldPrice")
    @classmethod
    def validate_old_price(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and v < 0:
            raise ValueError("Original price cannot be negative.")
        return v

    @field_validator("img")
    @classmethod
    def validate_combo_img(cls, v: Optional[str]) -> Optional[str]:
        return validate_safe_url_value(v)

    @field_validator("images")
    @classmethod
    def validate_combo_images(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        if v is None:
            return None
        return [validate_safe_url_value(im) or "" for im in v if im is not None]

class ComboOut(ComboBase):
    id: str

class ComboStockUpdate(BaseModel):
    inStock: bool

class OffersOut(BaseModel):
    coupons: List[CouponOut]
    combos: List[ComboOut]

class ValidateCouponRequest(BaseModel):
    code: str
    orderTotal: float
    deliveryFee: Optional[float] = None
    city: Optional[str] = None
    state: Optional[str] = None
    address: Optional[str] = None
    items: Optional[List[dict]] = None

class ValidateCouponResponse(BaseModel):
    valid: bool
    message: str
    discountAmount: float = 0.0
    deliveryDiscount: float = 0.0
    discountType: Optional[str] = None
    freeShipping: bool = False
    maxDiscount: Optional[float] = None
    coupon: Optional[CouponOut] = None

# ========================================================
# ========================================================
# 5. Delivery Charge Schemas
# ========================================================
class DeliveryChargeRequest(BaseModel):
    city: Optional[str] = None
    state: Optional[str] = None
    address: Optional[str] = None

class DeliveryChargeResponse(BaseModel):
    delivery_fee: float
    rate_type: str
    city: str
    state: str
    description: str


# ========================================================
# 6. Order Schemas
# ========================================================
class OrderItem(BaseModel):
    id: Union[int, str]
    name: Optional[str] = "Jewellery Item"
    price: Optional[float] = 0.0
    qty: int = 1
    variant: Optional[str] = None
    img: Optional[str] = None
    category: Optional[str] = None
    isCombo: Optional[bool] = None
    comboItems: Optional[List[str]] = None
    oldPrice: Optional[float] = None
    discount: Optional[str] = None


class OrderCreate(BaseModel):
    id: Optional[str] = None
    customer: str
    email: str
    phone: Optional[str] = None
    date: Optional[str] = None
    total: float
    status: Optional[str] = "Processing"
    paymentMethod: Optional[str] = None
    paymentStatus: Optional[str] = "Pending"
    address: Optional[str] = None
    landmark: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    postal_code: Optional[str] = None
    delivery_fee: Optional[float] = None
    shipping_fee: Optional[float] = None
    items: List[OrderItem] = Field(default_factory=list)
    razorpay_order_id: Optional[str] = None
    razorpay_payment_id: Optional[str] = None
    razorpay_signature: Optional[str] = None
    currency: Optional[str] = "INR"
    paid_at: Optional[str] = None
    notes: Optional[str] = None
    coupon_code: Optional[str] = None

class OrderStatusUpdate(BaseModel):
    status: Literal["Processing", "Packed", "Shipped", "Out for Delivery", "Delivered", "Cancelled"]
    paymentStatus: Optional[Literal["Pending", "Paid", "Failed", "Refunded"]] = None

class OrderOut(BaseModel):
    id: str
    customer: str
    email: str
    phone: Optional[str] = None
    date: Optional[str] = ""
    total: float
    subtotal: Optional[float] = None
    discount: Optional[float] = None
    shipping_fee: Optional[float] = None
    delivery_fee: Optional[float] = None
    original_delivery_charge: Optional[float] = None
    final_delivery_charge: Optional[float] = None
    delivery_discount: Optional[float] = None
    coupon_code: Optional[str] = None
    delivery_location_type: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    postal_code: Optional[str] = None
    status: str
    paymentMethod: str
    paymentStatus: Optional[str] = "Pending"
    address: Optional[str] = None
    landmark: Optional[str] = None
    items: List[OrderItem] = Field(default_factory=list)
    razorpay_order_id: Optional[str] = None
    razorpay_payment_id: Optional[str] = None
    currency: Optional[str] = "INR"
    paid_at: Optional[str] = None
    notes: Optional[str] = None
    # Customer linkage fields — required for My Orders queries
    customer_id: Optional[str] = None
    customer_email: Optional[str] = None
    is_guest: Optional[bool] = None
    created_at: Optional[str] = None

class RazorpayOrderCreateRequest(BaseModel):
    items: List[OrderItem]
    customer: str
    email: str
    phone: Optional[str] = None
    address: Optional[str] = None
    landmark: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    postal_code: Optional[str] = None
    delivery_fee: Optional[float] = None
    notes: Optional[str] = None
    coupon_code: Optional[str] = None
    paymentMethod: Optional[str] = None

class RazorpayPaymentVerifyRequest(BaseModel):
    order_id: Optional[str] = None
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str

class RazorpayPaymentFailedRequest(BaseModel):
    order_id: Optional[str] = None
    razorpay_order_id: Optional[str] = None
    razorpay_payment_id: Optional[str] = None
    error_code: Optional[str] = None
    error_description: Optional[str] = None
    error_reason: Optional[str] = None

    @model_validator(mode="after")
    def validate_order_identifier(self):
        has_order_id = bool(self.order_id and str(self.order_id).strip())
        has_rzp_order_id = bool(self.razorpay_order_id and str(self.razorpay_order_id).strip())
        if not has_order_id and not has_rzp_order_id:
            raise ValueError("Either order_id or razorpay_order_id is required.")
        return self

# ========================================================
# 6. Customer Schemas
# ========================================================
class CustomerOut(BaseModel):
    email: str
    customer: str
    phone: Optional[str] = None
    address: Optional[str] = None
    totalOrders: int = 0
    totalSpent: float = 0.0
    lastOrderDate: Optional[str] = None

# ========================================================
# 7. Homepage 9 Sections Schemas
# ========================================================
class AnnouncementSection(BaseModel):
    enabled: bool = True
    text: Optional[str] = None
    linkText: Optional[str] = None
    linkUrl: Optional[str] = None

    @field_validator("linkUrl")
    @classmethod
    def check_url(cls, v: Optional[str]) -> Optional[str]:
        return validate_safe_url_value(v)

class HeroSection(BaseModel):
    enabled: bool = True
    tag: Optional[str] = None
    title: Optional[str] = None
    desc: Optional[str] = None
    btn1Text: Optional[str] = None
    btn1Url: Optional[str] = None
    btn2Text: Optional[str] = None
    btn2Url: Optional[str] = None
    bgImg: Optional[str] = None

    @field_validator("btn1Url", "btn2Url", "bgImg")
    @classmethod
    def check_urls(cls, v: Optional[str]) -> Optional[str]:
        return validate_safe_url_value(v)

class CategoriesSection(BaseModel):
    enabled: bool = True
    tag: Optional[str] = None
    title: Optional[str] = None

class NewArrivalsSection(BaseModel):
    enabled: bool = True
    tag: Optional[str] = None
    title: Optional[str] = None
    count: Optional[int] = 4

class FeaturedSection(BaseModel):
    enabled: bool = True
    tag: Optional[str] = None
    title: Optional[str] = None
    desc: Optional[str] = None
    img: Optional[str] = None
    btnText: Optional[str] = None
    btnUrl: Optional[str] = None

    @field_validator("img", "btnUrl")
    @classmethod
    def check_urls(cls, v: Optional[str]) -> Optional[str]:
        return validate_safe_url_value(v)
    stat1Num: Optional[str] = None
    stat1Label: Optional[str] = None
    stat2Num: Optional[str] = None
    stat2Label: Optional[str] = None
    stat3Num: Optional[str] = None
    stat3Label: Optional[str] = None

class WhyChooseUsItem(BaseModel):
    icon: str
    title: str
    desc: str

class WhyChooseUsSection(BaseModel):
    enabled: bool = True
    tag: Optional[str] = None
    title: Optional[str] = None
    subtitle: Optional[str] = None
    items: List[WhyChooseUsItem] = Field(default_factory=list)

class ReviewsSectionConfig(BaseModel):
    enabled: bool = True
    tag: Optional[str] = None
    title: Optional[str] = None

class InstagramSection(BaseModel):
    enabled: bool = True
    tag: Optional[str] = None
    handle: Optional[str] = None
    subtitle: Optional[str] = None
    images: List[str] = Field(default_factory=list)

class FooterSection(BaseModel):
    enabled: bool = True
    tagline: Optional[str] = None
    copyright: Optional[str] = None

class HomepageConfig(BaseModel):
    announcement: Optional[AnnouncementSection] = None
    hero: Optional[HeroSection] = None
    categories: Optional[CategoriesSection] = None
    newArrivals: Optional[NewArrivalsSection] = None
    featured: Optional[FeaturedSection] = None
    whyChooseUs: Optional[WhyChooseUsSection] = None
    reviewsSection: Optional[ReviewsSectionConfig] = None
    instagram: Optional[InstagramSection] = None
    footer: Optional[FooterSection] = None

# ========================================================
# 8. Settings Schemas
# ========================================================
class SocialLinks(BaseModel):
    instagram: Optional[str] = ""
    whatsapp: Optional[str] = ""
    pinterest: Optional[str] = ""
    facebook: Optional[str] = ""

    @field_validator("instagram", "whatsapp", "pinterest", "facebook")
    @classmethod
    def check_social_urls(cls, v: Optional[str]) -> Optional[str]:
        return validate_safe_url_value(v)

class MaintenanceMessageContent(BaseModel):
    heading: str = Field(..., min_length=1, max_length=200)
    description: str = Field(..., min_length=1, max_length=1000)
    additionalMessage: Optional[str] = Field(default="", max_length=1000)
    closingText: Optional[str] = Field(default="", max_length=200)

    @field_validator("heading", "description", "additionalMessage", "closingText", mode="before")
    @classmethod
    def clean_maintenance_text(cls, v: Any) -> str:
        if v is None:
            return ""
        # Strip ASCII control characters while preserving printable punctuation/Unicode safely
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", "", str(v)).strip()


class StoreSettings(BaseModel):
    siteName: str = "Dazzle by Dua"
    tagline: str = "Fine Jewellery"
    email: str = "contact@dazzlebydua.com"
    phone: str = "+91 63091 39498"
    address: str = "Shop 4, Luxury Arcade, Bandra West, Mumbai, MH 400050"
    currency: str = "?"
    freeShippingThreshold: float = 2500
    logoText: Optional[str] = "Dazzle by Dua"
    whatsappNumber: Optional[str] = None
    maintenanceMode: Optional[bool] = False
    maintenanceTemplate: Optional[Literal["default", "custom"]] = "default"
    maintenanceCustomMessage: Optional[MaintenanceMessageContent] = None
    social: Optional[SocialLinks] = Field(default_factory=SocialLinks)


class MaintenanceStatusOut(BaseModel):
    maintenanceMode: bool = False
    maintenanceTemplate: Literal["default", "custom"] = "default"
    maintenanceMessage: MaintenanceMessageContent
    maintenanceCustomMessage: Optional[MaintenanceMessageContent] = None


class MaintenanceModeUpdate(BaseModel):
    maintenanceMode: Optional[bool] = None
    maintenanceTemplate: Optional[Literal["default", "custom"]] = None
    maintenanceCustomMessage: Optional[MaintenanceMessageContent] = None

# ========================================================
# 9. Navigation Schemas
# ========================================================
class NavItem(BaseModel):
    name: str
    href: str

    @field_validator("href")
    @classmethod
    def check_href(cls, v: str) -> str:
        res = validate_safe_url_value(v)
        return res or ""

class NavigationConfig(BaseModel):
    header: List[NavItem] = Field(default_factory=list)
    footerQuick: List[NavItem] = Field(default_factory=list)
    footerCare: List[NavItem] = Field(default_factory=list)

# ========================================================
# 10. Pages Schemas
# ========================================================
class FAQItem(BaseModel):
    q: str
    a: str

class PagesContent(BaseModel):
    care_guide: Optional[str] = None
    shipping_terms: Optional[str] = None
    privacy_policy: Optional[str] = None
    terms_conditions: Optional[str] = None
    faqs: Optional[List[FAQItem]] = Field(default_factory=list)

# ========================================================
# 11. Media Schemas
# ========================================================
class MediaOut(BaseModel):
    id: int
    filename: str
    title: str
    type: str
    url: str
    size: int
    mime_type: Optional[str] = None
    created_at: str

# ========================================================
# 12. Auth & Admin Schemas
# ========================================================
class AdminLoginRequest(BaseModel):
    username: str
    password: str
    rememberMe: Optional[bool] = False

class AdminProfile(BaseModel):
    user: str
    email: str
    role: str

class AdminLoginResponse(BaseModel):
    success: bool
    user: Optional[AdminProfile] = None
    token: Optional[str] = None
    csrf_token: Optional[str] = None
    loginTime: Optional[str] = None
    requires_2fa: Optional[bool] = False
    temp_token: Optional[str] = None
    message: Optional[str] = None

class AdminChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)
    confirm_password: str = Field(..., min_length=8, max_length=128)

class Admin2FASetupRequest(BaseModel):
    password: Optional[str] = None
    code: Optional[str] = None

class Admin2FASetupResponse(BaseModel):
    success: bool
    secret: str
    otpauth_url: str
    recovery_codes: List[str]
    message: str

class Admin2FAVerifyRequest(BaseModel):
    code: str = Field(..., min_length=6, max_length=6)

class Admin2FALoginRequest(BaseModel):
    temp_token: str
    code: str

class Admin2FADisableRequest(BaseModel):
    password: str
    code: str

# ========================================================
# 13. Dashboard Stats Schemas
# ========================================================
class DashboardStatsOut(BaseModel):
    totalRevenue: float
    totalOrders: int
    totalProducts: int
    outOfStockCount: int
    totalReviews: int
    pendingReviews: int
    avgRating: float
    totalCustomers: int
    recentOrders: List[OrderOut]
    lowStockProducts: List[ProductOut]
    recentReviews: List[ReviewOut]

# ========================================================
# 14. Customer Authentication & Profile Schemas
# ========================================================
class CustomerSignupInitiateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    email: str = Field(..., min_length=5, max_length=254)

class CustomerSignupResendOTPRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)

class CustomerSignupVerifyOTPRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    otp: str = Field(..., min_length=6, max_length=6)

class CustomerSignupCompleteRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    signup_token: str = Field(..., min_length=16, max_length=256)
    password: str = Field(..., min_length=8, max_length=128)
    confirm_password: str = Field(..., min_length=8, max_length=128)

class CustomerLoginRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)
    password: str = Field(..., min_length=1, max_length=128)
    remember_me: Optional[bool] = False

class CustomerForgotPasswordRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)

class CustomerResetPasswordRequest(BaseModel):
    token: str = Field(..., min_length=16, max_length=256)
    email: str = Field(..., min_length=5, max_length=254)
    new_password: str = Field(..., min_length=8, max_length=128)
    confirm_password: str = Field(..., min_length=8, max_length=128)

class CustomerProfileOut(BaseModel):
    id: str
    name: str
    email: str
    phone: Optional[str] = ""
    address: Optional[str] = ""
    created_at: Optional[str] = None

class CustomerProfileUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=100)
    phone: Optional[str] = Field(None, max_length=30)
    address: Optional[str] = Field(None, max_length=300)
