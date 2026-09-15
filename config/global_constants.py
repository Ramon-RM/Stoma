"""
config/global_constants.py
------------------------------------------------------------------------------
NEW FILE. Your existing config/constants.py is not touched by this at all.

Holds everything that varies by COUNTRY for the global (non-India)
expansion: which Amazon domain to hit, which country code to tell Bright
Data, and which currency symbol to display. India intentionally has no
entry that anything imports FROM here — India keeps using its own
existing constants.py exactly as it always has.

Adding a 4th/5th country later (Canada, Australia, UAE) means adding one
more entry to MARKETPLACE_CONFIG below and nothing else in this file.
"""

from enum import Enum


class Marketplace(str, Enum):
    IN = "IN"
    US = "US"
    GB = "GB"


# VERIFY BEFORE RELYING ON: `autosuggest_mkt` for US and GB. Amazon's
# autocomplete endpoint needs a marketplace-specific numeric market id —
# India's (44571) is confirmed working in your existing code, but I have
# no way to confirm the US/GB numbers from here. Run one real
# keyword-suggestion request against each before trusting Keyword
# Research for those markets.
#
# ALSO VERIFY: your Bright Data zone (BRIGHTDATA_ZONE_AMAZON, currently
# named "amazon_in") can actually geotarget to US/GB via the `country`
# parameter — check this in your Bright Data dashboard before running
# real US/GB scrapes. A zone named after India specifically hints it may
# have been provisioned narrowly.

MARKETPLACE_CONFIG: dict[Marketplace, dict] = {
    Marketplace.US: {
        "domain":          "amazon.com",
        "country_code":    "US",
        "currency_symbol": "$",
        "currency_code":   "USD",
        "autosuggest_mkt": "1",       # UNVERIFIED
    },
    Marketplace.GB: {
        "domain":          "amazon.co.uk",
        "country_code":    "GB",
        "currency_symbol": "£",       # GBP, not euro — the UK isn't in the Eurozone
        "currency_code":   "GBP",
        "autosuggest_mkt": "3",       # UNVERIFIED
    },
}