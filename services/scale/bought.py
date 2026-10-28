"""
services/scale/bought.py
One authentic sales figure for the tracker: Amazon's own "X+ bought in past month" from the listing.
Saved on every refresh (record_refresh), read by the intelligence-preview routes. Never raises.
"""
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional

from database import get_service_client

logger = logging.getLogger(__name__)
MAX_AGE_DAYS = 10          # an older figure is hidden rather than shown as current


def save_bought(m: str, asin: str, product: Optional[dict]) -> None:
    try:
        b = (product or {}).get("bought_past_month")
        if not b:
            return                                  # keep the last known figure; Amazon hides it on some days
        get_service_client().table("competitor_bought_latest").upsert(
            {"marketplace": m, "asin": asin, "bought": int(b), "captured_at": datetime.now(timezone.utc).isoformat()},
            on_conflict="marketplace,asin").execute()
    except Exception as e:
        logger.warning(f"[scale] save_bought failed {m}/{asin}: {e}")


def get_bought(m: str, asin: str) -> Optional[int]:
    try:
        r = (get_service_client().table("competitor_bought_latest").select("bought,captured_at")
             .eq("marketplace", m).eq("asin", asin).limit(1).execute().data)
        if not r:
            return None
        ts = datetime.fromisoformat(str(r[0]["captured_at"]).replace("Z", "+00:00"))
        if datetime.now(timezone.utc) - ts > timedelta(days=MAX_AGE_DAYS):
            return None
        return int(r[0]["bought"])
    except Exception as e:
        logger.warning(f"[scale] get_bought failed {m}/{asin}: {e}")
        return None