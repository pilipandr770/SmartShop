"""
DHL Paket (Parcel DE Shipping API v2, "Post & Parcel Germany") - провайдер
для німецьких інтернет-магазинів з договором DHL Geschäftskunden.

Це НЕ DHL Express (див. dhl_provider.py): інший API, інша авторизація і
інша модель цін.

Що вміє:
- V01PAK (DHL Paket) для відправок Німеччина -> Німеччина;
- V53WPAK (DHL Paket International) Німеччина -> країни ЄС (без митних
  документів). Країни поза ЄС не підтримуються: потрібна митна декларація.
- створює відправлення і повертає трек-номер та посилання на етикетку PDF
  (includeDocs=URL, посилання діє для друку/завантаження).

Тарифів через API немає: DHL не віддає ціну, ціна береться з договору
продавця. Тому get_rates() повертає фіксовані ціни, які продавець вносить
сам (price_domestic / price_eu). Без цін тарифів немає, і checkout не
пропонує DHL Paket.

Автентифікація (як у офіційній специфікації): заголовок dhl-api-key (ключ
додатка з developer.dhl.com) + Basic Auth (логін і пароль GKP, тобто
Geschäftskundenportal, або системний користувач). Креденшели:
  api_key, gkp_user, gkp_password,
  account_number = Abrechnungsnummer (14 знаків, напр. 33333333330102),
  price_domestic, price_eu (необов'язково, у EUR).

СТАТУС: написано за специфікацією parcel-de-shipping v2.1.x і покрито
тестами на моках. НЕ перевірено на реальному sandbox - перед використанням
прогнати з sandbox-ключами (див. docs/DHL_PAKET.md).
"""
import re
import requests

from .base import ShippingProvider, RateOption, ShipmentResult, ShippingProviderError

SANDBOX_BASE_URL = "https://api-sandbox.dhl.com/parcel/de/shipping/v2"
PRODUCTION_BASE_URL = "https://api-eu.dhl.com/parcel/de/shipping/v2"

REQUEST_TIMEOUT = 20  # секунд
MAX_WEIGHT_KG = 31.5
MIN_WEIGHT_KG = 0.01

PRODUCT_DOMESTIC = "V01PAK"
PRODUCT_EU = "V53WPAK"

# DHL очікує країну у форматі ISO 3166-1 alpha-3 (DEU), а SmartShop зберігає
# alpha-2. Тут Німеччина і країни ЄС (їх єдиних ми підтримуємо без митниці).
_ISO2_TO_ISO3 = {
    "DE": "DEU", "AT": "AUT", "BE": "BEL", "BG": "BGR", "HR": "HRV", "CY": "CYP",
    "CZ": "CZE", "DK": "DNK", "EE": "EST", "FI": "FIN", "FR": "FRA", "GR": "GRC",
    "HU": "HUN", "IE": "IRL", "IT": "ITA", "LV": "LVA", "LT": "LTU", "LU": "LUX",
    "MT": "MLT", "NL": "NLD", "PL": "POL", "PT": "PRT", "RO": "ROU", "SK": "SVK",
    "SI": "SVN", "ES": "ESP", "SE": "SWE",
}


def _clip(value, length):
    return (value or "").strip()[:length]


def _parse_price(raw):
    """'6,19' / '6.19' / 6.19 -> 6.19; порожнє або некоректне -> None."""
    if raw is None or raw == "":
        return None
    try:
        price = float(str(raw).replace(",", ".").strip())
    except ValueError:
        return None
    return price if price >= 0 else None


class DHLPaketProvider(ShippingProvider):
    def __init__(self, credentials: dict, is_sandbox: bool = True):
        super().__init__(credentials, is_sandbox)
        creds = credentials or {}
        self.api_key = creds.get("api_key", "")
        self.gkp_user = creds.get("gkp_user", "")
        self.gkp_password = creds.get("gkp_password", "")
        self.billing_number = re.sub(r"\s+", "", creds.get("account_number", ""))
        self.price_domestic = _parse_price(creds.get("price_domestic"))
        self.price_eu = _parse_price(creds.get("price_eu"))
        self.base_url = SANDBOX_BASE_URL if is_sandbox else PRODUCTION_BASE_URL

    # ------------------------------------------------------------------
    # Допоміжне
    # ------------------------------------------------------------------

    def _headers(self):
        return {
            "dhl-api-key": self.api_key,
            "Accept": "application/json",
            "Accept-Language": "de-DE",
        }

    def _auth(self):
        return (self.gkp_user, self.gkp_password)

    @staticmethod
    def product_for(origin, destination):
        """V01PAK для DE->DE, V53WPAK для DE->ЄС, інакше None (не підтримується)."""
        if (origin.country_code or "").upper() != "DE":
            return None
        dest = (destination.country_code or "").upper()
        if dest == "DE":
            return PRODUCT_DOMESTIC
        if dest in _ISO2_TO_ISO3:
            return PRODUCT_EU
        return None

    @staticmethod
    def _party(address, with_phone=True):
        iso3 = _ISO2_TO_ISO3.get((address.country_code or "").upper())
        if not iso3:
            raise ShippingProviderError(
                f"DHL Paket: країна {address.country_code!r} не підтримується (лише Німеччина і ЄС)."
            )
        party = {
            "name1": _clip(address.name, 50),
            "addressStreet": _clip(address.street, 50),
            "postalCode": _clip(address.postal_code, 10),
            "city": _clip(address.city, 40),
            "country": iso3,
        }
        if with_phone and address.phone:
            party["phone"] = _clip(address.phone, 20)
        return party

    # ------------------------------------------------------------------
    # Інтерфейс ShippingProvider
    # ------------------------------------------------------------------

    def get_rates(self, origin, destination, weight_kg):
        product = self.product_for(origin, destination)
        if product is None:
            return []
        if weight_kg and weight_kg > MAX_WEIGHT_KG:
            return []
        if product == PRODUCT_DOMESTIC:
            price, name, eta = self.price_domestic, "DHL Paket", 2
        else:
            price, name, eta = self.price_eu, "DHL Paket International", 5
        if price is None:
            return []
        return [RateOption(service_code=product, name=name, price=price, currency="EUR", eta_days=eta)]

    def create_shipment(self, origin, destination, weight_kg, service_code, reference):
        product = self.product_for(origin, destination)
        if product is None:
            raise ShippingProviderError("DHL Paket: ця пара країн не підтримується (лише DE -> DE/ЄС).")
        # service_code з checkout приймаємо, лише якщо він збігається з тим,
        # що підходить за країнами; інакше вірним вважаємо розрахований.
        if service_code in (PRODUCT_DOMESTIC, PRODUCT_EU) and service_code != product:
            raise ShippingProviderError(
                f"DHL Paket: продукт {service_code} не підходить для {origin.country_code}->{destination.country_code}."
            )
        if not self.billing_number:
            raise ShippingProviderError("DHL Paket: не вказано Abrechnungsnummer (номер акаунту).")

        weight = round(weight_kg or 1.0, 3)
        if weight > MAX_WEIGHT_KG:
            raise ShippingProviderError(f"DHL Paket: вага {weight} кг перевищує максимум {MAX_WEIGHT_KG} кг.")
        weight = max(weight, MIN_WEIGHT_KG)

        # refNo в DHL має бути 8-35 символів
        ref = _clip(str(reference or ""), 35)
        if len(ref) < 8:
            ref = ref.ljust(8, "-") if ref else "SMARTSHOP"

        domestic = product == PRODUCT_DOMESTIC
        payload = {
            "profile": "STANDARD_GRUPPENPROFIL",
            "shipments": [{
                "product": product,
                "billingNumber": self.billing_number,
                "refNo": ref,
                "shipper": self._party(origin),
                # Для відправок усередині Німеччини DHL не приймає телефон отримувача.
                "consignee": self._party(destination, with_phone=not domestic),
                "details": {"weight": {"uom": "kg", "value": weight}},
            }],
        }

        try:
            response = requests.post(
                f"{self.base_url}/orders",
                params={"includeDocs": "URL", "docFormat": "PDF"},
                json=payload,
                headers=self._headers(),
                auth=self._auth(),
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as e:
            raise ShippingProviderError(f"DHL Paket: помилка мережі: {e}") from e

        try:
            data = response.json()
        except ValueError:
            data = {}

        if response.status_code >= 400:
            raise ShippingProviderError(
                f"DHL Paket: HTTP {response.status_code}: {self._error_text(data) or response.text[:200]}"
            )

        items = data.get("items") or []
        if not items:
            raise ShippingProviderError("DHL Paket: у відповіді немає відправлень.")
        item = items[0]
        status = (item.get("sstatus") or {}).get("status") or (item.get("sstatus") or {}).get("statusCode") or 200
        tracking = item.get("shipmentNo", "")
        if status >= 400 or not tracking:
            raise ShippingProviderError(
                f"DHL Paket: відправлення не створено: {self._error_text(item) or 'немає трек-номера'}"
            )

        label_url = (item.get("label") or {}).get("url", "")
        return ShipmentResult(tracking_number=tracking, label_url=label_url, carrier_shipment_id=tracking)

    @staticmethod
    def _error_text(data):
        """Збирає зрозумілий текст помилки з відповіді DHL (різні форми для 400 і для items)."""
        if not isinstance(data, dict):
            return ""
        parts = []
        for key in ("title", "detail"):
            if data.get(key):
                parts.append(str(data[key]))
        status = data.get("sstatus") or data.get("status")
        if isinstance(status, dict):
            for key in ("title", "detail"):
                if status.get(key):
                    parts.append(str(status[key]))
        for msg in data.get("validationMessages") or []:
            if isinstance(msg, dict):
                text = msg.get("validationMessage") or msg.get("message")
                prop = msg.get("property")
                if text:
                    parts.append(f"{prop}: {text}" if prop else str(text))
        for sub in data.get("items") or []:
            sub_text = DHLPaketProvider._error_text(sub)
            if sub_text:
                parts.append(sub_text)
        return "; ".join(dict.fromkeys(parts))[:500]
