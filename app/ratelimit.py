"""Per-user chat rate limits, counted from the saved message history (works
across restarts and multiple app instances, no Redis needed)."""
from datetime import timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import get_settings
from .db import utcnow
from .models import Message, User
from .schemas import RateLimitOut

settings = get_settings()


def usage(db: Session, user: User) -> RateLimitOut:
    now = utcnow()

    def count(since):
        return db.scalar(select(func.count(Message.id)).where(
            Message.user_id == user.id, Message.role == "user", Message.created_at >= since)) or 0

    if user.role == "admin":  # admins are never limited
        return RateLimitOut(per_minute_limit=0, per_minute_used=count(now - timedelta(minutes=1)),
                            per_day_limit=0, per_day_used=count(now - timedelta(days=1)))
    return RateLimitOut(per_minute_limit=settings.rate_limit_per_minute, per_minute_used=count(now - timedelta(minutes=1)),
                        per_day_limit=settings.rate_limit_per_day, per_day_used=count(now - timedelta(days=1)))


def enforce(db: Session, user: User) -> None:
    if user.role == "admin":
        return
    u = usage(db, user)
    if u.per_minute_limit and u.per_minute_used >= u.per_minute_limit:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            f"Rate limit: {u.per_minute_limit} messages per minute. Please wait a moment.",
                            headers={"Retry-After": "60"})
    if u.per_day_limit and u.per_day_used >= u.per_day_limit:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            f"Daily limit reached: {u.per_day_limit} messages per 24 hours.",
                            headers={"Retry-After": "3600"})
