"""
services/product/finder.py
---------------------------
Orchestrates the full product search flow.

Flow:
  1. Check search cache in Supabase (avoid re-scraping same keyword within 6h)
  2. If cache miss → scrape via Bright Data → parse → score
  3. Write results to product_cache and search_cache
  4. Return structured ProductSearchResponse

Also handles single product detail fetch (GET /products/{asin}).
"""

from datetime import datetime, timezone
from typing import Optional
from config.database import get_anon_client, get_service_client
from config.constants import Platform, SCRAPER_MAX_RESULTS
from services.scraper.brightdata_client import scrape_amazon_search, scrape_amazon_product, scrape_flipkart_search
from services.scraper.amazon_scraper import parse_search_results, parse_product_page
from services.product.scorer import score_and_rank, compute_opportunity_score
from models.product import (
    ProductSearchRequest, ProductSearchResponse, ProductResult,
    MarketOverview, ProductDetail, ReviewSummary
)
from logs.logger import get_logger

logger = get_logger(__name__)


async def search_products(request: ProductSearchRequest) -> ProductSearchResponse:
    """
    Main product search. Checks cache first, scrapes if needed.
    Returns full ProductSearchResponse with market overview + scored product list.
    """
    keyword  = request.keyword.strip().lower()
    platform = request.platform

    # ── 1. Check search cache ──────────────────────────────────────────────
    cached = _get_search_cache(keyword, platform, request.category)
    if cached:
        logger.info(f"Search cache HIT: '{keyword}' on {platform}")
        products = _fetch_products_from_cache(cached["asins"], platform)
    else:
        # ── 2. Scrape ──────────────────────────────────────────────────────
        logger.info(f"Search cache MISS: scraping '{keyword}' on {platform}")
        raw_products = await _scrape_search(keyword, platform, request.page)

        if not raw_products:
            return _empty_response(keyword, platform)

        # ── 3. Score ───────────────────────────────────────────────────────
        scored = score_and_rank(raw_products)

        # ── 4. Write to cache ──────────────────────────────────────────────
        asins = [p["asin"] for p in scored if p.get("asin")]
        _write_product_cache(scored, platform)
        _write_search_cache(keyword, platform, request.category, asins, len(scored))

        products = scored

    # Apply filters (price, rating) — done in Python after fetch
    products = _apply_filters(products, request)

    # Paginate
    page_size = 20
    start     = (request.page - 1) * page_size
    page_products = products[start: start + page_size]

    # Build response
    market_overview = _build_market_overview(keyword, platform, products)
    product_results = [_dict_to_product_result(p) for p in page_products]

    return ProductSearchResponse(
        market_overview=market_overview,
        products=product_results,
        page=request.page,
        total_pages=max(1, -(-len(products) // page_size)),  # ceiling division
        credits_used=5,
    )


async def get_product_detail(asin: str, platform: Platform) -> Optional[ProductDetail]:
    """
    Fetches full product detail for a single ASIN.
    Checks product_cache first. Scrapes if cache is stale.
    """
    # Check cache
    cached = _get_product_cache(asin, platform)
    if cached:
        logger.info(f"Product cache HIT: {asin}")
        return _dict_to_product_detail(cached)

    # Scrape
    logger.info(f"Product cache MISS: scraping {asin}")
    if platform == Platform.AMAZON:
        html = await scrape_amazon_product(asin)
        if not html:
            return None
        raw = parse_product_page(html, asin)
    else:
        # Flipkart detail scrape — Phase 1 uses Amazon only
        logger.warning("Flipkart detail scrape not yet implemented")
        return None

    if not raw:
        return None

    score, level = compute_opportunity_score(raw)
    raw["opportunity_score"]  = score
    raw["competition_level"]  = level
    raw["scraped_at"]         = datetime.now(timezone.utc).isoformat()

    _write_product_cache([raw], platform)
    return _dict_to_product_detail(raw)


# ── Cache helpers ──────────────────────────────────────────────────────────

def _get_search_cache(keyword: str, platform: Platform, category: Optional[str]) -> Optional[dict]:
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
    except Exception:
        return None


def _write_search_cache(
    keyword: str, platform: Platform,
    category: Optional[str], asins: list[str], total: int
) -> None:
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
        logger.warning(f"Failed to write search cache: {e}")


def _get_product_cache(asin: str, platform: Platform) -> Optional[dict]:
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


def _fetch_products_from_cache(asins: list[str], platform: Platform) -> list[dict]:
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
        # Preserve the original order from asins list
        order_map = {asin: i for i, asin in enumerate(asins)}
        return sorted(res.data, key=lambda p: order_map.get(p["asin"], 999))
    except Exception as e:
        logger.warning(f"Failed to fetch products from cache: {e}")
        return []


def _write_product_cache(products: list[dict], platform: Platform) -> None:
    try:
        db = get_service_client()
        rows = []
        for p in products:
            if not p.get("asin"):
                continue
            rows.append({
                "asin":                 p["asin"],
                "platform":             platform.value,
                "title":                p.get("title", ""),
                "brand":                p.get("brand"),
                "category":             p.get("category"),
                "image_url":            p.get("image_url"),
                "image_urls":           p.get("image_urls", []),
                "platform_url":         p.get("platform_url", ""),
                "price":                p.get("price", 0),
                "original_price":       p.get("original_price"),
                "discount_pct":         p.get("discount_pct"),
                "bsr":                  p.get("bsr"),
                "bsr_category":         p.get("bsr_category"),
                "rating":               p.get("rating", 0),
                "review_count":         p.get("review_count", 0),
                "rating_breakdown":     p.get("rating_breakdown", {}),
                "variants":             p.get("variants", []),
                "best_seller_colors":   p.get("best_seller_colors", []),
                "seller_count":         p.get("seller_count", 0),
                "sellers":              p.get("sellers", []),
                "fulfilled_by_platform":p.get("fulfilled_by_platform", False),
                "bullet_points":        p.get("bullet_points", []),
                "has_a_plus":           p.get("has_a_plus", False),
                "has_video":            p.get("has_video", False),
                "in_stock":             p.get("in_stock", True),
                "opportunity_score":    p.get("opportunity_score"),
                "competition_level":    p.get("competition_level"),
            })
        if rows:
            db.table("product_cache").upsert(rows, on_conflict="asin,platform").execute()
    except Exception as e:
        logger.warning(f"Failed to write product cache: {e}")


# ── Scrape dispatch ────────────────────────────────────────────────────────

async def _scrape_search(keyword: str, platform: Platform, page: int) -> list[dict]:
    if platform == Platform.AMAZON:
        html = await scrape_amazon_search(keyword, page)
        if not html:
            return []
        return parse_search_results(html)
    else:
        html = await scrape_flipkart_search(keyword, page)
        if not html:
            return []
        # Flipkart parser — will be added in flipkart_scraper.py
        logger.warning("Flipkart search parser not yet implemented — returning empty")
        return []


# ── Filters ────────────────────────────────────────────────────────────────

def _apply_filters(products: list[dict], req: ProductSearchRequest) -> list[dict]:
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


# ── Response builders ──────────────────────────────────────────────────────

def _build_market_overview(keyword: str, platform: Platform, products: list[dict]) -> MarketOverview:
    if not products:
        return MarketOverview(
            keyword=keyword, platform=platform, total_results=0,
            avg_price=0, avg_rating=0, avg_review_count=0,
            price_range_min=0, price_range_max=0,
            competition_summary="unknown", market_opportunity_score=0
        )

    prices   = [p["price"] for p in products if p.get("price")]
    ratings  = [p["rating"] for p in products if p.get("rating")]
    reviews  = [p["review_count"] for p in products if p.get("review_count")]
    scores   = [p["opportunity_score"] for p in products if p.get("opportunity_score")]

    brands = {}
    for p in products:
        b = p.get("brand")
        if b:
            brands[b] = brands.get(b, 0) + 1
    top_brands = sorted(brands, key=brands.get, reverse=True)[:5]

    competition_levels = [p.get("competition_level") for p in products if p.get("competition_level")]
    low_count  = competition_levels.count("low")
    high_count = competition_levels.count("high")
    if low_count > high_count:
        competition_summary = "low"
    elif high_count > low_count:
        competition_summary = "high"
    else:
        competition_summary = "medium"

    return MarketOverview(
        keyword=keyword,
        platform=platform,
        total_results=len(products),
        avg_price=round(sum(prices) / len(prices), 2) if prices else 0,
        avg_rating=round(sum(ratings) / len(ratings), 2) if ratings else 0,
        avg_review_count=round(sum(reviews) / len(reviews)) if reviews else 0,
        price_range_min=min(prices) if prices else 0,
        price_range_max=max(prices) if prices else 0,
        top_brands=top_brands,
        competition_summary=competition_summary,
        market_opportunity_score=round(sum(scores) / len(scores), 1) if scores else 0,
    )


def _dict_to_product_result(p: dict) -> ProductResult:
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
    )


def _dict_to_product_detail(p: dict) -> ProductDetail:
    from datetime import datetime
    review_data = p.get("rating_breakdown", {})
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
            rating_breakdown=review_data if isinstance(review_data, dict) else {},
        ),
        variants=p.get("variants", []),
        best_seller_colors=p.get("best_seller_colors", []),
        sellers=p.get("sellers", []),
        seller_count=p.get("seller_count", 0),
        fulfilled_by_platform=p.get("fulfilled_by_platform", False),
        bullet_points=p.get("bullet_points", []),
        has_a_plus_content=p.get("has_a_plus", False),
        has_video=p.get("has_video", False),
        in_stock=p.get("in_stock", True),
        last_scraped_at=p.get("scraped_at") or datetime.now(timezone.utc),
        opportunity_score=p.get("opportunity_score"),
        competition_level=p.get("competition_level"),
    )


def _empty_response(keyword: str, platform: Platform) -> ProductSearchResponse:
    return ProductSearchResponse(
        market_overview=MarketOverview(
            keyword=keyword, platform=platform, total_results=0,
            avg_price=0, avg_rating=0, avg_review_count=0,
            price_range_min=0, price_range_max=0,
            competition_summary="unknown", market_opportunity_score=0
        ),
        products=[],
        page=1,
        total_pages=0,
        credits_used=5,
    )