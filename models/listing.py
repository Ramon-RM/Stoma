"""
models/listing.py
------------------
Pydantic models for the AI Listing Optimizer (Pro + Scale plans only).
"""

from pydantic import BaseModel, Field
from typing import Optional
from config.constants import Platform


class ListingOptimizeRequest(BaseModel):
    """POST /listing-optimizer/optimize"""
    asin: str = Field(..., min_length=5, max_length=20)
    platform: Platform = Platform.AMAZON


class OptimizedBullet(BaseModel):
    tag: str        # persuasion angle, e.g. "Core Benefit", "Trust Builder", "Urgency"
    headline: str   # short punchy lead-in, e.g. "BUILT TO OUTLAST —"
    body: str       # the rest of the bullet copy


class FAQItem(BaseModel):
    question: str
    answer: str


class BrandStoryBlock(BaseModel):
    headline: str
    body: str


class ListingHealthScore(BaseModel):
    before: int
    after: int
    reasoning: str


class ListingOptimizeResponse(BaseModel):
    """Returned by POST /listing-optimizer/optimize"""
    asin: str
    platform: Platform
    product_title: str
    product_image: Optional[str] = None
    product_price: Optional[float] = None
    product_brand: Optional[str] = None
    platform_url: str

    optimized_title: str
    title_reasoning: str
    keywords_highlighted: list[str] = []

    bullets: list[OptimizedBullet] = []
    brand_story: BrandStoryBlock
    faqs: list[FAQItem] = []

    health_score: ListingHealthScore
    aha_summary: str

    credits_used: int