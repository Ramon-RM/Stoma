"""
services/margin/calculator.py   (REWRITTEN — September 2026 fee data)
------------------------------------------------------------------------------
India margin calculator for Amazon.in and Flipkart. Pure math, no scraping.

What changed vs the old version:
  - Referral fee is price-tiered (0% up to Rs 1,000 in most categories).
  - Closing fee depends on the fulfilment channel (FBA / Easy Ship / Self Ship).
  - Weight handling + FBA pick & pack use the 2026 rate cards.
  - GST follows GST 2.0 (clothing/footwear 5% up to Rs 2,500, else 18%).
  - Optional 18% GST on Amazon's fees when the seller can't claim input credit.
  - Optional overrides: GST %, referral %, fulfilment fee.
  - Response now also carries fee_lines, cost_split, sensitivity, target prices.

Public API kept: calculate_margin(...)  (new params all have defaults).
New: calculate_margin_full(...)  -> calculate_margin + graph data (used by the route).
"""

import math
from typing import Optional

from config.constants import (
    FLIPKART_COMMISSION_FEES, FLIPKART_SHIPPING_FEES, FLIPKART_FIXED_FEE, SELF_SHIP_RATES,
)
from config.india_margin_constants import (
    FEE_DATA_AS_OF, GST_ON_FEES, GST_APPAREL_LIMIT, GST_RATES_IN,
    AMAZON_REFERRAL_TIERS, AMAZON_CLOSING_FEE_BY_CHANNEL,
    AMAZON_FBA_WEIGHT_HANDLING, AMAZON_EASY_SHIP_WEIGHT_HANDLING, AMAZON_FBA_PICK_PACK,
    FLIPKART_ZERO_COMMISSION_BELOW, FLIPKART_ZERO_COMMISSION_CATEGORIES, FLIPKART_COLLECTION_FEE_PCT,
)
from services.margin.margin_extras import add_extras
from logs.logger import get_logger

logger = get_logger(__name__)


# ── Public entry points ────────────────────────────────────────────────────

def calculate_margin(
    platform:         str,
    category:         str,
    selling_price:    float,
    product_cost:     float,
    weight_g:         float,
    fulfillment_type: str,
    ads_spend_pct:    float,
    other_costs:      float,
    shipping_zone:    str = "national",
    gst_rate_override_pct:   Optional[float] = None,
    referral_pct_override:   Optional[float] = None,
    fulfilment_fee_override: Optional[float] = None,
    fee_gst_claimable:       bool = True,
    monthly_units:           int = 100,
    _quiet:                  bool = False,
) -> dict:
    if selling_price <= 0:
        return _zero_result()

    is_amazon = platform == "amazon"
    channel = fulfillment_type if fulfillment_type in ("fba", "easy_ship", "self_ship") else "fba"
    zone = _norm_zone(shipping_zone)

    # ── Product GST (a pass-through, not the seller's revenue) ─────────────
    gst_rate      = _get_gst_rate(category, selling_price, gst_rate_override_pct)
    gst_component = selling_price - selling_price / (1 + gst_rate)
    price_ex_gst  = selling_price / (1 + gst_rate)

    # ── Platform fees ──────────────────────────────────────────────────────
    courier_cost = 0.0     # seller's own courier: NOT an Amazon fee, so no GST-on-fees
    pick_pack    = 0.0
    extra_fee    = 0.0     # Flipkart collection fee

    if is_amazon:
        ref_rate     = (referral_pct_override / 100.0) if referral_pct_override is not None \
                       else get_amazon_referral_rate(selling_price, category)
        referral_fee = selling_price * ref_rate
        closing_fee  = get_amazon_closing_fee(selling_price, channel)
        weight_fee   = _get_amazon_shipping_fee(weight_g, channel, zone)
        if channel == "fba":
            pick_pack = get_amazon_pick_pack_fee(weight_g)
        if fulfilment_fee_override is not None:
            weight_fee, pick_pack = float(fulfilment_fee_override), 0.0

        if channel == "self_ship":
            courier_cost = weight_fee
            fee_base = referral_fee + closing_fee
        else:
            fee_base = referral_fee + closing_fee + weight_fee + pick_pack
    else:  # flipkart
        ref_rate     = (referral_pct_override / 100.0) if referral_pct_override is not None \
                       else get_flipkart_commission_rate(selling_price, category)
        referral_fee = selling_price * ref_rate                      # commission
        closing_fee  = float(FLIPKART_FIXED_FEE)                     # fixed fee
        extra_fee    = selling_price * FLIPKART_COLLECTION_FEE_PCT   # collection fee
        weight_fee   = get_flipkart_shipping_fee(weight_g)
        if fulfilment_fee_override is not None:
            weight_fee = float(fulfilment_fee_override)
        fee_base = referral_fee + closing_fee + extra_fee + weight_fee

    fee_gst = 0.0 if fee_gst_claimable else fee_base * GST_ON_FEES
    platform_fees = fee_base + courier_cost + fee_gst

    ads_cost = selling_price * (ads_spend_pct / 100)

    total_costs = product_cost + gst_component + platform_fees + ads_cost + other_costs
    net_profit  = selling_price - total_costs
    margin_pct  = (net_profit / selling_price) * 100
    roi_pct     = (net_profit / product_cost) * 100 if product_cost > 0 else 0.0

    net_revenue = selling_price - gst_component - platform_fees - ads_cost - other_costs

    # ── Fee lines, in display order (frontend renders these as-is) ─────────
    lines = [
        _line("Selling price (incl. GST)", selling_price, "revenue"),
        _line(f"GST @ {_pct(gst_rate * 100)}%", -gst_component, "tax"),
        _line("Price excl. GST", price_ex_gst, "subtotal"),
    ]
    if is_amazon:
        ref_label = f"Referral fee ({_pct(ref_rate * 100)}%)"
        if ref_rate == 0:
            ref_label = "Referral fee (0% — under ₹1,000 offer)"
        lines.append(_line(ref_label, -referral_fee, "cost"))
        lines.append(_line("Closing fee", -closing_fee, "cost"))
        if channel == "self_ship":
            lines.append(_line("Your courier cost (estimate)", -courier_cost, "cost"))
        else:
            ship_label = "Fulfilment fee (your figure)" if fulfilment_fee_override is not None \
                else f"Weight handling ({'FBA' if channel == 'fba' else 'Easy Ship'}, {int(weight_g)} g)"
            lines.append(_line(ship_label, -weight_fee, "cost"))
            if pick_pack:
                lines.append(_line("FBA pick & pack", -pick_pack, "cost"))
        if fee_gst:
            lines.append(_line("18% GST on Amazon fees", -fee_gst, "cost"))
    else:
        lines.append(_line(f"Commission ({_pct(ref_rate * 100)}%)", -referral_fee, "cost"))
        lines.append(_line("Fixed fee", -closing_fee, "cost"))
        lines.append(_line("Collection fee (~2%)", -extra_fee, "cost"))
        lines.append(_line("Shipping fee", -weight_fee, "cost"))
        if fee_gst:
            lines.append(_line("18% GST on Flipkart fees", -fee_gst, "cost"))
    if ads_cost:
        lines.append(_line(f"Ads spend ({_pct(ads_spend_pct)}%)", -ads_cost, "cost"))
    if other_costs:
        lines.append(_line("Other costs", -other_costs, "cost"))
    lines.append(_line("Net revenue (after all fees)", net_revenue, "subtotal"))
    lines.append(_line("Product cost (COGS)", -product_cost, "cost"))
    lines.append(_line("Profit", net_profit, "profit"))

    result = {
        "market": "IN",
        "platform": platform,
        "selling_price":   round(selling_price, 2),
        # GST (old names kept) + unified tax names
        "gst_rate_pct":    round(gst_rate * 100, 1),
        "gst_component":   round(gst_component, 2),
        "price_ex_gst":    round(price_ex_gst, 2),
        "tax_label":       "GST",
        "tax_rate_pct":    round(gst_rate * 100, 1),
        "tax_amount":      round(gst_component, 2),
        # fees
        "referral_fee":    round(referral_fee, 2),
        "referral_rate_pct": round(ref_rate * 100, 2),
        "referral_source": "custom" if referral_pct_override is not None else "category",
        "closing_fee":     round(closing_fee, 2),
        "shipping_fee":    round(weight_fee + courier_cost if channel == "self_ship" and is_amazon else weight_fee, 2),
        "pick_pack_fee":   round(pick_pack, 2),
        "fulfilment_fee":  round(weight_fee + pick_pack, 2),
        "fulfillment_type": channel if is_amazon else "flipkart_assured",
        "fee_gst":         round(fee_gst, 2),
        "platform_fees_total": round(platform_fees, 2),
        "ads_spend_pct":   round(ads_spend_pct, 1),
        "ads_cost":        round(ads_cost, 2),
        "other_costs":     round(other_costs, 2),
        "product_cost":    round(product_cost, 2),
        "total_costs":     round(total_costs, 2),
        "net_profit":      round(net_profit, 2),
        "margin_pct":      round(margin_pct, 2),
        "roi_pct":         round(roi_pct, 2),
        "breakeven_price": round(total_costs, 2),      # replaced by the exact solver in calculate_margin_full
        "is_profitable":   net_profit > 0,
        "grade":           _profit_grade(margin_pct),
        "fee_lines":       lines,
        "cost_split": {
            "product_cost":  round(product_cost, 2),
            "platform_fees": round(platform_fees, 2),
            "tax":           round(gst_component, 2),
            "ads":           round(ads_cost, 2),
            "other":         round(other_costs, 2),
            "profit":        round(max(net_profit, 0), 2),
        },
        "monthly_units":   monthly_units,
        "monthly_profit":  round(net_profit * monthly_units, 2),
        "monthly_revenue": round(selling_price * monthly_units, 2),
        "monthly_projections": {
            "10_units":  round(net_profit * 10, 2),
            "50_units":  round(net_profit * 50, 2),
            "100_units": round(net_profit * 100, 2),
            "500_units": round(net_profit * 500, 2),
        },
        "data_as_of": FEE_DATA_AS_OF,
    }

    if not _quiet:
        logger.info(
            f"Margin calc IN: platform={platform} price=₹{selling_price} "
            f"cost=₹{product_cost} margin={margin_pct:.1f}%"
        )
    if is_amazon is False:
        result["commission_fee"] = result["referral_fee"]
        result["fixed_fee"] = result["closing_fee"]
        result["collection_fee"] = round(extra_fee, 2)
    return result


def calculate_margin_full(**kwargs) -> dict:
    """calculate_margin + sensitivity curve, exact break-even and target prices. One request, 2 credits."""
    result = calculate_margin(**kwargs)
    if kwargs.get("selling_price", 0) <= 0:
        return result
    return add_extras(calculate_margin, {**kwargs, "_quiet": True}, result)


# ── Amazon fee helpers ─────────────────────────────────────────────────────

def _tier_rate(tiers: list, price: float) -> float:
    for max_price, rate in tiers:
        if price <= max_price:
            return rate
    return tiers[-1][1]


def get_amazon_referral_rate(price: float, category: str) -> float:
    tiers = AMAZON_REFERRAL_TIERS.get(category) or AMAZON_REFERRAL_TIERS["default"]
    return _tier_rate(tiers, price)


def get_amazon_referral_fee(price: float, category: str) -> float:
    return price * get_amazon_referral_rate(price, category)


def get_amazon_closing_fee(price: float, channel: str = "fba") -> float:
    bands = AMAZON_CLOSING_FEE_BY_CHANNEL.get(channel) or AMAZON_CLOSING_FEE_BY_CHANNEL["fba"]
    for max_price, fee in bands:
        if price <= max_price:
            return float(fee)
    return float(bands[-1][1])


def _slab_fee(weight_g: float, cfg: dict) -> float:
    if weight_g <= 500:
        return float(cfg["w500"])
    if weight_g <= 1000:
        return float(cfg["w1000"])
    if weight_g <= 2000:
        return float(cfg["w2000"])
    kg_2_to_5 = math.ceil((min(weight_g, 5000) - 2000) / 1000)
    kg_5_plus = math.ceil(max(weight_g - 5000, 0) / 1000)
    return float(cfg["w2000"] + kg_2_to_5 * cfg["per_kg_2_to_5"] + kg_5_plus * cfg["per_kg_5_plus"])


def get_amazon_fba_fee(weight_g: float, zone: str = "national") -> float:
    """FBA weight-handling fee (kept under its old name)."""
    return _slab_fee(weight_g, AMAZON_FBA_WEIGHT_HANDLING[_norm_zone(zone)])


def get_amazon_pick_pack_fee(weight_g: float) -> float:
    cfg = AMAZON_FBA_PICK_PACK
    extra_kg = math.ceil(max(min(weight_g, 5000) - 1000, 0) / 1000)
    over_5kg = math.ceil(max(weight_g - 5000, 0) / 5000)
    return float(cfg["base"] + extra_kg * cfg["per_extra_kg_to_5kg"] + over_5kg * cfg["per_5kg_above_5kg"])


def _get_amazon_shipping_fee(weight_g: float, channel: str, zone: str) -> float:
    if channel == "fba":
        return get_amazon_fba_fee(weight_g, zone)
    if channel == "easy_ship":
        return _slab_fee(weight_g, AMAZON_EASY_SHIP_WEIGHT_HANDLING)   # flat, not zone-based
    return _get_self_ship_fee(weight_g, zone)


def _get_self_ship_fee(weight_g: float, zone: str) -> float:
    """Seller's own courier estimate (Delhivery/Bluedart/Ekart style) — NOT an Amazon fee."""
    for slab in SELF_SHIP_RATES:
        if weight_g <= slab["max_weight_g"]:
            return float(slab.get(zone, slab.get("national", 70)))
    return 250.0


# ── Flipkart fee helpers ───────────────────────────────────────────────────

def get_flipkart_commission_rate(price: float, category: str) -> float:
    if category in FLIPKART_ZERO_COMMISSION_CATEGORIES or price <= FLIPKART_ZERO_COMMISSION_BELOW:
        return 0.0
    return FLIPKART_COMMISSION_FEES.get(category, FLIPKART_COMMISSION_FEES["default"])


def get_flipkart_commission(price: float, category: str) -> float:
    return price * get_flipkart_commission_rate(price, category)


def get_flipkart_shipping_fee(weight_g: float) -> float:
    for slab in FLIPKART_SHIPPING_FEES:
        if weight_g <= slab["max_weight_g"]:
            return float(slab["fee"])
    return 160.0


# ── GST helper ─────────────────────────────────────────────────────────────

def _get_gst_rate(category: str, price: float, override_pct: Optional[float] = None) -> float:
    if override_pct is not None:
        return override_pct / 100.0
    if category in ("clothing", "footwear"):
        return 0.05 if price <= GST_APPAREL_LIMIT else 0.18     # GST 2.0
    return GST_RATES_IN.get(category, GST_RATES_IN["default"])


# ── Small utilities ────────────────────────────────────────────────────────

def _norm_zone(zone: str) -> str:
    z = (zone or "national").lower()
    if z == "local":
        z = "regional"           # 2026 FBA card publishes regional + national
    return z if z in ("regional", "national") else "national"


def _line(label: str, amount: float, kind: str) -> dict:
    return {"label": label, "amount": round(amount, 2), "type": kind}


def _pct(x: float) -> str:
    s = f"{x:.2f}".rstrip("0").rstrip(".")
    return s or "0"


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
        "market": "IN", "selling_price": 0, "gst_rate_pct": 0, "gst_component": 0,
        "price_ex_gst": 0, "tax_label": "GST", "tax_rate_pct": 0, "tax_amount": 0,
        "referral_fee": 0, "referral_rate_pct": 0, "closing_fee": 0, "shipping_fee": 0,
        "pick_pack_fee": 0, "fulfilment_fee": 0, "fee_gst": 0, "platform_fees_total": 0,
        "ads_spend_pct": 0, "ads_cost": 0, "other_costs": 0, "product_cost": 0,
        "total_costs": 0, "net_profit": 0, "margin_pct": 0, "roi_pct": 0,
        "breakeven_price": 0, "is_profitable": False, "grade": "loss",
        "fee_lines": [], "cost_split": {}, "sensitivity": [], "target_prices": {},
        "breakeven_acos_pct": 0, "monthly_units": 0, "monthly_profit": 0,
        "monthly_revenue": 0, "monthly_projections": {}, "data_as_of": FEE_DATA_AS_OF,
    }