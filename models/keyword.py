"""
models/keyword.py
------------------
Pydantic models for Keyword Research (Phase 2).
"""

from pydantic import BaseModel, Field
from typing import Optional
from config.constants import Platform


class KeywordSearchRequest(BaseModel):
    seed_keyword: str = Field(..., min_length=2, max_length=100)
    platform: Platform = Platform.AMAZON


class KeywordMetrics(BaseModel):
    keyword: str
    word_count: int
    estimated_search_volume: int
    competition_level: str
    matching_products: int
    avg_price: Optional[float] = None
    avg_opportunity_score: Optional[float] = None
    revenue_pool: Optional[float] = None      # sum of est. monthly revenue of matching cached products
    avg_reviews: Optional[int] = None         # avg review count of matching cached products


class KeywordSearchResponse(BaseModel):
    seed_keyword: str
    source: str                          # "seed" | "asin"
    platform: Platform
    product_title: Optional[str] = None  # populated when source == "asin"
    keywords: list[KeywordMetrics]
    credits_used: int