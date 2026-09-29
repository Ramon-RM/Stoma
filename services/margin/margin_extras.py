"""
services/margin/margin_extras.py
------------------------------------------------------------------------------
NEW FILE. Shared by the India and global calculators. Adds, inside the SAME
2-credit request (no extra cost, no extra API calls):
  - sensitivity      -> profit / margin at 19 prices (60%..150% of the entered price)
  - breakeven_price  -> lowest price where profit >= 0
  - target_prices    -> lowest price for a 15% / 20% / 30% margin
  - breakeven_acos_pct -> highest ad spend % before profit hits zero

Scans a price grid instead of assuming a smooth curve, because Amazon's fees
have cliffs (closing-fee bands, the US $10 / $50 FBA bands).
"""

from typing import Callable, Optional

_SENS_MULTIPLIERS = [round(0.60 + 0.05 * i, 2) for i in range(19)]   # 0.60 ... 1.50
_TARGET_MARGINS = (15, 20, 30)
_SCAN_STEPS = 400
_BISECT_ITERS = 32


def _margin_at(fn: Callable, kwargs: dict, price: float) -> float:
    return fn(**{**kwargs, "selling_price": price})["margin_pct"]


def _find_min_price(fn: Callable, kwargs: dict, target_pct: float) -> Optional[float]:
    base = float(kwargs["selling_price"])
    cost = float(kwargs.get("product_cost") or 0.0)
    lo = max(0.5, base * 0.05)
    hi = max(base, cost, 1.0) * 10

    prev = None
    for i in range(_SCAN_STEPS + 1):
        p = lo + (hi - lo) * i / _SCAN_STEPS
        if _margin_at(fn, kwargs, p) >= target_pct:
            if prev is None:
                return round(p, 2)
            a, b = prev, p
            for _ in range(_BISECT_ITERS):
                mid = (a + b) / 2
                if _margin_at(fn, kwargs, mid) >= target_pct:
                    b = mid
                else:
                    a = mid
            return round(b, 2)
        prev = p
    return None   # target margin can't be reached at any price (fees + ads too high)


def add_extras(fn: Callable, kwargs: dict, result: dict) -> dict:
    """`fn` = the calculator function; `kwargs` = its inputs incl. _quiet=True."""
    base = float(kwargs["selling_price"])

    sens = []
    for m in _SENS_MULTIPLIERS:
        p = round(base * m, 2)
        r = fn(**{**kwargs, "selling_price": p})
        sens.append({"price": p, "net_profit": r["net_profit"], "margin_pct": r["margin_pct"]})
    result["sensitivity"] = sens

    result["breakeven_price"] = _find_min_price(fn, kwargs, 0.0)
    result["target_prices"] = {str(t): _find_min_price(fn, kwargs, float(t)) for t in _TARGET_MARGINS}

    price = result.get("selling_price") or 0
    result["breakeven_acos_pct"] = (
        round(((result["net_profit"] + result["ads_cost"]) / price) * 100, 1) if price > 0 else 0.0
    )
    return result