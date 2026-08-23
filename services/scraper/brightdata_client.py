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


async def scrape_amazon_suggestions(keyword: str) -> Optional[str]:
    """
    Scrapes Amazon.in's autosuggest/completion endpoint for a keyword.
    Returns raw JSON/JSONP text — parsed by services/keyword/research.py.
    """
    url = f"https://completion.amazon.in/search/complete?search-alias=aps&client=amazon-search-ui&mkt=44571&q={keyword.replace(' ', '+')}"
    logger.info(f"Scraping Amazon suggestions: '{keyword}'")

    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_AMAZON,
        "url":     url,
        "format":  "raw",
        "country": "IN",
    }
    return await _make_request(payload)


# ── Flipkart ──────────────────────────────────────────────────────────────

async def scrape_flipkart_search(keyword: str, page: int = 1) -> Optional[str]:
    """
    Scrapes Flipkart search results for a keyword.
    """
    formatted_kw = keyword.replace(' ', '%20')
    if page == 1:
        url = f"https://www.flipkart.com/search?q={formatted_kw}"
    else:
        url = f"https://www.flipkart.com/search?q={formatted_kw}&page={page}"
        
    logger.info(f"Scraping Flipkart search: '{keyword}' page {page}")

    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_FLIPKART,
        "url":     url,
        "format":  "raw",
        "country": "IN",
    }
    
    # --- ADDED TRAP HERE ---
    html = await _make_request(payload)
    
    if html and len(html) < 500:
        logger.error(f"🚨 BRIGHTDATA REJECTION LOG: {html}")
        
    return html


async def scrape_flipkart_product(asin: str) -> Optional[str]:
    """
    Scrapes a single Flipkart product page.
    """
    url = f"https://www.flipkart.com/p/item?pid={asin}"
    logger.info(f"Scraping Flipkart product: {asin}")
    
    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_FLIPKART,
        "url":     url,
        "format":  "raw",
        "country": "IN",
    }
    
    # --- ADDED TRAP HERE ---
    html = await _make_request(payload)
    
    if html and len(html) < 500:
        logger.error(f"🚨 BRIGHTDATA REJECTION LOG: {html}")
        
    return html


async def scrape_flipkart_reviews(product_url: str) -> Optional[str]:
    """
    Scrapes Flipkart reviews for a product.
    """
    reviews_url = product_url.replace("/p/", "/product-reviews/") if "/p/" in product_url else product_url
    logger.info(f"Scraping Flipkart reviews: {reviews_url[:80]}")

    payload = {
        "zone":    settings.BRIGHTDATA_ZONE_FLIPKART,
        "url":     reviews_url,
        "format":  "raw",
        "country": "IN",
    }
    
    # --- ADDED TRAP HERE ---
    html = await _make_request(payload)
    
    if html and len(html) < 500:
        logger.error(f"🚨 BRIGHTDATA REJECTION LOG: {html}")
        
    return html

# ── Bright Data Datasets API — filtered/live pull, pay-per-record ──────────
# Used by Trending Intelligence: instead of buying the full 171M-row dataset,
# we trigger a FILTERED collection (by category + country) and only pay for
# the records actually returned.

DATASET_TRIGGER_URL = "https://api.brightdata.com/datasets/v3/trigger"
DATASET_PROGRESS_URL = "https://api.brightdata.com/datasets/v3/progress"
DATASET_SNAPSHOT_URL = "https://api.brightdata.com/datasets/v3/snapshot"


async def scrape_bestseller_dataset(category: str, limit: int = 100) -> Optional[list[dict]]:
    """
    Triggers a filtered pull from the Amazon Best Seller Products dataset,
    scoped to one category and India, capped at `limit` records to control cost.
    Polls until the snapshot is ready, then returns the parsed rows.
    Returns None on failure — caller must handle gracefully.
    """
    if not settings.BRIGHTDATA_BESTSELLER_DATASET_ID:
        logger.error("BRIGHTDATA_BESTSELLER_DATASET_ID not set")
        return None

    headers = {
        "Authorization": f"Bearer {settings.BRIGHTDATA_API_KEY}",
        "Content-Type": "application/json",
    }
    params = {
        "dataset_id": settings.BRIGHTDATA_BESTSELLER_DATASET_ID,
        "format": "json",
        "limit_per_input": str(limit),
    }
    body = [{"category": category, "country": "IN"}]

    try:
        async with httpx.AsyncClient(timeout=SCRAPER_TIMEOUT_SEC) as client:
            trigger_res = await client.post(DATASET_TRIGGER_URL, headers=headers, params=params, json=body)
            if trigger_res.status_code != 200:
                logger.error(f"Bestseller dataset trigger failed {trigger_res.status_code}: {trigger_res.text[:200]}")
                return None

            snapshot_id = trigger_res.json().get("snapshot_id")
            if not snapshot_id:
                logger.error("No snapshot_id returned from dataset trigger")
                return None

            # Poll progress — filtered pulls are usually fast (seconds to ~2 min)
            for attempt in range(24):
                await asyncio.sleep(5)
                prog_res = await client.get(f"{DATASET_PROGRESS_URL}/{snapshot_id}", headers=headers)
                if prog_res.status_code != 200:
                    continue
                status_val = prog_res.json().get("status")
                if status_val == "ready":
                    break
                if status_val == "failed":
                    logger.error(f"Bestseller snapshot {snapshot_id} failed")
                    return None
            else:
                logger.error(f"Bestseller snapshot {snapshot_id} timed out")
                return None

            snap_res = await client.get(
                f"{DATASET_SNAPSHOT_URL}/{snapshot_id}", headers=headers, params={"format": "json"}
            )
            if snap_res.status_code != 200:
                logger.error(f"Snapshot download failed {snap_res.status_code}")
                return None

            data = snap_res.json()
            return data if isinstance(data, list) else None

    except Exception as e:
        logger.error(f"scrape_bestseller_dataset failed for '{category}': {e}")
        return None