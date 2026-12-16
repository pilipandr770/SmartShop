"""Add partner promo codes (promo_codes, promo_redemptions, stores.promo_code_id)

Revision ID: c5d1e7a3b9f2
Revises: a7f3c1e9d2b8
Create Date: 2026-12-16 23:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "c5d1e7a3b9f2"
down_revision = "a7f3c1e9d2b8"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    conn.execute(sa.text(
        """
        CREATE TABLE IF NOT EXISTS promo_codes (
            id SERIAL PRIMARY KEY,
            code VARCHAR(40) NOT NULL UNIQUE,
            percent_off INTEGER NOT NULL,
            commission_percent INTEGER NOT NULL DEFAULT 0,
            payee_name VARCHAR(200) NOT NULL DEFAULT '',
            payee_email VARCHAR(200) NOT NULL DEFAULT '',
            note VARCHAR(300) NOT NULL DEFAULT '',
            max_redemptions INTEGER,
            expires_at TIMESTAMP,
            stripe_coupon_id VARCHAR(64),
            stripe_promotion_id VARCHAR(64),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP
        )
        """
    ))
    conn.execute(sa.text(
        """
        CREATE TABLE IF NOT EXISTS promo_redemptions (
            id SERIAL PRIMARY KEY,
            promo_id INTEGER NOT NULL REFERENCES promo_codes(id),
            store_id INTEGER NOT NULL UNIQUE REFERENCES stores(id),
            invoice_id VARCHAR(120) NOT NULL UNIQUE,
            payment_intent VARCHAR(80),
            charge_id VARCHAR(80),
            amount_total INTEGER NOT NULL DEFAULT 0,
            amount_tax INTEGER NOT NULL DEFAULT 0,
            amount_discount INTEGER NOT NULL DEFAULT 0,
            net_cents INTEGER NOT NULL DEFAULT 0,
            commission_percent INTEGER NOT NULL DEFAULT 0,
            commission_cents INTEGER NOT NULL DEFAULT 0,
            status VARCHAR(12) NOT NULL DEFAULT 'pending',
            void_reason VARCHAR(60) NOT NULL DEFAULT '',
            eligible_at TIMESTAMP,
            paid_at TIMESTAMP,
            created_at TIMESTAMP
        )
        """
    ))
    conn.execute(sa.text("CREATE INDEX IF NOT EXISTS ix_promo_redemptions_promo_id ON promo_redemptions (promo_id)"))
    conn.execute(sa.text("CREATE INDEX IF NOT EXISTS ix_promo_redemptions_payment_intent ON promo_redemptions (payment_intent)"))
    conn.execute(sa.text("CREATE INDEX IF NOT EXISTS ix_promo_redemptions_charge_id ON promo_redemptions (charge_id)"))
    conn.execute(sa.text("ALTER TABLE stores ADD COLUMN IF NOT EXISTS promo_code_id INTEGER REFERENCES promo_codes(id)"))


def downgrade():
    conn = op.get_bind()
    conn.execute(sa.text("ALTER TABLE stores DROP COLUMN IF EXISTS promo_code_id"))
    conn.execute(sa.text("DROP TABLE IF EXISTS promo_redemptions"))
    conn.execute(sa.text("DROP TABLE IF EXISTS promo_codes"))
