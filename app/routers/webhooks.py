import json
import hashlib
import logging
import datetime
from fastapi import APIRouter, Request, HTTPException, Header
from pymongo.errors import DuplicateKeyError
from app.database import get_database
import app.razorpay_service as razorpay_service
from app.razorpay_service import verify_razorpay_webhook_signature, is_razorpay_configured

logger = logging.getLogger("dazzle.webhooks")

router = APIRouter(prefix="/api/webhooks", tags=["Webhooks"])


@router.post("/razorpay")
async def handle_razorpay_webhook(
    request: Request,
    x_razorpay_signature: str = Header(None, alias="X-Razorpay-Signature")
):
    """
    Production-ready Razorpay webhook receiver.
    Verifies raw body signature strictly with RAZORPAY_WEBHOOK_SECRET,
    enforces atomic idempotency, validates trusted order total & currency,
    and never downgrades an already confirmed 'Paid' order.
    """
    if not x_razorpay_signature:
        logger.warning("Razorpay webhook received without X-Razorpay-Signature header.")
        raise HTTPException(status_code=400, detail="Missing X-Razorpay-Signature header.")

    raw_body = await request.body()
    if not raw_body:
        raise HTTPException(status_code=400, detail="Empty webhook payload.")

    if not razorpay_service.verify_razorpay_webhook_signature(raw_body=raw_body, signature=x_razorpay_signature):
        logger.warning("Razorpay webhook signature verification failed.")
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")

    try:
        event_payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Malformed JSON payload.")

    event_id = (
        event_payload.get("event_id")
        or event_payload.get("id")
        or request.headers.get("X-Razorpay-Event-Id")
        or f"sha256:{hashlib.sha256(raw_body).hexdigest()}"
    )
    event_name = event_payload.get("event")
    logger.info(f"Received verified Razorpay webhook event: {event_name} (Event ID: {event_id})")

    db = get_database()
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    # Atomic deduplication lock before processing
    try:
        await db.processed_webhooks.insert_one({
            "event_id": event_id,
            "event": event_name,
            "processed_at": now_iso
        })
    except DuplicateKeyError:
        logger.info(f"Webhook event {event_id} has already been processed. Returning 200 OK.")
        return {"status": "ok", "message": "Event already processed", "event": event_name}
    except Exception:
        existing_event = await db.processed_webhooks.find_one({"event_id": event_id})
        if existing_event:
            return {"status": "ok", "message": "Event already processed", "event": event_name}

    if event_name in ["payment.captured", "order.paid"]:
        payment_entity = event_payload.get("payload", {}).get("payment", {}).get("entity", {})
        order_entity = event_payload.get("payload", {}).get("order", {}).get("entity", {})

        if not payment_entity:
            logger.error(f"Webhook {event_name} missing payment entity.")
            return {"status": "error", "message": "Missing payment entity"}

        rzp_order_id = payment_entity.get("order_id") or order_entity.get("id")
        rzp_payment_id = payment_entity.get("id")
        notes = payment_entity.get("notes", {}) or order_entity.get("notes", {})
        internal_order_id = notes.get("order_id") or order_entity.get("receipt")

        order = None
        if internal_order_id:
            order = await db.orders.find_one({"id": internal_order_id})
        if not order and rzp_order_id:
            order = await db.orders.find_one({"razorpay_order_id": rzp_order_id})

        if order:
            if order.get("status") == "Cancelled":
                logger.warning(f"Webhook payment ignored for cancelled order {order['id']}.")
                return {"status": "error", "message": "Order is cancelled"}

            if order.get("razorpay_order_id") and rzp_order_id and order.get("razorpay_order_id") != rzp_order_id:
                logger.error(f"Webhook Razorpay order ID mismatch for order {order['id']}.")
                return {"status": "error", "message": "Order ID mismatch"}

            pay_status_gw = str(payment_entity.get("status") or "").strip().lower()
            if pay_status_gw and pay_status_gw not in ("captured", "authorized"):
                logger.warning(f"Webhook payment status '{pay_status_gw}' is not captured for order {order['id']}.")
                return {"status": "error", "message": "Payment not captured"}

            amount_paise = payment_entity.get("amount")
            if amount_paise is None:
                return {"status": "error", "message": "Missing payment amount"}

            paid_in_rupees = float(amount_paise) / 100.0
            expected_total = float(order.get("total", 0.0))
            if paid_in_rupees <= 0 or abs(expected_total - paid_in_rupees) > 0.05:
                logger.error(
                    f"Webhook amount mismatch for order {order['id']}: expected {expected_total}, got {paid_in_rupees}"
                )
                return {"status": "error", "message": "Amount mismatch"}

            currency = payment_entity.get("currency")
            if not currency or currency.upper() != "INR":
                logger.error(f"Webhook currency mismatch for order {order['id']}: {currency}")
                return {"status": "error", "message": "Currency mismatch"}

            if rzp_payment_id:
                dup_pay = await db.orders.find_one({
                    "razorpay_payment_id": rzp_payment_id,
                    "id": {"$ne": order["id"]}
                })
                if dup_pay:
                    logger.error(f"Duplicate razorpay_payment_id {rzp_payment_id} across orders.")
                    return {"status": "error", "message": "Duplicate payment ID"}

            if order.get("paymentStatus") == "Paid":
                logger.info(f"Order {order['id']} is already marked as Paid.")
                if not order.get("notifications", {}).get("admin_new_order_sent"):
                    try:
                        from app.resend_service import send_new_order_admin_notification
                        await send_new_order_admin_notification(order, db)
                    except Exception as notify_err:
                        logger.warning(f"Resend notification retry error for order {order['id']}: {notify_err}")
            else:
                method = payment_entity.get("method")
                pay_method_label = f"Razorpay ({method.upper()})" if method else "Razorpay Online"
                webhook_set = {
                    "status": "Processing",
                    "paymentStatus": "Paid",
                    "paymentMethod": pay_method_label,
                    "razorpay_payment_id": rzp_payment_id or order.get("razorpay_payment_id"),
                    "razorpay_order_id": rzp_order_id or order.get("razorpay_order_id"),
                    "paid_at": now_iso,
                    "updated_at": now_iso
                }
                if not order.get("customer_email") and order.get("email") and not order.get("is_guest"):
                    webhook_set["customer_email"] = order["email"].strip().lower()

                upd = await db.orders.update_one(
                    {"id": order["id"], "paymentStatus": {"$ne": "Paid"}},
                    {"$set": webhook_set}
                )
                if upd.modified_count > 0:
                    logger.info(f"Order {order['id']} updated to Paid & Processing via webhook {event_name}.")
                    updated_order = await db.orders.find_one({"id": order["id"]})

                    try:
                        from app.routers.orders import reduce_order_inventory, record_coupon_usage
                        await reduce_order_inventory(updated_order, db)
                        await record_coupon_usage(updated_order, db)
                    except Exception as post_err:
                        logger.warning(f"Post-payment processing notice for Order #{order['id']}: {post_err}")

                    try:
                        from app.resend_service import send_new_order_admin_notification
                        await send_new_order_admin_notification(updated_order, db)
                    except Exception as notify_err:
                        logger.warning(f"Resend notification error for order {order['id']}: {notify_err}")

    elif event_name in ["payment.failed"]:
        payment_entity = event_payload.get("payload", {}).get("payment", {}).get("entity", {})
        rzp_order_id = payment_entity.get("order_id")
        rzp_payment_id = payment_entity.get("id")
        notes = payment_entity.get("notes", {})
        internal_order_id = notes.get("order_id")

        order = None
        if internal_order_id:
            order = await db.orders.find_one({"id": internal_order_id})
        if not order and rzp_order_id:
            order = await db.orders.find_one({"razorpay_order_id": rzp_order_id})

        if order:
            if order.get("paymentStatus") == "Paid":
                logger.info(f"Late failure event received for order {order['id']}, but order is already Paid. Ignored.")
            else:
                error_info = {
                    "code": payment_entity.get("error_code"),
                    "description": payment_entity.get("error_description"),
                    "reason": payment_entity.get("error_reason"),
                    "payment_id": rzp_payment_id
                }
                await db.orders.update_one(
                    {"id": order["id"], "paymentStatus": {"$ne": "Paid"}},
                    {
                        "$set": {
                            "paymentStatus": "Failed",
                            "paymentError": error_info,
                            "updated_at": now_iso
                        }
                    }
                )
                logger.info(f"Order {order['id']} marked as Failed via webhook.")

    return {"status": "ok", "event": event_name}
