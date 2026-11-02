"""
config/constants.py
-------------------
Single source of truth for every hard-coded value in Stoma.

Rules:
  - No logic here. Only data.
  - Every number that appears in more than one file lives here.
  - Changing a fee rate, credit cost, or plan limit = edit THIS file only.

Sections:
  1. Plans & Credits
  2. Credit costs per action
  3. Amazon.in fee tables (referral %, closing fee, FBA charges)
  4. Flipkart fee tables
  5. GST slabs by HSN category
  6. Shipping cost estimates
  7. Scraper / rate-limit config
  8. Scoring weights (product finder algorithm)
"""

from enum import Enum


# ══════════════════════════════════════════════════════════════════════════════
# 1. PLANS & CREDITS
# ══════════════════════════════════════════════════════════════════════════════

class Plan(str, Enum):
    STARTER = "starter"
    GROWTH  = "growth"
    PRO     = "pro"
    SCALE   = "scale"


# Monthly price in INR (what Razorpay charges)
PLAN_PRICE_INR: dict[Plan, int] = {
    Plan.STARTER: 499,
    Plan.GROWTH:  799,
    Plan.PRO:     1299,
    Plan.SCALE:   7599,
}

# Credits issued at the start of each billing month
PLAN_MONTHLY_CREDITS: dict[Plan, int] = {
    Plan.STARTER: 225,
    Plan.GROWTH:  275,
    Plan.PRO:     550,
    Plan.SCALE:   1500,   # effectively unlimited
}

# Max ASINs / products a user can track simultaneously
PLAN_TRACKER_LIMIT: dict[Plan, int] = {
    Plan.STARTER: 20,
    Plan.GROWTH:  20,
    Plan.PRO:     55,
    Plan.SCALE:   90,
}

# Razorpay plan IDs — fill these after creating plans in Razorpay dashboard
RAZORPAY_PLAN_IDS: dict[Plan, str] = {
    Plan.STARTER: "",   # e.g. "plan_xxxxxxxxxxxx"
    Plan.GROWTH:  "",
    Plan.PRO:     "",
    Plan.SCALE:   "",
}


# ══════════════════════════════════════════════════════════════════════════════
# 2. CREDIT COSTS PER ACTION
# ══════════════════════════════════════════════════════════════════════════════
# Every action that hits Bright Data costs credits.
# Actions that are pure DB reads (history, alerts list) cost 0.

class CreditCost(int, Enum):
    # Product Finder
    PRODUCT_SEARCH       = 5   # keyword search → up to 20 results
    PRODUCT_DETAIL       = 3   # single ASIN deep dive

    # Competitor Tracker
    COMPETITOR_ADD       = 8   # add new ASIN to watchlist (first scrape)
    COMPETITOR_REFRESH   = 3   # manual refresh of a tracked ASIN

    # Margin Calculator
    MARGIN_CALCULATE     = 2   # pure math — low cost, no scraping

    # Phase 2
    KEYWORD_SUGGEST      = 4   # keyword suggestions for a seed term
    KEYWORD_EXPAND       = 40   # up to 100 keywords for the same seed/ASIN — Pro + Scale only
    SALES_ESTIMATE       = 5   # monthly revenue estimate from BSR

    # Phase 3
    AI_LISTING_OPTIMIZE  = 50  # AI rewrite — title + bullets + brand story + FAQs
    AI_PRODUCT_BRIEF     = 20  # full launch plan from one keyword
    SUPPLIER_SEARCH      = 6   # IndiaMart + Alibaba combined search
    COMPETITOR_INTEL_BRIEFING = 15

    # Daily background worker (auto-deducted per tracked ASIN per day)
    DAILY_TRACK_PER_ASIN = 1
     
    GOLDMINE_SEARCH = 15       # kept for reference, not charged at runtime 

    TRENDING_INTEL_QUERY = 30  # AI trending/goldmine-style query — Scale plan only

# ══════════════════════════════════════════════════════════════════════════════
# 3. AMAZON.IN FEE TABLES
# ══════════════════════════════════════════════════════════════════════════════
# Referral fee = % of the total selling price (inclusive of GST).
# Source: Amazon Seller Central India fee schedule (updated June 2025).
# Key: category slug (matches what scraper returns)
# Value: referral fee as a decimal (0.08 = 8%)

AMAZON_REFERRAL_FEES: dict[str, float] = {
    # Electronics
    "mobile_phones":              0.04,   # 4% — highest volume category
    "mobile_accessories":         0.13,
    "laptops":                    0.04,
    "computers":                  0.06,
    "cameras":                    0.08,
    "televisions":                0.08,
    "audio_video":                0.10,
    "large_appliances":           0.08,
    "small_appliances":           0.10,

    # Fashion
    "clothing":                   0.16,
    "footwear":                   0.16,
    "watches":                    0.13,
    "jewellery_fashion":          0.20,
    "sunglasses":                 0.15,
    "bags_luggage":               0.15,

    # Home & Kitchen
    "home_kitchen":               0.12,
    "furniture":                  0.10,
    "mattresses":                 0.10,
    "kitchen_cookware":           0.13,
    "tools_hardware":             0.12,

    # Beauty & Health
    "beauty":                     0.15,
    "health_personal_care":       0.15,
    "baby_products":              0.12,

    # Books & Media
    "books":                      0.05,
    "music":                      0.10,
    "video_games":                0.15,

    # Sports & Outdoors
    "sports_fitness":             0.12,
    "outdoor_living":             0.12,

    # Automotive
    "automotive":                 0.12,
    "tyres":                      0.10,

    # Grocery
    "grocery_gourmet":            0.08,

    # Toys
    "toys_games":                 0.12,

    # Default fallback for unknown categories
    "default":                    0.13,
}

# Closing fee per order by price bracket (INR)
# Applied on top of referral fee for most categories.
AMAZON_CLOSING_FEE: list[dict] = [
    {"min": 0,      "max": 250,    "fee": 8},
    {"min": 250,    "max": 500,    "fee": 15},
    {"min": 500,    "max": 1_000,  "fee": 25},
    {"min": 1_000,  "max": 5_000,  "fee": 50},
    {"min": 5_000,  "max": 999_999,"fee": 100},
]

# FBA fulfilment fee by weight slab (INR per shipment)
# Local zone (same state). Add ~₹15-25 for regional, ~₹35-55 for national.
AMAZON_FBA_FEES: list[dict] = [
    {"max_weight_g": 100,   "local": 27,  "regional": 42,  "national": 62},
    {"max_weight_g": 200,   "local": 30,  "regional": 46,  "national": 67},
    {"max_weight_g": 500,   "local": 38,  "regional": 55,  "national": 80},
    {"max_weight_g": 1_000, "local": 46,  "regional": 67,  "national": 96},
    {"max_weight_g": 2_000, "local": 58,  "regional": 84,  "national": 120},
    {"max_weight_g": 5_000, "local": 90,  "regional": 128, "national": 180},
    # Above 5kg: base + per-500g increment
    {"max_weight_g": 999_999, "local": 120, "regional": 170, "national": 240,
     "per_500g_above_5kg": {"local": 20, "regional": 28, "national": 38}},
]

# Amazon easy ship fee (seller ships, Amazon delivers) — per order
AMAZON_EASY_SHIP_FEES: list[dict] = [
    {"max_weight_g": 500,   "local": 45,  "regional": 65,  "national": 90},
    {"max_weight_g": 1_000, "local": 55,  "regional": 78,  "national": 105},
    {"max_weight_g": 2_000, "local": 65,  "regional": 92,  "national": 125},
    {"max_weight_g": 5_000, "local": 95,  "regional": 135, "national": 185},
]


# ══════════════════════════════════════════════════════════════════════════════
# 4. FLIPKART FEE TABLES
# ══════════════════════════════════════════════════════════════════════════════

FLIPKART_COMMISSION_FEES: dict[str, float] = {
    "mobile_phones":        0.02,   # 2% — Flipkart undercuts Amazon here
    "mobile_accessories":   0.12,
    "laptops":              0.03,
    "televisions":          0.06,
    "large_appliances":     0.07,
    "small_appliances":     0.09,
    "clothing":             0.15,
    "footwear":             0.15,
    "watches":              0.12,
    "home_kitchen":         0.11,
    "furniture":            0.09,
    "beauty":               0.14,
    "baby_products":        0.11,
    "books":                0.05,
    "sports_fitness":       0.11,
    "toys_games":           0.11,
    "grocery_gourmet":      0.07,
    "automotive":           0.10,
    "default":              0.12,
}

# Flipkart fulfilment fee (Flipkart Assured / F-Assured)
FLIPKART_SHIPPING_FEES: list[dict] = [
    {"max_weight_g": 500,   "fee": 40},
    {"max_weight_g": 1_000, "fee": 55},
    {"max_weight_g": 2_000, "fee": 75},
    {"max_weight_g": 5_000, "fee": 110},
    {"max_weight_g": 999_999, "fee": 160},
]

# Flipkart fixed fee per order (collection + payment gateway)
FLIPKART_FIXED_FEE: int = 15

# Flipkart reverse logistics fee (return shipping charged to seller)
FLIPKART_RETURN_FEE: int = 50


# ══════════════════════════════════════════════════════════════════════════════
# 5. GST SLABS
# ══════════════════════════════════════════════════════════════════════════════
# GST is included in the selling price on Amazon/Flipkart.
# To find the price ex-GST: price_ex_gst = selling_price / (1 + gst_rate)
# Category → GST rate as decimal

GST_RATES: dict[str, float] = {
    # 0%
    "books":                0.00,
    "grocery_gourmet":      0.00,   # most unprocessed food

    # 5%
    "baby_products":        0.05,
    "footwear_under_1000":  0.05,

    # 12%
    "mobile_phones":        0.12,
    "laptops":              0.12,
    "computers":            0.12,
    "processed_food":       0.12,
    "clothing_under_1000":  0.05,
    "clothing_over_1000":   0.12,

    # 18%
    "mobile_accessories":   0.18,
    "small_appliances":     0.18,
    "large_appliances":     0.18,
    "televisions":          0.18,
    "audio_video":          0.18,
    "cameras":              0.18,
    "home_kitchen":         0.18,
    "kitchen_cookware":     0.18,
    "beauty":               0.18,
    "health_personal_care": 0.18,
    "sports_fitness":       0.18,
    "toys_games":           0.18,
    "tools_hardware":       0.18,
    "bags_luggage":         0.18,
    "watches":              0.18,
    "video_games":          0.18,
    "automotive":           0.18,

    # 28%
    "jewellery_fashion":    0.03,   # gold/silver 3%, fashion jewellery 28%
    "furniture":            0.28,
    "mattresses":           0.18,
    "sunglasses":           0.18,

    # Default for unknown
    "default":              0.18,
}


# ══════════════════════════════════════════════════════════════════════════════
# 6. SHIPPING COST ESTIMATES (self-ship, not FBA/F-Assured)
# ══════════════════════════════════════════════════════════════════════════════
# Used in margin calculator when seller ships themselves via courier.
# Approximate rates for major couriers (Delhivery, BlueDart, Ekart).

SELF_SHIP_RATES: list[dict] = [
    {"max_weight_g": 500,    "local": 35,  "regional": 50,  "national": 70},
    {"max_weight_g": 1_000,  "local": 45,  "regional": 62,  "national": 88},
    {"max_weight_g": 2_000,  "local": 58,  "regional": 80,  "national": 115},
    {"max_weight_g": 5_000,  "local": 85,  "regional": 120, "national": 165},
    {"max_weight_g": 999_999,"local": 130, "regional": 180, "national": 250},
]


# ══════════════════════════════════════════════════════════════════════════════
# 7. SCRAPER CONFIG
# ══════════════════════════════════════════════════════════════════════════════

SCRAPER_MAX_RETRIES: int       = 3
SCRAPER_RETRY_DELAY_SEC: float = 2.0   # wait between retries
SCRAPER_TIMEOUT_SEC: int       = 30
SCRAPER_MAX_RESULTS: int       = 40    # max products returned per search
BSR_HISTORY_DAYS: int          = 90    # how many days of BSR history to keep

# Platforms supported
class Platform(str, Enum):
    AMAZON   = "amazon"
    FLIPKART = "flipkart"


# ══════════════════════════════════════════════════════════════════════════════
# 8. PRODUCT SCORING WEIGHTS (Product Finder algorithm)
# ══════════════════════════════════════════════════════════════════════════════
# Final opportunity score = weighted sum, max 100.
# Adjust these to tune what "good opportunity" means.

SCORE_WEIGHT_DEMAND:      float = 0.35   # high BSR rank movement = high demand
SCORE_WEIGHT_COMPETITION: float = 0.35   # fewer sellers + lower reviews = less competition
SCORE_WEIGHT_MARGIN:      float = 0.20   # estimated margin after all fees
SCORE_WEIGHT_PRICE_GAP:   float = 0.10   # gap between top seller price and avg = room to compete

# Thresholds for competition rating
COMPETITION_LOW_MAX_SELLERS:  int = 10   # ≤10 sellers = low competition
COMPETITION_MED_MAX_SELLERS:  int = 30   # 11-30 = medium
COMPETITION_LOW_MAX_REVIEWS:  int = 100  # top product ≤100 reviews = low barrier
COMPETITION_MED_MAX_REVIEWS:  int = 500

# ══════════════════════════════════════════════════════════════════════════════
# 9. TRENDING INTELLIGENCE (Scale plan only)
# ══════════════════════════════════════════════════════════════════════════════

TRENDING_INTEL_MIN_PLAN = Plan.SCALE   # feature gate — only this plan can call it
TRENDING_INTEL_RESULTS_PER_QUERY = 5
TRENDING_INTEL_LOOKBACK_DAYS = 45      # how far back we look for rank-movement signal
LISTING_OPTIMIZER_ALLOWED_PLANS: list[Plan] = [Plan.PRO, Plan.SCALE]
KEYWORD_EXPAND_ALLOWED_PLANS = [Plan.PRO, Plan.SCALE] 


# ══════════════════════════════════════════════════════════════════════════════
# 10. COMPETITOR INTELLIGENCE (Pro + Scale)
# ══════════════════════════════════════════════════════════════════════════════
 
COMPETITOR_INTEL_ALLOWED_PLANS = [Plan.PRO, Plan.SCALE]   # feature gate — Pro + Scale only
 