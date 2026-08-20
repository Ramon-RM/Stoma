"""
config/database.py
------------------
Supabase client setup for Stoma backend (It's important).

Two clients:
  - anon_client   → uses SUPABASE_ANON_KEY.  For operations scoped to the
                    logged-in user (RLS enforced). Used in most routes.
  - service_client → uses SUPABASE_SERVICE_ROLE_KEY. Bypasses RLS.
                    ONLY used in workers, webhooks, admin ops. Never expose
                    this key to the frontend.

Usage:
    from config.database import get_anon_client, get_service_client

    # inside a route (user-scoped)
    db = get_anon_client()
    result = db.table("products").select("*").eq("user_id", user_id).execute()

    # inside a worker / webhook
    db = get_service_client()
    db.table("credits").update({"balance": 500}).eq("user_id", uid).execute()
"""

from supabase import create_client, Client
from functools import lru_cache
from config.settings import settings


@lru_cache(maxsize=1)
def get_anon_client() -> Client:
    """
    Returns a cached Supabase client using the anon (public) key.
    Row Level Security is active — users only see their own data.
    Safe to use in all API routes.
    """
    return create_client(
        supabase_url=settings.SUPABASE_URL,
        supabase_key=settings.SUPABASE_ANON_KEY,
    )


@lru_cache(maxsize=1)
def get_service_client() -> Client:
    """
    Returns a cached Supabase client using the service role key.
    Bypasses Row Level Security completely.
    Use ONLY in:
      - Razorpay webhook (credit top-up after payment)
      - Cron workers (BSR refresh, alert checker)
      - Admin operations
    NEVER pass this client to user-facing routes.
    """
    return create_client(
        supabase_url=settings.SUPABASE_URL,
        supabase_key=settings.SUPABASE_SERVICE_ROLE_KEY,
    )


def health_check() -> dict:
    """
    Verifies the Supabase connection is alive.
    Called by GET /health on app startup.
    Returns a dict so the health route can include it in its JSON response.
    """
    try:
        client = get_anon_client()
        # Lightest possible query — just checks connectivity, returns nothing
        client.table("health_check").select("id").limit(1).execute()
        return {"supabase": "ok"}
    except Exception as e:
        # Don't crash the health endpoint — return the error string
        return {"supabase": "error", "detail": str(e)}