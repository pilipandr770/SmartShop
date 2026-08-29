"""
Реалізація SupplierProvider для CJ Dropshipping (developers.cjdropshipping.com).

ПІДТВЕРДЖЕНО з офіційної документації (прочитано напряму 2026-08-28 і
2026-08-29):
  https://developers.cjdropshipping.cn/en/api/api2/api/auth.html
  - POST /authentication/getAccessToken - тіло запиту {"apiKey": "CJUserNum@api@..."}
  - POST /authentication/refreshAccessToken - {"refreshToken": "..."}
  https://developers.cjdropshipping.cn/en/api/api2/api/product.html
  - GET /product/listV2      - пошук каталогу (es-based, з фільтрами)
  - GET /product/query       - повна картка товару + variants[] + inventories[]
  - GET /product/variant/query, GET /product/stock/queryByVid - варіанти й інвентар
  https://developers.cjdropshipping.cn/en/api/api2/api/shopping.html
  - POST /shopping/order/createOrderV2 (НЕ /createOrder) - обов'язкові поля:
    logisticName (з /logistic/freightCalculate) і fromCountryCode.
  - POST /shopping/order/getOrderDetail - статус замовлення ЗА orderId;
    одразу містить orderStatus, trackNumber, trackingProvider.
  - POST /shopping/pay/payBalanceV2 - оплата замовлення з балансу продавця
    (shipmentOrderId = orderId з createOrderV2).
  https://developers.cjdropshipping.cn/en/api/api2/api/logistic.html
  - POST /logistic/freightCalculate - список доступних служб доставки
    (logisticName) для маршруту/товарів - обов'язковий крок ПЕРЕД
    createOrderV2, а не опційний.
  Rate limit: free/v1 - до 1000 запитів/добу, 1 IP - максимум 3 користувачі
  (тому каталог ОБОВ'ЯЗКОВО кешується на своєму боці, не прокситься 1:1).

ПІДТВЕРДЖЕНО ЖИВИМ ТЕСТОМ 2026-08-29: getAccessToken з реальним ключем
формату CJUserNum@api@... повернув code=200, result=true, справжній
accessToken/refreshToken - автентифікація працює на реальному акаунті, не
лише за документацією.

ЩЕ НЕ ПІДТВЕРДЖЕНО прямим тестуванням (лише форма запиту/відповіді за
документацією, не поведінка на реальному замовленні):
  - Чи /logistic/freightCalculate завжди повертає хоча б одну опцію для
    довільної пари країн/товарів, чи потрібен fallback.
  - Точна структура помилки payBalanceV2 при недостатньому балансі
    (мало б підняти SupplierProviderError з зрозумілим повідомленням для
    продавця - зараз обробляється загальним _request(), варто звірити
    код помилки й, за потреби, завести окремий виняток
    SupplierInsufficientBalanceError).
"""
import requests
from datetime import datetime, timedelta, timezone

from .base import (
    SupplierProvider,
    SupplierProduct,
    SupplierVariant,
    SupplierOrderResult,
    SupplierProviderError,
    SupplierAuthError,
    SupplierOutOfStockError,
)

BASE_URL = "https://developers.cjdropshipping.com/api2.0/v1"
REQUEST_TIMEOUT = 20  # секунд
DEFAULT_FROM_COUNTRY = "CN"  # більшість складів CJ - Китай, якщо продавець не вказав інше


def _parse_price(raw) -> float:
    """CJ повертає sellPrice то одним числом, то діапазоном-рядком типу
    "4.13 -- 8.51" (мін-макс цін варіантів товару в /product/listV2) -
    підтверджено живим тестом 2026-08-29 (float("4.13 -- 8.51") падав з
    ValueError). Для діапазону беремо нижню межу - вона консервативніша
    орієнтир собівартості, ніж верхня."""
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if "--" in text:
        text = text.split("--")[0].strip()
    try:
        return float(text)
    except ValueError:
        return 0.0


class CJProvider(SupplierProvider):

    # ------------------------------------------------------------------
    # Автентифікація
    # ------------------------------------------------------------------

    def _access_token(self) -> str:
        """Повертає дійсний CJ-Access-Token, автентифікуючись за потреби.
        Кешує токен в self.tokens, щоб не логінитись при кожному виклику
        (важливо через добовий ліміт запитів)."""
        token = self.tokens.get("access_token")
        expires_at = self.tokens.get("expires_at")  # ISO-рядок

        if token and expires_at:
            try:
                expiry = datetime.fromisoformat(expires_at)
                # CJ повертає accessTokenExpiryDate зі зсувом (напр. "+08:00")
                # - timezone-aware datetime. Порівняння з naive
                # datetime.utcnow() кидає TypeError "can't compare
                # offset-naive and offset-aware datetimes" (підтверджено
                # живим тестом 2026-08-29 - падало саме на ДРУГОМУ виклику
                # провайдера в межах одного запиту, коли токен вже
                # закешовано з реальною датою від CJ). Якщо ж рядок
                # naive (як у фолбеку нижче), вважаємо його UTC.
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                if expiry > datetime.now(timezone.utc) + timedelta(minutes=5):
                    return token
            except ValueError:
                pass  # пошкоджений формат дати - переавторизуємось нижче

        return self._authenticate()

    def _authenticate(self) -> str:
        """POST /authentication/getAccessToken - тіло запиту {"apiKey": "..."}."""
        api_key = self.credentials.get("api_key")
        if not api_key:
            raise SupplierAuthError("У SupplierAccount.credentials відсутній api_key для CJ (формат CJUserNum@api@...).")

        try:
            resp = requests.post(
                f"{BASE_URL}/authentication/getAccessToken",
                json={"apiKey": api_key},
                timeout=REQUEST_TIMEOUT,
            )
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            raise SupplierAuthError(f"Не вдалося з'єднатись з CJ auth API: {e}")

        if not data.get("result"):
            raise SupplierAuthError(f"CJ auth відхилив запит: {data.get('message')}")

        payload = data["data"]
        access_token = payload["accessToken"]
        expires_at = payload.get("accessTokenExpiryDate") or (
            datetime.now(timezone.utc) + timedelta(days=15)
        ).isoformat()

        self.tokens = {
            "access_token": access_token,
            "refresh_token": payload.get("refreshToken"),
            "expires_at": expires_at,
        }
        self.tokens_changed = True  # сигнал викликаючому коду зберегти self.tokens в БД
        return access_token

    def _headers(self) -> dict:
        return {"CJ-Access-Token": self._access_token(), "Content-Type": "application/json"}

    def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            resp = requests.request(method, f"{BASE_URL}{path}", headers=self._headers(),
                                     timeout=REQUEST_TIMEOUT, **kwargs)
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            raise SupplierProviderError(f"Помилка запиту до CJ ({path}): {e}")

        if not data.get("result", data.get("success")):
            code = data.get("code")
            message = data.get("message", "Невідома помилка CJ")
            raise SupplierProviderError(f"CJ API помилка [{code}]: {message}")

        return data.get("data")

    # ------------------------------------------------------------------
    # Каталог
    # ------------------------------------------------------------------

    def fetch_products(self, keyword: str = None, page: int = 1, page_size: int = 20) -> list:
        params = {"page": page, "size": min(page_size, 100)}
        if keyword:
            params["keyWord"] = keyword
        if self.credentials.get("default_warehouse_country"):
            params["countryCode"] = self.credentials["default_warehouse_country"]

        data = self._request("GET", "/product/listV2", params=params)
        products = []
        for block in data.get("content", []):
            for p in block.get("productList", []):
                products.append(SupplierProduct(
                    external_pid=p["id"],
                    name=p.get("nameEn") or "",
                    sku=p.get("sku") or "",
                    image_url=p.get("bigImage"),
                    base_cost_price=_parse_price(p.get("sellPrice")),
                    delivery_days=p.get("deliveryCycle"),
                    category_name=p.get("threeCategoryName"),
                ))
        return products

    def fetch_product_details(self, external_pid: str) -> SupplierProduct:
        data = self._request("GET", "/product/query", params={"pid": external_pid})

        variants = [
            SupplierVariant(
                external_vid=v["vid"],
                sku=v.get("variantSku") or "",
                name=v.get("variantNameEn") or v.get("variantKey") or "",
                cost_price=_parse_price(v.get("variantSellPrice")),
                weight_g=v.get("variantWeight"),
                image_url=v.get("variantImage"),
            )
            for v in data.get("variants", [])
        ]

        return SupplierProduct(
            external_pid=data["pid"],
            name=data.get("productNameEn") or "",
            sku=data.get("productSku") or "",
            image_url=data.get("bigImage"),
            base_cost_price=_parse_price(data.get("sellPrice")),
            variants=variants,
            category_name=data.get("categoryName"),
        )

    def get_variant_inventory(self, external_vid: str) -> int:
        """Сумарний залишок варіанта по всіх складах - викликати перед
        create_order() для товарів, де це критично."""
        data = self._request("GET", "/product/stock/queryByVid", params={"vid": external_vid})
        return sum(item.get("totalInventoryNum", 0) for item in (data or []))

    # ------------------------------------------------------------------
    # Доставка (потрібно ПЕРЕД створенням замовлення - CJ вимагає
    # logisticName у createOrderV2, без freightCalculate його ніде взяти)
    # ------------------------------------------------------------------

    def _pick_logistic_name(self, from_country: str, to_country: str, lines) -> str:
        """Викликає /logistic/freightCalculate і повертає logisticName
        першої доступної служби доставки для цього маршруту/товарів.

        MVP-рішення: береться ПЕРША опція зі списку, що повернув CJ, без
        порівняння ціни/строку доставки."""
        payload = {
            "startCountryCode": from_country,
            "endCountryCode": to_country,
            "products": [
                {"vid": line.external_vid, "quantity": line.quantity}
                for line in lines
            ],
        }
        data = self._request("POST", "/logistic/freightCalculate", json=payload)
        options = data if isinstance(data, list) else (data or {}).get("list", [])
        if not options:
            raise SupplierProviderError(
                f"CJ не повернув жодної служби доставки для маршруту {from_country}->{to_country}."
            )
        return options[0]["logisticName"]

    # ------------------------------------------------------------------
    # Замовлення
    # ------------------------------------------------------------------

    def create_order(self, lines, address, reference) -> SupplierOrderResult:
        if not lines:
            raise SupplierProviderError("create_order викликано без жодної позиції товару.")

        from_country = self.credentials.get("default_warehouse_country") or DEFAULT_FROM_COUNTRY
        logistic_name = self._pick_logistic_name(from_country, address.country_code, lines)

        order_payload = {
            "orderNumber": reference,  # ідемпотентність: CJ не створить дубль при повторі
            "fromCountryCode": from_country,
            "logisticName": logistic_name,
            "shippingCountryCode": address.country_code,
            "shippingProvince": "",
            "shippingCity": address.city,
            "shippingAddress": address.street,
            "shippingCustomerName": address.name,
            "shippingZip": address.postal_code,
            "shippingPhone": address.phone,
            "email": address.email,
            "products": [
                {"vid": line.external_vid, "quantity": line.quantity}
                for line in lines
            ],
        }

        data = self._request("POST", "/shopping/order/createOrderV2", json=order_payload)
        order_id = data["orderId"]
        order_code = data.get("orderCode", order_id)

        # Оплата з балансу продавця - підтверджений ендпоінт і формат.
        self._request("POST", "/shopping/pay/payBalanceV2", json={
            "shipmentOrderId": order_id,
        })

        return SupplierOrderResult(
            external_order_id=order_id,
            external_order_code=order_code,
            status="created",
        )

    def get_order_status(self, external_order_id: str) -> dict:
        """POST /shopping/order/getOrderDetail - повертає orderStatus,
        trackNumber, trackingProvider одним запитом."""
        return self._request("GET", "/shopping/order/getOrderDetail", params={"orderId": external_order_id})

    def get_tracking(self, external_order_id: str) -> dict:
        """CJ повертає трек-номер прямо в getOrderDetail (поля trackNumber/
        trackingProvider) - окремий виклик для цього не потрібен."""
        data = self.get_order_status(external_order_id)
        if not data or not data.get("trackNumber"):
            return {}
        return {
            "tracking_number": data.get("trackNumber"),
            "carrier_name": data.get("trackingProvider"),
        }
