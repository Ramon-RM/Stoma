"""
config/database.py
"""
import time
import httpx
from functools import lru_cache
from supabase import create_client, Client
from config.settings import settings
from logs.logger import get_logger

logger = get_logger(__name__)

_RETRYABLE = (
    httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError,
    httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
)


class _RetryClient(httpx.Client):
    """Retries when Supabase/Render has silently closed an idle connection."""
    def send(self, request, **kwargs):
        last = None
        for attempt in range(3):
            try:
                return super().send(request, **kwargs)
            except _RETRYABLE as e:
                last = e
                time.sleep(0.3 * (attempt + 1))
        raise last


def _harden(client: Client) -> Client:
    try:
        old = client.postgrest.session
        client.postgrest.session = _RetryClient(
            base_url=old.base_url, headers=old.headers, timeout=old.timeout,
            follow_redirects=True, http2=False,      # HTTP/1.1: dead connections are detected and dropped
            limits=httpx.Limits(max_keepalive_connections=5, keepalive_expiry=15),
        )
    except Exception as e:
        logger.warning(f"[db] could not harden Supabase client: {e}")
    return client


def _opts():
    try:
        from supabase.lib.client_options import ClientOptions
        return ClientOptions(auto_refresh_token=False, persist_session=False)
    except Exception:
        return None


def get_auth_client() -> Client:
    return create_client(settings.SUPABASE_URL, settings.SUPABASE_ANON_KEY, options=_opts())


@lru_cache(maxsize=1)
def get_service_client() -> Client:
    return _harden(create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY, options=_opts()))


def get_anon_client() -> Client:
    return get_service_client()


def health_check() -> dict:
    try:
        get_anon_client().table("health_check").select("id").limit(1).execute()
        return {"supabase": "ok"}
    except Exception as e:
        return {"supabase": "error", "detail": str(e)}