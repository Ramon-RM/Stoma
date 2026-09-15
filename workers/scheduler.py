"""
workers/scheduler.py
------------------------
Central APScheduler setup. Registers every background job the app runs.
Started once from main.py on app startup, stopped on shutdown.

Jobs registered:
  - Daily bestseller refresh   → workers/bestseller_refresh.py
  - Daily credit reset         → workers/credit_reset.py
  - Alert checker              → workers/alert_checker.py
  - BSR refresh (product cache)→ workers/bsr_refresh.py
"""

import asyncio
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from workers.global_bestseller_refresh import run_global_bestseller_refresh
from config.constants import BSR_REFRESH_INTERVAL_HOURS

from workers.bestseller_refresh import run_daily_bestseller_refresh
from workers.credit_reset import run_credit_reset
from workers.alert_checker import run_alert_check
from workers.bsr_refresh import run_bsr_refresh

from logs.logger import get_logger

logger = get_logger(__name__)

scheduler = AsyncIOScheduler(timezone="Asia/Kolkata")


def _wrap(coro_func, job_name: str):
    """Wraps an async worker function with logging + error isolation so one
    job failing never crashes the scheduler or blocks other jobs."""
    async def _runner():
        logger.info(f"Scheduler: starting job '{job_name}'")
        try:
            result = await coro_func()
            logger.info(f"Scheduler: job '{job_name}' completed — {result}")
        except Exception as e:
            logger.error(f"Scheduler: job '{job_name}' failed: {e}")
    return _runner


def start_scheduler() -> None:
    """Call once from main.py on app startup."""

    # Daily bestseller refresh — 3:00 AM IST, before sellers start their day
    scheduler.add_job(
        _wrap(run_daily_bestseller_refresh, "bestseller_daily_refresh"),
        trigger=CronTrigger(hour=3, minute=0),
        id="bestseller_daily_refresh",
        misfire_grace_time=3600,
        replace_existing=True,
    )

    # Daily credit reset — midnight IST, matches ALERT_CHECK_HOUR pattern
    scheduler.add_job(
        _wrap(run_credit_reset, "credit_reset"),
        trigger=CronTrigger(hour=0, minute=0),
        id="credit_reset",
        misfire_grace_time=3600,
        replace_existing=True,
    )

    # Alert checker — every 6 hours, matches BSR_REFRESH_INTERVAL_HOURS
    scheduler.add_job(
        _wrap(run_alert_check, "alert_checker"),
        trigger=CronTrigger(hour="*/6", minute=0),
        id="alert_checker",
        misfire_grace_time=1800,
        replace_existing=True,
    )

    # Product cache BSR refresh — every 6 hours
    scheduler.add_job(
        _wrap(run_bsr_refresh, "bsr_refresh"),
        trigger=CronTrigger(hour="*/6", minute=30),
        id="bsr_refresh",
        misfire_grace_time=1800,
        replace_existing=True,
    )

    scheduler.add_job(
    run_global_bestseller_refresh,
    "interval",
    hours=BSR_REFRESH_INTERVAL_HOURS,
    id="global_bestseller_refresh",
    misfire_grace_time=3600,   # match whatever grace time your other jobs use
)

    scheduler.start()
    logger.info("Scheduler started with 4 jobs registered")


def stop_scheduler() -> None:
    """Call once from main.py on app shutdown."""
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped")