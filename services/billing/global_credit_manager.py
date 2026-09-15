"""
services/billing/global_credit_manager.py
------------------------------------------------------------------------------
NEW FILE. services/billing/credit_manager.py is not touched.

Same functions, same behavior contract as your existing credit_manager.py
— check_credits/deduct_credits/get_balance — just reading and writing
global_credits + global_credit_transactions instead of credits +
credit_transactions. A user has at most one global_accounts row (one
marketplace at a time, per the schema), so these are looked up by
user_id alone, exactly like the original.
"""

from fastapi import HTTPException, status
from config.database import get_service_client


def get_global_balance(user_id: str) -> int:
    """Returns current global credit balance for a user. Returns 0 on any error or if no row exists."""
    try:
        db = get_service_client()
        res = (
            db.table("global_credits")
            .select("balance")
            .eq("user_id", user_id)
            .single()
            .execute()
        )
        return res.data["balance"] if res.data else 0
    except Exception:
        return 0


def check_global_credits(user_id: str, required: int) -> None:
    """Raises HTTP 402 if the user doesn't have enough global credits. Call before any scrape/AI work."""
    balance = get_global_balance(user_id)
    if balance < required:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "error":    "insufficient_credits",
                "message":  f"You need {required} credits but have {balance}.",
                "required": required,
                "balance":  balance,
                "action":   "upgrade your plan or wait for your next credit refresh",
            }
        )

def add_global_credits(
    user_id: str, amount: int, action: str, description: str, reference_id: str = None,
) -> int:
    """Adds credits and logs the transaction. Used by paddle_service.py on transaction.completed."""
    try:
        db = get_service_client()
        credit_res = db.table("global_credits").select("balance, marketplace").eq("user_id", user_id).single().execute()
        if not credit_res.data:
            raise HTTPException(status_code=500, detail="Global credit record not found")

        current_balance = credit_res.data["balance"]
        marketplace = credit_res.data["marketplace"]
        new_balance = current_balance + amount

        db.table("global_credits").update({"balance": new_balance}).eq("user_id", user_id).execute()
        db.table("global_credit_transactions").insert({
            "user_id": user_id, "marketplace": marketplace, "amount": amount,
            "action": action, "description": description,
            "balance_after": new_balance, "reference_id": reference_id,
        }).execute()
        return new_balance
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Global credit addition failed: {str(e)}")    


def deduct_global_credits(
    user_id: str,
    cost: int,
    action: str,
    description: str,
    reference_id: str = None,
) -> int:
    """
    Deducts credits from a user's global balance and logs the transaction.
    Returns the new balance. Raises 402 if insufficient (safety net —
    call check_global_credits first), 500 on DB error.
    """
    try:
        db = get_service_client()

        credit_res = (
            db.table("global_credits")
            .select("balance, marketplace")
            .eq("user_id", user_id)
            .single()
            .execute()
        )
        if not credit_res.data:
            raise HTTPException(status_code=500, detail="Global credit record not found")

        current_balance = credit_res.data["balance"]
        marketplace     = credit_res.data["marketplace"]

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
        db.table("global_credits").update({"balance": new_balance}).eq("user_id", user_id).execute()

        db.table("global_credit_transactions").insert({
            "user_id":       user_id,
            "marketplace":   marketplace,
            "amount":        -cost,
            "action":        action,
            "description":   description,
            "balance_after": new_balance,
            "reference_id":  reference_id,
        }).execute()

        return new_balance

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Global credit deduction failed: {str(e)}")

def add_global_credits(
        user_id: str,
        amount: int,
        action: str,
        description: str,
        reference_id: str = None,
    ) -> int:
        """
        Adds credits to a user's global balance and logs the transaction.
        Mirrors India's add_credits(). Used by the Paddle webhook handler.
        """
        try:
            db = get_service_client()
 
            credit_res = (
                db.table("global_credits")
                .select("balance, marketplace")
                .eq("user_id", user_id)
                .single()
                .execute()
            )
            if not credit_res.data:
                raise Exception("Global credit record not found")
 
            current_balance = credit_res.data["balance"]
            marketplace     = credit_res.data["marketplace"]
            new_balance     = current_balance + amount
 
            db.table("global_credits").update({"balance": new_balance}).eq("user_id", user_id).execute()
 
            db.table("global_credit_transactions").insert({
                "user_id":       user_id,
                "marketplace":   marketplace,
                "amount":        amount,
                "action":        action,
                "description":   description,
                "balance_after": new_balance,
                "reference_id":  reference_id,
            }).execute()
 
            return new_balance
 
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Global credit addition failed: {str(e)}")
 