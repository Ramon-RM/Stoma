"""
services/billing/razorpay_service.py
--------------------------------------
All Razorpay operations.

Functions:
  create_order(plan)           → creates Razorpay order, returns order_id + amount
  verify_payment(order_id, payment_id, signature) → True/False
  verify_webhook_signature(body, signature) → True/False

Razorpay flow:
  1. Frontend calls POST /billing/create-order → backend creates order → returns order_id
  2. Frontend opens Razorpay checkout with order_id
  3. User pays → Razorpay calls POST /billing/webhook
  4. Backend verifies signature → adds credits → updates plan
"""

import hmac
import hashlib
import razorpay
from config.settings import settings
from config.constants import Plan, PLAN_PRICE_INR
from logs.logger import get_logger

logger = get_logger(__name__)


def _get_client() -> razorpay.Client:
    return razorpay.Client(
        auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)
    )


def create_order(plan: Plan) -> dict:
    """
    Creates a Razorpay order for the given plan.
    Returns dict with order_id, amount (paise), currency, key_id.
    Raises Exception on Razorpay API failure.
    """
    amount_inr  = PLAN_PRICE_INR[plan]
    amount_paise = amount_inr * 100   # Razorpay uses paise

    client = _get_client()
    order = client.order.create({
        "amount":   amount_paise,
        "currency": "INR",
        "notes": {
            "plan":      plan.value,
            "product":   "AppStoma",
        }
    })

    logger.info(f"Razorpay order created: {order['id']} plan={plan} amount=₹{amount_inr}")
    return {
        "order_id":   order["id"],
        "amount":     amount_paise,
        "currency":   "INR",
        "key_id":     settings.RAZORPAY_KEY_ID,
        "plan":       plan.value,
        "amount_inr": amount_inr,
    }


def verify_payment(order_id: str, payment_id: str, signature: str) -> bool:
    """
    Verifies Razorpay payment signature after checkout completes.
    MUST be called before crediting the user.
    Returns True if signature is valid, False otherwise.
    """
    try:
        body    = f"{order_id}|{payment_id}"
        secret  = settings.RAZORPAY_KEY_SECRET.encode("utf-8")
        computed = hmac.new(secret, body.encode("utf-8"), hashlib.sha256).hexdigest()
        valid = hmac.compare_digest(computed, signature)
        if not valid:
            logger.warning(f"Invalid payment signature for order {order_id}")
        return valid
    except Exception as e:
        logger.error(f"Payment verification error: {e}")
        return False


def verify_webhook_signature(body: bytes, signature: str) -> bool:
    """
    Verifies Razorpay webhook signature.
    body = raw request bytes (do NOT parse JSON before calling this)
    """
    try:
        secret   = settings.RAZORPAY_WEBHOOK_SECRET.encode("utf-8")
        computed = hmac.new(secret, body, hashlib.sha256).hexdigest()
        valid = hmac.compare_digest(computed, signature)
        if not valid:
            logger.warning("Invalid webhook signature")
        return valid
    except Exception as e:
        logger.error(f"Webhook verification error: {e}")
        return False