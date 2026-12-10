"""Dashboard API. Viewers can read; only admins can change users or replay webhooks."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import MetaData, Table, func, select
from sqlalchemy.exc import NoSuchTableError
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import engine, get_db, utcnow
from ..models import Conversation, Message, Order, User, WebhookEvent
from ..schemas import (AdminConversationOut, DailyPoint, OrderOut, Overview, Page, ReplayResult, TableData,
                       UserOut, UserUpdateIn, WebhookEventOut)
from ..security import require_admin, require_staff
from ..webhook_processing import replay

router = APIRouter(prefix="/api/admin", tags=["admin"])
settings = get_settings()


def _page(db: Session, stmt, page: int, size: int):
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    items = db.execute(stmt.offset((page - 1) * size).limit(size)).all()
    return items, total


# ---------------- overview & charts ----------------
@router.get("/stats/overview", response_model=Overview, dependencies=[Depends(require_staff)])
def overview(db: Session = Depends(get_db)):
    now = utcnow()
    rev = db.execute(select(Order.currency, func.sum(Order.total_price))
                     .where(Order.ordered_at >= now - timedelta(days=30), Order.cancelled.is_(False))
                     .group_by(Order.currency)).all()
    wh = db.execute(select(WebhookEvent.status, func.count()).group_by(WebhookEvent.status)).all()
    return Overview(
        users=db.scalar(select(func.count(User.id))) or 0,
        conversations=db.scalar(select(func.count(Conversation.id))) or 0,
        messages_24h=db.scalar(select(func.count(Message.id)).where(Message.created_at >= now - timedelta(days=1))) or 0,
        orders_30d=db.scalar(select(func.count(Order.id)).where(Order.ordered_at >= now - timedelta(days=30))) or 0,
        revenue_30d_by_currency={c or "?": Decimal(v or 0) for c, v in rev},
        webhooks_by_status={s: n for s, n in wh},
    )


def _daily(rows, days: int, with_value: bool) -> list[DailyPoint]:
    by_day = {}
    for d, n, *v in rows:
        key = d if isinstance(d, str) else d.isoformat()
        by_day[key[:10]] = (n, Decimal(v[0] or 0) if with_value else Decimal(0))
    start = utcnow().date() - timedelta(days=days - 1)
    out = []
    for i in range(days):
        k = (start + timedelta(days=i)).isoformat()
        n, v = by_day.get(k, (0, Decimal(0)))
        out.append(DailyPoint(date=k, count=n, value=v))
    return out


@router.get("/stats/messages-daily", response_model=list[DailyPoint], dependencies=[Depends(require_staff)])
def messages_daily(days: int = Query(14, ge=1, le=90), db: Session = Depends(get_db)):
    since = datetime.combine(utcnow().date() - timedelta(days=days - 1), time.min)
    day = func.date(Message.created_at)
    rows = db.execute(select(day, func.count(Message.id)).where(Message.created_at >= since, Message.role == "user")
                      .group_by(day)).all()
    return _daily(rows, days, False)


@router.get("/stats/orders-daily", response_model=list[DailyPoint], dependencies=[Depends(require_staff)])
def orders_daily(days: int = Query(30, ge=1, le=365), currency: str | None = Query(None, max_length=10),
                 db: Session = Depends(get_db)):
    since = datetime.combine(utcnow().date() - timedelta(days=days - 1), time.min)
    day = func.date(Order.ordered_at)
    stmt = select(day, func.count(Order.id), func.sum(Order.total_price)).where(
        Order.ordered_at >= since, Order.cancelled.is_(False))
    if currency:
        stmt = stmt.where(Order.currency == currency)
    return _daily(db.execute(stmt.group_by(day)).all(), days, True)


# ---------------- tables ----------------
@router.get("/orders", response_model=Page[OrderOut], dependencies=[Depends(require_staff)])
def orders(page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=200),
           shop: str | None = None, db: Session = Depends(get_db)):
    stmt = select(Order).order_by(Order.ordered_at.desc())
    if shop:
        stmt = stmt.where(Order.shop_domain == shop)
    rows, total = _page(db, stmt, page, page_size)
    return Page(items=[r[0] for r in rows], total=total, page=page, page_size=page_size)


@router.get("/conversations", response_model=Page[AdminConversationOut], dependencies=[Depends(require_staff)])
def conversations(page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=200), db: Session = Depends(get_db)):
    count_sq = select(Message.conversation_id, func.count(Message.id).label("n")).group_by(Message.conversation_id).subquery()
    stmt = (select(Conversation.id, Conversation.title, User.email, func.coalesce(count_sq.c.n, 0), Conversation.updated_at)
            .join(User, User.id == Conversation.user_id)
            .outerjoin(count_sq, count_sq.c.conversation_id == Conversation.id)
            .order_by(Conversation.updated_at.desc()))
    rows, total = _page(db, stmt, page, page_size)
    items = [AdminConversationOut(id=i, title=t, user_email=e, message_count=n, updated_at=u) for i, t, e, n, u in rows]
    return Page(items=items, total=total, page=page, page_size=page_size)


@router.get("/webhooks", response_model=Page[WebhookEventOut], dependencies=[Depends(require_staff)])
def webhook_events(status_: Literal["received", "processed", "failed", "dead"] | None = Query(None, alias="status"),
                   page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=200), db: Session = Depends(get_db)):
    stmt = select(WebhookEvent).order_by(WebhookEvent.received_at.desc())
    if status_:
        stmt = stmt.where(WebhookEvent.status == status_)
    rows, total = _page(db, stmt, page, page_size)
    return Page(items=[r[0] for r in rows], total=total, page=page, page_size=page_size)


@router.post("/webhooks/{event_id}/replay", response_model=ReplayResult, dependencies=[Depends(require_admin)])
def replay_one(event_id: int, db: Session = Depends(get_db)):
    ev = db.get(WebhookEvent, event_id)
    if not ev:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
    n, ok = replay(db, [ev])
    return ReplayResult(replayed=n, processed=ok, still_failing=n - ok)


@router.post("/webhooks/replay-dead", response_model=ReplayResult, dependencies=[Depends(require_admin)])
def replay_dead(limit: int = Query(100, ge=1, le=1000), db: Session = Depends(get_db)):
    """Replay everything in the dead-letter queue."""
    events = db.scalars(select(WebhookEvent).where(WebhookEvent.status == "dead")
                        .order_by(WebhookEvent.id).limit(limit)).all()
    n, ok = replay(db, list(events))
    return ReplayResult(replayed=n, processed=ok, still_failing=n - ok)


@router.get("/users", response_model=Page[UserOut], dependencies=[Depends(require_admin)])
def users(page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)):
    rows, total = _page(db, select(User).order_by(User.id), page, page_size)
    return Page(items=[r[0] for r in rows], total=total, page=page, page_size=page_size)


@router.patch("/users/{user_id}", response_model=UserOut)
def update_user(user_id: int, body: UserUpdateIn, me: User = Depends(require_admin), db: Session = Depends(get_db)):
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    if user.id == me.id and (body.role not in (None, "admin") or body.is_active is False):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You can't remove your own admin access")
    if body.role is not None:
        user.role = body.role
    if body.is_active is not None:
        user.is_active = body.is_active
    db.commit()
    return user


# ---------------- existing MySQL tables (read-only) ----------------
@router.get("/tables", response_model=list[str], dependencies=[Depends(require_staff)])
def list_tables():
    return settings.existing_table_list


def _cell(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return f"<{len(v)} bytes>"
    return str(v)


@router.get("/tables/{name}", response_model=TableData, dependencies=[Depends(require_staff)])
def table_rows(name: str, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=500)):
    if name not in settings.existing_table_list:  # whitelist only: never query arbitrary tables
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Table not available")
    try:
        table = Table(name, MetaData(), autoload_with=engine)
    except NoSuchTableError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Table does not exist in the database")
    pk = list(table.primary_key.columns) or [list(table.columns)[0]]
    with engine.connect() as conn:
        total = conn.scalar(select(func.count()).select_from(table)) or 0
        result = conn.execute(select(table).order_by(*[c.desc() for c in pk])
                              .offset((page - 1) * page_size).limit(page_size))
        cols = list(result.keys())
        rows = [[_cell(v) for v in r] for r in result]
    return TableData(table=name, columns=cols, rows=rows, total=total, page=page, page_size=page_size)
