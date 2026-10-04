"""
models/competitor.py
--------------------
Pydantic models for competitor tracking feature.

CompetitorAddRequest   → add an ASIN to watchlist
WatchlistItem          → one tracked competitor in the list view
CompetitorSnapshot     → a point-in-time scrape of a competitor
AlertRule              → threshold a user sets (e.g. "alert if price drops 10%")
Alert                  → a triggered alert ready to show the user
CompetitorDetailResponse → full history + alerts for one tracked ASIN
"""

from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime
from config.constants import Platform


# ── Enums ──────────────────────────────────────────────────────────────────

from enum import Enum

class AlertType(str, Enum):
    PRICE_DROP       = "price_drop"
    PRICE_RISE       = "price_rise"
    BSR_IMPROVE      = "bsr_improve"      # rank number goes down = better
    BSR_DECLINE      = "bsr_decline"
    REVIEW_SPIKE     = "review_spike"     # reviews jumped fast (could be fake)
    RATING_DROP      = "rating_drop"
    OUT_OF_STOCK     = "out_of_stock"
    BACK_IN_STOCK    = "back_in_stock"
    NEW_SELLER       = "new_seller"       # new competitor entered listing
    SELLER_LEFT      = "seller_left"

class AlertSeverity(str, Enum):
    INFO    = "info"
    WARNING = "warning"
    URGENT  = "urgent"


# ── Requests ───────────────────────────────────────────────────────────────

class CompetitorAddRequest(BaseModel):
    """POST /competitor/track — add ASIN to user's watchlist."""
    asin: str = Field(..., min_length=5, max_length=20)
    platform: Platform = Platform.AMAZON
    nickname: Optional[str] = None       # user's own label, e.g. "Main rival"
    alert_on_price_change_pct: float = Field(default=5.0, ge=1.0, le=50.0)
    alert_on_bsr_change_pct: float   = Field(default=10.0, ge=1.0, le=100.0)
    alert_on_review_spike: bool = True
    alert_on_stock_change: bool = True


class CompetitorUpdateRequest(BaseModel):
    """PATCH /competitor/{asin} — update alert thresholds."""
    nickname: Optional[str] = None
    alert_on_price_change_pct: Optional[float] = Field(default=None, ge=1.0, le=50.0)
    alert_on_bsr_change_pct: Optional[float]   = Field(default=None, ge=1.0, le=100.0)
    alert_on_review_spike: Optional[bool] = None
    alert_on_stock_change: Optional[bool] = None


# ── Sub-models ─────────────────────────────────────────────────────────────

class CompetitorSnapshot(BaseModel):
    """
    One point-in-time scrape saved to DB.
    Workers create these every 6 hours for all tracked ASINs.
    """
    asin: str
    platform: Platform
    scraped_at: datetime

    # Core metrics
    price: float
    original_price: Optional[float] = None
    bsr: Optional[int] = None
    bsr_category: Optional[str] = None
    rating: float
    review_count: int
    seller_count: int
    in_stock: bool

    # Variant / colour data — captured each snapshot
    top_color: Optional[str] = None
    top_color_review_share: Optional[float] = None


class AlertRule(BaseModel):
    """The thresholds a user configured for an ASIN."""
    price_change_pct: float   # trigger if price moves by this %
    bsr_change_pct: float
    review_spike: bool
    stock_change: bool


class Alert(BaseModel):
    """A triggered alert — shown in dashboard and sent via notification."""
    id: str
    asin: str
    platform: Platform
    alert_type: AlertType
    severity: AlertSeverity
    message: str                         # human-readable, e.g. "Price dropped 12% to ₹499"
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    triggered_at: datetime
    is_read: bool = False


# ── Response models ────────────────────────────────────────────────────────

class WatchlistItem(BaseModel):
    """
    One row in the competitor watchlist.
    Lean — enough to render the list without a full history load.
    """
    asin: str
    platform: Platform
    title: str
    brand: Optional[str] = None
    image_url: Optional[str] = None
    nickname: Optional[str] = None

    # Latest snapshot values
    current_price: float
    current_bsr: Optional[int] = None
    current_rating: float
    current_review_count: int
    in_stock: bool

    # Changes since yesterday
    price_change_pct: Optional[float] = None    # negative = price dropped
    bsr_change_pct: Optional[float] = None      # negative = rank improved
    review_change: Optional[int] = None

    # Alert state
    unread_alerts: int = 0
    alert_rules: AlertRule

    # Meta
    tracking_since: datetime
    last_updated: datetime
    last_snapshot_at: Optional[datetime] = None


class CompetitorDetailResponse(BaseModel):
    """
    Full detail for one tracked ASIN.
    Returned by GET /competitor/{asin}
    """
    asin: str
    platform: Platform
    title: str
    brand: Optional[str] = None
    image_url: Optional[str] = None
    platform_url: str
    nickname: Optional[str] = None

    # Full snapshot history (up to 90 days)
    price_history: list[dict]       # [{date, price}, ...]
    bsr_history: list[dict]         # [{date, bsr}, ...]
    review_history: list[dict]      # [{date, count, rating}, ...]
    seller_history: list[dict]      # [{date, seller_count}, ...]

    # All triggered alerts (unread first)
    alerts: list[Alert]

    # Current alert rules
    alert_rules: AlertRule

    tracking_since: datetime
    last_updated: datetime


class WatchlistResponse(BaseModel):
    """GET /competitor/watchlist"""
    items: list[WatchlistItem]
    total: int
    slots_used: int
    slots_limit: int                 # from user's plan
    credits_used: int = 0            # 0 for watchlist reads


# ── Competitor Intelligence (Pro + Scale) ───────────────────────────────────

class CompetitorQuickStats(BaseModel):
    """Free, instant stats computed from snapshot history already on file."""
    asin: str
    estimated_monthly_sales: Optional[int] = None
    estimated_monthly_revenue: Optional[float] = None
    review_velocity: int                       # reviews gained over the tracked window
    price_volatility_pct: float                 # % swing between low and high over the window
    bsr_trend_pct: Optional[float] = None        # positive = improving, negative = declining
    vulnerability_score: int                    # 0-100, higher = more beatable right now
    window_days: int                             # how many days of snapshot history this covers
    snapshots_used: int = 0
    days_tracked: int = 0
    insufficient_history: bool = False


class AttackAction(BaseModel):
    title: str
    detail: str


class CompetitorBriefingResponse(BaseModel):
    """Paid AI attack briefing — POST /competitor/{asin}/intelligence-briefing"""
    asin: str
    platform: Platform
    title: str
    verdict: str            # one-line strategic verdict
    verdict_label: str      # "Attack Window Open" | "Stable Competitor" | "Hard to Dislodge"
    reasoning: str
    price_recommendation: str
    actions: list[AttackAction]
    weaknesses: list[AttackAction] = []   # ← ADD THIS LINE — 3-5 competitor listing weaknesses
    stats: CompetitorQuickStats
    credits_used: int