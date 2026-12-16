"""
Партнерські промокоди: видача (Stripe підмінено), реєстрація магазину з кодом,
облік комісії з першого ОПЛАЧЕНОГО рахунку, повернення, сторінка оператора.
"""
import json
from datetime import datetime, timedelta

import pytest

from extensions import db
from models.promo import PromoCode, PromoRedemption
from models.store import Store, StoreSubscriptionStatus
from models.user import User, UserRole
from services import promos

from .conftest import unique_email, login_as
from .test_webhook import _sign


@pytest.fixture()
def fake_stripe(monkeypatch):
    calls = {"n": 0}

    def create(code, percent_off, max_redemptions, expires_at):
        calls["n"] += 1
        return f"coupon_{calls['n']}", f"promo_{code}_{calls['n']}"
    monkeypatch.setattr(promos, "_create_stripe_promo", create)
    monkeypatch.setattr(promos, "_deactivate_stripe_promo", lambda pid: None)
    return calls


def _code(app, code, commission=25, payee="felix@example.com"):
    with app.app_context():
        p, err = promos.create_code(code=code, percent_off=25, commission_percent=commission,
                                    payee_name="Felix", payee_email=payee)
        assert p is not None, err
        return p.id


def _store(app, promo_id, owner_email=None):
    with app.app_context():
        owner = User(email=owner_email or unique_email("promo"), role=UserRole.STORE_OWNER.value, is_verified=True)
        owner.set_password("TestPass123!")
        db.session.add(owner)
        db.session.flush()
        s = Store(name="Promo shop", slug="promo-" + unique_email("")[:8], owner_user_id=owner.id,
                  subscription_status=StoreSubscriptionStatus.TRIALING, promo_code_id=promo_id,
                  stripe_subscription_id="sub_" + unique_email("")[:10], stripe_customer_id="cus_x")
        db.session.add(s)
        db.session.commit()
        return s.id, s.stripe_subscription_id


def _post_event(app, client, default_store, etype, obj):
    payload = json.dumps({"id": "evt_" + etype, "type": etype, "data": {"object": obj}}).encode()
    return client.post("/webhook/stripe", data=payload, content_type="application/json",
                       headers={"Host": f"{default_store.slug}.localhost",
                                "Stripe-Signature": _sign(app.config["STRIPE_WEBHOOK_SECRET"], payload)})


def test_create_code_validation(app, fake_stripe):
    with app.app_context():
        for kw in ({"code": "x"}, {"code": "TOO-MUCH", "percent_off": 90},
                   {"code": "NOPAYEE", "commission_percent": 10, "payee_email": ""},
                   {"code": "BADCOMM", "commission_percent": 70, "payee_name": "a", "payee_email": "a@b.de"}):
            args = {"percent_off": 25, **kw}
            p, err = promos.create_code(**args)
            assert p is None and err
        p, _ = promos.create_code(code="felix-t1", percent_off=25)
        assert p.code == "FELIX-T1" and promos.find_usable("felix-t1").id == p.id
        assert promos.create_code(code="FELIX-T1", percent_off=10)[0] is None
        promos.deactivate(p)
        assert promos.find_usable("FELIX-T1") is None


def test_first_paid_invoice_records_commission_once(app, client, default_store, fake_stripe):
    pid = _code(app, "FLX-A")
    store_id, sub = _store(app, pid)
    trial = {"id": "in_trial_a", "subscription": sub, "amount_paid": 0, "total_discount_amounts": []}
    assert _post_event(app, client, default_store, "invoice.paid", trial).status_code == 200
    paid = {"id": "in_paid_a", "subscription": sub, "customer": "cus_x", "amount_paid": 2261, "tax": 361,
            "payment_intent": "pi_a", "charge": "ch_a", "total_discount_amounts": [{"amount": 754}]}
    assert _post_event(app, client, default_store, "invoice.paid", paid).status_code == 200
    second = {**paid, "id": "in_paid_a2", "total_discount_amounts": []}
    _post_event(app, client, default_store, "invoice.paid", second)
    with app.app_context():
        rows = PromoRedemption.query.filter_by(store_id=store_id).all()
        assert len(rows) == 1
        r = rows[0]
        assert r.net_cents == 1900 and r.commission_cents == 475 and r.status == "pending"
        assert r.eligible_at > datetime.utcnow() + timedelta(days=29)


def test_new_api_invoice_shape(app, client, default_store, fake_stripe):
    pid = _code(app, "FLX-NEW")
    store_id, sub = _store(app, pid)
    inv = {"id": "in_new", "parent": {"subscription_details": {"subscription": sub}}, "amount_paid": 1190,
           "total_taxes": [{"amount": 190}], "total_discount_amounts": [{"amount": 400}]}
    _post_event(app, client, default_store, "invoice.paid", inv)
    with app.app_context():
        r = PromoRedemption.query.filter_by(store_id=store_id).one()
        assert r.net_cents == 1000 and r.commission_cents == 250


def test_refund_voids_and_self_referral(app, client, default_store, fake_stripe):
    pid = _code(app, "FLX-R")
    store_id, sub = _store(app, pid)
    _post_event(app, client, default_store, "invoice.paid",
                {"id": "in_r", "subscription": sub, "amount_paid": 1000, "tax": 0, "payment_intent": "pi_r",
                 "total_discount_amounts": [{"amount": 300}]})
    _post_event(app, client, default_store, "charge.refunded", {"id": "ch_r", "payment_intent": "pi_r"})
    pid2 = _code(app, "FLX-SELF", payee="owner-self@example.com")
    store2, sub2 = _store(app, pid2, owner_email="owner-self@example.com")
    _post_event(app, client, default_store, "invoice.paid",
                {"id": "in_s", "subscription": sub2, "amount_paid": 1000, "tax": 0,
                 "total_discount_amounts": [{"amount": 300}]})
    with app.app_context():
        assert PromoRedemption.query.filter_by(store_id=store_id).one().void_reason == "refund"
        assert PromoRedemption.query.filter_by(store_id=store2).one().void_reason == "self"


def test_approve_due(app, fake_stripe):
    pid = _code(app, "FLX-DUE")
    store_id, _ = _store(app, pid)
    with app.app_context():
        db.session.add(PromoRedemption(promo_id=pid, store_id=store_id, invoice_id="in_due", net_cents=100,
                                       commission_percent=25, commission_cents=25, status="pending",
                                       eligible_at=datetime.utcnow() - timedelta(days=1)))
        db.session.commit()
        assert promos.approve_due() >= 1
        assert PromoRedemption.query.filter_by(invoice_id="in_due").one().status == "approved"


def test_signup_with_code(app, client, fake_stripe):
    _code(app, "FLX-SIGN")
    page = client.get("/signup?promo=FLX-SIGN").get_data(as_text=True)
    assert 'value="FLX-SIGN"' in page
    form = {"store_name": "Code Shop", "slug": "code" + unique_email("x")[2:8], "email": unique_email("sign"),
            "password": "TestPass123!", "password_confirm": "TestPass123!", "plan": "starter",
            "business_purpose_confirmed": "on", "terms_accepted": "on"}
    r = client.post("/signup", data={**form, "promo_code": "NOPE-CODE"})
    assert "Промокод" in r.get_data(as_text=True) or r.status_code == 200
    with app.app_context():
        assert Store.query.filter_by(slug=form["slug"]).first() is None
    client.post("/signup", data={**form, "promo_code": "flx-sign"})
    with app.app_context():
        s = Store.query.filter_by(slug=form["slug"]).one()
        assert s.promo_code_id == PromoCode.query.filter_by(code="FLX-SIGN").one().id


def test_platform_page_requires_owner(app, client, fake_stripe):
    with app.app_context():
        u = User(email=unique_email("plat"), role=UserRole.PLATFORM_OWNER.value, is_verified=True)
        u.set_password("TestPass123!")
        db.session.add(u)
        db.session.commit()
        other = User(email=unique_email("noplat"), role=UserRole.STORE_OWNER.value, is_verified=True)
        other.set_password("TestPass123!")
        db.session.add(other)
        db.session.commit()
        uid, oid = u.id, other.id
    c2 = app.test_client()
    with app.app_context():
        login_as(c2, db.session.get(User, oid))
    assert c2.get("/platform-admin/promos").status_code in (302, 403)
    with app.app_context():
        login_as(client, db.session.get(User, uid))
    r = client.post("/platform-admin/promos", data={"code": "FLX-UI", "percent_off": "25",
                                                    "commission_percent": "25", "payee_name": "Felix",
                                                    "payee_email": "felix@example.com"})
    assert r.status_code == 302
    page = client.get("/platform-admin/promos").get_data(as_text=True)
    assert "FLX-UI" in page
