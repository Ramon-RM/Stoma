"""
routes/global_margin.py
------------------------------------------------------------------------------
  POST /global/margin/calculate   → US/GB margin breakdown + graph data (2 credits)
  GET  /global/margin/fee-rates   → referral / VAT rates + price tiers for one marketplace
  GET  /global/margin/categories  → supported category slugs

Amazon-only — matches every other global_* route in this codebase.
"""

from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from services.auth.global_dependencies import get_current_global_user, require_global_plan
from services.billing.global_credit_manager import check_global_credits, deduct_global_credits
from services.margin.global_calculator import calculate_global_margin_full
from config.global_constants import Marketplace
from config.global_margin_constants import (
    get_referral_fees, get_vat_rates, get_referral_tiers_json, GLOBAL_FEE_DATA_AS_OF,
)
from config.constants import CreditCost
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/global/margin", tags=["global-margin-calculator"])


class GlobalMarginRequest(BaseModel):
    category:         str   = "default"
    selling_price:    float = Field(..., gt=0)
    product_cost:     float = Field(..., ge=0)
    weight_g:         float = Field(default=500, gt=0)
    fulfillment_type: str   = "fba"        # "fba" | "self_ship"
    ads_spend_pct:    float = Field(default=10.0, ge=0, le=100)
    other_costs:      float = Field(default=0.0, ge=0)
    # ── new, optional ──
    tax_rate_override_pct:   Optional[float] = Field(default=None, ge=0, le=40)   # UK VAT %
    referral_pct_override:   Optional[float] = Field(default=None, ge=0, le=50)
    fulfilment_fee_override: Optional[float] = Field(default=None, ge=0)
    size_tier:               str = "large"                                        # US: "small" | "large"
    monthly_units:           int = Field(default=100, ge=1, le=100000)


@router.post("/calculate")
async def calculate(
    body: GlobalMarginRequest,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """
    Full US/GB margin calculation: referral, VAT (GB), FBA/self-ship, fuel + peak
    surcharges, DST (GB), ads, product cost -> profit, margin %, ROI, break-even,
    target prices and a price-sensitivity curve. Costs 2 credits.
    """
    require_global_plan(current_user)
    user_id = current_user["id"]
    check_global_credits(user_id, CreditCost.MARGIN_CALCULATE)

    try:
        result = calculate_global_margin_full(
            marketplace=marketplace,
            category=body.category,
            selling_price=body.selling_price,
            product_cost=body.product_cost,
            weight_g=body.weight_g,
            fulfillment_type=body.fulfillment_type,
            ads_spend_pct=body.ads_spend_pct,
            other_costs=body.other_costs,
            tax_rate_override_pct=body.tax_rate_override_pct,
            referral_pct_override=body.referral_pct_override,
            fulfilment_fee_override=body.fulfilment_fee_override,
            size_tier=body.size_tier,
            monthly_units=body.monthly_units,
        )
    except Exception as e:
        logger.error(f"[global] Margin calc failed [{marketplace.value}]: {e}")
        raise HTTPException(status_code=500, detail="Calculation failed. Please try again.")

    deduct_global_credits(
        user_id=user_id,
        cost=CreditCost.MARGIN_CALCULATE,
        action="global_margin_calculate",
        description=f"Margin calc: {marketplace.value} {body.selling_price} {body.category}",
    )

    return result


@router.get("/fee-rates")
def fee_rates(marketplace: Marketplace = Query(...), current_user: dict = Depends(get_current_global_user)):
    """Referral fee + VAT rates for one marketplace. No credit cost."""
    require_global_plan(current_user)
    return {
        "marketplace":    marketplace.value,
        "referral_fees":  get_referral_fees(marketplace),
        "referral_tiers": get_referral_tiers_json(marketplace),
        "vat_rates":      get_vat_rates(marketplace),
        "data_as_of":     GLOBAL_FEE_DATA_AS_OF,
    }


@router.get("/categories")
def categories(marketplace: Marketplace = Query(...), current_user: dict = Depends(get_current_global_user)):
    """Supported category slugs for this marketplace. No credit cost."""
    require_global_plan(current_user)
    return {"categories": list(get_referral_fees(marketplace).keys())}