"""
routes/global_listing_optimizer.py
------------------------------------------------------------------------------
NEW FILE. routes/listing.py (India) is not touched.

  POST /global/listing/optimize   → generate a fresh AI listing rewrite
  GET  /global/listing/history    → past optimizations for this marketplace
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from services.auth.global_dependencies import get_current_global_user, require_global_plan
from services.billing.global_credit_manager import check_global_credits, deduct_global_credits
from services.listing.global_optimizer import (
    optimize_listing, get_optimization_history, LISTING_OPTIMIZE_COST,
)
from config.global_constants import Marketplace
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/global/listing", tags=["global-listing-optimizer"])


class GlobalListingOptimizeRequest(BaseModel):
    asin: str = Field(..., min_length=5, max_length=20)


@router.post("/optimize")
async def optimize(
    body: GlobalListingOptimizeRequest,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """Generates a fresh AI listing rewrite for one ASIN. Costs 50 credits."""
    require_global_plan(current_user)
    user_id = current_user["id"]
    asin = body.asin.strip().upper()

    check_global_credits(user_id, LISTING_OPTIMIZE_COST)

    result = await optimize_listing(user_id, asin, marketplace)
    if not result:
        raise HTTPException(
            status_code=404,
            detail=f"Could not generate a listing optimization for {asin}. Check the ASIN and try again.",
        )

    deduct_global_credits(
        user_id=user_id,
        cost=LISTING_OPTIMIZE_COST,
        action="global_listing_optimize",
        description=f"Listing optimization: {asin} [{marketplace.value}]",
    )

    return result


@router.get("/history")
def history(
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """Past optimizations for this user on this marketplace. No credit cost."""
    require_global_plan(current_user)
    return {"optimizations": get_optimization_history(current_user["id"], marketplace)}