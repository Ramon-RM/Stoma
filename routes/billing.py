"""
routes/billing.py
------------------
Billing endpoints. Pay and use — no free credits.

Endpoints:
  GET  /billing/plans          → all plans with prices
  POST /billing/create-order   → Razorpay order creation
  POST /billing/verify-payment → verify payment, activate plan, add credits
  POST /billing/webhook        → Razorpay webhook backup
  POST /billing/payu/create-order → PayU: save pending payment, return signed checkout form
  POST /billing/payu/callback     → PayU: customer returns here after paying (browser)
  POST /billing/payu/webhook      → PayU: server-to-server result (backup)
  GET  /billing/credits        → current credit balance
  GET  /billing/history        → credit transaction history
"""

import json
from urllib.parse import parse_qs, quote
from decimal import Decimal, InvalidOperation
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from config.database import get_anon_client, get_service_client
from config.constants import Plan, PLAN_PRICE_INR, PLAN_MONTHLY_CREDITS
from services.auth.dependencies import get_current_user
from services.billing.razorpay_service import create_order, verify_payment, verify_webhook_signature
from services.billing.credit_manager import add_credits
from services.billing import payu_service
from models import billing as billing_models
PlanInfo = billing_models.PlanInfo
CreateOrderRequest = billing_models.CreateOrderRequest
CreateOrderResponse = billing_models.CreateOrderResponse
PaymentVerifyRequest = billing_models.PaymentVerifyRequest

from logs.logger import get_logger
from datetime import datetime, timezone, timedelta

logger = get_logger(__name__)
router = APIRouter(prefix="/billing", tags=["billing"])


@router.get("/plans", response_model=list[PlanInfo])
def get_plans():
    """Returns all plans. No auth required — shown on pricing page."""
    return PlanInfo.all_plans()


@router.post("/create-order", response_model=CreateOrderResponse)
async def create_payment_order(
    body: CreateOrderRequest,
    current_user: dict = Depends(get_current_user),
):
    """Step 1: creates Razorpay order. Frontend opens checkout with returned order_id."""
    try:
        order_data = create_order(Plan(body.plan))
    except Exception as e:
        logger.error(f"Razorpay order creation failed: {e}")
        raise HTTPException(status_code=500, detail="Payment gateway error. Please try again.")

    plan_names = {Plan.STARTER: "Starter", Plan.GROWTH: "Growth",
                  Plan.PRO: "Pro", Plan.SCALE: "Scale"}

    return CreateOrderResponse(
        order_id=order_data["order_id"],
        amount=order_data["amount"],
        currency="INR",
        key_id=order_data["key_id"],
        plan=body.plan,
        plan_name=plan_names[Plan(body.plan)],
    )


@router.post("/verify-payment")
async def verify_and_activate(
    body: PaymentVerifyRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Step 2: verifies Razorpay payment signature.
    On success: updates plan, sets credits, records subscription.
    """
    user_id = current_user["id"]

    if not verify_payment(body.razorpay_order_id, body.razorpay_payment_id, body.razorpay_signature):
        raise HTTPException(status_code=400, detail="Payment verification failed. Contact support.")

    plan    = Plan(body.plan)
    credits = PLAN_MONTHLY_CREDITS[plan]
    
    try:
        db         = get_service_client()
        next_reset = (datetime.now(timezone.utc).replace(day=1) + timedelta(days=32)).replace(day=1)

        # Update plan
        db.table("profiles").update({"plan": plan.value}).eq("id", user_id).execute()

        # Set credits — replace balance completely (paid, not additive)
        db.table("credits").update({
            "balance":           credits,
            "monthly_allowance": credits,
            "next_reset_date":   next_reset.isoformat(),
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

        # Log it
        add_credits(
            user_id=user_id,
            amount=credits,
            action="plan_purchase",
            description=f"Plan activated: {plan.value} — {credits} credits",
            reference_id=body.razorpay_payment_id,
        )

        logger.info(f"Plan activated: user={user_id} plan={plan} credits={credits}")
        return {
            "success": True,
            "plan":    plan.value,
            "credits": credits,
            "message": f"Welcome to {plan.value.title()}! {credits} credits added.",
        }

    except Exception as e:
        logger.error(f"Plan activation failed for {user_id}: {e}")
        raise HTTPException(status_code=500, detail="Plan activation failed. Contact support with your payment ID.")


@router.post("/webhook")
async def razorpay_webhook(request: Request):
    """Razorpay webhook — set URL in Razorpay dashboard, event: payment.captured"""
    body      = await request.body()
    signature = request.headers.get("x-razorpay-signature", "")

    if not verify_webhook_signature(body, signature):
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    try:
        payload  = json.loads(body)
        event    = payload.get("event")
        if event != "payment.captured":
            return {"status": "ignored", "event": event}

        payment  = payload["payload"]["payment"]["entity"]
        notes    = payment.get("notes", {})
        plan_str = notes.get("plan")
        if plan_str:
            logger.info(f"Webhook captured: payment={payment['id']} plan={plan_str}")
        return {"status": "ok"}
    except Exception as e:
        logger.error(f"Webhook error: {e}")
        return {"status": "error"}



# ══════════════════════════════════════════════════════════════════════════
# PayU (India)
# ══════════════════════════════════════════════════════════════════════════

PAYU_PLANS = {Plan.PRO: "Pro", Plan.SCALE: "Scale"}     # India has no Growth plan


class PayuOrderRequest(BaseModel):
    plan: str
    phone: str


def _activate_plan(user_id: str, plan: Plan, txnid: str, mihpayid: str) -> int:
    """Same activation as the Razorpay flow: plan, credits, subscription row, credit log."""
    credits = PLAN_MONTHLY_CREDITS[plan]
    db = get_service_client()
    now = datetime.now(timezone.utc)
    next_reset = (now.replace(day=1) + timedelta(days=32)).replace(day=1)

    db.table("profiles").update({"plan": plan.value}).eq("id", user_id).execute()
    db.table("credits").update({
        "balance":           credits,
        "monthly_allowance": credits,
        "next_reset_date":   next_reset.isoformat(),
    }).eq("user_id", user_id).execute()
    db.table("subscriptions").insert({
        "user_id":              user_id,
        "payu_txnid":           txnid,
        "payu_mihpayid":        mihpayid,
        "plan":                 plan.value,
        "status":               "active",
        "amount_inr":           PLAN_PRICE_INR[plan],
        "current_period_start": now.isoformat(),
        "current_period_end":   next_reset.isoformat(),
    }).execute()
    add_credits(
        user_id=user_id,
        amount=credits,
        action="plan_purchase",
        description=f"Plan activated: {plan.value} — {credits} credits (PayU)",
        reference_id=mihpayid or txnid,
    )
    logger.info(f"PayU plan activated: user={user_id} plan={plan.value} txn={txnid}")
    return credits


def _process_payu(form: dict) -> tuple[str, str, str]:
    """
    Handles one PayU result (browser callback or webhook). Safe to run twice for the same payment.
    Returns (state, plan, reason): state is "success", "failed", "pending" or "invalid".
    """
    txnid = (form.get("txnid") or "").strip()
    if not txnid:
        return "invalid", "", "missing transaction id"
    if not payu_service.response_hash_ok(form):
        return "invalid", "", "signature mismatch"

    db = get_service_client()
    res = db.table("payu_transactions").select("*").eq("txnid", txnid).limit(1).execute()
    row = (res.data or [None])[0]
    if not row:
        logger.warning(f"PayU result for unknown txn {txnid}")
        return "invalid", "", "unknown transaction"

    plan_str = row["plan"]
    mihpayid = form.get("mihpayid", "")
    pay_status = (form.get("status") or "").lower()

    if row["status"] == "success":
        return "success", plan_str, ""
    if row["status"] == "processing":
        return "pending", plan_str, "being confirmed"

    if pay_status != "success":
        reason = form.get("error_Message") or form.get("error") or pay_status or "payment not completed"
        db.table("payu_transactions").update({
            "status": "failed", "mihpayid": mihpayid, "error_message": str(reason)[:300],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("txnid", txnid).execute()
        return "failed", plan_str, str(reason)

    # Paid. The amount and key must match what we created, never what the browser claims.
    try:
        paid = Decimal(str(form.get("amount", "0")))
    except InvalidOperation:
        paid = Decimal(0)
    if paid != Decimal(str(row["amount_inr"])) or form.get("key") != payu_service.key():
        logger.error(f"PayU amount/key mismatch txn={txnid} paid={paid} expected={row['amount_inr']}")
        db.table("payu_transactions").update({
            "status": "failed", "mihpayid": mihpayid, "error_message": "amount mismatch",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("txnid", txnid).execute()
        return "invalid", plan_str, "amount mismatch"

    # Second check straight with PayU. Only an explicit "not success" stops us.
    confirmed = payu_service.verify_with_payu(txnid)
    if confirmed is not None and confirmed != "success":
        logger.error(f"PayU verify API says {confirmed} for txn {txnid}")
        return "pending", plan_str, f"PayU status: {confirmed}"

    # Claim it, so a callback and a webhook arriving together cannot both activate.
    claim = (
        db.table("payu_transactions")
        .update({"status": "processing", "mihpayid": mihpayid,
                 "payment_mode": form.get("mode", ""), "updated_at": datetime.now(timezone.utc).isoformat()})
        .eq("txnid", txnid)
        .in_("status", ["pending", "failed", "activation_failed"])
        .execute()
    )
    if not claim.data:
        return "pending", plan_str, "being confirmed"

    try:
        _activate_plan(row["user_id"], Plan(plan_str), txnid, mihpayid)
    except Exception as e:
        logger.error(f"PayU activation FAILED after payment txn={txnid} user={row['user_id']}: {e}")
        db.table("payu_transactions").update({
            "status": "activation_failed", "error_message": str(e)[:300],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).eq("txnid", txnid).execute()
        return "pending", plan_str, "activation will be retried"

    db.table("payu_transactions").update({
        "status": "success", "activated_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }).eq("txnid", txnid).execute()
    return "success", plan_str, ""


async def _read_payu_body(request: Request) -> dict:
    raw = await request.body()
    ctype = request.headers.get("content-type", "")
    if "json" in ctype:
        data = json.loads(raw or b"{}")
        return {k: ("" if v is None else str(v)) for k, v in data.items()}
    return {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "ignore"), keep_blank_values=True).items()}


@router.post("/payu/create-order")
async def payu_create_order(body: PayuOrderRequest, current_user: dict = Depends(get_current_user)):
    """Step 1: saves a pending payment and returns the signed form the browser posts to PayU."""
    if not payu_service.is_configured():
        raise HTTPException(status_code=503, detail="Online payment is not set up yet. Please contact our sales team.")
    try:
        plan = Plan(body.plan)
    except ValueError:
        raise HTTPException(status_code=400, detail="Unknown plan.")
    if plan not in PAYU_PLANS:
        raise HTTPException(status_code=400, detail="This plan is not available in India.")
    phone = "".join(ch for ch in body.phone if ch.isdigit())[-10:]
    if len(phone) != 10 or phone[0] not in "6789":
        raise HTTPException(status_code=400, detail="Enter a valid 10 digit mobile number.")

    amount_inr = PLAN_PRICE_INR[plan]
    txnid = payu_service.new_txnid()
    email = current_user["email"]
    try:
        get_service_client().table("payu_transactions").insert({
            "txnid": txnid, "user_id": current_user["id"], "plan": plan.value,
            "amount_inr": amount_inr, "status": "pending",
        }).execute()
    except Exception as e:
        logger.error(f"PayU order save failed: {e}")
        raise HTTPException(status_code=500, detail="Could not start the payment. Please try again.")

    checkout = payu_service.build_checkout(
        txnid=txnid, amount_inr=amount_inr, productinfo=f"Sellsi {PAYU_PLANS[plan]} Plan",
        firstname=payu_service.clean_name(current_user.get("full_name"), email),
        email=email, phone=phone, plan=plan.value,
    )
    logger.info(f"PayU order created: txn={txnid} user={current_user['id']} plan={plan.value} amount=₹{amount_inr}")
    return checkout


@router.post("/payu/callback")
async def payu_callback(request: Request):
    """The customer's browser lands here after paying (or cancelling). Always ends with a redirect to the billing page."""
    base = f"{payu_service.frontend_url()}/billing"
    try:
        form = await _read_payu_body(request)
        state, plan, reason = await run_in_threadpool(_process_payu, form)
    except Exception as e:
        logger.error(f"PayU callback error: {e}")
        state, plan, reason, form = "pending", "", "error", {}
    url = f"{base}?payu={state}&plan={quote(plan)}&txn={quote(form.get('txnid', ''))}"
    if state in ("failed", "invalid") and reason:
        url += f"&reason={quote(reason[:80])}"
    return RedirectResponse(url, status_code=303)


@router.post("/payu/webhook")
async def payu_webhook(request: Request):
    """
    PayU server-to-server result. In the PayU dashboard: Developer, Webhooks,
    add this URL for Successful and Failed payment events.
    """
    try:
        form = await _read_payu_body(request)
        state, _, reason = await run_in_threadpool(_process_payu, form)
        return {"status": state, "reason": reason}
    except Exception as e:
        logger.error(f"PayU webhook error: {e}")
        return {"status": "error"}


@router.get("/credits")
async def get_credits(current_user: dict = Depends(get_current_user)):
    """Returns current credit balance."""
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
    """Returns last 50 credit transactions."""
    try:
        db  = get_anon_client()
        res = (
            db.table("credit_transactions")
            .select("*")
            .eq("user_id", current_user["id"])
            .order("created_at", desc=True)
            .limit(50)
            .execute()
        )
        return {"transactions": res.data or []}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))