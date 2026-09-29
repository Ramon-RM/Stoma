"""
config/india_margin_constants.py
------------------------------------------------------------------------------
NEW FILE. config/constants.py is NOT touched. All India margin-calculator data
lives here, dated September 2026.

Sources (Amazon rate cards as reported Sep 2026, GST Council 56th meeting):
  - Referral: 0% up to Rs 1,000 in 1,800+ categories (16 Mar 2026); mobiles 5%
    and laptops 6% flat; books tiered; fashion jewellery 22.5%; headphones 18%.
  - Closing fees: post 7 Sep 2026 increase.
  - Weight handling: rates effective 16 Mar 2026 (Standard STEP level).
  - GST 2.0 (22 Sep 2025): slabs 0 / 5 / 18 / 40.

ESTIMATES (marked "est."): referral rate ABOVE Rs 1,000 for most categories is
the middle of Amazon's published band — real rate depends on the exact
sub-category. The calculator lets the seller override it.
"""

INF = float("inf")

FEE_DATA_AS_OF = "September 2026"

GST_ON_FEES = 0.18          # Amazon/Flipkart add 18% GST on every fee line
GST_APPAREL_LIMIT = 2500.0  # clothing & footwear: <= 2,500 -> 5%, above -> 18%

# ── GST on the PRODUCT (GST 2.0) ───────────────────────────────────────────
GST_RATES_IN: dict[str, float] = {
    "books":                0.00,
    "grocery_gourmet":      0.05,   # packaged food; loose/unprocessed can be 0%
    "baby_products":        0.05,
    "clothing":             0.05,   # <= 2,500 (above -> 18%, handled in calculator)
    "footwear":             0.05,   # <= 2,500 (above -> 18%, handled in calculator)
    "toys_games":           0.05,
    "sports_fitness":       0.05,
    "jewellery_fashion":    0.03,   # unverified — confirm your HSN
    "mobile_phones":        0.18,
    "mobile_accessories":   0.18,
    "laptops":              0.18,
    "computers":            0.18,
    "cameras":              0.18,
    "televisions":          0.18,
    "audio_video":          0.18,
    "large_appliances":     0.18,
    "small_appliances":     0.18,
    "watches":              0.18,
    "sunglasses":           0.18,
    "bags_luggage":         0.18,
    "home_kitchen":         0.18,   # some steel/kitchenware is 5% — use the GST override
    "kitchen_cookware":     0.18,
    "furniture":            0.18,   # was 28%
    "mattresses":           0.18,
    "tools_hardware":       0.18,
    "beauty":               0.18,   # shampoo/soap/toothpaste are 5% — use the GST override
    "health_personal_care": 0.18,
    "music":                0.18,
    "video_games":          0.18,
    "outdoor_living":       0.18,
    "automotive":           0.18,
    "tyres":                0.18,
    "default":              0.18,
}

# ── Amazon.in referral fee: list of (max_price_inclusive, rate) ─────────────
def _z(rate: float) -> list:
    """0% up to Rs 1,000, then `rate`."""
    return [(1000.0, 0.0), (INF, rate)]

AMAZON_REFERRAL_TIERS: dict[str, list] = {
    "mobile_phones":        [(INF, 0.05)],     # flat 5% (verified)
    "laptops":              [(INF, 0.06)],     # flat 6% (verified)
    "computers":            [(INF, 0.06)],
    "mobile_accessories":   _z(0.18),          # headphones 18% / cases 25% (est.)
    "cameras":              _z(0.08),
    "televisions":          _z(0.08),
    "audio_video":          _z(0.18),          # headphones 18% (verified)
    "large_appliances":     _z(0.08),
    "small_appliances":     _z(0.10),
    "clothing":             _z(0.16),          # baby 7% ... men's tees 23% (est. mid)
    "footwear":             _z(0.12),          # band 8-16% (est. mid)
    "watches":              _z(0.13),
    "jewellery_fashion":    _z(0.225),         # 22.5% (verified)
    "sunglasses":           _z(0.15),
    "bags_luggage":         _z(0.15),
    "home_kitchen":         _z(0.09),          # band 6-12% (est. mid)
    "kitchen_cookware":     _z(0.09),
    "furniture":            _z(0.10),
    "mattresses":           _z(0.10),
    "tools_hardware":       _z(0.09),
    "beauty":               _z(0.09),          # band 7-10% (est.)
    "health_personal_care": _z(0.09),          # band 5-12% (est.)
    "baby_products":        _z(0.09),
    "books":                [(250.0, 0.0), (500.0, 0.02), (1000.0, 0.04), (INF, 0.135)],  # verified
    "music":                _z(0.10),
    "video_games":          _z(0.15),
    "sports_fitness":       _z(0.09),
    "outdoor_living":       _z(0.09),
    "automotive":           _z(0.10),
    "tyres":                _z(0.10),
    "grocery_gourmet":      _z(0.08),
    "toys_games":           _z(0.11),
    "default":              _z(0.12),
}

# Headline (above Rs 1,000) rate per category — used for display / fee-rates.
AMAZON_REFERRAL_HEADLINE: dict[str, float] = {k: v[-1][1] for k, v in AMAZON_REFERRAL_TIERS.items()}


def referral_tiers_json() -> dict:
    """JSON-safe copy (infinity -> null) for the frontend."""
    return {k: [[None if m == INF else m, r] for m, r in v] for k, v in AMAZON_REFERRAL_TIERS.items()}


# ── Amazon.in closing fee (flat per unit) — rates after 7 Sep 2026 ─────────
# (max_price_inclusive, fee). Price includes shipping charged to the buyer.
AMAZON_CLOSING_FEE_BY_CHANNEL: dict[str, list] = {
    "fba":       [(300.0, 27), (500.0, 23), (1000.0, 30), (INF, 55)],
    "easy_ship": [(300.0, 2),  (500.0, 23), (1000.0, 48), (INF, 79)],
    "self_ship": [(300.0, 20), (500.0, 26), (1000.0, 51), (INF, 101)],
}

# ── Weight handling — Standard STEP level, effective 16 Mar 2026 ───────────
AMAZON_FBA_WEIGHT_HANDLING: dict[str, dict] = {
    "regional": {"w500": 39, "w1000": 54, "w2000": 78,  "per_kg_2_to_5": 24, "per_kg_5_plus": 13},
    "national": {"w500": 65, "w1000": 85, "w2000": 122, "per_kg_2_to_5": 34, "per_kg_5_plus": 18},
}
AMAZON_EASY_SHIP_WEIGHT_HANDLING: dict = {
    "w500": 55, "w1000": 75, "w2000": 112, "per_kg_2_to_5": 34, "per_kg_5_plus": 18,
}
# FBA pick & pack: Rs 17 up to 1 kg, +Rs 5 per extra kg up to 5 kg, +Rs 2 per extra 5 kg above.
AMAZON_FBA_PICK_PACK: dict = {"base": 17, "per_extra_kg_to_5kg": 5, "per_5kg_above_5kg": 2}

# ── Flipkart (rate card is only visible inside Seller Hub — treat as estimate) ─
FLIPKART_ZERO_COMMISSION_BELOW = 1000.0                      # since 14 Nov 2025
FLIPKART_ZERO_COMMISSION_CATEGORIES = {"clothing", "footwear", "jewellery_fashion"}  # fashion: 0% any price (Jul 2026)
FLIPKART_COLLECTION_FEE_PCT = 0.02                           # ~2% of order value (COD is higher)