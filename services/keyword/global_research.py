"""
services/keyword/global_research.py
------------------------------------------------------------------------------
NEW FILE. services/keyword/research.py is not touched — India's Keyword
Research is completely unaffected.

Marketplace-aware counterpart to services/keyword/research.py. Same two
modes (seed keyword -> autosuggest, ASIN -> reverse lookup), same scoring
approach, built against US/UK data instead of India's:

  - Suggestions come from scrape_global_amazon_suggestions() instead of
    the India-only scrape_amazon_suggestions() — this is the function
    flagged UNVERIFIED in global_constants.py (the autosuggest_mkt id).
    Test this specific path against a real US and a real UK keyword
    before trusting Keyword Research results for those markets.

  - Reverse-ASIN lookup scrapes via scrape_global_amazon_product() and
    parses via global_amazon_scraper.parse_product_page(), both already
    marketplace-aware from the Product Finder step.

  - Cache lookup queries global_product_cache (marketplace column)
    instead of product_cache (platform column) — the one place the
    actual query logic had to change, not just which client function
    gets called.

REUSED, NOT DUPLICATED:
  - estimate_search_volume (services/product/sales_estimator.py) —
    proxy based on keyword length + result count, no currency or
    marketplace dependency, nothing to rewrite.
  - _STOPWORDS (services/keyword/research.py) — plain English stopword
    list, not marketplace-specific.
Both imported directly rather than copy-pasted, so a future fix to
either only has to happen once.

get_global_suggestions() and extract_keyword_phrases() are exposed
WITHOUT a leading underscore (unlike their India-only internal
equivalents) because services/keyword/global_expand.py needs to call
them directly — same relationship India's research.py/expand-snippet
already have, just made explicit here since this is a separate file
from day one instead of one file growing an appended section.

History writes go to global_keyword_cache (already created in
032_global_marketplace_foundation.sql) instead of keyword_cache.

KeywordSearchResponse / KeywordMetrics are reused unchanged from
models/keyword.py — same convention as every other global_* service
reusing models/product.py. That model has no marketplace field, so
"platform" is set to the fixed value Platform.AMAZON (global
marketplaces are Amazon-only); the caller already knows which
marketplace it asked for via the query param it sent.
"""

import re
import json
from datetime import datetime, timezone
from typing import Optional
from config.database import get_anon_client, get_service_client
from config.constants import Platform
from config.global_constants import Marketplace
from services.scraper.global_brightdata_client import scrape_global_amazon_product
from services.cache.cached_scrapers import scrape_global_amazon_suggestions
from services.cache.redis_cache import make_key
from services.cache.keyword_cache import cached_keyword_search
from services.scraper.global_amazon_scraper import parse_product_page
from services.product.sales_estimator import estimate_search_volume  # reused, not duplicated
from services.keyword.research import _STOPWORDS  # reused, not duplicated
from models.keyword import KeywordMetrics, KeywordSearchResponse
from logs.logger import get_logger

logger = get_logger(__name__)

ASIN_PATTERN = re.compile(r"^[A-Z0-9]{10}$")


def is_asin(value: str) -> bool:
    """True if the input looks like an Amazon ASIN rather than a search phrase."""
    return bool(ASIN_PATTERN.match(value.strip().upper()))


async def research_global_keywords_uncached(seed_keyword: str, marketplace: Marketplace, user_id: str) -> KeywordSearchResponse:
    raw = seed_keyword.strip()

    if is_asin(raw):
        return await _research_from_asin(raw.upper(), marketplace, user_id)

    return await _research_from_seed(raw, marketplace, user_id)


# ── Mode 1: seed keyword -> autosuggest ─────────────────────────────────────

async def _research_from_seed(seed_keyword: str, marketplace: Marketplace, user_id: str) -> KeywordSearchResponse:
    seed = seed_keyword.lower()

    suggestions = await get_global_suggestions(seed, marketplace)
    if seed not in suggestions:
        suggestions = [seed] + suggestions

    keywords = [_build_metrics(kw, marketplace) for kw in suggestions[:15]]
    keywords = _sort_keywords(keywords)

    _write_history(user_id, seed, marketplace, len(keywords))

    return KeywordSearchResponse(
        seed_keyword=seed_keyword,
        source="seed",
        platform=Platform.AMAZON,   # global marketplaces are Amazon-only
        product_title=None,
        keywords=keywords,
        credits_used=4,
    )


async def get_global_suggestions(seed: str, marketplace: Marketplace) -> list[str]:
    """
    No leading underscore — global_expand.py calls this directly for its
    second-hop widening, same relationship India's research.py/expand
    functions have with each other.
    """
    suggestions: list[str] = []

    try:
        raw = await scrape_global_amazon_suggestions(seed, marketplace)
        if raw:
            suggestions = _parse_amazon_suggestions(raw)
    except Exception as e:
        logger.warning(f"[global] Suggestion scrape failed for '{seed}' [{marketplace.value}]: {e}")

    if not suggestions:
        suggestions = _fallback_variants(seed)

    seen = set()
    cleaned = []
    for s in suggestions:
        s = s.strip().lower()
        if s and s != seed and s not in seen:
            seen.add(s)
            cleaned.append(s)
    return cleaned


def _parse_amazon_suggestions(raw: str) -> list[str]:
    """Same JSON/JSONP shapes India's completion endpoint returns — the format is Amazon-wide, not marketplace-specific."""
    try:
        data = json.loads(raw)
    except Exception:
        return []

    if isinstance(data, list) and len(data) >= 2 and isinstance(data[1], list):
        return [str(t) for t in data[1] if isinstance(t, str)]

    if isinstance(data, dict) and isinstance(data.get("suggestions"), list):
        return [item["value"] for item in data["suggestions"] if isinstance(item, dict) and item.get("value")]

    return []


def _fallback_variants(seed: str) -> list[str]:
    """
    US/UK-appropriate modifiers. India's fallback includes "under 500"
    (a ₹-scale phrasing); swapped for the currency-neutral "budget" here
    so this never surfaces something that reads like a mistranslated
    India string to a US/UK seller.
    """
    modifiers = ["best", "for men", "for women", "waterproof", "budget",
                 "for home", "combo", "set", "small", "large"]
    return [f"{seed} {m}" for m in modifiers]


# ── Mode 2: ASIN -> reverse keyword lookup ──────────────────────────────────

async def _research_from_asin(asin: str, marketplace: Marketplace, user_id: str) -> KeywordSearchResponse:
    try:
        html = await scrape_global_amazon_product(asin, marketplace)
    except Exception as e:
        logger.warning(f"[global] ASIN scrape failed for '{asin}' [{marketplace.value}]: {e}")
        html = None

    if not html:
        return KeywordSearchResponse(
            seed_keyword=asin, source="asin", platform=Platform.AMAZON,
            product_title=None, keywords=[], credits_used=4,
        )

    product = parse_product_page(html, asin, marketplace)
    if not product or not product.get("title"):
        return KeywordSearchResponse(
            seed_keyword=asin, source="asin", platform=Platform.AMAZON,
            product_title=None, keywords=[], credits_used=4,
        )

    title = product.get("title", "")
    bullets = product.get("bullet_points", []) or []
    brand = product.get("brand")

    candidate_phrases = extract_keyword_phrases(title, bullets, brand)

    keywords = [_build_metrics(kw, marketplace) for kw in candidate_phrases[:20]]
    keywords = _sort_keywords(keywords)

    _write_history(user_id, asin, marketplace, len(keywords))

    return KeywordSearchResponse(
        seed_keyword=asin,
        source="asin",
        platform=Platform.AMAZON,
        product_title=title,
        keywords=keywords,
        credits_used=4,
    )


def extract_keyword_phrases(title: str, bullets: list[str], brand: Optional[str] = None) -> list[str]:
    """
    No leading underscore — global_expand.py's ASIN mode needs its own
    wider version but starts from the same word-cleaning rules, so this
    stays importable rather than private.

    2-word and 3-word candidate phrases from a listing's title + bullets.
    Uses the SAME _STOPWORDS as India — English stopwords don't change
    by marketplace.
    """
    sources = [title] + bullets
    phrases: list[str] = []
    seen = set()
    brand_lower = brand.lower() if brand else None

    for line in sources:
        if not line:
            continue
        words = re.findall(r"[a-zA-Z]+", line.lower())
        words = [w for w in words if w not in _STOPWORDS and len(w) > 2]
        if brand_lower:
            words = [w for w in words if w != brand_lower]

        for n in (2, 3):
            for i in range(len(words) - n + 1):
                phrase = " ".join(words[i:i + n])
                if phrase not in seen:
                    seen.add(phrase)
                    phrases.append(phrase)

    return phrases


# ── Shared scoring ───────────────────────────────────────────────────────────

def _build_metrics(keyword: str, marketplace: Marketplace) -> KeywordMetrics:
    word_count = len(keyword.split())
    matching, avg_price, avg_score, comp, revenue_pool, avg_reviews = _lookup_cache_stats(keyword, marketplace)
    volume = 0   # no real search-volume source: the old placeholder (always ~750) is removed

    return KeywordMetrics(
        keyword=keyword,
        word_count=word_count,
        estimated_search_volume=volume,
        competition_level=comp,
        matching_products=matching,
        avg_price=avg_price,
        avg_opportunity_score=avg_score,
        revenue_pool=revenue_pool,
        avg_reviews=avg_reviews,
    )


def _sort_keywords(keywords: list[KeywordMetrics]) -> list[KeywordMetrics]:
    """Same ordering rule as India's version — real cache-backed rows first, then by volume."""
    return sorted(keywords, key=lambda k: (k.matching_products > 0, k.avg_opportunity_score or 0, k.revenue_pool or 0), reverse=True)


def _lookup_cache_stats(keyword: str, marketplace: Marketplace) -> tuple[int, Optional[float], Optional[float], str, Optional[float], Optional[int]]:
    """
    Same word-level OR matching as India's version (see research.py's
    docstring for why a whole-phrase match doesn't work in practice) —
    just querying global_product_cache filtered by marketplace instead
    of product_cache filtered by platform.
    """
    try:
        db = get_anon_client()
        words = [w for w in keyword.split() if len(w) > 2]
        if not words:
            words = [keyword]

        or_filter = ",".join(f"title.ilike.%{w}%" for w in words)

        res = (
            db.table("global_product_cache")
            .select("price, opportunity_score, competition_level, est_monthly_revenue, review_count, bsr, bsr_category")
            .eq("marketplace", marketplace.value)
            .or_(or_filter)
            .limit(50)
            .execute()
        )
        rows = res.data or []
        if not rows:
            return 0, None, None, "unknown", None, None

        prices = [r["price"] for r in rows if r.get("price")]
        scores = [r["opportunity_score"] for r in rows if r.get("opportunity_score")]
        levels = [r["competition_level"] for r in rows if r.get("competition_level")]

        avg_price = round(sum(prices) / len(prices), 2) if prices else None
        avg_score = round(sum(scores) / len(scores), 1) if scores else None

        low, high = levels.count("low"), levels.count("high")
        comp = "low" if low > high else "high" if high > low else ("medium" if levels else "unknown")

        revs = []
        for r in rows:
            v = r.get("est_monthly_revenue")
            if not v and r.get("bsr") and r.get("price"):          # row saved without a revenue figure: derive it from its BSR + price
                try:
                    from services.product.global_sales_estimator import estimate_global_monthly_revenue as _est_rev
                    v = _est_rev(r["bsr"], r["price"], marketplace)
                except Exception:
                    v = None
            if v:
                revs.append(float(v))
        revs_n = [int(r["review_count"]) for r in rows if r.get("review_count") is not None]
        revenue_pool = round(sum(revs), 2) if revs else None
        avg_reviews = round(sum(revs_n) / len(revs_n)) if revs_n else None

        return len(rows), avg_price, avg_score, comp, revenue_pool, avg_reviews

    except Exception as e:
        logger.warning(f"[global] Cache stats lookup failed for '{keyword}' [{marketplace.value}]: {e}")
        return 0, None, None, "unknown", None, None


def _write_history(user_id: str, seed: str, marketplace: Marketplace, result_count: int) -> None:
    try:
        db = get_service_client()
        db.table("global_keyword_cache").insert({
            "user_id":      user_id,
            "marketplace":  marketplace.value,
            "seed_keyword": seed,
            "result_count": result_count,
            "searched_at":  datetime.now(timezone.utc).isoformat(),
        }).execute()
    except Exception as e:
        logger.warning(f"[global] Keyword history write failed (non-fatal): {e}")


def get_global_search_history(user_id: str, marketplace: Marketplace) -> list[dict]:
    try:
        db = get_anon_client()
        res = (
            db.table("global_keyword_cache")
            .select("seed_keyword, marketplace, result_count, searched_at")
            .eq("user_id", user_id)
            .eq("marketplace", marketplace.value)
            .order("searched_at", desc=True)
            .limit(20)
            .execute()
        )
        return res.data or []
    except Exception:
        return []


async def research_global_keywords(seed_keyword: str, marketplace: Marketplace, user_id: str) -> KeywordSearchResponse:
    raw = seed_keyword.strip()
    asin_mode = is_asin(raw)
    seed = raw.upper() if asin_mode else raw.lower()
    return await cached_keyword_search(
        key=make_key("kw2", marketplace.value, "base", seed),
        compute=lambda: research_global_keywords_uncached(seed_keyword, marketplace, user_id),
        write_history=lambda n: _write_history(user_id, seed, marketplace, n),
        response_cls=KeywordSearchResponse,
        fallback_terms=set() if asin_mode else set(_fallback_variants(seed)) | {seed},
    )