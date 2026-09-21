"""
services/margin/global_calculator.py
------------------------------------------------------------------------------
NEW FILE. services/margin/calculator.py (India) is not touched.

Marketplace-aware Margin Calculator for Amazon.com (US) and Amazon.co.uk
(GB). Same output shape as India's calculate_margin() so the frontend
renders both with one visual style, with two real structural differences:

  - US: no VAT/GST-style component. US sales tax is collected by Amazon
    as marketplace facilitator ON TOP of the displayed price in most
    states — it isn't baked into the price the way India's GST or UK's
    VAT is, so it never reduces the seller's margin here (same reasoning
    already used in config/global_fee_constants.py's GLOBAL_TAX_RATE_DEFAULT
    for the Opportunity Score).
  - GB: VAT IS embedded in the displayed price, backed out here exactly
    like India's calculator backs out GST.
  - Furniture on both US and GB is fee-tiered: the flat rate up to a
    price threshold, a lower rate on the remainder.
  - No "Easy Ship" — that's an Amazon.in-specific program. Global
    fulfilment_type is only "fba" or "self_ship".
"""

from config.global_constants import Marketplace
from config.global_margin_constants import (
    get_referral_fees, get_vat_rates, get_fba_fees, get_self_ship_rates,
    FURNITURE_TIER_THRESHOLD_USD, FURNITURE_TIER_ABOVE_RATE_US,
    FURNITURE_TIER_THRESHOLD_GBP, FURNITURE_TIER_ABOVE_RATE_GB,
    US_MEDIA_CLOSING_FEE, US_MEDIA_CATEGORIES,
)
from logs.logger import get_logger

logger = get_logger(__name__)


def calculate_global_margin(
    marketplace:      Marketplace,
    category:         str,
    selling_price:    float,
    product_cost:     float,
    weight_g:         float,
    fulfillment_type: str,      # "fba" | "self_ship"
    ads_spend_pct:    float,
    other_costs:      float,
) -> dict:
    if selling_price <= 0:
        return _zero_result()

    result: dict = {}

    # ── VAT / tax component ────────────────────────────────────────────
    if marketplace == Marketplace.GB:
        vat_rates = get_vat_rates(marketplace)
        vat_rate = vat_rates.get(category, vat_rates["default"])
        vat_component = selling_price - (selling_price / (1 + vat_rate))
        price_ex_vat = selling_price / (1 + vat_rate)
    else:
        # US: nothing embedded in the price to back out. Fields are still
        # returned (as 0) so the frontend doesn't need marketplace-specific
        # branching just to read the response shape.
        vat_rate = 0.0
        vat_component = 0.0
        price_ex_vat = selling_price

    result["selling_price"] = round(selling_price, 2)
    result["vat_rate_pct"]  = round(vat_rate * 100, 2)
    result["vat_component"] = round(vat_component, 2)
    result["price_ex_vat"]  = round(price_ex_vat, 2)

    # ── Referral fee (with furniture tiering) ──────────────────────────
    referral_fee = _get_referral_fee(marketplace, selling_price, category)

    # ── Closing fee (US media categories only; GB has none) ────────────
    closing_fee = (
        US_MEDIA_CLOSING_FEE
        if (marketplace == Marketplace.US and category in US_MEDIA_CATEGORIES)
        else 0.0
    )

    # ── Fulfilment / shipping fee ───────────────────────────────────────
    if fulfillment_type == "fba":
        fulfil_fee = _get_fba_fee(marketplace, weight_g)
    else:
        fulfil_fee = _get_self_ship_fee(marketplace, weight_g)

    platform_fees = referral_fee + closing_fee + fulfil_fee

    result["referral_fee"]        = round(referral_fee, 2)
    result["closing_fee"]         = round(closing_fee, 2)
    result["fulfilment_fee"]      = round(fulfil_fee, 2)
    result["fulfillment_type"]    = fulfillment_type
    result["platform_fees_total"] = round(platform_fees, 2)

    # ── Ads spend ────────────────────────────────────────────────────────
    ads_cost = selling_price * (ads_spend_pct / 100)
    result["ads_spend_pct"] = round(ads_spend_pct, 1)
    result["ads_cost"]      = round(ads_cost, 2)

    result["other_costs"] = round(other_costs, 2)

    # ── Net calculation ─────────────────────────────────────────────────
    total_costs = product_cost + vat_component + platform_fees + ads_cost + other_costs
    net_profit  = selling_price - total_costs
    margin_pct  = (net_profit / selling_price) * 100 if selling_price > 0 else 0
    roi_pct     = (net_profit / product_cost) * 100 if product_cost > 0 else 0

    result["product_cost"]    = round(product_cost, 2)
    result["total_costs"]     = round(total_costs, 2)
    result["net_profit"]      = round(net_profit, 2)
    result["margin_pct"]      = round(margin_pct, 2)
    result["roi_pct"]         = round(roi_pct, 2)
    result["breakeven_price"] = round(total_costs, 2)
    result["is_profitable"]   = net_profit > 0
    result["grade"]           = _profit_grade(margin_pct)

    result["monthly_projections"] = {
        "10_units":  round(net_profit * 10, 2),
        "50_units":  round(net_profit * 50, 2),
        "100_units": round(net_profit * 100, 2),
        "500_units": round(net_profit * 500, 2),
    }

    logger.info(
        f"[global] Margin calc: marketplace={marketplace.value} price={selling_price} "
        f"cost={product_cost} margin={margin_pct:.1f}%"
    )
    return result


def _get_referral_fee(marketplace: Marketplace, price: float, category: str) -> float:
    fees = get_referral_fees(marketplace)
    rate = fees.get(category, fees["default"])

    if category == "furniture":
        if marketplace == Marketplace.US:
            threshold, above_rate = FURNITURE_TIER_THRESHOLD_USD, FURNITURE_TIER_ABOVE_RATE_US
        else:
            threshold, above_rate = FURNITURE_TIER_THRESHOLD_GBP, FURNITURE_TIER_ABOVE_RATE_GB
        under = min(price, threshold) * rate
        over  = max(price - threshold, 0) * above_rate
        return under + over

    return price * rate


def _get_fba_fee(marketplace: Marketplace, weight_g: float) -> float:
    slabs = get_fba_fees(marketplace)
    for i, slab in enumerate(slabs):
        if weight_g <= slab["max_weight_g"]:
            base = slab["fee"]
            if "per_kg_above" in slab:
                prev_ceiling = slabs[i - 1]["max_weight_g"] if i > 0 else 0
                extra_kg = max(0.0, (weight_g - prev_ceiling) / 1000)
                return base + extra_kg * slab["per_kg_above"]
            return base
    return slabs[-1]["fee"] * 1.5


def _get_self_ship_fee(marketplace: Marketplace, weight_g: float) -> float:
    slabs = get_self_ship_rates(marketplace)
    for slab in slabs:
        if weight_g <= slab["max_weight_g"]:
            return slab["fee"]
    return slabs[-1]["fee"]


def _profit_grade(margin_pct: float) -> str:
    if margin_pct >= 30:
        return "excellent"
    if margin_pct >= 20:
        return "good"
    if margin_pct >= 10:
        return "okay"
    if margin_pct >= 0:
        return "thin"
    return "loss"


def _zero_result() -> dict:
    return {
        "selling_price": 0, "vat_rate_pct": 0, "vat_component": 0,
        "price_ex_vat": 0, "referral_fee": 0, "closing_fee": 0,
        "fulfilment_fee": 0, "fulfillment_type": "fba", "platform_fees_total": 0,
        "ads_spend_pct": 0, "ads_cost": 0, "other_costs": 0, "product_cost": 0,
        "total_costs": 0, "net_profit": 0, "margin_pct": 0, "roi_pct": 0,
        "breakeven_price": 0, "is_profitable": False,
        "grade": "loss", "monthly_projections": {},
    }