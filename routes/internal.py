"""
routes/internal.py
--------------------
Endpoints meant to be called by automation (cron-job.org), not by logged-in
users — protected by a shared secret instead of a user JWT.

Endpoints:
  POST /internal/refresh-snapshots         → India: re-scrapes every tracked ASIN
  POST /internal/refresh-global-snapshots  → US/UK: same, for the global watchlist
"""

from fastapi import APIRouter, HTTPException, Header
from typing import Optional
from config.settings import settings
from services.competitor.tracker import refresh_all_tracked_products
from workers.global_bestseller_refresh import run_global_bestseller_refresh   
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/internal", tags=["internal"])


@router.post("/refresh-snapshots")
async def refresh_snapshots(x_internal_secret: Optional[str] = Header(default=None)):
    """
    Triggered once a day by cron-job.org. Not reachable without the shared
    secret — never expose this URL or secret publicly.
    """
    if not settings.INTERNAL_CRON_SECRET or x_internal_secret != settings.INTERNAL_CRON_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")

    result = await refresh_all_tracked_products()
    logger.info(f"Internal refresh triggered: {result}")
    return result


@router.post("/refresh-global-snapshots")
async def refresh_global_snapshots(x_internal_secret: Optional[str] = Header(default=None)):
    """
    Same pattern and same shared secret as /internal/refresh-snapshots, but
    for the US/UK watchlist. Point a SEPARATE cron-job.org job at this URL
    — every 6 hours matches BSR_REFRESH_INTERVAL_HOURS.
    """
    if not settings.INTERNAL_CRON_SECRET or x_internal_secret != settings.INTERNAL_CRON_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")

    result = await run_global_bestseller_refresh()
    logger.info(f"Internal global refresh triggered: {result}")
    return result