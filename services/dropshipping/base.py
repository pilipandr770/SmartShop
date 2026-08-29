"""
Базовий інтерфейс для постачальників дропшиппінгу (CJ Dropshipping,
пізніше - 1688, власний CSV-фід тощо).

Побудовано за зразком services/shipping/base.py: кожен провайдер реалізує
fetch_products() / fetch_product_details() / create_order() /
get_tracking(), і кожен метод кидає SupplierProviderError при будь-якій
помилці (мережа, авторизація, недостатній баланс, товар закінчився тощо).
Виклики з боку checkout завжди обгортаються try/except - збій постачальника
ніколи не повинен ламати підтвердження оплати клієнту (аналогічно
_auto_create_shipment() в routes/checkout.py).
"""
from dataclasses import dataclass, field
from typing import Optional


class SupplierProviderError(Exception):
    """Помилка при зверненні до API постачальника."""
    pass


class SupplierAuthError(SupplierProviderError):
    """Не вдалося автентифікуватись / токен недійсний навіть після рефрешу."""
    pass


class SupplierOutOfStockError(SupplierProviderError):
    """Товару немає в наявності у постачальника на момент створення замовлення."""
    pass


@dataclass
class SupplierVariant:
    """Один варіант товару постачальника (= один можливий Product у SmartShop)."""
    external_vid: str
    sku: str
    name: str
    cost_price: float          # собівартість, у валюті постачальника (USD для CJ)
    currency: str = "USD"
    weight_g: Optional[float] = None
    image_url: Optional[str] = None
    inventory: Optional[int] = None  # None = невідомо / не запитувалось


@dataclass
class SupplierProduct:
    """Товар постачальника з каталогу - з варіантами, якщо є."""
    external_pid: str
    name: str
    sku: str
    image_url: Optional[str]
    base_cost_price: float
    currency: str = "USD"
    variants: list = field(default_factory=list)  # list[SupplierVariant]
    category_name: Optional[str] = None
    delivery_days: Optional[str] = None  # напр. "3-5"


@dataclass
class SupplierOrderLine:
    """Одна позиція для create_order() - товар з кошика покупця, вже
    прив'язаний до конкретного варіанта постачальника."""
    external_vid: str
    quantity: int


@dataclass
class SupplierOrderResult:
    """Результат створення замовлення у постачальника."""
    external_order_id: str
    external_order_code: str
    status: str                 # сирий статус постачальника, до нашого SupplierOrderStatus
    tracking_number: Optional[str] = None
    carrier_name: Optional[str] = None


@dataclass
class SupplierAddress:
    """Уніфікована адреса доставки для create_order() - той самий формат,
    що й Address у services/shipping/base.py, щоб не плодити варіації."""
    name: str
    street: str
    city: str
    postal_code: str
    country_code: str  # ISO2
    phone: str = ""
    email: str = ""

    @staticmethod
    def from_order(order):
        """Будує SupplierAddress напряму з моделі Order (models/order.py)."""
        return SupplierAddress(
            name=order.customer_name or "",
            street=order.shipping_address or "",
            city=order.shipping_city or "",
            postal_code=order.shipping_postal_code or "",
            country_code=(order.shipping_country or "").upper(),
            phone=order.customer_phone or "",
            email=order.customer_email or "",
        )


class SupplierProvider:
    """Абстрактний інтерфейс провайдера-постачальника дропшиппінгу."""

    def __init__(self, credentials: dict, tokens: dict = None, is_sandbox: bool = True):
        self.credentials = credentials or {}
        self.tokens = tokens or {}
        self.is_sandbox = is_sandbox
        # Якщо провайдер під час роботи оновлює self.tokens (напр. після
        # рефрешу токена), викликаючий код (registry.build_provider /
        # роут) повинен прочитати provider.tokens ПІСЛЯ виклику і зберегти
        # їх назад у SupplierAccount.tokens + db.session.commit().
        self.tokens_changed = False

    def fetch_products(self, keyword: str = None, page: int = 1, page_size: int = 20) -> list:
        """Повертає list[SupplierProduct] - для екрану вибору товарів в кабінеті."""
        raise NotImplementedError

    def fetch_product_details(self, external_pid: str) -> SupplierProduct:
        """Повна картка товару з усіма варіантами - для прив'язки до конкретного Product."""
        raise NotImplementedError

    def create_order(self, lines: list, address: SupplierAddress, reference: str) -> SupplierOrderResult:
        """Створює замовлення у постачальника і оплачує його з балансу
        продавця. lines: list[SupplierOrderLine]. reference - унікальний
        ідентифікатор замовлення SmartShop (order.order_number), щоб
        уникнути дублікатів при повторних спробах."""
        raise NotImplementedError

    def get_order_status(self, external_order_id: str) -> dict:
        """Повертає сирий статус замовлення у постачальника."""
        raise NotImplementedError

    def get_tracking(self, external_order_id: str) -> dict:
        """Повертає {"tracking_number": ..., "carrier_name": ...} або {} якщо ще не відвантажено."""
        raise NotImplementedError
