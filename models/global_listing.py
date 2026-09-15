"""
models/global_listing.py
------------------------------------------------------------------------------
NEW FILE. models/listing.py is not touched.

Marketplace-aware counterpart to ListingOptimizeResponse. Reuses
OptimizedBullet, FAQItem, BrandStoryBlock, ListingHealthScore directly from
models/listing.py — those are generic shapes with nothing India-specific
baked in (no currency, no platform assumptions), so there's no reason to
duplicate them. Only the top-level response needed a new `marketplace`
field in place of `platform`.
"""

from typing import Optional
from pydantic import BaseModel
from config.global_constants import Marketplace
from models.listing import OptimizedBullet, FAQItem, BrandStoryBlock, ListingHealthScore


class GlobalListingOptimizeResponse(BaseModel):
    asin: str
    marketplace: Marketplace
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