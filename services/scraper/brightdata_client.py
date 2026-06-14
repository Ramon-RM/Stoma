"""
services/scraper/brightdata_client.py
--------------------------------------
Single wrapper for all Bright Data API calls.
Every scrape in the app goes through here — Amazon and Flipkart.
"""

import httpx
import asyncio
from typing import Optional
from config.settings import settings
from config.constants import SCRAPER_MAX_RETRIES, SCRAPER_RETRY_DELAY_SEC, SCRAPER_TIMEOUT_SEC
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
    Internal: sends request to Bright Data Web Unlocker.
    Retries on network errors or 5xx status codes.
    """
    try:
        async with httpx.AsyncClient(timeout=SCRAPER_TIMEOUT_SEC, follow_redirects=True) as client:
            response = await client.post(
                UNLOCKER_URL,
                headers=BD_HEADERS,
                json=payload,
            )

        if response.status_code == 200:
            return response.text

        # Handle retriable errors
        if response.status_code in (429, 500, 502, 503, 504) and attempt < SCRAPER_MAX_RETRIES:
            wait = SCRAPER_RETRY_DELAY_SEC * attempt
            logger.warning(f"Bright Data {response.status_code}, retrying in {wait}s ({attempt}/{SCRAPER_MAX_RETRIES})")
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
    url = f"https://www.amazon.in/s?k={keyword.replace(' ', '+')}&page={page}"
    logger.info(f"Scraping Amazon search: '{keyword}' page {page}")
    return await _make_request({"zone": settings.BRIGHTDATA_ZONE_AMAZON, "url": url, "format": "raw", "country": "IN"})


async def scrape_amazon_product(asin: str) -> Optional[str]:
    url = f"https://www.amazon.in/dp/{asin}"
    logger.info(f"Scraping Amazon product: {asin}")
    return await _make_request({"zone": settings.BRIGHTDATA_ZONE_AMAZON, "url": url, "format": "raw", "country": "IN"})


async def scrape_amazon_reviews(asin: str, page: int = 1) -> Optional[str]:
    url = f"https://www.amazon.in/product-reviews/{asin}?pageNumber={page}"
    logger.info(f"Scraping Amazon reviews: {asin} page {page}")
    return await _make_request({"zone": settings.BRIGHTDATA_ZONE_AMAZON, "url": url, "format": "raw", "country": "IN"})


async def scrape_amazon_bsr(category_url: str) -> Optional[str]:
    logger.info(f"Scraping Amazon BSR: {category_url}")
    return await _make_request({"zone": settings.BRIGHTDATA_ZONE_AMAZON, "url": category_url, "format": "raw", "country": "IN"})


# ── Flipkart ──────────────────────────────────────────────────────────────

async def scrape_flipkart_search(keyword: str, page: int = 1) -> Optional[str]:
    formatted_kw = keyword.replace(' ', '%20')
    url = f"https://www.flipkart.com/search?q={formatted_kw}&page={page}"
    logger.info(f"Scraping Flipkart search: '{keyword}' page {page}")

    html = await _make_request({"zone": settings.BRIGHTDATA_ZONE_FLIPKART, "url": url, "format": "raw", "country": "IN"})
    
    if html and len(html) < 500:
        logger.error(f"🚨 BRIGHTDATA REJECTION LOG: {html}")
    return html


async def scrape_flipkart_product(asin: str) -> Optional[str]:
    url = f"https://www.flipkart.com/p/item?pid={asin}"
    logger.info(f"Scraping Flipkart product: {asin}")
    
    html = await _make_request({"zone": settings.BRIGHTDATA_ZONE_FLIPKART, "url": url, "format": "raw", "country": "IN"})
    
    if html and len(html) < 500:
        logger.error(f"🚨 BRIGHTDATA REJECTION LOG: {html}")
    return html


async def scrape_flipkart_reviews(product_url: str) -> Optional[str]:
    reviews_url = product_url.replace("/p/", "/product-reviews/") if "/p/" in product_url else product_url
    logger.info(f"Scraping Flipkart reviews: {reviews_url[:80]}")

    html = await _make_request({"zone": settings.BRIGHTDATA_ZONE_FLIPKART, "url": reviews_url, "format": "raw", "country": "IN"})
    
    if html and len(html) < 500:
        logger.error(f"🚨 BRIGHTDATA REJECTION LOG: {html}")
    return html