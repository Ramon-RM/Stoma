import httpx
from typing import Optional
from config.settings import settings
from logs.logger import get_logger

logger = get_logger(__name__)

# ScraperAPI base URL
SCRAPER_API_URL = "http://api.scraperapi.com/"

async def _make_request(url: str) -> Optional[str]:
    """
    Sends a request through ScraperAPI.
    Handles anti-bot bypass and proxy rotation automatically.
    """
    params = {
        "api_key": settings.SCRAPERAPI_API_KEY,
        "url": url,
        "render": "true", # Enables JS rendering for dynamic content
    }
    
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.get(SCRAPER_API_URL, params=params)
            
            if response.status_code == 200:
                return response.text
            
            logger.error(f"ScraperAPI error {response.status_code}: {response.text}")
            return None
            
    except Exception as e:
        logger.error(f"ScraperAPI request failed: {e}")
        return None

# ── Amazon ────────────────────────────────────────────────────────────────

async def scrape_amazon_search(keyword: str, page: int = 1) -> Optional[str]:
    url = f"https://www.amazon.in/s?k={keyword.replace(' ', '+')}&page={page}"
    return await _make_request(url)

async def scrape_amazon_product(asin: str) -> Optional[str]:
    url = f"https://www.amazon.in/dp/{asin}"
    return await _make_request(url)

async def scrape_amazon_reviews(asin: str, page: int = 1) -> Optional[str]:
    url = f"https://www.amazon.in/product-reviews/{asin}?pageNumber={page}"
    return await _make_request(url)

async def scrape_amazon_bsr(category_url: str) -> Optional[str]:
    return await _make_request(category_url)

# ── Flipkart ──────────────────────────────────────────────────────────────

async def scrape_flipkart_search(keyword: str, page: int = 1) -> Optional[str]:
    formatted_kw = keyword.replace(' ', '%20')
    url = f"https://www.flipkart.com/search?q={formatted_kw}&page={page}"
    return await _make_request(url)

async def scrape_flipkart_product(asin: str) -> Optional[str]:
    url = f"https://www.flipkart.com/p/item?pid={asin}"
    return await _make_request(url)

async def scrape_flipkart_reviews(product_url: str) -> Optional[str]:
    reviews_url = product_url.replace("/p/", "/product-reviews/") if "/p/" in product_url else product_url
    return await _make_request(reviews_url)