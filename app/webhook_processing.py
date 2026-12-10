"""Turns stored webhook events into data, and retries the ones that fail.

Flow: receive → verify signature → store (status=received) → process.
  success → processed
  failure → failed, retried with exponential backoff by the background worker
  after WEBHOOK_MAX_ATTEMPTS failures → dead (the dead-letter queue); an admin can replay it.
"""
import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .db import SessionLocal, utcnow
from .models import Order, WebhookEvent

log = logging.getLogger("webhooks")
settings = get_settings()

Handler = Callable[[Session, WebhookEvent, dict], None]
HANDLERS: dict[tuple[str, str], Handler] = {}


def handler(source: str, *topics: str):
    def deco(fn: Handler) -> Handler:
        for t in topics:
            HANDLERS[(source, t)] = fn
        return fn
    return deco


def _parse_dt(value: str | None) -> datetime:
    if not value:
        return utcnow()
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


@handler("shopify", "orders/create", "orders/updated", "orders/paid", "orders/cancelled", "orders/fulfilled")
def upsert_order(db: Session, event: WebhookEvent, data: dict) -> None:
    if "id" not in data:
        raise ValueError("Order payload has no 'id'")
    shop = event.shop_domain or "unknown"
    order = db.scalar(select(Order).where(Order.shop_domain == shop, Order.shopify_order_id == int(data["id"])))
    if order is None:
        order = Order(shop_domain=shop, shopify_order_id=int(data["id"]))
        db.add(order)
    order.order_name = str(data.get("name") or data.get("order_number") or "")
    order.email = data.get("email") or None
    order.currency = data.get("currency") or ""
    order.total_price = Decimal(str(data.get("total_price") or "0"))
    order.financial_status = data.get("financial_status")
    order.fulfillment_status = data.get("fulfillment_status")
    order.cancelled = bool(data.get("cancelled_at")) or event.topic == "orders/cancelled"
    order.ordered_at = _parse_dt(data.get("created_at"))


def process_event(db: Session, event: WebhookEvent) -> bool:
    """Run the handler for one event. Returns True on success. Commits the outcome."""
    event_id, attempts = event.id, (event.attempts or 0) + 1
    try:
        data = json.loads(event.payload)
        fn = HANDLERS.get((event.source, event.topic))
        if fn:  # events with no handler are kept and simply marked processed
            fn(db, event, data)
        event.attempts = attempts
        event.status, event.last_error, event.next_retry_at = "processed", None, None
        event.processed_at = utcnow()
        db.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        db.rollback()  # undo anything the handler half-wrote
        event = db.get(WebhookEvent, event_id)
        event.attempts = attempts
        event.last_error = f"{type(exc).__name__}: {exc}"[:2000]
        if attempts >= settings.webhook_max_attempts:
            event.status, event.next_retry_at = "dead", None
            log.warning("Webhook %s moved to dead-letter queue: %s", event_id, event.last_error)
        else:
            event.status = "failed"
            delay = settings.webhook_retry_base_seconds * (2 ** (attempts - 1))
            event.next_retry_at = utcnow() + timedelta(seconds=delay)
        db.commit()
        return False


def retry_due_events(limit: int = 50) -> int:
    """Retry failed events whose next_retry_at has passed. Returns how many were tried."""
    with SessionLocal() as db:
        due = db.scalars(select(WebhookEvent).where(
            WebhookEvent.status == "failed", WebhookEvent.next_retry_at <= utcnow())
            .order_by(WebhookEvent.next_retry_at).limit(limit)).all()
        for ev in due:
            process_event(db, ev)
        return len(due)


def replay(db: Session, events: list[WebhookEvent]) -> tuple[int, int]:
    """Manual replay (from the dashboard). Gives the event a fresh set of attempts."""
    ok = 0
    for ev in events:
        ev.attempts = 0
        if process_event(db, ev):
            ok += 1
    return len(events), ok


async def retry_worker(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            n = await asyncio.to_thread(retry_due_events)
            if n:
                log.info("Retried %s webhook events", n)
        except Exception:  # noqa: BLE001
            log.exception("Webhook retry worker error")
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.retry_worker_interval_seconds)
        except asyncio.TimeoutError:
            pass
