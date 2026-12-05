import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from connect import connect_router
from demo import Demo, router
from demo_admin import demo_admin_router
from dialog import Dialog, chat_router
from model import Model
from http_policy import public_origin, validate_origin
from order_dialog import OrderDialog
from recovery import RecoveryWorker
from refunds import Refunds
from seller import seller_router
from service import HERE, Service, Store


async def run_worker(worker, stop, interval):
    while not stop.is_set():
        try:
            await asyncio.to_thread(worker.tick)
        except Exception:
            logging.getLogger(__name__).warning("Фоновый цикл остановлен до следующей попытки")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


def app_factory(*, interval: float = 5) -> FastAPI:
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
    origin = validate_origin(os.getenv('PUBLIC_BASE_URL', ''))
    service = Service(store, os.getenv("YOOKASSA_DEMO") == "1", os.getenv("DEMO_START_DATE", ""))

    worker = RecoveryWorker(service)
    service.refunds = Refunds(service, worker)

    @asynccontextmanager
    async def lifespan(app):
        with store.ownership():
            service.initialize()
            worker.restore_declines()
            stop = asyncio.Event()
            task = asyncio.create_task(run_worker(worker, stop, interval)) if interval > 0 else None
            try:
                yield
            finally:
                stop.set()
                if task:
                    await task

    app = FastAPI(title="Первый шаг", lifespan=lifespan)
    app.state.service = service
    app.state.model = service.model = Model(store)
    app.state.dialog = Dialog(service, limit)
    app.state.sales = worker
    app.state.dialog.orders = OrderDialog(app.state.sales)
    app.include_router(chat_router(app.state.dialog))
    if service.demo:
        app.state.demo = Demo(service)
        app.include_router(router(app.state.demo))
        app.include_router(demo_admin_router(service, worker, app.state.demo, password))
    app.state.chat_max_messages = limit
    app.state.seller_password = password

    app.state.public_base_url = origin
    app.include_router(seller_router(service, worker, worker, app.state.model, password))
    app.include_router(connect_router(service, app.state.model, password, public_origin))
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def restrict_origin(request: Request, call_next):
        origin_header = request.headers.get("origin")
        if request.method == "POST" and request.url.path.startswith("/api/") and origin_header is not None:
            try:
                allowed = public_origin(request)
            except ValueError:
                allowed = ""
            if origin_header != allowed or not allowed:
                return JSONResponse({"detail": "Запрос получен с другого сайта"}, status_code=403)
        response = await call_next(request)
        path = request.url.path
        frame = "https: http:" if path == "/embed" else (
            "'self'" if path.startswith("/demo/checkout/") else "'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            f"default-src 'self'; base-uri 'none'; frame-ancestors {frame}; form-action 'self'; object-src 'none'"
        )
        if path.startswith(("/api/", "/seller", "/connect", "/demo/checkout", "/show")):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    def invalid_fields(request: Request, exc: RequestValidationError):
        fields = {}
        if request.url.path.endswith("/messages"):
            for error in exc.errors():
                if error["loc"][-1:] == ("email",):
                    fields["email"] = "Укажите адрес почты для чека, например name@example.ru."
                if error["loc"][-1:] == ("text",) and error["type"] == "string_too_long":
                    fields["message"] = "Сообщение длиннее 1200 знаков. Сократите его."
        return JSONResponse({"detail": "Проверьте заполненные поля", "fields": fields}, status_code=422)

    @app.get("/", include_in_schema=False)
    @app.get("/embed", include_in_schema=False)
    def buyer_page():
        return FileResponse(HERE / "static" / "index.html", media_type="text/html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return Response(status_code=204)

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    return app
