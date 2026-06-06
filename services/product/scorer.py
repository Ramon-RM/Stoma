"""
services/product/scorer.py
---------------------------
Computes the Stoma opportunity score (0-100) for a product.

Score = weighted sum of 4 signals:
  1. Demand score      (35%) — how much people want this product
  2. Competition score (35%) — how hard it is to compete
  3. Margin score      (20%) — estimated profitability
  4. Price gap score   (10%) — room to enter at competitive price

All signals are normalised to 0-1 before weighting.
Final score × 100 gives a 0-100 integer.

Also assigns competition_level: "low" | "medium" | "high"
"""

from config.constants import (
    SCORE_WEIGHT_DEMAND, SCORE_WEIGHT_COMPETITION,
    SCORE_WEIGHT_MARGIN, SCORE_WEIGHT_PRICE_GAP,
    COMPETITION_LOW_MAX_SELLERS, COMPETITION_MED_MAX_SELLERS,
    COMPETITION_LOW_MAX_REVIEWS, COMPETITION_MED_MAX_REVIEWS,
    AMAZON_REFERRAL_FEES, GST_RATES,
)


def compute_opportunity_score(product: dict) -> tuple[float, str]:
    """
    Main entry point. Takes a parsed product dict and returns:
        (opportunity_score: float 0-100, competition_level: str)

    product dict keys used:
        review_count, rating, bsr, seller_count, price,
        original_price, category
    """
    demand      = _demand_score(product)
    competition = _competition_score(product)
    margin      = _margin_score(product)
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


def _demand_score(product: dict) -> float:
    """
    Demand signal: products with many reviews and good BSR movement have high demand.
    Normalised 0-1.

    Logic:
      - High review count = proven demand
      - Good BSR (lower number = higher rank) = selling well
      - High rating = real demand, not returned goods
    """
    review_count = product.get("review_count") or 0
    bsr          = product.get("bsr")
    rating       = product.get("rating") or 0.0

    # Review score: 0 reviews = 0, 500+ reviews = 1.0
    review_score = min(review_count / 500, 1.0)

    # BSR score: BSR 1 = 1.0, BSR 100000+ = 0.0
    bsr_score = 0.5  # neutral if BSR not available
    if bsr:
        bsr_score = max(0.0, 1.0 - (bsr / 100_000))

    # Rating score: 4.5+ = 1.0, below 3.0 = 0.0
    rating_score = min(max((rating - 3.0) / 1.5, 0.0), 1.0)

    return (review_score * 0.5) + (bsr_score * 0.3) + (rating_score * 0.2)


def _competition_score(product: dict) -> float:
    """
    Competition signal: INVERTED — low competition = high score.
    Few sellers + low review count on top product = easy to enter.
    Normalised 0-1 where 1 = very low competition (good for us).
    """
    seller_count = product.get("seller_count") or 1
    review_count = product.get("review_count") or 0

    # Seller score: 1-2 sellers = 1.0 (low comp), 30+ = 0.0
    seller_score = max(0.0, 1.0 - (seller_count / 30))

    # Review barrier: <100 reviews on top product = easy to compete
    # >500 reviews on top product = very hard
    review_barrier = max(0.0, 1.0 - (review_count / 500))

    return (seller_score * 0.5) + (review_barrier * 0.5)


def _margin_score(product: dict) -> float:
    """
    Rough margin signal. Full calc is in services/margin/calculator.py.
    Here we use a quick estimate for scoring purposes only.
    Assumes FBA + average referral fee for category.
    Normalised 0-1 where 1 = 50%+ estimated margin.
    """
    price    = product.get("price") or 0
    category = product.get("category", "default")

    if price <= 0:
        return 0.3  # neutral for unpriced items

    referral_pct = AMAZON_REFERRAL_FEES.get(category, AMAZON_REFERRAL_FEES["default"])
    gst_rate     = GST_RATES.get(category, GST_RATES["default"])

    # Quick estimate: revenue after fees
    referral_fee = price * referral_pct
    fba_estimate = 60 if price < 500 else 90 if price < 2000 else 130
    gst_component = price - (price / (1 + gst_rate))

    net_revenue = price - referral_fee - fba_estimate - gst_component

    # Assume COGS is ~40% of selling price for typical Indian marketplace product
    cogs_estimate  = price * 0.40
    estimated_margin = (net_revenue - cogs_estimate) / price if price > 0 else 0

    # Normalise: 0% margin = 0.0, 50%+ margin = 1.0
    return min(max(estimated_margin / 0.5, 0.0), 1.0)


def _price_gap_score(product: dict) -> float:
    """
    Price gap signal: difference between MRP and selling price.
    Large gap = seller has room to undercut or offer better value.
    Normalised 0-1.
    """
    price    = product.get("price") or 0
    original = product.get("original_price")

    if not original or original <= price or price <= 0:
        return 0.3  # neutral

    gap_pct = (original - price) / original
    # 30%+ discount already applied = good gap = 1.0
    return min(gap_pct / 0.30, 1.0)


def _competition_level(product: dict) -> str:
    """Returns 'low', 'medium', or 'high' competition label."""
    seller_count = product.get("seller_count") or 1
    review_count = product.get("review_count") or 0

    if seller_count <= COMPETITION_LOW_MAX_SELLERS and review_count <= COMPETITION_LOW_MAX_REVIEWS:
        return "low"
    elif seller_count <= COMPETITION_MED_MAX_SELLERS and review_count <= COMPETITION_MED_MAX_REVIEWS:
        return "medium"
    else:
        return "high"


def score_and_rank(products: list[dict]) -> list[dict]:
    """
    Scores a list of products and returns them sorted by opportunity_score desc.
    Mutates the dicts in place (adds opportunity_score and competition_level).
    """
    for product in products:
        score, level = compute_opportunity_score(product)
        product["opportunity_score"] = score
        product["competition_level"] = level

    products.sort(key=lambda p: p.get("opportunity_score", 0), reverse=True)
    return products