"""
Cached drop-in versions of the two autosuggest scrapers. Same name, same args,
same return type as the originals — only the import line changes in callers.
"""

import json
from services.cache.redis_cache import cached_call, make_key, TTL_KEYWORD_SUGGEST
from services.scraper.brightdata_client import scrape_amazon_suggestions as _raw_in
from services.scraper.global_brightdata_client import scrape_global_amazon_suggestions as _raw_global


def _has_suggestions(raw) -> bool:
    try:
        data = json.loads(raw)
    except Exception:
        return False
    if isinstance(data, list) and len(data) >= 2 and isinstance(data[1], list):
        return len(data[1]) > 0
    if isinstance(data, dict) and isinstance(data.get("suggestions"), list):
        return len(data["suggestions"]) > 0
    return False


async def scrape_amazon_suggestions(keyword: str):
    return await cached_call(
        make_key("sugraw", "IN", keyword), TTL_KEYWORD_SUGGEST,
        lambda: _raw_in(keyword),
        cacheable=lambda r: bool(r) and _has_suggestions(r),
    )


async def scrape_global_amazon_suggestions(keyword: str, marketplace):
    return await cached_call(
        make_key("sugraw", marketplace.value, keyword), TTL_KEYWORD_SUGGEST,
        lambda: _raw_global(keyword, marketplace),
        cacheable=lambda r: bool(r) and _has_suggestions(r),
    )