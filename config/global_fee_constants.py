"""
config/global_fee_constants.py
------------------------------------------------------------------------------
NEW FILE. Minimal per-marketplace fee/tax reference data — just enough for
the Opportunity Score to be honest about US/UK margins, without building
the full category-by-category margin calculator you're deferring for now
(per your call that the full Margin Calculator can wait for these
markets if it's hard).

These are DELIBERATELY coarse single "blended average" numbers, not
per-category tables like your India AMAZON_REFERRAL_FEES/GST_RATES dicts.
Real Amazon referral fees vary a lot by category (roughly 8%-45% in the
US, similarly wide in the UK) — treat these as a reasonable single
approximation for SCORING purposes only. Don't surface these to a user
as "your exact fee" until/unless you build real category tables later.
"""

from config.global_constants import Marketplace


# Referral fee — a single blended average across categories.
GLOBAL_REFERRAL_FEE_DEFAULT: dict[Marketplace, float] = {
    Marketplace.US: 0.15,
    Marketplace.GB: 0.15,
}

# Tax rate that's actually EMBEDDED IN the displayed price and therefore
# reduces the seller's take-home the way India's GST does.
#
# UK: VAT is included in the displayed price — same structural pattern as
# India's GST — 20% standard rate used here as the default.
#
# US: sales tax is USUALLY collected/remitted by Amazon as marketplace
# facilitator, ON TOP of the displayed price, not baked into it — so it
# does not reduce the seller's margin the same way GST/VAT does. Setting
# this to 0 for US is a deliberate structural choice, not an oversight.
GLOBAL_TAX_RATE_DEFAULT: dict[Marketplace, float] = {
    Marketplace.US: 0.0,
    Marketplace.GB: 0.20,
}

# Flat FBA-equivalent fulfilment fee estimate by price band, in that
# marketplace's own currency — mirrors the same price-band logic already
# hardcoded inside your existing _margin_score(), just re-denominated.
# UNVERIFIED — rough placeholders based on typical published Amazon FBA
# fee ranges, not pulled from a live fee table. Refine when you're ready
# to build a real margin calculator for these markets.
GLOBAL_FBA_ESTIMATE_BANDS: dict[Marketplace, list[dict]] = {
    Marketplace.US: [
        {"max_price": 15,  "fee": 3.5},
        {"max_price": 50,  "fee": 5.5},
        {"max_price": 200, "fee": 8.5},
    ],
    Marketplace.GB: [
        {"max_price": 12,  "fee": 3.0},
        {"max_price": 40,  "fee": 4.5},
        {"max_price": 150, "fee": 7.0},
    ],
}


def get_global_fba_estimate(price: float, marketplace: Marketplace) -> float:
    """Returns a flat fulfilment-fee estimate for the given price band."""
    bands = GLOBAL_FBA_ESTIMATE_BANDS[marketplace]
    for band in bands:
        if price < band["max_price"]:
            return band["fee"]
    return bands[-1]["fee"] * 1.5  # rough fallback for high-price items above the top band