import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from .config import get_settings
from .db import SessionLocal
from .models import User
from .routers import admin, auth, chat, webhooks
from .security import hash_password, verify_password
from .webhook_processing import retry_worker

logging.basicConfig(level=logging.INFO)
settings = get_settings()
STATIC = Path(__file__).parent / "static"


def bootstrap_admin() -> None:
    """Create the admin from ADMIN_EMAIL / ADMIN_PASSWORD, or bring an existing one in line with them.
    Changing ADMIN_PASSWORD on Railway and redeploying resets the admin's password."""
    if not (settings.admin_email and settings.admin_password):
        return
    with SessionLocal() as db:
        email = settings.admin_email.strip().lower()
        password = settings.admin_password.strip()
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            db.add(User(email=email, password_hash=hash_password(password), role="admin"))
        else:
            user.role, user.is_active = "admin", True
            if not verify_password(password, user.password_hash):
                user.password_hash = hash_password(password)
        db.commit()


def check_secrets() -> None:
    if not settings.database_url.startswith("sqlite") and (settings.jwt_secret == "change-me" or len(settings.jwt_secret) < 32):
        raise RuntimeError("Set JWT_SECRET to a random string of at least 32 characters before running in production.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    check_secrets()
    bootstrap_admin()
    stop = asyncio.Event()
    task = asyncio.create_task(retry_worker(stop)) if settings.retry_worker_enabled else None
    yield
    stop.set()
    if task:
        await task


app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    description="AI chat (streaming, saved history, per-user rate limits), admin dashboard API "
                "and a signed webhook receiver with retries and a dead-letter queue.",
    lifespan=lifespan,
)
if settings.cors_origin_list:
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origin_list,
                       allow_methods=["*"], allow_headers=["*"])

app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.include_router(auth.router)
app.include_router(chat.router)
app.include_router(admin.router)
app.include_router(webhooks.router)


@app.get("/healthz", tags=["system"])
def healthz():
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/chat")


@app.get("/chat", include_in_schema=False)
def chat_page():
    return FileResponse(STATIC / "chat.html")


@app.get("/admin", include_in_schema=False)
def admin_page():
    return FileResponse(STATIC / "admin.html")
