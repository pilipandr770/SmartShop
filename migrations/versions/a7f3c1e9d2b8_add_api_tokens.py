"""Add api_tokens table (scoped store API tokens for external agents)

Revision ID: a7f3c1e9d2b8
Revises: f209a3c8e412
Create Date: 2026-12-15 12:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "a7f3c1e9d2b8"
down_revision = "f209a3c8e412"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    conn.execute(sa.text(
        """
        CREATE TABLE IF NOT EXISTS api_tokens (
            id SERIAL PRIMARY KEY,
            store_id INTEGER NOT NULL REFERENCES stores(id),
            name VARCHAR(100) NOT NULL,
            token_hash VARCHAR(64) NOT NULL UNIQUE,
            prefix VARCHAR(16) NOT NULL,
            scopes VARCHAR(200) NOT NULL DEFAULT 'read',
            created_by_user_id INTEGER REFERENCES users(id),
            created_at TIMESTAMP NOT NULL,
            expires_at TIMESTAMP NOT NULL,
            last_used_at TIMESTAMP,
            revoked_at TIMESTAMP
        )
        """
    ))
    conn.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_api_tokens_store_id ON api_tokens (store_id)"
    ))


def downgrade():
    conn = op.get_bind()
    conn.execute(sa.text("DROP TABLE IF EXISTS api_tokens"))
