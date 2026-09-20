"""
services/billing/paddle_service.py
------------------------------------------------------------------------------
NEW FILE. services/billing/razorpay_service.py is not touched — India stays
Razorpay/INR-only. Paddle (merchant of record) handles every US/GB charge.

REQUIRES new settings — add to config/settings.py (snippet at the bottom
of this message): PADDLE_API_KEY, PADDLE_WEBHOOK_SECRET, PADDLE_ENVIRONMENT.
ALSO REQUIRES add_global_credits() in global_credit_manager.py — snippet
also at the bottom of this message, since that file currently only has
check/deduct, not add.

Flow:
  1. Frontend: POST /global/billing/checkout {plan, billing_cycle}
     ?marketplace=US|GB.
  2. This file creates a DRAFT Paddle transaction and returns transaction_id.
  3. Frontend opens Paddle.js's checkout overlay with that transaction_id.
     Paddle collects payment and shows local currency automatically.
  4. Paddle POSTs a signed webhook to /global/billing/webhook on every
     lifecycle event. This file verifies the signature, then applies the
     result to global_accounts / global_credits / global_subscriptions.

PRICING MODEL — READ BEFORE RELYING ON THIS:
Uses Paddle's "non-catalog" inline price (unit_price supplied directly on
the transaction, pulled from your own global_plan_pricing table) instead
of pre-created catalog Price objects in the Paddle dashboard. This is a
real, supported Paddle Billing API feature, but it means nothing shows up
as named products in Paddle's own dashboard — everything prices itself
from your database at checkout time. Swap _build_price_object() for a
price_id lookup if you'd rather manage prices in Paddle's UI; nothing
else in this file needs to change either way.

BILLING MODEL: both monthly and quarterly are modeled as ONE-TIME
transactions that grant a lump credit sum for the period, not
Paddle-managed auto-renewing subscriptions — renewal is a fresh checkout
at the end of the period. This matches the Launch Pass being a discrete
3-month purchase. If you want true auto-renewal later, that's a change to
_build_price_object() (add a billing_cycle interval) plus handling
`subscription.*` events instead of relying on `transaction.completed`
alone.

CURRENCY: transactions are always created in USD; Paddle auto-converts
and displays GBP to UK buyers at checkout (merchant of record) — same
convention already noted in db/032_global_marketplace_foundation.sql.

UNVERIFIED: the amount_cents extraction in _handle_transaction_completed
(`data.details.totals.total`) is based on Paddle's documented transaction
shape, not a live payload. Doesn't affect credit-granting logic (that
reads from your own global_plan_pricing table), only the stored
amount_cents audit value — check it against one real sandbox webhook.
"""

import hashlib
import hmac
import time
from datetime import datetime, timezone, timedelta
from typing import Optional
import httpx
from config.database import get_anon_client, get_service_client
from config.settings import settings
from config.global_constants import Marketplace
from services.billing.global_credit_manager import add_global_credits
from logs.logger import get_logger

logger = get_logger(__name__)

_PADDLE_API_BASE = {
    "sandbox":    "https://sandbox-api.paddle.com",
    "production": "https://api.paddle.com",
}
_TIMEOUT = 20.0


def _api_base() -> str:
    return _PADDLE_API_BASE.get(settings.PADDLE_ENVIRONMENT, _PADDLE_API_BASE["sandbox"])


def _headers() -> dict:
    return {"Authorization": f"Bearer {settings.PADDLE_API_KEY}", "Content-Type": "application/json"}


# ── 1. Checkout creation ────────────────────────────────────────────────────

async def create_checkout_transaction(
    user_id: str, email: str, marketplace: Marketplace, plan: str, billing_cycle: str,
) -> dict:
    """
    Creates a draft Paddle transaction using a real Paddle price_id (looked
    up from global_plan_pricing), not an inline non-catalog price. Returns
    {"transaction_id", "amount_cents", "currency", "plan", "billing_cycle"}
    for the frontend to hand to Paddle.js's checkout overlay.
    """
    pricing = _get_plan_pricing(marketplace, plan)
    if not pricing:
        raise ValueError(f"No pricing found for {plan} [{marketplace.value}].")
    if billing_cycle not in ("monthly", "quarterly"):
        raise ValueError("billing_cycle must be 'monthly' or 'quarterly'.")

    price_id = (
        pricing.get("paddle_price_id_monthly") if billing_cycle == "monthly"
        else pricing.get("paddle_price_id_quarterly")
    )
    if not price_id:
        raise ValueError(
            f"No Paddle price_id set for {plan}/{billing_cycle} [{marketplace.value}] — "
            f"create the Price in Paddle's dashboard and save its pri_... ID into "
            f"global_plan_pricing first."
        )

    amount_cents = (
        pricing["monthly_price_cents"] if billing_cycle == "monthly"
        else pricing["quarterly_price_cents"]
    )

    payload = {
        "items": [{"price_id": price_id, "quantity": 1}],
        "customer": {"email": email},
        "custom_data": {
            "user_id": user_id, "marketplace": marketplace.value,
            "plan": plan, "billing_cycle": billing_cycle,
        },
        "collection_mode": "automatic",
    }

    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.post(f"{_api_base()}/transactions", headers=_headers(), json=payload)

    if resp.status_code not in (200, 201):
        logger.error(f"[paddle] Transaction create failed {resp.status_code}: {resp.text[:300]}")
        raise ValueError("Could not start checkout. Please try again.")

    data = resp.json().get("data", {})
    return {
        "transaction_id": data.get("id"),
        "amount_cents":   amount_cents,
        "currency":       pricing.get("currency", "USD"),
        "plan":           plan,
        "billing_cycle":  billing_cycle,
    }


def _build_price_object(plan: str, billing_cycle: str, amount_cents: int) -> dict:
    label = "3-Month Launch Pass" if billing_cycle == "quarterly" else "Monthly"
    return {
        "price": {
            "description": f"AppStoma Global — {plan.title()} ({label})",
            "unit_price": {"amount": str(amount_cents), "currency_code": "USD"},
            "quantity": {"minimum": 1, "maximum": 1},
        },
        "quantity": 1,
    }


def _get_plan_pricing(marketplace: Marketplace, plan: str) -> Optional[dict]:
    try:
        db = get_anon_client()
        res = (
            db.table("global_plan_pricing")
            .select("*").eq("marketplace", marketplace.value).eq("plan", plan)
            .single().execute()
        )
        return res.data
    except Exception as e:
        logger.warning(f"[paddle] Plan pricing lookup failed: {e}")
        return None


# ── 2. Webhook signature verification ───────────────────────────────────────

def verify_webhook_signature(raw_body: bytes, signature_header: str) -> bool:
    """
    Paddle Billing signs as `Paddle-Signature: ts=<unix>;h1=<hex>` where
    h1 = HMAC-SHA256(webhook_secret, f"{ts}:{raw_body}"). Rejects signatures
    older than 5 minutes to blunt replay attacks.
    """
    try:
        parts = dict(p.split("=", 1) for p in signature_header.split(";") if "=" in p)
        ts, h1 = parts.get("ts"), parts.get("h1")
        if not ts or not h1:
            return False
        if abs(time.time() - int(ts)) > 300:
            logger.warning("[paddle] Webhook signature timestamp too old — possible replay")
            return False

        signed_payload = f"{ts}:{raw_body.decode('utf-8')}"
        secret = settings.PADDLE_WEBHOOK_SECRET.encode("utf-8")
        computed = hmac.new(secret, signed_payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(computed, h1)
    except Exception as e:
        logger.error(f"[paddle] Webhook signature verification error: {e}")
        return False


# ── 3. Webhook event handling ───────────────────────────────────────────────

async def handle_webhook_event(event: dict) -> dict:
    """
    Never raises — a webhook handler that 500s makes Paddle retry
    indefinitely, so failures are logged and swallowed here, same
    "degrade, don't block" convention as the rest of the global_* files.
    """
    event_type = event.get("event_type", "")
    data = event.get("data", {})
    try:
        if event_type == "transaction.completed":
            return await _handle_transaction_completed(data)
        if event_type == "subscription.canceled":
            return _handle_subscription_canceled(data)
        if event_type == "subscription.payment_failed":
            return _handle_payment_failed(data)
        logger.info(f"[paddle] Ignored event type: {event_type}")
        return {"status": "ignored", "event_type": event_type}
    except Exception as e:
        logger.error(f"[paddle] Webhook handling failed for {event_type}: {e}")
        return {"status": "error", "event_type": event_type}


async def _handle_transaction_completed(data: dict) -> dict:
    """
    The one event that grants access. Reads user_id/marketplace/plan/
    billing_cycle back from custom_data set at checkout — this is why
    every transaction we create carries it.
    """
    custom = data.get("custom_data") or {}
    user_id, marketplace = custom.get("user_id"), custom.get("marketplace")
    plan, billing_cycle = custom.get("plan"), custom.get("billing_cycle")
    transaction_id = data.get("id")

    if not all([user_id, marketplace, plan, billing_cycle]):
        logger.error(f"[paddle] transaction.completed missing custom_data: {custom}")
        return {"status": "error", "reason": "missing_custom_data"}

    pricing = _get_plan_pricing(Marketplace(marketplace), plan)
    if not pricing:
        logger.error(f"[paddle] No pricing row for {plan} [{marketplace}] on transaction {transaction_id}")
        return {"status": "error", "reason": "pricing_not_found"}

    # EARLY-RENEWAL GUARD (flagged as a TODO in 032_global_marketplace_foundation.sql):
    # same plan+cycle repurchased before the current period's credits have
    # expired looks like an early top-up attempt, not a genuine new period.
    # Still record the payment; don't double-grant credits. A plan CHANGE
    # always grants in full — that's a real new charge for a different tier.
    existing = _get_existing_account(user_id)
    is_same_plan_early = (
        existing
        and existing.get("plan") == plan
        and existing.get("billing_cycle") == billing_cycle
        and existing.get("next_reset_date")
        and datetime.fromisoformat(str(existing["next_reset_date"]).replace("Z", "+00:00")) > datetime.now(timezone.utc)
    )

    credits = pricing["quarterly_credits"] if billing_cycle == "quarterly" else pricing["monthly_credits"]
    period_days = 90 if billing_cycle == "quarterly" else 30
    next_reset = datetime.now(timezone.utc) + timedelta(days=period_days)

    db = get_service_client()

    db.table("global_accounts").upsert({
        "user_id": user_id, "marketplace": marketplace,
        "plan": plan, "billing_cycle": billing_cycle,
    }, on_conflict="user_id").execute()

    if is_same_plan_early:
        logger.warning(
            f"[paddle] Blocked early-renewal credit grant: user={user_id} plan={plan} "
            f"[{marketplace}] — payment recorded, credits NOT re-granted before {existing.get('next_reset_date')}"
        )
    else:
        add_global_credits(
            user_id=user_id, amount=credits, action="paddle_plan_purchase",
            description=f"Plan activated: {plan} {billing_cycle} [{marketplace}] — {credits} credits",
            reference_id=transaction_id,
        )
        db.table("global_credits").update({
            "marketplace":       marketplace,
            "monthly_allowance": credits,
            "next_reset_date":   next_reset.isoformat(),
            "last_renewed_at":   datetime.now(timezone.utc).isoformat(),
        }).eq("user_id", user_id).execute()

    amount_cents = int((data.get("details", {}) or {}).get("totals", {}).get("total", 0) or 0)

    db.table("global_subscriptions").insert({
        "user_id":                user_id,
        "marketplace":            marketplace,
        "paddle_subscription_id": data.get("subscription_id"),
        "paddle_customer_id":     data.get("customer_id"),
        "plan":                   plan,
        "billing_cycle":          billing_cycle,
        "status":                 "active",
        "amount_cents":           amount_cents,
        "currency":               data.get("currency_code", "USD"),
        "current_period_start":   datetime.now(timezone.utc).isoformat(),
        "current_period_end":     next_reset.isoformat(),
    }).execute()

    logger.info(f"[paddle] Plan activated: user={user_id} plan={plan} [{marketplace}] credits_granted={not is_same_plan_early}")
    return {"status": "ok", "credits_granted": not is_same_plan_early}


def _handle_subscription_canceled(data: dict) -> dict:
    user_id = (data.get("custom_data") or {}).get("user_id")
    if not user_id:
        return {"status": "error", "reason": "missing_custom_data"}
    db = get_service_client()
    db.table("global_subscriptions").update({
        "status": "cancelled", "cancelled_at": datetime.now(timezone.utc).isoformat(),
    }).eq("user_id", user_id).eq("status", "active").execute()
    logger.info(f"[paddle] Subscription cancelled: user={user_id}")
    return {"status": "ok"}


def _handle_payment_failed(data: dict) -> dict:
    user_id = (data.get("custom_data") or {}).get("user_id")
    if not user_id:
        return {"status": "error", "reason": "missing_custom_data"}
    db = get_service_client()
    db.table("global_subscriptions").update({"status": "past_due"}).eq("user_id", user_id).eq("status", "active").execute()
    logger.warning(f"[paddle] Payment failed: user={user_id}")
    return {"status": "ok"}


def _get_existing_account(user_id: str) -> Optional[dict]:
    try:
        db = get_service_client()
        res = (
            db.table("global_billing_overview")
            .select("plan, billing_cycle, next_reset_date")
            .eq("user_id", user_id).single().execute()
        )
        return res.data
    except Exception:
        return None