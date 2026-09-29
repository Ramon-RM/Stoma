"""
services/margin/global_calculator.py   (REWRITTEN — September 2026)
------------------------------------------------------------------------------
Margin Calculator for Amazon.com (US) and Amazon.co.uk (GB).

New vs the old version:
  US: 2026 price-banded FBA card, size tier (small / large standard), 3.5% fuel
      surcharge, peak-season surcharge (auto, 15 Oct - 14 Jan), apparel surcharge,
      price-tiered referral fees, $0.30 minimum referral.
  GB: 2026 referral cuts, Low-Price FBA (<= £20), 1.5% fuel surcharge, 2% DST as
      its own line, £0.25 minimum referral, VAT backed out of the price.
  Optional overrides: tax %, referral %, fulfilment fee.
  Same graph data / fee lines / cost split as the India calculator.
"""

import math
from typing import Optional
from config.global_constants import Marketplace
from config.global_margin_constants import (
    GLOBAL_FEE_DATA_AS_OF, get_referral_fees, get_referral_threshold_tiers,
    get_referral_marginal_tiers, get_vat_rates, get_self_ship_rates, is_peak_season,
    US_MIN_REFERRAL_FEE, US_MEDIA_CLOSING_FEE, US_MEDIA_CATEGORIES,
    US_FBA_SMALL_STANDARD, US_FBA_LARGE_STANDARD, US_FBA_LARGE_STANDARD_3LB_PLUS,
    US_FBA_LARGE_STANDARD_STEP_PER_4OZ, US_FBA_LARGE_BULKY_BASE, US_FBA_LARGE_BULKY_PER_LB,
    US_FBA_XL_BASE, US_FBA_XL_PER_LB, US_FBA_FUEL_SURCHARGE, US_FBA_APPAREL_SURCHARGE,
    US_PEAK_SURCHARGE,
    GB_MIN_REFERRAL_FEE, GB_DST_RATE, GB_FBA_FEES, GB_FBA_FUEL_SURCHARGE,
    GB_LOW_PRICE_LIMIT_GBP, GB_LOW_PRICE_MAX_WEIGHT_G, GB_LOW_PRICE_DISCOUNT, GB_LOW_PRICE_FLOOR,
)
from services.margin.margin_extras import add_extras
from logs.logger import get_logger

logger = get_logger(__name__)


def calculate_global_margin(
    marketplace:      Marketplace,
    category:         str,
    selling_price:    float,
    product_cost:     float,
    weight_g:         float,
    fulfillment_type: str,                       # "fba" | "self_ship"
    ads_spend_pct:    float,
    other_costs:      float,
    tax_rate_override_pct:   Optional[float] = None,   # UK VAT override
    referral_pct_override:   Optional[float] = None,
    fulfilment_fee_override: Optional[float] = None,
    size_tier:               str = "large",             # US only: "small" | "large"
    monthly_units:           int = 100,
    _quiet:                  bool = False,
) -> dict:
    if selling_price <= 0:
        return _zero_result(marketplace)

    is_us = marketplace == Marketplace.US
    fba = fulfillment_type == "fba"

    # ── VAT (UK only; US sales tax is added on top by Amazon, not in the price) ──
    if is_us:
        vat_rate = 0.0
    elif tax_rate_override_pct is not None:
        vat_rate = tax_rate_override_pct / 100.0
    else:
        vat_rates = get_vat_rates(marketplace)
        vat_rate = vat_rates.get(category, vat_rates["default"])
    vat_component = selling_price - selling_price / (1 + vat_rate) if vat_rate else 0.0
    price_ex_vat = selling_price - vat_component

    # ── Referral ───────────────────────────────────────────────────────────
    referral_fee = _referral_fee(marketplace, selling_price, category, referral_pct_override)
    ref_rate_pct = round(referral_fee / selling_price * 100, 2)

    # ── Media closing fee (US media categories only) ───────────────────────
    closing_fee = US_MEDIA_CLOSING_FEE if (is_us and category in US_MEDIA_CATEGORIES) else 0.0

    # ── Fulfilment ─────────────────────────────────────────────────────────
    fulfil_base = fuel = peak = 0.0
    lpr = False
    if fba:
        d = _us_fba_fee(selling_price, weight_g, category, size_tier) if is_us \
            else _gb_fba_fee(selling_price, weight_g)
        fulfil_base, fuel, peak, lpr = d["base"] + d["apparel"], d["fuel"], d["peak"], d.get("lpr", False)
    else:
        fulfil_base = _self_ship_fee(marketplace, weight_g)

    overridden = fulfilment_fee_override is not None
    if overridden:
        fulfil_base, fuel, peak = float(fulfilment_fee_override), 0.0, 0.0
    fulfil_total = fulfil_base + fuel + peak

    # ── UK Digital Services Tax: 2% of referral + FBA fees ─────────────────
    dst_fee = 0.0
    if not is_us:
        dst_fee = GB_DST_RATE * (referral_fee + (fulfil_total if fba else 0.0))

    platform_fees = referral_fee + closing_fee + fulfil_total + dst_fee

    ads_cost = selling_price * (ads_spend_pct / 100)

    total_costs = product_cost + vat_component + platform_fees + ads_cost + other_costs
    net_profit  = selling_price - total_costs
    margin_pct  = (net_profit / selling_price) * 100
    roi_pct     = (net_profit / product_cost) * 100 if product_cost > 0 else 0.0
    net_revenue = selling_price - vat_component - platform_fees - ads_cost - other_costs

    # ── Fee lines ──────────────────────────────────────────────────────────
    lines = [_line("Selling price" + ("" if is_us else " (incl. VAT)"), selling_price, "revenue")]
    if not is_us:
        lines.append(_line(f"VAT @ {_pct(vat_rate * 100)}%", -vat_component, "tax"))
        lines.append(_line("Price excl. VAT", price_ex_vat, "subtotal"))
    ref_label = f"Referral fee ({_pct(ref_rate_pct)}%)" if referral_pct_override is None \
        else f"Referral fee ({_pct(referral_pct_override)}%, your rate)"
    lines.append(_line(ref_label, -referral_fee, "cost"))
    if closing_fee:
        lines.append(_line("Media closing fee", -closing_fee, "cost"))
    if fba:
        f_label = "FBA fulfilment (your figure)" if overridden else (
            "FBA fulfilment (Low-Price FBA)" if lpr else "FBA fulfilment")
        lines.append(_line(f_label, -fulfil_base, "cost"))
        if fuel:
            lines.append(_line(f"Fuel & logistics surcharge ({_pct((US_FBA_FUEL_SURCHARGE if is_us else GB_FBA_FUEL_SURCHARGE) * 100)}%)", -fuel, "cost"))
        if peak:
            lines.append(_line("Peak-season surcharge", -peak, "cost"))
    else:
        lines.append(_line("Shipping (self-ship estimate)", -fulfil_total, "cost"))
    if dst_fee:
        lines.append(_line("Digital Services Tax (2%)", -dst_fee, "cost"))
    if ads_cost:
        lines.append(_line(f"Ads spend ({_pct(ads_spend_pct)}%)", -ads_cost, "cost"))
    if other_costs:
        lines.append(_line("Other costs", -other_costs, "cost"))
    lines.append(_line("Net revenue (after all fees)", net_revenue, "subtotal"))
    lines.append(_line("Product cost (COGS)", -product_cost, "cost"))
    lines.append(_line("Profit", net_profit, "profit"))

    result = {
        "market": marketplace.value,
        "selling_price":  round(selling_price, 2),
        "vat_rate_pct":   round(vat_rate * 100, 2),
        "vat_component":  round(vat_component, 2),
        "price_ex_vat":   round(price_ex_vat, 2),
        "tax_label":      None if is_us else "VAT",
        "tax_rate_pct":   round(vat_rate * 100, 2),
        "tax_amount":     round(vat_component, 2),
        "referral_fee":   round(referral_fee, 2),
        "referral_rate_pct": ref_rate_pct,
        "referral_source": "custom" if referral_pct_override is not None else "category",
        "closing_fee":    round(closing_fee, 2),
        "fulfilment_fee": round(fulfil_total, 2),
        "fuel_surcharge": round(fuel, 2),
        "peak_surcharge": round(peak, 2),
        "dst_fee":        round(dst_fee, 2),
        "fulfillment_type": fulfillment_type,
        "platform_fees_total": round(platform_fees, 2),
        "ads_spend_pct":  round(ads_spend_pct, 1),
        "ads_cost":       round(ads_cost, 2),
        "other_costs":    round(other_costs, 2),
        "product_cost":   round(product_cost, 2),
        "total_costs":    round(total_costs, 2),
        "net_profit":     round(net_profit, 2),
        "margin_pct":     round(margin_pct, 2),
        "roi_pct":        round(roi_pct, 2),
        "breakeven_price": round(total_costs, 2),      # replaced by the exact solver in the _full wrapper
        "is_profitable":  net_profit > 0,
        "grade":          _profit_grade(margin_pct),
        "fee_lines":      lines,
        "cost_split": {
            "product_cost":  round(product_cost, 2),
            "platform_fees": round(platform_fees, 2),
            "tax":           round(vat_component, 2),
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
        "data_as_of": GLOBAL_FEE_DATA_AS_OF,
    }

    if not _quiet:
        logger.info(
            f"[global] Margin calc: marketplace={marketplace.value} price={selling_price} "
            f"cost={product_cost} margin={margin_pct:.1f}%"
        )
    return result


def calculate_global_margin_full(**kwargs) -> dict:
    """calculate_global_margin + sensitivity curve, exact break-even and target prices."""
    result = calculate_global_margin(**kwargs)
    if kwargs.get("selling_price", 0) <= 0:
        return result
    return add_extras(calculate_global_margin, {**kwargs, "_quiet": True}, result)


# ── Referral ───────────────────────────────────────────────────────────────

def _tier_rate(tiers: list, price: float) -> float:
    for max_price, rate in tiers:
        if price <= max_price:
            return rate
    return tiers[-1][1]


def _marginal_fee(tiers: list, price: float) -> float:
    fee, prev = 0.0, 0.0
    for max_price, rate in tiers:
        if price <= prev:
            break
        fee += (min(price, max_price) - prev) * rate
        prev = max_price
    return fee


def _referral_fee(marketplace: Marketplace, price: float, category: str, override_pct: Optional[float]) -> float:
    is_us = marketplace == Marketplace.US
    min_fee = US_MIN_REFERRAL_FEE if is_us else GB_MIN_REFERRAL_FEE

    if override_pct is not None:
        fee = price * override_pct / 100.0
    else:
        marginal = get_referral_marginal_tiers(marketplace)
        threshold = get_referral_threshold_tiers(marketplace)
        flat = get_referral_fees(marketplace)
        if category in marginal:
            fee = _marginal_fee(marginal[category], price)
        elif category in threshold:
            fee = price * _tier_rate(threshold[category], price)
        else:
            fee = price * flat.get(category, flat["default"])
    return max(fee, min_fee)


# ── Fulfilment ─────────────────────────────────────────────────────────────

def _us_fba_fee(price: float, weight_g: float, category: str, size_tier: str) -> dict:
    oz = weight_g / 28.3495
    band = 0 if price < 10 else (1 if price <= 50 else 2)      # <$10 | $10-$50 | >$50

    fee = None
    if size_tier == "small" and oz <= 16:
        for row in US_FBA_SMALL_STANDARD:
            if oz <= row[0]:
                fee = row[1 + band]
                break
    if fee is None:
        if oz <= 48:
            for row in US_FBA_LARGE_STANDARD:
                if oz <= row[0]:
                    fee = row[1 + band]
                    break
        elif oz <= 320:                                          # 3 - 20 lb
            fee = US_FBA_LARGE_STANDARD_3LB_PLUS[band] + math.ceil((oz - 48) / 4) * US_FBA_LARGE_STANDARD_STEP_PER_4OZ
        else:                                                    # bulky / extra-large (estimate)
            lb = oz / 16
            fee = (US_FBA_LARGE_BULKY_BASE + US_FBA_LARGE_BULKY_PER_LB * max(lb - 1, 0)) if lb <= 50 \
                else (US_FBA_XL_BASE + US_FBA_XL_PER_LB * max(lb - 1, 0))

    apparel = US_FBA_APPAREL_SURCHARGE if category == "clothing" else 0.0
    fuel = (fee + apparel) * US_FBA_FUEL_SURCHARGE
    peak = US_PEAK_SURCHARGE if (is_peak_season() and oz <= 320) else 0.0
    return {"base": round(fee, 2), "apparel": apparel, "fuel": round(fuel, 2), "peak": peak}


def _gb_fba_fee(price: float, weight_g: float) -> dict:
    base = GB_FBA_FEES[-1]["fee"] * 1.5
    for i, slab in enumerate(GB_FBA_FEES):
        if weight_g <= slab["max_weight_g"]:
            base = slab["fee"]
            if "per_kg_above" in slab:
                prev_ceiling = GB_FBA_FEES[i - 1]["max_weight_g"] if i > 0 else 0
                base += max(0.0, (weight_g - prev_ceiling) / 1000) * slab["per_kg_above"]
            break

    lpr = price <= GB_LOW_PRICE_LIMIT_GBP and weight_g <= GB_LOW_PRICE_MAX_WEIGHT_G
    if lpr:
        base = max(base - GB_LOW_PRICE_DISCOUNT, GB_LOW_PRICE_FLOOR)

    return {"base": round(base, 2), "apparel": 0.0, "fuel": round(base * GB_FBA_FUEL_SURCHARGE, 2), "peak": 0.0, "lpr": lpr}


def _self_ship_fee(marketplace: Marketplace, weight_g: float) -> float:
    slabs = get_self_ship_rates(marketplace)
    for slab in slabs:
        if weight_g <= slab["max_weight_g"]:
            return slab["fee"]
    return slabs[-1]["fee"]


# ── Utilities ──────────────────────────────────────────────────────────────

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


def _zero_result(marketplace: Marketplace) -> dict:
    return {
        "market": marketplace.value, "selling_price": 0, "vat_rate_pct": 0, "vat_component": 0,
        "price_ex_vat": 0, "tax_label": None, "tax_rate_pct": 0, "tax_amount": 0,
        "referral_fee": 0, "referral_rate_pct": 0, "closing_fee": 0, "fulfilment_fee": 0,
        "fuel_surcharge": 0, "peak_surcharge": 0, "dst_fee": 0, "fulfillment_type": "fba",
        "platform_fees_total": 0, "ads_spend_pct": 0, "ads_cost": 0, "other_costs": 0,
        "product_cost": 0, "total_costs": 0, "net_profit": 0, "margin_pct": 0, "roi_pct": 0,
        "breakeven_price": 0, "is_profitable": False, "grade": "loss", "fee_lines": [],
        "cost_split": {}, "sensitivity": [], "target_prices": {}, "breakeven_acos_pct": 0,
        "monthly_units": 0, "monthly_profit": 0, "monthly_revenue": 0,
        "monthly_projections": {}, "data_as_of": GLOBAL_FEE_DATA_AS_OF,
    }