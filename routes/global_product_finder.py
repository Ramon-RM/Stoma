"""
routes/global_product_finder.py
------------------------------------------------------------------------------
NEW FILE. routes/product_finder.py is not touched — India's endpoints are
completely unaffected.

  POST /global/products/search   → search Amazon.com or Amazon.co.uk
  POST /global/products/enrich   → rank, category, seller count/type, net, sales for ASINs from a search
  GET  /global/products/{asin}   → full detail for one ASIN

`marketplace` is a required query param here (not optional/defaulted),
since there's no sensible default the way India's routes default to
Amazon.in — a global request has to say which of US/GB it means.

Requires an active global plan (require_global_plan) — global has no
free tier, so "no plan yet" is a hard stop here, checked before credits
are even looked at.
"""

from fastapi import APIRouter, Depends, HTTPException, status, Query
from services.auth.global_dependencies import get_current_global_user, require_global_plan
from services.billing.global_credit_manager import check_global_credits, deduct_global_credits
from services.product.global_finder import search_global_products, get_global_product_detail
from services.product.enrich import enrich as enrich_asins
from config.global_constants import Marketplace
from config.constants import CreditCost
from models.product import (
    ProductSearchRequest, ProductSearchResponse, ProductDetail,
    EnrichRequest, EnrichResponse,
)
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/global/products", tags=["global-product-finder"])


@router.post("/search", response_model=ProductSearchResponse)
async def search(
    body: ProductSearchRequest,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """Searches Amazon.com or Amazon.co.uk for a keyword. Costs 5 credits — same as India."""
    require_global_plan(current_user)
    user_id = current_user["id"]

    check_global_credits(user_id, CreditCost.PRODUCT_SEARCH)

    try:
        result = await search_global_products(body, marketplace)
    except Exception as e:
        logger.error(f"[global] Product search failed for user {user_id}: {e}")
        raise HTTPException(status_code=500, detail="Search failed. Please try again in a moment.")

    if result.products:
        deduct_global_credits(
            user_id=user_id,
            cost=CreditCost.PRODUCT_SEARCH,
            action="global_product_search",
            description=f"Product search: '{body.keyword}' [{marketplace.value}]",
        )
    else:
        logger.info(f"[global] No results for '{body.keyword}' [{marketplace.value}] — not deducting credits")

    return result


@router.post("/enrich", response_model=EnrichResponse)
async def enrich(
    body: EnrichRequest,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """
    Reads the product pages for up to 20 ASINs from the user's search and returns
    rank, category, seller count, seller type, net per unit and sales.
    No extra credits (part of the 5-credit search).
    """
    require_global_plan(current_user)
    return await enrich_asins(marketplace.value, body.asins, current_user["id"])


@router.get("/{asin}", response_model=ProductDetail)
async def product_detail(
    asin: str,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """Full product detail for one ASIN on the given marketplace. Costs 3 credits — same as India."""
    require_global_plan(current_user)
    user_id = current_user["id"]
    asin = asin.upper().strip()

    if len(asin) < 5:
        raise HTTPException(status_code=400, detail="Invalid ASIN format.")

    check_global_credits(user_id, CreditCost.PRODUCT_DETAIL)

    detail = await get_global_product_detail(asin, marketplace)
    if not detail:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product {asin} not found or could not be scraped.",
        )

    deduct_global_credits(
        user_id=user_id,
        cost=CreditCost.PRODUCT_DETAIL,
        action="global_product_detail",
        description=f"Product detail: {asin} [{marketplace.value}]",
    )

    return detail