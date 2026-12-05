import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI

from demo import Demo, router
from dialog import Dialog, chat_router
from model import Model
from order_dialog import OrderDialog
from sales import Sales
from service import HERE, Service, Store


def app_factory() -> FastAPI:
    load_dotenv(HERE / ".env")
    password = os.getenv("SELLER_PASSWORD", "").strip()
    try:
        limit = int(os.getenv("CHAT_MAX_MESSAGES") or "30")
    except ValueError:
        limit = 0
    if not password or limit <= 0:
        raise ValueError("Укажите пароль кабинета и положительный лимит реплик")
    path = Path(os.getenv("DATABASE_PATH") or "data/first-step.sqlite3")
    store = Store(HERE / path)
    service = Service(store, os.getenv("YOOKASSA_DEMO") == "1", os.getenv("DEMO_START_DATE", ""))

    @asynccontextmanager
    async def lifespan(app):
        with store.ownership():
            service.initialize()
            yield

    app = FastAPI(title="Первый шаг", lifespan=lifespan)
    app.state.service = service
    app.state.model = service.model = Model(store)
    app.state.dialog = Dialog(service, limit)
    app.state.sales = Sales(service)
    app.state.dialog.orders = OrderDialog(app.state.sales)
    app.include_router(chat_router(app.state.dialog))
    if service.demo:
        app.state.demo = Demo(service)
        app.include_router(router(app.state.demo))
    app.state.chat_max_messages = limit
    app.state.seller_password = password

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    return app
