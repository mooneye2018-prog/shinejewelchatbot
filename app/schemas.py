"""Request/response models. FastAPI validates every request against these and
publishes them in the generated OpenAPI spec."""
from datetime import datetime
from decimal import Decimal
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, EmailStr, Field

T = TypeVar("T")
Role = Literal["admin", "viewer", "user"]


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int


# ---------- auth ----------
class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    role: Role


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    email: EmailStr
    role: Role
    is_active: bool
    created_at: datetime


class UserUpdateIn(BaseModel):
    role: Role | None = None
    is_active: bool | None = None


# ---------- chat ----------
class ConversationCreateIn(BaseModel):
    title: str = Field(default="New chat", min_length=1, max_length=200)


class ConversationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    title: str
    created_at: datetime
    updated_at: datetime


class MessageIn(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    role: Literal["user", "assistant"]
    content: str
    created_at: datetime


class RateLimitOut(BaseModel):
    per_minute_limit: int
    per_minute_used: int
    per_day_limit: int
    per_day_used: int


# ---------- webhooks ----------
class WebhookAck(BaseModel):
    id: int | None = None
    status: str
    duplicate: bool = False


class WebhookEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    source: str
    external_id: str | None
    topic: str
    shop_domain: str | None
    status: Literal["received", "processed", "failed", "dead"]
    attempts: int
    last_error: str | None
    next_retry_at: datetime | None
    received_at: datetime
    processed_at: datetime | None


class ReplayResult(BaseModel):
    replayed: int
    processed: int
    still_failing: int


# ---------- dashboard ----------
class OrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    shop_domain: str
    shopify_order_id: int
    order_name: str
    email: str | None
    currency: str
    total_price: Decimal
    financial_status: str | None
    fulfillment_status: str | None
    cancelled: bool
    ordered_at: datetime


class AdminConversationOut(BaseModel):
    id: int
    title: str
    user_email: str
    message_count: int
    updated_at: datetime


class Overview(BaseModel):
    users: int
    conversations: int
    messages_24h: int
    orders_30d: int
    revenue_30d_by_currency: dict[str, Decimal]
    webhooks_by_status: dict[str, int]


class DailyPoint(BaseModel):
    date: str
    count: int
    value: Decimal = Decimal("0")


class TableData(BaseModel):
    table: str
    columns: list[str]
    rows: list[list[str | int | float | bool | None]]
    total: int
    page: int
    page_size: int
