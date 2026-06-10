"""
services/product/sales_estimator.py
--------------------------------------
Converts Amazon BSR into estimated monthly sales and revenue.
This is the single feature that makes Stoma feel like Helium 10.

How it works:
  - Amazon BSR correlates to daily sales velocity
  - We use category-specific BSR curves calibrated for Amazon.in
  - Formula: estimated_daily_sales = base_sales / (bsr ^ decay_factor)
  - Monthly sales = daily_sales * 30
  - Monthly revenue = monthly_sales * price

These curves are approximations based on Amazon.in category patterns.
Not exact — but directionally correct for seller decision-making.
Helium 10 uses the same approach, calibrated over years of data.

Functions:
  estimate_monthly_sales(bsr, category)    → int (units/month)
  estimate_monthly_revenue(bsr, price, category) → float (INR/month)
  estimate_search_volume(keyword, result_count)  → int (proxy volume)
  enrich_products_with_estimates(products) → list with estimates added
"""

from logs.logger import get_logger

logger = get_logger(__name__)


# ── BSR curve parameters per category ─────────────────────────────────────
# Format: category → (base_sales, decay_factor)
# base_sales: estimated daily sales at BSR #1
# decay_factor: how fast sales drop as BSR increases
# Higher decay = sales fall off faster (niche categories)
# Lower decay = sales stay higher for longer (broad categories)

BSR_CURVES: dict[str, tuple[float, float]] = {
    # High-volume categories — many sellers, high sales velocity
    "clothing":             (500, 0.65),
    "home_kitchen":         (400, 0.63),
    "beauty":               (350, 0.64),
    "baby_products":        (300, 0.63),
    "sports_fitness":       (300, 0.64),
    "toys_games":           (280, 0.64),
    "grocery_gourmet":      (600, 0.62),
    "books":                (800, 0.60),
    "health_personal_care": (320, 0.63),
    "kitchen_cookware":     (260, 0.65),

    # Electronics — lower velocity but higher price
    "mobile_phones":        (200, 0.68),
    "mobile_accessories":   (350, 0.63),
    "laptops":              (80,  0.72),
    "computers":            (90,  0.71),
    "televisions":          (60,  0.73),
    "cameras":              (70,  0.72),
    "audio_video":          (200, 0.65),
    "small_appliances":     (150, 0.66),
    "large_appliances":     (50,  0.74),

    # Niche categories — lower base but still meaningful
    "tools_hardware":       (150, 0.67),
    "automotive":           (120, 0.68),
    "outdoor_living":       (120, 0.67),
    "furniture":            (40,  0.75),
    "mattresses":           (30,  0.76),
    "bags_luggage":         (160, 0.66),
    "watches":              (130, 0.67),
    "footwear":             (220, 0.64),
    "video_games":          (100, 0.69),

    # Default for unknown categories
    "default":              (200, 0.65),
}


def estimate_monthly_sales(bsr: int, category: str = "default") -> int:
    """
    Estimates monthly unit sales from BSR and category.
    Returns 0 if BSR is None or invalid.

    Formula: daily_sales = base / (bsr ^ decay)
    Monthly = daily_sales * 30, minimum 1 if BSR exists.
    """
    if not bsr or bsr <= 0:
        return 0

    base, decay = BSR_CURVES.get(category, BSR_CURVES["default"])

    try:
        daily_sales = base / (bsr ** decay)
        monthly_sales = int(daily_sales * 30)
        return max(monthly_sales, 1)
    except Exception:
        return 0


def estimate_monthly_revenue(bsr: int, price: float, category: str = "default") -> float:
    """
    Estimates monthly revenue in INR from BSR, price, and category.
    Returns 0.0 if BSR or price is missing/invalid.
    """
    if not bsr or not price or bsr <= 0 or price <= 0:
        return 0.0

    monthly_sales = estimate_monthly_sales(bsr, category)
    return round(monthly_sales * price, 2)


def estimate_search_volume(keyword: str, total_results: int) -> int:
    """
    Proxy search volume estimate based on keyword and result count.
    NOT a real search volume — this is an approximation.

    Real search volume requires Amazon's internal data (which Helium 10
    pays Amazon for via Brand Analytics access). We estimate directionally:
    - More results = higher demand signal
    - Keyword length affects volume (shorter = broader = higher volume)
    - Multiplier based on category keywords

    This gives sellers a relative sense of demand, not absolute numbers.
    Label in UI as "Est. Search Volume" to be transparent.
    """
    if not keyword or total_results <= 0:
        return 0

    words = len(keyword.strip().split())

    # Base volume from result count
    if total_results >= 10000:
        base = 50000
    elif total_results >= 5000:
        base = 25000
    elif total_results >= 1000:
        base = 10000
    elif total_results >= 500:
        base = 5000
    elif total_results >= 100:
        base = 2000
    else:
        base = 500

    # Short keywords = higher volume (e.g. "yoga mat" > "purple yoga mat 6mm")
    if words == 1:
        multiplier = 2.0
    elif words == 2:
        multiplier = 1.5
    elif words == 3:
        multiplier = 1.0
    else:
        multiplier = 0.6  # long-tail = lower volume

    return int(base * multiplier)


def enrich_products_with_estimates(products: list[dict]) -> list[dict]:
    """
    Adds estimated_monthly_sales and estimated_monthly_revenue
    to each product dict in place.
    Called by finder.py before returning search results.
    """
    for p in products:
        bsr      = p.get("bsr")
        price    = p.get("price", 0)
        category = p.get("category", "default")

        monthly_sales   = estimate_monthly_sales(bsr, category)
        monthly_revenue = estimate_monthly_revenue(bsr, price, category)

        p["estimated_monthly_sales"]   = monthly_sales
        p["estimated_monthly_revenue"] = monthly_revenue

    return products