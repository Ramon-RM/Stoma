"""
services/auth/dependencies.py
------------------------------
FastAPI dependency: get_current_user.
Inject into any route that requires authentication.

Usage in a route:
    from services.auth.dependencies import get_current_user

    @router.get("/products/search")
    async def search(
        request: ProductSearchRequest,
        current_user: dict = Depends(get_current_user)
    ):
        user_id = current_user["id"]
        ...

Returns a dict with: id, email, plan, credits
Raises HTTP 401 if token is missing, invalid, or expired.

NOTE: uses get_service_client() (not get_anon_client()) to read profiles/credits.
This is intentional — RLS on these tables requires a per-request user JWT that
Supabase's anon client here never carries, so RLS would otherwise silently return
zero rows for every authenticated request. Every query below already filters by
the verified user_id from the JWT, so this stays scoped to the caller's own data.
"""

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from config.database import get_service_client
from services.auth.jwt_handler import verify_access_token

# Reads Bearer token from Authorization header automatically
bearer_scheme = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    """
    Extracts and validates the JWT from the Authorization header.
    Fetches the user's current plan and credit balance from Supabase.
    Returns a dict the route can use directly.

    Raises 401 if:
      - No Authorization header
      - Token is invalid or expired
      - User no longer exists in DB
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

    # Fetch current plan + credit balance from DB
    # We do this on every request so plan downgrades take effect immediately
    try:
        db = get_service_client()

        profile_res = (
            db.table("profiles")
            .select("id, email, full_name, plan, created_at")
            .eq("id", user_id)
            .single()
            .execute()
        )
        if not profile_res.data:
            raise credentials_exception

        credit_res = (
            db.table("credits")
            .select("balance, monthly_allowance, next_reset_date")
            .eq("user_id", user_id)
            .single()
            .execute()
        )

        profile = profile_res.data
        credits = credit_res.data if credit_res.data else {}

        return {
            "id":               profile["id"],
            "email":            profile["email"],
            "full_name":        profile.get("full_name"),
            "plan":             profile["plan"],
            "credits":          credits.get("balance", 0),
            "monthly_allowance":credits.get("monthly_allowance", 0),
            "next_reset_date":  credits.get("next_reset_date"),
        }

    except HTTPException:
        raise
    except Exception:
        raise credentials_exception