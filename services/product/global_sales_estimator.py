"""
services/product/global_sales_estimator.py
------------------------------------------------------------------------------
NEW FILE. services/product/sales_estimator.py is not touched.

PLACEHOLDER CALIBRATION — read this before trusting the numbers: this
uses the SAME curve shape as your India "default" category curve
(base=200, decay=0.65) for both US and GB, because I have no real US/UK
BSR-to-sales calibration data to work from. Amazon's US catalog in
particular has vastly higher typical review/sales volumes at a given BSR
rank than India's — reusing India's curve as-is is the best available
starting point, but it will produce directionally-plausible, NOT yet
calibrated numbers for US/UK products. Sanity-check against a handful of
real known-sales-volume US/UK products before trusting these for
anything beyond a rough sense of scale, and adjust `GLOBAL_BSR_CURVE`
once you have real reference points.
"""

from typing import Optional
from config.global_constants import Marketplace

GLOBAL_BSR_CURVE: dict[Marketplace, tuple[float, float]] = {
    Marketplace.US: (200, 0.65),   # placeholder — same shape as India's default curve
    Marketplace.GB: (200, 0.65),   # placeholder — same shape as India's default curve
}


def estimate_global_monthly_sales(bsr: Optional[int], marketplace: Marketplace) -> int:
    if not bsr or bsr <= 0:
        return 0
    base, decay = GLOBAL_BSR_CURVE[marketplace]
    try:
        daily_sales = base / (bsr ** decay)
        monthly_sales = int(daily_sales * 30)
        return max(monthly_sales, 1)
    except Exception:
        return 0


def estimate_global_monthly_revenue(bsr: Optional[int], price: float, marketplace: Marketplace) -> float:
    if not bsr or not price or bsr <= 0 or price <= 0:
        return 0.0
    monthly_sales = estimate_global_monthly_sales(bsr, marketplace)
    return round(monthly_sales * price, 2)