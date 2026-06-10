"""
routes/margin.py
-----------------
Margin Calculator endpoints.

Endpoints:
  POST /margin/calculate   → full India margin breakdown
  GET  /margin/fee-rates   → current fee rates by category
  GET  /margin/categories  → list of all supported categories
"""

from fastapi import APIRouter, Depends, HTTPException
from services.auth.dependencies import get_current_user
from services.billing.credit_manager import check_credits, deduct_credits
from services.margin.calculator import calculate_margin
from config.constants import (
    CreditCost, AMAZON_REFERRAL_FEES, FLIPKART_COMMISSION_FEES, GST_RATES
)
from pydantic import BaseModel, Field
from typing import Optional
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/margin", tags=["margin-calculator"])


class MarginRequest(BaseModel):
    platform:         str   = "amazon"     # "amazon" | "flipkart"
    category:         str   = "default"
    selling_price:    float = Field(..., gt=0)
    product_cost:     float = Field(..., ge=0)
    weight_g:         float = Field(default=500, gt=0)
    fulfillment_type: str   = "fba"        # "fba"|"easy_ship"|"self_ship"|"flipkart"
    ads_spend_pct:    float = Field(default=10.0, ge=0, le=100)
    other_costs:      float = Field(default=0.0,  ge=0)
    shipping_zone:    str   = "national"   # "local"|"regional"|"national"


@router.post("/calculate")
async def calculate(
    body: MarginRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Full India margin calculation.
    Breaks down: GST, referral fee, FBA/shipping fee, closing fee,
    ads spend, product cost → net profit + margin % + ROI.
    Costs 2 credits.
    """
    user_id = current_user["id"]
    check_credits(user_id, CreditCost.MARGIN_CALCULATE)

    try:
        result = calculate_margin(
            platform=body.platform,
            category=body.category,
            selling_price=body.selling_price,
            product_cost=body.product_cost,
            weight_g=body.weight_g,
            fulfillment_type=body.fulfillment_type,
            ads_spend_pct=body.ads_spend_pct,
            other_costs=body.other_costs,
            shipping_zone=body.shipping_zone,
        )
    except Exception as e:
        logger.error(f"Margin calc failed: {e}")
        raise HTTPException(status_code=500, detail="Calculation failed. Please try again.")

    deduct_credits(
        user_id=user_id,
        cost=CreditCost.MARGIN_CALCULATE,
        action="margin_calculate",
        description=f"Margin calc: ₹{body.selling_price} {body.platform} {body.category}",
    )

    return result


@router.get("/fee-rates")
def fee_rates(current_user: dict = Depends(get_current_user)):
    """Returns all fee rates for both platforms. No credit cost."""
    return {
        "amazon_referral_fees":   AMAZON_REFERRAL_FEES,
        "flipkart_commission":    FLIPKART_COMMISSION_FEES,
        "gst_rates":              GST_RATES,
    }


@router.get("/categories")
def categories(current_user: dict = Depends(get_current_user)):
    """Returns all supported category slugs with display names."""
    return {
        "amazon": list(AMAZON_REFERRAL_FEES.keys()),
        "flipkart": list(FLIPKART_COMMISSION_FEES.keys()),
    }