"""
services/billing/payu_service.py
--------------------------------
All PayU (India) operations. services/billing/razorpay_service.py is not touched.

Flow (PayU hosted checkout):
  1. Frontend calls POST /billing/payu/create-order.
     Backend saves a pending row in payu_transactions and returns the signed form fields.
  2. Frontend posts those fields to PayU. The customer pays on PayU's page.
  3. PayU posts the result to POST /billing/payu/callback (browser) and
     POST /billing/payu/webhook (server to server).
  4. Backend checks PayU's signature, confirms with PayU's verify API, activates the plan once.

Environment variables (set in Render):
  PAYU_KEY          merchant key from the PayU dashboard
  PAYU_SALT         merchant salt (keep secret, backend only)
  PAYU_ENV          "live" (default) or "test"
  PAYU_BACKEND_URL  public URL of this API, default https://stoma.onrender.com
  PAYU_FRONTEND_URL where to send the customer afterwards, default https://sellsi.site
"""

import hashlib
import hmac
import os
import re
import uuid
from typing import Optional

import httpx

from logs.logger import get_logger

logger = get_logger(__name__)


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def key() -> str:
    return _env("PAYU_KEY")


def _salt() -> str:
    return _env("PAYU_SALT")


def is_configured() -> bool:
    return bool(key() and _salt())


def is_live() -> bool:
    return _env("PAYU_ENV", "live").lower() != "test"


def payment_url() -> str:
    return "https://secure.payu.in/_payment" if is_live() else "https://test.payu.in/_payment"


def _verify_url() -> str:
    return ("https://info.payu.in/merchant/postservice.php?form=2" if is_live()
            else "https://test.payu.in/merchant/postservice.php?form=2")


def backend_url() -> str:
    return _env("PAYU_BACKEND_URL", "https://stoma.onrender.com").rstrip("/")


def frontend_url() -> str:
    return _env("PAYU_FRONTEND_URL", "https://sellsi.site").rstrip("/")


def _sha512(text: str) -> str:
    return hashlib.sha512(text.encode("utf-8")).hexdigest()


def new_txnid() -> str:
    """PayU allows up to 25 letters and digits."""
    return "SL" + uuid.uuid4().hex[:20]


def clean_name(name: Optional[str], email: str) -> str:
    """PayU rejects special characters in firstname."""
    base = (name or "").strip() or email.split("@")[0]
    base = re.sub(r"[^A-Za-z ]", "", base).strip()
    return (base or "Sellsi User")[:50]


def build_checkout(*, txnid: str, amount_inr: int, productinfo: str, firstname: str,
                   email: str, phone: str, plan: str) -> dict:
    """Returns {"action": url, "fields": {...}} for the browser to POST to PayU."""
    amount = f"{amount_inr:.2f}"
    udf = ["", "", "", "", ""]
    udf[0] = plan
    raw = "|".join([key(), txnid, amount, productinfo, firstname, email, *udf]) + "||||||" + _salt()
    callback = f"{backend_url()}/billing/payu/callback"
    fields = {
        "key": key(),
        "txnid": txnid,
        "amount": amount,
        "productinfo": productinfo,
        "firstname": firstname,
        "email": email,
        "phone": phone,
        "surl": callback,
        "furl": callback,
        "udf1": udf[0], "udf2": "", "udf3": "", "udf4": "", "udf5": "",
        "hash": _sha512(raw),
    }
    return {"action": payment_url(), "fields": fields}


def response_hash_ok(form: dict) -> bool:
    """Checks the signature PayU puts on every result. Never credit a user without this."""
    try:
        g = lambda k: form.get(k, "")
        seq = "|".join([
            _salt(), g("status"), "", "", "", "", "",
            g("udf5"), g("udf4"), g("udf3"), g("udf2"), g("udf1"),
            g("email"), g("firstname"), g("productinfo"), g("amount"), g("txnid"), g("key"),
        ])
        if g("additionalCharges"):
            seq = g("additionalCharges") + "|" + seq
        ok = hmac.compare_digest(_sha512(seq), (g("hash") or "").lower())
        if not ok:
            logger.warning(f"PayU: bad response signature for txn {g('txnid')}")
        return ok
    except Exception as e:
        logger.error(f"PayU signature check error: {e}")
        return False


def verify_with_payu(txnid: str) -> Optional[str]:
    """
    Asks PayU directly for the transaction status (second check, in case a result is forged).
    Returns PayU's status text ("success", "failure", "pending"...) or None if PayU could not be reached
    or did not know the transaction.
    """
    try:
        h = _sha512(f"{key()}|verify_payment|{txnid}|{_salt()}")
        r = httpx.post(_verify_url(), data={"key": key(), "command": "verify_payment", "var1": txnid, "hash": h}, timeout=20)
        data = r.json()
        det = (data.get("transaction_details") or {}).get(txnid)
        if not isinstance(det, dict):
            return None
        return str(det.get("status") or "").lower() or None
    except Exception as e:
        logger.warning(f"PayU verify API unavailable for {txnid}: {e}")
        return None