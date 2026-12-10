"""End-to-end tests. Run: pytest -q   (uses a temporary SQLite database and a fake LLM)."""
import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = Path(tempfile.mkdtemp()) / "test.db"
DB_URL = os.environ.get("TEST_DATABASE_URL", f"sqlite:///{DB}")  # set to a MySQL URL to test on MySQL
os.environ.update({
    "DATABASE_URL": DB_URL, "JWT_SECRET": "test-secret-key-that-is-long-enough-123", "ADMIN_EMAIL": "admin@example.com",
    "ADMIN_PASSWORD": "admin-pass-123", "RATE_LIMIT_PER_MINUTE": "3", "RATE_LIMIT_PER_DAY": "50",
    "SHOPIFY_WEBHOOK_SECRETS": "shp-secret", "GENERIC_WEBHOOK_SECRETS": "erp=erp-secret",
    "WEBHOOK_MAX_ATTEMPTS": "3", "WEBHOOK_RETRY_BASE_SECONDS": "0", "RETRY_WORKER_ENABLED": "false",
    "EXISTING_TABLES": "legacy_products",
})
subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, check=True, env=os.environ)
sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine, text  # noqa: E402
from app.config import Settings  # noqa: E402
with create_engine(Settings().database_url).begin() as conn:  # a pretend "existing" table
    conn.execute(text("DROP TABLE IF EXISTS legacy_products"))
    conn.execute(text("CREATE TABLE legacy_products (id INTEGER PRIMARY KEY, sku VARCHAR(20), price DECIMAL(10,2))"))
    conn.execute(text("INSERT INTO legacy_products (id, sku, price) VALUES (1, 'SJ-001', 99.50), (2, 'SJ-002', 149.00)"))

from fastapi.testclient import TestClient  # noqa: E402

from app import llm  # noqa: E402
from app.main import app  # noqa: E402
from app.webhook_processing import retry_due_events  # noqa: E402

llm.chat_streamer = lambda messages: iter(["Hello", " there", "!"])
client = TestClient(app)
client.__enter__()  # runs startup (creates the admin)


def login(email, pw):
    r = client.post("/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def make_user(email, pw="password123"):
    assert client.post("/api/auth/register", json={"email": email, "password": pw}).status_code == 201
    return login(email, pw)


ADMIN = login("admin@example.com", "admin-pass-123")


def shopify_post(body: dict, topic="orders/create", event_id=None, secret="shp-secret"):
    raw = json.dumps(body).encode()
    sig = base64.b64encode(hmac.new(secret.encode(), raw, hashlib.sha256).digest()).decode()
    headers = {"X-Shopify-Hmac-Sha256": sig, "X-Shopify-Topic": topic, "X-Shopify-Shop-Domain": "shinejewel.myshopify.com",
               "Content-Type": "application/json"}
    if event_id:
        headers["X-Shopify-Event-Id"] = event_id
    return client.post("/webhooks/shopify", content=raw, headers=headers)


def test_validation_errors():
    assert client.post("/api/auth/register", json={"email": "bad", "password": "x"}).status_code == 422
    u = make_user("val@example.com")
    c = client.post("/api/chat/conversations", json={}, headers=u).json()
    r = client.post(f"/api/chat/conversations/{c['id']}/messages", json={"content": ""}, headers=u)
    assert r.status_code == 422


def test_chat_stream_history_and_rate_limit():
    u = make_user("chat@example.com")
    conv = client.post("/api/chat/conversations", json={}, headers=u).json()
    with client.stream("POST", f"/api/chat/conversations/{conv['id']}/messages", json={"content": "Hi"}, headers=u) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        events = [json.loads(l[5:]) for l in r.iter_lines() if l.startswith("data:")]
    assert "".join(e.get("delta", "") for e in events) == "Hello there!"
    assert events[-1]["done"] is True
    msgs = client.get(f"/api/chat/conversations/{conv['id']}/messages", headers=u).json()
    assert [m["role"] for m in msgs] == ["user", "assistant"] and msgs[1]["content"] == "Hello there!"
    assert client.get("/api/chat/conversations", headers=u).json()[0]["title"] == "Hi"
    # limit is 3 per minute: 2 more allowed, the 4th is refused
    for _ in range(2):
        assert client.post(f"/api/chat/conversations/{conv['id']}/messages", json={"content": "x"}, headers=u).status_code == 200
    r = client.post(f"/api/chat/conversations/{conv['id']}/messages", json={"content": "x"}, headers=u)
    assert r.status_code == 429 and r.headers["retry-after"] == "60"
    # other users can't read this conversation
    other = make_user("other@example.com")
    assert client.get(f"/api/chat/conversations/{conv['id']}/messages", headers=other).status_code == 404


def test_shopify_webhook_signature_dedupe_and_order():
    order = {"id": 555, "name": "#1001", "email": "a@b.com", "currency": "USD", "total_price": "120.50",
             "financial_status": "paid", "created_at": "2026-12-05T10:00:00-05:00"}
    assert shopify_post(order, secret="wrong").status_code == 401
    r = shopify_post(order, event_id="evt-1")
    assert r.status_code == 200 and r.json()["status"] == "processed"
    assert shopify_post(order, event_id="evt-1").json()["duplicate"] is True
    orders = client.get("/api/admin/orders", headers=ADMIN).json()
    assert orders["total"] == 1 and orders["items"][0]["total_price"] == "120.50"
    assert orders["items"][0]["ordered_at"].startswith("2026-12-05T15:00")  # stored in UTC
    order["total_price"] = "99.00"
    shopify_post(order, topic="orders/updated", event_id="evt-2")
    assert client.get("/api/admin/orders", headers=ADMIN).json()["items"][0]["total_price"] == "99.00"


def test_retry_dead_letter_and_replay():
    r = shopify_post({"no_id": True}, event_id="evt-bad")  # handler raises → failed
    ev_id = r.json()["id"]
    assert r.json()["status"] == "failed"
    retry_due_events(); retry_due_events()  # attempts 2 and 3 → dead (max 3)
    dead = client.get("/api/admin/webhooks?status=dead", headers=ADMIN).json()
    assert [e["id"] for e in dead["items"]] == [ev_id] and dead["items"][0]["attempts"] == 3
    # viewers can read but not replay
    v = make_user("viewer@example.com")
    uid = next(u["id"] for u in client.get("/api/admin/users", headers=ADMIN).json()["items"] if u["email"] == "viewer@example.com")
    assert client.patch(f"/api/admin/users/{uid}", json={"role": "viewer"}, headers=ADMIN).status_code == 200
    assert client.get("/api/admin/webhooks", headers=v).status_code == 200
    assert client.post(f"/api/admin/webhooks/{ev_id}/replay", headers=v).status_code == 403
    res = client.post("/api/admin/webhooks/replay-dead", headers=ADMIN).json()
    assert res == {"replayed": 1, "processed": 0, "still_failing": 1}


def test_generic_webhook_signature_and_replay_window():
    body = json.dumps({"event": "stock.updated", "sku": "SJ-001"}).encode()
    def post(ts, secret="erp-secret", source="erp"):
        sig = "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        return client.post(f"/webhooks/{source}", content=body, headers={
            "X-Webhook-Timestamp": str(ts), "X-Webhook-Signature": sig, "X-Webhook-Id": f"g-{ts}"})
    now = int(time.time())
    assert post(now).json()["status"] == "processed"
    assert post(now, secret="nope").status_code == 401
    assert post(now - 3600).status_code == 401  # too old
    assert post(now, source="unknown").status_code == 404


def test_roles_dashboard_and_existing_tables():
    u = make_user("plain@example.com")
    assert client.get("/api/admin/stats/overview", headers=u).status_code == 403
    assert client.get("/api/admin/stats/overview").status_code == 401
    o = client.get("/api/admin/stats/overview", headers=ADMIN).json()
    assert o["users"] >= 1 and o["revenue_30d_by_currency"]["USD"] == "99.00"
    days = client.get("/api/admin/stats/orders-daily?days=30&currency=USD", headers=ADMIN).json()
    assert len(days) == 30 and sum(d["count"] for d in days) == 1
    assert len(client.get("/api/admin/stats/messages-daily", headers=ADMIN).json()) == 14
    assert client.get("/api/admin/conversations", headers=ADMIN).json()["total"] >= 1
    t = client.get("/api/admin/tables/legacy_products", headers=ADMIN).json()
    assert t["columns"] == ["id", "sku", "price"] and t["total"] == 2
    assert client.get("/api/admin/tables/users", headers=ADMIN).status_code == 404  # not whitelisted
    me = client.get("/api/auth/me", headers=ADMIN).json()
    assert client.patch(f"/api/admin/users/{me['id']}", json={"role": "user"}, headers=ADMIN).status_code == 400


def test_openapi_and_pages():
    spec = client.get("/openapi.json").json()
    assert "/api/chat/conversations/{conv_id}/messages" in spec["paths"] and "/webhooks/shopify" in spec["paths"]
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/admin").status_code == 200 and client.get("/chat").status_code == 200
