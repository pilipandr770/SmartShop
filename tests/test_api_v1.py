"""
API /api/v1 для зовнішніх агентів: автентифікація токеном, права (scopes),
термін дії/відкликання, ізоляція магазинів, allowlist полів, санітизація.
"""
import io
from datetime import datetime, timedelta

import pytest
from PIL import Image as PILImage

from extensions import db
from models.api_token import ApiToken, hash_token
from models.blog import BlogPost
from models.product import Category, Product
from models.settings import SiteSettings
from models.store import Store, StoreSubscriptionStatus
from models.user import User, UserRole
from services.html_sanitize import sanitize_html

from .conftest import unique_email, store_host, login_as

ALL = ["read", "catalog:write", "content:write"]


def _make_store(label):
    owner = User(
        email=unique_email(f"api-{label}"),
        role=UserRole.STORE_OWNER.value,
        first_name=label,
        is_verified=True,
    )
    owner.set_password("TestPass123!")
    db.session.add(owner)
    db.session.flush()
    store = Store(
        name=f"Api {label}",
        slug=f"api-{label}-{unique_email('')[:6]}",
        owner_user_id=owner.id,
        plan="starter",
        subscription_status=StoreSubscriptionStatus.ACTIVE,
    )
    db.session.add(store)
    db.session.flush()
    cat = Category(store_id=store.id, name=f"Cat {label}", slug=f"cat-{label}")
    db.session.add(cat)
    db.session.flush()
    product = Product(store_id=store.id, category_id=cat.id, name=f"Prod {label}", price=10.0, stock=1)
    db.session.add(product)
    db.session.commit()
    return {"store_id": store.id, "slug": store.slug, "owner_id": owner.id,
            "category_id": cat.id, "product_id": product.id}


@pytest.fixture()
def api(app):
    with app.app_context():
        a = _make_store("a")
        b = _make_store("b")
        tok_a, raw_a = ApiToken.issue(a["store_id"], "Felix", ALL, 7)
        tok_ro, raw_ro = ApiToken.issue(a["store_id"], "ReadOnly", ["read"], 7)
        tok_b, raw_b = ApiToken.issue(b["store_id"], "Felix", ALL, 7)
        db.session.commit()
        data = {"a": a, "b": b, "raw_a": raw_a, "raw_ro": raw_ro, "raw_b": raw_b,
                "tok_a_id": tok_a.id}
    # Поза app_context: кожен запит тест-клієнта отримує власну сесію БД,
    # як у проді (інакше identity map ховає зміни з інших сесій).
    return data


def H(raw):
    return {"Authorization": f"Bearer {raw}"}


# --- Автентифікація ---------------------------------------------------------

def test_requires_token(client, api):
    assert client.get("/api/v1/store").status_code == 401
    assert client.get("/api/v1/store", headers=H("ssk_wrong")).status_code == 401
    assert client.get("/api/v1/store", headers={"Authorization": api["raw_a"]}).status_code == 401


def test_store_endpoint(client, api):
    r = client.get("/api/v1/store", headers=H(api["raw_a"]))
    assert r.status_code == 200
    j = r.get_json()
    assert j["id"] == api["a"]["store_id"]
    assert set(j["token"]["scopes"]) == set(ALL)
    assert "emerald_dark" in j["presets"]["theme_preset"]


def test_token_hash_only_stored(app, api):
    with app.app_context():
        row = db.session.get(ApiToken, api["tok_a_id"])
        assert row.token_hash == hash_token(api["raw_a"])
        assert api["raw_a"] not in (row.token_hash, row.prefix)
        assert row.last_used_at is None or isinstance(row.last_used_at, datetime)


def test_expired_and_revoked(client, app, api):
    with app.app_context():
        row = db.session.get(ApiToken, api["tok_a_id"])
        row.expires_at = datetime.utcnow() - timedelta(seconds=1)
        db.session.commit()
    assert client.get("/api/v1/store", headers=H(api["raw_a"])).status_code == 401
    with app.app_context():
        row = db.session.get(ApiToken, api["tok_a_id"])
        row.expires_at = datetime.utcnow() + timedelta(days=1)
        row.revoked_at = datetime.utcnow()
        db.session.commit()
    assert client.get("/api/v1/store", headers=H(api["raw_a"])).status_code == 401


def test_inactive_subscription_blocked(client, app, api):
    with app.app_context():
        store = db.session.get(Store, api["a"]["store_id"])
        store.subscription_status = StoreSubscriptionStatus.CANCELED if hasattr(
            StoreSubscriptionStatus, "CANCELED") else "canceled"
        db.session.commit()
    r = client.get("/api/v1/store", headers=H(api["raw_a"]))
    assert r.status_code == 403
    assert r.get_json()["error"] == "subscription_inactive"


def test_store_host_mismatch(client, api):
    r = client.get("/api/v1/store", headers={**H(api["raw_a"]), "Host": store_host(api["b"]["slug"])})
    assert r.status_code == 403
    r = client.get("/api/v1/store", headers={**H(api["raw_a"]), "Host": store_host(api["a"]["slug"])})
    assert r.status_code == 200


# --- Права ------------------------------------------------------------------

def test_read_only_token_cannot_write(client, api):
    r = client.post("/api/v1/categories", json={"name": "X"}, headers=H(api["raw_ro"]))
    assert r.status_code == 403
    r = client.patch("/api/v1/settings", json={"site_name": "X"}, headers=H(api["raw_ro"]))
    assert r.status_code == 403
    assert client.get("/api/v1/categories", headers=H(api["raw_ro"])).status_code == 200


# --- Ізоляція магазинів -----------------------------------------------------

def test_cannot_touch_other_store(client, api):
    b = api["b"]
    h = H(api["raw_a"])
    assert client.get(f"/api/v1/products/{b['product_id']}", headers=h).status_code == 404
    assert client.patch(f"/api/v1/products/{b['product_id']}", json={"name": "pwn"}, headers=h).status_code == 404
    assert client.patch(f"/api/v1/categories/{b['category_id']}", json={"name": "pwn"}, headers=h).status_code == 404
    r = client.post("/api/v1/products", json={"name": "P", "price": 1, "category_id": b["category_id"]}, headers=h)
    assert r.status_code == 422
    names = [p["name"] for p in client.get("/api/v1/products", headers=h).get_json()["items"]]
    assert "Prod b" not in names and "Prod a" in names


# --- Налаштування -----------------------------------------------------------

def test_settings_allowlist_and_validation(client, app, api):
    h = H(api["raw_a"])
    r = client.patch("/api/v1/settings", json={"custom_head_code": "<script>x</script>"}, headers=h)
    assert r.status_code == 422 and r.get_json()["error"] == "unknown_fields"
    for bad in ({"admin_vat_number": "x"}, {"ai_instructions": "x"}, {"privacy_policy_text": "x"}):
        assert client.patch("/api/v1/settings", json=bad, headers=h).status_code == 422
    assert client.patch("/api/v1/settings", json={"theme_preset": "nope"}, headers=h).status_code == 422
    assert client.patch("/api/v1/settings", json={"logo_url": "javascript:alert(1)"}, headers=h).status_code == 422
    assert client.patch("/api/v1/settings", json={"accent_color": "red"}, headers=h).status_code == 422

    r = client.patch("/api/v1/settings", json={
        "site_name": "Bäckerei <b>Müller</b>",
        "about_text": "Zeile 1\nZeile 2",
        "theme_preset": "slate_light",
        "accent_color": "#1a2b3c",
        "logo_url": "/images/abc.webp",
        "contact_email": "info@example.com",
    }, headers=h)
    assert r.status_code == 200, r.get_json()
    with app.app_context():
        s = SiteSettings.get_or_create(api["a"]["store_id"])
        assert s.site_name == "Bäckerei bMüller/b"
        assert s.about_text == "Zeile 1\nZeile 2"
        assert s.theme_preset == "slate_light"
        other = SiteSettings.get_or_create(api["b"]["store_id"])
        assert other.site_name != s.site_name


# --- Каталог ----------------------------------------------------------------

def test_create_category_and_product(client, app, api):
    h = H(api["raw_a"])
    r = client.post("/api/v1/categories", json={"name": "Brot & Brötchen"}, headers=h)
    assert r.status_code == 201
    cat = r.get_json()
    assert cat["slug"] == "brot-broetchen"
    r2 = client.post("/api/v1/categories", json={"name": "Brot & Brötchen"}, headers=h)
    assert r2.get_json()["slug"] == "brot-broetchen-2"

    r = client.post("/api/v1/products", json={
        "name": "Roggenbrot", "price": 4.5, "category_id": cat["id"], "stock": 3,
        "gallery": ["https://example.com/a.jpg"],
    }, headers=h)
    assert r.status_code == 201, r.get_json()
    p = r.get_json()
    assert p["is_active"] is False  # нові товари вимкнені
    assert p["currency"]

    r = client.patch(f"/api/v1/products/{p['id']}", json={"cost_price": 1}, headers=h)
    assert r.status_code == 422
    r = client.patch(f"/api/v1/products/{p['id']}", json={"price": -1}, headers=h)
    assert r.status_code == 422
    r = client.patch(f"/api/v1/products/{p['id']}", json={"price": "1"}, headers=h)
    assert r.status_code == 422
    r = client.patch(f"/api/v1/products/{p['id']}", json={"short_description": "<img src=x onerror=alert(1)>ok"}, headers=h)
    assert r.status_code == 200
    assert "<" not in r.get_json()["short_description"]


def test_no_delete_endpoints(client, api):
    h = H(api["raw_a"])
    assert client.delete(f"/api/v1/products/{api['a']['product_id']}", headers=h).status_code == 405
    assert client.delete(f"/api/v1/categories/{api['a']['category_id']}", headers=h).status_code == 405


def test_no_orders_or_customers(client, api):
    h = H(api["raw_a"])
    for path in ("/api/v1/orders", "/api/v1/customers", "/api/v1/users"):
        assert client.get(path, headers=h).status_code == 404


# --- Картинки ---------------------------------------------------------------

def test_image_upload_reencoded(client, api):
    buf = io.BytesIO()
    PILImage.new("RGB", (3000, 1000), (200, 10, 10)).save(buf, format="PNG")
    buf.seek(0)
    r = client.post("/api/v1/images", data={"file": (buf, "x.png")},
                    headers=H(api["raw_a"]), content_type="multipart/form-data")
    assert r.status_code == 201, r.get_json()
    j = r.get_json()
    assert j["filename"].endswith(".webp")
    img = client.get(j["path"])
    assert img.status_code == 200 and img.mimetype == "image/webp"
    assert max(PILImage.open(io.BytesIO(img.data)).size) <= 1600


def test_image_upload_rejects_non_image(client, api):
    r = client.post("/api/v1/images", data={"file": (io.BytesIO(b"<svg onload=alert(1)>"), "x.svg")},
                    headers=H(api["raw_a"]), content_type="multipart/form-data")
    assert r.status_code == 415


def test_image_upload_needs_write_scope(client, api):
    r = client.post("/api/v1/images", data={"file": (io.BytesIO(b"x"), "x.png")},
                    headers=H(api["raw_ro"]), content_type="multipart/form-data")
    assert r.status_code == 403


# --- Блоки головної ---------------------------------------------------------

def test_homepage_blocks(client, api):
    h = H(api["raw_a"])
    items = client.get("/api/v1/homepage-blocks", headers=h).get_json()["items"]
    assert len(items) >= 4
    bid = items[0]["id"]
    assert client.patch(f"/api/v1/homepage-blocks/{bid}", json={"link_type": "custom", "link_value": "javascript:x"}, headers=h).status_code == 422
    assert client.patch(f"/api/v1/homepage-blocks/{bid}", json={"link_type": "category", "link_value": "cat-b"}, headers=h).status_code == 422
    r = client.patch(f"/api/v1/homepage-blocks/{bid}", json={"title": "Unser Brot", "link_type": "category", "link_value": "cat-a"}, headers=h)
    assert r.status_code == 200 and r.get_json()["link_value"] == "cat-a"
    r = client.post("/api/v1/homepage-blocks", json={"title": "Kontakt", "link_type": "custom", "link_value": "/contacts"}, headers=h)
    assert r.status_code == 201


# --- Блог -------------------------------------------------------------------

def test_blog_drafts_sanitized(client, app, api):
    h = H(api["raw_a"])
    r = client.post("/api/v1/blog-posts", json={
        "title": "Willkommen",
        "content": '<h2>Hallo</h2><p onclick="x()">Text <a href="javascript:alert(1)">l</a></p><script>alert(1)</script><img src="x" onerror="y">',
        "status": "published",
    }, headers=h)
    assert r.status_code == 422  # status не в allowlist
    r = client.post("/api/v1/blog-posts", json={
        "title": "Willkommen",
        "content": '<h2>Hallo</h2><p onclick="x()">Text <a href="javascript:alert(1)">l</a></p><script>alert(1)</script><img src="x" onerror="y">',
    }, headers=h)
    assert r.status_code == 201
    j = r.get_json()
    assert j["status"] == "draft"
    c = j["content"]
    assert "<h2>Hallo</h2>" in c
    for bad in ("script", "onclick", "javascript:", "onerror", "<img"):
        assert bad not in c
    with app.app_context():
        post = db.session.get(BlogPost, j["id"])
        post.status = "published"
        db.session.commit()
    assert client.patch(f"/api/v1/blog-posts/{j['id']}", json={"title": "x"}, headers=h).status_code == 409


def test_sanitizer_keeps_safe_markup():
    out = sanitize_html('<p>Hi <a href="https://example.com" style="x">x</a></p><iframe src="https://e.com"></iframe>')
    assert '<a href="https://example.com"' in out and "style" not in out and "iframe" not in out


# --- Сторінка токенів -------------------------------------------------------

def test_owner_can_create_and_revoke_token(client, app, api):
    a = api["a"]
    host = store_host(a["slug"])
    with app.app_context():
        owner = db.session.get(User, a["owner_id"])
        login_as(client, owner, host=host)
    r = client.post("/admin/api-tokens", data={"name": "Felix", "days": "7", "scopes": ["read", "content:write"]},
                    headers={"Host": host})
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "ssk_" in body
    assert r.headers.get("Cache-Control") == "no-store"
    with app.app_context():
        row = ApiToken.query.filter_by(store_id=a["store_id"], name="Felix").order_by(ApiToken.id.desc()).first()
        assert row.scopes == "read content:write"
        rid = row.id
    r = client.post(f"/admin/api-tokens/{rid}/revoke", headers={"Host": host})
    assert r.status_code == 302
    with app.app_context():
        assert db.session.get(ApiToken, rid).revoked_at is not None


def test_other_owner_cannot_manage_tokens(client, app, api):
    a, b = api["a"], api["b"]
    host_b = store_host(b["slug"])
    with app.app_context():
        owner_a = db.session.get(User, a["owner_id"])
        login_as(client, owner_a, host=host_b)
    assert client.get("/admin/api-tokens", headers={"Host": host_b}).status_code == 403
    r = client.post(f"/admin/api-tokens/{api['tok_a_id']}/revoke", headers={"Host": store_host(a['slug'])})
    # без сесії на хості a - редірект на вхід, не відкликання
    assert r.status_code in (302, 403)


# --- Описи пресетів, ШІ-продавець/блогер, план блогу ----------------------------

def test_store_has_preset_details(client, api):
    d = client.get("/api/v1/store", headers=H(api["raw_ro"])).get_json()
    themes = d["preset_details"]["theme_preset"]
    assert set(themes) == set(d["presets"]["theme_preset"])
    assert themes["slate_light"]["is_dark"] is False and themes["slate_light"]["accent"].startswith("#")
    assert "family" in d["preset_details"]["font_preset"]["system_sans"]
    assert d["preset_details"]["homepage_layout"]["categories_first"]["description"]


def test_ai_settings_text_only(client, app, api):
    h = H(api["raw_a"])
    d = client.get("/api/v1/ai-settings", headers=H(api["raw_ro"])).get_json()
    assert "readonly" in d and "chatbot_enabled" in d["readonly"]
    assert client.patch("/api/v1/ai-settings", json={"chatbot_name": "x"}, headers=H(api["raw_ro"])).status_code == 403
    for bad in ({"auto_publish": True}, {"chatbot_temperature": 2}, {"image_style": "x"},
                {"chatbot_tone": "evil"},
                {"blogger_language": "fr"}, {"blogger_min_words": 50},
                {"blogger_min_words": 2000, "blogger_max_words": 1000}):
        assert client.patch("/api/v1/ai-settings", json=bad, headers=h).status_code == 422, bad
    r = client.patch("/api/v1/ai-settings", json={
        "chatbot_name": "Röstmeister <Bot>", "chatbot_tone": "professional",
        "chatbot_system_prompt": "Du bist der Verkaufsberater der Rösterei. Antworte auf Deutsch.",
        "blogger_language": "de", "blogger_style": "informative",
        "blogger_default_keywords": "Kaffee, Rösterei", "blogger_min_words": 600, "blogger_max_words": 1200,
    }, headers=h)
    assert r.status_code == 200, r.get_json()
    with app.app_context():
        from models.blog import AISettings
        a = AISettings.get_or_create(api["a"]["store_id"])
        assert a.chatbot_name == "Röstmeister Bot" and a.blogger_language == "de"
        assert a.blogger_auto_generate is False or a.blogger_auto_generate is None
        other = AISettings.get_or_create(api["b"]["store_id"])
        assert other.chatbot_name != a.chatbot_name


def test_ai_automation_needs_own_scope(client, app, api):
    h = H(api["raw_a"])
    # a token without automation:write cannot flip the switches (cost for the platform)
    for body in ({"chatbot_enabled": False}, {"blogger_auto_generate": True}, {"publish_time": "09:00"}):
        r = client.patch("/api/v1/ai-settings", json=body, headers=h)
        assert r.status_code == 403 and r.get_json()["error"] == "insufficient_scope", body
    with app.app_context():
        tok, raw = ApiToken.issue(api["a"]["store_id"], "Felix auto", ALL + ["automation:write"], 7)
        db.session.commit()
    h2 = H(raw)
    for bad in ({"chatbot_enabled": "yes"}, {"publish_time": "25:00"}, {"auto_translate_languages": "fr"},
                {"auto_publish": True}, {"chatbot_temperature": 1}):
        assert client.patch("/api/v1/ai-settings", json=bad, headers=h2).status_code == 422, bad
    r = client.patch("/api/v1/ai-settings", json={
        "chatbot_enabled": True, "blogger_enabled": True, "blogger_auto_generate": True,
        "generate_images": False, "auto_translate": False, "publish_time": "09:30",
        "auto_translate_languages": "en,de"}, headers=h2)
    assert r.status_code == 200, r.get_json()
    with app.app_context():
        from models.blog import AISettings
        a = AISettings.get_or_create(api["a"]["store_id"])
        assert a.blogger_auto_generate is True and a.publish_time == "09:30" and a.generate_images is False
        assert not a.auto_publish  # publishing stays with the owner


def test_settings_default_currency(client, app, api):
    h = H(api["raw_a"])
    assert client.patch("/api/v1/settings", json={"default_currency": "euro"}, headers=h).status_code == 422
    r = client.patch("/api/v1/settings", json={"default_currency": "EUR"}, headers=h)
    assert r.status_code == 200 and r.get_json()["default_currency"] == "EUR"


def test_settings_shipping_and_shop_rules(client, app, api):
    h = H(api["raw_a"])
    for bad in ({"pickup_enabled": "yes"}, {"min_order_amount": -1}, {"products_per_page": 500},
                {"admin_password_hash": "x"}, {"b2b_auto_approve": True}, {"privacy_policy_text": "x"},
                {"terms_text": "x"}, {"admin_vat_number": "DE1"}):
        assert client.patch("/api/v1/settings", json=bad, headers=h).status_code == 422, bad
    r = client.patch("/api/v1/settings", json={
        "pickup_enabled": True, "pickup_address": "Hauptstr. 1, 10115 Berlin",
        "pickup_instructions": "Mo-Fr 10-18 Uhr", "min_order_amount": 15, "products_per_page": 12}, headers=h)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["pickup_enabled"] is True and r.get_json()["min_order_amount"] == 15.0


def test_blog_plans_pending_only(client, app, api):
    from datetime import date, timedelta
    h = H(api["raw_a"])
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    for bad in ({"topic": "x"}, {"topic": "x", "plan_date": "2001-01-01"},
                {"topic": "x", "plan_date": (date.today() + timedelta(days=400)).isoformat()},
                {"plan_date": tomorrow}, {"topic": "x", "plan_date": tomorrow, "status": "published"}):
        assert client.post("/api/v1/blog-plans", json=bad, headers=h).status_code == 422, bad
    r = client.post("/api/v1/blog-plans", json={
        "plan_date": tomorrow, "topic": "Filterkaffee richtig brühen", "keywords": "Filterkaffee, Brühen",
        "target_audience": "Kaffee-Einsteiger",
    }, headers=h)
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["status"] == "pending"
    items = client.get("/api/v1/blog-plans", headers=h).get_json()["items"]
    assert [i["topic"] for i in items] == ["Filterkaffee richtig brühen"]
    assert client.get("/api/v1/blog-plans", headers=H(api["raw_b"])).get_json()["items"] == []


def test_storefront_uses_fallbacks_and_store_seo(client, app, api):
    """Товар лише з базовою назвою не має бути порожнім для німецької мови,
    а SEO-поля магазину/товару мають потрапляти у <title>/<meta>."""
    a = api["a"]
    h = H(api["raw_a"])
    client.patch(f"/api/v1/products/{a['product_id']}", json={
        "is_active": True, "short_description": "Kräftiger Röstkaffee",
        "meta_description": "Espresso-Bohnen frisch geröstet",
    }, headers=h)
    client.patch("/api/v1/settings", json={"meta_title": "Rösterei Muster – Kaffee online",
                                           "meta_description": "Frisch gerösteter Kaffee aus der Region"}, headers=h)
    host = {"Host": store_host(a["slug"])}
    html = client.get(f"/product/{a['product_id']}?lang=de", headers=host).get_data(as_text=True)
    assert "Prod a" in html and "Kräftiger Röstkaffee" in html
    assert 'content="Espresso-Bohnen frisch geröstet"' in html
    home = client.get("/?lang=de", headers=host).get_data(as_text=True)
    assert "<title>Rösterei Muster – Kaffee online</title>" in home
    assert 'content="Frisch gerösteter Kaffee aus der Region"' in home
