"""
config/database.py
------------------
Supabase client setup for Stoma backend.

  - get_auth_client()    fresh client per call. ONLY for sign_up / sign_in_with_password.
  - get_service_client() cached, service role. Used for all data reads/writes.
  - get_anon_client()    kept for compatibility; returns the service client.
"""

from supabase import create_client, Client
from functools import lru_cache
from config.settings import settings


def _opts():
    try:
        from supabase.lib.client_options import ClientOptions
        return ClientOptions(auto_refresh_token=False, persist_session=False)
    except Exception:
        return None


def get_auth_client() -> Client:
    """Fresh client per call. ONLY for sign_up / sign_in_with_password. Never cached,
    so one user's session can never leak into other requests."""
    return create_client(settings.SUPABASE_URL, settings.SUPABASE_ANON_KEY, options=_opts())


@lru_cache(maxsize=1)
def get_service_client() -> Client:
    return create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY, options=_opts())


def get_anon_client() -> Client:
    # Every query in this codebase already filters by user_id (or reads shared caches),
    # so data reads go through the service client. Never sign a user in on this client.
    return get_service_client()


def health_check() -> dict:
    """
    Verifies the Supabase connection is alive.
    Called by GET /health on app startup.
    """
    try:
        client = get_anon_client()
        client.table("health_check").select("id").limit(1).execute()
        return {"supabase": "ok"}
    except Exception as e:
        return {"supabase": "error", "detail": str(e)}