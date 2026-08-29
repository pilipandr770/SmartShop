"""
routes/dropshipping.py

Кабінет продавця: підключення постачальника (CJ Dropshipping), перегляд
його каталогу, прив'язка товару постачальника до існуючого/нового Product.

Побудовано за зразком routes/admin_settings.py (розділ Shipping): та сама
структура "список -> форма додавання -> збереження", той самий
@admin_required, той самий g.store.
"""
from flask import Blueprint, request, redirect, url_for, flash, render_template, g, jsonify
from flask_babel import gettext as _

from extensions import db
from services.admin_auth import admin_required

dropshipping_bp = Blueprint("dropshipping", __name__)


# =========================================================================
# Обліковий запис постачальника
# =========================================================================

@dropshipping_bp.route("/admin/dropshipping", methods=["GET"])
@admin_required
def dropshipping_home():
    """Головна сторінка розділу: якщо постачальник не підключено - форма
    підключення; якщо підключено - каталог + список прив'язаних товарів."""
    from models.dropshipping import SupplierAccount, SupplierType, SupplierProductLink

    account = SupplierAccount.get_for_store_and_type(g.store.id, SupplierType.CJ)
    linked_count = 0
    if account:
        linked_count = SupplierProductLink.query.filter_by(
            store_id=g.store.id, supplier_account_id=account.id
        ).count()

    return render_template(
        "admin/dropshipping_settings.html",
        account=account,
        linked_count=linked_count,
        supplier_labels=SupplierType.LABELS,
    )


@dropshipping_bp.route("/admin/dropshipping/connect", methods=["GET", "POST"])
@admin_required
def dropshipping_connect():
    """Підключити CJ Dropshipping - зберегти email/api_key (аналог
    admin_shipping_account_new у routes/admin_settings.py)."""
    from models.dropshipping import SupplierAccount, SupplierType

    if SupplierAccount.get_for_store_and_type(g.store.id, SupplierType.CJ):
        flash(_("CJ Dropshipping вже підключено для цього магазину."), "warning")
        return redirect(url_for(".dropshipping_home"))

    if request.method == "POST":
        email = request.form.get("cj_email", "").strip()
        api_key = request.form.get("cj_api_key", "").strip()
        if not email or not api_key:
            flash(_("Заповніть email і API-ключ CJ Dropshipping."), "danger")
            return render_template("admin/dropshipping_account_form.html")

        account = SupplierAccount(
            store_id=g.store.id,
            supplier_type=SupplierType.CJ,
            is_enabled=True,
            is_sandbox=request.form.get("is_sandbox") == "on",
            default_warehouse_country=(request.form.get("default_warehouse_country") or "").strip().upper() or None,
        )
        account.credentials = {"email": email, "api_key": api_key}
        db.session.add(account)
        db.session.commit()

        flash(_("CJ Dropshipping підключено. Тепер можна шукати товари в каталозі."), "success")
        return redirect(url_for(".dropshipping_home"))

    return render_template("admin/dropshipping_account_form.html")


@dropshipping_bp.route("/admin/dropshipping/disconnect", methods=["POST"])
@admin_required
def dropshipping_disconnect():
    """Відключити постачальника. Існуючі SupplierProductLink НЕ
    видаляються автоматично (товари лишаються звичайними Product) - явне
    рішення, щоб випадкове відключення не перетворило дропшип-товари на
    товари "в наявності" без попередження продавця."""
    from models.dropshipping import SupplierAccount, SupplierType

    account = SupplierAccount.get_for_store_and_type(g.store.id, SupplierType.CJ)
    if account:
        db.session.delete(account)
        db.session.commit()
        flash(_("CJ Dropshipping відключено. Прив'язані товари лишились без активного постачальника."), "warning")
    return redirect(url_for(".dropshipping_home"))


# =========================================================================
# Каталог постачальника
# =========================================================================

@dropshipping_bp.route("/admin/dropshipping/catalog", methods=["GET"])
@admin_required
def dropshipping_catalog():
    """Пошук у каталозі CJ. AJAX-ендпоінт (повертає JSON) - фронт
    (dropshipping_settings.html) рендерить картки товарів на клієнті,
    щоб не гортати повні сторінки при кожному пошуковому запиті."""
    from models.dropshipping import SupplierAccount, SupplierType
    from services.dropshipping.registry import get_provider_for_type, persist_tokens_if_changed
    from services.dropshipping.base import SupplierProviderError

    account, provider = get_provider_for_type(g.store.id, SupplierType.CJ)
    if not provider:
        return jsonify({"error": _("Постачальник не підключено.")}), 400

    keyword = request.args.get("q", "").strip() or None
    page = request.args.get("page", 1, type=int)

    try:
        products = provider.fetch_products(keyword=keyword, page=page, page_size=20)
    except SupplierProviderError as e:
        return jsonify({"error": str(e)}), 502
    finally:
        persist_tokens_if_changed(account, provider)

    return jsonify({"products": [
        {
            "external_pid": p.external_pid,
            "name": p.name,
            "sku": p.sku,
            "image_url": p.image_url,
            "base_cost_price": p.base_cost_price,
            "delivery_days": p.delivery_days,
        }
        for p in products
    ]})


@dropshipping_bp.route("/admin/dropshipping/catalog/<external_pid>/link", methods=["GET", "POST"])
@admin_required
def dropshipping_link_product(external_pid):
    """Показати варіанти товару CJ і прив'язати обраний варіант до
    нового або існуючого Product магазину.

    MVP-рішення: одна форма створює НОВИЙ Product (name/price беруться з
    форми, cost_price - з обраного варіанта CJ) і одразу лінкує його.
    """
    from models.product import Product
    from models.settings import SiteSettings
    from models.dropshipping import SupplierAccount, SupplierType, SupplierProductLink
    from services.dropshipping.registry import get_provider_for_type, persist_tokens_if_changed
    from services.dropshipping.base import SupplierProviderError

    account, provider = get_provider_for_type(g.store.id, SupplierType.CJ)
    if not provider:
        flash(_("Постачальник не підключено."), "danger")
        return redirect(url_for(".dropshipping_home"))

    # Собівартість CJ завжди в USD, але каталог магазину - у його власній
    # валюті (settings.default_currency, зазвичай EUR) - Stripe Checkout
    # не приймає змішані валюти в одній сесії, тому товар МАЄ бути
    # створений у валюті магазину, а не захардкоджено в USD.
    settings = SiteSettings.get_or_create(g.store.id)
    store_currency = settings.default_currency or "EUR"

    try:
        supplier_product = provider.fetch_product_details(external_pid)
    except SupplierProviderError as e:
        flash(str(e), "danger")
        return redirect(url_for(".dropshipping_home"))
    finally:
        persist_tokens_if_changed(account, provider)

    if request.method == "POST":
        variant_vid = request.form.get("external_vid")
        variant = next((v for v in supplier_product.variants if v.external_vid == variant_vid), None)
        if not variant:
            flash(_("Оберіть варіант товару."), "danger")
            return render_template("admin/dropshipping_product_link.html", product=supplier_product, store_currency=store_currency)

        sell_price = request.form.get("price", type=float)
        if not sell_price or sell_price <= 0:
            flash(_("Вкажіть коректну ціну продажу."), "danger")
            return render_template("admin/dropshipping_product_link.html", product=supplier_product, store_currency=store_currency)
        # Жорстка перевірка "ціна > собівартість" коректна лише коли валюта
        # магазину теж USD (пряме порівняння чисел без конвертації). Для
        # решти валют CJ-собівартість - лише орієнтир, а не строге
        # обмеження, тому продавця лише попереджаємо, не блокуємо.
        if store_currency == "USD" and sell_price <= variant.cost_price:
            flash(_("Ціна продажу має перевищувати собівартість постачальника (%(cost)s USD).")
                  % {"cost": variant.cost_price}, "danger")
            return render_template("admin/dropshipping_product_link.html", product=supplier_product, store_currency=store_currency)
        elif store_currency != "USD" and sell_price <= variant.cost_price:
            flash(_("⚠️ Собівартість постачальника - %(cost)s USD, а ваша ціна продажу - %(price)s %(currency)s. "
                    "Перевірте курс конвертації, щоб не продавати собі в збиток.")
                  % {"cost": variant.cost_price, "price": sell_price, "currency": store_currency}, "warning")

        product = Product(
            store_id=g.store.id,
            name=request.form.get("name") or supplier_product.name,
            sku=variant.sku,
            price=sell_price,
            cost_price=variant.cost_price,
            currency=store_currency,
            stock=variant.inventory or 0,
            image_url=variant.image_url or supplier_product.image_url,
            weight_kg=(variant.weight_g or 0) / 1000 if variant.weight_g else None,
            is_active=True,
        )
        db.session.add(product)
        db.session.flush()  # отримати product.id до створення лінка

        link = SupplierProductLink(
            store_id=g.store.id,
            product_id=product.id,
            supplier_account_id=account.id,
            external_pid=supplier_product.external_pid,
            external_vid=variant.external_vid,
            external_sku=variant.sku,
            supplier_cost=variant.cost_price,
        )
        db.session.add(link)
        db.session.commit()

        flash(_("Товар «%(name)s» додано і прив'язано до CJ Dropshipping.") % {"name": product.name}, "success")
        return redirect(url_for("products.admin_products"))

    return render_template("admin/dropshipping_product_link.html", product=supplier_product, store_currency=store_currency)
