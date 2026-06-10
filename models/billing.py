"""
routes/billing.py
------------------
Billing and payment endpoints.

Endpoints:
  GET  /billing/plans          → list all plans with prices and features
  POST /billing/create-order   → create Razorpay order (user selects plan)
  POST /billing/verify-payment → verify after checkout, add credits, update plan
  POST /billing/webhook        → Razorpay webhook (backup payment confirmation)
  GET  /billing/credits        → current credit balance
  GET  /billing/history        → credit transaction history
"""

import json
from fastapi import APIRouter, Depends, HTTPException, Request, status
from config.database import get_anon_client, get_service_client
from config.constants import Plan, PLAN_PRICE_INR, PLAN_MONTHLY_CREDITS, PLAN_TRACKER_LIMIT
from services.auth.dependencies import get_current_user
from services.billing.razorpay_service import create_order, verify_payment, verify_webhook_signature
from services.billing.credit_manager import add_credits, get_balance
from models.billing import (
    PlanInfo, CreateOrderRequest, CreateOrderResponse,
    PaymentVerifyRequest, CreditBalance, BillingHistoryResponse
)
from logs.logger import get_logger
from datetime import datetime, timezone, timedelta

logger = get_logger(__name__)
router = APIRouter(prefix="/billing", tags=["billing"])


@router.get("/plans", response_model=list[PlanInfo])
def get_plans():
    """Returns all available plans. No auth required — shown on pricing page."""
    return PlanInfo.all_plans()


@router.post("/create-order", response_model=CreateOrderResponse)
async def create_payment_order(
    body: CreateOrderRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Step 1 of payment flow.
    Creates a Razorpay order for the selected plan.
    Frontend uses the returned order_id to open Razorpay checkout.
    """
    try:
        order_data = create_order(body.plan)
    except Exception as e:
        logger.error(f"Razorpay order creation failed: {e}")
        raise HTTPException(
            status_code=500,
            detail="Payment gateway error. Please try again."
        )

    plan_names = {
        Plan.STARTER: "Starter",
        Plan.GROWTH:  "Growth",
        Plan.PRO:     "Pro",
        Plan.SCALE:   "Scale",
    }

    return CreateOrderResponse(
        order_id=order_data["order_id"],
        amount=order_data["amount"],
        currency="INR",
        key_id=order_data["key_id"],
        plan=body.plan,
        plan_name=plan_names[body.plan],
    )


@router.post("/verify-payment")
async def verify_and_activate(
    body: PaymentVerifyRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Step 2 of payment flow — called by frontend after Razorpay checkout success.
    Verifies signature → updates plan → adds credits → returns new balance.
    """
    user_id = current_user["id"]

    # Verify signature — NEVER skip this
    if not verify_payment(body.razorpay_order_id, body.razorpay_payment_id, body.razorpay_signature):
        raise HTTPException(status_code=400, detail="Payment verification failed. Contact support.")

    plan    = body.plan
    credits = PLAN_MONTHLY_CREDITS[plan]

    try:
        db = get_service_client()

        # Update user plan in profiles
        db.table("profiles").update({"plan": plan.value}).eq("id", user_id).execute()

        # Update monthly allowance in credits table
        next_reset = (datetime.now(timezone.utc).replace(day=1) + timedelta(days=32)).replace(day=1)
        db.table("credits").update({
            "balance":            credits,
            "monthly_allowance":  credits,
            "next_reset_date":    next_reset.isoformat(),
        }).eq("user_id", user_id).execute()

        # Record subscription
        db.table("subscriptions").insert({
            "user_id":              user_id,
            "razorpay_order_id":    body.razorpay_order_id,
            "razorpay_payment_id":  body.razorpay_payment_id,
            "plan":                 plan.value,
            "status":               "active",
            "amount_inr":           PLAN_PRICE_INR[plan],
            "current_period_start": datetime.now(timezone.utc).isoformat(),
            "current_period_end":   next_reset.isoformat(),
        }).execute()

        # Log credit transaction
        add_credits(
            user_id=user_id,
            amount=credits,
            action="plan_purchase",
            description=f"Plan activated: {plan.value} — {credits} credits added",
            reference_id=body.razorpay_payment_id,
        )

        logger.info(f"Plan activated: user={user_id} plan={plan} credits={credits}")

        return {
            "success":  True,
            "plan":     plan.value,
            "credits":  credits,
            "message":  f"Welcome to {plan.value.title()} plan! {credits} credits added.",
        }

    except Exception as e:
        logger.error(f"Plan activation failed for user {user_id}: {e}")
        raise HTTPException(status_code=500, detail="Plan activation failed. Contact support with your payment ID.")


@router.post("/webhook")
async def razorpay_webhook(request: Request):
    """
    Razorpay webhook — backup payment confirmation.
    Razorpay calls this directly when payment.captured event fires.
    Set webhook URL in Razorpay dashboard: https://stoma.onrender.com/billing/webhook
    Enable event: payment.captured
    """
    body      = await request.body()
    signature = request.headers.get("x-razorpay-signature", "")

    if not verify_webhook_signature(body, signature):
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    try:
        payload = json.loads(body)
        event   = payload.get("event")

        if event != "payment.captured":
            return {"status": "ignored", "event": event}

        payment = payload["payload"]["payment"]["entity"]
        notes   = payment.get("notes", {})
        plan_str = notes.get("plan")

        if not plan_str:
            logger.warning(f"Webhook: no plan in notes for payment {payment['id']}")
            return {"status": "ok"}

        plan = Plan(plan_str)
        logger.info(f"Webhook payment.captured: payment={payment['id']} plan={plan}")
        return {"status": "ok"}

    except Exception as e:
        logger.error(f"Webhook processing error: {e}")
        return {"status": "error"}


@router.get("/credits")
async def get_credits(current_user: dict = Depends(get_current_user)):
    """Returns current credit balance and plan info."""
    user_id = current_user["id"]
    try:
        db  = get_service_client()
        res = (
            db.table("credits")
            .select("balance, monthly_allowance, next_reset_date")
            .eq("user_id", user_id)
            .single()
            .execute()
        )
        data = res.data or {}
        return {
            "user_id":           user_id,
            "balance":           data.get("balance", 0),
            "plan":              current_user["plan"],
            "monthly_allowance": data.get("monthly_allowance", 0),
            "next_reset_date":   data.get("next_reset_date"),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/history")
async def get_history(current_user: dict = Depends(get_current_user)):
    """Returns last 50 credit transactions for the user."""
    user_id = current_user["id"]
    try:
        db  = get_anon_client()
        res = (
            db.table("credit_transactions")
            .select("*")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(50)
            .execute()
        )
        return {"transactions": res.data or []}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))