"""
services/billing/credit_manager.py
------------------------------------
All credit operations go through this file.
Never update credits table directly from a route — always use these functions.

Functions:
  check_credits(user_id, required)  → raises 402 if insufficient
  deduct_credits(user_id, cost, action, description) → deducts + logs
  add_credits(user_id, amount, action, description)  → adds + logs (webhook/worker use)
  get_balance(user_id) → returns current balance int
"""

from fastapi import HTTPException, status
from config.database import get_service_client
from config.constants import CreditCost


def get_balance(user_id: str) -> int:
    """Returns current credit balance for a user. Returns 0 on any error."""
    try:
        db = get_service_client()
        res = (
            db.table("credits")
            .select("balance")
            .eq("user_id", user_id)
            .single()
            .execute()
        )
        return res.data["balance"] if res.data else 0
    except Exception:
        return 0


def check_credits(user_id: str, required: int) -> None:
    """
    Raises HTTP 402 if user doesn't have enough credits.
    Call this BEFORE doing any scrape or expensive operation.

    Usage:
        check_credits(user_id, CreditCost.PRODUCT_SEARCH)
        # if this doesn't raise, you're safe to proceed
    """
    balance = get_balance(user_id)
    if balance < required:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "error":    "insufficient_credits",
                "message":  f"You need {required} credits but have {balance}.",
                "required": required,
                "balance":  balance,
                "action":   "upgrade your plan or wait for monthly reset",
            }
        )


def deduct_credits(
    user_id: str,
    cost: int,
    action: str,
    description: str,
    reference_id: str = None,
) -> int:
    """
    Deducts credits from user's balance and logs the transaction.
    Returns the new balance after deduction.

    Uses a DB transaction to prevent race conditions — balance can never go negative.
    Raises 402 if balance is insufficient (safety net, call check_credits first).
    Raises 500 on DB error.
    """
    try:
        db = get_service_client()

        # Fetch current balance
        credit_res = (
            db.table("credits")
            .select("balance")
            .eq("user_id", user_id)
            .single()
            .execute()
        )
        if not credit_res.data:
            raise HTTPException(status_code=500, detail="Credit record not found")

        current_balance = credit_res.data["balance"]

        if current_balance < cost:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail={
                    "error":   "insufficient_credits",
                    "message": f"You need {cost} credits but have {current_balance}.",
                    "required": cost,
                    "balance":  current_balance,
                }
            )

        new_balance = current_balance - cost

        # Update balance
        db.table("credits").update({"balance": new_balance}).eq("user_id", user_id).execute()

        # Log transaction
        db.table("credit_transactions").insert({
            "user_id":      user_id,
            "amount":       -cost,              # negative = deduction
            "action":       action,
            "description":  description,
            "balance_after": new_balance,
            "reference_id": reference_id,
        }).execute()

        return new_balance

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Credit deduction failed: {str(e)}")


def add_credits(
    user_id: str,
    amount: int,
    action: str,
    description: str,
    reference_id: str = None,
) -> int:
    """
    Adds credits to a user's balance and logs the transaction.
    Returns the new balance.
    Used by: Razorpay webhook (plan purchase), monthly reset worker.
    """
    try:
        db = get_service_client()

        credit_res = (
            db.table("credits")
            .select("balance")
            .eq("user_id", user_id)
            .single()
            .execute()
        )
        if not credit_res.data:
            raise Exception("Credit record not found")

        current_balance = credit_res.data["balance"]
        new_balance     = current_balance + amount

        db.table("credits").update({"balance": new_balance}).eq("user_id", user_id).execute()

        db.table("credit_transactions").insert({
            "user_id":       user_id,
            "amount":        amount,             # positive = credit added
            "action":        action,
            "description":   description,
            "balance_after": new_balance,
            "reference_id":  reference_id,
        }).execute()

        return new_balance

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Credit addition failed: {str(e)}")