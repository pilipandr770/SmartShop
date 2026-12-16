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

Замовлення, клієнти, користувачі, оплати/Stripe, юридичні та B2B-налаштування,
інструкції ШІ-чату, код у `<head>`, аналітика. Нічого не видаляється. Нові товари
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

Невідомі поля → `422 unknown_fields`. Текстові поля очищаються від `<`/`>`,
URL лише `http(s)://` або шлях сайту, HTML блогу проходить allowlist-санітайзер.
Помилки: `{"error": "<code>", "message": "...", "field": "..."}`.
