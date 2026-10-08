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
  POST /internal/daily-billing              ONE credit charge per user per day. Run BEFORE the two refresh jobs
  GET  /internal/diagnose?asin=&market=     step-by-step: does the scrape, parse and database write work for ONE asin?
  POST /internal/test-email?to=             sends a real test email and shows the provider's answer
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
from services.scale.billing import run_daily_billing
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


@router.post("/daily-billing")
async def daily_billing(x_internal_secret: Optional[str] = Header(default=None)):
    _auth(x_internal_secret)
    return _launch("daily_billing", run_daily_billing)


@router.get("/diagnose")
async def diagnose(asin: str, market: str = "IN", write: bool = False,
                   x_internal_secret: Optional[str] = Header(default=None)):
    """
    Walks ONE asin through the exact refresh path and reports where it breaks.
    write=true also tries the real snapshot insert (and deletes that row again) so a database
    error comes back as text instead of being swallowed. Uses 1 Bright Data request (~$0.0015).
    """
    _auth(x_internal_secret)
    market, asin = market.upper(), asin.upper().strip()
    if market not in MARKETS:
        raise HTTPException(400, "market must be IN, US or GB")
    from services.scale.common import q_for
    db = get_service_client()
    out: dict = {"asin": asin, "market": market}

    last = q_for("snap", market, "scraped_at").eq("asin", asin).order("scraped_at", desc=True).limit(1).execute().data
    out["last_snapshot_in_db"] = last[0]["scraped_at"] if last else None
    wl = q_for("watch", market, "last_updated,tracking_since").eq("asin", asin).order("last_updated", desc=True).limit(1).execute().data
    out["watchlist_last_updated"] = wl[0]["last_updated"] if wl else "NOT ON ANY WATCHLIST"
    jobs = (db.table("internal_job_runs").select("job,status,finished_at,summary").like("job", "refresh%")
            .order("finished_at", desc=True).limit(4).execute().data or [])
    out["recent_refresh_jobs"] = jobs or "no refresh job has ever been logged (cron may not be calling the endpoint)"

    try:
        if market == "IN":
            from services.scraper.brightdata_client import scrape_amazon_product
            from services.scraper.amazon_scraper import parse_product_page
            html = await scrape_amazon_product(asin)
            product = parse_product_page(html, asin) if html else None
        else:
            from services.scraper.global_brightdata_client import scrape_global_amazon_product
            from services.scraper.global_amazon_scraper import parse_product_page
            from config.global_constants import Marketplace
            html = await scrape_global_amazon_product(asin, Marketplace(market))
            product = parse_product_page(html, asin, Marketplace(market)) if html else None
    except Exception as e:
        out["stage_failed"] = f"scrape/parse crashed: {type(e).__name__}: {e}"
        return out

    low = (html or "")[:6000].lower()
    out["scrape"] = {"got_html": bool(html), "html_bytes": len(html or ""),
                     "looks_like_captcha_or_block": any(k in low for k in ("captcha", "robot check", "not a robot", "access denied"))}
    if not html:
        out["stage_failed"] = "scrape returned nothing: Bright Data error, zone/country issue, or timeout (check Render logs for 'Bright Data')"
        return out
    if not product:
        out["stage_failed"] = "page downloaded but could not be parsed (blocked page or changed layout)"
        return out
    out["parsed"] = {k: product.get(k) for k in ("title", "price", "price_source", "bsr", "bsr_category",
                                                  "rating", "review_count", "seller_count", "in_stock")}
    row = {"asin": asin, "price": product.get("price") or 0, "original_price": product.get("original_price"),
           "bsr": product.get("bsr"), "bsr_category": product.get("bsr_category"), "rating": product.get("rating") or 0,
           "review_count": product.get("review_count") or 0, "seller_count": product.get("seller_count") or 0,
           "in_stock": product.get("in_stock", True), "price_source": product.get("price_source")}
    row.update({"platform": "amazon"} if market == "IN" else {"marketplace": market})
    out["insert_payload_missing_required"] = [k for k in ("price", "rating", "review_count") if row.get(k) is None]
    if write:
        table = "competitor_snapshots" if market == "IN" else "global_competitor_snapshots"
        try:
            res = db.table(table).insert(row).execute()
            out["insert"] = "OK, the database accepts this snapshot (test row removed again)"
            if res.data:
                db.table(table).delete().eq("id", res.data[0]["id"]).execute()
        except Exception as e:
            out["insert"] = f"FAILED, this is what the refresh job hides: {e}"
    else:
        out["insert"] = "not tried (add &write=true)"
    return out


@router.post("/test-email")
async def test_email(to: str, x_internal_secret: Optional[str] = Header(default=None)):
    """Sends one real email with the configured key and sender, and returns what Resend answered."""
    _auth(x_internal_secret)
    key = getattr(settings, "RESEND_API_KEY", "")
    sender = getattr(settings, "ALERT_FROM_EMAIL", "")
    info = {"key_present": bool(key), "from": sender}
    if not key:
        info["problem"] = "RESEND_API_KEY is empty inside the app. Apply PATCHES.md patch 10 and redeploy."
        return info
    import httpx
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post("https://api.resend.com/emails", headers={"Authorization": f"Bearer {key}"},
                         json={"from": sender, "to": [to], "subject": "AppStoma test email",
                               "html": "<p>If you can read this, email alerts are working.</p>"})
    info["provider_status"], info["provider_answer"] = r.status_code, r.text[:300]
    return info


@router.get("/job-status")
def job_status(x_internal_secret: Optional[str] = Header(default=None)):
    """Last 20 runs. If refresh_snapshots_in has no recent 'ok' row, the India cron isn't firing."""
    _auth(x_internal_secret)
    rows = (get_service_client().table("internal_job_runs").select("job,status,started_at,finished_at,summary")
            .order("finished_at", desc=True).limit(20).execute().data or [])
    return {"running": sorted(_running), "recent": rows}