import hmac
import json
import re
import secrets
import time
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from http_policy import public_origin
from seller import owner_digest
from telegram_buyer import UNAVAILABLE, TelegramDialog, private_chat
from treatment import PHONE

BOT_LIMIT = 30
AUTH_TTL = 3600


def issue_bot_key(db, shop):
    key = secrets.token_urlsafe(32)
    db.execute(
        """INSERT INTO bot_keys(shop,digest) VALUES(?,?)
           ON CONFLICT(shop) DO UPDATE SET digest=excluded.digest,window=0,requests=0""",
        (shop, owner_digest(key)),
    )
    return key


def telegram_user(init_data, token):
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, max_num_fields=32, errors="strict")
        data = dict(pairs)
        if len(data) != len(pairs):
            return None
        signature = data.pop("hash", "")
        if not re.fullmatch(r"[a-f0-9]{64}", signature):
            return None
        check = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
        secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
        if not hmac.compare_digest(hmac.digest(secret, check.encode(), "sha256").hex(), signature):
            return None
        if not -60 <= time.time() - int(data["auth_date"]) <= AUTH_TTL:
            return None
        user = json.loads(data["user"])
        if isinstance(user, dict):
            return private_chat({"id": user.get("id"), "type": "private"})
    except (ValueError, KeyError):
        return None
    return None


class BotTurn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    chat_id: str = Field(min_length=1, max_length=128)
    text: str | None = Field(default=None, min_length=1, max_length=1200)
    callback: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    start: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    phone: str | None = Field(default=None, pattern=PHONE)
    first_name: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def one_action(self):
        if sum(field is not None for field in (self.text, self.callback, self.start, self.phone)) != 1:
            raise ValueError("Передайте текст, код кнопки, код плана или телефон для чека")
        return self


class MiniAppOpen(BaseModel):
    shop: str = Field(min_length=1, max_length=80)
    init_data: str = Field(default="", max_length=8192)


def bot_router(dialog, web_app_tokens):
    routes = APIRouter(prefix="/api")
    store = dialog.store
    service = dialog.service

    @routes.post("/bot/turn")
    def turn(data: BotTurn, request: Request):
        scheme, _, key = request.headers.get("authorization", "").partition(" ")
        unauthorized = "Укажите действующий ключ магазина в Authorization: Bearer"
        if scheme.lower() != "bearer" or not re.fullmatch(r"[A-Za-z0-9_-]{43}", key):
            raise HTTPException(401, unauthorized, headers={"WWW-Authenticate": "Bearer"})
        with store.lock:
            with store.db(write=True) as db:
                row = db.execute("SELECT shop,window,requests FROM bot_keys WHERE digest=?",
                                 (owner_digest(key),)).fetchone()
                if not row or row["shop"] not in service.shops:
                    raise HTTPException(401, unauthorized, headers={"WWW-Authenticate": "Bearer"})
                shop = row["shop"]
                now = int(time.time())
                window = now // 60
                count = row["requests"] if row["window"] == window else 0
                if count >= BOT_LIMIT:
                    raise HTTPException(429, "Лимит ключа исчерпан. Повторите через минуту.",
                                        headers={"Retry-After": str(60 - now % 60)})
                db.execute("UPDATE bot_keys SET window=?,requests=? WHERE shop=?", (window, count + 1, shop))
            try:
                origin = public_origin(request)
            except ValueError:
                raise HTTPException(400, "Проверьте адрес сервиса") from None
            bot = TelegramDialog(dialog, shop, origin)
            # Telegram user IDs share the conversation with the Mini App.
            chat = ("api:" + data.chat_id if not re.fullmatch(r"[1-9][0-9]{0,15}", data.chat_id)
                    or int(data.chat_id) >= 2**52 else int(data.chat_id))
            if data.start is not None:
                reply = bot.start(chat, data.start, first_name=data.first_name)
            elif data.phone is not None:
                reply = bot.share_contact(chat, data.phone)
            else:
                reply = (bot.respond(chat, data.text, first_name=data.first_name) if data.text is not None
                         else bot.click(chat, data.callback))
            if reply is None:
                raise HTTPException(409, UNAVAILABLE)
            _, _, messages, _, _ = reply
            with store.db(write=True) as db:
                bot.save_reply(db, reply)
        return {"messages": messages}

    @routes.post("/tg/chat")
    def open_chat(data: MiniAppOpen):
        if data.shop == "show-room" or data.shop not in service.shops:
            raise HTTPException(404, "Клиника не найдена")
        with store.lock:
            with store.db() as db:
                row = db.execute("SELECT token FROM buyer_tg_bots WHERE shop=?", (data.shop,)).fetchone()
            token = row["token"] if row else web_app_tokens.get(data.shop)
            if not token:
                return {"linked": False}
            user = telegram_user(data.init_data, token)
            if user is None:
                raise HTTPException(401, "Откройте мини-приложение из бота магазина в Telegram.")
            chat, _ = TelegramDialog(dialog, data.shop, "").link_chat(user)
            return {"linked": True, "chat": dialog.get(chat)}

    return routes
