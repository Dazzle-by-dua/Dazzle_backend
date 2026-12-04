"""
Dazzle by Dua - Resend Email Notification Service
Handles automated, reliable administrative and customer email notifications
for verified paid orders and customer authentication flows.
"""

import html
import logging
import asyncio
import datetime
import re
import urllib.parse
from typing import Dict, Any, Optional

import resend
from app.config import (
    RESEND_API_KEY,
    ADMIN_EMAIL,
    RESEND_FROM_EMAIL,
    FRONTEND_BASE_URL,
    IS_PRODUCTION
)

logger = logging.getLogger("dazzle.resend")

ADMIN_ORDERS_URL = f"{FRONTEND_BASE_URL}/admin/index.html#orders"
IST_TIMEZONE = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
_EMAIL_REGEX = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_SAFE_IMG_PATH_REGEX = re.compile(r"^[A-Za-z0-9_./~%-]+$")


def is_resend_configured() -> bool:
    """Check whether Resend API key and destination admin email are configured."""
    return bool(RESEND_API_KEY and ADMIN_EMAIL)


def is_customer_resend_configured() -> bool:
    """Check whether Resend API key is configured for transactional customer emails."""
    return bool(RESEND_API_KEY)


def _is_valid_email(email: Optional[str]) -> bool:
    """Validate recipient email address format and prevent header injection."""
    if not isinstance(email, str):
        return False
    clean = email.strip()
    if not clean or len(clean) > 254 or "\r" in clean or "\n" in clean:
        return False
    return bool(_EMAIL_REGEX.match(clean))


def _sanitize_resend_error(err: Exception) -> str:
    """Scrub secrets and email addresses before storing or logging failure reasons."""
    msg = str(err) if err else type(err).__name__
    if RESEND_API_KEY and RESEND_API_KEY in msg:
        msg = msg.replace(RESEND_API_KEY, "[REDACTED]")
    msg = re.sub(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", "[email]", msg)
    msg = re.sub(r"re_[A-Za-z0-9_]{8,}", "[redacted_key]", msg)
    return msg[:240]


def _get_safe_customer_image_url(img: Optional[str]) -> Optional[str]:
    """Return a safe absolute image URL for customer email thumbnails, or None if unavailable/unsafe."""
    if not img or not isinstance(img, str):
        return None
    img_clean = img.strip()
    if not img_clean or len(img_clean) > 1000:
        return None
    lowered = img_clean.lower()
    if lowered.startswith(("javascript:", "data:", "vbscript:", "file:", "about:", "//")):
        return None
    if img_clean.startswith(("https://", "http://")):
        parsed = urllib.parse.urlparse(img_clean)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return img_clean
        return None
    if _SAFE_IMG_PATH_REGEX.match(img_clean):
        rel = img_clean.lstrip("/")
        return f"{FRONTEND_BASE_URL}/{rel}"
    return None


def _build_complete_delivery_address(order: Dict[str, Any]) -> Dict[str, str]:
    """Assemble full non-redundant delivery address strings from order fields."""
    address = str(order.get("address") or "").strip()
    city = str(order.get("city") or "").strip()
    state = str(order.get("state") or "").strip()
    postal_code = str(order.get("postal_code") or "").strip()
    landmark = str(order.get("landmark") or "").strip()

    parts = [address] if address else []
    addr_lower = address.lower()
    if city and city.lower() not in addr_lower:
        parts.append(city)
    if state and state.lower() not in addr_lower:
        parts.append(state)
    if postal_code and postal_code not in address:
        parts.append(f"PIN: {postal_code}")

    full_address = ", ".join(p for p in parts if p) or "Not provided"
    return {
        "full_address": full_address,
        "landmark": landmark,
    }


def get_resend_status() -> Dict[str, Any]:
    """Safe diagnostic status without exposing secret API key."""
    masked_admin = None
    if ADMIN_EMAIL:
        parts = ADMIN_EMAIL.split("@")
        if len(parts) == 2:
            name, domain = parts
            masked_name = name[0] + "***" if len(name) > 1 else name
            masked_admin = f"{masked_name}@{domain}"
        else:
            masked_admin = "***"

    return {
        "configured": is_resend_configured(),
        "from_email": RESEND_FROM_EMAIL,
        "admin_email": masked_admin
    }


def get_product_url(product_id: Any) -> str:
    """Generate live product detail page link matching Dazzle by Dua frontend routing."""
    if product_id is None or str(product_id).strip() == "":
        return f"{FRONTEND_BASE_URL}/shop.html"
    import urllib.parse
    clean_id = urllib.parse.quote(str(product_id).strip(), safe="")
    return f"{FRONTEND_BASE_URL}/product-details.html?id={clean_id}"


def get_product_image_url(img: Optional[str]) -> str:
    """Resolve full image URL for email rendering."""
    if not img or not str(img).strip():
        return f"{FRONTEND_BASE_URL}/logo.png"
    img_clean = str(img).strip()
    if img_clean.startswith("http://") or img_clean.startswith("https://"):
        return img_clean
    return f"{FRONTEND_BASE_URL}/{img_clean}"


def format_order_datetime(iso_str: Optional[str]) -> str:
    """Format order timestamp in Indian Standard Time (IST)."""
    if iso_str:
        try:
            dt = datetime.datetime.fromisoformat(iso_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            ist_dt = dt.astimezone(IST_TIMEZONE)
            return ist_dt.strftime("%d %b %Y, %I:%M %p IST")
        except Exception:
            pass

    now_ist = datetime.datetime.now(IST_TIMEZONE)
    return now_ist.strftime("%d %b %Y, %I:%M %p IST")


def generate_order_email_content(order: Dict[str, Any]) -> Dict[str, str]:
    """
    Generate professional, responsive HTML and plain-text email templates.
    Customer input is rigorously escaped to prevent HTML injection.
    """
    order_id = str(order.get("id") or "UNKNOWN")
    safe_order_id = html.escape(order_id)
    safe_customer = html.escape(str(order.get("customer") or "Valued Customer"))
    safe_email = html.escape(str(order.get("email") or "Not provided"))
    safe_phone = html.escape(str(order.get("phone") or "Not provided"))
    safe_address = html.escape(str(order.get("address") or "Not provided"))
    safe_landmark = html.escape(str(order.get("landmark") or "").strip())
    safe_notes = html.escape(str(order.get("notes") or "").strip())
    safe_payment_method = html.escape(str(order.get("paymentMethod") or "Cash on Delivery"))
    safe_payment_status = html.escape(str(order.get("paymentStatus") or "Pending"))
    safe_order_status = html.escape(str(order.get("status") or "Processing"))
    safe_currency = html.escape(str(order.get("currency") or "INR"))
    safe_razorpay_payment_id = html.escape(str(order.get("razorpay_payment_id") or "").strip())
    rzp_payment_id_html = f"""<tr>
                        <td style="color: #777;">Razorpay Payment ID:</td>
                        <td style="color: #1A1A1A; font-weight: 600; font-family: monospace;">{safe_razorpay_payment_id}</td>
                      </tr>""" if safe_razorpay_payment_id else ""
    rzp_payment_id_text = f"Razorpay Payment ID: {safe_razorpay_payment_id}\n" if safe_razorpay_payment_id else ""

    formatted_time = format_order_datetime(order.get("created_at") or order.get("date"))

    # Trusted financial totals
    total = float(order.get("total", 0.0))
    subtotal = float(order.get("subtotal", total))
    discount = float(order.get("discount", 0.0))
    shipping = max(0.0, round(total - (subtotal - discount), 2)) if subtotal > 0 else 0.0

    # Payment badge color
    is_paid = safe_payment_status.lower() == "paid"
    badge_bg = "#2E7D32" if is_paid else "#E65100"
    badge_text = "PAID & VERIFIED" if is_paid else "PAYMENT PENDING"

    # Build products HTML & Text
    items = order.get("items") or []
    items_html_rows = []
    items_text_rows = []

    for idx, item in enumerate(items, 1):
        item_id = item.get("id")
        item_name = str(item.get("name") or f"Item #{idx}")
        safe_item_name = html.escape(item_name)
        qty = int(item.get("qty", 1))
        price = float(item.get("price", 0.0))
        line_total = price * qty
        variant = str(item.get("variant") or "").strip()
        safe_variant = html.escape(variant)
        img_url = html.escape(get_product_image_url(item.get("img")), quote=True)
        product_url = get_product_url(item_id)
        safe_product_url = html.escape(product_url, quote=True)

        variant_html = f"<div style='font-size:12px;color:#888;'>Variant: {safe_variant}</div>" if variant else ""
        combo_items = item.get("comboItems") or []
        combo_html = ""
        combo_text = ""
        if item.get("isCombo") or combo_items:
            safe_combo_items = ", ".join(html.escape(str(ci)) for ci in combo_items if str(ci).strip())
            combo_label = f"<span style='display:inline-block;background:#F7EFE3;color:#B99461;border:1px solid #E8DDD0;font-size:10px;font-weight:700;padding:1px 6px;border-radius:10px;margin-right:4px;'>COMBO</span>"
            combo_html = f"<div style='font-size:11px;color:#666;margin-top:3px;'>{combo_label}{('Includes: ' + safe_combo_items) if safe_combo_items else ''}</div>"
            if safe_combo_items:
                combo_text = f"\n    Includes: {', '.join(str(ci) for ci in combo_items if str(ci).strip())}"

        items_html_rows.append(f"""
        <tr style="border-bottom: 1px solid #ECECEC;">
          <td style="padding: 12px 8px; vertical-align: middle; width: 64px;">
            <img src="{img_url}" alt="{safe_item_name}" style="width: 56px; height: 56px; object-fit: cover; border-radius: 6px; border: 1px solid #E0E0E0;" />
          </td>
          <td style="padding: 12px 8px; vertical-align: middle;">
            <div style="font-weight: 600; font-size: 14px; color: #1A1A1A;">{safe_item_name}</div>
            <div style="font-size: 11px; color: #777;">ID: {html.escape(str(item_id))}</div>
            {variant_html}
            {combo_html}
            <div style="margin-top: 4px;">
              <a href="{safe_product_url}" style="font-size: 12px; color: #C5A880; font-weight: 600; text-decoration: none;">View Product &rarr;</a>
            </div>
          </td>
          <td style="padding: 12px 8px; vertical-align: middle; text-align: center; font-size: 13px; color: #333;">
            {qty}
          </td>
          <td style="padding: 12px 8px; vertical-align: middle; text-align: right; font-size: 13px; color: #333;">
            &#8377;{price:,.2f}
          </td>
          <td style="padding: 12px 8px; vertical-align: middle; text-align: right; font-size: 13px; font-weight: 600; color: #1A1A1A;">
            &#8377;{line_total:,.2f}
          </td>
        </tr>
        """)

        variant_text = f" ({variant})" if variant else ""
        items_text_rows.append(
            f"  * {item_name}{variant_text} [Qty: {qty}] @ Rs. {price:,.2f} = Rs. {line_total:,.2f}{combo_text}\n"
            f"    Link: {product_url}"
        )

    items_html_tbody = "".join(items_html_rows) if items_html_rows else "<tr><td colspan='5' style='padding:16px;text-align:center;color:#888;'>No items listed.</td></tr>"
    items_text_body = "\n".join(items_text_rows) if items_text_rows else "  (No items listed)"

    notes_section_html = ""
    notes_section_text = ""
    if safe_notes:
        notes_section_html = f"""
        <div style="background: #FFF8E7; border-left: 4px solid #C5A880; padding: 12px 16px; margin: 20px 0; border-radius: 4px;">
          <strong style="color: #6D4C41; font-size: 13px;">Customer Order Notes / Special Instructions:</strong>
          <div style="color: #3E2723; font-size: 13px; margin-top: 4px; font-style: italic;">&ldquo;{safe_notes}&rdquo;</div>
        </div>
        """
        notes_section_text = f"\nCustomer Notes:\n\"{order.get('notes', '').strip()}\"\n"

    # HTML Body
    html_body = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>New Order #{safe_order_id} Received</title>
</head>
<body style="margin: 0; padding: 0; background-color: #F5F5F3; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; color: #222222;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color: #F5F5F3; padding: 30px 15px;">
    <tr>
      <td align="center">
        <!-- Main Container -->
        <table role="presentation" width="100%" style="max-width: 650px; background-color: #FFFFFF; border-radius: 8px; overflow: hidden; box-shadow: 0 4px 16px rgba(0,0,0,0.06); border: 1px solid #E5E5E0;" cellspacing="0" cellpadding="0">
          
          <!-- Header Banner -->
          <tr>
            <td style="background-color: #1A1A1A; padding: 28px 30px; text-align: center; border-bottom: 3px solid #C5A880;">
              <h1 style="margin: 0; color: #FFFFFF; font-size: 24px; letter-spacing: 1.5px; font-weight: 600; text-transform: uppercase;">
                Dazzle by Dua
              </h1>
              <div style="color: #C5A880; font-size: 12px; letter-spacing: 2px; text-transform: uppercase; margin-top: 4px;">
                Fine Jewellery &bull; New Order Notification
              </div>
            </td>
          </tr>

          <!-- Order Status Bar -->
          <tr>
            <td style="background-color: #FAFAF8; padding: 16px 30px; border-bottom: 1px solid #EFEFEA;">
              <table width="100%" cellspacing="0" cellpadding="0">
                <tr>
                  <td style="vertical-align: middle;">
                    <span style="font-size: 18px; font-weight: 700; color: #1A1A1A;">Order #{safe_order_id}</span>
                    <div style="font-size: 12px; color: #666; margin-top: 2px;">{formatted_time}</div>
                  </td>
                  <td style="text-align: right; vertical-align: middle;">
                    <span style="display: inline-block; background-color: {badge_bg}; color: #FFFFFF; font-size: 11px; font-weight: 700; padding: 5px 12px; border-radius: 20px; letter-spacing: 0.5px;">
                      {badge_text}
                    </span>
                  </td>
                </tr>
              </table>
            </td>
          </tr>

          <!-- Body Content -->
          <tr>
            <td style="padding: 28px 30px;">
              
              <!-- Greeting / Summary Callout -->
              <div style="font-size: 15px; line-height: 1.5; color: #333; margin-bottom: 24px;">
                A new order has been placed on the store. Below are the customer checkout details, purchased items, and delivery information.
              </div>

              <!-- Customer Details Card -->
              <table width="100%" cellspacing="0" cellpadding="0" style="background-color: #FBFBFA; border: 1px solid #EBEBE6; border-radius: 6px; margin-bottom: 24px;">
                <tr>
                  <td style="padding: 18px 20px;">
                    <div style="font-size: 13px; font-weight: 700; color: #C5A880; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 12px;">
                      1. Customer &amp; Shipping Details
                    </div>
                    <table width="100%" cellspacing="0" cellpadding="4" style="font-size: 13px;">
                      <tr>
                        <td style="width: 130px; color: #777; vertical-align: top;">Customer Name:</td>
                        <td style="color: #1A1A1A; font-weight: 600;">{safe_customer}</td>
                      </tr>
                      <tr>
                        <td style="color: #777; vertical-align: top;">Email Address:</td>
                        <td style="color: #1A1A1A;"><a href="mailto:{safe_email}" style="color: #1A1A1A; text-decoration: underline;">{safe_email}</a></td>
                      </tr>
                      <tr>
                        <td style="color: #777; vertical-align: top;">Phone / Mobile:</td>
                        <td style="color: #1A1A1A; font-weight: 600;"><a href="tel:{safe_phone}" style="color: #1A1A1A; text-decoration: none;">{safe_phone}</a></td>
                      </tr>
                      <tr>
                        <td style="color: #777; vertical-align: top;">Delivery Address:</td>
                        <td style="color: #1A1A1A; line-height: 1.4;">{safe_address}</td>
                      </tr>
                      <tr>
                        <td style="color: #777; vertical-align: top;">Landmark:</td>
                        <td style="color: #1A1A1A; font-weight: 600;">{safe_landmark if safe_landmark else 'Not provided'}</td>
                      </tr>
                    </table>
                  </td>
                </tr>
              </table>

              <!-- Payment & Order Lifecycle Card -->
              <table width="100%" cellspacing="0" cellpadding="0" style="background-color: #FBFBFA; border: 1px solid #EBEBE6; border-radius: 6px; margin-bottom: 24px;">
                <tr>
                  <td style="padding: 18px 20px;">
                    <div style="font-size: 13px; font-weight: 700; color: #C5A880; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 12px;">
                      2. Payment &amp; Fulfillment
                    </div>
                    <table width="100%" cellspacing="0" cellpadding="4" style="font-size: 13px;">
                      <tr>
                        <td style="width: 130px; color: #777;">Payment Method:</td>
                        <td style="color: #1A1A1A; font-weight: 600;">{safe_payment_method}</td>
                      </tr>
                      <tr>
                        <td style="color: #777;">Payment Status:</td>
                        <td style="color: #1A1A1A; font-weight: 600;">{safe_payment_status}</td>
                      </tr>
                      {rzp_payment_id_html}
                      <tr>
                        <td style="color: #777;">Order Status:</td>
                        <td style="color: #1A1A1A;">{safe_order_status}</td>
                      </tr>
                    </table>
                  </td>
                </tr>
              </table>

              {notes_section_html}

              <!-- Items Table -->
              <div style="font-size: 13px; font-weight: 700; color: #C5A880; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 10px;">
                3. Ordered Items ({len(items)})
              </div>
              <table width="100%" cellspacing="0" cellpadding="0" style="border-collapse: collapse; margin-bottom: 20px; font-size: 13px;">
                <thead>
                  <tr style="background-color: #F2F2EE; border-bottom: 2px solid #E0E0D8; text-transform: uppercase; font-size: 11px; letter-spacing: 0.5px; color: #555;">
                    <th style="padding: 10px 8px; text-align: left;" colspan="2">Product</th>
                    <th style="padding: 10px 8px; text-align: center; width: 50px;">Qty</th>
                    <th style="padding: 10px 8px; text-align: right; width: 85px;">Price</th>
                    <th style="padding: 10px 8px; text-align: right; width: 95px;">Total</th>
                  </tr>
                </thead>
                <tbody>
                  {items_html_tbody}
                </tbody>
              </table>

              <!-- Totals Breakdown -->
              <table width="100%" cellspacing="0" cellpadding="0" style="margin-bottom: 28px;">
                <tr>
                  <td style="width: 55%;"></td>
                  <td style="width: 45%;">
                    <table width="100%" cellspacing="0" cellpadding="6" style="font-size: 13px; color: #444;">
                      <tr>
                        <td style="color: #666;">Subtotal:</td>
                        <td style="text-align: right; font-weight: 500;">&#8377;{subtotal:,.2f}</td>
                      </tr>
                      {"<tr><td style='color: #2E7D32;'>Discount:</td><td style='text-align: right; color: #2E7D32; font-weight: 600;'>-&#8377;" + f"{discount:,.2f}</td></tr>" if discount > 0 else ""}
                      <tr>
                        <td style="color: #666;">Delivery Fee:</td>
                        <td style="text-align: right; font-weight: 500;">{"FREE" if shipping == 0 else f"&#8377;{shipping:,.2f}"}</td>
                      </tr>
                      <tr style="border-top: 2px solid #1A1A1A;">
                        <td style="font-size: 16px; font-weight: 700; color: #1A1A1A; padding-top: 10px;">Total:</td>
                        <td style="font-size: 18px; font-weight: 700; color: #C5A880; text-align: right; padding-top: 10px;">
                          &#8377;{total:,.2f} <span style="font-size: 11px; color: #888;">{safe_currency}</span>
                        </td>
                      </tr>
                    </table>
                  </td>
                </tr>
              </table>

              <!-- Call to Action: Admin Dashboard -->
              <div style="text-align: center; padding: 20px 0 10px 0; border-top: 1px solid #EBEBE6;">
                <a href="{ADMIN_ORDERS_URL}" style="display: inline-block; background-color: #1A1A1A; color: #D4AF7C; border: 1px solid #D4AF7C; font-weight: 600; font-size: 14px; text-decoration: none; padding: 12px 28px; border-radius: 4px; letter-spacing: 0.5px;">
                  Open Admin Orders Dashboard &rarr;
                </a>
                <div style="font-size: 11px; color: #888; margin-top: 8px;">
                  Direct link: {ADMIN_ORDERS_URL}
                </div>
              </div>

            </td>
          </tr>

          <!-- Footer -->
          <tr>
            <td style="background-color: #F5F5F3; padding: 20px 30px; text-align: center; font-size: 12px; color: #888; border-top: 1px solid #E5E5E0;">
              <div>This is an automated administrative notification from Dazzle by Dua.</div>
              <div style="margin-top: 4px;">&copy; {datetime.datetime.now().year} Dazzle by Dua. All rights reserved.</div>
            </td>
          </tr>

        </table>
      </td>
    </tr>
  </table>
</body>
</html>
"""

    # Plain text fallback
    plain_text = f"""===================================================================
DAZZLE BY DUA - NEW ORDER NOTIFICATION
Order #{order_id} | {badge_text}
===================================================================

Order Date: {formatted_time}
Order Status: {safe_order_status}
Payment Method: {safe_payment_method}
Payment Status: {safe_payment_status}
{rzp_payment_id_text}
1. CUSTOMER & SHIPPING DETAILS
-------------------------------------------------------------------
Name:    {order.get('customer', 'Valued Customer')}
Email:   {order.get('email', 'Not provided')}
Phone:   {order.get('phone', 'Not provided')}
Address:  {order.get('address', 'Not provided')}
Landmark: {order.get('landmark', 'Not provided')}
{notes_section_text}
2. ORDERED PRODUCTS ({len(items)})
-------------------------------------------------------------------
{items_text_body}

3. FINANCIAL SUMMARY
-------------------------------------------------------------------
Subtotal:     Rs. {subtotal:,.2f}
Discount:     -Rs. {discount:,.2f}
Delivery Fee: {'FREE' if shipping == 0 else f'Rs. {shipping:,.2f}'}
-------------------------------------------------------------------
TOTAL:        Rs. {total:,.2f} {safe_currency}

ADMIN DASHBOARD ORDERS LINK:
{ADMIN_ORDERS_URL}

===================================================================
Dazzle by Dua Fine Jewellery - Automated Notification
"""

    subject = f"New Order Received – Dazzle by Dua | Order #{order_id}"
    return {
        "subject": subject,
        "html": html_body,
        "text": plain_text
    }


async def send_new_order_admin_notification(order: Dict[str, Any], db=None) -> Dict[str, Any]:
    """
    Send admin email notification for a verified order via Resend.
    - Idempotent: checks and claims the notification in MongoDB to prevent duplicate emails.
    - Non-blocking and resilient: failure does not invalidate or abort the saved order.
    - Never exposes Resend API keys or secrets.
    """
    if not is_resend_configured():
        logger.info("Resend is not configured (RESEND_API_KEY or ADMIN_EMAIL missing). Skipping email notification.")
        return {"status": "skipped", "reason": "not_configured"}

    order_id = str(order.get("id") or "")
    if not order_id:
        logger.warning("Attempted to send order notification for order without an ID.")
        return {"status": "error", "reason": "missing_order_id"}

    # Guard: Online Razorpay orders MUST be verified and Paid before sending admin confirmation email!
    pay_method = str(order.get("paymentMethod") or "").strip().lower()
    pay_status = str(order.get("paymentStatus") or order.get("payment_status") or "").strip().lower()
    is_online_order = bool(
        order.get("razorpay_order_id")
        or order.get("razorpay_payment_id")
        or any(k in pay_method for k in ("razorpay", "upi", "online", "card", "netbanking"))
    )
    if is_online_order and pay_status != "paid":
        logger.warning(
            f"Rejecting premature admin email for Order #{order_id}: "
            f"paymentMethod='{pay_method}', paymentStatus='{pay_status}'. "
            f"Admin order confirmation is only permitted after online payment is verified as Paid."
        )
        return {"status": "skipped", "reason": "payment_not_paid"}

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    # Database-backed idempotency check
    if db is not None:
        try:
            # Atomic claim:
            # 1. Must not have already been successfully sent (admin_new_order_sent != True)
            # 2. Must not be currently in-flight by a concurrent worker (admin_new_order_pending != True),
            #    UNLESS the existing in-flight lock is stale (>120s old, e.g. process crashed mid-send).
            stale_cutoff = (
                datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=120)
            ).isoformat()

            claim_result = await db.orders.update_one(
                {
                    "id": order_id,
                    "notifications.admin_new_order_sent": {"$ne": True},
                    "$or": [
                        {"notifications.admin_new_order_pending": {"$ne": True}},
                        {"notifications.admin_new_order_claimed_at": {"$lt": stale_cutoff}}
                    ]
                },
                {
                    "$set": {
                        "notifications.admin_new_order_pending": True,
                        "notifications.admin_new_order_claimed_at": now_iso
                    },
                    "$inc": {
                        "notifications.admin_new_order_attempts": 1
                    }
                }
            )
            if claim_result.modified_count == 0:
                existing = await db.orders.find_one({"id": order_id}, {"notifications": 1})
                if existing and existing.get("notifications", {}).get("admin_new_order_sent"):
                    logger.info(f"Order #{order_id} admin notification already sent. Skipping duplicate.")
                    return {"status": "skipped", "reason": "already_sent"}
                logger.info(f"Order #{order_id} admin notification currently in-flight. Skipping duplicate.")
                return {"status": "skipped", "reason": "already_sent_or_in_flight"}
        except Exception as e:
            logger.warning(f"Could not check/claim notification lock for order #{order_id}: {e}")

    content = generate_order_email_content(order)

    # Initialize Resend client
    resend.api_key = RESEND_API_KEY

    params = {
        "from": RESEND_FROM_EMAIL,
        "to": [ADMIN_EMAIL],
        "subject": content["subject"],
        "html": content["html"],
        "text": content["text"]
    }

    try:
        # Run synchronous Resend SDK call in a separate thread to avoid blocking FastAPI
        response = await asyncio.to_thread(resend.Emails.send, params)
        resend_id = response.get("id") if isinstance(response, dict) else getattr(response, "id", None)
        if not resend_id:
            raise RuntimeError(f"Resend API did not return a valid message id: {response}")

        logger.info(f"Successfully sent admin order notification for Order #{order_id} via Resend (ID: {resend_id})")

        if db is not None:
            try:
                await db.orders.update_one(
                    {"id": order_id},
                    {
                        "$set": {
                            "notifications.admin_new_order_sent": True,
                            "notifications.admin_new_order_sent_at": now_iso,
                            "notifications.admin_new_order_id": resend_id,
                            "notifications.admin_new_order_pending": False
                        }
                    }
                )
            except Exception as db_err:
                logger.warning(f"Failed to record Resend notification success in MongoDB for order #{order_id}: {db_err}")

        return {
            "status": "sent",
            "order_id": order_id,
            "resend_id": resend_id
        }

    except Exception as err:
        logger.error(f"Failed to send Resend admin order notification for Order #{order_id}: {err}")

        if db is not None:
            try:
                await db.orders.update_one(
                    {"id": order_id},
                    {
                        "$set": {
                            "notifications.admin_new_order_error": str(err),
                            "notifications.admin_new_order_pending": False
                        }
                    }
                )
            except Exception as db_err:
                logger.warning(f"Failed to record Resend notification error in MongoDB for order #{order_id}: {db_err}")

        return {
            "status": "error",
            "order_id": order_id,
            "error": str(err)
        }


# =========================================================================
# Customer Order Confirmation Email Template & Dispatcher
# =========================================================================

def generate_customer_order_confirmation_email(order: Dict[str, Any]) -> Dict[str, str]:
    """
    Generate a luxury, responsive HTML + plain-text customer order confirmation email
    matching Dazzle by Dua branding. Never exposes secrets, CVV, or card/payment metadata.
    """
    order_id = str(order.get("id") or "UNKNOWN")
    safe_order_id = html.escape(order_id)
    customer_name = str(order.get("customer") or "Valued Customer").strip() or "Valued Customer"
    safe_customer = html.escape(customer_name)
    safe_phone = html.escape(str(order.get("phone") or "").strip())
    safe_payment_method = html.escape(str(order.get("paymentMethod") or "Razorpay Online"))
    safe_payment_status = html.escape(str(order.get("paymentStatus") or "Paid"))
    safe_order_status = html.escape(str(order.get("status") or "Processing"))
    safe_notes = html.escape(str(order.get("notes") or "").strip())
    safe_coupon_code = html.escape(str(order.get("coupon_code") or "").strip())
    safe_razorpay_payment_id = html.escape(str(order.get("razorpay_payment_id") or "").strip())

    formatted_time = format_order_datetime(
        order.get("paid_at") or order.get("created_at") or order.get("date")
    )

    # Financial breakdown from verified backend totals
    total = float(order.get("total", 0.0))
    subtotal = float(order.get("subtotal", total))
    discount = float(order.get("discount", 0.0))
    explicit_delivery = order.get("delivery_fee", order.get("shipping_fee"))
    if explicit_delivery is not None:
        delivery_fee = max(0.0, float(explicit_delivery))
    else:
        delivery_fee = max(0.0, round(total - (subtotal - discount), 2)) if subtotal > 0 else 0.0
    delivery_discount = float(order.get("delivery_discount", 0.0))

    addr_info = _build_complete_delivery_address(order)
    safe_full_address = html.escape(addr_info["full_address"])
    safe_landmark = html.escape(addr_info["landmark"])

    # Items rows (never use unescaped input; omit broken/unsafe images cleanly)
    items = order.get("items") or []
    items_html_rows = []
    items_text_rows = []

    for idx, item in enumerate(items, 1):
        item_id = item.get("id")
        item_name = str(item.get("name") or f"Jewellery Piece #{idx}")
        safe_item_name = html.escape(item_name)
        qty = int(item.get("qty", 1))
        price = float(item.get("price", 0.0))
        line_total = price * qty
        variant = str(item.get("variant") or "").strip()
        safe_variant = html.escape(variant)

        product_url = get_product_url(item_id)
        safe_product_url = html.escape(product_url, quote=True)
        safe_img_url = _get_safe_customer_image_url(item.get("img"))
        if safe_img_url:
            thumb_html = (
                f'<img src="{html.escape(safe_img_url, quote=True)}" '
                f'alt="{safe_item_name}" '
                f'style="width: 58px; height: 58px; object-fit: cover; border-radius: 8px; '
                f'border: 1px solid #E8DDD0; display: block;" />'
            )
        else:
            thumb_html = (
                '<div style="width: 58px; height: 58px; border-radius: 8px; '
                'border: 1px solid #E8DDD0; background-color: #F7EFE3; color: #B99461; '
                'text-align: center; line-height: 58px; font-size: 20px; font-family: Georgia, serif;">&#10022;</div>'
            )

        variant_html = f"<div style='font-size:12px;color:#777;margin-top:2px;'>Variant: {safe_variant}</div>" if variant else ""
        combo_items = item.get("comboItems") or []
        combo_html = ""
        combo_text = ""
        if item.get("isCombo") or combo_items:
            clean_combo_list = [str(ci).strip() for ci in combo_items if str(ci).strip()]
            safe_combo_items = ", ".join(html.escape(ci) for ci in clean_combo_list)
            combo_label = (
                "<span style='display:inline-block;background:#F7EFE3;color:#B99461;"
                "border:1px solid #E8DDD0;font-size:10px;font-weight:700;padding:1px 6px;"
                "border-radius:10px;margin-right:4px;'>COMBO SET</span>"
            )
            combo_html = (
                f"<div style='font-size:11px;color:#666;margin-top:4px;'>"
                f"{combo_label}{('Includes: ' + safe_combo_items) if safe_combo_items else ''}</div>"
            )
            if clean_combo_list:
                combo_text = f"\n    Includes: {', '.join(clean_combo_list)}"

        items_html_rows.append(f"""
        <tr style="border-bottom: 1px solid #F0EAE1;">
          <td style="padding: 14px 8px; vertical-align: middle; width: 68px;">
            {thumb_html}
          </td>
          <td style="padding: 14px 8px; vertical-align: middle;">
            <div style="font-weight: 600; font-size: 14px; color: #1A1A1A;">{safe_item_name}</div>
            {variant_html}
            {combo_html}
            <div style="margin-top: 5px;">
              <a href="{safe_product_url}" style="font-size: 12px; color: #B99461; font-weight: 600; text-decoration: none;">View Item &rarr;</a>
            </div>
          </td>
          <td style="padding: 14px 8px; vertical-align: middle; text-align: center; font-size: 13px; color: #333333; white-space: nowrap;">
            &times;{qty}
          </td>
          <td style="padding: 14px 8px; vertical-align: middle; text-align: right; font-size: 13px; color: #555555; white-space: nowrap;">
            &#8377;{price:,.2f}
          </td>
          <td style="padding: 14px 8px; vertical-align: middle; text-align: right; font-size: 13px; font-weight: 600; color: #1A1A1A; white-space: nowrap;">
            &#8377;{line_total:,.2f}
          </td>
        </tr>
        """)

        variant_text = f" ({variant})" if variant else ""
        items_text_rows.append(
            f"  * {item_name}{variant_text} | Qty: {qty} | Unit Price: Rs. {price:,.2f} | Total: Rs. {line_total:,.2f}{combo_text}"
        )

    items_html_tbody = "".join(items_html_rows) if items_html_rows else (
        "<tr><td colspan='5' style='padding:16px;text-align:center;color:#888;'>Your order items are listed in your account.</td></tr>"
    )
    items_text_body = "\n".join(items_text_rows) if items_text_rows else "  (Order items recorded)"

    # Pricing rows HTML & Text
    discount_label = f"Discount ({safe_coupon_code})" if safe_coupon_code else "Discount"
    discount_row_html = ""
    discount_row_text = ""
    if discount > 0:
        discount_row_html = f"""
        <tr>
          <td style="padding: 5px 0; color: #2E7D32; font-size: 14px;">{discount_label}:</td>
          <td style="padding: 5px 0; text-align: right; color: #2E7D32; font-weight: 600; font-size: 14px;">-&#8377;{discount:,.2f}</td>
        </tr>
        """
        plain_coupon = f" ({order.get('coupon_code')})" if order.get("coupon_code") else ""
        discount_row_text = f"Discount{plain_coupon}: -Rs. {discount:,.2f}\n"
    elif delivery_discount > 0:
        coupon_tag = f"Coupon ({safe_coupon_code})" if safe_coupon_code else "Delivery Offer"
        discount_row_html = f"""
        <tr>
          <td style="padding: 5px 0; color: #2E7D32; font-size: 14px;">{coupon_tag}:</td>
          <td style="padding: 5px 0; text-align: right; color: #2E7D32; font-weight: 600; font-size: 14px;">Free Delivery Applied</td>
        </tr>
        """
        plain_tag = f"Coupon ({order.get('coupon_code')})" if order.get("coupon_code") else "Delivery Offer"
        discount_row_text = f"{plain_tag}: Free Delivery Applied\n"

    delivery_display_html = "FREE" if delivery_fee == 0 else f"&#8377;{delivery_fee:,.2f}"
    delivery_display_text = "FREE" if delivery_fee == 0 else f"Rs. {delivery_fee:,.2f}"

    landmark_html = f"<br><span style='color:#666; font-size:13px;'><strong>Landmark:</strong> {safe_landmark}</span>" if safe_landmark else ""
    landmark_text = f"\nLandmark: {addr_info['landmark']}" if addr_info["landmark"] else ""
    phone_html = f"<br><span style='color:#666; font-size:13px;'><strong>Phone:</strong> {safe_phone}</span>" if safe_phone else ""
    phone_text = f"\nPhone: {order.get('phone')}" if safe_phone else ""
    notes_html = f"<br><span style='color:#666; font-size:13px;'><strong>Delivery Note:</strong> {safe_notes}</span>" if safe_notes else ""
    notes_text = f"\nDelivery Note: {order.get('notes')}" if safe_notes else ""

    pay_ref_html = f"""
        <tr>
          <td style="color: #777777; padding: 4px 0; font-size: 13px;">Transaction Reference:</td>
          <td style="color: #1A1A1A; font-weight: 600; font-family: monospace; font-size: 13px; text-align: right;">{safe_razorpay_payment_id}</td>
        </tr>
    """ if safe_razorpay_payment_id else ""
    pay_ref_text = f"\nTransaction Reference: {order.get('razorpay_payment_id')}" if safe_razorpay_payment_id else ""

    shop_url = html.escape(f"{FRONTEND_BASE_URL}/shop.html", quote=True)
    orders_url = html.escape(f"{FRONTEND_BASE_URL}/account.html", quote=True)

    subject = f"Order Confirmed #{order_id} - Thank you for shopping with Dazzle by Dua"

    html_body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Order Confirmed #{safe_order_id} - Dazzle by Dua</title>
</head>
<body style="margin: 0; padding: 0; background-color: #FBF9F5; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; color: #1A1A1A; -webkit-font-smoothing: antialiased;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color: #FBF9F5; padding: 24px 12px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width: 640px; background-color: #FFFFFF; border-radius: 12px; overflow: hidden; border: 1px solid #EAE2D6; box-shadow: 0 4px 20px rgba(0,0,0,0.04);">

          <!-- Luxury Brand Header -->
          <tr>
            <td style="background-color: #1A1A1A; padding: 28px 24px; text-align: center; border-bottom: 3px solid #C5A880;">
              <div style="font-family: Georgia, 'Times New Roman', serif; font-size: 26px; font-weight: 700; letter-spacing: 3px; color: #C5A880; text-transform: uppercase;">
                Dazzle by Dua
              </div>
              <div style="font-size: 11px; letter-spacing: 2px; color: #E2D4C0; text-transform: uppercase; margin-top: 6px;">
                Handcrafted Luxury Jewellery
              </div>
            </td>
          </tr>

          <!-- Confirmation Banner -->
          <tr>
            <td style="padding: 28px 24px 16px 24px; text-align: center;">
              <span style="display: inline-block; background-color: #2E7D32; color: #FFFFFF; padding: 5px 16px; border-radius: 20px; font-size: 11px; font-weight: 700; letter-spacing: 1px; text-transform: uppercase;">
                Order Confirmed
              </span>
              <h1 style="margin: 16px 0 8px 0; font-family: Georgia, 'Times New Roman', serif; font-size: 26px; font-weight: 700; color: #1A1A1A;">
                Thank you for your order!
              </h1>
              <p style="margin: 0; font-size: 15px; line-height: 1.6; color: #555555;">
                Dear <strong style="color: #1A1A1A;">{safe_customer}</strong>, we are delighted to confirm your order. Your payment has been verified and our team is preparing your pieces with care.
              </p>
            </td>
          </tr>

          <!-- Order & Payment Summary Card -->
          <tr>
            <td style="padding: 8px 24px 18px 24px;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color: #FBF9F5; border: 1px solid #EAE2D6; border-radius: 10px;">
                <tr>
                  <td style="padding: 16px 18px;">
                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0">
                      <tr>
                        <td style="color: #777777; padding: 4px 0; font-size: 13px;">Order ID:</td>
                        <td style="color: #1A1A1A; font-weight: 700; font-size: 14px; text-align: right;">#{safe_order_id}</td>
                      </tr>
                      <tr>
                        <td style="color: #777777; padding: 4px 0; font-size: 13px;">Order Date:</td>
                        <td style="color: #1A1A1A; font-weight: 600; font-size: 13px; text-align: right;">{formatted_time}</td>
                      </tr>
                      <tr>
                        <td style="color: #777777; padding: 4px 0; font-size: 13px;">Order Status:</td>
                        <td style="color: #2E7D32; font-weight: 700; font-size: 13px; text-align: right;">Order Confirmed ({safe_order_status})</td>
                      </tr>
                      <tr>
                        <td style="color: #777777; padding: 4px 0; font-size: 13px;">Payment Method:</td>
                        <td style="color: #1A1A1A; font-weight: 600; font-size: 13px; text-align: right;">{safe_payment_method}</td>
                      </tr>
                      <tr>
                        <td style="color: #777777; padding: 4px 0; font-size: 13px;">Payment Status:</td>
                        <td style="color: #2E7D32; font-weight: 700; font-size: 13px; text-align: right;">{safe_payment_status}</td>
                      </tr>
                      {pay_ref_html}
                    </table>
                  </td>
                </tr>
              </table>
            </td>
          </tr>

          <!-- Ordered Items Table -->
          <tr>
            <td style="padding: 8px 24px 12px 24px;">
              <div style="font-family: Georgia, 'Times New Roman', serif; font-size: 16px; font-weight: 700; color: #1A1A1A; margin-bottom: 10px; padding-bottom: 6px; border-bottom: 2px solid #F0EAE1;">
                Your Jewellery Pieces
              </div>
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse: collapse;">
                <thead>
                  <tr style="border-bottom: 1px solid #EAE2D6;">
                    <th colspan="2" style="padding: 8px 8px; text-align: left; font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; color: #777777;">Item</th>
                    <th style="padding: 8px 8px; text-align: center; font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; color: #777777;">Qty</th>
                    <th style="padding: 8px 8px; text-align: right; font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; color: #777777;">Price</th>
                    <th style="padding: 8px 8px; text-align: right; font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; color: #777777;">Total</th>
                  </tr>
                </thead>
                <tbody>
                  {items_html_tbody}
                </tbody>
              </table>
            </td>
          </tr>

          <!-- Price Summary -->
          <tr>
            <td style="padding: 8px 24px 20px 24px;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color: #FBF9F5; border-radius: 10px; border: 1px solid #EAE2D6; padding: 14px 18px;">
                <tr>
                  <td style="padding: 14px 18px;">
                    <table role="presentation" width="100%" cellspacing="0" cellpadding="0">
                      <tr>
                        <td style="padding: 5px 0; color: #555555; font-size: 14px;">Subtotal:</td>
                        <td style="padding: 5px 0; text-align: right; color: #1A1A1A; font-weight: 600; font-size: 14px;">&#8377;{subtotal:,.2f}</td>
                      </tr>
                      {discount_row_html}
                      <tr>
                        <td style="padding: 5px 0; color: #555555; font-size: 14px;">Delivery Charges:</td>
                        <td style="padding: 5px 0; text-align: right; color: #1A1A1A; font-weight: 600; font-size: 14px;">{delivery_display_html}</td>
                      </tr>
                      <tr>
                        <td colspan="2" style="padding: 8px 0 4px 0; border-bottom: 1px solid #E2D8C8;"></td>
                      </tr>
                      <tr>
                        <td style="padding: 10px 0 2px 0; color: #1A1A1A; font-size: 16px; font-weight: 700;">Total Amount Paid:</td>
                        <td style="padding: 10px 0 2px 0; text-align: right; color: #B99461; font-size: 20px; font-weight: 700;">&#8377;{total:,.2f}</td>
                      </tr>
                    </table>
                  </td>
                </tr>
              </table>
            </td>
          </tr>

          <!-- Complete Delivery Address -->
          <tr>
            <td style="padding: 0 24px 20px 24px;">
              <div style="background-color: #FFFFFF; border: 1px solid #EAE2D6; border-radius: 10px; padding: 16px 18px;">
                <div style="font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 1px; color: #B99461; margin-bottom: 8px;">
                  Delivery Address
                </div>
                <div style="font-size: 14px; line-height: 1.6; color: #1A1A1A;">
                  <strong>{safe_customer}</strong><br>
                  {safe_full_address}
                  {landmark_html}
                  {phone_html}
                  {notes_html}
                </div>
              </div>
            </td>
          </tr>

          <!-- Dispatch & Tracking Information -->
          <tr>
            <td style="padding: 0 24px 24px 24px;">
              <div style="background-color: #F7EFE3; border-left: 4px solid #C5A880; border-radius: 6px; padding: 14px 16px;">
                <div style="font-size: 13px; font-weight: 700; color: #1A1A1A; margin-bottom: 4px;">
                  Dispatch &amp; Shipping Updates
                </div>
                <p style="margin: 0; font-size: 13px; line-height: 1.6; color: #4A4A4A;">
                  Your order is now being prepared and quality-checked for dispatch. <strong>Tracking details will be shared soon after dispatch through our courier/postal partners.</strong>
                </p>
              </div>
            </td>
          </tr>

          <!-- Action Buttons -->
          <tr>
            <td style="padding: 0 24px 28px 24px; text-align: center;">
              <a href="{orders_url}" style="display: inline-block; background-color: #1A1A1A; color: #C5A880; text-decoration: none; padding: 12px 24px; border-radius: 8px; font-size: 13px; font-weight: 600; letter-spacing: 0.5px; margin: 4px;">View My Account</a>
              <a href="{shop_url}" style="display: inline-block; background-color: #FBF9F5; color: #1A1A1A; border: 1px solid #C5A880; text-decoration: none; padding: 12px 24px; border-radius: 8px; font-size: 13px; font-weight: 600; letter-spacing: 0.5px; margin: 4px;">Continue Shopping</a>
            </td>
          </tr>

          <!-- Thank You & Footer -->
          <tr>
            <td style="background-color: #1A1A1A; padding: 20px 24px; text-align: center; color: #B8B0A4; font-size: 12px; line-height: 1.6;">
              <div style="color: #FBF9F5; font-size: 13px; font-weight: 600; margin-bottom: 6px;">
                Thank you for choosing Dazzle by Dua. We truly appreciate your trust in us!
              </div>
              <div>
                This is an automated confirmation for Order #{safe_order_id}.<br>
                Dazzle by Dua &bull; Handcrafted Elegance
              </div>
            </td>
          </tr>

        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    text_body = f"""DAZZLE BY DUA — ORDER CONFIRMED

Thank you for your order, {customer_name}!

Your payment has been verified and your order is confirmed.

ORDER SUMMARY
-------------
Order ID: #{order_id}
Order Date: {formatted_time}
Order Status: Order Confirmed ({order.get("status") or "Processing"})
Payment Method: {order.get("paymentMethod") or "Razorpay Online"}
Payment Status: {order.get("paymentStatus") or "Paid"}{pay_ref_text}

ITEMS ORDERED
-------------
{items_text_body}

PAYMENT BREAKDOWN
-----------------
Subtotal: Rs. {subtotal:,.2f}
{discount_row_text}Delivery Charges: {delivery_display_text}
Total Amount Paid: Rs. {total:,.2f}

DELIVERY ADDRESS
----------------
{customer_name}
{addr_info["full_address"]}{landmark_text}{phone_text}{notes_text}

DISPATCH & TRACKING
-------------------
Your jewellery pieces are being carefully prepared and inspected for dispatch.
Tracking details will be shared soon after dispatch through our courier/postal partners.

Thank you for shopping with Dazzle by Dua!
"""

    return {
        "subject": subject,
        "html": html_body,
        "text": text_body,
    }


async def send_customer_order_confirmation(order: Dict[str, Any], db=None) -> Dict[str, Any]:
    """
    Idempotently send an order confirmation email to the customer after
    verified Razorpay payment confirmation. Safe against retries and never
    invalidates the paid order if email delivery fails.
    """
    order_id = str(order.get("id") or "UNKNOWN")

    if not is_customer_resend_configured():
        logger.info(f"Customer email skipped for Order #{order_id}: Resend API key not configured.")
        return {"status": "skipped", "reason": "resend_unconfigured"}

    # Strict verified-payment check: never email for Pending, Failed, Cancelled, or COD orders
    pay_method = str(order.get("paymentMethod") or "").strip().lower()
    pay_status = str(order.get("paymentStatus") or "").strip().lower()
    order_status = str(order.get("status") or "").strip().lower()
    if (
        pay_status != "paid"
        or order_status == "cancelled"
        or pay_method in ("cash on delivery", "cod", "cash")
    ):
        logger.warning(
            f"Customer confirmation blocked for Order #{order_id}: "
            f"status='{order_status}', paymentStatus='{pay_status}', paymentMethod='{pay_method}'."
        )
        return {"status": "skipped", "reason": "payment_not_paid"}

    recipient_email = (order.get("email") or "").strip()
    if not _is_valid_email(recipient_email):
        logger.warning(f"Customer confirmation skipped for Order #{order_id}: missing or invalid customer email.")
        return {"status": "skipped", "reason": "missing_or_invalid_email"}

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    # Atomic MongoDB idempotency claim lock
    if db is not None:
        try:
            stale_cutoff = (
                datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=120)
            ).isoformat()
            claim_result = await db.orders.update_one(
                {
                    "id": order_id,
                    "notifications.customer_order_confirmation_sent": {"$ne": True},
                    "$or": [
                        {"notifications.customer_order_confirmation_pending": {"$ne": True}},
                        {"notifications.customer_order_confirmation_claimed_at": {"$lt": stale_cutoff}},
                    ],
                },
                {
                    "$set": {
                        "notifications.customer_order_confirmation_pending": True,
                        "notifications.customer_order_confirmation_claimed_at": now_iso,
                    },
                    "$inc": {
                        "notifications.customer_order_confirmation_attempts": 1
                    },
                },
            )
            if claim_result.modified_count == 0:
                existing = await db.orders.find_one({"id": order_id}, {"notifications": 1})
                if existing and existing.get("notifications", {}).get("customer_order_confirmation_sent"):
                    logger.info(f"Order #{order_id} customer confirmation already sent. Skipping duplicate.")
                    return {"status": "skipped", "reason": "already_sent"}
                logger.info(f"Order #{order_id} customer confirmation already in-flight. Skipping duplicate.")
                return {"status": "skipped", "reason": "already_sent_or_in_flight"}
        except Exception as e:
            logger.warning(f"Could not claim customer confirmation lock for Order #{order_id}: {_sanitize_resend_error(e)}")

    content = generate_customer_order_confirmation_email(order)
    resend.api_key = RESEND_API_KEY

    params = {
        "from": RESEND_FROM_EMAIL,
        "to": [recipient_email],
        "subject": content["subject"],
        "html": content["html"],
        "text": content["text"],
    }

    try:
        response = await asyncio.to_thread(resend.Emails.send, params)
        resend_id = response.get("id") if isinstance(response, dict) else getattr(response, "id", None)
        if not resend_id:
            raise RuntimeError("Resend API did not return a valid message id")

        logger.info(f"Successfully sent customer order confirmation for Order #{order_id} via Resend (ID: {resend_id})")

        if db is not None:
            try:
                await db.orders.update_one(
                    {"id": order_id},
                    {
                        "$set": {
                            "notifications.customer_order_confirmation_sent": True,
                            "notifications.customer_order_confirmation_sent_at": now_iso,
                            "notifications.customer_order_confirmation_id": resend_id,
                            "notifications.customer_order_confirmation_pending": False,
                        },
                        "$unset": {
                            "notifications.customer_order_confirmation_error": ""
                        },
                    },
                )
            except Exception as db_err:
                logger.warning(
                    f"Failed to persist customer email confirmation status for Order #{order_id}: "
                    f"{_sanitize_resend_error(db_err)}"
                )

        return {
            "status": "sent",
            "order_id": order_id,
            "resend_id": resend_id,
        }

    except Exception as err:
        safe_err = _sanitize_resend_error(err)
        logger.error(f"Failed to send customer order confirmation for Order #{order_id}: {safe_err}")

        if db is not None:
            try:
                await db.orders.update_one(
                    {"id": order_id},
                    {
                        "$set": {
                            "notifications.customer_order_confirmation_error": safe_err,
                            "notifications.customer_order_confirmation_pending": False,
                        }
                    },
                )
            except Exception as db_err:
                logger.warning(
                    f"Failed to persist customer email error state for Order #{order_id}: "
                    f"{_sanitize_resend_error(db_err)}"
                )

        return {
            "status": "error",
            "order_id": order_id,
            "error": safe_err,
        }


async def dispatch_verified_order_emails(
    order: Optional[Dict[str, Any]],
    db=None,
    is_retry: bool = False,
) -> None:
    """
    Dispatch admin and customer confirmation notifications for a verified Paid order.
    When is_retry=True (e.g. duplicate verify or already-paid webhook replay), skip
    customer confirmation for pre-existing historical Paid orders that do not carry
    eligibility/prior-attempt tracking so existing orders are never re-emailed.
    """
    if not order:
        return

    notif = order.get("notifications") or {}

    if not notif.get("admin_new_order_sent"):
        try:
            await send_new_order_admin_notification(order, db)
        except Exception as notify_err:
            logger.warning(f"Resend admin notification error for order {order.get('id')}: {_sanitize_resend_error(notify_err)}")

    if not notif.get("customer_order_confirmation_sent"):
        if is_retry:
            eligible_for_retry = bool(
                notif.get("customer_order_confirmation_eligible")
                or notif.get("customer_order_confirmation_error")
                or (notif.get("customer_order_confirmation_attempts", 0) > 0)
                or not notif.get("admin_new_order_sent")
            )
            if not eligible_for_retry:
                return
        try:
            await send_customer_order_confirmation(order, db)
        except Exception as cust_err:
            logger.warning(
                f"Resend customer confirmation error for order {order.get('id')}: "
                f"{_sanitize_resend_error(cust_err)}"
            )


# =========================================================================
# Customer Authentication Email Templates & Dispatchers
# =========================================================================

async def send_customer_otp_email(email: str, name: str, otp: str) -> Dict[str, Any]:
    """
    Send cryptographically generated 6-digit OTP to customer for email verification.
    """
    if not RESEND_API_KEY:
        if not IS_PRODUCTION:
            logger.info(f"[DEV/TEST] Resend API key not set. Simulated OTP email sent to {email}.")
            return {"success": True, "status": "simulated"}
        logger.error("Resend API key missing in production. Cannot deliver OTP email.")
        return {"success": False, "error": "Email service not configured"}

    safe_name = html.escape(name or "Valued Customer")
    safe_otp = html.escape(str(otp).strip())

    html_content = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Your Verification Code - Dazzle by Dua</title>
</head>
<body style="margin:0;padding:0;background-color:#F5F5F3;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#222;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="padding:40px 15px;background-color:#F5F5F3;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" style="max-width:540px;background:#FFF;border-radius:8px;overflow:hidden;box-shadow:0 4px 16px rgba(0,0,0,0.06);border:1px solid #E5E5E0;" cellspacing="0" cellpadding="0">
          <tr>
            <td style="background-color:#1A1A1A;padding:26px 30px;text-align:center;border-bottom:3px solid #C5A880;">
              <h1 style="margin:0;color:#FFF;font-size:22px;letter-spacing:1.5px;font-weight:600;text-transform:uppercase;">Dazzle by Dua</h1>
              <div style="color:#C5A880;font-size:11px;letter-spacing:2px;text-transform:uppercase;margin-top:4px;">Fine Jewellery</div>
            </td>
          </tr>
          <tr>
            <td style="padding:32px 30px;">
              <div style="font-size:16px;font-weight:600;color:#1A1A1A;margin-bottom:12px;">Dear {safe_name},</div>
              <p style="font-size:14px;line-height:1.6;color:#555;margin:0 0 20px;">
                Thank you for choosing Dazzle by Dua. To complete your account registration, please enter the six-digit verification code below:
              </p>
              
              <div style="background:#FAF8F5;border:1px solid #E2D1B8;border-radius:8px;padding:22px;text-align:center;margin:24px 0;">
                <div style="font-size:32px;font-weight:700;letter-spacing:8px;color:#1A1A1A;font-family:monospace;">
                  {safe_otp}
                </div>
                <div style="font-size:12px;color:#888;margin-top:8px;">
                  This code expires in <strong>5 minutes</strong>.
                </div>
              </div>

              <p style="font-size:13px;line-height:1.6;color:#777;margin:0 0 16px;">
                For your security, never share this code with anyone. Dazzle by Dua representatives will never ask for your verification code.
              </p>
              <p style="font-size:12px;color:#999;margin:0;">
                If you did not request this verification code, you can safely disregard this email.
              </p>
            </td>
          </tr>
          <tr>
            <td style="background-color:#F5F5F3;padding:18px 30px;text-align:center;font-size:11px;color:#888;border-top:1px solid #E5E5E0;">
              &copy; {datetime.datetime.now().year} Dazzle by Dua. All rights reserved.
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    plain_text = f"""DAZZLE BY DUA - FINE JEWELLERY
Email Verification Code

Dear {name or 'Valued Customer'},

Your six-digit verification code is: {otp}

This code expires in 5 minutes.
Never share this code with anyone.

If you did not request this code, you can safely ignore this email.

(c) {datetime.datetime.now().year} Dazzle by Dua.
"""

    resend.api_key = RESEND_API_KEY
    params = {
        "from": RESEND_FROM_EMAIL,
        "to": [email],
        "subject": "Your Verification Code – Dazzle by Dua",
        "html": html_content,
        "text": plain_text
    }

    try:
        response = await asyncio.to_thread(resend.Emails.send, params)
        res_id = response.get("id") if isinstance(response, dict) else getattr(response, "id", None)
        logger.info(f"OTP verification email sent to {email} (ID: {res_id})")
        return {"success": True, "id": res_id}
    except Exception as e:
        logger.error(f"Failed to send customer OTP email to {email}: {e}")
        return {"success": False, "error": str(e)}


async def send_customer_password_reset_email(email: str, name: str, reset_link: str) -> Dict[str, Any]:
    """
    Send branded password reset link to customer via Resend.
    """
    if not RESEND_API_KEY:
        if not IS_PRODUCTION:
            logger.info(f"[DEV/TEST] Resend API key not set. Simulated password reset email for {email}.")
            return {"success": True, "status": "simulated"}
        logger.error("Resend API key missing in production. Cannot deliver password reset email.")
        return {"success": False, "error": "Email service not configured"}

    safe_name = html.escape(name or "Valued Customer")
    safe_link = html.escape(reset_link, quote=True)

    html_content = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Reset Your Password - Dazzle by Dua</title>
</head>
<body style="margin:0;padding:0;background-color:#F5F5F3;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#222;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="padding:40px 15px;background-color:#F5F5F3;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" style="max-width:540px;background:#FFF;border-radius:8px;overflow:hidden;box-shadow:0 4px 16px rgba(0,0,0,0.06);border:1px solid #E5E5E0;" cellspacing="0" cellpadding="0">
          <tr>
            <td style="background-color:#1A1A1A;padding:26px 30px;text-align:center;border-bottom:3px solid #C5A880;">
              <h1 style="margin:0;color:#FFF;font-size:22px;letter-spacing:1.5px;font-weight:600;text-transform:uppercase;">Dazzle by Dua</h1>
              <div style="color:#C5A880;font-size:11px;letter-spacing:2px;text-transform:uppercase;margin-top:4px;">Fine Jewellery</div>
            </td>
          </tr>
          <tr>
            <td style="padding:32px 30px;">
              <div style="font-size:16px;font-weight:600;color:#1A1A1A;margin-bottom:12px;">Dear {safe_name},</div>
              <p style="font-size:14px;line-height:1.6;color:#555;margin:0 0 20px;">
                We received a request to reset the password for your Dazzle by Dua customer account. Click the button below to choose a new password:
              </p>
              
              <div style="text-align:center;margin:28px 0;">
                <a href="{safe_link}" style="display:inline-block;background-color:#1A1A1A;color:#D4AF7C;border:1px solid #D4AF7C;font-weight:600;font-size:14px;text-decoration:none;padding:14px 32px;border-radius:4px;letter-spacing:1px;text-transform:uppercase;">
                  Reset Password &rarr;
                </a>
              </div>

              <div style="background:#FAF8F5;border-left:3px solid #C5A880;padding:12px 16px;margin:20px 0;font-size:12px;color:#666;">
                This link is valid for <strong>20 minutes</strong> and can only be used once.
              </div>

              <p style="font-size:12px;line-height:1.5;color:#888;margin:20px 0 8px;">
                If the button above does not work, copy and paste this link into your browser:
              </p>
              <div style="font-size:11px;color:#999;word-break:break-all;background:#F9F9F9;padding:8px 10px;border-radius:4px;">
                {safe_link}
              </div>

              <p style="font-size:12px;color:#999;margin-top:20px;">
                If you did not request a password reset, please disregard this email. Your password will remain unchanged.
              </p>
            </td>
          </tr>
          <tr>
            <td style="background-color:#F5F5F3;padding:18px 30px;text-align:center;font-size:11px;color:#888;border-top:1px solid #E5E5E0;">
              &copy; {datetime.datetime.now().year} Dazzle by Dua. All rights reserved.
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    plain_text = f"""DAZZLE BY DUA - FINE JEWELLERY
Password Reset Request

Dear {name or 'Valued Customer'},

We received a request to reset your password. Click or copy the following link to choose a new password:
{reset_link}

This link is valid for 20 minutes and is single-use only.

If you did not request a password reset, you can safely ignore this email.

(c) {datetime.datetime.now().year} Dazzle by Dua.
"""

    resend.api_key = RESEND_API_KEY
    params = {
        "from": RESEND_FROM_EMAIL,
        "to": [email],
        "subject": "Reset Your Password – Dazzle by Dua",
        "html": html_content,
        "text": plain_text
    }

    try:
        response = await asyncio.to_thread(resend.Emails.send, params)
        res_id = response.get("id") if isinstance(response, dict) else getattr(response, "id", None)
        logger.info(f"Password reset email sent to {email} (ID: {res_id})")
        return {"success": True, "id": res_id}
    except Exception as e:
        logger.error(f"Failed to send password reset email to {email}: {e}")
        return {"success": False, "error": str(e)}


async def send_customer_password_changed_notification(email: str, name: str) -> Dict[str, Any]:
    """
    Send notification to customer confirming that their password was successfully changed.
    """
    if not RESEND_API_KEY:
        if not IS_PRODUCTION:
            logger.info(f"[DEV/TEST] Resend API key not set. Simulated Password Changed confirmation for {email}.")
            return {"success": True, "status": "simulated"}
        return {"success": False, "error": "Email service not configured"}

    safe_name = html.escape(name or "Valued Customer")

    html_content = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Password Changed - Dazzle by Dua</title>
</head>
<body style="margin:0;padding:0;background-color:#F5F5F3;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#222;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="padding:40px 15px;background-color:#F5F5F3;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" style="max-width:540px;background:#FFF;border-radius:8px;overflow:hidden;box-shadow:0 4px 16px rgba(0,0,0,0.06);border:1px solid #E5E5E0;" cellspacing="0" cellpadding="0">
          <tr>
            <td style="background-color:#1A1A1A;padding:26px 30px;text-align:center;border-bottom:3px solid #C5A880;">
              <h1 style="margin:0;color:#FFF;font-size:22px;letter-spacing:1.5px;font-weight:600;text-transform:uppercase;">Dazzle by Dua</h1>
              <div style="color:#C5A880;font-size:11px;letter-spacing:2px;text-transform:uppercase;margin-top:4px;">Fine Jewellery</div>
            </td>
          </tr>
          <tr>
            <td style="padding:32px 30px;">
              <div style="font-size:16px;font-weight:600;color:#1A1A1A;margin-bottom:12px;">Dear {safe_name},</div>
              <p style="font-size:14px;line-height:1.6;color:#555;margin:0 0 20px;">
                Your password for Dazzle by Dua was successfully changed. All existing sessions have been signed out for your security.
              </p>
              <div style="background:#E8F5E9;border-left:4px solid #2E7D32;padding:12px 16px;margin:20px 0;font-size:13px;color:#1B5E20;">
                &#10003; Password successfully updated.
              </div>
              <p style="font-size:13px;line-height:1.6;color:#777;margin:0;">
                If you did not perform this change, please contact our support team immediately.
              </p>
            </td>
          </tr>
          <tr>
            <td style="background-color:#F5F5F3;padding:18px 30px;text-align:center;font-size:11px;color:#888;border-top:1px solid #E5E5E0;">
              &copy; {datetime.datetime.now().year} Dazzle by Dua. All rights reserved.
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    plain_text = f"""DAZZLE BY DUA - FINE JEWELLERY
Password Changed Successfully

Dear {name or 'Valued Customer'},

Your password for Dazzle by Dua has been changed successfully. All previous sessions have been signed out.

If you did not perform this change, please contact us immediately.

(c) {datetime.datetime.now().year} Dazzle by Dua.
"""

    resend.api_key = RESEND_API_KEY
    params = {
        "from": RESEND_FROM_EMAIL,
        "to": [email],
        "subject": "Your Password Has Been Changed – Dazzle by Dua",
        "html": html_content,
        "text": plain_text
    }

    try:
        response = await asyncio.to_thread(resend.Emails.send, params)
        res_id = response.get("id") if isinstance(response, dict) else getattr(response, "id", None)
        return {"success": True, "id": res_id}
    except Exception as e:
        logger.error(f"Failed to send password changed notification to {email}: {e}")
        return {"success": False, "error": str(e)}
