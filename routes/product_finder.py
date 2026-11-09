"""
routes/product_finder.py
-------------------------
Product research endpoints — the core feature of Stoma Phase 1.

Endpoints:
  POST /products/search         → search by keyword, returns scored product list
  GET  /products/{asin}         → full product detail for one ASIN
  GET  /products/trending        → top BSR movers in last 24h
"""

from fastapi import APIRouter, Depends, HTTPException, status, Query
from services.auth.dependencies import get_current_user
from services.billing.credit_manager import check_credits, deduct_credits
from services.product.finder import search_products, get_product_detail
from config.constants import CreditCost, Platform
from models.product import (
    ProductSearchRequest, ProductSearchResponse, ProductDetail,
    EnrichRequest, EnrichResponse,
)
from services.product.enrich import enrich as enrich_asins
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/products", tags=["product-finder"])


@router.post("/search", response_model=ProductSearchResponse)
async def search(
    body: ProductSearchRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Searches Amazon.in or Flipkart for a keyword.
    Returns up to 20 products per page, scored by opportunity.
    Costs 5 credits per search.

    Response includes:
      - market_overview: avg price, competition level, top brands
      - products: scored list with opportunity score, competition level
    """
    user_id = current_user["id"]

    # Check before scraping — don't waste Bright Data credits if user is broke
    check_credits(user_id, CreditCost.PRODUCT_SEARCH)

    try:
        result = await search_products(body)
    except Exception as e:
        logger.error(f"Product search failed for user {user_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Search failed. Please try again in a moment."
        )

    # Only deduct if search actually returned results
    if result.products:
        deduct_credits(
            user_id=user_id,
            cost=CreditCost.PRODUCT_SEARCH,
            action="product_search",
            description=f"Product search: '{body.keyword}' on {body.platform}",
        )
    else:
        logger.info(f"No results for '{body.keyword}' — not deducting credits")

    return result


@router.post("/enrich", response_model=EnrichResponse)
async def enrich(
    body: EnrichRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Reads the product pages for up to 20 ASINs from the user's search and returns
    rank, category, seller count, seller type, net per unit and sales.
    No extra credits (part of the 5-credit search). Only ASINs already in the
    search cache are accepted, and there is a per-user daily cap on fresh scrapes.
    """
    return await enrich_asins("IN", body.asins, current_user["id"])


@router.get("/trending", response_model=list)
async def trending(
    platform: Platform = Query(default=Platform.AMAZON),
    limit: int = Query(default=10, ge=1, le=30),
    current_user: dict = Depends(get_current_user),
):
    """
    Returns products with the biggest BSR improvement in the last 24 hours.
    Pulled from competitor_snapshots table — no scrape cost, 0 credits.
    """
    from config.database import get_anon_client
    from datetime import datetime, timedelta, timezone

    db = get_anon_client()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()

    try:
        res = (
            db.table("competitor_snapshots")
            .select("asin, platform, price, bsr, rating, review_count, scraped_at")
            .eq("platform", platform.value)
            .gte("scraped_at", cutoff)
            .order("bsr", desc=False)
            .limit(limit)
            .execute()
        )
        return res.data or []
    except Exception as e:
        logger.error(f"Trending fetch failed: {e}")
        return []


@router.get("/{asin}", response_model=ProductDetail)
async def product_detail(
    asin: str,
    platform: Platform = Query(default=Platform.AMAZON),
    current_user: dict = Depends(get_current_user),
):
    """
    Returns full product detail for a single ASIN.
    Includes: all images, variants, best-seller colours, BSR history,
              seller list, bullet points, listing quality signals.
    Costs 3 credits.
    """
    user_id = current_user["id"]
    asin    = asin.upper().strip()

    if len(asin) < 5:
        raise HTTPException(status_code=400, detail="Invalid ASIN format.")

    check_credits(user_id, CreditCost.PRODUCT_DETAIL)

    detail = await get_product_detail(asin, platform)
    if not detail:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product {asin} not found or could not be scraped."
        )

    deduct_credits(
        user_id=user_id,
        cost=CreditCost.PRODUCT_DETAIL,
        action="product_detail",
        description=f"Product detail: {asin} on {platform}",
    )

    return detail