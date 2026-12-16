"""
Партнерські промокоди платформи (за зразком SOC/KIChatPro): знижка новому
магазину на ПЕРШИЙ платіж підписки + облік комісії партнеру (напр. ШІ-агенту
Felix). Код видає лише оператор платформи (/platform-admin/promos).

Купон Stripe: duration="repeating", duration_in_months=1. Не "once": у
SmartShop є пробний період, і купон "once" згорів би на нульовому рахунку
пробного періоду. Один місяць від старту підписки покриває перший платний
рахунок після 7-денного тріалу і жодного наступного.
"""
from datetime import datetime

from extensions import db


class PromoCode(db.Model):
    __tablename__ = "promo_codes"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(40), unique=True, nullable=False)
    percent_off = db.Column(db.Integer, nullable=False)              # знижка новому клієнту на перший платіж, %
    commission_percent = db.Column(db.Integer, nullable=False, default=0)  # партнеру, % від першого платежу без ПДВ
    payee_name = db.Column(db.String(200), nullable=False, default="")
    payee_email = db.Column(db.String(200), nullable=False, default="")
    note = db.Column(db.String(300), nullable=False, default="")
    max_redemptions = db.Column(db.Integer, nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True)
    stripe_coupon_id = db.Column(db.String(64), nullable=True)
    stripe_promotion_id = db.Column(db.String(64), nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def usable(self):
        return bool(self.active and self.stripe_promotion_id
                    and (self.expires_at is None or self.expires_at > datetime.utcnow()))


class PromoRedemption(db.Model):
    """Перший платний рахунок магазину зі знижкою за кодом. Статуси комісії:
    none (без комісії) | pending (чекає PROMO_HOLD_DAYS - вікно повернення) |
    approved (до виплати) | paid | void (повернення, спір, самозапрошення)."""
    __tablename__ = "promo_redemptions"

    id = db.Column(db.Integer, primary_key=True)
    promo_id = db.Column(db.Integer, db.ForeignKey("promo_codes.id"), nullable=False, index=True)
    store_id = db.Column(db.Integer, db.ForeignKey("stores.id"), nullable=False, unique=True)  # лише перший платіж магазину
    invoice_id = db.Column(db.String(120), unique=True, nullable=False)
    payment_intent = db.Column(db.String(80), nullable=True, index=True)
    charge_id = db.Column(db.String(80), nullable=True, index=True)
    amount_total = db.Column(db.Integer, nullable=False, default=0)     # центи, як списано (з ПДВ)
    amount_tax = db.Column(db.Integer, nullable=False, default=0)
    amount_discount = db.Column(db.Integer, nullable=False, default=0)
    net_cents = db.Column(db.Integer, nullable=False, default=0)        # база комісії: списано без ПДВ
    commission_percent = db.Column(db.Integer, nullable=False, default=0)
    commission_cents = db.Column(db.Integer, nullable=False, default=0)
    status = db.Column(db.String(12), nullable=False, default="pending")
    void_reason = db.Column(db.String(60), nullable=False, default="")
    eligible_at = db.Column(db.DateTime, nullable=True)
    paid_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    promo = db.relationship("PromoCode", lazy=True)
    store = db.relationship("Store", lazy=True)
