"""
services/margin/calculator.py
-------------------------------
Full India margin calculator for Amazon.in and Flipkart.

Inputs:  selling price, product cost, weight, category, platform,
         fulfillment type, ads spend %, shipping zone, other costs
Outputs: complete fee breakdown + net profit + margin %

This is pure math — no scraping, no DB, no external API.
Fastest feature in the app — runs in < 1ms.

Functions:
  calculate_margin(input)  → MarginResult with full breakdown
  get_amazon_referral_fee(price, category)   → float
  get_amazon_fba_fee(weight_g, zone)         → float
  get_amazon_closing_fee(price)              → float
  get_flipkart_commission(price, category)   → float
  get_flipkart_shipping_fee(weight_g)        → float
  get_gst_component(selling_price, category) → float
"""

from config.constants import (
    Platform,
    AMAZON_REFERRAL_FEES, AMAZON_CLOSING_FEE, AMAZON_FBA_FEES,
    AMAZON_EASY_SHIP_FEES, FLIPKART_COMMISSION_FEES,
    FLIPKART_SHIPPING_FEES, FLIPKART_FIXED_FEE, FLIPKART_RETURN_FEE,
    GST_RATES, SELF_SHIP_RATES,
)
from logs.logger import get_logger

logger = get_logger(__name__)


# ── Input / Output dataclasses ─────────────────────────────────────────────
# (Using plain dicts for now — Pydantic model is in models/margin.py)

def calculate_margin(
    platform:         str,      # "amazon" | "flipkart"
    category:         str,      # category slug from constants
    selling_price:    float,    # INR — what buyer pays
    product_cost:     float,    # INR — your COGS
    weight_g:         float,    # grams
    fulfillment_type: str,      # "fba" | "easy_ship" | "self_ship" | "flipkart"
    ads_spend_pct:    float,    # % of selling price spent on ads (default 10)
    other_costs:      float,    # any extra cost in INR
    shipping_zone:    str = "national",  # "local" | "regional" | "national"
) -> dict:
    """
    Main calculation entry point.
    Returns a dict with every fee broken down + final profit + margin %.
    """
    if selling_price <= 0:
        return _zero_result()

    result = {}

    # ── GST component ──────────────────────────────────────────────────────
    # Amazon/Flipkart selling price is GST-inclusive.
    # Seller collects GST on behalf of govt — it's not their revenue.
    gst_rate      = _get_gst_rate(category)
    gst_component = selling_price - (selling_price / (1 + gst_rate))
    price_ex_gst  = selling_price / (1 + gst_rate)

    result["selling_price"]   = round(selling_price, 2)
    result["gst_rate_pct"]    = round(gst_rate * 100, 1)
    result["gst_component"]   = round(gst_component, 2)
    result["price_ex_gst"]    = round(price_ex_gst, 2)

    # ── Platform fees ──────────────────────────────────────────────────────
    if platform == "amazon":
        referral_fee  = get_amazon_referral_fee(selling_price, category)
        closing_fee   = get_amazon_closing_fee(selling_price)
        shipping_fee  = _get_amazon_shipping_fee(weight_g, fulfillment_type, shipping_zone)
        platform_fees = referral_fee + closing_fee + shipping_fee

        result["referral_fee"]  = round(referral_fee, 2)
        result["closing_fee"]   = round(closing_fee, 2)
        result["shipping_fee"]  = round(shipping_fee, 2)
        result["fulfillment_type"] = fulfillment_type

    else:  # flipkart
        commission    = get_flipkart_commission(selling_price, category)
        shipping_fee  = get_flipkart_shipping_fee(weight_g)
        fixed_fee     = FLIPKART_FIXED_FEE
        platform_fees = commission + shipping_fee + fixed_fee

        result["commission_fee"] = round(commission, 2)
        result["shipping_fee"]   = round(shipping_fee, 2)
        result["fixed_fee"]      = fixed_fee
        result["fulfillment_type"] = "flipkart_assured"

    result["platform_fees_total"] = round(platform_fees, 2)

    # ── Ads spend ──────────────────────────────────────────────────────────
    ads_cost = selling_price * (ads_spend_pct / 100)
    result["ads_spend_pct"]  = round(ads_spend_pct, 1)
    result["ads_cost"]       = round(ads_cost, 2)

    # ── Other costs ────────────────────────────────────────────────────────
    result["other_costs"] = round(other_costs, 2)

    # ── Net calculation ────────────────────────────────────────────────────
    total_costs = (
        product_cost    +
        gst_component   +
        platform_fees   +
        ads_cost        +
        other_costs
    )

    net_profit     = selling_price - total_costs
    margin_pct     = (net_profit / selling_price) * 100 if selling_price > 0 else 0
    roi_pct        = (net_profit / product_cost) * 100 if product_cost > 0 else 0
    breakeven_price = total_costs   # price at which profit = 0

    result["product_cost"]      = round(product_cost, 2)
    result["total_costs"]       = round(total_costs, 2)
    result["net_profit"]        = round(net_profit, 2)
    result["margin_pct"]        = round(margin_pct, 2)
    result["roi_pct"]           = round(roi_pct, 2)
    result["breakeven_price"]   = round(breakeven_price, 2)
    result["is_profitable"]     = net_profit > 0

    # ── Profit grade ───────────────────────────────────────────────────────
    result["grade"] = _profit_grade(margin_pct)

    # ── Monthly projections (at different sales volumes) ───────────────────
    result["monthly_projections"] = {
        "10_units":  round(net_profit * 10, 2),
        "50_units":  round(net_profit * 50, 2),
        "100_units": round(net_profit * 100, 2),
        "500_units": round(net_profit * 500, 2),
    }

    logger.info(
        f"Margin calc: platform={platform} price=₹{selling_price} "
        f"cost=₹{product_cost} margin={margin_pct:.1f}%"
    )
    return result


# ── Amazon fee helpers ─────────────────────────────────────────────────────

def get_amazon_referral_fee(price: float, category: str) -> float:
    """Returns Amazon.in referral fee in INR."""
    rate = AMAZON_REFERRAL_FEES.get(category, AMAZON_REFERRAL_FEES["default"])
    return price * rate


def get_amazon_closing_fee(price: float) -> float:
    """Returns Amazon.in closing fee based on price bracket."""
    for bracket in AMAZON_CLOSING_FEE:
        if bracket["min"] <= price < bracket["max"]:
            return float(bracket["fee"])
    return float(AMAZON_CLOSING_FEE[-1]["fee"])


def _get_amazon_shipping_fee(weight_g: float, fulfillment_type: str, zone: str) -> float:
    """Returns Amazon.in shipping/fulfilment fee."""
    if fulfillment_type == "fba":
        return get_amazon_fba_fee(weight_g, zone)
    elif fulfillment_type == "easy_ship":
        return _get_easy_ship_fee(weight_g, zone)
    else:
        return _get_self_ship_fee(weight_g, zone)


def get_amazon_fba_fee(weight_g: float, zone: str = "national") -> float:
    """Returns FBA fulfilment fee by weight slab and zone."""
    zone = zone.lower()
    for slab in AMAZON_FBA_FEES:
        if weight_g <= slab["max_weight_g"]:
            base = slab.get(zone, slab.get("national", 100))
            # Extra charge for items over 5kg
            if weight_g > 5000 and "per_500g_above_5kg" in slab:
                extra_500g = max(0, (weight_g - 5000) / 500)
                extra_fee  = extra_500g * slab["per_500g_above_5kg"].get(zone, 38)
                return float(base) + extra_fee
            return float(base)
    return 200.0  # fallback for very heavy items


def _get_easy_ship_fee(weight_g: float, zone: str) -> float:
    zone = zone.lower()
    for slab in AMAZON_EASY_SHIP_FEES:
        if weight_g <= slab["max_weight_g"]:
            return float(slab.get(zone, slab.get("national", 90)))
    return 185.0


def _get_self_ship_fee(weight_g: float, zone: str) -> float:
    zone = zone.lower()
    for slab in SELF_SHIP_RATES:
        if weight_g <= slab["max_weight_g"]:
            return float(slab.get(zone, slab.get("national", 70)))
    return 250.0


# ── Flipkart fee helpers ───────────────────────────────────────────────────

def get_flipkart_commission(price: float, category: str) -> float:
    """Returns Flipkart commission fee in INR."""
    rate = FLIPKART_COMMISSION_FEES.get(category, FLIPKART_COMMISSION_FEES["default"])
    return price * rate


def get_flipkart_shipping_fee(weight_g: float) -> float:
    """Returns Flipkart shipping fee by weight slab."""
    for slab in FLIPKART_SHIPPING_FEES:
        if weight_g <= slab["max_weight_g"]:
            return float(slab["fee"])
    return 160.0


# ── GST helper ────────────────────────────────────────────────────────────

def _get_gst_rate(category: str) -> float:
    return GST_RATES.get(category, GST_RATES["default"])


# ── Profit grade ──────────────────────────────────────────────────────────

def _profit_grade(margin_pct: float) -> str:
    """
    Grades the margin so sellers can quickly assess viability.
    Indian e-commerce benchmark:
      > 30% = excellent
      20-30% = good
      10-20% = okay
      0-10%  = thin
      < 0    = loss
    """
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
        "selling_price": 0, "gst_rate_pct": 0, "gst_component": 0,
        "price_ex_gst": 0, "referral_fee": 0, "closing_fee": 0,
        "shipping_fee": 0, "platform_fees_total": 0, "ads_cost": 0,
        "other_costs": 0, "product_cost": 0, "total_costs": 0,
        "net_profit": 0, "margin_pct": 0, "roi_pct": 0,
        "breakeven_price": 0, "is_profitable": False,
        "grade": "loss", "monthly_projections": {},
    }