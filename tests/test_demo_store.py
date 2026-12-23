"""Демо-магазин для показу клієнтам: закритий від пошуковиків і з поміткою "Demo".

Slug-и демо беруться з env DEMO_STORE_SLUGS (у tests/conftest.py: "demo-showcase")."""
import pytest

from extensions import db
from models.store import Store, StoreSubscriptionStatus
from models.user import User, UserRole

from .conftest import store_host, unique_email


@pytest.fixture()
def demo_store(app):
    with app.app_context():
        store = Store.query.filter_by(slug="demo-showcase").first()
        if store is None:
            owner = User(email=unique_email("owner-demo"), role=UserRole.STORE_OWNER.value,
                         first_name="Demo", is_verified=True)
            owner.set_password("TestPass123!")
            db.session.add(owner)
            db.session.flush()
            store = Store(name="Demo", slug="demo-showcase", owner_user_id=owner.id, plan="starter",
                          subscription_status=StoreSubscriptionStatus.ACTIVE)
            db.session.add(store)
            db.session.commit()
    return "demo-showcase"


def test_demo_store_is_hidden_from_search_engines(client, demo_store):
    r = client.get("/", headers={"Host": store_host(demo_store)})
    assert r.status_code == 200
    assert "noindex" in r.headers["X-Robots-Tag"]
    html = r.get_data(as_text=True)
    assert 'content="noindex, nofollow"' in html
    assert "Demo: Beispiel-Shop" in html


def test_demo_store_robots_txt_disallows_everything(client, demo_store):
    r = client.get("/robots.txt", headers={"Host": store_host(demo_store)})
    assert r.get_data(as_text=True).strip() == "User-agent: *\nDisallow: /"


def test_other_stores_stay_indexable(client, default_store):
    r = client.get("/robots.txt", headers={"Host": store_host(default_store.slug)})
    assert "Allow: /" in r.get_data(as_text=True)
    r = client.get("/", headers={"Host": store_host(default_store.slug)})
    assert "X-Robots-Tag" not in r.headers
    assert "Demo: Beispiel-Shop" not in r.get_data(as_text=True)
