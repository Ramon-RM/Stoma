"""
services/scale/notify.py
------------------------------------------------------------------------------
NEW FILE. Everything about the alert EMAILS that was missing:

  * gather_activity()   what really changed on a listing recently: every detected change (title, bullets,
                        images, coupon, deal, price, stock, seller), words added to the title/bullets
                        ("keywords added"), keyword rank moves and new page-1 entrants for the user's groups,
                        and the review-count movement. All from data you already store.
  * build_rule_email()  the trend-alert email with those facts in it (not just a headline).
  * build_event_email() the instant email for important events (coupon added, big price drop, ...).
  * send_charged()      sends ONE email and charges EMAIL_CREDITS (5) for it. No address / no provider key /
                        not enough credits -> nothing is charged and nothing is sent. Provider failure -> refunded.

Every value that comes from Amazon is HTML-escaped.
"""
import asyncio
import html as _html
import re
from datetime import timedelta
from typing import Optional

from config.database import get_service_client
from logs.logger import get_logger
from services.scale.common import asin_meta, parse_ts, today_utc, tracked_row, utcnow

logger = get_logger(__name__)

EMAIL_CREDITS = 5
BASE_URL = "https://sellsi.site"

# Events worth an instant email (the rest go in the morning digest / the feed)
CRITICAL = {"coupon_added", "coupon_changed", "deal_added", "price_drop", "out_of_stock", "back_in_stock",
            "main_image_changed", "title_changed", "buybox_changed", "low_stock"}
INSTANT_MIN_DROP_PCT = 5.0

_STOP = {"the", "and", "for", "with", "you", "your", "are", "this", "that", "from", "have", "has", "can", "not",
         "all", "any", "our", "but", "was", "will", "its", "one", "per", "out", "use", "also", "more", "very"}
_WORD = re.compile(r"[a-z0-9][a-z0-9'\-]{2,}")


# ── keyword words added (pure) ──────────────────────────────────────────────
def words_added(old: Optional[str], new: Optional[str]) -> list[str]:
    """Words that appear in `new` but not in `old`. Event values are stored cut at 300 characters, so a
    cut-off text is skipped instead of being compared (it would invent 'added' words)."""
    if not old or not new or len(old) >= 300 or len(new) >= 300:
        return []
    o = set(_WORD.findall(old.lower()))
    seen, out = set(), []
    for w in _WORD.findall(new.lower()):
        if w not in o and w not in _STOP and w not in seen:
            seen.add(w)
            out.append(w)
    return out[:12]


# ── what happened lately ────────────────────────────────────────────────────
def gather_activity(user_id: str, m: str, asin: str, days: int = 14) -> dict:
    """Never raises. {'events': [...], 'ranks': [...], 'entrants': [...], 'reviews': {...} | None}"""
    out = {"events": [], "ranks": [], "entrants": [], "reviews": None, "days": days}
    try:
        db = get_service_client()
        since_dt = utcnow() - timedelta(days=days)
        tr = tracked_row(user_id, m, asin)
        floor = parse_ts((tr or {}).get("tracking_since"))
        since = max(since_dt, floor) if floor else since_dt

        evs = (db.table("competitor_events").select("event_type,label,old_value,new_value,occurred_at")
               .eq("marketplace", m).eq("asin", asin).gte("occurred_at", since.isoformat())
               .order("occurred_at", desc=True).limit(40).execute().data or [])
        for e in evs:
            item = {"type": e["event_type"], "label": e["label"], "old": e.get("old_value"), "new": e.get("new_value"),
                    "when": (e.get("occurred_at") or "")[:10], "keywords": []}
            if e["event_type"] in ("title_changed", "bullets_changed"):
                item["keywords"] = words_added(e.get("old_value"), e.get("new_value"))
            out["events"].append(item)

        ranks = (db.table("scale_alerts").select("message,old_value,new_value,triggered_at,event_type")
                 .eq("user_id", user_id).eq("marketplace", m).eq("asin", asin).eq("kind", "rank")
                 .gte("triggered_at", since.isoformat()).order("triggered_at", desc=True).limit(10).execute().data or [])
        out["ranks"] = [{"text": r["message"], "when": (r.get("triggered_at") or "")[:10]} for r in ranks]

        groups = (db.table("competitor_groups").select("id,keyword").eq("user_id", user_id).eq("marketplace", m)
                  .execute().data or [])
        gids = [g["id"] for g in groups if g.get("keyword")]
        if gids:
            mem = db.table("competitor_group_members").select("group_id").in_("group_id", gids).eq("asin", asin) \
                .execute().data or []
            mine = {x["group_id"] for x in mem}
            kw = {g["id"]: g["keyword"] for g in groups if g["id"] in mine}
            if mine:
                ent = (db.table("competitor_group_entrants").select("group_id,title,position,first_seen")
                       .in_("group_id", list(mine)).eq("dismissed", False).gte("first_seen", since.isoformat())
                       .order("first_seen", desc=True).limit(8).execute().data or [])
                out["entrants"] = [{"keyword": kw.get(x["group_id"]), "title": (x.get("title") or "")[:90],
                                    "position": x.get("position")} for x in ent]

        rows = (db.table("competitor_metrics_daily").select("day,review_count,rating").eq("marketplace", m)
                .eq("asin", asin).gte("day", since.date().isoformat()).order("day").execute().data or [])
        rc = [r for r in rows if r.get("review_count")]
        if len(rc) >= 2 and rc[-1]["review_count"] != rc[0]["review_count"]:
            out["reviews"] = {"from": rc[0]["review_count"], "to": rc[-1]["review_count"],
                              "added": rc[-1]["review_count"] - rc[0]["review_count"], "rating": rc[-1].get("rating")}
    except Exception as e:
        logger.warning(f"[notify] gather_activity failed {m}/{asin}: {e}")
    return out


# ── email bodies (pure) ─────────────────────────────────────────────────────
_E = lambda s: _html.escape(str(s if s is not None else ""))
_ICON = {"coupon": "&#127903;", "deal": "&#127991;", "price": "&#128178;", "stock": "&#128230;", "title": "&#9999;",
         "bullets": "&#9999;", "image": "&#128247;", "gallery": "&#128247;", "a_plus": "&#10024;", "video": "&#127909;",
         "buybox": "&#128722;", "fulfillment": "&#128666;", "low": "&#9888;", "out": "&#10060;", "back": "&#9989;"}


def _icon(t: str) -> str:
    for k, v in _ICON.items():
        if t.startswith(k) or k in t:
            return v
    return "&#9679;"


def _short(v, n=110) -> str:
    v = str(v or "")
    return v if len(v) <= n else v[:n - 1] + "…"


def _event_li(e: dict) -> str:
    detail = ""
    if e.get("old") and e.get("new") and e["type"] not in ("bullets_changed", "main_image_changed", "gallery_changed"):
        detail = f' <span style="color:#6b7280">({_E(_short(e["old"]))} &rarr; {_E(_short(e["new"]))})</span>'
    elif e.get("new") and e["type"].endswith("_added") and e["type"] in ("coupon_added", "deal_added"):
        detail = f' <span style="color:#6b7280">({_E(_short(e["new"]))})</span>'
    kw = (f'<div style="color:#0f766e;margin:2px 0 0 22px">Words added: <b>{_E(", ".join(e["keywords"]))}</b></div>'
          if e.get("keywords") else "")
    return (f'<li style="margin:6px 0">{_icon(e["type"])} <b>{_E(e["label"])}</b>{detail}'
            f' <span style="color:#9ca3af">&middot; {_E(e.get("when"))}</span>{kw}</li>')


def _sections(act: dict) -> str:
    parts = []
    evs = act.get("events") or []
    if evs:
        parts.append(f'<h3 style="margin:18px 0 6px;font-size:14px">What changed on this listing (last {act["days"]} days)</h3>'
                     f'<ul style="margin:0;padding-left:18px">{"".join(_event_li(e) for e in evs[:12])}</ul>')
    else:
        parts.append(f'<p style="color:#6b7280;margin:16px 0 0">No change to the title, bullets, images, coupon, deal, price, '
                     f'stock or seller was detected in the last {act["days"]} days.</p>')
    kw_lines = []
    for r in act.get("ranks") or []:
        kw_lines.append(f'<li style="margin:4px 0">{_E(r["text"])} <span style="color:#9ca3af">&middot; {_E(r["when"])}</span></li>')
    for x in act.get("entrants") or []:
        kw_lines.append(f'<li style="margin:4px 0">New on page 1 for &ldquo;{_E(x["keyword"])}&rdquo;: {_E(x["title"])}'
                        f' (position {_E(x["position"])})</li>')
    if kw_lines:
        parts.append(f'<h3 style="margin:18px 0 6px;font-size:14px">Keywords &amp; search results</h3>'
                     f'<ul style="margin:0;padding-left:18px">{"".join(kw_lines)}</ul>')
    rv = act.get("reviews")
    if rv:
        sign = "+" if rv["added"] > 0 else ""
        parts.append(f'<h3 style="margin:18px 0 6px;font-size:14px">Reviews</h3><p style="margin:0">'
                     f'{_E(rv["from"])} &rarr; {_E(rv["to"])} ({sign}{_E(rv["added"])})'
                     + (f', rating {_E(rv["rating"])}' if rv.get("rating") else "") + "</p>")
    return "".join(parts)


def _wrap(inner: str, footer: str) -> str:
    return (f'<div style="font-family:Arial,sans-serif;font-size:14px;color:#111;max-width:620px">{inner}'
            f'<p style="margin:26px 0 0"><a href="{BASE_URL}/competitor" style="background:#2d7ef7;color:#fff;'
            f'padding:10px 16px;border-radius:6px;text-decoration:none;display:inline-block">Open Competitor Watchtower</a></p>'
            f'<p style="color:#6b7280;font-size:12px;margin-top:22px">{footer} Each email costs {EMAIL_CREDITS} credits. '
            f'Changes are checked once a day; Sellsi estimates are not audited sales data.</p></div>')


def build_rule_email(title: str, asin: str, msg: str, confidence: Optional[str], narrative: str,
                     drivers: list, act: dict) -> str:
    li = "".join(f'<li style="margin:4px 0">{_E(d["label"])} <span style="color:#6b7280">({_E(d["relation"])}'
                 f'{", inferred" if d.get("inferred") else ""})</span></li>' for d in drivers)
    inner = (f'<p style="margin:0 0 2px;color:#6b7280;font-size:12px">{_E(asin)}</p>'
             f'<p style="margin:0 0 10px;font-size:16px"><b>{_E(title[:100])}</b></p>'
             f'<p style="margin:0 0 8px;font-size:15px"><b>{_E(msg)}</b>'
             + (f' <span style="color:#6b7280">(confidence: {_E(confidence)})</span>' if confidence else "") + "</p>"
             f'<p style="margin:0">{_E(narrative)}</p>'
             + (f'<h3 style="margin:18px 0 6px;font-size:14px">Most likely related</h3><ul style="margin:0;padding-left:18px">{li}</ul>' if li else "")
             + _sections(act))
    return _wrap(inner, "You get this because email is on for this alert rule.")


def build_event_email(title: str, asin: str, items: list[dict], act: Optional[dict] = None) -> tuple[str, str]:
    """items: [{'event_type','message','old_value','new_value'}] for ONE listing."""
    first = items[0]
    subject = (f"Sellsi: {first['message']}" if len(items) == 1 else f"Sellsi: {len(items)} important changes")
    subject += f" - {title[:50]}"
    rows = []
    for it in items:
        e = {"type": it["event_type"], "label": it["message"], "old": it.get("old_value"), "new": it.get("new_value"),
             "when": "just now", "keywords": words_added(it.get("old_value"), it.get("new_value"))
             if it["event_type"] in ("title_changed", "bullets_changed") else []}
        rows.append(_event_li(e))
    inner = (f'<p style="margin:0 0 2px;color:#6b7280;font-size:12px">{_E(asin)}</p>'
             f'<p style="margin:0 0 10px;font-size:16px"><b>{_E(title[:100])}</b></p>'
             f'<p style="margin:0 0 6px">A competitor you track just changed:</p>'
             f'<ul style="margin:0;padding-left:18px">{"".join(rows)}</ul>'
             + (_sections({**act, "events": [], "days": act.get("days", 14)}) if act and (act.get("ranks") or act.get("entrants")) else ""))
    return subject, _wrap(inner, "You get this because instant alerts are on in Watchtower settings.")


# ── sending + charging ──────────────────────────────────────────────────────
def _provider():
    try:
        from config.settings import settings
        return (getattr(settings, "RESEND_API_KEY", ""),
                getattr(settings, "ALERT_FROM_EMAIL", "Sellsi <alerts@sellsi.site>"))
    except Exception:
        return "", ""


def _post_email(key: str, sender: str, to: str, subject: str, html: str) -> bool:
    try:
        import httpx
        r = httpx.post("https://api.resend.com/emails", headers={"Authorization": f"Bearer {key}"},
                       json={"from": sender, "to": [to], "subject": subject, "html": html}, timeout=15)
        if r.status_code >= 300:
            logger.warning(f"[notify] email rejected {r.status_code}: {r.text[:200]}")
            return False
        return True
    except Exception as e:
        logger.warning(f"[notify] email send failed: {e}")
        return False


def _user_email(user_id: str) -> Optional[str]:
    r = get_service_client().table("profiles").select("email").eq("id", user_id).limit(1).execute().data
    return r[0]["email"] if r else None


def send_charged(user_id: str, m: str, subject: str, html: str, reference: str = "") -> str:
    """
    One email, EMAIL_CREDITS credits. Returns 'sent' | 'no_address' | 'not_configured' | 'no_credits' |
    'billing_error' | 'failed'. Charges only when everything needed to send is in place, refunds if sending fails.
    """
    key, sender = _provider()
    to = _user_email(user_id)
    if not key:
        return "not_configured"
    if not to:
        return "no_address"
    from fastapi import HTTPException
    from services.pro.charge import charge, refund
    try:
        charge(user_id, m, EMAIL_CREDITS, "alert_email", f"Alert email: {subject[:80]}", reference)
    except HTTPException as e:
        return "no_credits" if e.status_code == 402 else "billing_error"
    if _post_email(key, sender, to, subject, html):
        return "sent"
    refund(user_id, m, EMAIL_CREDITS, "Alert email could not be sent", reference)
    return "failed"


async def send_charged_async(*a, **k) -> str:
    return await asyncio.to_thread(send_charged, *a, **k)