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

# ── Bright Data "Discover by best sellers url" — live, synchronous, pay-per-record ──
# Used by Trending Intelligence. Different from the Web Unlocker functions above —
# this hits Bright Data's Datasets API directly (not the /request proxy endpoint),
# because this specific scraper returns structured JSON in one synchronous call.

BESTSELLER_DISCOVER_URL = "https://api.brightdata.com/datasets/v3/scrape"
BESTSELLER_SNAPSHOT_URL = "https://api.brightdata.com/datasets/v3/snapshot"
BESTSELLER_SCRAPER_DATASET_ID = "gd_l7q7dkf244hwjntr0"
BESTSELLER_SCRAPE_TIMEOUT_SEC = 60   # was 30 — trigger call alone can be slow sometimes
BESTSELLER_POLL_MAX_ATTEMPTS = 18    # 18 x 10s = 3 min max wait
BESTSELLER_POLL_INTERVAL_SEC = 10


async def scrape_bestseller_dataset(category_url: str, limit: int = 60) -> Optional[list[dict]]:
    """
    Live pull from Bright Data's "Discover by best sellers url" scraper.
    This scraper is slow enough that Bright Data almost always returns 202
    (still processing) instead of the full result immediately. We handle
    both cases: 200 = data came back right away, 202 = poll the snapshot_id
    until ready.
    """
    headers = {
        "Authorization": f"Bearer {settings.BRIGHTDATA_API_KEY}",
        "Content-Type": "application/json",
    }
    params = {
        "dataset_id": BESTSELLER_SCRAPER_DATASET_ID,
        "notify": "false",
        "include_errors": "true",
        "type": "discover_new",
        "discover_by": "best_sellers_url",
    }
    body = {
        "input": [{"category_url": category_url, "zipcode": ""}],
        "limit_per_input": str(limit),
    }

    try:
        async with httpx.AsyncClient(timeout=BESTSELLER_SCRAPE_TIMEOUT_SEC) as client:
            res = await client.post(BESTSELLER_DISCOVER_URL, headers=headers, params=params, json=body)
            logger.info(f"Bestseller discover initial response: status={res.status_code} body={res.text[:300]}")

            if res.status_code == 200:
                # Rare fast-path — data came back immediately
                data = res.json()
                rows = data if isinstance(data, list) else data.get("results", [])
                return rows[:limit]

            if res.status_code == 202:
                snapshot_id = res.json().get("snapshot_id")
                if not snapshot_id:
                    logger.error("Bestseller discover returned 202 but no snapshot_id")
                    return None
                return await _poll_bestseller_snapshot(client, headers, snapshot_id, limit)

            logger.error(f"Bestseller discover failed {res.status_code}: {res.text[:300]}")
            return None

    except httpx.TimeoutException:
        logger.error(f"Bestseller discover trigger TIMED OUT for '{category_url}'")
        return None
    except Exception as e:
        logger.error(f"scrape_bestseller_dataset failed for '{category_url}': {type(e).__name__}: {str(e)}")
        return None


async def _poll_bestseller_snapshot(client: httpx.AsyncClient, headers: dict, snapshot_id: str, limit: int) -> Optional[list[dict]]:
    """Polls a snapshot until it's ready, up to BESTSELLER_POLL_MAX_ATTEMPTS times."""
    for attempt in range(1, BESTSELLER_POLL_MAX_ATTEMPTS + 1):
        await asyncio.sleep(BESTSELLER_POLL_INTERVAL_SEC)
        try:
            res = await client.get(f"{BESTSELLER_SNAPSHOT_URL}/{snapshot_id}", headers=headers, params={"format": "json"})
            logger.info(f"Snapshot poll {attempt}/{BESTSELLER_POLL_MAX_ATTEMPTS}: status={res.status_code}")

            if res.status_code == 200:
                data = res.json()
                if isinstance(data, list):
                    logger.info(f"Snapshot {snapshot_id} ready — {len(data)} rows")
                    return data[:limit]
                # Sometimes still-processing comes back as 200 with a status message
                if isinstance(data, dict) and data.get("status") in ("running", "building"):
                    continue
                return None

            if res.status_code == 202:
                continue  # still processing, keep polling

            logger.error(f"Snapshot poll failed {res.status_code}: {res.text[:200]}")
            return None

        except Exception as e:
            logger.warning(f"Snapshot poll attempt {attempt} error: {e}")
            continue

    logger.error(f"Snapshot {snapshot_id} never became ready after {BESTSELLER_POLL_MAX_ATTEMPTS} attempts")
    return None