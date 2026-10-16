"""
services/pro/charge.py
------------------------------------------------------------------------------
Charge / refund credits for the new Listing Studio and Attack Plan endpoints WITHOUT
needing to know the exact name of your deduct function.

  refund  -> uses add_credits / add_global_credits, whose signature we already use for coupons.
  charge  -> finds the deduct function in services/billing/credit_manager.py (India) or
             global_credit_manager.py (US/UK) and fills its parameters BY NAME.

It FAILS CLOSED: if no deduct function can be found, or a required parameter cannot be filled,
the endpoint returns an error and gives nothing away for free. GET /pro/status tells you what it found.
"""
import importlib
import inspect
from typing import Callable, Optional

from fastapi import HTTPException

from logs.logger import get_logger

logger = get_logger(__name__)

_MODULES = {"IN": "services.billing.credit_manager", "GLOBAL": "services.billing.global_credit_manager"}
_PREFERRED = ("deduct_credits", "deduct_global_credits", "use_credits", "use_global_credits", "spend_credits", "spend_global_credits",
              "consume_credits", "consume_global_credits", "charge_credits", "charge_global_credits",
              "check_and_deduct_credits", "check_and_deduct", "deduct")
_KEYS = ("deduct", "spend", "consume", "charge")

_UID = {"user_id", "uid", "user", "userid"}
_COST = {"amount", "credits", "cost", "credits_cost", "credit_cost", "credits_used", "credit_amount", "credits_to_deduct", "n"}
_ACTION = {"action", "reason", "transaction_type", "tx_type", "type", "kind", "feature", "operation", "event"}
_DESC = {"description", "desc", "note", "memo", "details", "message"}
_REF = {"reference_id", "reference", "ref", "ref_id"}
_MKT = {"marketplace", "market"}


def _find(kind: str) -> Optional[Callable]:
    try:
        mod = importlib.import_module(_MODULES[kind])
    except Exception as e:
        logger.error(f"[pro-charge] cannot import {_MODULES[kind]}: {e}")
        return None
    for n in _PREFERRED:
        f = getattr(mod, n, None)
        if callable(f):
            return f
    names = sorted(n for n in dir(mod) if not n.startswith("_") and callable(getattr(mod, n, None))
                   and any(k in n.lower() for k in _KEYS) and "add" not in n.lower() and "refund" not in n.lower())
    if kind == "GLOBAL":
        names.sort(key=lambda n: "global" not in n.lower())
    return getattr(mod, names[0]) if names else None


def describe() -> dict:
    out = {}
    for kind in ("IN", "GLOBAL"):
        f = _find(kind)
        out[kind] = (f"{f.__module__}.{f.__name__}{inspect.signature(f)}" if f else "NOT FOUND")
    return out


def _build_kwargs(fn: Callable, uid: str, market: str, amount: int, action: str, description: str, reference: str):
    kwargs, missing = {}, []
    for p in inspect.signature(fn).parameters.values():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        n = p.name.lower()
        if n in _UID: kwargs[p.name] = uid
        elif n in _COST: kwargs[p.name] = amount
        elif n in _ACTION: kwargs[p.name] = action
        elif n in _DESC: kwargs[p.name] = description
        elif n in _REF: kwargs[p.name] = reference
        elif n in _MKT:
            val = market
            if "arketplace" in str(p.annotation):
                try:
                    from config.global_constants import Marketplace
                    val = Marketplace(market)
                except Exception:
                    pass
            kwargs[p.name] = val
        elif p.default is p.empty:
            missing.append(p.name)
    return kwargs, missing


def charge(uid: str, market: str, amount: int, action: str, description: str, reference: str = "") -> None:
    kind = "IN" if market == "IN" else "GLOBAL"
    fn = _find(kind)
    if not fn:
        logger.error(f"[pro-charge] no deduct function found for {kind}")
        raise HTTPException(status_code=500, detail="Billing is not configured for this feature yet.")
    kwargs, missing = _build_kwargs(fn, uid, market, amount, action, description, reference)
    if missing:
        logger.error(f"[pro-charge] cannot fill required params {missing} of {fn.__name__}{inspect.signature(fn)}")
        raise HTTPException(status_code=500, detail="Billing is not configured for this feature yet.")
    try:
        result = fn(**kwargs)
    except HTTPException:
        raise
    except Exception as e:
        msg = str(e).lower()
        if any(k in msg for k in ("insufficient", "not enough", "out of credits", "balance")):
            raise HTTPException(status_code=402, detail="Out of credits. Upgrade your plan.")
        logger.error(f"[pro-charge] {fn.__name__} failed: {e}")
        raise HTTPException(status_code=500, detail="Could not charge credits. Please try again.")
    if result is False or (isinstance(result, dict) and (result.get("success") is False or result.get("ok") is False)):
        raise HTTPException(status_code=402, detail="Out of credits. Upgrade your plan.")
    logger.info(f"[pro-charge] charged {amount} [{market}] user={uid} via {fn.__name__}")


def refund(uid: str, market: str, amount: int, description: str, reference: str = "") -> None:
    try:
        if market == "IN":
            from services.billing.credit_manager import add_credits
            add_credits(uid, amount, "refund", description, reference_id=reference or None)
        else:
            from services.billing.global_credit_manager import add_global_credits
            add_global_credits(uid, amount, "refund", description, reference_id=reference or None)
        logger.info(f"[pro-charge] refunded {amount} [{market}] user={uid}")
    except Exception as e:
        logger.error(f"[pro-charge] REFUND FAILED {amount} [{market}] user={uid}: {e}")