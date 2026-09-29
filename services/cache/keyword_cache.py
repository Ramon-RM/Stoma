"""
Wraps an existing keyword-research function with Redis WITHOUT editing its internals.
Per-user history is still written on cache hits, so the History tab keeps working.
"""

from services.cache.redis_cache import cached_call, TTL_KEYWORD_RESULT


async def cached_keyword_search(*, key, compute, write_history, response_cls, fallback_terms):
    ran = {"v": False}

    async def _compute():
        ran["v"] = True
        resp = await compute()
        return resp.model_dump(mode="json")

    def _cacheable(d):
        kws = (d or {}).get("keywords") or []
        if not kws:
            return False
        # Don't cache the "autosuggest failed, here are generic variants" fallback
        return not all(k["keyword"] in fallback_terms for k in kws)

    data = await cached_call(key, TTL_KEYWORD_RESULT, _compute, cacheable=_cacheable)

    if not ran["v"] and data:          # served from cache -> still log user's history
        write_history(len(data.get("keywords", [])))

    return response_cls(**data)