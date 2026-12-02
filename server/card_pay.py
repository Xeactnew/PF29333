"""Card payments through Stripe: monthly subscriptions paid on Stripe's own Checkout page, a signed webhook
that switches plans on and extends them each month, and Stripe's customer portal to change card or cancel.

No Stripe package: Stripe's API is plain form-encoded HTTPS. The keys are pasted by an admin in
Admin → System and stored encrypted (only the last 4 characters are ever shown)."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from . import config, mailer, notify, runtime, security, services
from .db import Plan, SessionLocal, StripeEvent, UpgradeRequest, User, get_setting, set_setting, utcnow

log = logging.getLogger("pf.card")
API = "https://api.stripe.com/v1"
CURRENCIES = {"£": "gbp", "$": "usd", "€": "eur"}
GRACE = timedelta(days=1)          # a renewal a few hours late doesn't stop copying
# Stripe's product tax category: software as a service, personal use. Stripe needs one on every product when the
# account uses Managed Payments (Stripe sells on our behalf and handles VAT / sales tax), and uses it for Stripe Tax.
TAX_CODE = "txcd_10103000"
# Managed Payments (on by default on the owner's account) needs 2025-03-31.basil or later. Basil moved an
# invoice's subscription under parent.subscription_details, which _sub_of already reads.
API_VERSION = "2025-03-31.basil"
router = APIRouter()


class CardError(RuntimeError):
    pass


# ------------------------------------------------------------ keys (Admin → System)

def save_keys(secret_key: str, webhook_secret: str) -> str:
    """Stores the keys encrypted. Returns an error message, or '' when saved. A blank box keeps the old value."""
    key = re.sub(r"\s", "", secret_key or "")
    whsec = re.sub(r"\s", "", webhook_secret or "")
    with SessionLocal() as s:
        if key:
            if not re.fullmatch(r"(sk|rk)_(live|test)_[A-Za-z0-9]{10,}", key):
                return "That doesn't look like a Stripe secret key. It starts with sk_live_ or rk_live_ (sk_test_ in test mode)."
            set_setting(s, "card_key_enc", security.encrypt(key))
            set_setting(s, "card_key_last4", key[-4:])
            set_setting(s, "card_mode", "test" if "_test_" in key else "live")
        if whsec:
            if not whsec.startswith("whsec_") or len(whsec) < 20:
                return "That doesn't look like a webhook signing secret. It starts with whsec_."
            set_setting(s, "card_whsec_enc", security.encrypt(whsec))
        s.commit()
    return ""


def remove_keys() -> None:
    with SessionLocal() as s:
        for k in ("card_key_enc", "card_key_last4", "card_whsec_enc", "card_mode"):
            set_setting(s, k, "")
        set_setting(s, "card_on", False)
        s.commit()


def status(s=None) -> dict:
    """What Admin → System and the plan pages need to know."""
    def read(s):
        has_key, has_wh = bool(get_setting(s, "card_key_enc")), bool(get_setting(s, "card_whsec_enc"))
        return {"key_hint": get_setting(s, "card_key_last4") or "", "has_key": has_key, "has_webhook": has_wh,
                "mode": get_setting(s, "card_mode") or "", "on": bool(get_setting(s, "card_on")) and has_key and has_wh,
                "switch": bool(get_setting(s, "card_on")),
                "webhook_url": (runtime.public_url() or "https://your-site").rstrip("/") + "/stripe/webhook",
                "last_event": get_setting(s, "card_last_event") or ""}
    if s is not None:
        return read(s)
    with SessionLocal() as s2:
        return read(s2)


def _key() -> str:
    with SessionLocal() as s:
        return security.decrypt(get_setting(s, "card_key_enc") or "")


def _whsec() -> str:
    with SessionLocal() as s:
        return security.decrypt(get_setting(s, "card_whsec_enc") or "")


# ------------------------------------------------------------ talking to Stripe

def form_encode(params: dict, prefix: str = "") -> list[tuple[str, str]]:
    """{"a": {"b": [{"c": 1}]}} -> [("a[b][0][c]", "1")], the way Stripe reads nested values."""
    out: list[tuple[str, str]] = []
    for k, v in params.items():
        name = f"{prefix}[{k}]" if prefix else str(k)
        if isinstance(v, dict):
            out += form_encode(v, name)
        elif isinstance(v, (list, tuple)):
            for i, item in enumerate(v):
                if isinstance(item, dict):
                    out += form_encode(item, f"{name}[{i}]")
                else:
                    out.append((f"{name}[{i}]", str(item)))
        elif isinstance(v, bool):
            out.append((name, "true" if v else "false"))
        elif v is not None:
            out.append((name, str(v)))
    return out


def stripe_request(method: str, path: str, params: dict | None = None, key: str | None = None) -> dict:
    """One call to Stripe's API. Raises CardError with Stripe's own message."""
    key = key or _key()
    if not key:
        raise CardError("Card payments aren't set up (no Stripe key saved).")
    data = urllib.parse.urlencode(form_encode(params or {})).encode() if params and method != "GET" else None
    url = API + path + (("?" + urllib.parse.urlencode(form_encode(params))) if params and method == "GET" else "")
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": f"Bearer {key}", "Stripe-Version": API_VERSION})
    from .github_update import _ssl_context
    try:
        with urllib.request.urlopen(req, timeout=20, context=_ssl_context()) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("error", {}).get("message", "")
        except Exception:  # noqa: BLE001
            msg = ""
        raise CardError(msg or f"Stripe said {e.code}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise CardError(f"Couldn't reach Stripe: {getattr(e, 'reason', e)}") from e


def check_key() -> str:
    """'' when the saved key works, otherwise what's wrong."""
    try:
        stripe_request("GET", "/checkout/sessions", {"limit": 1})
        return ""
    except CardError as e:
        return str(e)


def checkout_url(user: User, plan: Plan) -> str:
    """A Stripe Checkout page for this plan, paid monthly by card."""
    base = (runtime.public_url() or "").rstrip("/")
    if not base:
        raise CardError("The website address isn't set (Admin → System).")
    meta = {"user_id": user.id, "plan": plan.key}
    params = {
        "mode": "subscription",
        "line_items": [{"quantity": 1, "price_data": {
            "currency": CURRENCIES.get(plan.currency, "gbp"),
            "unit_amount": int(round(float(plan.monthly_price) * 100)),
            "recurring": {"interval": "month"},
            "tax_behavior": "inclusive",            # £30 means £30: any VAT comes out of it, not on top
            "product_data": {"name": f"{config.SITE_NAME} {plan.name} (monthly)", "tax_code": TAX_CODE}}}],
        "client_reference_id": str(user.id),
        "metadata": meta,
        "subscription_data": {"metadata": meta},
        "success_url": f"{base}/plan?card=done",
        "cancel_url": f"{base}/plan?card=cancelled",
        "allow_promotion_codes": True,
    }
    if user.stripe_customer:
        params["customer"] = user.stripe_customer
    elif user.email:
        params["customer_email"] = user.email
    return stripe_request("POST", "/checkout/sessions", params)["url"]


def portal_url(user: User) -> str:
    """Stripe's own page where a customer changes their card or cancels."""
    if not user.stripe_customer:
        raise CardError("You don't pay by card yet.")
    base = (runtime.public_url() or "").rstrip("/")
    return stripe_request("POST", "/billing_portal/sessions",
                          {"customer": user.stripe_customer, "return_url": f"{base}/plan"})["url"]


# ------------------------------------------------------------ the webhook

def verify(payload: bytes, header: str, secret: str, now: float | None = None, tolerance: int = 300) -> bool:
    """Stripe signs every webhook: HMAC-SHA256 of "<timestamp>.<body>" with the endpoint's signing secret."""
    if not secret or not header:
        return False
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    sigs = [p.split("=", 1)[1] for p in header.split(",") if p.startswith("v1=")]
    try:
        ts = int(parts.get("t", "0"))
    except ValueError:
        return False
    if abs((now or time.time()) - ts) > tolerance:
        return False
    want = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(want, s) for s in sigs)


def _when(epoch) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _sub_of(obj: dict) -> str:
    """An invoice's subscription: older Stripe versions put it on the invoice, newer ones under parent."""
    return (obj.get("subscription") or ((obj.get("parent") or {}).get("subscription_details") or {})
            .get("subscription") or "")


def _user_for(s, obj: dict) -> User | None:
    uid = obj.get("client_reference_id") or (obj.get("metadata") or {}).get("user_id")
    if uid and str(uid).isdigit():
        u = s.get(User, int(uid))
        if u:
            return u
    sub = _sub_of(obj) or (obj.get("id") if obj.get("object") == "subscription" else None)
    if sub:
        u = s.scalar(select(User).where(User.stripe_sub == sub))
        if u:
            return u
    cust = obj.get("customer")
    return s.scalar(select(User).where(User.stripe_customer == cust)) if cust else None


def handle_event(ev: dict) -> str:
    """Acts on one Stripe event (each one only once). Returns what happened, for the log."""
    eid, kind = ev.get("id", ""), ev.get("type", "")
    obj = (ev.get("data") or {}).get("object") or {}
    with SessionLocal() as s:
        if eid and s.get(StripeEvent, eid):
            return "already handled"
        s.add(StripeEvent(id=eid or f"noid-{time.time()}", kind=kind[:64]))
        set_setting(s, "card_last_event", f"{utcnow():%d %b %H:%M} {kind}")
        out = _apply(s, kind, obj)
        s.commit()
    return out


def _apply(s, kind: str, obj: dict) -> str:
    if kind == "checkout.session.completed" and obj.get("mode") == "subscription":
        user = _user_for(s, obj)
        plan = s.scalar(select(Plan).where(Plan.key == (obj.get("metadata") or {}).get("plan")))
        if not user or not plan:
            notify.send_admins(f"💳 A card payment came in that we couldn't match to a customer ({obj.get('id')}). "
                               "Check it in Stripe.")
            return "unmatched checkout"
        old_sub = user.stripe_sub
        user.stripe_customer = obj.get("customer") or user.stripe_customer
        user.stripe_sub, user.stripe_status = obj.get("subscription") or "", "active"
        if old_sub and old_sub != user.stripe_sub:              # changed plan: stop charging for the old one
            try:
                stripe_request("DELETE", f"/subscriptions/{old_sub}")
            except CardError as e:
                notify.send_admins(f"⚠️ {user.username} moved to {plan.name} by card, but their old Stripe "
                                   f"subscription {old_sub} couldn't be cancelled ({e}). Cancel it in Stripe.")
        for r in s.scalars(select(UpgradeRequest).where(UpgradeRequest.user_id == user.id,
                                                        UpgradeRequest.status == "pending")):
            r.status, r.handled_by, r.handled_at = "approved", "card", utcnow()
        if user.status == "closed":
            services.reopen_user(s, user, "card")
        services.set_plan(s, user, plan, "monthly", services.add_months(utcnow()) + GRACE, "card")
        services.assign_accounts(s)
        amount = (obj.get("amount_total") or 0) / 100
        services.log(s, "card_paid", user.id, f"{plan.name} {plan.currency}{amount:g}", "card")
        notify.send_admins(f"💳 {user.username} paid {plan.currency}{amount:g} by card: now on {plan.name} "
                           f"(renews monthly by itself).")
        mailer.queue(s, user.email, f"You're on {config.SITE_NAME} {plan.name}",
                     f"Hi {user.username},\n\nThanks for your payment. You're on {plan.name}, paid monthly by card, "
                     f"and copying is on.\n\nYou can change your card or cancel any time on your Plan page.\n\n"
                     f"{config.SITE_NAME}")
        return f"{user.username} on {plan.name}"
    if kind == "invoice.paid":
        user = _user_for(s, obj)
        if not user or (user.stripe_sub and _sub_of(obj) and _sub_of(obj) != user.stripe_sub):
            return "invoice for another subscription"
        ends = [_when(((ln.get("period") or {}).get("end"))) for ln in ((obj.get("lines") or {}).get("data") or [])]
        end = max([e for e in ends if e] or [services.add_months(utcnow())])
        new_until = end + GRACE
        if user.billing == "monthly" and (user.paid_until is None or new_until > user.paid_until):
            user.paid_until = new_until
            user.reminders_sent = {}
        user.stripe_status = "active"
        if obj.get("billing_reason") == "subscription_cycle":
            services.log(s, "card_renewed", user.id, f"paid to {new_until:%d %b %Y}", "card")
            notify.send_admins(f"💳 {user.username} renewed by card ({user.plan.name}), paid to {new_until:%d %b %Y}.")
        return f"{user.username} paid to {new_until:%d %b}"
    if kind == "invoice.payment_failed":
        user = _user_for(s, obj)
        if not user:
            return "failed payment, no customer"
        user.stripe_status = "failing"
        until = f"{user.paid_until:%d %b %Y}" if user.paid_until else "the end of their paid month"
        notify.send_admins(f"⚠️ {user.username}'s card payment failed. Stripe will try again; copying carries on "
                           f"until {until}.")
        mailer.queue(s, user.email, f"{config.SITE_NAME}: your card payment didn't go through",
                     f"Hi {user.username},\n\nYour monthly card payment didn't go through. Stripe will try again in a "
                     f"few days. To update your card, open your Plan page and press \"Change card or cancel\".\n\n"
                     f"Copying carries on until {until}.\n\n{config.SITE_NAME}")
        return f"{user.username} payment failed"
    if kind == "customer.subscription.deleted":
        user = _user_for(s, obj)
        if not user or (user.stripe_sub and obj.get("id") != user.stripe_sub):
            return "old subscription ended"
        user.stripe_status = "cancelled"
        until = f"{user.paid_until:%d %b %Y}" if user.paid_until else "now"
        services.log(s, "card_cancelled", user.id, "", "card")
        notify.send_admins(f"🛑 {user.username} cancelled their card payments ({user.plan.name}). "
                           f"Their plan runs until {until}.")
        return f"{user.username} cancelled"
    return "ignored"


@router.post("/stripe/webhook")
async def webhook(request: Request):
    payload = await request.body()
    if len(payload) > 1_000_000:
        return JSONResponse({"error": "too big"}, status_code=413)
    if not verify(payload, request.headers.get("stripe-signature", ""), _whsec()):
        log.warning("card webhook with a bad signature")
        return JSONResponse({"error": "bad signature"}, status_code=400)
    try:
        ev = json.loads(payload.decode())
        what = handle_event(ev)
        log.info("card webhook %s: %s", ev.get("type"), what)
    except Exception:  # noqa: BLE001
        log.exception("card webhook")
        return JSONResponse({"error": "failed"}, status_code=500)   # Stripe sends it again later
    return JSONResponse({"ok": True})
