"""
services/scraper/global_brightdata_client.py
------------------------------------------------------------------------------
NEW FILE. services/scraper/brightdata_client.py is not touched — not one
line changes in it.

This file is the US/UK counterpart to your existing brightdata_client.py.
It reuses `_make_request()` from that file by importing it directly (the
retry/backoff/error-handling logic stays in ONE place — a future fix to
that logic applies to India and global scraping alike, with no
duplication). Everything else here is new: the URL-building is
marketplace-driven instead of hardcoded to amazon.in.

Flipkart is not referenced anywhere in this file, per your instruction —
there is no Flipkart equivalent in the US/UK, and your existing Flipkart
code stays exactly as it is, untouched and unextended.

WHERE THIS PLUGS IN: a later step (marketplace-aware routes) will import
from EITHER brightdata_client.py (when marketplace == IN) OR this file
(when marketplace == US/GB) — that routing decision doesn't exist yet and
isn't part of this step. This file just needs to exist and work on its
own for now.
"""

from typing import Optional
from config.settings import settings
from config.global_constants import Marketplace, MARKETPLACE_CONFIG
from services.scraper.brightdata_client import _make_request  # reused, not duplicated
from logs.logger import get_logger

logger = get_logger(__name__)


async def scrape_global_amazon_search(keyword: str, marketplace: Marketplace, page: int = 1) -> Optional[str]:
    """
    Scrapes an Amazon search results page for a keyword, on the US or UK
    marketplace. `marketplace` is required (not defaulted) — this file
    only ever serves global markets, so there's no sensible default here
    the way India's brightdata_client.py defaults to IN.
    """
    cfg = MARKETPLACE_CONFIG[marketplace]
    url = f"https://www.{cfg['domain']}/s?k={keyword.replace(' ', '+')}&page={page}"
    logger.info(f"[global] Scraping Amazon search: '{keyword}' page {page} [{marketplace.value}]")

    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_AMAZON,
        "url":     url,
        "format":  "raw",
        "country": cfg["country_code"],
    }
    return await _make_request(payload)


async def scrape_global_amazon_product(asin: str, marketplace: Marketplace) -> Optional[str]:
    """Scrapes a single Amazon product page by ASIN, on the US or UK marketplace."""
    cfg = MARKETPLACE_CONFIG[marketplace]
    url = f"https://www.{cfg['domain']}/dp/{asin}"
    logger.info(f"[global] Scraping Amazon product: {asin} [{marketplace.value}]")

    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_AMAZON,
        "url":     url,
        "format":  "raw",
        "country": cfg["country_code"],
    }
    return await _make_request(payload)


async def scrape_global_amazon_reviews(asin: str, marketplace: Marketplace, page: int = 1) -> Optional[str]:
    """Scrapes an Amazon reviews page for an ASIN, on the US or UK marketplace."""
    cfg = MARKETPLACE_CONFIG[marketplace]
    url = f"https://www.{cfg['domain']}/product-reviews/{asin}?pageNumber={page}"
    logger.info(f"[global] Scraping Amazon reviews: {asin} page {page} [{marketplace.value}]")

    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_AMAZON,
        "url":     url,
        "format":  "raw",
        "country": cfg["country_code"],
    }
    return await _make_request(payload)


async def scrape_global_amazon_bsr(category_url: str, marketplace: Marketplace) -> Optional[str]:
    """
    Scrapes an Amazon Best Sellers category page. `category_url` is a
    full URL supplied by the caller — marketplace here only controls the
    geotargeting country sent to Bright Data, not the URL itself.
    """
    cfg = MARKETPLACE_CONFIG[marketplace]
    logger.info(f"[global] Scraping Amazon BSR: {category_url} [{marketplace.value}]")
    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_AMAZON,
        "url":     category_url,
        "format":  "raw",
        "country": cfg["country_code"],
    }
    return await _make_request(payload)


async def scrape_global_amazon_suggestions(keyword: str, marketplace: Marketplace) -> Optional[str]:
    """
    Scrapes Amazon's autosuggest/completion endpoint for a keyword, on
    the US or UK marketplace.

    NOTE: the `mkt` id is unverified for US/GB — see the note in
    config/global_constants.py. Test this specific function against a
    real keyword before trusting Keyword Research results for these
    markets.
    """
    cfg = MARKETPLACE_CONFIG[marketplace]
    url = (
        f"https://completion.{cfg['domain']}/search/complete"
        f"?search-alias=aps&client=amazon-search-ui&mkt={cfg['autosuggest_mkt']}"
        f"&q={keyword.replace(' ', '+')}"
    )
    logger.info(f"[global] Scraping Amazon suggestions: '{keyword}' [{marketplace.value}]")

    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_AMAZON,
        "url":     url,
        "format":  "raw",
        "country": cfg["country_code"],
    }
    return await _make_request(payload)