"""
models/billing.py
-----------------
Pydantic models for billing, Razorpay, and credit management.
"""

from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime


# ── Plan info ──────────────────────────────────────────────────────────────

class PlanInfo(BaseModel):
    """Returned by GET /billing/plans — everything frontend needs to render pricing page."""
    plan: str
    name: str
    price_inr: int
    monthly_credits: int
    tracker_limit: int
    features: list[str]

    @classmethod
    def all_plans(cls) -> list["PlanInfo"]:
        return [
            cls(
                plan="starter", name="Starter",
                price_inr=499, monthly_credits=100, tracker_limit=5,
                features=[
                    "100 credits/month",
                    "Track up to 5 products",
                    "Product Finder",
                    "Margin Calculator",
                    "Email support",
                ],
            ),
            cls(
                plan="growth", name="Growth",
                price_inr=1_499, monthly_credits=400, tracker_limit=20,
                features=[
                    "400 credits/month",
                    "Track up to 20 products",
                    "Product Finder + Competitor Tracker",
                    "Daily alerts",
                    "Priority support",
                ],
            ),
            cls(
                plan="pro", name="Pro",
                price_inr=3_999, monthly_credits=1_200, tracker_limit=75,
                features=[
                    "1,200 credits/month",
                    "Track up to 75 products",
                    "All Phase 1 + Phase 2 features",
                    "Keyword Research",
                    "Sales Estimator",
                    "WhatsApp alerts",
                ],
            ),
            cls(
                plan="scale", name="Scale",
                price_inr=7_999, monthly_credits=3_500, tracker_limit=250,
                features=[
                    "3,500 credits/month",
                    "Track up to 250 products",
                    "All features including AI tools",
                    "Dedicated account manager",
                    "Custom data exports",
                ],
            ),
        ]


# ── Razorpay order flow ────────────────────────────────────────────────────

class CreateOrderRequest(BaseModel):
    """POST /billing/create-order — frontend picks a plan, backend creates Razorpay order."""
    plan: str


class CreateOrderResponse(BaseModel):
    """
    Returned to frontend. Frontend passes order_id + key_id to Razorpay checkout JS.
    On success, Razorpay fires the webhook to /billing/webhook.
    """
    order_id: str                        # Razorpay order ID e.g. "order_xxxx"
    amount: int                          # in paise (INR × 100)
    currency: str = "INR"
    key_id: str                          # Razorpay public key — safe to expose
    plan: str
    plan_name: str


class RazorpayWebhookPayload(BaseModel):
    """
    Razorpay POSTs this to /billing/webhook on payment.captured event.
    We verify the signature with RAZORPAY_WEBHOOK_SECRET before trusting anything.
    """
    entity: str
    account_id: str
    event: str                           # "payment.captured" | "subscription.activated" etc
    payload: dict                        # raw nested payload — we parse inside the route


class PaymentVerifyRequest(BaseModel):
    """
    Frontend sends this after Razorpay checkout completes.
    We verify signature before crediting the user.
    """
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str
    plan: str


# ── Credits ────────────────────────────────────────────────────────────────

class CreditBalance(BaseModel):
    """GET /billing/credits"""
    user_id: str
    balance: int
    plan: str
    monthly_credits: int                 # credits this plan gives per month
    next_reset_date: datetime            # when credits refill


class CreditTransaction(BaseModel):
    """One row in credit history — debit or top-up."""
    id: str
    user_id: str
    amount: int                          # positive = added, negative = deducted
    action: str                          # e.g. "product_search", "monthly_reset", "purchase"
    description: str                     # human readable
    balance_after: int
    created_at: datetime


class BillingHistoryResponse(BaseModel):
    """GET /billing/history"""
    credit_transactions: list[CreditTransaction]
    total_credits_used_this_month: int
    total_credits_added_this_month: int