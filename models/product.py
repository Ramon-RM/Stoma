"""
models/product.py
-----------------
Pydantic models for product finder and research features.

ProductSearchRequest  → what the frontend sends when searching
ProductResult         → one product card in search results
ProductDetail         → full deep-dive on a single product
BestSellerColor       → most popular colour/variant for a product
TrendingProduct       → product moving fast in BSR right now
MarketOverview        → aggregate stats for a keyword/category
"""

from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime
from config.constants import Platform


# ── Request ────────────────────────────────────────────────────────────────

class ProductSearchRequest(BaseModel):
    """POST /products/search"""
    keyword: str = Field(..., min_length=2, max_length=200)
    platform: Platform = Platform.AMAZON
    category: Optional[str] = None       # filter by category slug
    min_price: Optional[float] = None    # INR
    max_price: Optional[float] = None    # INR
    min_rating: Optional[float] = None   # 0.0 - 5.0
    page: int = Field(default=1, ge=1)


# ── Sub-models ─────────────────────────────────────────────────────────────

class PriceHistory(BaseModel):
    """One data point in a product's price history."""
    date: datetime
    price: float
    platform: Platform


class BSRHistory(BaseModel):
    """One data point in BSR history."""
    date: datetime
    bsr: int
    category: str


class VariantData(BaseModel):
    """A single product variant (size, colour, pack size, etc.)"""
    name: str                            # e.g. "Red", "XL", "Pack of 3"
    asin: Optional[str] = None           # Amazon ASIN for this variant
    price: Optional[float] = None
    rating: Optional[float] = None
    review_count: Optional[int] = None
    in_stock: bool = True


class BestSellerColor(BaseModel):
    """
    Most popular colour / variant derived from review volume.
    Key insight for Indian sellers — colour preference varies heavily by region.
    """
    color: str
    review_count: int
    rating: float
    percentage_of_total_reviews: float   # e.g. 0.42 = this colour has 42% of all reviews
    asin: Optional[str] = None


class SellerInfo(BaseModel):
    """One seller offering this product."""
    seller_name: str
    seller_id: Optional[str] = None
    price: float
    fulfilled_by: str                    # "amazon", "flipkart", "seller"
    rating: Optional[float] = None
    ships_from: Optional[str] = None


class ReviewSummary(BaseModel):
    """Aggregated review data — no individual reviews stored."""
    total_reviews: int
    average_rating: float
    rating_breakdown: dict[str, int]     # {"5": 120, "4": 80, "3": 30, "2": 10, "1": 5}
    reviews_last_30_days: Optional[int] = None
    common_complaints: list[str] = []    # Phase 2 — AI extracted
    common_praises: list[str] = []       # Phase 2 — AI extracted


# ── Core response models ───────────────────────────────────────────────────

class ProductResult(BaseModel):
    """
    One product card shown in search results.
    Lean — only what's needed for the list view.
    Full detail fetched separately via /products/{asin}.
    """
    asin: str
    platform: Platform
    title: str
    brand: Optional[str] = None
    image_url: Optional[str] = None
    price: float                         # current selling price INR
    original_price: Optional[float] = None   # MRP / crossed-out price
    discount_percent: Optional[float] = None
    rating: float
    review_count: int
    bsr: Optional[int] = None            # Best Seller Rank in main category
    bsr_category: Optional[str] = None
    seller_count: Optional[int] = None
    in_stock: bool = True
    platform_url: str

    # Computed by Stoma's scorer — not from scrape
    opportunity_score: Optional[float] = None   # 0-100
    competition_level: Optional[str] = None     # "low" | "medium" | "high"
    estimated_monthly_revenue: Optional[float] = None   # INR, Phase 2


class ProductDetail(BaseModel):
    """
    Full product deep-dive. Everything Stoma can extract.
    Returned by GET /products/{asin}.
    """
    # Identity
    asin: str
    platform: Platform
    title: str
    brand: Optional[str] = None
    category: Optional[str] = None
    subcategory: Optional[str] = None
    platform_url: str

    # Visuals
    image_url: Optional[str] = None
    image_urls: list[str] = []

    # Pricing
    price: float
    original_price: Optional[float] = None
    discount_percent: Optional[float] = None
    price_history: list[PriceHistory] = []

    # Rank
    bsr: Optional[int] = None
    bsr_category: Optional[str] = None
    bsr_subcategory: Optional[int] = None
    bsr_history: list[BSRHistory] = []

    # Reviews
    reviews: ReviewSummary

    # Variants — THE key data point for Indian sellers
    variants: list[VariantData] = []
    best_seller_colors: list[BestSellerColor] = []   # sorted by review_count desc

    # Sellers
    sellers: list[SellerInfo] = []
    seller_count: int = 0
    fulfilled_by_platform: bool = False   # FBA or F-Assured

    # Listing quality
    bullet_points: list[str] = []
    description: Optional[str] = None
    has_a_plus_content: bool = False
    has_video: bool = False
    keyword_count_in_title: Optional[int] = None

    # Stock
    in_stock: bool = True
    stock_estimate: Optional[str] = None   # "Low stock", "In stock", etc.

    # Dates
    date_first_available: Optional[datetime] = None
    last_scraped_at: datetime

    # Stoma computed
    opportunity_score: Optional[float] = None
    competition_level: Optional[str] = None
    estimated_monthly_revenue: Optional[float] = None


class TrendingProduct(BaseModel):
    """Product with significant BSR improvement in last 24h."""
    asin: str
    platform: Platform
    title: str
    image_url: Optional[str] = None
    price: float
    bsr_current: int
    bsr_yesterday: int
    bsr_change: int                      # negative = improved rank
    bsr_change_percent: float
    rating: float
    review_count: int
    opportunity_score: Optional[float] = None


class MarketOverview(BaseModel):
    """
    Aggregate stats for a keyword search.
    Shown at the top of product search results.
    """
    keyword: str
    platform: Platform
    total_results: int
    avg_price: float
    avg_rating: float
    avg_review_count: float
    avg_bsr: Optional[float] = None
    price_range_min: float
    price_range_max: float
    top_brands: list[str] = []           # top 5 brands by result count
    competition_summary: str             # "low" | "medium" | "high"
    market_opportunity_score: float      # 0-100


class ProductSearchResponse(BaseModel):
    """Full response for POST /products/search"""
    market_overview: MarketOverview
    products: list[ProductResult]
    page: int
    total_pages: int
    credits_used: int