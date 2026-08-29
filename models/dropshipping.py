"""
Моделі дропшиппінгу: обліковий запис постачальника (CJ Dropshipping тощо),
прив'язка товару SmartShop до товару постачальника, і замовлення у
постачальника, що відповідає оплаченому Order.

Побудовано за тим самим паттерном, що й models/shipping.py::CarrierAccount:
- один обліковий запис постачальника на (store_id, supplier_type)
- credentials зберігаються ЗАШИФРОВАНИМИ (Fernet), як і у CarrierAccount
- store_id скрізь для мультитенантної ізоляції
"""
import json
import os
from datetime import datetime
from cryptography.fernet import Fernet, InvalidToken
from extensions import db

_fernet = None


def _get_fernet():
    """Лінива ініціалізація Fernet, за зразком models/shipping.py.

    Навмисно шукає окремий SUPPLIER_CREDENTIALS_KEY, але падає назад на
    CARRIER_CREDENTIALS_KEY (той самий, що вже використовується для DHL/UPS),
    щоб не змушувати заводити ще один секрет, якщо один спільний ключ
    шифрування прийнятний для проєкту.
    """
    global _fernet
    if _fernet is None:
        key = os.environ.get("SUPPLIER_CREDENTIALS_KEY") or os.environ.get("CARRIER_CREDENTIALS_KEY")
        if not key:
            raise RuntimeError(
                "SUPPLIER_CREDENTIALS_KEY (або CARRIER_CREDENTIALS_KEY) не "
                "налаштовано - неможливо зашифрувати/розшифрувати credentials "
                "постачальника."
            )
        _fernet = Fernet(key.encode() if isinstance(key, str) else key)
    return _fernet


class SupplierType:
    CJ = "cj"

    CHOICES = [CJ]
    LABELS = {CJ: "CJ Dropshipping"}


class SupplierOrderStatus:
    """Статус замовлення у постачальника (окремо від Order.status у SmartShop)."""
    PENDING = "pending"          # ще не відправлено постачальнику
    CREATED = "created"          # замовлення створено у постачальника
    PAID = "paid"                # оплачено з балансу постачальника
    SHIPPED = "shipped"          # постачальник відвантажив
    DELIVERED = "delivered"
    FAILED = "failed"            # не вдалося створити/оплатити - потрібна ручна дія
    CANCELLED = "cancelled"

    LABELS = {
        PENDING: "⏳ Очікує відправки постачальнику",
        CREATED: "📤 Створено у постачальника",
        PAID: "💳 Оплачено постачальнику",
        SHIPPED: "🚚 Відправлено постачальником",
        DELIVERED: "✔️ Доставлено",
        FAILED: "❌ Помилка - потрібна ручна дія",
        CANCELLED: "🚫 Скасовано",
    }


class SupplierAccount(db.Model):
    """Обліковий запис постачальника-дропшипера одного магазину.

    Один запис на (store_id, supplier_type) - як і CarrierAccount для
    перевізників. Кожен продавець платформи авторизується під власним
    акаунтом CJ (власний баланс, власний CJ-Access-Token) - токени різних
    продавців НІКОЛИ не змішуються.
    """
    __tablename__ = "supplier_accounts"
    __table_args__ = (
        db.UniqueConstraint("store_id", "supplier_type", name="uq_supplier_accounts_store_type"),
        {"extend_existing": True},
    )

    id = db.Column(db.Integer, primary_key=True)
    store_id = db.Column(db.Integer, db.ForeignKey("stores.id"), nullable=False, index=True)

    supplier_type = db.Column(db.String(20), nullable=False)  # cj, (пізніше: aliexpress_1688, csv_feed)
    is_enabled = db.Column(db.Boolean, default=True)
    is_sandbox = db.Column(db.Boolean, default=True)

    # Довготривалі credentials для повторної автентифікації (email + apiKey
    # для CJ) - зашифровані так само, як CarrierAccount.credentials.
    # Формат для CJ: {"email": "...", "api_key": "..."}
    _credentials_encrypted = db.Column("credentials_encrypted", db.Text, nullable=True)

    # Кешовані токени сесії - оновлюються провайдером після автентифікації /
    # рефрешу. Зберігаються в тому самому зашифрованому блобі, що й
    # credentials (окреме поле нижче), щоб не плодити ще одну колонку і не
    # губити токен між запитами (rate limit CJ - до 1000 запитів/добу,
    # тому кешування токена й каталогу критичне, а не опціональне).
    _tokens_encrypted = db.Column("tokens_encrypted", db.Text, nullable=True)

    # Склад/країна за замовчуванням для вибірки товарів CJ (напр. "CN", "DE")
    default_warehouse_country = db.Column(db.String(2), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f"<SupplierAccount {self.supplier_type} store={self.store_id}>"

    @property
    def supplier_label(self):
        return SupplierType.LABELS.get(self.supplier_type, self.supplier_type)

    @property
    def credentials(self):
        return self._decrypt(self._credentials_encrypted)

    @credentials.setter
    def credentials(self, value):
        self._credentials_encrypted = self._encrypt(value)

    @property
    def tokens(self):
        return self._decrypt(self._tokens_encrypted)

    @tokens.setter
    def tokens(self, value):
        self._tokens_encrypted = self._encrypt(value)
        # tokens - похідні дані, що часто оновлюються провайдером; окремий
        # commit тут не робимо навмисно - виклик коду відповідає за
        # db.session.commit() так само, як для credentials.

    @staticmethod
    def _encrypt(value):
        if value is None:
            return None
        payload = json.dumps(value).encode()
        return _get_fernet().encrypt(payload).decode()

    @staticmethod
    def _decrypt(raw):
        if not raw:
            return None
        try:
            decrypted = _get_fernet().decrypt(raw.encode())
            return json.loads(decrypted.decode())
        except InvalidToken:
            from flask import current_app
            current_app.logger.error(
                "Не вдалося розшифрувати дані SupplierAccount - невірний "
                "SUPPLIER_CREDENTIALS_KEY чи пошкоджені дані."
            )
            return None

    @staticmethod
    def get_enabled_for_store(store_id):
        return SupplierAccount.query.filter_by(store_id=store_id, is_enabled=True).all()

    @staticmethod
    def get_for_store_and_type(store_id, supplier_type):
        return SupplierAccount.query.filter_by(store_id=store_id, supplier_type=supplier_type).first()


class SupplierProductLink(db.Model):
    """Прив'язка товару SmartShop (models.product.Product) до конкретного
    товару/варіанта постачальника.

    Product у SmartShop не має власної моделі варіантів (один Product рядок
    = один продаваний товар) - тому одна прив'язка = один external_vid CJ.
    Якщо в майбутньому знадобляться варіанти на рівні SmartShop, це поле
    стане списком, а не одним записом.
    """
    __tablename__ = "supplier_product_links"
    __table_args__ = (
        db.UniqueConstraint("store_id", "product_id", name="uq_supplier_product_links_store_product"),
        {"extend_existing": True},
    )

    id = db.Column(db.Integer, primary_key=True)
    store_id = db.Column(db.Integer, db.ForeignKey("stores.id"), nullable=False, index=True)

    product_id = db.Column(db.Integer, db.ForeignKey("products.id"), nullable=False, index=True)
    supplier_account_id = db.Column(db.Integer, db.ForeignKey("supplier_accounts.id"), nullable=False)

    external_pid = db.Column(db.String(200), nullable=False)   # CJ product id (pid)
    external_vid = db.Column(db.String(200), nullable=True)    # CJ variant id (vid), якщо є варіанти
    external_sku = db.Column(db.String(200), nullable=True)    # CJ variantSku / productSku

    # Собівартість у постачальника на момент останньої синхронізації (USD,
    # як і CJ variantSellPrice) - порівнюється з Product.price для
    # обчислення маржі і попередження, якщо продавець продає собі в збиток.
    supplier_cost = db.Column(db.Float, nullable=True)
    supplier_cost_currency = db.Column(db.String(8), nullable=False, default="USD")

    last_synced_at = db.Column(db.DateTime, nullable=True)
    sync_error = db.Column(db.Text, nullable=True)  # текст останньої помилки синку, якщо була

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    product = db.relationship("Product", backref=db.backref("supplier_link", uselist=False))
    supplier_account = db.relationship("SupplierAccount", backref="product_links")

    def __repr__(self):
        return f"<SupplierProductLink product={self.product_id} external_pid={self.external_pid}>"

    @property
    def margin(self):
        """Маржа в абсолютних одиницях: ціна продажу мінус собівартість постачальника."""
        if self.supplier_cost is None or not self.product:
            return None
        return round(self.product.price - self.supplier_cost, 2)


class SupplierOrder(db.Model):
    """Замовлення, автоматично створене у постачальника після оплати Order.

    НЕ замінює WarehouseTask - це паралельний запис саме про бік
    постачальника (його ID замовлення, статус, трек). WarehouseTask
    лишається джерелом правди для складської/відвантажувальної частини
    процесу продавця; для дропшип-товарів tracking_number, отриманий тут,
    додатково копіюється в WarehouseTask.tracking_number тим самим шляхом,
    яким _auto_create_shipment() зараз пише DHL/UPS-трек (див.
    routes/checkout.py::_auto_place_supplier_order).
    """
    __tablename__ = "supplier_orders"
    __table_args__ = {"extend_existing": True}

    id = db.Column(db.Integer, primary_key=True)
    store_id = db.Column(db.Integer, db.ForeignKey("stores.id"), nullable=False, index=True)

    order_id = db.Column(db.Integer, db.ForeignKey("orders.id"), nullable=False, index=True)
    supplier_account_id = db.Column(db.Integer, db.ForeignKey("supplier_accounts.id"), nullable=False)

    external_order_id = db.Column(db.String(200), nullable=True)    # CJ orderId
    external_order_code = db.Column(db.String(200), nullable=True)  # CJ orderCode / shipmentOrderId

    status = db.Column(db.String(20), nullable=False, default=SupplierOrderStatus.PENDING)
    tracking_number = db.Column(db.String(200), nullable=True)
    carrier_name = db.Column(db.String(100), nullable=True)

    # Повне повідомлення помилки останньої невдалої спроби (для адмінки
    # магазину - щоб продавець розумів, чому замовлення не пішло
    # автоматично і без риття в логах сервера).
    error_message = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    order = db.relationship("Order", backref=db.backref("supplier_order", uselist=False))
    supplier_account = db.relationship("SupplierAccount")

    def __repr__(self):
        return f"<SupplierOrder order={self.order_id} status={self.status}>"

    @property
    def status_display(self):
        return SupplierOrderStatus.LABELS.get(self.status, self.status)

    def mark_failed(self, message):
        self.status = SupplierOrderStatus.FAILED
        self.error_message = message
        db.session.commit()
