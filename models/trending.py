"""
models/trending.py
--------------------
Pydantic models for Trending Intelligence — Scale plan only.
AI reads aggregated bestseller_snapshots data and answers natural-language
questions like "which category is going viral next month" or
"which colour of yoga mats is trending now".
"""

from pydantic import BaseModel, Field
from typing import Optional


class TrendingQueryRequest(BaseModel):
    question: str = Field(..., min_length=4, max_length=300)
    category: Optional[str] = None   # optional narrowing filter from UI chips


class TrendingProduct(BaseModel):
    asin: str
    title: str
    brand: Optional[str] = None
    category: str
    subcategory: Optional[str] = None
    color: Optional[str] = None
    price: Optional[float] = None
    rating: Optional[float] = None
    review_count: int = 0
    bsr_rank: Optional[int] = None
    rank_change: Optional[int] = None    # positive = climbing fast
    image_url: Optional[str] = None
    platform_url: Optional[str] = None
    why_trending: Optional[str] = None   # short AI-written reason for this specific pick


class TrendingQueryResponse(BaseModel):
    question: str
    answer: str                      # AI narrative — the actual "answer" to the question
    category_focus: Optional[str] = None
    subcategory_focus: Optional[str] = None
    products: list[TrendingProduct]  # always 5 (or fewer if data is thin)
    credits_used: int