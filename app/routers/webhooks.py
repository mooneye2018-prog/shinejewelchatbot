import base64
import hashlib
import hmac
import json
import time

from fastapi import APIRouter, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from ..config import get_settings
from ..db import SessionLocal
from ..models import WebhookEvent
from ..schemas import WebhookAck
from ..webhook_processing import process_event

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
settings = get_settings()


def verify_shopify(body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    for secret in settings.shopify_secret_list:
        digest = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
        if hmac.compare_digest(digest, signature):
            return True
    return False


def verify_generic(source: str, body: bytes, timestamp: str | None, signature: str | None) -> None:
    secret = settings.generic_secret_map.get(source)
    if not secret:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown webhook source")
    if not timestamp or not signature:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing signature headers")
    try:
        ts = int(timestamp)
    except ValueError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Bad timestamp")
    if abs(time.time() - ts) > settings.webhook_tolerance_seconds:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Timestamp outside allowed window (possible replay)")
    expected = "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid signature")


def _store_and_process(source: str, external_id: str | None, topic: str, shop: str | None, body: bytes) -> WebhookAck:
    with SessionLocal() as db:
        if external_id:
            existing = db.scalar(select(WebhookEvent).where(
                WebhookEvent.source == source, WebhookEvent.external_id == external_id))
            if existing:
                return WebhookAck(id=existing.id, status=existing.status, duplicate=True)
        event = WebhookEvent(source=source, external_id=external_id, topic=topic, shop_domain=shop,
                             payload=body.decode("utf-8", errors="replace"))
        db.add(event)
        try:
            db.commit()
        except IntegrityError:  # same delivery arrived twice at the same moment
            db.rollback()
            existing = db.scalar(select(WebhookEvent).where(
                WebhookEvent.source == source, WebhookEvent.external_id == external_id))
            return WebhookAck(id=existing.id if existing else None, status="received", duplicate=True)
        process_event(db, event)
        return WebhookAck(id=event.id, status=event.status)


def _check_json(body: bytes) -> None:
    try:
        json.loads(body)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Body must be JSON")


@router.post("/shopify", response_model=WebhookAck,
             responses={401: {"description": "Bad HMAC signature"}})
async def shopify_webhook(
    request: Request,
    x_shopify_hmac_sha256: str | None = Header(default=None),
    x_shopify_topic: str = Header(default=""),
    x_shopify_shop_domain: str | None = Header(default=None),
    x_shopify_event_id: str | None = Header(default=None),
    x_shopify_webhook_id: str | None = Header(default=None),
):
    """Shopify webhooks (orders/create, orders/updated, ...). Verified with the app's client secret."""
    body = await request.body()
    if not verify_shopify(body, x_shopify_hmac_sha256):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid Shopify HMAC")
    _check_json(body)
    # Event-Id stays the same across Shopify's own retries, so it de-duplicates them.
    ext = x_shopify_event_id or x_shopify_webhook_id
    # Even if processing fails we answer 200: the event is stored and our worker retries it.
    return await run_in_threadpool(_store_and_process, "shopify", ext, x_shopify_topic, x_shopify_shop_domain, body)


@router.post("/{source}", response_model=WebhookAck,
             responses={401: {"description": "Bad or expired signature"}, 404: {"description": "Unknown source"}})
async def generic_webhook(
    source: str,
    request: Request,
    x_webhook_timestamp: str | None = Header(default=None),
    x_webhook_signature: str | None = Header(default=None),
    x_webhook_id: str | None = Header(default=None),
    x_webhook_topic: str = Header(default=""),
):
    """Any sender. Sign with HMAC-SHA256 over `"{timestamp}." + raw_body` using the source's secret and send
    `X-Webhook-Timestamp` (unix seconds) and `X-Webhook-Signature: sha256=<hex>`."""
    body = await request.body()
    verify_generic(source, body, x_webhook_timestamp, x_webhook_signature)
    _check_json(body)
    return await run_in_threadpool(_store_and_process, source, x_webhook_id, x_webhook_topic, None, body)
