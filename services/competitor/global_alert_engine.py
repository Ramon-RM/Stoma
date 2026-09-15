"""
services/competitor/global_alert_engine.py
------------------------------------------------------------------------------
NEW FILE. services/competitor/alert_engine.py (India) is not touched.

Same detection/severity/message logic as India's alert_engine.py. Two real
differences: reads/writes global_* tables, and price messages use the
marketplace's real currency symbol instead of a hardcoded ₹.
"""

from datetime import datetime, timezone
from config.database import get_service_client
from config.global_constants import Marketplace, MARKETPLACE_CONFIG
from logs.logger import get_logger

logger = get_logger(__name__)


def check_and_create_alerts(
    asin: str,
    marketplace: Marketplace,
    old: dict,
    new: dict,
    watchlist_rows: list,
) -> int:
    alerts_created = 0
    triggered = _detect_changes(old, new, marketplace)

    if not triggered:
        return 0

    db = get_service_client()

    for wl in watchlist_rows:
        user_id = wl["user_id"]
        rows = []

        for change in triggered:
            alert_type = change["type"]
            if not _should_alert_user(wl, change):
                continue

            severity = _get_severity(alert_type, change.get("pct", 0))
            message = _build_message(change)

            rows.append({
                "user_id":      user_id,
                "asin":         asin,
                "marketplace":  marketplace.value,
                "alert_type":   alert_type,
                "severity":     severity,
                "message":      message,
                "old_value":    str(change.get("old", "")),
                "new_value":    str(change.get("new", "")),
                "triggered_at": datetime.now(timezone.utc).isoformat(),
                "is_read":      False,
            })

        if rows:
            db.table("global_alerts").insert(rows).execute()
            alerts_created += len(rows)
            logger.info(f"[global] Created {len(rows)} alerts for user={user_id} asin={asin} [{marketplace.value}]")

    return alerts_created


def _detect_changes(old: dict, new: dict, marketplace: Marketplace) -> list[dict]:
    changes = []
    currency = MARKETPLACE_CONFIG[marketplace]["currency_symbol"]

    old_price   = old.get("price") or 0
    new_price   = new.get("price") or 0
    old_bsr     = old.get("bsr")
    new_bsr     = new.get("bsr")
    old_reviews = old.get("review_count") or 0
    new_reviews = new.get("review_count") or 0
    old_stock   = old.get("in_stock", True)
    new_stock   = new.get("in_stock", True)

    if old_price > 0 and new_price > 0:
        price_pct = ((new_price - old_price) / old_price) * 100
        if price_pct <= -1:
            changes.append({"type": "price_drop", "pct": abs(price_pct),
                             "old": f"{currency}{old_price:.2f}", "new": f"{currency}{new_price:.2f}"})
        elif price_pct >= 1:
            changes.append({"type": "price_rise", "pct": price_pct,
                             "old": f"{currency}{old_price:.2f}", "new": f"{currency}{new_price:.2f}"})

    if old_bsr and new_bsr:
        bsr_pct = ((old_bsr - new_bsr) / old_bsr) * 100
        if bsr_pct >= 5:
            changes.append({"type": "bsr_improve", "pct": bsr_pct, "old": f"#{old_bsr:,}", "new": f"#{new_bsr:,}"})
        elif bsr_pct <= -5:
            changes.append({"type": "bsr_decline", "pct": abs(bsr_pct), "old": f"#{old_bsr:,}", "new": f"#{new_bsr:,}"})

    if old_reviews > 0 and new_reviews > old_reviews:
        review_jump_pct = ((new_reviews - old_reviews) / old_reviews) * 100
        if review_jump_pct >= 10:
            changes.append({"type": "review_spike", "pct": review_jump_pct, "old": str(old_reviews), "new": str(new_reviews)})

    if old_stock and not new_stock:
        changes.append({"type": "out_of_stock", "pct": 0, "old": "In stock", "new": "Out of stock"})
    elif not old_stock and new_stock:
        changes.append({"type": "back_in_stock", "pct": 0, "old": "Out of stock", "new": "In stock"})

    return changes


def _should_alert_user(wl: dict, change: dict) -> bool:
    alert_type = change["type"]
    pct = change.get("pct", 0)

    if alert_type in ("price_drop", "price_rise"):
        return pct >= wl.get("alert_price_change_pct", 5.0)
    if alert_type in ("bsr_improve", "bsr_decline"):
        return pct >= wl.get("alert_bsr_change_pct", 10.0)
    if alert_type == "review_spike":
        return wl.get("alert_review_spike", True)
    if alert_type in ("out_of_stock", "back_in_stock"):
        return wl.get("alert_stock_change", True)
    return False


def _get_severity(alert_type: str, pct: float) -> str:
    if alert_type == "out_of_stock":
        return "urgent"
    if alert_type == "back_in_stock":
        return "info"
    if alert_type == "review_spike":
        return "warning"
    if alert_type in ("price_drop", "price_rise"):
        return "urgent" if pct >= 20 else "warning" if pct >= 10 else "info"
    if alert_type in ("bsr_improve", "bsr_decline"):
        return "urgent" if pct >= 30 else "warning" if pct >= 15 else "info"
    return "info"


def _build_message(change: dict) -> str:
    t, pct, old, new = change["type"], change.get("pct", 0), change.get("old", ""), change.get("new", "")
    messages = {
        "price_drop":    f"Price dropped {pct:.1f}% — from {old} to {new}",
        "price_rise":    f"Price increased {pct:.1f}% — from {old} to {new}",
        "bsr_improve":   f"BSR improved {pct:.1f}% — from {old} to {new} (selling more)",
        "bsr_decline":   f"BSR declined {pct:.1f}% — from {old} to {new} (selling less)",
        "review_spike":  f"Review count jumped {pct:.1f}% — from {old} to {new} reviews",
        "out_of_stock":  "Product went out of stock",
        "back_in_stock": "Product is back in stock",
    }
    return messages.get(t, f"Change detected: {old} → {new}")


def run_alert_check_for_asin(asin: str, marketplace: Marketplace) -> int:
    """Same minimum-2-snapshots gate as India's version. Called by global_bestseller_refresh.py."""
    try:
        db = get_service_client()

        snap_res = (
            db.table("global_competitor_snapshots")
            .select("*")
            .eq("asin", asin)
            .eq("marketplace", marketplace.value)
            .order("scraped_at", desc=True)
            .limit(2)
            .execute()
        )
        snaps = snap_res.data or []
        if len(snaps) < 2:
            return 0

        new_snap, old_snap = snaps[0], snaps[1]

        wl_res = (
            db.table("global_competitor_watchlist")
            .select("user_id, alert_price_change_pct, alert_bsr_change_pct, alert_review_spike, alert_stock_change")
            .eq("asin", asin)
            .eq("marketplace", marketplace.value)
            .execute()
        )
        watchlist_rows = wl_res.data or []
        if not watchlist_rows:
            return 0

        return check_and_create_alerts(asin, marketplace, old_snap, new_snap, watchlist_rows)

    except Exception as e:
        logger.error(f"[global] Alert check failed for {asin} [{marketplace.value}]: {e}")
        return 0