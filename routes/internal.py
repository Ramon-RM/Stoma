"""
routes/internal.py   (REPLACES the existing file)
------------------------------------------------------------------------------
Endpoints for cron-job.org, protected by the shared X-Internal-Secret header.

Every job now runs in the BACKGROUND and returns immediately. cron-job.org gives
up after ~30s, and a long scrape loop used to be at the mercy of that timeout.
Each run is logged to internal_job_runs, so "is it running?" has an answer:
  GET /internal/job-status

  POST /internal/refresh-snapshots          India: re-scrape every tracked ASIN   (daily)
  POST /internal/refresh-global-snapshots   US/UK: same                           (every 6h)
  POST /internal/scale-nightly              keyword searches + rank alerts + trend rules + morning digests    (daily, ~1h AFTER the refreshes)
  POST /internal/scale-backfill             one-off: build daily metrics from existing snapshots
"""
import asyncio
from typing import Optional

from fastapi import APIRouter, HTTPException, Header

from config.database import get_service_client
from config.settings import settings
from logs.logger import get_logger
from services.competitor.tracker import refresh_all_tracked_products
from services.scale.common import MARKETS, log_job_run, utcnow
from services.scale.groups import run_all_serp
from services.scale.listing import backfill_daily_metrics
from services.scale.rules import run_all_rules
from services.scale.watchtower import send_digests
from workers.global_bestseller_refresh import run_global_bestseller_refresh

logger = get_logger(__name__)
router = APIRouter(prefix="/internal", tags=["internal"])

_running: set[str] = set()
_tasks: set = set()


def _auth(secret: Optional[str]) -> None:
    if not settings.INTERNAL_CRON_SECRET or secret != settings.INTERNAL_CRON_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")


def _launch(job: str, factory) -> dict:
    if job in _running:
        return {"status": "already_running", "job": job}

    async def runner():
        _running.add(job)
        started = utcnow()
        try:
            summary = await factory()
            log_job_run(job, "ok", started, summary if isinstance(summary, dict) else {"result": str(summary)})
            logger.info(f"[job] {job} finished: {summary}")
        except Exception as e:
            logger.error(f"[job] {job} FAILED: {e}")
            log_job_run(job, "error", started, {"error": str(e)})
        finally:
            _running.discard(job)

    task = asyncio.create_task(runner())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"status": "started", "job": job}


@router.post("/refresh-snapshots")
async def refresh_snapshots(x_internal_secret: Optional[str] = Header(default=None)):
    _auth(x_internal_secret)
    return _launch("refresh_snapshots_in", refresh_all_tracked_products)


@router.post("/refresh-global-snapshots")
async def refresh_global_snapshots(x_internal_secret: Optional[str] = Header(default=None)):
    _auth(x_internal_secret)
    return _launch("refresh_snapshots_global", run_global_bestseller_refresh)


@router.post("/scale-nightly")
async def scale_nightly(x_internal_secret: Optional[str] = Header(default=None)):
    _auth(x_internal_secret)

    async def job():
        serp = await run_all_serp()
        rules = await run_all_rules()
        digests = await send_digests()          # morning email for users who turned it on
        return {"serp": serp, "rules": rules, "digests": digests}

    return _launch("scale_nightly", job)


@router.post("/scale-backfill")
async def scale_backfill(x_internal_secret: Optional[str] = Header(default=None)):
    _auth(x_internal_secret)

    async def job():
        return {m: await asyncio.to_thread(backfill_daily_metrics, m) for m in MARKETS}

    return _launch("scale_backfill", job)


@router.get("/job-status")
def job_status(x_internal_secret: Optional[str] = Header(default=None)):
    """Last 20 runs. If refresh_snapshots_in has no recent 'ok' row, the India cron isn't firing."""
    _auth(x_internal_secret)
    rows = (get_service_client().table("internal_job_runs").select("job,status,started_at,finished_at,summary")
            .order("finished_at", desc=True).limit(20).execute().data or [])
    return {"running": sorted(_running), "recent": rows}