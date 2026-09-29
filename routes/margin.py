"""
routes/margin.py
-----------------
Margin Calculator endpoints (India).

  POST /margin/calculate   → full India margin breakdown + graph data (2 credits)
  GET  /margin/fee-rates   → current fee rates, tiers and GST by category
  GET  /margin/categories  → list of all supported categories

New optional request fields (all have safe defaults, so old callers still work):
  gst_rate_override_pct, referral_pct_override, fulfilment_fee_override,
  fee_gst_claimable, monthly_units
"""

from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from services.auth.dependencies import get_current_user
from services.billing.credit_manager import check_credits, deduct_credits
from services.margin.calculator import calculate_margin_full
from config.constants import CreditCost, FLIPKART_COMMISSION_FEES
from config.india_margin_constants import (
    AMAZON_REFERRAL_HEADLINE, GST_RATES_IN, GST_APPAREL_LIMIT, FEE_DATA_AS_OF,
    FLIPKART_ZERO_COMMISSION_BELOW, FLIPKART_ZERO_COMMISSION_CATEGORIES, referral_tiers_json,
)
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/margin", tags=["margin-calculator"])


class MarginRequest(BaseModel):
    platform:         str   = "amazon"     # "amazon" | "flipkart"
    category:         str   = "default"
    selling_price:    float = Field(..., gt=0)
    product_cost:     float = Field(..., ge=0)
    weight_g:         float = Field(default=500, gt=0)
    fulfillment_type: str   = "fba"        # "fba" | "easy_ship" | "self_ship"
    ads_spend_pct:    float = Field(default=10.0, ge=0, le=100)
    other_costs:      float = Field(default=0.0,  ge=0)
    shipping_zone:    str   = "national"   # "local" | "regional" | "national"
    # ── new, optional ──
    gst_rate_override_pct:   Optional[float] = Field(default=None, ge=0, le=40)
    referral_pct_override:   Optional[float] = Field(default=None, ge=0, le=50)
    fulfilment_fee_override: Optional[float] = Field(default=None, ge=0)
    fee_gst_claimable:       bool = True
    monthly_units:           int  = Field(default=100, ge=1, le=100000)


@router.post("/calculate")
async def calculate(
    body: MarginRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Full India margin calculation: GST, referral, closing, weight handling,
    pick & pack, ads, product cost -> net profit, margin %, ROI, break-even,
    target prices and a price-sensitivity curve. Costs 2 credits.
    """
    user_id = current_user["id"]
    check_credits(user_id, CreditCost.MARGIN_CALCULATE)

    try:
        result = calculate_margin_full(
            platform=body.platform,
            category=body.category,
            selling_price=body.selling_price,
            product_cost=body.product_cost,
            weight_g=body.weight_g,
            fulfillment_type=body.fulfillment_type,
            ads_spend_pct=body.ads_spend_pct,
            other_costs=body.other_costs,
            shipping_zone=body.shipping_zone,
            gst_rate_override_pct=body.gst_rate_override_pct,
            referral_pct_override=body.referral_pct_override,
            fulfilment_fee_override=body.fulfilment_fee_override,
            fee_gst_claimable=body.fee_gst_claimable,
            monthly_units=body.monthly_units,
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
    """All fee rates for both platforms. No credit cost."""
    return {
        "amazon_referral_fees":   AMAZON_REFERRAL_HEADLINE,      # rate ABOVE ₹1,000 (headline)
        "referral_tiers":         referral_tiers_json(),         # price-tiered rates
        "flipkart_commission":    FLIPKART_COMMISSION_FEES,
        "flipkart_zero_commission_below": FLIPKART_ZERO_COMMISSION_BELOW,
        "flipkart_zero_commission_categories": sorted(FLIPKART_ZERO_COMMISSION_CATEGORIES),
        "gst_rates":              GST_RATES_IN,
        "gst_apparel_limit":      GST_APPAREL_LIMIT,
        "data_as_of":             FEE_DATA_AS_OF,
    }


@router.get("/categories")
def categories(current_user: dict = Depends(get_current_user)):
    """All supported category slugs."""
    return {
        "amazon":   list(AMAZON_REFERRAL_HEADLINE.keys()),
        "flipkart": list(FLIPKART_COMMISSION_FEES.keys()),
    }