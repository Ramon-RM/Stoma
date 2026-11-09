"""
services/product/finder.py
---------------------------
Orchestrates the full product search flow.
Now includes estimated monthly sales + revenue in every result.
"""

import asyncio
from services.cache.redis_cache import cached_call, make_key, TTL_PRODUCT_SEARCH
from datetime import datetime, timezone
from typing import Optional
from config.database import get_anon_client, get_service_client
from config.constants import Platform
from services.scraper.brightdata_client import (
    scrape_amazon_search, scrape_amazon_product, scrape_flipkart_search, scrape_flipkart_product
)
from services.scraper.amazon_scraper import parse_search_results, parse_product_page
from services.scraper.flipkart_scraper import (
    parse_search_results as parse_flipkart_search,
    parse_product_page as parse_flipkart_product
)
from services.product.scorer import score_and_rank, compute_opportunity_score
from services.product.sales_estimator import enrich_products_with_estimates, estimate_search_volume
from models.product import (
    ProductSearchRequest, ProductSearchResponse, ProductResult,
    MarketOverview, ProductDetail, ReviewSummary
)
from logs.logger import get_logger

logger = get_logger(__name__)


async def search_products(request: ProductSearchRequest) -> ProductSearchResponse:
    keyword  = request.keyword.strip().lower()
    platform = request.platform

    logger.info(f"search_products called: keyword='{keyword}' platform={platform}")

    async def _load_products():
        cached = _get_search_cache(keyword, platform, request.category)
        if cached:
            logger.info(f"Cache HIT (postgres) for '{keyword}'")
            return _fetch_products_from_cache(cached["asins"], platform)

        logger.info(f"Cache MISS for '{keyword}' — scraping now")
        raw_products = await _scrape_many_pages(keyword, platform)
        logger.info(f"Scrape returned {len(raw_products)} raw products")

        if not raw_products:
            logger.error(f"0 products for '{keyword}' — check Bright Data zone")
            return []

        scored   = score_and_rank(raw_products)
        enriched = enrich_products_with_estimates(scored)

        asins = [p["asin"] for p in enriched if p.get("asin")]
        _write_product_cache(enriched, platform)
        _write_search_cache(keyword, platform, request.category, asins, len(enriched))
        return enriched

    redis_key = make_key("search3", platform.value, keyword, request.category or "-")
    products = await cached_call(redis_key, TTL_PRODUCT_SEARCH, _load_products)

    if not products:
        return _empty_response(keyword, platform)

    products = _apply_filters(products, request)

    page_size     = 100   # the dashboard pages through the list itself (20 per page)
    start         = (request.page - 1) * page_size
    page_products = products[start: start + page_size]

    if platform == Platform.AMAZON:
        from services.product.enrich import decorate   # adds category/seller/net/sales fields, no scraping
        decorate("IN", page_products)

    est_search_volume = estimate_search_volume(keyword, len(products))

    market_overview = _build_market_overview(keyword, platform, products, est_search_volume)
    product_results = [_dict_to_product_result(p) for p in page_products]

    logger.info(f"Returning {len(product_results)} products for '{keyword}'")

    return ProductSearchResponse(
        market_overview=market_overview,
        products=product_results,
        page=request.page,
        total_pages=max(1, -(-len(products) // page_size)),
        credits_used=5,
    )


async def get_product_detail(asin: str, platform: Platform) -> Optional[ProductDetail]:
    cached = _get_product_cache(asin, platform)
    if cached:
        return _dict_to_product_detail(cached)

    if platform == Platform.AMAZON:
        html = await scrape_amazon_product(asin)
        if not html:
            return None
        raw = parse_product_page(html, asin)
 
    elif platform == Platform.FLIPKART:
        # Note: Make sure scrape_flipkart_product is imported from brightdata_client at the top of this file!
        html = await scrape_flipkart_product(asin)
        if not html:
            return None
        raw = parse_flipkart_product(html, asin)

    if not raw:
        return None

    if not raw.get("best_seller_colors"):
        from services.product.colour_share import parse_colour_share
        raw["best_seller_colors"] = parse_colour_share(html)

    score, level = compute_opportunity_score(raw)
    raw["opportunity_score"]  = score
    raw["competition_level"]  = level
    raw["scraped_at"]         = datetime.now(timezone.utc).isoformat()

    from services.product.sales_estimator import estimate_monthly_sales, estimate_monthly_revenue
    raw["estimated_monthly_sales"]   = estimate_monthly_sales(raw.get("bsr"), raw.get("category", "default"))
    raw["estimated_monthly_revenue"] = estimate_monthly_revenue(raw.get("bsr"), raw.get("price", 0), raw.get("category", "default"))

    _write_product_cache([raw], platform)
    return _dict_to_product_detail(raw)


# ── Cache helpers ──────────────────────────────────────────────────────────

def _get_search_cache(keyword, platform, category):
    try:
        db    = get_anon_client()
        query = (
            db.table("search_cache")
            .select("asins, total_results, cached_at")
            .eq("keyword", keyword)
            .eq("platform", platform.value)
            .gt("expires_at", datetime.now(timezone.utc).isoformat())
        )
        if category:
            query = query.eq("category", category)
        else:
            query = query.is_("category", "null")
        res = query.single().execute()
        return res.data if res.data else None
    except Exception as e:
        logger.warning(f"Cache read failed (non-fatal): {e}")
        return None


def _write_search_cache(keyword, platform, category, asins, total):
    try:
        db = get_service_client()
        db.table("search_cache").upsert({
            "keyword":       keyword,
            "platform":      platform.value,
            "category":      category,
            "asins":         asins,
            "total_results": total,
        }, on_conflict="keyword,platform,category").execute()
    except Exception as e:
        logger.warning(f"Cache write failed (non-fatal): {e}")


def _get_product_cache(asin, platform):
    try:
        db  = get_anon_client()
        res = (
            db.table("product_cache")
            .select("*")
            .eq("asin", asin)
            .eq("platform", platform.value)
            .gt("cache_expires_at", datetime.now(timezone.utc).isoformat())
            .single()
            .execute()
        )
        return res.data if res.data else None
    except Exception:
        return None


def _fetch_products_from_cache(asins, platform):
    try:
        db  = get_anon_client()
        res = (
            db.table("product_cache")
            .select("*")
            .in_("asin", asins)
            .eq("platform", platform.value)
            .execute()
        )
        if not res.data:
            return []
        order_map = {asin: i for i, asin in enumerate(asins)}
        # Re-enrich from cache (estimates may not be stored)
        products = sorted(res.data, key=lambda p: order_map.get(p["asin"], 999))
        return enrich_products_with_estimates(products)
    except Exception as e:
        logger.warning(f"Cache fetch failed: {e}")
        return []


def _write_product_cache(products, platform):
    try:
        db   = get_service_client()
        rows = []
        for p in products:
            if not p.get("asin"):
                continue
            rows.append({
                "asin":                  p["asin"],
                "platform":              platform.value,
                "title":                 p.get("title", ""),
                "brand":                 p.get("brand"),
                "category":              p.get("category"),
                "image_url":             p.get("image_url"),
                "image_urls":            p.get("image_urls", []),
                "platform_url":          p.get("platform_url", ""),
                "price":                 p.get("price", 0),
                "original_price":        p.get("original_price"),
                "discount_pct":          p.get("discount_pct"),
                "bsr":                   p.get("bsr"),
                "bsr_category":          p.get("bsr_category"),
                "rating":                p.get("rating", 0),
                "review_count":          p.get("review_count", 0),
                "rating_breakdown":      p.get("rating_breakdown", {}),
                "variants":              p.get("variants", []),
                "best_seller_colors":    p.get("best_seller_colors", []),
                "seller_count":          p.get("seller_count", 0),
                "sellers":               p.get("sellers", []),
                "fulfilled_by_platform": p.get("fulfilled_by_platform", False),
                "bullet_points":         p.get("bullet_points", []),
                "has_a_plus":            p.get("has_a_plus", False),
                "has_video":             p.get("has_video", False),
                "in_stock":              p.get("in_stock", True),
                "opportunity_score":     p.get("opportunity_score"),
                "competition_level":     p.get("competition_level"),
                "est_monthly_revenue":   p.get("estimated_monthly_revenue"),
            })
        if rows:
            db.table("product_cache").upsert(rows, on_conflict="asin,platform").execute()
    except Exception as e:
        logger.warning(f"Product cache write failed (non-fatal): {e}")


SEARCH_PAGES = 3   # Amazon shows ~16-22 organic products per page; 3 pages gives ~50-60


async def _scrape_many_pages(keyword, platform):
    """Scrape result pages 1..SEARCH_PAGES at once, merge, and drop duplicate ASINs."""
    results = await asyncio.gather(
        *[_scrape_search(keyword, platform, pg) for pg in range(1, SEARCH_PAGES + 1)],
        return_exceptions=True,
    )
    merged, seen = [], set()
    for r in results:
        if isinstance(r, Exception) or not r:
            continue
        for p in r:
            a = p.get("asin")
            if a and a not in seen:
                seen.add(a)
                merged.append(p)
    return merged


async def _scrape_search(keyword, platform, page):
    if platform == Platform.AMAZON:
        html = await scrape_amazon_search(keyword, page)
        if not html:
            logger.error("scrape_amazon_search returned None")
            return []
        logger.info(f"Got HTML from Amazon, length={len(html)}")
        return parse_search_results(html)
 
    elif platform == Platform.FLIPKART:
        html = await scrape_flipkart_search(keyword, page)
        if not html:
            logger.error("scrape_flipkart_search returned None")
            return []
        logger.info(f"Got HTML from Flipkart, length={len(html)}")
        return parse_flipkart_search(html)


def _apply_filters(products, req):
    filtered = products
    if req.min_price is not None:
        filtered = [p for p in filtered if (p.get("price") or 0) >= req.min_price]
    if req.max_price is not None:
        filtered = [p for p in filtered if (p.get("price") or 0) <= req.max_price]
    if req.min_rating is not None:
        filtered = [p for p in filtered if (p.get("rating") or 0) >= req.min_rating]
    if req.category:
        filtered = [p for p in filtered if p.get("category") == req.category]
    return filtered


def _build_market_overview(keyword, platform, products, est_search_volume=0):
    if not products:
        return MarketOverview(
            keyword=keyword, platform=platform, total_results=0,
            avg_price=0, avg_rating=0, avg_review_count=0,
            price_range_min=0, price_range_max=0,
            competition_summary="unknown", market_opportunity_score=0,
            est_search_volume=0, avg_monthly_revenue=0,
        )
    prices    = [p["price"] for p in products if p.get("price")]
    ratings   = [p["rating"] for p in products if p.get("rating")]
    reviews   = [p["review_count"] for p in products if p.get("review_count")]
    scores    = [p["opportunity_score"] for p in products if p.get("opportunity_score")]
    revenues  = [p.get("estimated_monthly_revenue", 0) for p in products if p.get("estimated_monthly_revenue")]

    brands = {}
    for p in products:
        b = p.get("brand")
        if b:
            brands[b] = brands.get(b, 0) + 1
    top_brands = sorted(brands, key=brands.get, reverse=True)[:5]

    comp_levels = [p.get("competition_level") for p in products if p.get("competition_level")]
    low  = comp_levels.count("low")
    high = comp_levels.count("high")
    comp = "low" if low > high else "high" if high > low else "medium"

    return MarketOverview(
        keyword=keyword, platform=platform,
        total_results=len(products),
        avg_price=round(sum(prices)/len(prices), 2) if prices else 0,
        avg_rating=round(sum(ratings)/len(ratings), 2) if ratings else 0,
        avg_review_count=round(sum(reviews)/len(reviews)) if reviews else 0,
        price_range_min=min(prices) if prices else 0,
        price_range_max=max(prices) if prices else 0,
        top_brands=top_brands,
        competition_summary=comp,
        market_opportunity_score=round(sum(scores)/len(scores), 1) if scores else 0,
        est_search_volume=est_search_volume,
        avg_monthly_revenue=round(sum(revenues)/len(revenues), 2) if revenues else 0,
    )


def _dict_to_product_result(p):
    return ProductResult(
        asin=p.get("asin", ""),
        platform=Platform(p.get("platform", "amazon")),
        title=p.get("title", ""),
        brand=p.get("brand"),
        image_url=p.get("image_url"),
        price=p.get("price", 0),
        original_price=p.get("original_price"),
        discount_percent=p.get("discount_pct"),
        rating=p.get("rating", 0),
        review_count=p.get("review_count", 0),
        bsr=p.get("bsr"),
        bsr_category=p.get("bsr_category"),
        seller_count=p.get("seller_count"),
        in_stock=p.get("in_stock", True),
        platform_url=p.get("platform_url", ""),
        opportunity_score=p.get("opportunity_score"),
        competition_level=p.get("competition_level"),
        estimated_monthly_revenue=p.get("estimated_monthly_revenue"),
        estimated_monthly_sales=p.get("estimated_monthly_sales"),
        enriched=p.get("enriched", False),
        category_label=p.get("category_label"),
        seller_type=p.get("seller_type"),
        net_per_unit=p.get("net_per_unit"),
        sales_low=p.get("sales_low"),
        sales_high=p.get("sales_high"),
        sales_source=p.get("sales_source"),
        sales_note=p.get("sales_note"),
    )


def _dict_to_product_detail(p):
    return ProductDetail(
        asin=p.get("asin", ""),
        platform=Platform(p.get("platform", "amazon")),
        title=p.get("title", ""),
        brand=p.get("brand"),
        category=p.get("category"),
        platform_url=p.get("platform_url", ""),
        image_url=p.get("image_url"),
        image_urls=p.get("image_urls", []),
        price=p.get("price", 0),
        original_price=p.get("original_price"),
        discount_percent=p.get("discount_pct"),
        bsr=p.get("bsr"),
        bsr_category=p.get("bsr_category"),
        reviews=ReviewSummary(
            total_reviews=p.get("review_count", 0),
            average_rating=p.get("rating", 0),
            rating_breakdown=p.get("rating_breakdown", {})
            if isinstance(p.get("rating_breakdown"), dict) else {},
        ),
        variants=p.get("variants", []),
        best_seller_colors=p.get("best_seller_colors", []),
        sellers=p.get("sellers", []),
        seller_count=p.get("seller_count"),
        fulfilled_by_platform=p.get("fulfilled_by_platform", False),
        bullet_points=p.get("bullet_points", []),
        has_a_plus_content=p.get("has_a_plus", False),
        has_video=p.get("has_video", False),
        in_stock=p.get("in_stock", True),
        last_scraped_at=p.get("scraped_at") or datetime.now(timezone.utc),
        opportunity_score=p.get("opportunity_score"),
        competition_level=p.get("competition_level"),
        estimated_monthly_revenue=p.get("estimated_monthly_revenue"),
        estimated_monthly_sales=p.get("estimated_monthly_sales"),
    )


def _empty_response(keyword, platform):
    return ProductSearchResponse(
        market_overview=MarketOverview(
            keyword=keyword, platform=platform, total_results=0,
            avg_price=0, avg_rating=0, avg_review_count=0,
            price_range_min=0, price_range_max=0,
            competition_summary="unknown", market_opportunity_score=0,
            est_search_volume=0, avg_monthly_revenue=0,
        ),
        products=[], page=1, total_pages=0, credits_used=5,
    )