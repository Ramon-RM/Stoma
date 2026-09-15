"""
services/product/global_scorer.py
------------------------------------------------------------------------------
NEW FILE. services/product/scorer.py is not touched — not one line
changes, India's scoring is completely unaffected.

REUSED, NOT DUPLICATED: _demand_score, _competition_score,
_price_gap_score, and _competition_level are imported directly from your
existing scorer.py. They operate on review counts, BSR ranks, seller
counts, and price RATIOS (like discount %) — none of that depends on
which currency the price is in, so there's no reason to copy them.

NEW: only _margin_score needed a real rewrite, since it's the one piece
that actually needs real referral-fee/tax numbers in the right currency.

CALIBRATION CAVEAT: _demand_score's thresholds (500 reviews, BSR 100,000)
were implicitly tuned for India's marketplace size. The US catalog in
particular has far higher typical review volumes at a given BSR rank —
reusing these thresholds as-is is the best available option right now,
but the resulting scores for US/UK products should be read as
directionally useful, not to the same precision as India's already-
calibrated version, until recalibrated against real US/UK data. Same
caveat as the sales estimator, for the same underlying reason.
"""

from config.global_constants import Marketplace
from config.global_fee_constants import (
    GLOBAL_REFERRAL_FEE_DEFAULT, GLOBAL_TAX_RATE_DEFAULT, get_global_fba_estimate,
)
from config.constants import (
    SCORE_WEIGHT_DEMAND, SCORE_WEIGHT_COMPETITION,
    SCORE_WEIGHT_MARGIN, SCORE_WEIGHT_PRICE_GAP,
)
from services.product.scorer import (
    _demand_score, _competition_score, _price_gap_score, _competition_level,
)  # reused, not duplicated — see module docstring


def _margin_score_global(product: dict, marketplace: Marketplace) -> float:
    """
    Same shape and same normalisation (0-1, 50%+ margin = 1.0) as your
    India _margin_score(), just built from GLOBAL_REFERRAL_FEE_DEFAULT /
    GLOBAL_TAX_RATE_DEFAULT / get_global_fba_estimate() instead of the
    India category tables.
    """
    price = product.get("price") or 0
    if price <= 0:
        return 0.3  # neutral for unpriced items — same convention as India's version

    referral_pct = GLOBAL_REFERRAL_FEE_DEFAULT[marketplace]
    tax_rate     = GLOBAL_TAX_RATE_DEFAULT[marketplace]

    referral_fee   = price * referral_pct
    fulfilment_fee = get_global_fba_estimate(price, marketplace)
    tax_component  = price - (price / (1 + tax_rate)) if tax_rate > 0 else 0.0

    net_revenue = price - referral_fee - fulfilment_fee - tax_component

    # Same 40%-of-price COGS assumption as India's version — a ratio, not
    # a currency-denominated number, so it carries over unchanged.
    cogs_estimate = price * 0.40
    estimated_margin = (net_revenue - cogs_estimate) / price if price > 0 else 0

    return min(max(estimated_margin / 0.5, 0.0), 1.0)


def compute_opportunity_score_global(product: dict, marketplace: Marketplace) -> tuple[float, str]:
    """Marketplace-aware counterpart to compute_opportunity_score(). Same weights, same output shape."""
    demand      = _demand_score(product)
    competition = _competition_score(product)
    margin      = _margin_score_global(product, marketplace)
    price_gap   = _price_gap_score(product)

    raw = (
        demand      * SCORE_WEIGHT_DEMAND +
        competition * SCORE_WEIGHT_COMPETITION +
        margin      * SCORE_WEIGHT_MARGIN +
        price_gap   * SCORE_WEIGHT_PRICE_GAP
    )

    score = round(raw * 100, 1)
    level = _competition_level(product)

    return score, level


def score_and_rank_global(products: list[dict], marketplace: Marketplace) -> list[dict]:
    """Marketplace-aware counterpart to score_and_rank(). Mutates in place, same as the original."""
    for product in products:
        score, level = compute_opportunity_score_global(product, marketplace)
        product["opportunity_score"] = score
        product["competition_level"] = level

    products.sort(key=lambda p: p.get("opportunity_score", 0), reverse=True)
    return products