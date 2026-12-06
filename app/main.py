import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager, suppress
from html import escape
from pathlib import Path
from string import Template

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from bot_api import bot_router
from config import env_dict
from connect import connect_router
from demo import Demo, router
from demo_admin import demo_admin_router
from dialog import Dialog, chat_router, date_label
from http_policy import DEMO_READ_ONLY, demo_view, public_origin, validate_origin
from model import Model
from order_dialog import OrderDialog
from patient_copy import stage_words
from receipt_documents import receipt_router
from recovery import RecoveryWorker
from refunds import Refunds
from seller import Scope, seller_router, seller_view
from seller_assistant import SellerAssistant
from service import HERE, Service, Store, moscow_day, quote, rub, schedule
from showroom import Showroom, show_router
from telegram_buyer import TelegramBuyer
from telegram_seller import TelegramError, TelegramSeller, TelegramTransport, seller_destinations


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


async def run_buyer_notifications(dialog, bots, wake, stop):
    while not stop.is_set():
        try:
            await asyncio.to_thread(dialog.followup)
        except Exception:
            logging.getLogger(__name__).warning("Проверка уведомлений покупателей отложена")
        results = await asyncio.gather(*(asyncio.to_thread(bot.notify) for bot in tuple(bots.values())),
                                       return_exceptions=True)
        if any(isinstance(result, Exception) for result in results):
            logging.getLogger(__name__).warning("Уведомления Telegram отложены до следующей попытки")
        if not stop.is_set():
            try:
                await asyncio.wait_for(wake.wait(), timeout=4)
            except TimeoutError:
                pass
        wake.clear()


def app_factory(*, interval: float = 4) -> FastAPI:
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
    origin = validate_origin(os.getenv("PUBLIC_BASE_URL", ""))
    service = Service(store, os.getenv("YOOKASSA_DEMO") == "1", os.getenv("DEMO_START_DATE", ""))

    tg_token = os.getenv("SELLER_TG_BOT_TOKEN", "").strip()
    tg_ids = env_dict("SELLER_TG_CHAT_IDS", value_type=int)
    buyer_tg_token = os.getenv("BUYER_TG_BOT_TOKEN", "").strip()
    managed_quiet = os.getenv("BUYER_TG_BOT_MODE") != "outbound"
    if buyer_tg_token and managed_quiet and not origin.startswith("https://"):
        raise ValueError("Для бота покупателя нужен PUBLIC_BASE_URL с HTTPS")
    if buyer_tg_token and buyer_tg_token == tg_token:
        raise ValueError("Для покупателя и продавца нужны разные боты Telegram")
    service.buyer_reserved_tokens = tuple(token for token in (buyer_tg_token, tg_token) if token)
    bot_names = {}

    def buyer_username(shop):
        if shop in bot_names:
            return bot_names[shop]
        with store.db() as db:
            row = db.execute("SELECT username FROM buyer_tg_bots WHERE shop=?", (shop,)).fetchone()
        if row and re.fullmatch(r"[A-Za-z0-9_]{5,32}", row["username"]):
            return row["username"]
        return None

    service.buyer_username = buyer_username

    worker = RecoveryWorker(service)
    service.worker = worker
    service.refunds = Refunds(service, worker)

    def scene_worker(scene_service):
        scene = type(worker)(scene_service)
        scene_service.refunds = Refunds(scene_service, scene)
        return scene

    def scene_dialog(scene_service):
        dialog = Dialog(scene_service, 35)
        dialog.orders = OrderDialog(showroom.worker)
        return dialog

    demo = Demo(service) if service.demo else None
    showroom = Showroom(service, demo, service.mcp_url, scene_worker, scene_dialog)
    service.showroom = showroom
    if demo is not None:
        demo.showroom = showroom

    @asynccontextmanager
    async def lifespan(app):
        with store.ownership():
            service.initialize()
            showroom.initialize()
            worker.restore_declines()
            buyer_bots = {}
            buyer_tasks = {}
            closing = False
            loop = asyncio.get_running_loop()
            wake_buyer = asyncio.Event()

            def run_buyer_bot(shop, token, base, managed=True):
                if closing or shop in buyer_bots:
                    return
                bot = TelegramBuyer(app.state.dialog, shop, base, TelegramTransport(token, timeout=30), managed=managed)
                bot.initialize()
                buyer_bots[shop] = bot
                if managed:
                    buyer_tasks[shop] = asyncio.create_task(bot.run())

            def start_buyer_bot(shop, token, base, *, managed=True):
                loop.call_soon_threadsafe(run_buyer_bot, shop, token, base, managed)

            def notify_buyers():
                loop.call_soon_threadsafe(wake_buyer.set)

            def send_issued_plan(shop, telegram_chat, text, url, *, code=None):
                bot = buyer_bots.get(shop)
                if not bot:
                    raise ValueError("Сначала подключите Telegram-бот магазина")
                bot.send_issued_plan(telegram_chat, text, url, code=code)
                notify_buyers()

            with store.db() as db:
                configured_bots = db.execute(
                    "SELECT b.shop,b.token,b.origin FROM buyer_tg_bots b JOIN merchants m ON m.id=b.shop "
                    "WHERE m.enabled=1"
                ).fetchall()
            configured_tokens = [bot["token"] for bot in configured_bots] + list(service.buyer_reserved_tokens)
            if len(set(configured_tokens)) != len(configured_tokens):
                raise ValueError("У каждого магазина и назначения должен быть свой бот Telegram")
            if buyer_tg_token and "quiet" not in service.shops:
                raise ValueError("Подключите «Клинику доктора Смирнова» для бота из окружения")
            service.start_buyer_bot = start_buyer_bot
            service.notify_buyers = notify_buyers
            service.send_issued_plan = send_issued_plan

            telegram_task = None
            if tg_token:
                telegram = TelegramSeller(
                    store, lambda: seller_destinations(service.shops, tg_ids),
                    lambda shop: seller_view(service, worker, service.model, Scope(shop=shop))["notifications"],
                    lambda shop, id_, cents: service.refunds.approve(id_, cents, shop=shop),
                    TelegramTransport(tg_token), service.now,
                    plan_service=service, plan_origin=origin, assistant=service.seller_assistant,
                )
                telegram.initialize()
                telegram_task = asyncio.create_task(telegram.run())
            stop = asyncio.Event()
            task = asyncio.create_task(run_worker(worker, stop, interval)) if interval > 0 else None
            scene_task = (asyncio.create_task(run_worker(showroom.worker, stop, interval))
                          if interval > 0 and showroom.enabled else None)
            buyer_task = (asyncio.create_task(run_buyer_notifications(app.state.dialog, buyer_bots, wake_buyer, stop))
                          if interval > 0 else None)
            try:
                if buyer_tg_token:
                    run_buyer_bot("quiet", buyer_tg_token, origin, managed_quiet)
                    try:
                        profile = await asyncio.to_thread(buyer_bots["quiet"].transport, "getMe", {})
                        username = profile.get("username") if isinstance(profile, dict) else None
                        if isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
                            bot_names["quiet"] = username
                    except TelegramError:
                        logging.getLogger(__name__).warning("Не удалось получить имя бота Telegram")
                    if managed_quiet and service.public_demo_for("quiet"):
                        try:
                            await asyncio.to_thread(buyer_bots["quiet"].configure_demo_profile)
                        except TelegramError:
                            logging.getLogger(__name__).warning("Не удалось настроить профиль учебного бота Telegram")
                for bot in configured_bots:
                    run_buyer_bot(bot["shop"], bot["token"], bot["origin"] or origin, bot["origin"] is not None)
                yield
            finally:
                closing = True
                service.start_buyer_bot = None
                stop.set()
                wake_buyer.set()
                for bot in buyer_bots.values():
                    bot.stopping.set()
                for polling_task in buyer_tasks.values():
                    polling_task.cancel()
                if buyer_tasks:
                    await asyncio.gather(*buyer_tasks.values(), return_exceptions=True)
                if telegram_task:
                    telegram_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await telegram_task
                if task:
                    await task
                if scene_task:
                    await scene_task
                if buyer_task:
                    await buyer_task

    app = FastAPI(title="Первый шаг", lifespan=lifespan)
    app.state.service = service
    app.state.model = service.model = Model(store)
    app.state.dialog = Dialog(service, limit)
    service.seller_assistant = SellerAssistant(service, worker, app.state.dialog.agent)
    app.state.sales = worker
    app.state.dialog.orders = OrderDialog(app.state.sales)
    service.dialog = app.state.dialog
    app.state.showroom = showroom
    app.include_router(chat_router(app.state.dialog, showroom, password))
    app.include_router(receipt_router())
    web_app_tokens = env_dict("TELEGRAM_WEB_APP_TOKENS")
    if buyer_tg_token:
        web_app_tokens["quiet"] = buyer_tg_token
    app.include_router(bot_router(app.state.dialog, web_app_tokens))
    app.include_router(show_router(showroom, password))
    if service.demo:
        app.state.demo = demo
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
        if demo_view(request) and request.method not in {"GET", "HEAD", "OPTIONS"}:
            return JSONResponse({"detail": DEMO_READ_ONLY}, status_code=403)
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
        query = request.query_params
        seller_embed = (path == "/seller" and response.status_code == 200 and query.get("embed") == "1"
                        and bool(query.get("chat")) and query.get("chat") == showroom.chat_id)
        scene_embed = path == "/embed" and query.get("shop") == "show-room"
        frame = "https: http:" if path == "/embed" and not scene_embed else (
            "'self'" if path.startswith("/demo/checkout/") or seller_embed or scene_embed else "'none'"
        )
        scripts = ""
        if path == "/tg":
            frame = "https://web.telegram.org"
            scripts = "; script-src 'self' https://telegram.org/js/telegram-web-app.js"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            f"default-src 'self'; base-uri 'none'; frame-ancestors {frame}; form-action 'self'; object-src 'none'{scripts}"
        )
        if path.startswith(("/api/", "/seller", "/connect", "/demo/checkout", "/show", "/tg")):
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
        if request.url.path == "/api/bot/turn":
            return JSONResponse({"detail": "Передайте chat_id и одно поле: text, callback, start или phone."},
                                status_code=422)
        return JSONResponse({"detail": "Проверьте заполненные поля", "fields": fields}, status_code=422)

    @app.get("/", include_in_schema=False)
    @app.get("/embed", include_in_schema=False)
    def buyer_page(request: Request):
        if request.url.path == "/" and not ({"shop", "start", "chat", "presentation"} & request.query_params.keys()):
            username = service.buyer_username("quiet") or "stom_clinic_demo_bot"
            draft = app.state.dialog.public_demo_draft()
            shop = service.shops.get("quiet")
            clinic = shop.name if shop else "Учебная клиника"
            rows = []
            if shop:
                offer = quote(shop, shop.default_stage, treatment=draft.model_dump(mode="json"))
                for part in schedule(shop, offer, draft.stages[0].date, service.now()):
                    stage = draft.stages[part["stage_index"]]
                    label = f"{stage_words(stage.name)[1].capitalize()}, до {date_label(moscow_day(part['due']))}"
                    rows.append(f'<div><span>{escape(label)}</span><b class="money">{rub(part["amount"])}</b></div>')
            page = Template((HERE / "static" / "home.html").read_text(encoding="utf-8"))
            return HTMLResponse(page.substitute(
                telegram_url=f"https://t.me/{escape(username)}?start=demo",
                clinic=escape(clinic), initial=escape(clinic[:1]), patient=escape(draft.patient),
                doctor=escape(draft.doctor), treatment=escape(draft.service),
                total=rub(draft.total), advance=rub(draft.advance), stage_rows="".join(rows),
            ))
        if request.url.path == "/" and (username := buyer_username(request.query_params.get("shop", "quiet"))):
            page = (HERE / "static" / "index.html").read_text(encoding="utf-8")
            link = f'<a class="link small" href="https://t.me/{username}">Открыть в Telegram</a>'
            return HTMLResponse(page.replace("<!-- telegram-link -->", link, 1))
        return FileResponse(HERE / "static" / "index.html", media_type="text/html")

    @app.get("/tg", include_in_schema=False)
    def mini_app():
        page = (HERE / "static" / "index.html").read_text(encoding="utf-8")
        sdk = '<script src="https://telegram.org/js/telegram-web-app.js?65" defer></script>'
        return HTMLResponse(page.replace('<script src="/static/buyer.js"', sdk + '\n  <script src="/static/buyer.js"', 1))

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return Response(status_code=204)

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    return app
