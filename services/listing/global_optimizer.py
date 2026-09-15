"""
services/listing/global_optimizer.py
------------------------------------------------------------------------------
NEW FILE. services/listing/optimizer.py (India) is not touched.

Marketplace-aware counterpart to your India Listing Optimizer. Same shape,
same AI provider (Groq via services/trending/groq_client.ask_groq_json —
reused, not swapped for a different provider), same output structure
(title, 5 bullets, brand story, 4 FAQs, before/after health score,
aha_summary). Only two things actually change for global:

  1. Product fetch reads global_product_cache / scrapes via
     global_brightdata_client + global_amazon_scraper instead of India's
     product_cache/amazon_scraper.
  2. The system prompt is rewritten to be marketplace-aware: currency
     symbol and domain come from MARKETPLACE_CONFIG, and the prompt
     explicitly forbids ₹, "Amazon.in", or Indian-market framing —
     copying India's prompt verbatim and swapping ₹ for $ in the f-string
     would still leave "Amazon.in listing copywriter" and Indian-buyer
     objection framing baked into the instructions, which is exactly the
     mistake this file exists to avoid.

CREDIT COST: LISTING_OPTIMIZE_COST = 50, matching India's hardcoded
CREDITS_COST = 50 in optimizer.py (note: India's own comment claims this
is "kept in sync with CreditCost.AI_LISTING_OPTIMIZE", but that enum value
is actually 10 in config/constants.py — a pre-existing mismatch in your
code, not something introduced here. Worth a look when you have a minute,
but I matched the ACTUAL charged value of 50 rather than the enum, to
keep global's price consistent with what India users are really paying.)
"""

from typing import Optional
from config.database import get_anon_client, get_service_client
from config.global_constants import Marketplace, MARKETPLACE_CONFIG
from services.scraper.global_brightdata_client import scrape_global_amazon_product
from services.scraper.global_amazon_scraper import parse_product_page
from services.trending.groq_client import ask_groq_json  # reused, not duplicated
from models.listing import OptimizedBullet, FAQItem, BrandStoryBlock, ListingHealthScore
from models.global_listing import GlobalListingOptimizeResponse
from logs.logger import get_logger

logger = get_logger(__name__)

LISTING_OPTIMIZE_COST = 50


async def optimize_listing(user_id: str, asin: str, marketplace: Marketplace) -> Optional[GlobalListingOptimizeResponse]:
    """
    Same contract as India's optimize_listing(): returns None (never raises)
    on expected failure modes — product not found, AI call failed/empty,
    response didn't parse. The route turns that into a clean 4xx without
    deducting credits.
    """
    asin = asin.strip().upper()

    product = await _get_product_data(asin, marketplace)
    if not product or not product.get("title"):
        logger.warning(f"[global] Listing optimizer: no product data for {asin} [{marketplace.value}]")
        return None

    ai_result = await _ask_ai_for_optimization(product, marketplace)
    if not ai_result:
        logger.warning(f"[global] Listing optimizer: AI call failed/empty for {asin} [{marketplace.value}]")
        return None

    domain = MARKETPLACE_CONFIG[marketplace]["domain"]
    try:
        response = GlobalListingOptimizeResponse(
            asin=asin,
            marketplace=marketplace,
            product_title=product.get("title", ""),
            product_image=product.get("image_url"),
            product_price=product.get("price"),
            product_brand=product.get("brand"),
            platform_url=product.get("platform_url") or f"https://www.{domain}/dp/{asin}",
            optimized_title=(ai_result.get("optimized_title") or "")[:200],
            title_reasoning=ai_result.get("title_reasoning", ""),
            keywords_highlighted=(ai_result.get("keywords_highlighted") or [])[:8],
            bullets=[OptimizedBullet(**b) for b in (ai_result.get("bullets") or [])[:5]],
            brand_story=BrandStoryBlock(**(ai_result.get("brand_story") or {"headline": "", "body": ""})),
            faqs=[FAQItem(**f) for f in (ai_result.get("faqs") or [])[:4]],
            health_score=ListingHealthScore(
                before=int(ai_result.get("listing_score_before", 0) or 0),
                after=int(ai_result.get("listing_score_after", 0) or 0),
                reasoning=ai_result.get("score_reasoning", ""),
            ),
            aha_summary=ai_result.get("aha_summary", ""),
            credits_used=LISTING_OPTIMIZE_COST,
        )
    except Exception as e:
        logger.error(f"[global] Listing optimizer: response parsing failed for {asin} [{marketplace.value}]: {e}")
        return None

    _log_optimization(user_id, asin, marketplace, product.get("title", ""), response)
    return response


# ── Product data (cache-first, same pattern as India + global_finder.py) ──

async def _get_product_data(asin: str, marketplace: Marketplace) -> Optional[dict]:
    """
    Cache-first, ignoring cache_expires_at — same reasoning as India's
    version: listing CONTENT (title/bullets/brand) goes stale far slower
    than price/BSR, so any cached row is good enough to rewrite from.
    """
    try:
        db = get_anon_client()
        res = (
            db.table("global_product_cache")
            .select("*")
            .eq("asin", asin)
            .eq("marketplace", marketplace.value)
            .limit(1)
            .execute()
        )
        if res.data:
            logger.info(f"[global] Listing optimizer: cache hit for {asin} [{marketplace.value}]")
            return res.data[0]
    except Exception as e:
        logger.warning(f"[global] Listing optimizer: cache lookup failed for {asin} [{marketplace.value}]: {e}")

    logger.info(f"[global] Listing optimizer: cache miss for {asin} [{marketplace.value}], scraping fresh")
    html = await scrape_global_amazon_product(asin, marketplace)
    if not html:
        return None
    return parse_product_page(html, asin, marketplace)


# ── AI call (Groq, reused from services/trending/groq_client.py) ──────────

async def _ask_ai_for_optimization(product: dict, marketplace: Marketplace) -> Optional[dict]:
    cfg = MARKETPLACE_CONFIG[marketplace]
    currency = cfg["currency_symbol"]
    domain = cfg["domain"]
    market_name = "the United States" if marketplace == Marketplace.US else "the United Kingdom"

    title = (product.get("title") or "")[:300]
    brand = product.get("brand") or "Unbranded"
    category = product.get("bsr_category") or product.get("category") or "general"
    price = product.get("price") or 0
    bullets = product.get("bullet_points") or []
    bullets_text = "\n".join(f"- {b}" for b in bullets[:10]) or "(no bullet points on file)"
    description = (product.get("description") or "")[:600]

    system_prompt = (
        f"You are Stoma's senior Amazon listing copywriter for sellers on {domain} "
        f"({market_name}). You rewrite real listings into conversion-optimized copy "
        f"for buyers in {market_name}. You are ruthless about clarity, benefit-first "
        f"language, and buyer psychology (urgency, trust, specificity) — but you "
        f"NEVER invent facts the seller can't back up: no fake certifications, no "
        f"'clinically proven', no awards, no guarantees the source data doesn't "
        f"already imply. You only amplify, reframe, and clarify what's actually "
        f"there. That discipline is what makes the copy usable, not just impressive.\n\n"
        f"CRITICAL: This listing is for {market_name} ONLY. Never mention India, "
        f"Amazon.in, GST, or ₹ anywhere in your output. Use {currency} for any price "
        f"reference. Write in the buyer-objection style and shopping conventions "
        f"typical of {market_name}, not India.\n\n"
        "Rules:\n"
        "- Title: max 200 characters. Front-load the single strongest buyer benefit "
        f"and the 2-3 most important keywords. {domain} title-case conventions. No "
        "ALL CAPS, no emoji, no keyword-stuffing.\n"
        "- Exactly 5 bullets. Each has a short punchy lead-in (3-5 words, written in "
        "the 'headline' field, no need for you to add colons or dashes — the UI adds "
        "those) plus one sentence of body copy. Each bullet must use a DIFFERENT "
        "persuasion angle, named in its 'tag' field (e.g. 'Core Benefit', 'Trust "
        "Builder', 'Use Case', 'Differentiator', 'Value/Urgency').\n"
        "- One brand-story block (headline + 80-120 word body) — the kind of copy "
        "that would headline A+ Content. Make it emotionally resonant and specific "
        "to this product, not generic filler.\n"
        f"- Exactly 4 FAQs that pre-empt the real objections a buyer in {market_name} "
        "would have before purchasing THIS product (fit/sizing, durability, "
        "authenticity, usage, compatibility — pick whichever 4 are most relevant) — "
        "answer them using only what's inferable from the listing data given.\n"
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
        f"PRICE: {currency}{price}\n"
        f"CURRENT BULLET POINTS:\n{bullets_text}\n"
        f"DESCRIPTION (if any): {description or '(none on file)'}\n\n"
        "Rewrite this listing per the system instructions."
    )

    return await ask_groq_json(system_prompt, user_prompt, timeout=45)


# ── History log ─────────────────────────────────────────────────────────

def _log_optimization(
    user_id: str, asin: str, marketplace: Marketplace, product_title: str, response: GlobalListingOptimizeResponse
) -> None:
    try:
        db = get_service_client()
        db.table("global_listing_optimizations").insert({
            "user_id":         user_id,
            "marketplace":     marketplace.value,
            "asin":            asin,
            "product_title":   product_title[:300],
            "optimized_title": response.optimized_title[:300],
            "result":          response.model_dump(mode="json"),
            "credits_used":    LISTING_OPTIMIZE_COST,
        }).execute()
    except Exception as e:
        logger.warning(f"[global] Listing optimization log write failed (non-fatal): {e}")


def get_optimization_history(user_id: str, marketplace: Marketplace) -> list[dict]:
    try:
        db = get_anon_client()
        res = (
            db.table("global_listing_optimizations")
            .select("asin, marketplace, product_title, optimized_title, created_at")
            .eq("user_id", user_id)
            .eq("marketplace", marketplace.value)
            .order("created_at", desc=True)
            .limit(20)
            .execute()
        )
        return res.data or []
    except Exception:
        return []