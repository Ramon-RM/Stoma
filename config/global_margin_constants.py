"""
config/global_margin_constants.py   (REWRITTEN — September 2026)
------------------------------------------------------------------------------
Per-category fee tables for Amazon.com (US) and Amazon.co.uk (GB).

VERIFIED (Sep 2026, from Amazon's 2026 rate cards as published):
  US : FBA fulfilment card banded by price (<$10, $10-$50, >$50), effective
       15 Jan 2026; +3.5% fuel & logistics surcharge from 17 Apr 2026; peak
       surcharge 15 Oct - 14 Jan; apparel ~ +$0.40; referral fees unchanged
       in 2026; beauty/personal care/baby tier at $10, grocery at $15.
  GB : referral cuts Jan 2026 (clothing 5% <=£15 / 10% £15-£20, home 8% <=£20,
       grocery 5% <=£10); +1.5% fuel surcharge from 17 Apr 2026; Low-Price
       FBA up to £20 (~£0.40 cheaper, from £2.19); 2% Digital Services Tax on
       referral + FBA fees; minimum referral fee £0.25.

ESTIMATES: UK FBA weight table (approximate), US bulky/extra-large rates
(pre-2026 split), US peak surcharge (midpoint of the $0.19-$0.29 range).
The calculator lets the seller override the fulfilment fee with their exact
figure from Seller Central.

UK referral rates below are BASE rates — the 2% DST is added as its own line
in the calculator (the old table had it baked into the percentages).
"""

from config.global_constants import Marketplace

INF = float("inf")

GLOBAL_FEE_DATA_AS_OF = "September 2026"


# ══════════════════════════════════════════════════════════════════════════
# US (Amazon.com)
# ══════════════════════════════════════════════════════════════════════════

# Headline (top-tier) rate per category
US_REFERRAL_FEES: dict[str, float] = {
    "mobile_phones":        0.08,
    "mobile_accessories":   0.15,
    "laptops":              0.06,
    "computers":            0.06,
    "cameras":              0.08,
    "televisions":          0.08,
    "audio_video":          0.08,
    "large_appliances":     0.15,
    "small_appliances":     0.15,
    "clothing":             0.17,
    "footwear":             0.15,
    "watches":              0.16,
    "jewellery_fashion":    0.20,
    "home_kitchen":         0.15,
    "furniture":            0.15,
    "kitchen_cookware":     0.15,
    "beauty":               0.15,
    "health_personal_care": 0.15,
    "baby_products":        0.15,
    "books":                0.15,
    "sports_fitness":       0.15,
    "toys_games":           0.15,
    "grocery_gourmet":      0.15,
    "automotive":           0.12,
    "default":              0.15,
}

# Whole-price tiers: (max_price_inclusive, rate) — the rate applies to the WHOLE price
US_REFERRAL_THRESHOLD_TIERS: dict[str, list] = {
    "clothing":             [(15.0, 0.05), (20.0, 0.10), (INF, 0.17)],
    "beauty":               [(10.0, 0.08), (INF, 0.15)],
    "health_personal_care": [(10.0, 0.08), (INF, 0.15)],
    "baby_products":        [(10.0, 0.08), (INF, 0.15)],
    "grocery_gourmet":      [(15.0, 0.08), (INF, 0.15)],
}

# Marginal tiers: each rate applies only to the slice of price inside that band
US_REFERRAL_MARGINAL_TIERS: dict[str, list] = {
    "furniture":         [(200.0, 0.15), (INF, 0.10)],
    "jewellery_fashion": [(250.0, 0.20), (INF, 0.05)],
    "watches":           [(1500.0, 0.16), (INF, 0.03)],
}

US_MIN_REFERRAL_FEE = 0.30

# Kept for backward compatibility
FURNITURE_TIER_THRESHOLD_USD = 200.0
FURNITURE_TIER_ABOVE_RATE_US = 0.10

US_MEDIA_CLOSING_FEE = 1.80
US_MEDIA_CATEGORIES = {"books", "music", "video_games"}

# FBA fulfilment (non-apparel), 2026 card. Rows: (max_oz, under_$10, $10-$50, over_$50)
US_FBA_SMALL_STANDARD = [
    (2,  2.43, 3.32, 3.58), (4,  2.49, 3.42, 3.68), (6,  2.56, 3.45, 3.71), (8,  2.66, 3.54, 3.80),
    (10, 2.77, 3.68, 3.94), (12, 2.82, 3.78, 4.04), (14, 2.92, 3.91, 4.17), (16, 2.95, 3.96, 4.22),
]
US_FBA_LARGE_STANDARD = [
    (4,  2.91, 3.73, 3.99), (8,  3.13, 3.95, 4.21), (12, 3.38, 4.20, 4.46), (16, 3.78, 4.60, 4.86),
    (20, 4.22, 5.04, 5.30), (24, 4.60, 5.42, 5.68), (28, 4.75, 5.57, 5.83), (32, 5.00, 5.82, 6.08),
    (36, 5.10, 5.92, 6.18), (40, 5.28, 6.10, 6.36), (44, 5.44, 6.26, 6.52), (48, 5.85, 6.67, 6.93),
]
# 3 lb - 20 lb: base per price band, + $0.08 for every extra 4 oz above 3 lb
US_FBA_LARGE_STANDARD_3LB_PLUS = (6.15, 6.97, 7.23)
US_FBA_LARGE_STANDARD_STEP_PER_4OZ = 0.08
# Bulky / extra-large (pre-2026-split figures — ESTIMATE, confirm in Seller Central)
US_FBA_LARGE_BULKY_BASE, US_FBA_LARGE_BULKY_PER_LB = 9.73, 0.42
US_FBA_XL_BASE, US_FBA_XL_PER_LB = 26.33, 0.38

US_FBA_FUEL_SURCHARGE   = 0.035     # on every fulfilment fee since 17 Apr 2026
US_FBA_APPAREL_SURCHARGE = 0.40     # clothing, approx per unit
US_PEAK_SURCHARGE       = 0.24      # 15 Oct - 14 Jan (midpoint of $0.19-$0.29)

US_SELF_SHIP_RATES: list[dict] = [
    {"max_weight_g": 500,     "fee": 5.50},
    {"max_weight_g": 1000,    "fee": 7.20},
    {"max_weight_g": 2000,    "fee": 9.80},
    {"max_weight_g": 5000,    "fee": 14.50},
    {"max_weight_g": 999_999, "fee": 22.00},
]


def is_peak_season(today=None) -> bool:
    """US/UK peak fulfilment window: 15 Oct - 14 Jan."""
    from datetime import date
    d = today or date.today()
    return (d.month == 10 and d.day >= 15) or d.month in (11, 12) or (d.month == 1 and d.day <= 14)


# ══════════════════════════════════════════════════════════════════════════
# GB (Amazon.co.uk) — BASE rates; 2% DST is applied separately
# ══════════════════════════════════════════════════════════════════════════

GB_REFERRAL_FEES: dict[str, float] = {
    "mobile_phones":        0.07,
    "mobile_accessories":   0.14,
    "laptops":              0.07,
    "computers":            0.07,
    "cameras":              0.07,
    "televisions":          0.07,
    "audio_video":          0.07,
    "large_appliances":     0.15,
    "small_appliances":     0.15,
    "clothing":             0.15,
    "footwear":             0.15,
    "watches":              0.15,
    "jewellery_fashion":    0.20,
    "home_kitchen":         0.15,
    "furniture":            0.15,
    "kitchen_cookware":     0.15,
    "beauty":               0.15,
    "health_personal_care": 0.15,
    "baby_products":        0.15,
    "books":                0.15,
    "sports_fitness":       0.15,
    "toys_games":           0.15,
    "grocery_gourmet":      0.15,
    "automotive":           0.12,
    "default":              0.15,
}

# 2026 low-price cuts (whole-price tiers)
GB_REFERRAL_THRESHOLD_TIERS: dict[str, list] = {
    "clothing":        [(15.0, 0.05), (20.0, 0.10), (INF, 0.15)],
    "home_kitchen":    [(20.0, 0.08), (INF, 0.15)],
    "kitchen_cookware": [(20.0, 0.08), (INF, 0.15)],
    "grocery_gourmet": [(10.0, 0.05), (INF, 0.15)],
}
GB_REFERRAL_MARGINAL_TIERS: dict[str, list] = {
    "furniture": [(200.0, 0.15), (INF, 0.10)],
}
GB_MIN_REFERRAL_FEE = 0.25
GB_DST_RATE = 0.02                 # Digital Services Tax on referral + FBA fees

FURNITURE_TIER_THRESHOLD_GBP = 200.0
FURNITURE_TIER_ABOVE_RATE_GB = 0.10

GB_VAT_RATES: dict[str, float] = {
    "books":            0.00,
    "grocery_gourmet":  0.00,
    "baby_products":    0.00,
    "default":          0.20,
}

# APPROXIMATE UK FBA card (GBP). Override with your exact fee if you have it.
GB_FBA_FEES: list[dict] = [
    {"max_weight_g": 150,     "fee": 2.02},
    {"max_weight_g": 400,     "fee": 2.51},
    {"max_weight_g": 900,     "fee": 3.15},
    {"max_weight_g": 1400,    "fee": 3.75},
    {"max_weight_g": 9000,    "fee": 4.30, "per_kg_above": 0.30},
    {"max_weight_g": 999_999, "fee": 8.30, "per_kg_above": 0.35},
]
GB_FBA_FUEL_SURCHARGE   = 0.015    # since 17 Apr 2026
GB_LOW_PRICE_LIMIT_GBP  = 20.0     # Low-Price FBA: items up to £20 (from Jan 2026)
GB_LOW_PRICE_MAX_WEIGHT_G = 400
GB_LOW_PRICE_DISCOUNT   = 0.40
GB_LOW_PRICE_FLOOR      = 2.19

GB_SELF_SHIP_RATES: list[dict] = [
    {"max_weight_g": 500,     "fee": 3.80},
    {"max_weight_g": 1000,    "fee": 5.20},
    {"max_weight_g": 2000,    "fee": 7.10},
    {"max_weight_g": 5000,    "fee": 10.90},
    {"max_weight_g": 999_999, "fee": 16.50},
]


# ══════════════════════════════════════════════════════════════════════════
# Accessors (names kept for the routes)
# ══════════════════════════════════════════════════════════════════════════

def get_referral_fees(marketplace: Marketplace) -> dict[str, float]:
    return US_REFERRAL_FEES if marketplace == Marketplace.US else GB_REFERRAL_FEES


def get_referral_threshold_tiers(marketplace: Marketplace) -> dict:
    return US_REFERRAL_THRESHOLD_TIERS if marketplace == Marketplace.US else GB_REFERRAL_THRESHOLD_TIERS


def get_referral_marginal_tiers(marketplace: Marketplace) -> dict:
    return US_REFERRAL_MARGINAL_TIERS if marketplace == Marketplace.US else GB_REFERRAL_MARGINAL_TIERS


def get_referral_tiers_json(marketplace: Marketplace) -> dict:
    """JSON-safe whole-price tiers for the frontend (infinity -> null)."""
    t = get_referral_threshold_tiers(marketplace)
    return {k: [[None if m == INF else m, r] for m, r in v] for k, v in t.items()}


def get_vat_rates(marketplace: Marketplace) -> dict[str, float]:
    # US has no VAT/GST-style embedded tax
    return {} if marketplace == Marketplace.US else GB_VAT_RATES


def get_fba_fees(marketplace: Marketplace) -> list:
    return US_FBA_LARGE_STANDARD if marketplace == Marketplace.US else GB_FBA_FEES


def get_self_ship_rates(marketplace: Marketplace) -> list[dict]:
    return US_SELF_SHIP_RATES if marketplace == Marketplace.US else GB_SELF_SHIP_RATES