"""
services/auth/global_dependencies.py
------------------------------------------------------------------------------
Same JWT verification as get_current_user, but looks up global_accounts +
global_credits instead of profiles/credits.

A user with NO global_accounts row gets plan=None back — the "no active global
plan" state. A transient database error is NOT treated as "no plan": it retries
3 times and then returns 503. Only an empty result means "no plan".
"""

import asyncio

from fastapi import Depends, HTTPException, status
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from config.database import get_service_client
from services.auth.jwt_handler import verify_access_token

bearer_scheme = HTTPBearer(auto_error=False)


def _load_global_sync(user_id: str):
    """Returns (account_row_or_None, balance)."""
    db = get_service_client()
    acc = (db.table("global_accounts").select("marketplace, plan, billing_cycle")
           .eq("user_id", user_id).limit(1).execute().data)
    if not acc:
        return None, 0
    c = db.table("global_credits").select("balance").eq("user_id", user_id).limit(1).execute().data
    return acc[0], (c[0].get("balance", 0) if c else 0)


async def get_current_global_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    """
    Returns: {id, email, marketplace, plan, billing_cycle, credits}.
    marketplace/plan/billing_cycle are None and credits is 0 when the
    user has no global_accounts row yet.

    Raises 401 only if the token itself is missing/invalid/expired.
    Raises 503 if the database cannot be reached after 3 tries.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token. Please log in again.",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if not credentials:
        raise credentials_exception

    payload = verify_access_token(credentials.credentials)
    if not payload:
        raise credentials_exception

    user_id: str = payload.get("sub")
    email: str   = payload.get("email", "")

    account, credits, last = None, 0, None
    for attempt in range(3):
        try:
            account, credits = await run_in_threadpool(_load_global_sync, user_id)
            last = None
            break
        except Exception as e:
            last = e
            await asyncio.sleep(0.3 * (attempt + 1))
    if last is not None:
        raise HTTPException(status_code=503, detail="Temporary server problem. Please retry.")

    return {
        "id":            user_id,
        "email":         email,
        "marketplace":   account["marketplace"] if account else None,
        "plan":          account["plan"] if account else None,
        "billing_cycle": account["billing_cycle"] if account else None,
        "credits":       credits,
    }


def require_global_plan(current_user: dict) -> None:
    """
    Call this in any global route that requires an active paid plan.
    Global has no free tier — "no plan" is a hard stop.
    """
    if not current_user.get("plan"):
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "error": "no_active_plan",
                "message": "You don't have an active plan for this marketplace yet. Choose a plan to get started.",
            },
        )