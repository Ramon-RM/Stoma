"""
services/cache/redis_cache.py
Redis is an OPTIMIZATION ONLY. Any failure -> returns None / runs compute() as before.
"""

import asyncio
import json
import time
import uuid
from typing import Any, Awaitable, Callable, Optional

from config.settings import settings
from logs.logger import get_logger

logger = get_logger(__name__)

try:
    import redis.asyncio as aioredis
except Exception:  # package missing -> cache silently disabled
    aioredis = None

PREFIX = "stoma:v1:"          # bump v1 -> v2 to instantly invalidate everything
_COOLDOWN_SEC = 30            # after an error, skip Redis for this long
LOCK_TTL = 120                # must exceed worst-case scrape time (retries)
WAIT_MAX = 90
POLL_SEC = 1.0

TTL_PRODUCT_SEARCH = 6 * 3600       # matches your Postgres search_cache
TTL_KEYWORD_RESULT = 6 * 3600
TTL_KEYWORD_SUGGEST = 3 * 86400

_client = None
_disabled_until = 0.0


def _sanitize_redis_url(raw: str) -> str:
    """
    Upstash's dashboard shows a full CLI command (`redis-cli --tls -u redis://...`)
    right next to the actual URL, and it's an easy copy-paste mistake to grab the
    whole line. This strips that down to just the URL so a bad paste degrades to
    "still works" rather than crashing every request.
    """
    s = raw.strip()
    for token in ("redis-cli", "-u", "--tls"):
        s = s.replace(token, " ")
    s = s.strip()
    # If somehow multiple tokens separated by spaces remain, take the one that
    # actually looks like a URL.
    for part in s.split():
        if part.startswith(("redis://", "rediss://", "unix://")):
            return part
    return s


def _get_client():
    global _client
    if not settings.REDIS_URL or aioredis is None:
        return None
    if time.time() < _disabled_until:
        return None
    if _client is None:
        url = _sanitize_redis_url(settings.REDIS_URL)
        if not url.startswith(("redis://", "rediss://", "unix://")):
            logger.warning(f"[redis] REDIS_URL doesn't look like a valid URL — cache disabled: {url[:20]}...")
            return None
        _client = aioredis.from_url(
            url,
            decode_responses=True,
            socket_timeout=1.5,
            socket_connect_timeout=1.5,
            health_check_interval=30,
        )
    return _client


def _trip(err: Exception) -> None:
    global _disabled_until
    _disabled_until = time.time() + _COOLDOWN_SEC
    logger.warning(f"[redis] error — bypassing Redis for {_COOLDOWN_SEC}s: {err}")


def make_key(*parts) -> str:
    return ":".join(" ".join(str(p).strip().lower().split()) for p in parts)


def _k(key: str) -> str:
    return f"{PREFIX}{key}"


async def get_json(key: str) -> Optional[Any]:
    r = _get_client()
    if r is None:
        return None
    try:
        raw = await r.get(_k(key))
        return json.loads(raw) if raw is not None else None
    except Exception as e:
        _trip(e)
        return None


async def set_json(key: str, value: Any, ttl: int) -> None:
    r = _get_client()
    if r is None:
        return
    try:
        await r.set(_k(key), json.dumps(value, default=str), ex=ttl)
    except Exception as e:
        _trip(e)


async def _try_lock(key: str):
    """Returns (proceed, token). If Redis is unavailable we just proceed."""
    r = _get_client()
    if r is None:
        return True, None
    token = uuid.uuid4().hex
    try:
        ok = await r.set(_k("lock:" + key), token, nx=True, ex=LOCK_TTL)
        return bool(ok), token
    except Exception as e:
        _trip(e)
        return True, None


async def _lock_exists(key: str) -> bool:
    r = _get_client()
    if r is None:
        return False
    try:
        return bool(await r.exists(_k("lock:" + key)))
    except Exception as e:
        _trip(e)
        return False


async def _release(key: str, token: Optional[str]) -> None:
    r = _get_client()
    if r is None or not token:
        return
    try:
        lk = _k("lock:" + key)
        if await r.get(lk) == token:
            await r.delete(lk)
    except Exception as e:
        _trip(e)


async def cached_call(
    key: str,
    ttl: int,
    compute: Callable[[], Awaitable[Any]],
    cacheable: Callable[[Any], bool] = bool,
) -> Any:
    """
    1. Redis hit -> return it.
    2. Miss -> one caller computes (holds a lock); identical concurrent callers
       wait for that result instead of scraping again.
    3. Result stored only if cacheable(result) is True (never cache empties/failures).
    Exceptions from compute() propagate exactly as they did before.
    """
    hit = await get_json(key)
    if hit is not None:
        logger.info(f"[redis] HIT {key}")
        return hit

    got_lock, token = await _try_lock(key)
    if not got_lock:
        logger.info(f"[redis] WAIT (another request is computing) {key}")
        deadline = time.time() + WAIT_MAX
        while time.time() < deadline:
            await asyncio.sleep(POLL_SEC)
            hit = await get_json(key)
            if hit is not None:
                return hit
            if not await _lock_exists(key):
                break  # leader finished/failed without caching -> do it ourselves

    logger.info(f"[redis] MISS {key}")
    try:
        result = await compute()
        try:
            if cacheable(result):
                await set_json(key, result, ttl)
        except Exception as e:
            logger.warning(f"[redis] cacheable/set failed (non-fatal): {e}")
        return result
    finally:
        if got_lock:
            await _release(key, token)