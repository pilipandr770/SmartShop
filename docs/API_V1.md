# SmartShop API v1 (для зовнішніх агентів)

API потрібне, щоб зовнішній помічник (наприклад, ШІ-агент Felix) міг налаштувати
вітрину магазину за дорученням власника. Доступ видає сам власник у
**Адмін → API-токени** (`/admin/api-tokens`).

## Токени

- Формат `ssk_…`, показується один раз, у БД лише SHA-256 хеш.
- Прив'язаний до одного магазину, термін дії 1/7/30/90 днів, можна відкликати.
- Права: `read` (завжди), `catalog:write` (категорії, товари, картинки),
  `content:write` (тексти, дизайн-пресети, блоки головної, чернетки блогу, картинки).
- Створювати й відкликати може лише власник магазину (не staff), навіть у DEMO_MODE.
- Ліміти: 120 запитів/хв на токен, 600/год на IP.

`Authorization: Bearer ssk_…` — магазин визначається токеном. Якщо запит прийшов
на піддомен іншого магазину — `403 store_mismatch`. Неактивна підписка — `403`.

## Чого API не вміє (навмисно)

Замовлення, клієнти, користувачі, оплати/Stripe, доставка, юридичні та B2B-налаштування,
код у `<head>`, аналітика. У ШІ-продавця і ШІ-блогера через API змінюються лише
тексти та стиль; вмикання, автогенерація, автопублікація, картинки, автопереклад
і параметри моделі залишаються за власником (поле `readonly` у відповіді).
Платформні правила чат-бота (`services/ai_guardrails.py`) API не змінює. Нічого не видаляється. Нові товари
створюються вимкненими (`is_active=false`), блог — лише чернетки. Публікує власник.

## Ендпоінти

| Метод | Шлях | Право |
|---|---|---|
| GET | `/api/v1/store` | read |
| GET / PATCH | `/api/v1/settings` | read / content:write |
| GET / POST | `/api/v1/categories` | read / catalog:write |
| PATCH | `/api/v1/categories/<id>` | catalog:write |
| GET / POST | `/api/v1/products` (`?page=&per_page=`) | read / catalog:write |
| GET / PATCH | `/api/v1/products/<id>` | read / catalog:write |
| POST | `/api/v1/images` (multipart `file`, JPEG/PNG/WEBP ≤ 8 MB → WebP ≤ 1600 px) | catalog:write або content:write |
| GET / POST | `/api/v1/homepage-blocks` | read / content:write |
| PATCH | `/api/v1/homepage-blocks/<id>` | content:write |
| GET / POST | `/api/v1/blog-posts` | read / content:write |
| PATCH | `/api/v1/blog-posts/<id>` (лише чернетки) | content:write |
| GET / PATCH | `/api/v1/ai-settings` (ім'я, тон, інструкції бота; стиль, мова, ключові слова блогера) | read / content:write |
| GET / POST | `/api/v1/blog-plans` (теми на дату, статус `pending`, до 180 днів наперед, ≤ 60 відкритих) | read / content:write |

`GET /api/v1/store` повертає також `preset_details`: кольори кожної теми
(`is_dark`, `bg_main`, `accent`, `text_main`…), сімейство шрифту, опис
розкладки головної і базовий розмір шрифту, щоб агент обирав дизайн не наосліп.

Невідомі поля → `422 unknown_fields`. Текстові поля очищаються від `<`/`>`,
URL лише `http(s)://` або шлях сайту, HTML блогу проходить allowlist-санітайзер.
Помилки: `{"error": "<code>", "message": "...", "field": "..."}`.
