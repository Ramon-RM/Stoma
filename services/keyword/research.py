"""
services/keyword/research.py
------------------------------
Keyword Research — Phase 2.

Two modes, auto-detected from what the user types:
  1. Seed keyword  -> Amazon.in autosuggest + fallback variants, scored
                       against product_cache.
  2. ASIN          -> scrapes that exact product page, extracts candidate
                       keyword phrases from its title + bullet points,
                       scores each one the same way. Reverse-ASIN lookup.
"""

import re
import json
from datetime import datetime, timezone
from typing import Optional
from config.database import get_anon_client, get_service_client
from config.constants import Platform
from services.scraper.brightdata_client import scrape_amazon_product
from services.cache.cached_scrapers import scrape_amazon_suggestions
from services.cache.redis_cache import make_key
from services.cache.keyword_cache import cached_keyword_search
from services.scraper.amazon_scraper import parse_product_page
from services.product.sales_estimator import estimate_search_volume
from models.keyword import KeywordMetrics, KeywordSearchResponse
from logs.logger import get_logger

logger = get_logger(__name__)

ASIN_PATTERN = re.compile(r"^[A-Z0-9]{10}$")


def is_asin(value: str) -> bool:
    """True if the input looks like an Amazon ASIN rather than a search phrase."""
    return bool(ASIN_PATTERN.match(value.strip().upper()))


async def research_keywords_uncached(seed_keyword: str, platform: Platform, user_id: str) -> KeywordSearchResponse:
    raw = seed_keyword.strip()

    if is_asin(raw):
        return await _research_from_asin(raw.upper(), platform, user_id)

    return await _research_from_seed(raw, platform, user_id)


# ── Mode 1: seed keyword -> autosuggest ─────────────────────────────────────

async def _research_from_seed(seed_keyword: str, platform: Platform, user_id: str) -> KeywordSearchResponse:
    seed = seed_keyword.lower()

    suggestions = await _get_suggestions(seed, platform)
    if seed not in suggestions:
        suggestions = [seed] + suggestions

    keywords = [_build_metrics(kw, platform) for kw in suggestions[:15]]
    keywords = _sort_keywords(keywords)

    _write_history(user_id, seed, platform, len(keywords))

    return KeywordSearchResponse(
        seed_keyword=seed_keyword,
        source="seed",
        platform=platform,
        product_title=None,
        keywords=keywords,
        credits_used=4,
    )


async def _get_suggestions(seed: str, platform: Platform) -> list[str]:
    suggestions: list[str] = []

    if platform == Platform.AMAZON:
        try:
            raw = await scrape_amazon_suggestions(seed)
            if raw:
                suggestions = _parse_amazon_suggestions(raw)
        except Exception as e:
            logger.warning(f"Amazon suggestion scrape failed for '{seed}': {e}")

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
    modifiers = ["best", "for men", "for women", "waterproof", "under 500",
                 "for home", "combo", "set", "small", "large"]
    return [f"{seed} {m}" for m in modifiers]


# ── Mode 2: ASIN -> reverse keyword lookup ──────────────────────────────────

_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "with", "for", "in", "on", "to", "by",
    "is", "are", "this", "that", "from", "your", "you", "it", "its", "at", "as",
    "be", "was", "were", "pack", "set", "piece", "pieces", "pcs", "new", "free",
    "size", "color", "colour", "amazon", "com", "inc", "ltd", "pvt",
}


async def _research_from_asin(asin: str, platform: Platform, user_id: str) -> KeywordSearchResponse:
    if platform != Platform.AMAZON:
        # Reverse lookup is Amazon-only for now — Flipkart product page parser
        # isn't built yet (same limitation already exists in finder.py).
        return KeywordSearchResponse(
            seed_keyword=asin, source="asin", platform=platform,
            product_title=None, keywords=[], credits_used=4,
        )

    try:
        html = await scrape_amazon_product(asin)
    except Exception as e:
        logger.warning(f"ASIN scrape failed for '{asin}': {e}")
        html = None

    if not html:
        return KeywordSearchResponse(
            seed_keyword=asin, source="asin", platform=platform,
            product_title=None, keywords=[], credits_used=4,
        )

    product = parse_product_page(html, asin)
    if not product or not product.get("title"):
        return KeywordSearchResponse(
            seed_keyword=asin, source="asin", platform=platform,
            product_title=None, keywords=[], credits_used=4,
        )

    title = product.get("title", "")
    bullets = product.get("bullet_points", []) or []
    brand = product.get("brand")

    candidate_phrases = _extract_keyword_phrases(title, bullets, brand)

    keywords = [_build_metrics(kw, platform) for kw in candidate_phrases[:20]]
    keywords = _sort_keywords(keywords)

    _write_history(user_id, asin, platform, len(keywords))

    return KeywordSearchResponse(
        seed_keyword=asin,
        source="asin",
        platform=platform,
        product_title=title,
        keywords=keywords,
        credits_used=4,
    )


def _extract_keyword_phrases(title: str, bullets: list[str], brand: Optional[str] = None) -> list[str]:
    """
    Builds 2-word and 3-word candidate phrases from a listing's title + bullets.
    This is what "reverse-engineers" which keywords a listing is likely targeting.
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

def _build_metrics(keyword: str, platform: Platform) -> KeywordMetrics:
    word_count = len(keyword.split())
    matching, avg_price, avg_score, comp, revenue_pool, avg_reviews = _lookup_cache_stats(keyword, platform)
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
    """
    Rows backed by a real product_cache match (real avg price, real competition
    level) are shown before rows with no match data — otherwise keywords with
    zero signal but an inflated placeholder volume estimate bury the rows that
    actually have something useful in them. Within each group, highest
    estimated volume first.
    """
    return sorted(keywords, key=lambda k: (k.matching_products > 0, k.avg_opportunity_score or 0, k.revenue_pool or 0), reverse=True)


def _lookup_cache_stats(keyword: str, platform: Platform) -> tuple[int, Optional[float], Optional[float], str, Optional[float], Optional[int]]:
    """
    Looks up product_cache for products related to this keyword.

    Matches on ANY significant word in the keyword (not the whole phrase as one
    exact substring). Requiring the full 2-3 word phrase to appear verbatim in
    a title almost never happens by chance, so nearly every row came back
    "Unknown" with dashes for price/products. Matching on individual words
    means "slim fit" finds products with "slim" OR "fit" in the title — much
    broader coverage, at the cost of being a looser signal than an exact
    phrase match would be. A keyword made of pure filler/marketing words that
    don't correspond to any real product category (e.g. "luxury project")
    will still correctly come back with no matches — that's not something to
    paper over with invented numbers.
    """
    try:
        db = get_anon_client()
        words = [w for w in keyword.split() if len(w) > 2]
        if not words:
            words = [keyword]

        or_filter = ",".join(f"title.ilike.%{w}%" for w in words)

        res = (
            db.table("product_cache")
            .select("price, opportunity_score, competition_level, est_monthly_revenue, review_count, bsr, bsr_category")
            .eq("platform", platform.value)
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
                    from services.product.sales_estimator import estimate_monthly_revenue as _est_rev
                    v = _est_rev(r["bsr"], r["price"], r.get("bsr_category") or "default")
                except Exception:
                    v = None
            if v:
                revs.append(float(v))
        revs_n = [int(r["review_count"]) for r in rows if r.get("review_count") is not None]
        revenue_pool = round(sum(revs), 2) if revs else None
        avg_reviews = round(sum(revs_n) / len(revs_n)) if revs_n else None

        return len(rows), avg_price, avg_score, comp, revenue_pool, avg_reviews

    except Exception as e:
        logger.warning(f"Cache stats lookup failed for '{keyword}': {e}")
        return 0, None, None, "unknown", None, None


def _write_history(user_id: str, seed: str, platform: Platform, result_count: int) -> None:
    try:
        db = get_service_client()
        db.table("keyword_cache").insert({
            "user_id":      user_id,
            "seed_keyword": seed,
            "platform":     platform.value,
            "result_count": result_count,
            "searched_at":  datetime.now(timezone.utc).isoformat(),
        }).execute()
    except Exception as e:
        logger.warning(f"Keyword history write failed (non-fatal): {e}")


def get_search_history(user_id: str) -> list[dict]:
    try:
        db = get_anon_client()
        res = (
            db.table("keyword_cache")
            .select("seed_keyword, platform, result_count, searched_at")
            .eq("user_id", user_id)
            .order("searched_at", desc=True)
            .limit(20)
            .execute()
        )
        return res.data or []
    except Exception:
        return []

    """
ADD-ONLY snippet for services/keyword/research.py
------------------------------------------------------
Append everything below to the BOTTOM of your existing
backend/services/keyword/research.py. Every function here is top-level
(not nested in a class), so it's safe to just paste at the end of the
file — no risk of accidentally landing inside an existing function body.

Everything it calls (is_asin, _get_suggestions, _build_metrics,
_sort_keywords, _write_history, scrape_amazon_product, parse_product_page,
_STOPWORDS, re, Optional, KeywordSearchResponse) already exists / is
already imported at the top of your research.py — nothing new to import.
"""

KEYWORD_EXPAND_LIMIT = 100


async def research_keywords_expanded_uncached(seed_keyword: str, platform: Platform, user_id: str) -> KeywordSearchResponse:
    """
    Same seed/ASIN as research_keywords(), but pulls up to 100 keywords
    instead of ~15-20. Pro + Scale only — gated in the route, not here.
    """
    raw = seed_keyword.strip()
    if is_asin(raw):
        return await _research_from_asin_expanded(raw.upper(), platform, user_id)
    return await _research_from_seed_expanded(raw, platform, user_id)


async def _research_from_seed_expanded(seed_keyword: str, platform: Platform, user_id: str) -> KeywordSearchResponse:
    seed = seed_keyword.lower()

    # First-hop suggestions (same as the base search)
    suggestions = await _get_suggestions(seed, platform)
    if seed not in suggestions:
        suggestions = [seed] + suggestions

    # Second-hop: feed the strongest first-hop suggestions back through
    # autosuggest to widen the pool toward 100 — this is what the base
    # search doesn't do, since it stops at ~15.
    seen = set(suggestions)
    second_hop: list[str] = []
    for kw in suggestions[:6]:
        if len(seen) + len(second_hop) >= KEYWORD_EXPAND_LIMIT:
            break
        try:
            more = await _get_suggestions(kw, platform)
        except Exception:
            more = []
        for m in more:
            if m not in seen:
                seen.add(m)
                second_hop.append(m)

    pool = (suggestions + second_hop)[:KEYWORD_EXPAND_LIMIT]

    keywords = [_build_metrics(kw, platform) for kw in pool]
    keywords = _sort_keywords(keywords)

    _write_history(user_id, seed, platform, len(keywords))

    return KeywordSearchResponse(
        seed_keyword=seed_keyword,
        source="seed",
        platform=platform,
        product_title=None,
        keywords=keywords,
        credits_used=40,
    )


async def _research_from_asin_expanded(asin: str, platform: Platform, user_id: str) -> KeywordSearchResponse:
    if platform != Platform.AMAZON:
        return KeywordSearchResponse(
            seed_keyword=asin, source="asin", platform=platform,
            product_title=None, keywords=[], credits_used=40,
        )

    try:
        html = await scrape_amazon_product(asin)
    except Exception as e:
        logger.warning(f"Expanded ASIN scrape failed for '{asin}': {e}")
        html = None

    if not html:
        return KeywordSearchResponse(
            seed_keyword=asin, source="asin", platform=platform,
            product_title=None, keywords=[], credits_used=40,
        )

    product = parse_product_page(html, asin)
    if not product or not product.get("title"):
        return KeywordSearchResponse(
            seed_keyword=asin, source="asin", platform=platform,
            product_title=None, keywords=[], credits_used=40,
        )

    title = product.get("title", "")
    bullets = product.get("bullet_points", []) or []
    brand = product.get("brand")

    # Wider n-gram range (2,3,4 words instead of 2,3) and no 20-item cap
    candidate_phrases = _extract_keyword_phrases_expanded(title, bullets, brand)

    keywords = [_build_metrics(kw, platform) for kw in candidate_phrases[:KEYWORD_EXPAND_LIMIT]]
    keywords = _sort_keywords(keywords)

    _write_history(user_id, asin, platform, len(keywords))

    return KeywordSearchResponse(
        seed_keyword=asin,
        source="asin",
        platform=platform,
        product_title=title,
        keywords=keywords,
        credits_used=40,
    )


def _extract_keyword_phrases_expanded(title: str, bullets: list[str], brand: Optional[str] = None) -> list[str]:
    """Same idea as _extract_keyword_phrases but also includes 4-word phrases and no cap."""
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

        for n in (2, 3, 4):
            for i in range(len(words) - n + 1):
                phrase = " ".join(words[i:i + n])
                if phrase not in seen:
                    seen.add(phrase)
                    phrases.append(phrase)

    return phrases

async def research_keywords(seed_keyword: str, platform: Platform, user_id: str) -> KeywordSearchResponse:
    raw = seed_keyword.strip()
    asin_mode = is_asin(raw)
    seed = raw.upper() if asin_mode else raw.lower()
    return await cached_keyword_search(
        key=make_key("kw2", "IN", platform.value, "base", seed),
        compute=lambda: research_keywords_uncached(seed_keyword, platform, user_id),
        write_history=lambda n: _write_history(user_id, seed, platform, n),
        response_cls=KeywordSearchResponse,
        fallback_terms=set() if asin_mode else set(_fallback_variants(seed)) | {seed},
    )


async def research_keywords_expanded(seed_keyword: str, platform: Platform, user_id: str) -> KeywordSearchResponse:
    raw = seed_keyword.strip()
    asin_mode = is_asin(raw)
    seed = raw.upper() if asin_mode else raw.lower()
    return await cached_keyword_search(
        key=make_key("kw2", "IN", platform.value, "expand", seed),
        compute=lambda: research_keywords_expanded_uncached(seed_keyword, platform, user_id),
        write_history=lambda n: _write_history(user_id, seed, platform, n),
        response_cls=KeywordSearchResponse,
        fallback_terms=set() if asin_mode else set(_fallback_variants(seed)) | {seed},
    )