import json
import re
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from bot_api import issue_bot_key
from config import FollowupOffer, Money, Shop, WorkloadMinutes, shop_rules
from dialog import START
from model import ModelLimit
from patient_copy import plan_opening
from payments import TOOLS, Gateway, MCPError
from seller import COOKIE, authorize, owner_digest, set_seller_cookie, shop_for_key
from service import CARD_DAY, moscow_day, quote, rub
from telegram_seller import TelegramError, TelegramTransport

TOKEN_BUSY = "Этот токен уже подключён к магазину."
BAD_TOKEN = "Не удалось проверить токен. Убедитесь, что он выдан для хакатона."
BAD_TERMS = "Помощник не смог разобрать прайс. Укажите каждую услугу отдельной строкой и повторите."
BAD_FIELDS = "Проверьте заполненные поля"
MAX_DRAFT_BYTES = 256 * 1024
BOT_FIELD = "telegram_bot_token"
BOT_BUSY = "Этот бот уже подключён."
BOT_BAD = "Не удалось проверить токен бота Telegram."
BOT_HTTPS = "Для бота пациента укажите публичный HTTPS-адрес сервиса."
BOT_WEBHOOK = "У бота уже настроен webhook. Выберите подключение через API или укажите токен отдельного бота."
FISCAL = {"tax_system_code", "vat_code", "payment_subject"}
PERCENT_REFUND = re.compile(r"(?:возврат|отмен|удерж)[^.!?\n]{0,100}?\d+\s*(?:%|процент)", re.I)
TOOL_NAME = re.compile(r"[a-zA-Z0-9_-]{1,100}")


BotToken = Annotated[str, StringConstraints(min_length=12, max_length=256, pattern=r"^[0-9]+:[a-zA-Z0-9_-]+$")]


class ManagedBot(BaseModel):
    token: BotToken
    mode: Literal["managed", "external"] = "managed"


class FirstPayment(BaseModel):
    amount: Money


class BotWebhookConfigured(TelegramError):
    pass


def verify_polling(transport):
    info = transport("getWebhookInfo", {})
    if not isinstance(info, dict) or not isinstance(info.get("url"), str):
        raise TelegramError(BOT_BAD)
    if info["url"]:
        raise BotWebhookConfigured(BOT_WEBHOOK)


def bot_profile(token, *, managed=False):
    transport = TelegramTransport(token)
    profile = transport("getMe", {})
    if not isinstance(profile, dict) or profile.get("is_bot") is not True:
        raise TelegramError(BOT_BAD)
    username = profile.get("username")
    if not isinstance(username, str) or not re.fullmatch(r"[a-zA-Z0-9_]{5,32}", username):
        raise TelegramError(BOT_BAD)
    if managed:
        verify_polling(transport)
    return username


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    token: Annotated[str, StringConstraints(min_length=8, max_length=4096, pattern=r"^[!-~]+$")]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=20, max_length=8000)]
    tax_system_code: Annotated[int, Field(strict=True, ge=1, le=6)] = 1
    vat_code: Annotated[int, Field(strict=True, ge=1, le=12)] = 1
    payment_subject: Literal["service"] = "service"
    require_link_approval: bool = False
    require_auto_approval: bool = False
    first_payment_rub: Money | None = None
    large_payment_rub: Annotated[int, Field(strict=True, ge=1, le=1_000_000_000)] = 100_000
    consultation_required: bool = False
    followup_hour: Annotated[int, Field(strict=True, ge=0, le=23)] = 11
    followup_offer: FollowupOffer = Field(default_factory=FollowupOffer)
    workload_minutes: WorkloadMinutes = Field(default_factory=WorkloadMinutes)
    telegram_bot_token: BotToken | None = None
    telegram_bot_mode: Literal["managed", "external"] = "managed"
    telegram_chat_id: Annotated[str, StringConstraints(pattern=r"^-?[1-9][0-9]{0,15}$")] | None = None


def error_fields(errors: list[dict]) -> dict[str, str]:
    fields = {}
    for error in errors:
        name = next(iter(error["loc"]), None)
        short = error["type"] == "string_too_short"
        if name == "token":
            fields[name] = (
                "Токен слишком короткий. Вставьте токен целиком." if short
                else "Вставьте токен целиком, без пробелов."
            )
        elif name == "text":
            fields["terms"] = (
                "Опишите услугу и цены хотя бы в 20 знаках." if short
                else "Сократите прайс до 8000 знаков."
            )
        elif name in FISCAL:
            fields[name] = "Проверьте данные для чека."
        elif name in {"first_payment_rub", "large_payment_rub"}:
            fields[name] = "Укажите целую сумму от 1 до 1 000 000 000 ₽."
        elif name == BOT_FIELD:
            fields[name] = "Вставьте токен бота целиком."
        elif name == "followup_offer":
            fields["offer_kind"] = "Проверьте размер и срок скидки или текст подарка."
        elif name == "followup_hour":
            fields[name] = "Укажите час от 0 до 23."
        elif name == "workload_minutes":
            kind = error["loc"][1] if len(error["loc"]) > 1 else None
            field = f"workload_{kind}" if kind in WorkloadMinutes.model_fields else name
            fields[field] = "Укажите целое число минут от 0 до 1440."
        elif name == "telegram_chat_id":
            fields[name] = "Укажите номер чата Telegram цифрами."
    return fields


def price_error(errors: list[dict], rules: dict, text: str) -> str:
    for error in errors:
        where = error["loc"]
        if len(where) < 2 or where[0] != "stages" or type(where[1]) is not int:
            continue
        stage = rules["stages"][where[1]]
        if not isinstance(stage, dict) or not isinstance(stage.get("name"), str):
            continue
        name = " ".join(stage["name"].split())
        if not name or len(name) > 100:
            continue
        for line_no, line in enumerate(text.splitlines(), 1):
            if name.casefold().replace("ё", "е") not in line.casefold().replace("ё", "е"):
                continue
            if type(stage.get("minimum")) is int and type(stage.get("price")) is int:
                if stage["minimum"] > stage["price"]:
                    return f"Строка {line_no}. У услуги «{name}» аванс больше цены."
            if len(where) > 2 and where[2] == "price":
                return f"Строка {line_no}. Не нашли цену у услуги «{name}»."
    return BAD_TERMS


def shop_warnings(shop: Shop, raw: dict, text: str) -> list[str]:
    warnings = []
    if {"full_refund_days", "late_refund_percent"} & raw.keys() or PERCENT_REFUND.search(text):
        warnings.append("Проценты за отмену убрали из правил. При возврате можно учесть только фактические расходы.")
    for stage in shop.stages:
        tail = f" в услуге «{stage.name}» превышает лимит 350 000 ₽ в сутки с одной карты. Разделим её на части."
        if stage.price - stage.minimum > CARD_DAY:
            warnings.append(f"Доплата {rub(stage.price - stage.minimum)}" + tail)
        for later in stage.later:
            if later.price > CARD_DAY:
                warnings.append(f"Часть «{later.name}» на {rub(later.price)}" + tail)
        descriptions = [stage.name, f"Остаток за этап «{stage.name}»", *(item.name for item in stage.later)]
        if any(len(description) > 128 for description in descriptions):
            warnings.append(f"Описание услуги «{stage.name[:60]}» длиннее 128 знаков. Сократим его для ЮKassa.")
    return warnings


def token_in_rules(rules, token: str) -> bool:
    if isinstance(rules, dict):
        return any(token in key or token_in_rules(value, token) for key, value in rules.items())
    if isinstance(rules, list):
        return any(token_in_rules(value, token) for value in rules)
    return isinstance(rules, str) and token in rules


def connect_router(service, model, password, public_origin):
    router = APIRouter()

    def is_token_used(db, token, exclude=None):
        from showroom import SHOW_TOKEN
        if service.demo and token == SHOW_TOKEN:
            return True
        if any(id_ != exclude and value == token for id_, value in service.tokens.items()):
            return True
        return db.execute(
            "SELECT 1 FROM merchants WHERE enabled=1 AND token=? AND id<>?",
            (token, exclude or ""),
        ).fetchone() is not None

    @router.get("/connect", include_in_schema=False)
    def connect():
        return FileResponse(Path(__file__).with_name("static") / "connect.html", media_type="text/html")

    def ready_preview(shop):
        now = service.now()
        plan = quote(shop, shop.default_stage)
        soonest = moscow_day(now) + timedelta(days=shop.lead_days + 1)
        date = min((day for day in shop.slots if day >= soonest), default=soonest)
        plan["parts"][0]["date"] = date.isoformat()
        issued = {"patient": "Анна", "doctor": "", "service": plan["name"], "total": plan["total"]}
        return {
            "first_payment": plan["now"], "max_first_payment": plan["parts"][0]["price"],
            "preview_text": plan_opening(issued, plan, shop, now),
        }

    def connected_view(shop, bot, origin):
        shop_id = shop.id
        chat_path = f"/?shop={shop_id}"
        embed_path = f"/embed?shop={shop_id}"
        return {
            "shop": shop_id, "clinic": shop.name, "price_count": len(shop.stages),
            **({"telegram_url": f"https://t.me/{bot['username']}"} if bot else {}),
            "telegram_mode": "external" if bot and not bot["origin"] else "managed",
            "tg_url": f"{origin}/tg?shop={shop_id}",
            "chat_path": chat_path, "embed_path": embed_path, "seller_path": "/seller",
            "chat_url": origin + chat_path, "embed_url": origin + embed_path,
            **ready_preview(shop),
        }

    @router.get("/api/connect/current")
    def connected(request: Request):
        shop_id = shop_for_key(service, request.headers.get("x-seller-key") or request.cookies.get(COOKIE, ""))
        shop = service.shops.get(shop_id)
        if not shop:
            return Response(status_code=204)
        with service.store.db() as db:
            bot = db.execute("SELECT username,origin FROM buyer_tg_bots WHERE shop=?", (shop_id,)).fetchone()
        return connected_view(shop, bot, public_origin(request))

    def bot_used(db, token, exclude=None):
        if token in getattr(service, "buyer_reserved_tokens", ()):
            return True
        return db.execute(
            "SELECT 1 FROM buyer_tg_bots b JOIN merchants m ON m.id=b.shop "
            "WHERE m.enabled=1 AND b.token=? AND b.shop<>?", (token, exclude or ""),
        ).fetchone() is not None

    def prepare(body, base_origin):
        try:
            form = Draft.model_validate(body)
        except ValidationError as error:
            fields = error_fields(error.errors(include_input=False))
            return JSONResponse({"detail": BAD_FIELDS, "fields": fields}, status_code=422)

        with service.store.lock, service.store.db() as db:
            if is_token_used(db, form.token):
                return JSONResponse({"fields": {"token": TOKEN_BUSY}}, status_code=409)
        if form.token in form.text or (form.telegram_bot_token and form.telegram_bot_token in form.text):
            return JSONResponse(
                {"fields": {"terms": "Удалите токен из прайса. Для него есть отдельное поле."}}, status_code=422
            )
        try:
            gateway = Gateway(service.mcp_url, form.token, demo=service.demo)
            listed = gateway.call("tools/list")
            tools = sorted({
                name for name in listed
                if isinstance(name, str) and TOOL_NAME.fullmatch(name) and form.token not in name
            })
            if not TOOLS.keys() <= set(tools):
                return JSONResponse({
                    "question": "Проверьте, что токен выдан для хакатона, и попробуйте ещё раз.",
                    "field": "token", "tools": tools,
                    "warnings": ["В магазине доступны не все девять инструментов хакатона."],
                }, status_code=201)
            # Confirm shop access with a read-only request before issuing a draft owner key.
            gateway.call("get_payments_list", {"limit": 1})
        except (MCPError, TypeError):
            return JSONResponse({"fields": {"token": BAD_TOKEN}}, status_code=422)

        bot_username = None
        if form.telegram_bot_token:
            if form.telegram_bot_mode == "managed" and not base_origin.startswith("https://"):
                return JSONResponse({"fields": {BOT_FIELD: BOT_HTTPS}}, status_code=422)
            with service.store.lock, service.store.db() as db:
                if bot_used(db, form.telegram_bot_token):
                    return JSONResponse({"fields": {BOT_FIELD: BOT_BUSY}}, status_code=409)
            try:
                bot_username = bot_profile(form.telegram_bot_token, managed=form.telegram_bot_mode == "managed")
            except BotWebhookConfigured:
                return JSONResponse({"fields": {BOT_FIELD: BOT_WEBHOOK}}, status_code=422)
            except TelegramError:
                return JSONResponse({"fields": {BOT_FIELD: BOT_BAD}}, status_code=422)

        id_ = "shop_" + uuid4().hex
        known = form.model_dump(
            exclude={"token", "text", BOT_FIELD, "telegram_bot_mode", "workload_minutes", "first_payment_rub"},
            exclude_none=True,
        )

        def question(value):
            value = value.replace(form.token, "[скрыто]")
            if form.telegram_bot_token:
                value = value.replace(form.telegram_bot_token, "[скрыто]")
            return JSONResponse({
                "question": value, "tools": tools,
            }, status_code=201)

        active_model = getattr(service, "model", model)
        if active_model is None or not active_model.configured:
            raise HTTPException(422, "Для разбора нового прайса подключите модель.")
        try:
            hints = known if form.first_payment_rub is None else known | {"first_payment_rub": form.first_payment_rub}
            raw = active_model.shop_rules(id_, form.text, hints)
        except ModelLimit as error:
            raise HTTPException(429, str(error)) from None
        except ValueError:
            return question(BAD_TERMS)
        if not isinstance(raw, dict):
            return question(BAD_TERMS)
        if "question" in raw:
            value = raw["question"]
            if not isinstance(value, str) or not 5 <= len(value.strip()) <= 280:
                return question(BAD_TERMS)
            return question(value.strip())
        if token_in_rules(raw, form.token) or (form.telegram_bot_token and token_in_rules(raw, form.telegram_bot_token)):
            return question(BAD_TERMS)

        rules = raw | known | {"id": id_, "demo_minutes": False, "workload_minutes": form.workload_minutes}
        rules.pop("first_payment_rub", None)
        try:
            shop = shop_rules(rules)
        except ValidationError as error:
            return question(price_error(error.errors(include_input=False), rules, form.text))
        if form.first_payment_rub is not None:
            stage = next(item for item in shop.stages if item.id == shop.default_stage)
            if form.first_payment_rub > stage.price:
                return JSONResponse({
                    "fields": {"first_payment_rub": f"Первый платёж для услуги «{stage.name}» не больше {rub(stage.price)}."},
                }, status_code=422)
            stage.minimum = form.first_payment_rub
        if min(shop.slots) <= moscow_day(service.now()):
            return question("Какие свободные даты после сегодняшнего дня указать в календаре?")
        warnings = shop_warnings(shop, raw, form.text)
        owner = secrets.token_urlsafe(32)
        with service.store.lock, service.store.db(write=True) as db:
            if is_token_used(db, form.token):
                return JSONResponse({"fields": {"token": TOKEN_BUSY}}, status_code=409)
            if bot_username and bot_used(db, form.telegram_bot_token):
                return JSONResponse({"fields": {BOT_FIELD: BOT_BUSY}}, status_code=409)
            db.execute(
                "INSERT INTO merchants (id,settings,token,owner_hash,enabled) VALUES (?,?,?,?,0)",
                (id_, shop.model_dump_json(), form.token, owner_digest(owner)),
            )
            if bot_username:
                db.execute(
                    "INSERT INTO buyer_tg_bots(shop,token,username,origin) VALUES(?,?,?,?)",
                    (id_, form.telegram_bot_token, bot_username,
                     base_origin if form.telegram_bot_mode == "managed" else None),
                )
        return JSONResponse({
            "rules": shop.model_dump(mode="json"), "id": id_, "owner": owner, "tools": tools, "warnings": warnings,
            "telegram_username": bot_username,
            "preview": {
                "greeting": service.dialog.consultation_message(shop) if shop.consultation_required else START,
                "plan": quote(shop, shop.default_stage),
            },
        }, status_code=201)

    @router.post("/api/connect/draft", status_code=201)
    async def draft(request: Request):
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > MAX_DRAFT_BYTES:
                raise HTTPException(413, "Сократите запрос.")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            return JSONResponse({"detail": BAD_FIELDS, "fields": {}}, status_code=422)
        try:
            origin = public_origin(request)
        except ValueError:
            raise HTTPException(400, "Проверьте адрес сервиса") from None
        return await run_in_threadpool(prepare, body, origin)

    @router.post("/api/connect/{id_}/confirm")
    def confirm(id_: str, request: Request):
        key = request.headers.get("x-seller-key", "")
        if not 20 <= len(key) <= 120:
            raise HTTPException(404, "Черновик не найден")
        try:
            origin = public_origin(request)
        except ValueError:
            raise HTTPException(400, "Проверьте адрес сервиса") from None
        with service.store.db() as db:
            pending_bot = db.execute(
                """SELECT b.token FROM buyer_tg_bots b JOIN merchants m ON m.id=b.shop
                   WHERE m.id=? AND m.owner_hash=? AND m.enabled=0 AND b.origin IS NOT NULL""",
                (id_, owner_digest(key)),
            ).fetchone()
        if pending_bot:
            try:
                verify_polling(TelegramTransport(pending_bot["token"]))
            except BotWebhookConfigured:
                raise HTTPException(422, BOT_WEBHOOK) from None
            except TelegramError:
                raise HTTPException(422, BOT_BAD) from None
        with service.store.lock:
            with service.store.db(write=True) as db:
                row = db.execute("SELECT * FROM merchants WHERE id=? AND owner_hash=?", (id_, owner_digest(key))).fetchone()
                if not row:
                    raise HTTPException(404, "Черновик не найден")
                if is_token_used(db, row["token"], exclude=id_):
                    raise HTTPException(409, "Этот токен уже подключён к магазину")
                try:
                    shop = Shop.model_validate_json(row["settings"])
                except ValidationError:
                    raise HTTPException(409, "Подготовьте правила ещё раз") from None
                if not row["enabled"] and min(shop.slots) <= moscow_day(service.now()):
                    raise HTTPException(409, "Свободные даты изменились. Подготовьте правила ещё раз.")
                bot = db.execute("SELECT * FROM buyer_tg_bots WHERE shop=?", (id_,)).fetchone()
                if bot and bot_used(db, bot["token"], exclude=id_):
                    raise HTTPException(409, BOT_BUSY)
                db.execute("UPDATE merchants SET enabled=1 WHERE id=?", (id_,))
                bot_key = issue_bot_key(db, id_) if not row["enabled"] else None
            service.tokens[id_] = row["token"]
            service.shops[id_] = shop

        if bot:
            start_bot = getattr(service, "start_buyer_bot", None)
            if start_bot and bot["origin"]:
                start_bot(id_, bot["token"], bot["origin"])
            elif start_bot:
                start_bot(id_, bot["token"], origin, managed=False)
        response = JSONResponse({
            **connected_view(shop, bot, origin),
            **({"bot_key": bot_key} if bot_key else {}),
        })
        set_seller_cookie(response, key, request)
        return response

    def permitted_shop(request, shop):
        scope = authorize(request, password, service)
        if scope.chat or (scope.shop and scope.shop != shop) or shop == "show-room" or shop not in service.shops:
            raise HTTPException(404, "Магазин не найден")

    @router.post("/api/connect/{shop}/first-payment")
    def first_payment(shop: str, data: FirstPayment, request: Request):
        permitted_shop(request, shop)
        with service.store.lock:
            with service.store.db(write=True) as db:
                row = db.execute("SELECT settings FROM merchants WHERE id=? AND enabled=1", (shop,)).fetchone()
                if not row:
                    raise HTTPException(404, "Магазин не найден")
                settings = Shop.model_validate_json(row["settings"])
                stage = next(item for item in settings.stages if item.id == settings.default_stage)
                if data.amount > stage.price:
                    raise HTTPException(422, f"Первый платёж для услуги «{stage.name}» не больше {rub(stage.price)}.")
                stage.minimum = data.amount
                db.execute("UPDATE merchants SET settings=? WHERE id=?", (settings.model_dump_json(), shop))
            service.shops[shop] = settings
        return ready_preview(settings)

    @router.get("/api/seller/telegram/{shop}")
    def telegram_settings(shop: str, request: Request):
        permitted_shop(request, shop)
        with service.store.db() as db:
            merchant = db.execute("SELECT id FROM merchants WHERE id=? AND enabled=1", (shop,)).fetchone()
            bot = db.execute("SELECT username,origin FROM buyer_tg_bots WHERE shop=?", (shop,)).fetchone()
        username = bot["username"] if bot else getattr(service, "buyer_username", lambda _: None)(shop)
        origin = public_origin(request)
        return {
            "shop": shop, "tg_url": f"{origin}/tg?shop={shop}", "managed_configurable": bool(merchant),
            "telegram_url": f"https://t.me/{username}" if username else None,
            "telegram_mode": "external" if bot and not bot["origin"] else "managed",
            "chat_url": f"{origin}/?shop={shop}", "embed_url": f"{origin}/embed?shop={shop}",
        }

    @router.post("/api/seller/telegram/{shop}/key")
    def rotate_key(shop: str, request: Request):
        permitted_shop(request, shop)
        with service.store.lock, service.store.db(write=True) as db:
            return {"bot_key": issue_bot_key(db, shop)}

    @router.post("/api/seller/telegram/{shop}/managed")
    def managed_bot(shop: str, data: ManagedBot, request: Request):
        permitted_shop(request, shop)
        base = public_origin(request)
        if data.mode == "managed" and not base.startswith("https://"):
            raise HTTPException(422, BOT_HTTPS)
        try:
            username = bot_profile(data.token, managed=data.mode == "managed")
        except BotWebhookConfigured:
            raise HTTPException(422, BOT_WEBHOOK) from None
        except TelegramError:
            raise HTTPException(422, BOT_BAD) from None
        with service.store.lock, service.store.db(write=True) as db:
            if not db.execute("SELECT 1 FROM merchants WHERE id=? AND enabled=1", (shop,)).fetchone():
                raise HTTPException(409, "Для встроенного магазина используйте BUYER_TG_BOT_TOKEN.")
            if bot_used(db, data.token) or db.execute("SELECT 1 FROM buyer_tg_bots WHERE shop=?", (shop,)).fetchone():
                raise HTTPException(409, BOT_BUSY)
            db.execute("INSERT INTO buyer_tg_bots(shop,token,username,origin) VALUES(?,?,?,?)",
                       (shop, data.token, username, base if data.mode == "managed" else None))
        if service.start_buyer_bot and data.mode == "managed":
            service.start_buyer_bot(shop, data.token, base)
        elif service.start_buyer_bot:
            service.start_buyer_bot(shop, data.token, base, managed=False)
        return {"telegram_url": f"https://t.me/{username}", "telegram_mode": data.mode}

    return router
