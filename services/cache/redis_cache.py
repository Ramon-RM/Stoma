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
_COOLDOWN_SEC = 30            # after a RETRY also fails, skip Redis for this long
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
    whole line. This strips that down to just the URL.

    It also upgrades a bare `redis://` scheme to `rediss://` (TLS) — Upstash's
    CLI snippet enables TLS via a separate `--tls` flag rather than the URL
    scheme, but redis-py has no equivalent flag: it decides TLS purely from
    the scheme. Left as `redis://`, the client opens a plain connection to a
    TLS-only port, and Upstash silently closes it — which looks identical to
    an idle-timeout drop, but isn't, and won't be fixed by retrying.
    """
    s = raw.strip()
    for token in ("redis-cli", "-u", "--tls"):
        s = s.replace(token, " ")
    s = s.strip()

    url = None
    for part in s.split():
        if part.startswith(("redis://", "rediss://", "unix://")):
            url = part
            break
    if url is None:
        return s

    if url.startswith("redis://"):
        url = "rediss://" + url[len("redis://"):]

    return url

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
            socket_timeout=2.0,
            socket_connect_timeout=2.0,
            health_check_interval=30,
            retry_on_timeout=True,
        )
    return _client


def _reset_client() -> None:
    """Drops the cached client so the next call reconnects from scratch."""
    global _client
    _client = None


def _trip(err: Exception) -> None:
    global _disabled_until
    _disabled_until = time.time() + _COOLDOWN_SEC
    logger.warning(f"[redis] error — bypassing Redis for {_COOLDOWN_SEC}s: {err}")


async def _run(op_name: str, coro_factory) -> Any:
    """
    Runs one Redis operation. Upstash's free tier closes idle connections
    server-side, so the FIRST command after a gap often fails even though
    Redis itself is healthy — this retries once with a brand-new connection
    before treating it as a real outage. Only a failure on the retry trips
    the cooldown.
    """
    r = _get_client()
    if r is None:
        return None
    try:
        return await coro_factory(r)
    except Exception as e:
        logger.info(f"[redis] {op_name} failed, retrying with a fresh connection: {e}")
        _reset_client()
        r = _get_client()
        if r is None:
            return None
        try:
            return await coro_factory(r)
        except Exception as e2:
            _trip(e2)
            return None


def make_key(*parts) -> str:
    return ":".join(" ".join(str(p).strip().lower().split()) for p in parts)


def _k(key: str) -> str:
    return f"{PREFIX}{key}"


async def get_json(key: str) -> Optional[Any]:
    raw = await _run("GET", lambda r: r.get(_k(key)))
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except Exception as e:
        logger.warning(f"[redis] bad JSON in cache for {key}, ignoring: {e}")
        return None


async def set_json(key: str, value: Any, ttl: int) -> None:
    payload = json.dumps(value, default=str)
    result = await _run("SET", lambda r: r.set(_k(key), payload, ex=ttl))
    if result:
        logger.info(f"[redis] SET {key} (ttl={ttl}s)")


async def _try_lock(key: str):
    """Returns (proceed, token). If Redis is unavailable we just proceed."""
    token = uuid.uuid4().hex
    ok = await _run("LOCK", lambda r: r.set(_k("lock:" + key), token, nx=True, ex=LOCK_TTL))
    if ok is None and _get_client() is None:
        return True, None  # Redis genuinely unavailable -> don't block the request
    return bool(ok), token


async def _lock_exists(key: str) -> bool:
    return bool(await _run("LOCK_CHECK", lambda r: r.exists(_k("lock:" + key))))


async def _release(key: str, token: Optional[str]) -> None:
    if not token:
        return

    async def _op(r):
        lk = _k("lock:" + key)
        if await r.get(lk) == token:
            await r.delete(lk)

    await _run("UNLOCK", _op)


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