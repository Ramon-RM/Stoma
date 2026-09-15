"""
services/auth/global_dependencies.py
------------------------------------------------------------------------------
NEW FILE. services/auth/dependencies.py is not touched — India's
get_current_user is completely unaffected.

Same JWT verification as your existing get_current_user (reuses
verify_access_token by import, not duplicated), but looks up
global_accounts + global_credits instead of profiles/credits.

A user with NO global_accounts row gets plan=None back — that's the "no
active global plan" state (the global equivalent of India's "starter").
This does NOT raise an error by itself: being logged in with no global
plan yet is a completely valid, expected state (e.g. right after signup,
before their first Paddle payment). Routes decide what to do with that —
call require_global_plan() below wherever a route needs to reject it,
the same way your existing Scale-only/Pro-only route gates already work.
"""

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from config.database import get_service_client
from services.auth.jwt_handler import verify_access_token

bearer_scheme = HTTPBearer(auto_error=False)


async def get_current_global_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    """
    Returns: {id, email, marketplace, plan, billing_cycle, credits}.
    marketplace/plan/billing_cycle are None and credits is 0 when the
    user has no global_accounts row yet.

    Raises 401 only if the token itself is missing/invalid/expired —
    same as your existing get_current_user. A missing global_accounts
    row is expected and handled below, not treated as an auth failure.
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

    db = get_service_client()

    # Supabase's .single() raises when zero rows match — that's the
    # NORMAL case for a user with no global plan yet, so it's caught
    # and treated as "no plan" rather than re-raised as an auth error.
    account = None
    try:
        account_res = (
            db.table("global_accounts")
            .select("marketplace, plan, billing_cycle")
            .eq("user_id", user_id)
            .single()
            .execute()
        )
        account = account_res.data
    except Exception:
        account = None

    credits = 0
    if account:
        try:
            credit_res = (
                db.table("global_credits")
                .select("balance")
                .eq("user_id", user_id)
                .single()
                .execute()
            )
            credits = credit_res.data["balance"] if credit_res.data else 0
        except Exception:
            credits = 0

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
    Global has no free tier — "no plan" is a hard stop, not a
    lower-feature tier the way India's Starter still gets basic access.
    """
    if not current_user.get("plan"):
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "error": "no_active_plan",
                "message": "You don't have an active plan for this marketplace yet. Choose a plan to get started.",
            },
        )