"""
Фабрика провайдерів дропшиппінгу: бере активні SupplierAccount магазину і
повертає готові до використання екземпляри SupplierProvider.

Побудовано за зразком services/shipping/registry.py. Магазин без жодного
налаштованого постачальника отримує порожній список - це навмисний
"opt-in" фолбек: товари без SupplierProductLink обробляються так само, як
і зараз (звичайний WarehouseTask, ручна комплектація).
"""
from models.dropshipping import SupplierAccount, SupplierType
from extensions import db
from .cj_provider import CJProvider

_PROVIDER_CLASSES = {
    SupplierType.CJ: CJProvider,
}


def build_provider(account: SupplierAccount):
    """Створює SupplierProvider для одного SupplierAccount.

    ВАЖЛИВО: після виклику методів провайдера, що можуть оновити токен
    (створення замовлення, запит каталогу після протермінованого токена),
    виклик має перевірити provider.tokens_changed і, якщо True, зберегти
    provider.tokens назад в account.tokens + db.session.commit() - інакше
    кожен запит буде заново логінитись і швидко вичерпає добовий ліміт
    запитів CJ.
    """
    provider_cls = _PROVIDER_CLASSES.get(account.supplier_type)
    if provider_cls is None:
        return None
    return provider_cls(account.credentials, account.tokens, account.is_sandbox)


def persist_tokens_if_changed(account: SupplierAccount, provider) -> None:
    """Викликати після кожної операції з provider, яка могла оновити токен."""
    if getattr(provider, "tokens_changed", False):
        account.tokens = provider.tokens
        db.session.commit()


def get_enabled_providers(store_id):
    """Повертає [(SupplierAccount, SupplierProvider), ...] для активних акаунтів магазину."""
    accounts = SupplierAccount.get_enabled_for_store(store_id)
    result = []
    for account in accounts:
        provider = build_provider(account)
        if provider is not None:
            result.append((account, provider))
    return result


def get_provider_for_type(store_id, supplier_type):
    """Повертає (SupplierAccount, SupplierProvider) для конкретного типу
    постачальника магазину, або (None, None)."""
    account = SupplierAccount.query.filter_by(
        store_id=store_id, supplier_type=supplier_type, is_enabled=True
    ).first()
    if account is None:
        return None, None
    return account, build_provider(account)
