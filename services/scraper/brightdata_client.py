"""
services/scraper/brightdata_client.py
--------------------------------------
Single wrapper for all Bright Data API calls.
Every scrape in the app goes through here — Amazon and Flipkart.

Bright Data's Web Unlocker API handles:
  - IP rotation
  - Anti-bot bypass (CAPTCHA, fingerprinting)
  - Residential proxies

We use their REST API (not the proxy endpoint) for structured data.
Docs: https://docs.brightdata.com/scraping-automation/web-unlocker/

Functions:
  scrape_url(url, platform)           → raw HTML string
  scrape_amazon_search(keyword)       → list of raw product dicts
  scrape_amazon_product(asin)         → single product raw dict
  scrape_flipkart_search(keyword)     → list of raw product dicts
  scrape_flipkart_product(product_id) → single product raw dict
"""

import httpx
import asyncio
from typing import Optional
from config.settings import settings
from config.constants import Platform, SCRAPER_MAX_RETRIES, SCRAPER_RETRY_DELAY_SEC, SCRAPER_TIMEOUT_SEC
from logs.logger import get_logger

logger = get_logger(__name__)

# Bright Data Web Unlocker endpoint
UNLOCKER_URL = "https://api.brightdata.com/request"

# Headers sent with every Bright Data request
BD_HEADERS = {
    "Content-Type":  "application/json",
    "Authorization": f"Bearer {settings.BRIGHTDATA_API_KEY}",
}


async def _make_request(payload: dict, attempt: int = 1) -> Optional[str]:
    """
    Internal: sends one request to Bright Data Web Unlocker.
    Retries up to SCRAPER_MAX_RETRIES on network error or 5xx.
    Returns raw HTML string or None on failure.
    """
    try:
        # ADDED: follow_redirects=True so we don't get stuck on 187-byte redirect pages
        async with httpx.AsyncClient(timeout=SCRAPER_TIMEOUT_SEC, follow_redirects=True) as client:
            response = await client.post(
                UNLOCKER_URL,
                headers=BD_HEADERS,
                json=payload,
            )

            if response.status_code == 200:
                return response.text

            # Retriable errors
            if response.status_code in (429, 500, 502, 503, 504):
                if attempt < SCRAPER_MAX_RETRIES:
                    wait = SCRAPER_RETRY_DELAY_SEC * attempt
                    logger.warning(
                        f"Bright Data returned {response.status_code}, "
                        f"retrying in {wait}s (attempt {attempt}/{SCRAPER_MAX_RETRIES})"
                    )
                    await asyncio.sleep(wait)
                    return await _make_request(payload, attempt + 1)

            logger.error(f"Bright Data error {response.status_code}: {response.text[:200]}")
            return None

    except httpx.TimeoutException:
        if attempt < SCRAPER_MAX_RETRIES:
            logger.warning(f"Bright Data timeout, retrying (attempt {attempt})")
            await asyncio.sleep(SCRAPER_RETRY_DELAY_SEC * attempt)
            return await _make_request(payload, attempt + 1)
        logger.error("Bright Data request timed out after all retries")
        return None

    except Exception as e:
        logger.error(f"Bright Data request failed: {e}")
        return None


# ── Amazon ────────────────────────────────────────────────────────────────

async def scrape_amazon_search(keyword: str, page: int = 1) -> Optional[str]:
    """
    Scrapes Amazon.in search results page for a keyword.
    Returns raw HTML. Parser extracts product list from this.
    """
    url = f"https://www.amazon.in/s?k={keyword.replace(' ', '+')}&page={page}"
    logger.info(f"Scraping Amazon search: '{keyword}' page {page}")

    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_AMAZON,
        "url":     url,
        "format":  "raw",
        "country": "IN",
    }
    return await _make_request(payload)


async def scrape_amazon_product(asin: str) -> Optional[str]:
    """
    Scrapes a single Amazon.in product page by ASIN.
    Returns raw HTML. Parser extracts full ProductDetail from this.
    """
    url = f"https://www.amazon.in/dp/{asin}"
    logger.info(f"Scraping Amazon product: {asin}")

    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_AMAZON,
        "url":     url,
        "format":  "raw",
        "country": "IN",
    }
    return await _make_request(payload)


async def scrape_amazon_reviews(asin: str, page: int = 1) -> Optional[str]:
    """
    Scrapes Amazon.in reviews page for an ASIN.
    Used to extract colour/variant popularity from review filters.
    """
    url = f"https://www.amazon.in/product-reviews/{asin}?pageNumber={page}"
    logger.info(f"Scraping Amazon reviews: {asin} page {page}")

    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_AMAZON,
        "url":     url,
        "format":  "raw",
        "country": "IN",
    }
    return await _make_request(payload)


async def scrape_amazon_bsr(category_url: str) -> Optional[str]:
    """
    Scrapes Amazon.in Best Sellers page for a category.
    Used by BSR refresh worker.
    """
    logger.info(f"Scraping Amazon BSR: {category_url}")
    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_AMAZON,
        "url":     category_url,
        "format":  "raw",
        "country": "IN",
    }
    return await _make_request(payload)


# ── Flipkart ──────────────────────────────────────────────────────────────

async def scrape_flipkart_search(keyword: str, page: int = 1) -> Optional[str]:
    """
    Scrapes Flipkart search results for a keyword.
    """
    # THE FIX: If page is 1, NEVER send &page=1. Flipkart throws a tiny redirect/bot page.
    formatted_kw = keyword.replace(' ', '%20')
    if page == 1:
        url = f"https://www.flipkart.com/search?q={formatted_kw}"
    else:
        url = f"https://www.flipkart.com/search?q={formatted_kw}&page={page}"
        
    logger.info(f"Scraping Flipkart search: '{keyword}' page {page}")

    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_AMAZON,
        "url":     url,
        "format":  "raw",
        "country": "IN"
        # REMOVED custom headers. Bright Data handles User-Agents automatically.
    }
    
    html = await _make_request(payload)
    
    # THE TRAP: If it returns 187 bytes again, this will print exactly what it says in the logs.
    if html and len(html) < 500:
        logger.error(f"🚨 SUSPICIOUSLY SMALL HTML ({len(html)} bytes). Response says: {html}")
        
    return html


async def scrape_flipkart_product(asin: str) -> Optional[str]:
    """
    Scrapes a single Flipkart product page.
    """
    url = f"https://www.flipkart.com/p/item?pid={asin}"
    logger.info(f"Scraping Flipkart product: {asin}")
    
    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_AMAZON,
        "url":     url,
        "format":  "raw",
        "country": "IN"
    }
    
    html = await _make_request(payload)
    
    if html and len(html) < 500:
        logger.error(f"🚨 SUSPICIOUSLY SMALL HTML ({len(html)} bytes). Response says: {html}")
        
    return html