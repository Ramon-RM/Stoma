"""
config/global_margin_constants.py
------------------------------------------------------------------------------
NEW FILE. config/constants.py (India) and config/global_fee_constants.py
(the coarse blended-average fees used only for the Opportunity Score) are
both untouched.

Real, per-category fee tables for the Margin Calculator on Amazon.com (US)
and Amazon.co.uk (GB) — the same level of detail as India's
AMAZON_REFERRAL_FEES / GST_RATES / AMAZON_FBA_FEES in config/constants.py,
just denominated in USD / GBP.

ACCURACY NOTE: sourced from Amazon's published fee schedules — the same
numbers already shown on app/guides/amazon-referral-fees-usa and
-uk — plus Amazon's published FBA fulfilment weight tables. A few
categories (apparel, beauty, grocery) are genuinely price-tiered on
Amazon; simplified here to their top-tier flat rate, same simplification
your India calculator already makes. Amazon updates these periodically —
confirm in Seller Central before treating as exact.
"""

from config.global_constants import Marketplace


# ══════════════════════════════════════════════════════════════════════════
# US (Amazon.com)
# ══════════════════════════════════════════════════════════════════════════

US_REFERRAL_FEES: dict[str, float] = {
    "mobile_phones":        0.08,   # Cell Phone Devices
    "mobile_accessories":   0.15,   # Cell Phone Accessories
    "laptops":               0.06,   # Computers
    "computers":              0.06,
    "cameras":                0.08,
    "televisions":            0.08,   # Electronics
    "audio_video":            0.08,
    "large_appliances":       0.15,
    "small_appliances":       0.15,
    "clothing":                0.17,   # Apparel, top tier of 5–17%
    "footwear":                0.15,   # Shoes, Handbags & Sunglasses
    "watches":                 0.15,
    "jewellery_fashion":       0.20,
    "home_kitchen":            0.15,
    "furniture":               0.15,   # tiered — see FURNITURE_TIER_* below
    "kitchen_cookware":        0.15,
    "beauty":                  0.15,   # top tier of 8–15%
    "health_personal_care":    0.15,   # top tier of 8–15%
    "baby_products":           0.08,
    "books":                   0.15,
    "sports_fitness":          0.15,
    "toys_games":              0.15,
    "grocery_gourmet":         0.15,   # top tier of 8–15%
    "automotive":              0.12,
    "default":                 0.15,
}

FURNITURE_TIER_THRESHOLD_USD = 200.0
FURNITURE_TIER_ABOVE_RATE_US = 0.10   # 10% on the portion of price above $200

# Amazon only charges a flat "media closing fee" on a handful of media
# categories (books, music, video/DVD). Everything else is $0.
US_MEDIA_CLOSING_FEE = 1.80
US_MEDIA_CATEGORIES = {"books", "music", "video_games"}

# FBA fulfilment fee — Standard size, weight-banded (USD). Weight stored
# in grams for consistency with the rest of the app; converted from the
# pound-based tiers Amazon actually publishes.
US_FBA_FEES: list[dict] = [
    {"max_weight_g": 113,     "fee": 3.06},   # up to 4 oz
    {"max_weight_g": 227,     "fee": 3.15},   # 4–8 oz
    {"max_weight_g": 340,     "fee": 3.24},   # 8–12 oz
    {"max_weight_g": 454,     "fee": 3.35},   # 12–16 oz
    {"max_weight_g": 907,     "fee": 4.71},   # 1–2 lb
    {"max_weight_g": 1361,    "fee": 5.40},   # 2–3 lb
    {"max_weight_g": 9072,    "fee": 5.40, "per_kg_above": 0.35},   # 3–20 lb
    {"max_weight_g": 999_999, "fee": 9.61, "per_kg_above": 0.42},   # 20lb+
]

# Self-fulfilled (FBM) shipping estimate, USD, rough USPS/UPS ground rates.
US_SELF_SHIP_RATES: list[dict] = [
    {"max_weight_g": 500,     "fee": 5.50},
    {"max_weight_g": 1000,    "fee": 7.20},
    {"max_weight_g": 2000,    "fee": 9.80},
    {"max_weight_g": 5000,    "fee": 14.50},
    {"max_weight_g": 999_999, "fee": 22.00},
]


# ══════════════════════════════════════════════════════════════════════════
# GB (Amazon.co.uk)
# ══════════════════════════════════════════════════════════════════════════

GB_REFERRAL_FEES: dict[str, float] = {
    "mobile_phones":        0.0721,
    "mobile_accessories":   0.1442,
    "laptops":               0.0721,
    "computers":              0.0721,
    "cameras":                0.0721,
    "televisions":            0.0721,
    "audio_video":            0.0721,
    "large_appliances":       0.1530,
    "small_appliances":       0.1530,
    "clothing":                0.1530,
    "footwear":                0.1530,
    "watches":                 0.1530,
    "jewellery_fashion":       0.20,
    "home_kitchen":            0.1530,   # Home & Garden
    "furniture":               0.1530,   # tiered — see FURNITURE_TIER_* below
    "kitchen_cookware":        0.1530,
    "beauty":                  0.1530,   # top tier of 10.20–15.30%
    "health_personal_care":    0.1530,
    "baby_products":           0.1530,
    "books":                   0.1530,
    "sports_fitness":          0.1530,
    "toys_games":               0.1530,
    "grocery_gourmet":          0.1530,  # top tier of 8.16–15.30%
    "automotive":                0.1224,
    "default":                   0.1530,
}

FURNITURE_TIER_THRESHOLD_GBP = 200.0
FURNITURE_TIER_ABOVE_RATE_GB = 0.10

# UK VAT is embedded in the displayed selling price — same structural
# pattern as India's GST. Standard rate 20%; a few categories zero-rated.
GB_VAT_RATES: dict[str, float] = {
    "books":            0.00,
    "grocery_gourmet":  0.00,   # most unprocessed food is zero-rated
    "baby_products":    0.00,   # children's clothes/footwear are zero-rated; approximated the same way here
    "default":          0.20,
}

# FBA fulfilment fee — Standard size, weight-banded (GBP). Approximate,
# scaled from Amazon UK's published small-and-light/standard tiers.
GB_FBA_FEES: list[dict] = [
    {"max_weight_g": 150,     "fee": 2.02},
    {"max_weight_g": 400,     "fee": 2.51},
    {"max_weight_g": 900,     "fee": 3.15},
    {"max_weight_g": 1400,    "fee": 3.75},
    {"max_weight_g": 9000,    "fee": 4.30, "per_kg_above": 0.30},
    {"max_weight_g": 999_999, "fee": 8.30, "per_kg_above": 0.35},
]

GB_SELF_SHIP_RATES: list[dict] = [
    {"max_weight_g": 500,     "fee": 3.80},
    {"max_weight_g": 1000,    "fee": 5.20},
    {"max_weight_g": 2000,    "fee": 7.10},
    {"max_weight_g": 5000,    "fee": 10.90},
    {"max_weight_g": 999_999, "fee": 16.50},
]


def get_referral_fees(marketplace: Marketplace) -> dict[str, float]:
    return US_REFERRAL_FEES if marketplace == Marketplace.US else GB_REFERRAL_FEES


def get_vat_rates(marketplace: Marketplace) -> dict[str, float]:
    # US has no VAT/GST-style embedded tax — see services/margin/global_calculator.py
    return {} if marketplace == Marketplace.US else GB_VAT_RATES


def get_fba_fees(marketplace: Marketplace) -> list[dict]:
    return US_FBA_FEES if marketplace == Marketplace.US else GB_FBA_FEES


def get_self_ship_rates(marketplace: Marketplace) -> list[dict]:
    return US_SELF_SHIP_RATES if marketplace == Marketplace.US else GB_SELF_SHIP_RATES