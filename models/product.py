"""
models/product.py
-----------------
Pydantic models for product finder. Updated with monthly sales/revenue estimates.
"""

from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime
from config.constants import Platform


class ProductSearchRequest(BaseModel):
    keyword: str = Field(..., min_length=2, max_length=200)
    platform: Platform = Platform.AMAZON
    category: Optional[str] = None
    min_price: Optional[float] = None
    max_price: Optional[float] = None
    min_rating: Optional[float] = None
    page: int = Field(default=1, ge=1)


class PriceHistory(BaseModel):
    date: datetime
    price: float
    platform: Platform


class BSRHistory(BaseModel):
    date: datetime
    bsr: int
    category: str


class VariantData(BaseModel):
    name: str
    asin: Optional[str] = None
    price: Optional[float] = None
    rating: Optional[float] = None
    review_count: Optional[int] = None
    in_stock: bool = True


class BestSellerColor(BaseModel):
    color: str
    review_count: int
    rating: float
    percentage_of_total_reviews: float
    asin: Optional[str] = None


class SellerInfo(BaseModel):
    seller_name: str
    seller_id: Optional[str] = None
    price: float
    fulfilled_by: str
    rating: Optional[float] = None
    ships_from: Optional[str] = None


class ReviewSummary(BaseModel):
    total_reviews: int
    average_rating: float
    rating_breakdown: dict[str, int] = {}
    reviews_last_30_days: Optional[int] = None
    common_complaints: list[str] = []
    common_praises: list[str] = []


class ProductResult(BaseModel):
    """One product card in search results."""
    asin: str
    platform: Platform
    title: str
    brand: Optional[str] = None
    image_url: Optional[str] = None
    price: float
    original_price: Optional[float] = None
    discount_percent: Optional[float] = None
    rating: float
    review_count: int
    bsr: Optional[int] = None
    bsr_category: Optional[str] = None
    seller_count: Optional[int] = None
    in_stock: bool = True
    platform_url: str
    opportunity_score: Optional[float] = None
    competition_level: Optional[str] = None
    # NEW — powered by sales_estimator.py
    estimated_monthly_revenue: Optional[float] = None
    estimated_monthly_sales: Optional[int] = None
    # NEW — Jungle-Scout-style columns, filled by services/product/enrich.py.
    # None means "we don't have it", never "zero".
    enriched: bool = False                    # True once the product page has been read (rank known)
    category_label: Optional[str] = None
    seller_type: Optional[str] = None         # "AMZ" | "FBA" | "FBM"
    net_per_unit: Optional[float] = None      # price - tax - referral - est. FBA fee, before product cost
    sales_low: Optional[int] = None           # monthly units. Equal to sales_high for Amazon's own figure
    sales_high: Optional[int] = None
    sales_source: Optional[str] = None        # "amazon" | "estimate"
    sales_note: Optional[str] = None


class ProductDetail(BaseModel):
    """Full product deep-dive."""
    asin: str
    platform: Platform
    title: str
    brand: Optional[str] = None
    category: Optional[str] = None
    subcategory: Optional[str] = None
    platform_url: str
    image_url: Optional[str] = None
    image_urls: list[str] = []
    price: float
    original_price: Optional[float] = None
    discount_percent: Optional[float] = None
    price_history: list[PriceHistory] = []
    bsr: Optional[int] = None
    bsr_category: Optional[str] = None
    bsr_history: list[BSRHistory] = []
    reviews: ReviewSummary
    variants: list[VariantData] = []
    best_seller_colors: list[BestSellerColor] = []
    sellers: list[SellerInfo] = []
    seller_count: Optional[int] = None
    fulfilled_by_platform: bool = False
    bullet_points: list[str] = []
    description: Optional[str] = None
    has_a_plus_content: bool = False
    has_video: bool = False
    keyword_count_in_title: Optional[int] = None
    in_stock: bool = True
    stock_estimate: Optional[str] = None
    date_first_available: Optional[datetime] = None
    last_scraped_at: datetime
    opportunity_score: Optional[float] = None
    competition_level: Optional[str] = None
    estimated_monthly_revenue: Optional[float] = None
    estimated_monthly_sales: Optional[int] = None


class TrendingProduct(BaseModel):
    asin: str
    platform: Platform
    title: str
    image_url: Optional[str] = None
    price: float
    bsr_current: int
    bsr_yesterday: int
    bsr_change: int
    bsr_change_percent: float
    rating: float
    review_count: int
    opportunity_score: Optional[float] = None
    estimated_monthly_revenue: Optional[float] = None


class MarketOverview(BaseModel):
    keyword: str
    platform: Platform
    total_results: int
    avg_price: float
    avg_rating: float
    avg_review_count: float
    avg_bsr: Optional[float] = None
    price_range_min: float
    price_range_max: float
    top_brands: list[str] = []
    competition_summary: str
    market_opportunity_score: float
    # NEW fields for dashboard summary row
    est_search_volume: int = 0
    avg_monthly_revenue: float = 0.0


class EnrichRequest(BaseModel):
    asins: list[str] = Field(..., min_length=1, max_length=20)


class EnrichedItem(BaseModel):
    asin: str
    enriched: bool = False
    brand: Optional[str] = None
    category_label: Optional[str] = None
    bsr: Optional[int] = None
    seller_count: Optional[int] = None
    seller_type: Optional[str] = None
    net_per_unit: Optional[float] = None
    sales_low: Optional[int] = None
    sales_high: Optional[int] = None
    sales_source: Optional[str] = None
    sales_note: Optional[str] = None
    opportunity_score: Optional[float] = None
    competition_level: Optional[str] = None


class EnrichResponse(BaseModel):
    items: list[EnrichedItem]
    scraped: int = 0


class ProductSearchResponse(BaseModel):
    market_overview: MarketOverview
    products: list[ProductResult]
    page: int
    total_pages: int
    credits_used: int