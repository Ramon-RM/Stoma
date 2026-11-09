"""
services/product/global_finder.py
------------------------------------------------------------------------------
NEW FILE. services/product/finder.py is not touched.

Marketplace-aware counterpart to your India Product Finder orchestration.
Reuses your EXISTING Pydantic models (ProductSearchRequest,
ProductSearchResponse, ProductResult, MarketOverview, ProductDetail,
ReviewSummary) directly by import — those are pure data shapes with
nothing India-specific baked in, so only the orchestration logic needed
duplicating, not the models.
"""
import asyncio
from services.cache.redis_cache import cached_call, make_key, TTL_PRODUCT_SEARCH
from datetime import datetime, timezone
from typing import Optional
from config.database import get_anon_client, get_service_client
from config.constants import Platform
from config.global_constants import Marketplace
from services.scraper.global_brightdata_client import scrape_global_amazon_search, scrape_global_amazon_product
from services.scraper.global_amazon_scraper import parse_search_results, parse_product_page
from services.product.global_scorer import score_and_rank_global, compute_opportunity_score_global
from services.product.global_sales_estimator import estimate_global_monthly_sales, estimate_global_monthly_revenue
from models.product import (
    ProductSearchRequest, ProductSearchResponse, ProductResult,
    MarketOverview, ProductDetail, ReviewSummary,
)
from logs.logger import get_logger

logger = get_logger(__name__)


async def search_global_products(request: ProductSearchRequest, marketplace: Marketplace) -> ProductSearchResponse:
    keyword = request.keyword.strip().lower()

    async def _load_products():
        cached = _get_search_cache(keyword, marketplace, request.category)
        if cached:
            logger.info(f"[global] Cache HIT (postgres) for '{keyword}' [{marketplace.value}]")
            return _fetch_products_from_cache(cached["asins"], marketplace)

        logger.info(f"[global] Cache MISS for '{keyword}' [{marketplace.value}] — scraping now")
        raw_products = await _scrape_many_pages(keyword, marketplace)
        if not raw_products:
            logger.error(f"[global] 0 products for '{keyword}' [{marketplace.value}]")
            return []

        scored   = score_and_rank_global(raw_products, marketplace)
        enriched = _enrich_with_estimates(scored, marketplace)

        asins = [p["asin"] for p in enriched if p.get("asin")]
        _write_product_cache(enriched, marketplace)
        _write_search_cache(keyword, marketplace, request.category, asins, len(enriched))
        return enriched

    redis_key = make_key("search3", marketplace.value, keyword, request.category or "-")
    products = await cached_call(redis_key, TTL_PRODUCT_SEARCH, _load_products)

    if not products:
        return _empty_response(keyword)

    products = _apply_filters(products, request)

    page_size     = 100   # the dashboard pages through the list itself (20 per page)
    start         = (request.page - 1) * page_size
    page_products = products[start: start + page_size]

    from services.product.enrich import decorate   # adds category/seller/net/sales fields, no scraping
    decorate(marketplace.value, page_products)

    market_overview = _build_market_overview(keyword, products)
    product_results = [_dict_to_product_result(p) for p in page_products]

    return ProductSearchResponse(
        market_overview=market_overview,
        products=product_results,
        page=request.page,
        total_pages=max(1, -(-len(products) // page_size)),
        credits_used=5,
    )


SEARCH_PAGES = 3   # Amazon shows ~16-22 organic products per page; 3 pages gives ~50-60


async def _scrape_one_page(keyword, marketplace, pg):
    html = await scrape_global_amazon_search(keyword, marketplace, pg)
    return parse_search_results(html, marketplace) if html else []


async def _scrape_many_pages(keyword, marketplace):
    """Scrape result pages 1..SEARCH_PAGES at once, merge, and drop duplicate ASINs."""
    results = await asyncio.gather(
        *[_scrape_one_page(keyword, marketplace, pg) for pg in range(1, SEARCH_PAGES + 1)],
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


async def get_global_product_detail(asin: str, marketplace: Marketplace) -> Optional[ProductDetail]:
    cached = _get_product_cache(asin, marketplace)
    if cached:
        return _dict_to_product_detail(cached)

    html = await scrape_global_amazon_product(asin, marketplace)
    if not html:
        return None

    raw = parse_product_page(html, asin, marketplace)
    if not raw:
        return None

    if not raw.get("best_seller_colors"):
        from services.product.colour_share import parse_colour_share
        raw["best_seller_colors"] = parse_colour_share(html)

    score, level = compute_opportunity_score_global(raw, marketplace)
    raw["opportunity_score"]         = score
    raw["competition_level"]         = level
    raw["scraped_at"]                = datetime.now(timezone.utc).isoformat()
    raw["estimated_monthly_sales"]   = estimate_global_monthly_sales(raw.get("bsr"), marketplace)
    raw["estimated_monthly_revenue"] = estimate_global_monthly_revenue(raw.get("bsr"), raw.get("price", 0), marketplace)

    _write_product_cache([raw], marketplace)
    return _dict_to_product_detail(raw)


def _enrich_with_estimates(products: list[dict], marketplace: Marketplace) -> list[dict]:
    for p in products:
        bsr, price = p.get("bsr"), p.get("price", 0)
        p["estimated_monthly_sales"]   = estimate_global_monthly_sales(bsr, marketplace)
        p["estimated_monthly_revenue"] = estimate_global_monthly_revenue(bsr, price, marketplace)
    return products


# ── Cache helpers — global_search_cache / global_product_cache ────────────

def _get_search_cache(keyword, marketplace, category):
    try:
        db = get_anon_client()
        query = (
            db.table("global_search_cache")
            .select("asins, total_results, cached_at")
            .eq("keyword", keyword)
            .eq("marketplace", marketplace.value)
            .gt("expires_at", datetime.now(timezone.utc).isoformat())
        )
        if category:
            query = query.eq("category", category)
        else:
            query = query.is_("category", "null")
        res = query.single().execute()
        return res.data if res.data else None
    except Exception as e:
        logger.warning(f"[global] Cache read failed (non-fatal): {e}")
        return None


def _write_search_cache(keyword, marketplace, category, asins, total):
    try:
        db = get_service_client()
        db.table("global_search_cache").upsert({
            "keyword":       keyword,
            "marketplace":   marketplace.value,
            "category":      category,
            "asins":         asins,
            "total_results": total,
        }, on_conflict="keyword,marketplace,category").execute()
    except Exception as e:
        logger.warning(f"[global] Cache write failed (non-fatal): {e}")


def _get_product_cache(asin, marketplace):
    try:
        db = get_anon_client()
        res = (
            db.table("global_product_cache")
            .select("*")
            .eq("asin", asin)
            .eq("marketplace", marketplace.value)
            .gt("cache_expires_at", datetime.now(timezone.utc).isoformat())
            .single()
            .execute()
        )
        return res.data if res.data else None
    except Exception:
        return None


def _fetch_products_from_cache(asins, marketplace):
    try:
        db = get_anon_client()
        res = (
            db.table("global_product_cache")
            .select("*")
            .in_("asin", asins)
            .eq("marketplace", marketplace.value)
            .execute()
        )
        if not res.data:
            return []
        order_map = {asin: i for i, asin in enumerate(asins)}
        products = sorted(res.data, key=lambda p: order_map.get(p["asin"], 999))
        return _enrich_with_estimates(products, marketplace)
    except Exception as e:
        logger.warning(f"[global] Cache fetch failed: {e}")
        return []


def _write_product_cache(products, marketplace):
    try:
        db = get_service_client()
        rows = []
        for p in products:
            if not p.get("asin"):
                continue
            rows.append({
                "asin":                  p["asin"],
                "marketplace":           marketplace.value,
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
                "seller_count":          p.get("seller_count"),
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
            db.table("global_product_cache").upsert(rows, on_conflict="asin,marketplace").execute()
    except Exception as e:
        logger.warning(f"[global] Product cache write failed (non-fatal): {e}")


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


def _build_market_overview(keyword, products):
    if not products:
        return MarketOverview(
            keyword=keyword, platform=Platform.AMAZON, total_results=0,
            avg_price=0, avg_rating=0, avg_review_count=0,
            price_range_min=0, price_range_max=0,
            competition_summary="unknown", market_opportunity_score=0,
            est_search_volume=0, avg_monthly_revenue=0,
        )
    prices   = [p["price"] for p in products if p.get("price")]
    ratings  = [p["rating"] for p in products if p.get("rating")]
    reviews  = [p["review_count"] for p in products if p.get("review_count")]
    scores   = [p["opportunity_score"] for p in products if p.get("opportunity_score")]
    revenues = [p.get("estimated_monthly_revenue", 0) for p in products if p.get("estimated_monthly_revenue")]

    brands = {}
    for p in products:
        b = p.get("brand")
        if b:
            brands[b] = brands.get(b, 0) + 1
    top_brands = sorted(brands, key=brands.get, reverse=True)[:5]

    comp_levels = [p.get("competition_level") for p in products if p.get("competition_level")]
    low, high = comp_levels.count("low"), comp_levels.count("high")
    comp = "low" if low > high else "high" if high > low else "medium"

    return MarketOverview(
        keyword=keyword, platform=Platform.AMAZON,
        total_results=len(products),
        avg_price=round(sum(prices)/len(prices), 2) if prices else 0,
        avg_rating=round(sum(ratings)/len(ratings), 2) if ratings else 0,
        avg_review_count=round(sum(reviews)/len(reviews)) if reviews else 0,
        price_range_min=min(prices) if prices else 0,
        price_range_max=max(prices) if prices else 0,
        top_brands=top_brands,
        competition_summary=comp,
        market_opportunity_score=round(sum(scores)/len(scores), 1) if scores else 0,
        est_search_volume=0,  # not wired for global yet — comes with the Keyword Research step
        avg_monthly_revenue=round(sum(revenues)/len(revenues), 2) if revenues else 0,
    )


def _dict_to_product_result(p):
    return ProductResult(
        asin=p.get("asin", ""), platform=Platform.AMAZON, title=p.get("title", ""),
        brand=p.get("brand"), image_url=p.get("image_url"),
        price=p.get("price", 0), original_price=p.get("original_price"),
        discount_percent=p.get("discount_pct"), rating=p.get("rating", 0),
        review_count=p.get("review_count", 0), bsr=p.get("bsr"),
        bsr_category=p.get("bsr_category"), seller_count=p.get("seller_count"),
        in_stock=p.get("in_stock", True), platform_url=p.get("platform_url", ""),
        opportunity_score=p.get("opportunity_score"), competition_level=p.get("competition_level"),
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
        asin=p.get("asin", ""), platform=Platform.AMAZON, title=p.get("title", ""),
        brand=p.get("brand"), category=p.get("category"), platform_url=p.get("platform_url", ""),
        image_url=p.get("image_url"), image_urls=p.get("image_urls", []),
        price=p.get("price", 0), original_price=p.get("original_price"),
        discount_percent=p.get("discount_pct"), bsr=p.get("bsr"), bsr_category=p.get("bsr_category"),
        reviews=ReviewSummary(
            total_reviews=p.get("review_count", 0), average_rating=p.get("rating", 0),
            rating_breakdown=p.get("rating_breakdown", {}) if isinstance(p.get("rating_breakdown"), dict) else {},
        ),
        variants=p.get("variants", []), best_seller_colors=p.get("best_seller_colors", []),
        sellers=p.get("sellers", []), seller_count=p.get("seller_count"),
        fulfilled_by_platform=p.get("fulfilled_by_platform", False), bullet_points=p.get("bullet_points", []),
        has_a_plus_content=p.get("has_a_plus", False), has_video=p.get("has_video", False),
        in_stock=p.get("in_stock", True), last_scraped_at=p.get("scraped_at") or datetime.now(timezone.utc),
        opportunity_score=p.get("opportunity_score"), competition_level=p.get("competition_level"),
        estimated_monthly_revenue=p.get("estimated_monthly_revenue"), estimated_monthly_sales=p.get("estimated_monthly_sales"),
    )


def _empty_response(keyword):
    return ProductSearchResponse(
        market_overview=MarketOverview(
            keyword=keyword, platform=Platform.AMAZON, total_results=0,
            avg_price=0, avg_rating=0, avg_review_count=0,
            price_range_min=0, price_range_max=0,
            competition_summary="unknown", market_opportunity_score=0,
            est_search_volume=0, avg_monthly_revenue=0,
        ),
        products=[], page=1, total_pages=0, credits_used=5,
    )