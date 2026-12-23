"""DHL Paket (Parcel DE Shipping API v2): провайдер перевіряється на моках,
без мережі (реальний sandbox - окремо, див. docs/DHL_PAKET.md)."""
import pytest

from services.shipping.base import Address, ShippingProviderError
from services.shipping.dhl_paket_provider import (
    DHLPaketProvider, PRODUCT_DOMESTIC, PRODUCT_EU, SANDBOX_BASE_URL, PRODUCTION_BASE_URL,
)

CREDS = {
    "api_key": "key", "gkp_user": "user", "gkp_password": "pw",
    "account_number": "3333 3333 3301 02", "price_domestic": "6,19", "price_eu": "12.99",
}
SHOP = Address(name="Shop GmbH", street="Hauptstr. 1", city="Bonn", postal_code="53113", country_code="DE", phone="+49 1")
BUYER_DE = Address(name="Maria Muster", street="Weg 2", city="Berlin", postal_code="10115", country_code="de", phone="+49 2")
BUYER_AT = Address(name="Max Muster", street="Gasse 3", city="Wien", postal_code="1010", country_code="AT", phone="+43 3")
BUYER_US = Address(name="Jo", street="Main St 1", city="NYC", postal_code="10001", country_code="US")


class FakeResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data
        self.text = str(data)

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


def ok_response():
    return FakeResponse(200, {"items": [{
        "shipmentNo": "340434310428091700",
        "sstatus": {"title": "OK", "status": 200},
        "label": {"url": "https://api-sandbox.dhl.com/labels?token=x", "format": "PDF"},
    }]})


@pytest.fixture
def post(monkeypatch):
    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return fake_post.response

    fake_post.response = ok_response()
    monkeypatch.setattr("services.shipping.dhl_paket_provider.requests.post", fake_post)
    fake_post.calls = calls
    return fake_post


def test_rates_domestic_and_eu_use_configured_prices():
    p = DHLPaketProvider(CREDS)
    dom = p.get_rates(SHOP, BUYER_DE, 2)
    assert [(r.service_code, r.price, r.currency) for r in dom] == [(PRODUCT_DOMESTIC, 6.19, "EUR")]
    eu = p.get_rates(SHOP, BUYER_AT, 2)
    assert [(r.service_code, r.price) for r in eu] == [(PRODUCT_EU, 12.99)]


def test_rates_empty_when_unsupported_overweight_or_no_price():
    p = DHLPaketProvider(CREDS)
    assert p.get_rates(SHOP, BUYER_US, 1) == []
    assert p.get_rates(SHOP, BUYER_DE, 40) == []
    assert DHLPaketProvider({**CREDS, "price_domestic": ""}).get_rates(SHOP, BUYER_DE, 1) == []
    foreign_origin = Address(name="x", street="y", city="z", postal_code="1", country_code="AT")
    assert p.get_rates(foreign_origin, BUYER_DE, 1) == []


def test_create_shipment_request_and_result(post):
    result = DHLPaketProvider(CREDS, is_sandbox=True).create_shipment(SHOP, BUYER_DE, 1.5, PRODUCT_DOMESTIC, "ORD-42")
    url, kw = post.calls[0]
    assert url == f"{SANDBOX_BASE_URL}/orders"
    assert kw["headers"]["dhl-api-key"] == "key"
    assert kw["auth"] == ("user", "pw")
    assert kw["params"]["includeDocs"] == "URL"
    shipment = kw["json"]["shipments"][0]
    assert shipment["product"] == PRODUCT_DOMESTIC
    assert shipment["billingNumber"] == "33333333330102"
    assert shipment["refNo"] == "ORD-42--"           # доповнено до мінімуму 8 символів
    assert shipment["shipper"]["country"] == "DEU" and shipment["consignee"]["country"] == "DEU"
    assert "phone" not in shipment["consignee"]       # у межах Німеччини телефон отримувача не передаємо
    assert shipment["details"]["weight"] == {"uom": "kg", "value": 1.5}
    assert result.tracking_number == "340434310428091700"
    assert result.label_url.startswith("https://")


def test_production_url_and_eu_product(post):
    DHLPaketProvider(CREDS, is_sandbox=False).create_shipment(SHOP, BUYER_AT, 1, "", "ORDER-0001")
    url, kw = post.calls[0]
    assert url == f"{PRODUCTION_BASE_URL}/orders"
    assert kw["json"]["shipments"][0]["product"] == PRODUCT_EU
    assert kw["json"]["shipments"][0]["consignee"]["phone"] == "+43 3"


def test_errors(post):
    p = DHLPaketProvider(CREDS)
    with pytest.raises(ShippingProviderError):
        p.create_shipment(SHOP, BUYER_US, 1, "", "ORDER-0001")           # поза ЄС
    with pytest.raises(ShippingProviderError):
        p.create_shipment(SHOP, BUYER_DE, 40, "", "ORDER-0001")          # занадто важко
    with pytest.raises(ShippingProviderError):
        p.create_shipment(SHOP, BUYER_DE, 1, PRODUCT_EU, "ORDER-0001")   # продукт не підходить
    with pytest.raises(ShippingProviderError):
        DHLPaketProvider({**CREDS, "account_number": ""}).create_shipment(SHOP, BUYER_DE, 1, "", "ORDER-0001")

    post.response = FakeResponse(401, {"title": "Unauthorized", "detail": "Wrong credentials"})
    with pytest.raises(ShippingProviderError, match="Wrong credentials"):
        p.create_shipment(SHOP, BUYER_DE, 1, "", "ORDER-0001")

    post.response = FakeResponse(207, {"items": [{
        "sstatus": {"title": "Bad", "status": 400},
        "validationMessages": [{"property": "consignee.postalCode", "validationMessage": "invalid"}],
    }]})
    with pytest.raises(ShippingProviderError, match="consignee.postalCode: invalid"):
        p.create_shipment(SHOP, BUYER_DE, 1, "", "ORDER-0001")

    post.response = FakeResponse(500, None)
    with pytest.raises(ShippingProviderError, match="500"):
        p.create_shipment(SHOP, BUYER_DE, 1, "", "ORDER-0001")


def test_network_error(monkeypatch):
    import requests

    def boom(*a, **k):
        raise requests.ConnectionError("down")

    monkeypatch.setattr("services.shipping.dhl_paket_provider.requests.post", boom)
    with pytest.raises(ShippingProviderError, match="мережі"):
        DHLPaketProvider(CREDS).create_shipment(SHOP, BUYER_DE, 1, "", "ORDER-0001")
