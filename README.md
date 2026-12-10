# Shine Platform

One Python (FastAPI) app on Railway with a MySQL database. It contains:

| Part | Where | What it does |
|---|---|---|
| **AI chat** | `/chat` (page) · `/api/chat/*` | Streaming replies from Groq, saved conversation history, per-user rate limits |
| **REST API** | `/docs` (interactive) · `openapi.json` | Typed endpoints, request validation, generated OpenAPI spec, Alembic migrations |
| **Admin dashboard** | `/admin` | Login, roles (admin / viewer / user), tables and charts for chats, orders, webhooks and your own MySQL tables |
| **Webhook receiver** | `/webhooks/shopify` · `/webhooks/{source}` | Signature checks, duplicate protection, automatic retries, dead-letter queue, replay from the dashboard |

## Roles

| Role | Chat | Dashboard (read) | Replay webhooks, manage users |
|---|---|---|---|
| `user` | ✅ (rate limited) | ❌ | ❌ |
| `viewer` | ✅ (rate limited) | ✅ | ❌ |
| `admin` | ✅ (no limit) | ✅ | ✅ |

The first admin is created from `ADMIN_EMAIL` / `ADMIN_PASSWORD` when the app starts. Anyone can register as a `user` at `/chat`; an admin promotes people to `viewer` or `admin` in **Dashboard → Users**.

## Deploy on Railway

1. Push this folder to a GitHub repository.
2. In Railway: **New project → GitHub** → pick the repository.
3. In the same project: **+ Create → Database → MySQL**.
4. Open the app service → **Variables**, and add (see `.env.example`):

   | Variable | Value |
   |---|---|
   | `DATABASE_URL` | `${{MySQL.MYSQL_URL}}` (Railway fills in the MySQL address) |
   | `JWT_SECRET` | a random string, at least 32 characters |
   | `ADMIN_EMAIL`, `ADMIN_PASSWORD` | your first admin login |
   | `GROQ_API_KEY` | your Groq key |
   | `CHAT_SYSTEM_PROMPT` | e.g. `You are a helpful assistant for Shine Jewel (shinejewel.in). Prices are in US dollars ($).` |
   | `SHOPIFY_WEBHOOK_SECRETS` | the webhook signing secret(s) from Shopify, comma separated for several stores |
   | `GENERIC_WEBHOOK_SECRETS` | `source=secret` pairs, e.g. `erp=long-random-secret` |
   | `EXISTING_TABLES` | (optional) your own MySQL tables to show in **My Data**, e.g. `products,stock` |

5. **Settings → Networking → Generate Domain.**
6. Railway runs `alembic upgrade head` (database migrations) and then starts the app (see `railway.json`). Open `https://<your-domain>/healthz` → `{"status":"ok"}`.

On Railway's free plan the app sleeps when idle, and the retry worker only runs while it is awake. For always-on webhooks and retries use the Hobby plan.

## Shopify webhooks

In Shopify admin → **Settings → Notifications → Webhooks**, create webhooks for **Order creation**, **Order update**, **Order payment** and **Order cancellation** with:

- URL: `https://<your-domain>/webhooks/shopify`
- Format: JSON

Copy the signing secret shown on that page ("Your webhooks will be signed with …") into `SHOPIFY_WEBHOOK_SECRETS`. For webhooks registered by a custom app, use that app's client secret instead.

Orders are stored in the `orders` table and appear in the dashboard. Shopify's `X-Shopify-Event-Id` is used so that Shopify's own re-deliveries are not stored twice.

## Generic (any sender) webhooks

POST JSON to `https://<your-domain>/webhooks/<source>` with these headers:

```
X-Webhook-Timestamp: <unix seconds>
X-Webhook-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>." + raw body, keyed with the source's secret>
X-Webhook-Id: <optional unique id, for de-duplication>
X-Webhook-Topic: <optional event name>
```

Requests older than 5 minutes are rejected (protects against replayed requests). Example sender in Python:

```python
import hashlib, hmac, json, time, httpx
body = json.dumps({"sku": "SJ-001", "stock": 4}).encode()
ts = str(int(time.time()))
sig = "sha256=" + hmac.new(b"long-random-secret", ts.encode() + b"." + body, hashlib.sha256).hexdigest()
httpx.post("https://<your-domain>/webhooks/erp", content=body,
           headers={"X-Webhook-Timestamp": ts, "X-Webhook-Signature": sig, "X-Webhook-Topic": "stock.updated"})
```

To act on a generic event, add a handler in `app/webhook_processing.py`:

```python
@handler("erp", "stock.updated")
def update_stock(db, event, data):
    ...
```

## Retries and the dead-letter queue

Every verified webhook is saved first, then processed. If processing fails:

1. it is marked `failed` and retried automatically after 60 s, 120 s, 240 s, … (`WEBHOOK_RETRY_BASE_SECONDS`);
2. after `WEBHOOK_MAX_ATTEMPTS` failures (default 5) it moves to `dead`, the dead-letter queue;
3. an admin can replay one event, or all dead events, from **Dashboard → Webhooks**.

Shopify always receives `200` once the event is saved, so it never disables the webhook because of a processing error on our side.

## Chat API

- `POST /api/auth/register`, `POST /api/auth/login` → bearer token
- `POST /api/chat/conversations` → new conversation
- `POST /api/chat/conversations/{id}/messages` with `{"content": "..."}` → **server-sent events**: `data: {"delta": "..."}` chunks, then `data: {"done": true, "message_id": 123}`
- `GET /api/chat/conversations`, `GET /api/chat/conversations/{id}/messages` → saved history
- `GET /api/chat/rate-limit` → messages used this minute / today

Limits: `RATE_LIMIT_PER_MINUTE` (default 10) and `RATE_LIMIT_PER_DAY` (default 200) per user. Over the limit the API returns `429` with a `Retry-After` header.

## Database migrations

Schema changes go through Alembic:

```bash
# after editing app/models.py
alembic revision --autogenerate -m "describe the change"
alembic upgrade head
```

Railway applies pending migrations on every deploy.

## OpenAPI spec

Live at `/openapi.json` and `/docs`. To refresh the committed copy: `python scripts/export_openapi.py`.

## Run locally

```bash
pip install -r requirements.txt
cp .env.example .env        # set DATABASE_URL to a local MySQL, or leave it out to use SQLite
alembic upgrade head
uvicorn app.main:app --reload
```

## Tests

```bash
pip install pytest
pytest -q                                                    # SQLite
TEST_DATABASE_URL=mysql://user:pass@localhost:3306/test pytest -q   # real MySQL
```
