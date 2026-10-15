"""
services/keyword/global_expand.py
------------------------------------------------------------------------------
NEW FILE. The expand functions appended to services/keyword/research.py
(research_keywords_expanded et al.) are not touched — India's Keyword
Expand is completely unaffected.

Marketplace-aware counterpart. Same two widening strategies as India's:

  - Seed mode: second-hop autosuggest widening — feed the strongest
    first-hop suggestions back through autosuggest to build toward 100
    keywords instead of ~15.
  - ASIN mode: wider n-gram range (2,3,4 words instead of 2,3), no
    20-item cap.

REUSED, NOT DUPLICATED: is_asin, get_global_suggestions, _build_metrics,
_sort_keywords, and _write_history are all imported directly from
services/keyword/global_research.py — the scoring/lookup logic is
identical, only the widening strategy differs. _STOPWORDS is imported
from services/keyword/research.py (the ultimate source) — English
stopwords, no marketplace dependency.

KEYWORD_EXPAND_COST is kept LOCAL (not in the shared CreditCost enum) —
same convention as INTEL_BRIEFING_COST in
services/competitor/global_intelligence.py.
"""

import re
from services.cache.redis_cache import make_key
from services.cache.keyword_cache import cached_keyword_search
from services.keyword.global_research import _fallback_variants
from typing import Optional
from config.constants import Platform
from config.global_constants import Marketplace
from services.scraper.global_brightdata_client import scrape_global_amazon_product
from services.scraper.global_amazon_scraper import parse_product_page
from services.keyword.research import _STOPWORDS  # reused, not duplicated
from services.keyword.global_research import (
    is_asin, get_global_suggestions, _build_metrics, _sort_keywords, _write_history,
)
from models.keyword import KeywordSearchResponse
from logs.logger import get_logger

logger = get_logger(__name__)

KEYWORD_EXPAND_COST = 40
KEYWORD_EXPAND_LIMIT = 100


async def research_global_keywords_expanded_uncached(seed_keyword: str, marketplace: Marketplace, user_id: str) -> KeywordSearchResponse:
    """Same seed/ASIN detection as research_global_keywords(), but pulls up to 100 keywords. Pro + Scale only — gated in the route, not here."""
    raw = seed_keyword.strip()
    if is_asin(raw):
        return await _research_from_asin_expanded(raw.upper(), marketplace, user_id)
    return await _research_from_seed_expanded(raw, marketplace, user_id)


async def _research_from_seed_expanded(seed_keyword: str, marketplace: Marketplace, user_id: str) -> KeywordSearchResponse:
    seed = seed_keyword.lower()

    suggestions = await get_global_suggestions(seed, marketplace)
    if seed not in suggestions:
        suggestions = [seed] + suggestions

    # Second-hop: feed the strongest first-hop suggestions back through
    # autosuggest to widen the pool toward 100 — same strategy as India's
    # expanded search, just calling the marketplace-aware suggestion fetch.
    seen = set(suggestions)
    second_hop: list[str] = []
    for kw in suggestions[:6]:
        if len(seen) + len(second_hop) >= KEYWORD_EXPAND_LIMIT:
            break
        try:
            more = await get_global_suggestions(kw, marketplace)
        except Exception:
            more = []
        for m in more:
            if m not in seen:
                seen.add(m)
                second_hop.append(m)

    pool = (suggestions + second_hop)[:KEYWORD_EXPAND_LIMIT]

    keywords = [_build_metrics(kw, marketplace) for kw in pool]
    keywords = _sort_keywords(keywords)

    _write_history(user_id, seed, marketplace, len(keywords))

    return KeywordSearchResponse(
        seed_keyword=seed_keyword,
        source="seed",
        platform=Platform.AMAZON,
        product_title=None,
        keywords=keywords,
        credits_used=KEYWORD_EXPAND_COST,
    )


async def _research_from_asin_expanded(asin: str, marketplace: Marketplace, user_id: str) -> KeywordSearchResponse:
    try:
        html = await scrape_global_amazon_product(asin, marketplace)
    except Exception as e:
        logger.warning(f"[global] Expanded ASIN scrape failed for '{asin}' [{marketplace.value}]: {e}")
        html = None

    if not html:
        return KeywordSearchResponse(
            seed_keyword=asin, source="asin", platform=Platform.AMAZON,
            product_title=None, keywords=[], credits_used=KEYWORD_EXPAND_COST,
        )

    product = parse_product_page(html, asin, marketplace)
    if not product or not product.get("title"):
        return KeywordSearchResponse(
            seed_keyword=asin, source="asin", platform=Platform.AMAZON,
            product_title=None, keywords=[], credits_used=KEYWORD_EXPAND_COST,
        )

    title = product.get("title", "")
    bullets = product.get("bullet_points", []) or []
    brand = product.get("brand")

    # Wider n-gram range (2,3,4 words instead of 2,3) and no 20-item cap —
    # the one piece that needs its own function rather than a shared
    # import, same as India's _extract_keyword_phrases_expanded.
    candidate_phrases = _extract_keyword_phrases_expanded(title, bullets, brand)

    keywords = [_build_metrics(kw, marketplace) for kw in candidate_phrases[:KEYWORD_EXPAND_LIMIT]]
    keywords = _sort_keywords(keywords)

    _write_history(user_id, asin, marketplace, len(keywords))

    return KeywordSearchResponse(
        seed_keyword=asin,
        source="asin",
        platform=Platform.AMAZON,
        product_title=title,
        keywords=keywords,
        credits_used=KEYWORD_EXPAND_COST,
    )


def _extract_keyword_phrases_expanded(title: str, bullets: list[str], brand: Optional[str] = None) -> list[str]:
    """Same word-cleaning as global_research.extract_keyword_phrases, plus 4-word phrases and no cap."""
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

async def research_global_keywords_expanded(seed_keyword: str, marketplace: Marketplace, user_id: str) -> KeywordSearchResponse:
    raw = seed_keyword.strip()
    asin_mode = is_asin(raw)
    seed = raw.upper() if asin_mode else raw.lower()
    return await cached_keyword_search(
        key=make_key("kw2", marketplace.value, "expand", seed),
        compute=lambda: research_global_keywords_expanded_uncached(seed_keyword, marketplace, user_id),
        write_history=lambda n: _write_history(user_id, seed, marketplace, n),
        response_cls=KeywordSearchResponse,
        fallback_terms=set() if asin_mode else set(_fallback_variants(seed)) | {seed},
    )
