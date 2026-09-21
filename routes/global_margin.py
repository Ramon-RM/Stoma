"""
routes/global_margin.py
------------------------------------------------------------------------------
NEW FILE. routes/margin.py (India, Razorpay-credits) is not touched.

  POST /global/margin/calculate   → full US/GB margin breakdown (2 credits)
  GET  /global/margin/fee-rates   → referral/VAT rates for one marketplace
  GET  /global/margin/categories  → supported category slugs

Amazon-only — matches every other global_* route in this codebase.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from services.auth.global_dependencies import get_current_global_user, require_global_plan
from services.billing.global_credit_manager import check_global_credits, deduct_global_credits
from services.margin.global_calculator import calculate_global_margin
from config.global_constants import Marketplace
from config.global_margin_constants import get_referral_fees, get_vat_rates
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


@router.post("/calculate")
async def calculate(
    body: GlobalMarginRequest,
    marketplace: Marketplace = Query(...),
    current_user: dict = Depends(get_current_global_user),
):
    """
    Full US/GB margin calculation — referral fee, VAT (GB only), FBA/self-
    ship fee, ads spend, product cost → net profit + margin % + ROI.
    Costs 2 credits — same per-action cost as India's Margin Calculator.
    """
    require_global_plan(current_user)
    user_id = current_user["id"]
    check_global_credits(user_id, CreditCost.MARGIN_CALCULATE)

    try:
        result = calculate_global_margin(
            marketplace=marketplace,
            category=body.category,
            selling_price=body.selling_price,
            product_cost=body.product_cost,
            weight_g=body.weight_g,
            fulfillment_type=body.fulfillment_type,
            ads_spend_pct=body.ads_spend_pct,
            other_costs=body.other_costs,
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
        "marketplace":   marketplace.value,
        "referral_fees": get_referral_fees(marketplace),
        "vat_rates":     get_vat_rates(marketplace),
    }


@router.get("/categories")
def categories(marketplace: Marketplace = Query(...), current_user: dict = Depends(get_current_global_user)):
    """Supported category slugs for this marketplace. No credit cost."""
    require_global_plan(current_user)
    return {"categories": list(get_referral_fees(marketplace).keys())}