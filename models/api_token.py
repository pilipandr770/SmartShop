"""
API-токени магазину (доступ зовнішніх агентів, напр. ШІ-фрилансера Felix,
до налаштування вітрини через /api/v1).

Безпека:
- у БД зберігається лише SHA-256 хеш токена; сам токен показується власнику
  один раз при створенні;
- кожен токен прив'язаний до одного магазину (store_id) і має обмежені
  права (scopes) та обов'язковий термін дії;
- через API немає доступу до замовлень, клієнтів, користувачів, оплат,
  Stripe, юридичних/B2B-налаштувань і нічого не видаляється.
"""
import hashlib
import secrets
from datetime import datetime, timedelta

from extensions import db

TOKEN_PREFIX = "ssk_"

SCOPE_READ = "read"
SCOPE_CATALOG_WRITE = "catalog:write"
SCOPE_CONTENT_WRITE = "content:write"
# Opt-in: switches of the AI seller/blogger and their automation (costs the platform money).
SCOPE_AUTOMATION_WRITE = "automation:write"
ALL_SCOPES = (SCOPE_READ, SCOPE_CATALOG_WRITE, SCOPE_CONTENT_WRITE, SCOPE_AUTOMATION_WRITE)

ALLOWED_EXPIRY_DAYS = (1, 7, 30, 90)
MAX_ACTIVE_TOKENS_PER_STORE = 10


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ApiToken(db.Model):
    __tablename__ = "api_tokens"

    id = db.Column(db.Integer, primary_key=True)
    store_id = db.Column(db.Integer, db.ForeignKey("stores.id"), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    token_hash = db.Column(db.String(64), nullable=False, unique=True)
    prefix = db.Column(db.String(16), nullable=False)
    scopes = db.Column(db.String(200), nullable=False, default=SCOPE_READ)
    created_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    last_used_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)

    store = db.relationship("Store", lazy="joined")

    def __repr__(self):
        return f"<ApiToken {self.prefix}… store={self.store_id}>"

    @property
    def scope_list(self):
        return [s for s in (self.scopes or "").split() if s in ALL_SCOPES]

    def has_scope(self, scope):
        return scope in self.scope_list

    @property
    def is_expired(self):
        return self.expires_at <= datetime.utcnow()

    @property
    def is_usable(self):
        return self.revoked_at is None and not self.is_expired

    @classmethod
    def issue(cls, store_id, name, scopes, days, user_id=None):
        """Створює токен. Повертає (token_row, raw_token) - raw показати один раз."""
        raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
        clean_scopes = [s for s in ALL_SCOPES if s in set(scopes)]
        if SCOPE_READ not in clean_scopes:
            clean_scopes.insert(0, SCOPE_READ)
        row = cls(
            store_id=store_id,
            name=(name or "API").strip()[:100] or "API",
            token_hash=hash_token(raw),
            prefix=raw[:12],
            scopes=" ".join(clean_scopes),
            created_by_user_id=user_id,
            expires_at=datetime.utcnow() + timedelta(days=days),
        )
        db.session.add(row)
        return row, raw

    @classmethod
    def find_usable(cls, raw):
        if not raw or not raw.startswith(TOKEN_PREFIX) or len(raw) > 100:
            return None
        row = cls.query.filter_by(token_hash=hash_token(raw)).first()
        if row is None or not row.is_usable:
            return None
        return row

    @classmethod
    def active_count(cls, store_id):
        now = datetime.utcnow()
        return cls.query.filter(
            cls.store_id == store_id,
            cls.revoked_at.is_(None),
            cls.expires_at > now,
        ).count()
