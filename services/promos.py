"""
Партнерські промокоди (логіка без маршрутів). Перенесено з SOC/KIChatPro і
пристосовано до SmartShop: підписка з пробним періодом, тому комісія
рахується не з checkout.session.completed (там 0 € за тріал), а з першого
ОПЛАЧЕНОГО рахунку (invoice.paid) зі знижкою.

Гроші партнеру виплачує людина вручну; тут лише облік.
"""
import calendar
import re
from datetime import datetime, timedelta

from flask import current_app

from extensions import db
from models.promo import PromoCode, PromoRedemption

CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,31}$")
MAX_DISCOUNT = 50          # верхня межа, щоб опечатка не роздала 100 %
MAX_COMMISSION = 50
HOLD_DAYS_DEFAULT = 30     # вікно повернення/спору перед "до виплати"


def normalize(code):
    return (code or "").strip().upper()


def find_usable(code):
    code = normalize(code)
    if not CODE_RE.match(code):
        return None
    promo = PromoCode.query.filter_by(code=code).first()
    return promo if promo is not None and promo.usable else None


# ---------------------------------------------------------------- тонкі обгортки над Stripe (у тестах підміняються)

def _stripe():
    import stripe
    stripe.api_key = current_app.config["STRIPE_SECRET_KEY"]
    return stripe


def _create_stripe_promo(code, percent_off, max_redemptions, expires_at):
    s = _stripe()
    coupon = s.Coupon.create(percent_off=percent_off, duration="repeating", duration_in_months=1,
                             name=f"SmartShop {code}"[:40])
    params = dict(coupon=coupon["id"], code=code, restrictions={"first_time_transaction": True})
    if max_redemptions:
        params["max_redemptions"] = max_redemptions
    if expires_at:
        params["expires_at"] = calendar.timegm(expires_at.utctimetuple())
    promo = s.PromotionCode.create(**params)
    return coupon["id"], promo["id"]


def _deactivate_stripe_promo(promotion_id):
    _stripe().PromotionCode.modify(promotion_id, active=False)


# ---------------------------------------------------------------- видача і вимкнення

def create_code(*, code, percent_off, commission_percent=0, payee_name="", payee_email="", note="",
                max_redemptions=None, expires_at=None):
    """Створює код у Stripe і в нас. Повертає (код, "") або (None, текст помилки)."""
    code = normalize(code)
    try:
        percent_off, commission_percent = int(percent_off), int(commission_percent or 0)
        max_redemptions = int(max_redemptions) if max_redemptions not in (None, "") else None
    except (TypeError, ValueError):
        return None, "Відсотки і ліміт мають бути цілими числами."
    payee_email = (payee_email or "").strip().lower()
    if not CODE_RE.match(code):
        return None, "Код: 3–32 символи, латиниця, цифри, «-» і «_»."
    if not 1 <= percent_off <= MAX_DISCOUNT:
        return None, f"Знижка клієнту: від 1 до {MAX_DISCOUNT} %."
    if not 0 <= commission_percent <= MAX_COMMISSION:
        return None, f"Комісія партнеру: від 0 до {MAX_COMMISSION} %."
    if commission_percent and ("@" not in payee_email or not (payee_name or "").strip()):
        return None, "Для комісії вкажіть ім'я та e-mail отримувача."
    if max_redemptions is not None and max_redemptions < 1:
        return None, "Ліміт використань має бути не менше 1."
    if PromoCode.query.filter_by(code=code).first():
        return None, "Такий код уже є."
    try:
        coupon_id, promotion_id = _create_stripe_promo(code, percent_off, max_redemptions, expires_at)
    except Exception as exc:
        current_app.logger.warning("stripe promo create failed: %s", exc)
        return None, "Stripe не створив код (перевірте ключ і що такого коду там немає)."
    promo = PromoCode(code=code, percent_off=percent_off, commission_percent=commission_percent,
                      payee_name=(payee_name or "").strip()[:200], payee_email=payee_email[:200],
                      note=(note or "").strip()[:300], max_redemptions=max_redemptions, expires_at=expires_at,
                      stripe_coupon_id=coupon_id, stripe_promotion_id=promotion_id)
    db.session.add(promo)
    db.session.commit()
    return promo, ""


def deactivate(promo):
    if promo.stripe_promotion_id:
        try:
            _deactivate_stripe_promo(promo.stripe_promotion_id)
        except Exception as exc:
            current_app.logger.warning("stripe promo deactivate failed: %s", exc)
            return False
    promo.active = False
    db.session.commit()
    return True


# ---------------------------------------------------------------- облік після першого платежу

def _is_self(store, promo):
    """Партнер не отримує комісію за власний магазин (той самий e-mail власника)."""
    owner = getattr(store, "owner", None)
    return bool(owner and promo.payee_email and (owner.email or "").lower() == promo.payee_email)


def record_invoice_paid(store, invoice):
    """Викликається з webhook invoice.paid. Ідемпотентно; лише перший платний
    рахунок магазину зі знижкою за нашим кодом."""
    if store is None or not store.promo_code_id:
        return None
    inv_id = invoice.get("id") or ""
    paid = int(invoice.get("amount_paid") or 0)
    if not inv_id or paid <= 0:
        return None                                   # нульовий рахунок пробного періоду
    if PromoRedemption.query.filter((PromoRedemption.store_id == store.id) |
                                    (PromoRedemption.invoice_id == inv_id)).first():
        return None
    discount = sum(int(d.get("amount") or 0) for d in (invoice.get("total_discount_amounts") or []))
    if discount <= 0:
        return None                                   # знижка не спрацювала (напр. не перша покупка в Stripe)
    promo = db.session.get(PromoCode, store.promo_code_id)
    if promo is None:
        return None
    tax = invoice_tax(invoice)
    net = max(paid - tax, 0)
    pct = promo.commission_percent if promo.payee_email else 0
    row = PromoRedemption(promo_id=promo.id, store_id=store.id, invoice_id=inv_id,
                          payment_intent=invoice.get("payment_intent") or None, charge_id=invoice.get("charge") or None,
                          amount_total=paid, amount_tax=tax, amount_discount=discount, net_cents=net,
                          commission_percent=pct, commission_cents=net * pct // 100)
    if not pct:
        row.status = "none"
    elif _is_self(store, promo):
        row.status, row.void_reason = "void", "self"
    else:
        hold = current_app.config.get("PROMO_HOLD_DAYS", HOLD_DAYS_DEFAULT)
        row.status, row.eligible_at = "pending", datetime.utcnow() + timedelta(days=hold)
    db.session.add(row)
    db.session.commit()
    current_app.logger.info("promo redeemed code=%s store=%s status=%s commission=%s",
                            promo.code, store.id, row.status, row.commission_cents)
    return row


def invoice_tax(invoice):
    """ПДВ рахунку для старих (tax, total_tax_amounts) і нових (total_taxes) версій API Stripe."""
    if invoice.get("tax") is not None:
        return int(invoice.get("tax") or 0)
    for key in ("total_taxes", "total_tax_amounts"):
        if invoice.get(key):
            return sum(int(t.get("amount") or 0) for t in invoice[key])
    return 0


def invoice_subscription_id(invoice):
    """id підписки рахунку: поле subscription (старі версії API) або parent.subscription_details (нові)."""
    sub = invoice.get("subscription")
    if not sub:
        sub = (((invoice.get("parent") or {}).get("subscription_details") or {}).get("subscription"))
    if isinstance(sub, dict):
        sub = sub.get("id")
    return sub or None


def void_by_payment(*, payment_intent=None, charge_id=None, reason="refund"):
    """Повернення або спір: невиплачена комісія скасовується."""
    q = PromoRedemption.query.filter(PromoRedemption.status.in_(("pending", "approved")))
    conds = []
    if payment_intent:
        conds.append(PromoRedemption.payment_intent == payment_intent)
    if charge_id:
        conds.append(PromoRedemption.charge_id == charge_id)
    if not conds:
        return 0
    rows = q.filter(db.or_(*conds)).all()
    for r in rows:
        r.status, r.void_reason = "void", reason
    if rows:
        db.session.commit()
    return len(rows)


def approve_due():
    now = datetime.utcnow()
    rows = PromoRedemption.query.filter(PromoRedemption.status == "pending", PromoRedemption.eligible_at <= now).all()
    for r in rows:
        r.status = "approved"
    if rows:
        db.session.commit()
    return len(rows)


def redemption_count(promo):
    return PromoRedemption.query.filter_by(promo_id=promo.id).count()
