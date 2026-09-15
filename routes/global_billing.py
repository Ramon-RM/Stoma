"""
routes/global_billing.py
------------------------------------------------------------------------------
NEW FILE. routes/billing.py (India, Razorpay) is not touched.

  GET  /global/billing/plans        → pricing for a marketplace (public)
  POST /global/billing/checkout     → create a Paddle draft transaction
  POST /global/billing/webhook      → Paddle webhook receiver
  GET  /global/billing/credits      → current balance + plan
  GET  /global/billing/subscription → full billing overview
"""

import json
from fastapi import APIRouter, Depends, HTTPException, Request, Query
from pydantic import BaseModel
from config.database import get_anon_client
from config.global_constants import Marketplace
from services.auth.global_dependencies import get_current_global_user
from services.billing.paddle_service import (
    create_checkout_transaction, verify_webhook_signature, handle_webhook_event,
)
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/global/billing", tags=["global-billing"])


class CheckoutRequest(BaseModel):
    plan: str            # "growth" | "pro" | "scale"
    billing_cycle: str   # "monthly" | "quarterly"


@router.get("/plans")
def plans(marketplace: Marketplace = Query(...)):
    """All plans + pricing for this marketplace. No auth — public pricing page."""
    try:
        db = get_anon_client()
        res = (
            db.table("global_plan_pricing")
            .select("*").eq("marketplace", marketplace.value)
            .order("monthly_price_cents").execute()
        )
        return {"marketplace": marketplace.value, "plans": res.data or []}
    except Exception as e:
        logger.error(f"[global] Plan pricing fetch failed: {e}")
        raise HTTPException(status_code=500, detail="Could not load pricing.")


@router.post("/checkout")
async def checkout(
    body: CheckoutRequest,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """
    Creates a draft Paddle transaction. Frontend opens Paddle.js's checkout
    overlay with the returned transaction_id. Deliberately does NOT call
    require_global_plan() — this route is how a user gets their FIRST
    global plan, so "no plan yet" has to be allowed to reach it.
    """
    try:
        result = await create_checkout_transaction(
            user_id=current_user["id"], email=current_user["email"],
            marketplace=marketplace, plan=body.plan, billing_cycle=body.billing_cycle,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"[paddle] Checkout creation failed: {e}")
        raise HTTPException(status_code=500, detail="Could not start checkout. Please try again.")
    return result


@router.post("/webhook")
async def webhook(request: Request):
    """
    Paddle webhook receiver. Verifies Paddle-Signature before trusting
    anything — same pattern as routes/billing.py's Razorpay webhook.
    Internal failures are logged and swallowed inside handle_webhook_event
    rather than surfaced as a 500 (see that function's docstring).
    """
    raw_body = await request.body()
    signature = request.headers.get("paddle-signature", "")

    if not verify_webhook_signature(raw_body, signature):
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    try:
        event = json.loads(raw_body)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid payload")

    result = await handle_webhook_event(event)
    return {"status": "received", **result}


@router.get("/credits")
def credits(marketplace: Marketplace = Query(...), current_user: dict = Depends(get_current_global_user)):
    return {
        "user_id":     current_user["id"],
        "marketplace": marketplace.value,
        "plan":        current_user.get("plan"),
        "credits":     current_user.get("credits", 0),
    }


@router.get("/subscription")
def subscription(marketplace: Marketplace = Query(...), current_user: dict = Depends(get_current_global_user)):
    try:
        db = get_anon_client()
        res = (
            db.table("global_billing_overview")
            .select("*")
            .eq("user_id", current_user["id"]).eq("marketplace", marketplace.value)
            .single().execute()
        )
        return res.data or {"plan": None, "message": "No active plan on this marketplace yet."}
    except Exception:
        return {"plan": None, "message": "No active plan on this marketplace yet."}