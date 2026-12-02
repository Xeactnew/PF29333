"""Card payments (Stripe): keys, Checkout, the signed webhook, renewals, failures, cancelling."""
import hashlib
import hmac
import json
import re
import time
from datetime import timedelta

import pytest

from server import card_pay, notify, runtime, security, services
from server.db import Account, Plan, SessionLocal, Setting, UpgradeRequest, User, set_setting, utcnow
from tests.test_web import admin_browser

WHSEC = "whsec_" + "t" * 32


@pytest.fixture
def stripe(browser, monkeypatch):
    """Card payments switched on, with Stripe's API faked."""
    calls = []

    def fake(method, path, params=None, key=None):
        calls.append((method, path, params or {}))
        if path == "/checkout/sessions" and method == "POST":
            return {"url": "https://checkout.stripe.com/c/pay/cs_test_123"}
        if path == "/billing_portal/sessions":
            return {"url": "https://billing.stripe.com/p/session/test_1"}
        return {"data": []}
    monkeypatch.setattr(card_pay, "stripe_request", fake)
    runtime.save(public_url="https://pipsfarmer.example")
    assert card_pay.save_keys("sk_test_" + "a" * 24, WHSEC) == ""
    with SessionLocal() as s:
        set_setting(s, "card_on", True)
        s.commit()
    yield calls
    card_pay.remove_keys()


def _signed(browser, event: dict, secret=WHSEC, ts=None):
    body = json.dumps(event).encode()
    ts = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return browser.c.post("/stripe/webhook", content=body,
                          headers={"stripe-signature": f"t={ts},v1={sig}", "content-type": "application/json"})


def _customer(name, billing="unpaid"):
    with SessionLocal() as s:
        u = User(username=name, email=f"{name}@example.com", password_hash=security.hash_password("password123"),
                 plan_id=s.query(Plan).filter_by(key="standard").one().id, billing=billing)
        s.add(u)
        s.commit()
        return u.id


def _login(browser, name):
    browser.get("/login")
    browser.post("/login", {"username": name, "password": "password123"})


def test_form_encoding_and_signatures():
    assert card_pay.form_encode({"line_items": [{"price_data": {"unit_amount": 3000}}], "a": True}) == \
        [("line_items[0][price_data][unit_amount]", "3000"), ("a", "true")]
    body = b'{"x":1}'
    ts = int(time.time())
    good = hmac.new(WHSEC.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    assert card_pay.verify(body, f"t={ts},v1={good}", WHSEC)
    assert not card_pay.verify(body, f"t={ts},v1={'0' * 64}", WHSEC)
    assert not card_pay.verify(body, f"t={ts - 3600},v1={good}", WHSEC)          # too old
    assert not card_pay.verify(body, "", WHSEC)


def test_keys_are_checked_and_kept_secret(browser):
    assert "sk_live_" in card_pay.save_keys("pk_live_abc", "")                    # a publishable key: no
    assert "whsec_" in card_pay.save_keys("", "nope")
    assert card_pay.save_keys("rk_live_" + "b" * 30, WHSEC) == ""
    st = card_pay.status()
    assert st["key_hint"] == "bbbb" and st["mode"] == "live" and not st["on"]
    b = admin_browser(browser)
    page = b.get("/admin/system").text
    assert "Card payments (Stripe)" in page and "/stripe/webhook" in page and "b" * 30 not in page
    card_pay.remove_keys()


def test_customer_pays_by_card_and_copying_starts(stripe, browser):
    uid = _customer("cardpayer")
    with SessionLocal() as s:
        u = s.get(User, uid)
        from server import billing
        billing.create_request(s, u, s.query(Plan).filter_by(key="pro").one(), "monthly")
        s.commit()
    _login(browser, "cardpayer")
    page = browser.get("/plan").text
    assert "Pay £50/month by card" in page and "Pay £30/month by card" in page and "Pay by crypto or bank" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = browser.c.post("/plan/card", data={"csrf": csrf, "plan": "pro"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("https://checkout.stripe.com/")
    params = stripe[-1][2]
    item = params["line_items"][0]["price_data"]
    assert (item["unit_amount"], item["currency"], item["recurring"]["interval"]) == (5000, "gbp", "month")
    assert item["product_data"]["tax_code"] == "txcd_10103000"            # Stripe's Managed Payments needs it
    assert item["tax_behavior"] == "inclusive"                             # the advertised price is what they pay
    assert card_pay.API_VERSION >= "2025-03-31"                            # Managed Payments needs basil or later
    assert params["client_reference_id"] == str(uid) and params["metadata"]["plan"] == "pro"
    assert params["success_url"] == "https://pipsfarmer.example/plan?card=done"
    notify.take_all()
    ev = {"id": "evt_1", "type": "checkout.session.completed", "data": {"object": {
        "id": "cs_1", "object": "checkout.session", "mode": "subscription", "client_reference_id": str(uid),
        "metadata": {"user_id": str(uid), "plan": "pro"}, "customer": "cus_1", "subscription": "sub_1",
        "amount_total": 5000}}}
    assert _signed(browser, ev).status_code == 200
    assert _signed(browser, ev).status_code == 200                                # sent twice: done once
    with SessionLocal() as s:
        u = s.get(User, uid)
        assert (u.plan.key, u.billing, u.stripe_customer, u.stripe_sub, u.stripe_status) == \
            ("pro", "monthly", "cus_1", "sub_1", "active")
        assert u.paid_until > utcnow() + timedelta(days=27)
        assert not services.awaiting_payment(u)
        assert s.query(UpgradeRequest).filter_by(user_id=uid).one().status == "approved"
    msgs = [i["text"] for i in notify.take_all() if "by card" in i["text"]]
    assert len(msgs) == 1 and "cardpayer paid £50 by card" in msgs[0]
    page = browser.get("/plan").text
    assert "Paying by card" in page and "Change card or cancel" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = browser.c.post("/plan/card/manage", data={"csrf": csrf}, follow_redirects=False)
    assert r.headers["location"].startswith("https://billing.stripe.com/")


def test_renewal_failure_and_cancel(stripe, browser):
    uid = _customer("renewer", billing="monthly")
    with SessionLocal() as s:
        u = s.get(User, uid)
        u.stripe_customer, u.stripe_sub, u.stripe_status = "cus_9", "sub_9", "active"
        u.paid_until = utcnow() + timedelta(hours=2)
        s.commit()
    end = int(time.time()) + 31 * 86400
    notify.take_all()
    _signed(browser, {"id": "evt_r", "type": "invoice.paid", "data": {"object": {
        "object": "invoice", "customer": "cus_9", "subscription": "sub_9", "billing_reason": "subscription_cycle",
        "lines": {"data": [{"period": {"end": end}}]}}}})
    with SessionLocal() as s:
        u = s.get(User, uid)
        assert u.paid_until > utcnow() + timedelta(days=30)
        assert not services.due_renewals(s) or u not in services.due_renewals(s)
    assert any("renewed by card" in i["text"] for i in notify.take_all())
    _signed(browser, {"id": "evt_f", "type": "invoice.payment_failed", "data": {"object": {
        "object": "invoice", "customer": "cus_9", "subscription": "sub_9"}}})
    with SessionLocal() as s:
        assert s.get(User, uid).stripe_status == "failing"
    assert any("card payment failed" in i["text"] for i in notify.take_all())
    _signed(browser, {"id": "evt_d", "type": "customer.subscription.deleted", "data": {"object": {
        "object": "subscription", "id": "sub_9", "customer": "cus_9"}}})
    with SessionLocal() as s:
        u = s.get(User, uid)
        assert u.stripe_status == "cancelled" and u.billing == "monthly"           # runs to the end of the month
    assert any("cancelled their card payments" in i["text"] for i in notify.take_all())


def test_changing_plan_by_card_stops_the_old_subscription(stripe, browser):
    uid = _customer("switcher", billing="monthly")
    with SessionLocal() as s:
        u = s.get(User, uid)
        u.stripe_customer, u.stripe_sub, u.stripe_status = "cus_5", "sub_old", "active"
        s.commit()
    _signed(browser, {"id": "evt_s", "type": "checkout.session.completed", "data": {"object": {
        "object": "checkout.session", "mode": "subscription", "client_reference_id": str(uid),
        "metadata": {"plan": "extreme"}, "customer": "cus_5", "subscription": "sub_new", "amount_total": 7000}}})
    assert ("DELETE", "/subscriptions/sub_old", {}) in stripe
    with SessionLocal() as s:
        u = s.get(User, uid)
        assert (u.plan.key, u.stripe_sub) == ("extreme", "sub_new")


def test_fake_webhooks_are_refused(stripe, browser):
    uid = _customer("victim")
    ev = {"id": "evt_x", "type": "checkout.session.completed", "data": {"object": {
        "mode": "subscription", "client_reference_id": str(uid), "metadata": {"plan": "extreme"}}}}
    assert _signed(browser, ev, secret="whsec_wrong_secret_000000000").status_code == 400
    r = browser.c.post("/stripe/webhook", content=json.dumps(ev).encode())
    assert r.status_code == 400
    with SessionLocal() as s:
        assert s.get(User, uid).billing == "unpaid"


def test_card_buttons_hidden_when_off(browser):
    _customer("nocard")
    _login(browser, "nocard")
    page = browser.get("/plan").text
    assert "by card" not in page and "Get Pro" in page
    with SessionLocal() as s:
        assert not s.get(Setting, "card_on") or not card_pay.status(s)["on"]


def test_newer_stripe_invoices_still_match(stripe, browser):
    uid = _customer("newapi", billing="monthly")
    with SessionLocal() as s:
        u = s.get(User, uid)
        u.stripe_customer, u.stripe_sub, u.stripe_status = "cus_n", "sub_n", "active"
        u.paid_until = utcnow()
        s.commit()
    _signed(browser, {"id": "evt_n", "type": "invoice.paid", "data": {"object": {
        "object": "invoice", "customer": "cus_n", "billing_reason": "subscription_cycle",
        "parent": {"subscription_details": {"subscription": "sub_n"}},
        "lines": {"data": [{"period": {"end": int(time.time()) + 30 * 86400}}]}}}})
    with SessionLocal() as s:
        assert s.get(User, uid).paid_until > utcnow() + timedelta(days=29)
