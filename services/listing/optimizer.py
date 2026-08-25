"""
services/listing/optimizer.py
--------------------------------
AI Listing Optimizer — Pro + Scale plans only.

Takes a real scraped/cached Amazon.in (or Flipkart) listing — title,
bullet points, brand, category, price, description — and asks Groq to
rewrite it into a conversion-optimized listing: title, 5 bullets, a
brand-story/A+ block, and buyer-objection FAQs, plus a before/after
"listing health score" so the improvement is visible at a glance.

Deliberately excludes:
  - Image / photography guidance      → not actionable from this feature
  - Review & rating advice             → not actionable from this feature
  - Backend search-term suggestions    → already covered by
                                          services/keyword/research.py,
                                          no need to duplicate it here.

Reuses existing infra — no new scraper, no new AI provider:
  - product_cache table (cache-first, same as product/finder.py)
  - services/scraper/* for a cache-miss fallback scrape
  - services/trending/groq_client.ask_groq_json for the AI call
"""

from typing import Optional
from config.database import get_anon_client, get_service_client
from config.constants import Platform
from services.scraper.brightdata_client import scrape_amazon_product, scrape_flipkart_product
from services.scraper.amazon_scraper import parse_product_page
from services.scraper.flipkart_scraper import parse_product_page as parse_flipkart_product
from services.trending.groq_client import ask_groq_json
from models.listing import (
    ListingOptimizeResponse, OptimizedBullet, FAQItem, BrandStoryBlock, ListingHealthScore
)
from logs.logger import get_logger

logger = get_logger(__name__)

CREDITS_COST = 50  # kept in sync with config.constants.CreditCost.AI_LISTING_OPTIMIZE


async def optimize_listing(user_id: str, asin: str, platform: Platform) -> Optional[ListingOptimizeResponse]:
    """
    Main entry point. Returns None (never raises for expected failure modes)
    if the product can't be fetched or the AI response can't be parsed —
    the route turns that into a clean 404/500 without deducting credits.
    """
    asin = asin.strip().upper() if platform == Platform.AMAZON else asin.strip()

    product = await _get_product_data(asin, platform)
    if not product or not product.get("title"):
        logger.warning(f"Listing optimizer: no product data for {asin}")
        return None

    ai_result = await _ask_ai_for_optimization(product)
    if not ai_result:
        logger.warning(f"Listing optimizer: AI call failed/empty for {asin}")
        return None

    try:
        response = ListingOptimizeResponse(
            asin=asin,
            platform=platform,
            product_title=product.get("title", ""),
            product_image=product.get("image_url"),
            product_price=product.get("price"),
            product_brand=product.get("brand"),
            platform_url=product.get("platform_url") or f"https://www.amazon.in/dp/{asin}",
            optimized_title=(ai_result.get("optimized_title") or "")[:200],
            title_reasoning=ai_result.get("title_reasoning", ""),
            keywords_highlighted=(ai_result.get("keywords_highlighted") or [])[:8],
            bullets=[OptimizedBullet(**b) for b in (ai_result.get("bullets") or [])[:5]],
            brand_story=BrandStoryBlock(**(ai_result.get("brand_story") or {"headline": "", "body": ""})),
            faqs=[FAQItem(**f) for f in (ai_result.get("faqs") or [])[:5]],
            health_score=ListingHealthScore(
                before=int(ai_result.get("listing_score_before", 0) or 0),
                after=int(ai_result.get("listing_score_after", 0) or 0),
                reasoning=ai_result.get("score_reasoning", ""),
            ),
            aha_summary=ai_result.get("aha_summary", ""),
            credits_used=CREDITS_COST,
        )
    except Exception as e:
        logger.error(f"Listing optimizer: response parsing failed for {asin}: {e}")
        return None

    _log_optimization(user_id, asin, platform, product.get("title", ""), response)
    return response


# ── Product data (cache-first, same pattern as product/finder.py) ──────────

async def _get_product_data(asin: str, platform: Platform) -> Optional[dict]:
    """
    Cache-first. Listing CONTENT (title/bullets/brand) goes stale far slower
    than price/BSR, so we don't care about product_cache's 6-hour expiry
    here — any cached row is good enough content to rewrite from.
    """
    try:
        db = get_anon_client()
        res = (
            db.table("product_cache")
            .select("*")
            .eq("asin", asin)
            .eq("platform", platform.value)
            .limit(1)
            .execute()
        )
        if res.data:
            logger.info(f"Listing optimizer: cache hit for {asin}")
            return res.data[0]
    except Exception as e:
        logger.warning(f"Listing optimizer: cache lookup failed for {asin}: {e}")

    logger.info(f"Listing optimizer: cache miss for {asin}, scraping fresh")
    if platform == Platform.AMAZON:
        html = await scrape_amazon_product(asin)
        if not html:
            return None
        return parse_product_page(html, asin)

    html = await scrape_flipkart_product(asin)
    if not html:
        return None
    return parse_flipkart_product(html, asin)


# ── AI call ──────────────────────────────────────────────────────────────

async def _ask_ai_for_optimization(product: dict) -> Optional[dict]:
    title = (product.get("title") or "")[:300]
    brand = product.get("brand") or "Unbranded"
    category = product.get("bsr_category") or product.get("category") or "general"
    price = product.get("price") or 0
    bullets = product.get("bullet_points") or []
    bullets_text = "\n".join(f"- {b}" for b in bullets[:10]) or "(no bullet points on file)"
    description = (product.get("description") or "")[:600]

    system_prompt = (
        "You are Stoma's senior Amazon.in listing copywriter — the kind sellers pay "
        "₹50,000 a project for. You rewrite real listings into conversion-optimized "
        "copy for Indian buyers. You are ruthless about clarity, benefit-first "
        "language, and buyer psychology (urgency, trust, specificity) — but you "
        "NEVER invent facts the seller can't back up: no fake certifications, no "
        "'clinically proven', no awards, no guarantees the source data doesn't "
        "already imply. You only amplify, reframe, and clarify what's actually "
        "there. That discipline is what makes the copy usable, not just impressive.\n\n"
        "Rules:\n"
        "- Title: max 200 characters. Front-load the single strongest buyer benefit "
        "and the 2-3 most important keywords. Amazon.in title-case conventions. No "
        "ALL CAPS, no emoji, no keyword-stuffing.\n"
        "- Exactly 5 bullets. Each has a short punchy lead-in (3-5 words, written in "
        "the 'headline' field, no need for you to add colons or dashes — the UI adds "
        "those) plus one sentence of body copy. Each bullet must use a DIFFERENT "
        "persuasion angle, named in its 'tag' field (e.g. 'Core Benefit', 'Trust "
        "Builder', 'Use Case', 'Differentiator', 'Value/Urgency').\n"
        "- One brand-story block (headline + 80-120 word body) — the kind of copy "
        "that would headline A+ Content. Make it emotionally resonant and specific "
        "to this product, not generic filler.\n"
        "- Exactly 4 FAQs that pre-empt the real objections an Indian buyer would "
        "have before purchasing THIS product (fit/sizing, durability, authenticity, "
        "usage, compatibility — pick whichever 4 are most relevant) — answer them "
        "using only what's inferable from the listing data given.\n"
        "- Score the ORIGINAL listing 0-100 on clarity/persuasion/completeness "
        "('listing_score_before'), and score your rewritten version the same way "
        "('listing_score_after'). The after score must be meaningfully higher, and "
        "the gap must be justified in 'score_reasoning' (1-2 sentences).\n"
        "- 'aha_summary': one punchy sentence a seller would screenshot and send to "
        "a friend — plain language, no jargon, feels like a genuine 'oh, that's "
        "smart' moment.\n\n"
        "Do NOT write anything about product photography/images, review or rating "
        "strategy, or backend/hidden search terms — those are handled by other "
        "tools and are out of scope here.\n\n"
        'Respond ONLY as JSON, no markdown fences, no commentary: '
        '{"optimized_title": str, "title_reasoning": str, '
        '"keywords_highlighted": [str, ...], '
        '"bullets": [{"tag": str, "headline": str, "body": str}, ... exactly 5], '
        '"brand_story": {"headline": str, "body": str}, '
        '"faqs": [{"question": str, "answer": str}, ... exactly 4], '
        '"listing_score_before": int, "listing_score_after": int, '
        '"score_reasoning": str, "aha_summary": str}'
    )

    user_prompt = (
        f"PRODUCT TITLE: {title}\n"
        f"BRAND: {brand}\n"
        f"CATEGORY: {category}\n"
        f"PRICE: ₹{price}\n"
        f"CURRENT BULLET POINTS:\n{bullets_text}\n"
        f"DESCRIPTION (if any): {description or '(none on file)'}\n\n"
        "Rewrite this listing per the system instructions."
    )

    return await ask_groq_json(system_prompt, user_prompt, timeout=45)


# ── History log (service-role write, own table, RLS-protected reads) ──────

def _log_optimization(
    user_id: str, asin: str, platform: Platform, product_title: str, response: ListingOptimizeResponse
) -> None:
    try:
        db = get_service_client()
        db.table("listing_optimizations").insert({
            "user_id":         user_id,
            "asin":            asin,
            "platform":        platform.value,
            "product_title":   product_title[:300],
            "optimized_title": response.optimized_title[:300],
            "result":          response.model_dump(mode="json"),
            "credits_used":    CREDITS_COST,
        }).execute()
    except Exception as e:
        logger.warning(f"Listing optimization log write failed (non-fatal): {e}")


def get_optimization_history(user_id: str) -> list[dict]:
    try:
        db = get_anon_client()
        res = (
            db.table("listing_optimizations")
            .select("asin, platform, product_title, optimized_title, created_at")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(20)
            .execute()
        )
        return res.data or []
    except Exception:
        return []