"""
REST API /api/v1 для зовнішніх агентів (напр. ШІ-фрилансер Felix), які
допомагають власнику налаштувати вітрину: тексти, дизайн-пресети, категорії,
товари, картинки, блоки головної, чернетки блогу.

Принципи:
- автентифікація лише Bearer-токеном магазину (models/api_token.py), без
  сесій/кук; магазин визначається токеном;
- права (scopes): read / catalog:write / content:write / automation:write (опційно);
- allowlist полів - тільки вітрина. Немає доступу до замовлень, клієнтів,
  користувачів, оплат, Stripe, юридичних, B2B, доставки, коду в <head>;
- ШІ-продавець і ШІ-блогер: лише тексти/стиль (ім'я, тон, інструкції,
  ключові слова); вмикання, автогенерація, автопублікація, картинки,
  автопереклад і параметри моделі - тільки власник (це витрати платформи);
  платформний "фундамент" промпту (services/ai_guardrails.py) API не змінює;
- план блогу: лише нові теми зі статусом pending; генерує статті власник
  (або його власний перемикач автогенерації);
- нічого не видаляється; нові товари створюються вимкненими (is_active=False),
  блог - лише чернетки; публікує власник сам;
- кожен виклик пишеться в лог з префіксом токена.
"""
import io
import re
import uuid
from datetime import date, datetime, timedelta
from functools import wraps

from flask import Blueprint, jsonify, request, g, current_app, abort, url_for

from extensions import db, limiter
from models.api_token import (
    ApiToken, SCOPE_READ, SCOPE_CATALOG_WRITE, SCOPE_CONTENT_WRITE, SCOPE_AUTOMATION_WRITE, hash_token,
)
from models.blog import AISettings, BlogPlan, BlogPost, BlogPostStatus
from models.homepage_block import HomepageBlock, LINK_TYPE_CHOICES
from models.product import Category, Image, Product
from models.settings import SiteSettings
from services import theme_presets
from services.html_sanitize import sanitize_html

api_bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")

MAX_JSON_BYTES = 256 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_SIDE = 1600
MAX_HOMEPAGE_BLOCKS = 12
MAX_GALLERY = 10
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")


# ---------------------------------------------------------------------------
# Помилки
# ---------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status, code, message, field=None):
        super().__init__(message)
        self.status, self.code, self.message, self.field = status, code, message, field


@api_bp.errorhandler(ApiError)
def _handle_api_error(err):
    body = {"error": err.code, "message": err.message}
    if err.field:
        body["field"] = err.field
    return jsonify(body), err.status


@api_bp.errorhandler(404)
def _handle_404(_err):
    return jsonify({"error": "not_found", "message": "Not found"}), 404


@api_bp.errorhandler(405)
def _handle_405(_err):
    return jsonify({"error": "method_not_allowed", "message": "Method not allowed"}), 405


@api_bp.errorhandler(429)
def _handle_429(_err):
    return jsonify({"error": "rate_limited", "message": "Too many requests"}), 429


# ---------------------------------------------------------------------------
# Автентифікація
# ---------------------------------------------------------------------------

def _raw_bearer():
    header = request.headers.get("Authorization", "")
    if header[:7].lower() == "bearer ":
        return header[7:].strip()
    return ""


def _rate_key():
    raw = _raw_bearer()
    if raw:
        return "apitok:" + hash_token(raw)[:24]
    return "apiip:" + (request.remote_addr or "?")


def _ip_key():
    return "apiip:" + (request.remote_addr or "?")


# Ліміти на весь blueprint: на токен і окремо на IP (захист від перебору).
limiter.limit("120/minute", key_func=_rate_key)(api_bp)
limiter.limit("600/hour", key_func=_ip_key)(api_bp)


@api_bp.before_request
def _authenticate():
    token = ApiToken.find_usable(_raw_bearer())
    if token is None:
        raise ApiError(401, "invalid_token", "Missing, invalid, expired or revoked API token")
    store = token.store
    if store is None or store.is_deleted:
        raise ApiError(401, "invalid_token", "Token store no longer exists")
    # Якщо запит прийшов на піддомен/домен конкретного магазину - він має
    # збігатися з магазином токена (щоб не було плутанини між магазинами).
    if not g.get("is_platform_root", True) and g.get("store") is not None and g.store.id != store.id:
        raise ApiError(403, "store_mismatch", "Token belongs to another store")
    if not store.is_subscription_active:
        raise ApiError(403, "subscription_inactive", "Store subscription is not active")
    g.store = store
    g.api_token = token
    token.last_used_at = datetime.utcnow()
    db.session.commit()
    current_app.logger.info(
        "api_v1 store=%s token=%s %s %s", store.id, token.prefix, request.method, request.path
    )


def require_scope(scope):
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not g.api_token.has_scope(scope):
                raise ApiError(403, "insufficient_scope", f"Token lacks scope '{scope}'")
            return fn(*args, **kwargs)
        return wrapper
    return deco


def require_any_scope(*scopes):
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not any(g.api_token.has_scope(s) for s in scopes):
                raise ApiError(403, "insufficient_scope", "Token lacks a write scope")
            return fn(*args, **kwargs)
        return wrapper
    return deco


# ---------------------------------------------------------------------------
# Валідація
# ---------------------------------------------------------------------------

def _json_body():
    if request.content_length and request.content_length > MAX_JSON_BYTES:
        raise ApiError(413, "too_large", "JSON body too large")
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "bad_json", "Expected a JSON object body")
    return data


def _plain(value, field, max_len, required=False, multiline=False):
    """Звичайний текст: обрізаємо пробіли, прибираємо < > та керуючі символи."""
    if value is None:
        if required:
            raise ApiError(422, "required", f"'{field}' is required", field)
        return None
    if not isinstance(value, str):
        raise ApiError(422, "invalid", f"'{field}' must be a string", field)
    v = value.replace("<", "").replace(">", "")
    allowed_ctrl = "\n\t" if multiline else ""
    v = "".join(ch for ch in v if ch >= " " or ch in allowed_ctrl).strip()
    if required and not v:
        raise ApiError(422, "required", f"'{field}' is required", field)
    if len(v) > max_len:
        raise ApiError(422, "too_long", f"'{field}' exceeds {max_len} characters", field)
    return v or None


def _url(value, field, max_len=500, allow_relative=True):
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ApiError(422, "invalid", f"'{field}' must be a string", field)
    v = value.strip()
    if len(v) > max_len or any(ch in v for ch in '<>"\' \n\r\t'):
        raise ApiError(422, "invalid_url", f"'{field}' is not a valid URL", field)
    low = v.lower()
    if low.startswith(("https://", "http://")):
        return v
    if allow_relative and v.startswith("/") and not v.startswith("//"):
        return v
    raise ApiError(422, "invalid_url", f"'{field}' must be an http(s) URL or a site path", field)


def _bool(value, field):
    if not isinstance(value, bool):
        raise ApiError(422, "invalid", f"'{field}' must be true or false", field)
    return value


def _number(value, field, minimum=0.0, maximum=1_000_000.0, allow_none=True):
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ApiError(422, "invalid", f"'{field}' must be a number", field)
    if not (minimum <= value <= maximum):
        raise ApiError(422, "out_of_range", f"'{field}' must be between {minimum} and {maximum}", field)
    return float(value)


def _int(value, field, minimum=0, maximum=1_000_000):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(422, "invalid", f"'{field}' must be an integer", field)
    if not (minimum <= value <= maximum):
        raise ApiError(422, "out_of_range", f"'{field}' must be between {minimum} and {maximum}", field)
    return value


def _reject_unknown(data, allowed):
    unknown = sorted(set(data) - set(allowed))
    if unknown:
        raise ApiError(422, "unknown_fields", "Fields not allowed via API: " + ", ".join(unknown))


_TRANSLIT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def _slugify(text):
    s = (text or "").lower().translate(_TRANSLIT)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:100] or uuid.uuid4().hex[:8]


def _unique_slug(model, base, exclude_id=None):
    slug, n = base, 2
    while True:
        q = model.query.filter_by(store_id=g.store.id, slug=slug)
        if exclude_id is not None:
            q = q.filter(model.id != exclude_id)
        if q.first() is None:
            return slug
        slug = f"{base[:95]}-{n}"
        n += 1


def _store_category(category_id, field="category_id"):
    if category_id is None:
        return None
    cid = _int(category_id, field, 1, 2**31 - 1)
    cat = Category.query.filter_by(id=cid, store_id=g.store.id).first()
    if cat is None:
        raise ApiError(422, "invalid", f"'{field}' does not exist in this store", field)
    return cat.id


# ---------------------------------------------------------------------------
# Серіалізація
# ---------------------------------------------------------------------------

SETTINGS_TEXT_FIELDS = {
    # поле: (макс. довжина, багаторядкове)
    "site_name": (120, False),
    "site_tagline": (255, False),
    "hero_subtitle": (255, False),
    "about_title": (120, False),
    "about_text": (5000, True),
    "blog_title": (200, False),
    "blog_excerpt": (1000, True),
    "contact_phone": (100, False),
    "contact_address": (500, True),
    "working_hours": (255, False),
    "meta_title": (100, False),
    "meta_description": (200, False),
    "meta_keywords": (255, False),
    "shipping_info": (3000, True),
    "pickup_address": (500, True),
    "pickup_instructions": (3000, True),
}
SETTINGS_URL_FIELDS = {
    "logo_url", "favicon_url", "hero_image_url", "about_image_url", "google_maps_url",
    "social_telegram", "social_whatsapp", "social_instagram", "social_facebook",
    "social_youtube", "social_tiktok",
}
SETTINGS_PRESET_FIELDS = {
    "theme_preset": theme_presets.THEME_PRESETS,
    "font_preset": theme_presets.FONT_PRESETS,
    "homepage_layout": theme_presets.HOMEPAGE_LAYOUTS,
    "font_size_preset": theme_presets.FONT_SIZE_PRESETS,
}
SETTINGS_FIELDS = (
    set(SETTINGS_TEXT_FIELDS) | SETTINGS_URL_FIELDS | set(SETTINGS_PRESET_FIELDS)
    | {"contact_email", "accent_color", "default_currency", "pickup_enabled", "min_order_amount",
       "products_per_page"}
)


def _settings_dict(s):
    return {f: getattr(s, f) for f in sorted(SETTINGS_FIELDS)}


CATEGORY_FIELDS = (
    "name", "name_en", "name_de", "slug", "description", "description_en", "description_de",
    "image_url", "is_active", "sort_order",
)


def _category_dict(c):
    d = {f: getattr(c, f) for f in CATEGORY_FIELDS}
    d["id"] = c.id
    return d


PRODUCT_TEXT_FIELDS = {
    "name": (200, False),
    "name_en": (200, False),
    "name_de": (200, False),
    "sku": (64, False),
    "short_description": (255, False),
    "short_description_en": (255, False),
    "short_description_de": (255, False),
    "long_description": (10000, True),
    "long_description_en": (10000, True),
    "long_description_de": (10000, True),
    "meta_title": (100, False),
    "meta_description": (200, False),
}
PRODUCT_FIELDS = set(PRODUCT_TEXT_FIELDS) | {
    "price", "old_price", "currency", "stock", "weight_kg", "image_url", "gallery",
    "category_id", "is_active", "is_featured",
}


def _product_dict(p):
    d = {f: getattr(p, f) for f in sorted(PRODUCT_FIELDS)}
    d["id"] = p.id
    d["url"] = url_for("storefront.product_page", product_id=p.id, _external=True)
    return d


BLOCK_FIELDS = ("title", "subtitle", "image_url", "link_type", "link_value", "sort_order", "is_active")


def _block_dict(b):
    d = {f: getattr(b, f) for f in BLOCK_FIELDS}
    d["id"] = b.id
    return d


BLOG_FIELDS = (
    "title", "title_en", "title_de", "excerpt", "excerpt_en", "excerpt_de",
    "content", "content_en", "content_de", "featured_image",
    "meta_title", "meta_description", "meta_keywords", "tags", "category",
)


def _blog_dict(p, full=False):
    d = {"id": p.id, "slug": p.slug, "status": p.status, "title": p.title,
         "created_at": p.created_at.isoformat() if getattr(p, "created_at", None) else None}
    if full:
        d.update({f: getattr(p, f) for f in BLOG_FIELDS})
    return d


# ---------------------------------------------------------------------------
# Магазин і налаштування
# ---------------------------------------------------------------------------

THEME_DETAIL_KEYS = ("is_dark", "bg_main", "bg_card", "accent", "text_main", "text_muted")


def _preset_details():
    """Опис кожного пресету, щоб агент обирав дизайн не наосліп: кольори теми,
    сімейство шрифту, опис розкладки, базовий розмір шрифту."""
    return {
        "theme_preset": {
            k: {"label": str(v["label"]), **{f: v[f] for f in THEME_DETAIL_KEYS}}
            for k, v in theme_presets.THEME_PRESETS.items()
        },
        "font_preset": {
            k: {"label": str(v["label"]), "family": v["family"]}
            for k, v in theme_presets.FONT_PRESETS.items()
        },
        "homepage_layout": {
            k: {"label": str(v["label"]), "description": str(v["description"])}
            for k, v in theme_presets.HOMEPAGE_LAYOUTS.items()
        },
        "font_size_preset": {
            k: {"label": str(v["label"]), "base_size": v["base_size"]}
            for k, v in theme_presets.FONT_SIZE_PRESETS.items()
        },
    }


@api_bp.route("/store", methods=["GET"])
@require_scope(SCOPE_READ)
def get_store():
    s = g.store
    return jsonify({
        "id": s.id,
        "slug": s.slug,
        "name": s.name,
        "subscription_active": s.is_subscription_active,
        "token": {
            "name": g.api_token.name,
            "scopes": g.api_token.scope_list,
            "expires_at": g.api_token.expires_at.isoformat(),
        },
        "presets": {
            field: sorted(options.keys()) for field, options in SETTINGS_PRESET_FIELDS.items()
        },
        "preset_details": _preset_details(),
        "homepage_link_types": list(LINK_TYPE_CHOICES),
    })


@api_bp.route("/settings", methods=["GET"])
@require_scope(SCOPE_READ)
def get_settings():
    return jsonify(_settings_dict(SiteSettings.get_or_create(g.store.id)))


@api_bp.route("/settings", methods=["PATCH"])
@require_scope(SCOPE_CONTENT_WRITE)
def patch_settings():
    data = _json_body()
    _reject_unknown(data, SETTINGS_FIELDS)
    changes = {}
    for field, value in data.items():
        if field in SETTINGS_TEXT_FIELDS:
            max_len, multiline = SETTINGS_TEXT_FIELDS[field]
            changes[field] = _plain(value, field, max_len, multiline=multiline)
        elif field in SETTINGS_URL_FIELDS:
            changes[field] = _url(value, field)
        elif field in SETTINGS_PRESET_FIELDS:
            if value not in SETTINGS_PRESET_FIELDS[field]:
                raise ApiError(422, "invalid_choice", f"Unknown value for '{field}'", field)
            changes[field] = value
        elif field == "accent_color":
            if value in (None, ""):
                changes[field] = None
            elif not isinstance(value, str) or not theme_presets.is_valid_hex_color(value):
                raise ApiError(422, "invalid", "'accent_color' must be a hex color like #1a2b3c", field)
            else:
                changes[field] = value
        elif field == "pickup_enabled":
            changes[field] = _bool(value, field)
        elif field == "min_order_amount":
            changes[field] = _number(value, field, 0, 100_000, allow_none=False)
        elif field == "products_per_page":
            changes[field] = _int(value, field, 4, 60)
        elif field == "default_currency":
            if not isinstance(value, str) or not CURRENCY_RE.match(value):
                raise ApiError(422, "invalid", "'default_currency' must be an ISO code like EUR", field)
            changes[field] = value
        elif field == "contact_email":
            v = _plain(value, field, 255)
            if v and not EMAIL_RE.match(v):
                raise ApiError(422, "invalid", "'contact_email' is not a valid e-mail", field)
            changes[field] = v
    settings = SiteSettings.get_or_create(g.store.id)
    for field, value in changes.items():
        setattr(settings, field, value)
    db.session.commit()
    return jsonify(_settings_dict(settings))


# ---------------------------------------------------------------------------
# Категорії
# ---------------------------------------------------------------------------

def _apply_category(cat, data, creating):
    _reject_unknown(data, CATEGORY_FIELDS)
    if creating or "name" in data:
        cat.name = _plain(data.get("name"), "name", 120, required=True)
    for f in ("name_en", "name_de"):
        if f in data:
            setattr(cat, f, _plain(data[f], f, 120))
    for f in ("description", "description_en", "description_de"):
        if f in data:
            setattr(cat, f, _plain(data[f], f, 3000, multiline=True))
    if "image_url" in data:
        cat.image_url = _url(data["image_url"], "image_url")
    if "is_active" in data:
        cat.is_active = _bool(data["is_active"], "is_active")
    if "sort_order" in data:
        cat.sort_order = _int(data["sort_order"], "sort_order", 0, 10000)
    if "slug" in data and data["slug"] is not None:
        slug = data["slug"]
        if not isinstance(slug, str) or not SLUG_RE.match(slug) or len(slug) > 120:
            raise ApiError(422, "invalid", "'slug' may contain only a-z, 0-9 and dashes", "slug")
        cat.slug = _unique_slug(Category, slug, exclude_id=cat.id)
    elif creating:
        cat.slug = _unique_slug(Category, _slugify(cat.name))


@api_bp.route("/categories", methods=["GET"])
@require_scope(SCOPE_READ)
def list_categories():
    cats = Category.query.filter_by(store_id=g.store.id).order_by(Category.sort_order, Category.id).all()
    return jsonify({"items": [_category_dict(c) for c in cats]})


@api_bp.route("/categories", methods=["POST"])
@require_scope(SCOPE_CATALOG_WRITE)
def create_category():
    data = _json_body()
    if Category.query.filter_by(store_id=g.store.id).count() >= 200:
        raise ApiError(409, "limit_reached", "Category limit reached")
    cat = Category(store_id=g.store.id)
    _apply_category(cat, data, creating=True)
    db.session.add(cat)
    db.session.commit()
    return jsonify(_category_dict(cat)), 201


@api_bp.route("/categories/<int:category_id>", methods=["PATCH"])
@require_scope(SCOPE_CATALOG_WRITE)
def update_category(category_id):
    cat = Category.query.filter_by(id=category_id, store_id=g.store.id).first_or_404()
    _apply_category(cat, _json_body(), creating=False)
    db.session.commit()
    return jsonify(_category_dict(cat))


# ---------------------------------------------------------------------------
# Товари
# ---------------------------------------------------------------------------

def _apply_product(p, data, creating):
    _reject_unknown(data, PRODUCT_FIELDS)
    for field, (max_len, multiline) in PRODUCT_TEXT_FIELDS.items():
        if field == "name" and (creating or "name" in data):
            p.name = _plain(data.get("name"), "name", max_len, required=True)
        elif field in data:
            setattr(p, field, _plain(data[field], field, max_len, multiline=multiline))
    if creating or "price" in data:
        p.price = _number(data.get("price"), "price", allow_none=False)
    if "old_price" in data:
        p.old_price = _number(data["old_price"], "old_price")
    if "currency" in data:
        cur = data["currency"]
        if not isinstance(cur, str) or not CURRENCY_RE.match(cur):
            raise ApiError(422, "invalid", "'currency' must be an ISO code like EUR", "currency")
        p.currency = cur
    elif creating:
        settings = SiteSettings.get_or_create(g.store.id)
        p.currency = settings.default_currency or "EUR"
    if "stock" in data:
        p.stock = _int(data["stock"], "stock", 0, 1_000_000)
    if "weight_kg" in data:
        p.weight_kg = _number(data["weight_kg"], "weight_kg", 0, 1000)
    if "image_url" in data:
        p.image_url = _url(data["image_url"], "image_url")
    if "gallery" in data:
        gal = data["gallery"]
        if gal is None:
            p.gallery = None
        elif not isinstance(gal, list) or len(gal) > MAX_GALLERY:
            raise ApiError(422, "invalid", f"'gallery' must be a list of at most {MAX_GALLERY} URLs", "gallery")
        else:
            p.gallery = [_url(u, "gallery") for u in gal if u]
    if "category_id" in data:
        p.category_id = _store_category(data["category_id"])
    if "is_featured" in data:
        p.is_featured = _bool(data["is_featured"], "is_featured")
    if "is_active" in data:
        p.is_active = _bool(data["is_active"], "is_active")
    elif creating:
        # Нові товари з API не з'являються на вітрині, поки власник не ввімкне.
        p.is_active = False
    if "sku" in data and p.sku:
        clash = Product.query.filter(
            Product.store_id == g.store.id, Product.sku == p.sku, Product.id != (p.id or 0)
        ).first()
        if clash:
            raise ApiError(409, "duplicate_sku", "Another product already uses this SKU", "sku")


@api_bp.route("/products", methods=["GET"])
@require_scope(SCOPE_READ)
def list_products():
    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = min(100, max(1, request.args.get("per_page", 50, type=int) or 50))
    q = Product.query.filter_by(store_id=g.store.id).order_by(Product.id)
    total = q.count()
    items = q.offset((page - 1) * per_page).limit(per_page).all()
    return jsonify({"items": [_product_dict(p) for p in items], "page": page,
                    "per_page": per_page, "total": total})


@api_bp.route("/products/<int:product_id>", methods=["GET"])
@require_scope(SCOPE_READ)
def get_product(product_id):
    p = Product.query.filter_by(id=product_id, store_id=g.store.id).first_or_404()
    return jsonify(_product_dict(p))


@api_bp.route("/products", methods=["POST"])
@require_scope(SCOPE_CATALOG_WRITE)
def create_product():
    data = _json_body()
    if Product.query.filter_by(store_id=g.store.id).count() >= 5000:
        raise ApiError(409, "limit_reached", "Product limit reached")
    p = Product(store_id=g.store.id)
    _apply_product(p, data, creating=True)
    db.session.add(p)
    db.session.commit()
    return jsonify(_product_dict(p)), 201


@api_bp.route("/products/<int:product_id>", methods=["PATCH"])
@require_scope(SCOPE_CATALOG_WRITE)
def update_product(product_id):
    p = Product.query.filter_by(id=product_id, store_id=g.store.id).first_or_404()
    _apply_product(p, _json_body(), creating=False)
    db.session.commit()
    return jsonify(_product_dict(p))


# ---------------------------------------------------------------------------
# Картинки
# ---------------------------------------------------------------------------

@api_bp.route("/images", methods=["POST"])
@require_any_scope(SCOPE_CATALOG_WRITE, SCOPE_CONTENT_WRITE)
def upload_image():
    """multipart/form-data, поле `file`. Картинка перекодовується в WebP
    (метадані/EXIF і будь-який вбудований вміст відкидаються)."""
    from PIL import Image as PILImage, ImageOps

    if request.content_length and request.content_length > MAX_IMAGE_BYTES + 64 * 1024:
        raise ApiError(413, "too_large", "Image larger than 8 MB")
    f = request.files.get("file")
    if f is None:
        raise ApiError(422, "required", "Multipart field 'file' is required", "file")
    raw = f.read(MAX_IMAGE_BYTES + 1)
    if len(raw) > MAX_IMAGE_BYTES:
        raise ApiError(413, "too_large", "Image larger than 8 MB")
    if Image.query.filter_by(store_id=g.store.id).count() >= 2000:
        raise ApiError(409, "limit_reached", "Image limit reached")
    try:
        PILImage.MAX_IMAGE_PIXELS = 40_000_000
        img = PILImage.open(io.BytesIO(raw))
        if img.format not in ("JPEG", "PNG", "WEBP"):
            raise ApiError(415, "unsupported_type", "Only JPEG, PNG and WEBP are accepted")
        img = ImageOps.exif_transpose(img)
        img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
        out = io.BytesIO()
        img.save(out, format="WEBP", quality=85, method=4)
    except ApiError:
        raise
    except Exception:
        raise ApiError(415, "unsupported_type", "File is not a readable image")
    data = out.getvalue()
    filename = f"{uuid.uuid4().hex}.webp"
    db.session.add(Image(store_id=g.store.id, filename=filename, data=data,
                         mime_type="image/webp", size=len(data)))
    db.session.commit()
    return jsonify({
        "filename": filename,
        "url": url_for("media.serve_image", filename=filename, _external=True),
        "path": url_for("media.serve_image", filename=filename),
        "size": len(data),
    }), 201


# ---------------------------------------------------------------------------
# Блоки головної сторінки
# ---------------------------------------------------------------------------

def _apply_block(b, data, creating):
    _reject_unknown(data, BLOCK_FIELDS)
    if creating or "title" in data:
        b.title = _plain(data.get("title"), "title", 100, required=True)
    if "subtitle" in data:
        b.subtitle = _plain(data["subtitle"], "subtitle", 100)
    if "image_url" in data:
        b.image_url = _url(data["image_url"], "image_url")
    if "sort_order" in data:
        b.sort_order = _int(data["sort_order"], "sort_order", 0, 1000)
    if "is_active" in data:
        b.is_active = _bool(data["is_active"], "is_active")
    if creating or "link_type" in data or "link_value" in data:
        link_type = data.get("link_type", b.link_type or "custom")
        if link_type not in LINK_TYPE_CHOICES:
            raise ApiError(422, "invalid_choice", "Unknown 'link_type'", "link_type")
        value = data.get("link_value", b.link_value)
        if link_type == "custom":
            value = _url(value, "link_value")
            if not value:
                raise ApiError(422, "required", "'link_value' is required for custom links", "link_value")
        elif link_type == "category":
            if not isinstance(value, str) or not Category.query.filter_by(store_id=g.store.id, slug=value).first():
                raise ApiError(422, "invalid", "'link_value' must be a category slug of this store", "link_value")
        else:
            value = None
        b.link_type, b.link_value = link_type, value


@api_bp.route("/homepage-blocks", methods=["GET"])
@require_scope(SCOPE_READ)
def list_blocks():
    HomepageBlock.seed_defaults_if_empty(g.store.id)
    blocks = HomepageBlock.get_all_for_store(g.store.id)
    return jsonify({"items": [_block_dict(b) for b in blocks]})


@api_bp.route("/homepage-blocks", methods=["POST"])
@require_scope(SCOPE_CONTENT_WRITE)
def create_block():
    data = _json_body()
    HomepageBlock.seed_defaults_if_empty(g.store.id)
    if HomepageBlock.query.filter_by(store_id=g.store.id).count() >= MAX_HOMEPAGE_BLOCKS:
        raise ApiError(409, "limit_reached", f"At most {MAX_HOMEPAGE_BLOCKS} homepage blocks")
    b = HomepageBlock(store_id=g.store.id, link_type="custom")
    _apply_block(b, data, creating=True)
    db.session.add(b)
    db.session.commit()
    return jsonify(_block_dict(b)), 201


@api_bp.route("/homepage-blocks/<int:block_id>", methods=["PATCH"])
@require_scope(SCOPE_CONTENT_WRITE)
def update_block(block_id):
    b = HomepageBlock.query.filter_by(id=block_id, store_id=g.store.id).first_or_404()
    _apply_block(b, _json_body(), creating=False)
    db.session.commit()
    return jsonify(_block_dict(b))


# ---------------------------------------------------------------------------
# Блог (лише чернетки)
# ---------------------------------------------------------------------------

def _apply_blog(p, data, creating):
    _reject_unknown(data, BLOG_FIELDS)
    if creating or "title" in data:
        p.title = _plain(data.get("title"), "title", 255, required=True)
    for f in ("title_en", "title_de"):
        if f in data:
            setattr(p, f, _plain(data[f], f, 255))
    for f in ("excerpt", "excerpt_en", "excerpt_de"):
        if f in data:
            setattr(p, f, _plain(data[f], f, 500, multiline=True))
    for f in ("content", "content_en", "content_de"):
        if f in data:
            v = data[f]
            if v is not None and not isinstance(v, str):
                raise ApiError(422, "invalid", f"'{f}' must be a string", f)
            setattr(p, f, sanitize_html(v) if v else None)
    if "featured_image" in data:
        p.featured_image = _url(data["featured_image"], "featured_image")
    for f, n in (("meta_title", 100), ("meta_description", 200), ("meta_keywords", 255),
                 ("tags", 255), ("category", 100)):
        if f in data:
            setattr(p, f, _plain(data[f], f, n))


@api_bp.route("/blog-posts", methods=["GET"])
@require_scope(SCOPE_READ)
def list_blog_posts():
    posts = BlogPost.query.filter_by(store_id=g.store.id).order_by(BlogPost.id.desc()).limit(200).all()
    return jsonify({"items": [_blog_dict(p) for p in posts]})


@api_bp.route("/blog-posts", methods=["POST"])
@require_scope(SCOPE_CONTENT_WRITE)
def create_blog_post():
    data = _json_body()
    if BlogPost.query.filter_by(store_id=g.store.id, status=BlogPostStatus.DRAFT).count() >= 100:
        raise ApiError(409, "limit_reached", "Too many drafts")
    p = BlogPost(store_id=g.store.id, status=BlogPostStatus.DRAFT, is_ai_generated=True)
    _apply_blog(p, data, creating=True)
    p.slug = _unique_slug(BlogPost, _slugify(p.title))
    db.session.add(p)
    db.session.commit()
    return jsonify(_blog_dict(p, full=True)), 201


@api_bp.route("/blog-posts/<int:post_id>", methods=["PATCH"])
@require_scope(SCOPE_CONTENT_WRITE)
def update_blog_post(post_id):
    p = BlogPost.query.filter_by(id=post_id, store_id=g.store.id).first_or_404()
    if p.status != BlogPostStatus.DRAFT:
        raise ApiError(409, "not_draft", "Only drafts can be edited via API")
    _apply_blog(p, _json_body(), creating=False)
    db.session.commit()
    return jsonify(_blog_dict(p, full=True))



# ---------------------------------------------------------------------------
# ШІ-продавець і ШІ-блогер (лише тексти та стиль)
# ---------------------------------------------------------------------------

AI_TEXT_FIELDS = {
    # поле: (макс. довжина, багаторядкове)
    "chatbot_name": (100, False),
    "chatbot_system_prompt": (4000, True),
    "chatbot_custom_instructions": (4000, True),
    "chatbot_forbidden_topics": (2000, True),
    "blogger_name": (100, False),
    "blogger_default_keywords": (1000, True),
    "blogger_seo_instructions": (4000, True),
    "blogger_article_structure": (4000, True),
}
AI_CHOICE_FIELDS = {
    "chatbot_tone": ("friendly", "professional", "casual"),
    "blogger_style": ("informative", "entertaining", "professional"),
    "blogger_language": ("uk", "en", "de"),
}
AI_INT_FIELDS = {"blogger_min_words": (200, 3000), "blogger_max_words": (300, 5000)}
AI_WRITE_FIELDS = set(AI_TEXT_FIELDS) | set(AI_CHOICE_FIELDS) | set(AI_INT_FIELDS)
# Перемикачі автоматизації: лише з токеном, що має scope automation:write
# (власник вмикає його свідомо при створенні токена - це витрати платформи).
AI_AUTOMATION_BOOL_FIELDS = (
    "chatbot_enabled", "blogger_enabled", "blogger_auto_generate", "generate_images", "auto_translate",
)
AI_AUTOMATION_FIELDS = set(AI_AUTOMATION_BOOL_FIELDS) | {"publish_time", "auto_translate_languages"}
AI_TRANSLATE_LANGS = ("en", "de", "uk")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
# Тільки для читання завжди: автопублікація (відповідальність за контент) і параметри моделі.
AI_READONLY_FIELDS = (
    "chatbot_enabled", "blogger_enabled", "auto_publish", "publish_time", "blogger_auto_generate",
    "generate_images", "image_style", "auto_translate", "auto_translate_languages",
    "chatbot_max_tokens", "chatbot_temperature",
)


def _ai_dict(a):
    d = {f: getattr(a, f) for f in sorted(AI_WRITE_FIELDS)}
    d["readonly"] = {f: getattr(a, f) for f in AI_READONLY_FIELDS}
    d["automation_fields"] = sorted(AI_AUTOMATION_FIELDS)
    d["choices"] = {f: list(v) for f, v in AI_CHOICE_FIELDS.items()}
    return d


@api_bp.route("/ai-settings", methods=["GET"])
@require_scope(SCOPE_READ)
def get_ai_settings():
    return jsonify(_ai_dict(AISettings.get_or_create(g.store.id)))


@api_bp.route("/ai-settings", methods=["PATCH"])
@require_scope(SCOPE_CONTENT_WRITE)
def patch_ai_settings():
    data = _json_body()
    _reject_unknown(data, AI_WRITE_FIELDS | AI_AUTOMATION_FIELDS)
    if set(data) & AI_AUTOMATION_FIELDS and not g.api_token.has_scope(SCOPE_AUTOMATION_WRITE):
        raise ApiError(403, "insufficient_scope", f"Token lacks scope '{SCOPE_AUTOMATION_WRITE}'")
    a = AISettings.get_or_create(g.store.id)
    changes = {}
    for field, value in data.items():
        if field in AI_AUTOMATION_BOOL_FIELDS:
            changes[field] = _bool(value, field)
        elif field == "publish_time":
            if not isinstance(value, str) or not TIME_RE.match(value):
                raise ApiError(422, "invalid", "'publish_time' must be HH:MM", field)
            changes[field] = value
        elif field == "auto_translate_languages":
            langs = value.split(",") if isinstance(value, str) else None
            if not langs or any(x not in AI_TRANSLATE_LANGS for x in langs) or len(set(langs)) != len(langs):
                raise ApiError(422, "invalid", "'auto_translate_languages' must be like 'en,de'", field)
            changes[field] = ",".join(langs)
        elif field in AI_TEXT_FIELDS:
            max_len, multiline = AI_TEXT_FIELDS[field]
            changes[field] = _plain(value, field, max_len, multiline=multiline)
        elif field in AI_CHOICE_FIELDS:
            if value not in AI_CHOICE_FIELDS[field]:
                raise ApiError(422, "invalid_choice", f"Unknown value for '{field}'", field)
            changes[field] = value
        else:
            lo, hi = AI_INT_FIELDS[field]
            changes[field] = _int(value, field, lo, hi)
    lo_words = changes.get("blogger_min_words", a.blogger_min_words or 500)
    hi_words = changes.get("blogger_max_words", a.blogger_max_words or 1500)
    if lo_words > hi_words:
        raise ApiError(422, "invalid", "'blogger_min_words' must not exceed 'blogger_max_words'")
    for field, value in changes.items():
        setattr(a, field, value)
    db.session.commit()
    return jsonify(_ai_dict(a))


# ---------------------------------------------------------------------------
# План блогу (теми для ШІ-блогера)
# ---------------------------------------------------------------------------

BLOG_PLAN_FIELDS = ("plan_date", "topic", "keywords", "target_audience", "additional_instructions")
MAX_PENDING_PLANS = 60
MAX_PLAN_DAYS_AHEAD = 180


def _plan_dict(p):
    return {
        "id": p.id,
        "plan_date": p.plan_date.isoformat() if p.plan_date else None,
        "topic": p.topic,
        "keywords": p.keywords,
        "target_audience": p.target_audience,
        "additional_instructions": p.additional_instructions,
        "status": p.status,
        "blog_post_id": p.blog_post_id,
    }


def _plan_date(value):
    if not isinstance(value, str):
        raise ApiError(422, "invalid", "'plan_date' must be a date YYYY-MM-DD", "plan_date")
    try:
        d = date.fromisoformat(value)
    except ValueError:
        raise ApiError(422, "invalid", "'plan_date' must be a date YYYY-MM-DD", "plan_date")
    today = date.today()
    if not (today <= d <= today + timedelta(days=MAX_PLAN_DAYS_AHEAD)):
        raise ApiError(422, "out_of_range",
                       f"'plan_date' must be between today and {MAX_PLAN_DAYS_AHEAD} days ahead", "plan_date")
    return d


@api_bp.route("/blog-plans", methods=["GET"])
@require_scope(SCOPE_READ)
def list_blog_plans():
    plans = (BlogPlan.query.filter_by(store_id=g.store.id)
             .order_by(BlogPlan.plan_date.desc(), BlogPlan.id.desc()).limit(200).all())
    return jsonify({"items": [_plan_dict(p) for p in plans]})


@api_bp.route("/blog-plans", methods=["POST"])
@require_scope(SCOPE_CONTENT_WRITE)
def create_blog_plan():
    data = _json_body()
    _reject_unknown(data, BLOG_PLAN_FIELDS)
    if BlogPlan.query.filter_by(store_id=g.store.id, status="pending").count() >= MAX_PENDING_PLANS:
        raise ApiError(409, "limit_reached", "Too many pending plan entries")
    p = BlogPlan(
        store_id=g.store.id,
        status="pending",
        plan_date=_plan_date(data.get("plan_date")),
        topic=_plain(data.get("topic"), "topic", 255, required=True),
        keywords=_plain(data.get("keywords"), "keywords", 255) or "",
        target_audience=_plain(data.get("target_audience"), "target_audience", 255) or "",
        additional_instructions=_plain(data.get("additional_instructions"), "additional_instructions",
                                       2000, multiline=True) or "",
    )
    db.session.add(p)
    db.session.commit()
    return jsonify(_plan_dict(p)), 201
