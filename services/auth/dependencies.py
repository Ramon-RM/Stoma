"""
services/auth/dependencies.py
------------------------------
FastAPI dependency: get_current_user.
Inject into any route that requires authentication.

Returns a dict with: id, email, plan, credits
Raises HTTP 401 if the token is missing, invalid, or the user no longer exists.
Raises HTTP 503 if the database has a temporary problem (so the frontend retries
instead of logging the user out).

NOTE: uses get_service_client() to read profiles/credits. Every query filters by the
verified user_id from the JWT, so this stays scoped to the caller's own data.
"""

import asyncio

from fastapi import Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from config.database import get_service_client
from services.auth.jwt_handler import verify_access_token

# Reads Bearer token from Authorization header automatically
bearer_scheme = HTTPBearer(auto_error=False)


def _load_user_sync(user_id: str):
    db = get_service_client()
    p = db.table("profiles").select("id, email, full_name, plan, created_at").eq("id", user_id).limit(1).execute().data
    if not p:
        return None
    c = db.table("credits").select("balance, monthly_allowance, next_reset_date").eq("user_id", user_id).limit(1).execute().data
    return p[0], (c[0] if c else {})


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    exc = HTTPException(
        status_code=401,
        detail="Invalid or expired token. Please log in again.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not credentials:
        raise exc
    payload = verify_access_token(credentials.credentials)
    if not payload:
        raise exc
    user_id = payload.get("sub")

    result, last = None, None
    for attempt in range(3):
        try:
            result = await run_in_threadpool(_load_user_sync, user_id)
            last = None
            break
        except Exception as e:
            last = e
            await asyncio.sleep(0.3 * (attempt + 1))
    if last is not None:
        raise HTTPException(status_code=503, detail="Temporary server problem. Please retry.")
    if result is None:
        raise exc
    profile, credits = result
    return {
        "id":                profile["id"],
        "email":             profile["email"],
        "full_name":         profile.get("full_name"),
        "plan":              profile["plan"],
        "credits":           credits.get("balance", 0),
        "monthly_allowance": credits.get("monthly_allowance", 0),
        "next_reset_date":   credits.get("next_reset_date"),
    }