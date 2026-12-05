import asyncio
import json
import logging
import re
from contextlib import suppress
from threading import Event
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError

from dialog import EMAIL, Turn, date_label
from service import rub
from telegram_seller import TelegramError

UNAVAILABLE = "Эта кнопка устарела. Напишите в чат, чтобы обновить условия."
UPDATE_ERROR = "Чат Telegram не ответил. Следующая попытка позже."
MODES = {"link": "По ссылке", "auto": "С сохранением карты", "invoice": "По счёту"}


def private_chat(chat):
    if isinstance(chat, dict) and chat.get("type") == "private":
        id_ = chat.get("id")
        if type(id_) is int and 0 < id_ <= 2**52 - 1:
            return id_
    return None


def payment_link(origin, value):
    if not value or any(char.isspace() or ord(char) < 32 or char == "\\" for char in value):
        return None
    if re.fullmatch(r"/demo/checkout/[a-f0-9]{32}", value):
        value = origin.rstrip("/") + value
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.hostname and url.username is None and url.password is None:
            return value
    except ValueError:
        pass
    return None


def plan_lines(view):
    plan = view.get("plan")
    if not plan:
        return []
    date = date_label(view["slot"]) if view["slot"] else "после выбора даты"
    lines = [f"{rub(plan['now'])} · {plan['name']} · {date}"]
    schedule = view["schedule"]
    if schedule:
        lines.extend(f"{rub(part['amount'])} · {part['name']} · {date_label(part['due'])}" for part in schedule)
    elif not view["order_id"]:
        lines.extend(f"{rub(part['remaining'])} · {part['name']} · {part['when']}"
                     for part in plan["parts"] if part["remaining"])
    return lines


def message_chunks(text):
    # Telegram limits sendMessage to 4096 characters.
    limit = 2000
    while len(text) > limit:
        end = text.rfind("\n", 0, limit + 1)
        if end <= 0:
            end = limit
        yield text[:end]
        text = text[end:].lstrip("\n")
    if text:
        yield text


class TelegramBuyer:
    def __init__(self, dialog, shop_id, origin, transport):
        self.dialog = dialog
        self.store = dialog.store
        self.shop = shop_id
        self.origin = origin
        self.transport = transport
        self.stopping = Event()

    def initialize(self):
        with self.store.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS buyer_tg_chats (
                    shop TEXT NOT NULL, telegram_chat INTEGER NOT NULL,
                    chat_id TEXT NOT NULL UNIQUE REFERENCES chats(id), email TEXT,
                    PRIMARY KEY (shop, telegram_chat)
                );
                CREATE TABLE IF NOT EXISTS buyer_tg_callbacks (
                    code TEXT PRIMARY KEY, shop TEXT NOT NULL, telegram_chat INTEGER NOT NULL,
                    message_id INTEGER, turn TEXT NOT NULL,
                    FOREIGN KEY (shop, telegram_chat) REFERENCES buyer_tg_chats(shop, telegram_chat)
                );
                CREATE INDEX IF NOT EXISTS buyer_tg_callback_scope ON buyer_tg_callbacks (shop, telegram_chat);
                CREATE TABLE IF NOT EXISTS buyer_tg_offsets (
                    shop TEXT PRIMARY KEY, offset INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS buyer_tg_outbox (
                    shop TEXT NOT NULL, update_id INTEGER NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (shop, update_id, seq)
                );
            """)
            db.execute("INSERT OR IGNORE INTO buyer_tg_offsets VALUES (?,0)", (self.shop,))

    def _link_chat(self, chat):
        with self.store.db() as db:
            row = db.execute(
                "SELECT chat_id,email FROM buyer_tg_chats WHERE shop=? AND telegram_chat=?", (self.shop, chat),
            ).fetchone()
        if row:
            return row["chat_id"], row["email"]
        chat_id = self.dialog.new(self.shop)["id"]
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO buyer_tg_chats VALUES(?,?,?,NULL)", (self.shop, chat, chat_id))
        return chat_id, None

    def _messages(self, view, chat, email):
        texts = []
        for message in reversed(view["messages"]):
            if message["role"] == "user":
                break
            if message["role"] == "assistant":
                texts.append(message["text"])
        texts.reverse()
        actions, keys = [], []

        def button(label, **turn):
            code = uuid4().hex
            actions.append((code, json.dumps(turn, ensure_ascii=False)))
            keys.append([{"text": label[:60], "callback_data": code}])

        if not view["closed"]:
            if view["plan"] and (view["suggest_dates"] or view["offer_id"] or view["order_id"]):
                texts.append("\n".join(plan_lines(view)))
            if view["suggest_stages"]:
                for stage in self.dialog.service.shops[self.shop].stages:
                    button(stage.name, op="quote", stage=stage.id)
            if view["suggest_dates"]:
                for slot in view["available"]:
                    if slot["free"]:
                        button(slot["label"], op="quote", stage=view["plan"]["stage"], slot=slot["id"])
            if view["offer_id"]:
                if email:
                    for mode, label in MODES.items():
                        consent = view["consent"].get(mode)
                        if consent and (mode != "invoice" or view["invoice_requested"]):
                            texts.append(label + "\n" + consent)
                            button(f"Согласен · {label.lower()}", op="confirm", mode=mode, offer_id=view["offer_id"])
                else:
                    texts.append("Пришлите адрес почты для чека. Затем подтвердите способ оплаты кнопкой.")
            pending = [mandate for mandate in view["mandates"] if mandate["status"] == "pending"]
            if pending:
                texts.extend(mandate["text"] for mandate in pending)
                button("Подтвердить разрешения", op="send", text="Да",
                       mandate_ids=[mandate["id"] for mandate in pending])
            for mandate in view["mandates"]:
                if mandate["status"] == "active" and mandate["reminded"] and mandate["requires_reply"]:
                    texts.append(mandate["text"])
                    button(mandate["reconfirm_text"], op="reconfirm", text=mandate["reconfirm_text"],
                           mandate_ids=[mandate["id"]])
            url = payment_link(self.origin, view["payment_url"])
            if url:
                paused = {mandate["part"] for mandate in view["mandates"] if mandate["status"] == "paused"}
                next_part = next((part for part in view["schedule"] if part["status"] != "succeeded"), None)
                fallback = next_part and next_part.get("id") in paused
                if fallback:
                    texts.append("Банк отклонил списание. Можно оплатить по запасной ссылке.")
                keys.append([{"text": "Запасная ссылка" if fallback else "Оплатить", "url": url}])
            elif view["payment_url"]:
                texts.append("Откройте веб-чат, чтобы перейти к оплате.")
            if view["order_id"]:
                button("Проверить оплату", op="check")
        receipts = [row["number"] for row in view["receipts"] if row["status"] == "succeeded" and row["number"]]
        if receipts:
            texts.append("Чеки: " + ", ".join(receipts))
        payloads = [{"chat_id": chat, "text": part} for part in message_chunks("\n\n".join(filter(None, texts)))]
        if keys:
            payloads[-1]["reply_markup"] = {"inline_keyboard": keys}
        return payloads, actions

    def _respond(self, message):
        if not isinstance(message, dict) or not isinstance(message.get("text"), str):
            return None
        chat = private_chat(message.get("chat"))
        text = message["text"].strip()
        if chat is None or not text:
            return None
        chat_id, email = self._link_chat(chat)
        if len(text) > 1200:
            return chat, [{"chat_id": chat, "text": "Сообщение длиннее 1200 знаков. Сократите его."}], []
        if len(text) <= 254 and re.fullmatch(EMAIL, text):
            state = self.dialog.get(chat_id)
            if state["offer_id"]:
                turn = Turn(op="quote", stage=state["plan"]["stage"], slot=state["slot"])
                email = text
                with self.store.db(write=True) as db:
                    db.execute("UPDATE buyer_tg_chats SET email=? WHERE shop=? AND telegram_chat=?",
                               (email, self.shop, chat))
            else:
                turn = Turn(text="Как указать почту для чека?")
        else:
            turn = Turn(text=text)
        view = self.dialog.turn(chat_id, turn)
        if view["closed"]:
            self._clear_email(chat)
            email = None
        payloads, actions = self._messages(view, chat, email)
        return chat, payloads, actions

    def _clear_email(self, chat):
        with self.store.db(write=True) as db:
            db.execute("UPDATE buyer_tg_chats SET email=NULL WHERE shop=? AND telegram_chat=?", (self.shop, chat))

    def _click(self, query):
        message = query.get("message")
        if not isinstance(message, dict):
            return None
        chat = private_chat(message.get("chat"))
        sender = query.get("from")
        message_id, code = message.get("message_id"), query.get("data")
        if (chat is None or not isinstance(sender, dict) or type(sender.get("id")) is not int
                or sender["id"] != chat or type(message_id) is not int or message_id <= 0
                or not isinstance(code, str) or not re.fullmatch(r"[a-f0-9]{32}", code)):
            return None
        with self.store.db() as db:
            row = db.execute(
                """SELECT c.chat_id,c.email,b.turn FROM buyer_tg_callbacks b JOIN buyer_tg_chats c
                   USING(shop,telegram_chat) WHERE b.code=? AND b.shop=? AND b.telegram_chat=? AND b.message_id=?""",
                (code, self.shop, chat, message_id),
            ).fetchone()
        if row is None:
            return None
        data = json.loads(row["turn"])
        email = row["email"]
        if data["op"] == "confirm":
            if email is None:
                return None
            data["email"] = email
        view = self.dialog.turn(row["chat_id"], Turn.model_validate(data))
        if view["order_id"] and data["op"] == "confirm":
            self._clear_email(chat)
            email = None
        payloads, actions = self._messages(view, chat, email)
        return chat, payloads, actions

    def _flush(self):
        while not self.stopping.is_set():
            with self.store.db() as db:
                row = db.execute(
                    "SELECT update_id,seq,payload FROM buyer_tg_outbox WHERE shop=? ORDER BY update_id,seq LIMIT 1",
                    (self.shop,),
                ).fetchone()
            if not row:
                return
            payload = json.loads(row["payload"])
            sent = self.transport("sendMessage", payload)
            if not isinstance(sent, dict) or type(sent.get("message_id")) is not int or sent["message_id"] <= 0:
                raise TelegramError("Telegram не отправил сообщение")
            keyboard = payload.get("reply_markup", {}).get("inline_keyboard", [])
            with self.store.db(write=True) as db:
                db.executemany("UPDATE buyer_tg_callbacks SET message_id=? WHERE shop=? AND code=?", [
                    (sent["message_id"], self.shop, button["callback_data"])
                    for buttons in keyboard for button in buttons if "callback_data" in button
                ])
                db.execute("DELETE FROM buyer_tg_outbox WHERE shop=? AND update_id=? AND seq=?",
                           (self.shop, row["update_id"], row["seq"]))

    def _handle(self, update):
        update_id = update["update_id"]
        query = update.get("callback_query")
        callback = isinstance(query, dict) and isinstance(query.get("id"), str) and bool(query["id"])
        with self.store.lock:
            try:
                reply = self._click(query) if callback else self._respond(update.get("message"))
            except (HTTPException, ValidationError):
                reply = None
            with self.store.db(write=True) as db:
                if reply:
                    chat, messages, actions = reply
                    db.execute("DELETE FROM buyer_tg_callbacks WHERE shop=? AND telegram_chat=?", (self.shop, chat))
                    db.executemany(
                        "INSERT INTO buyer_tg_callbacks(code,shop,telegram_chat,turn) VALUES(?,?,?,?)",
                        [(code, self.shop, chat, turn) for code, turn in actions],
                    )
                    db.executemany("INSERT INTO buyer_tg_outbox VALUES(?,?,?,?)", [
                        (self.shop, update_id, seq, json.dumps(message, ensure_ascii=False))
                        for seq, message in enumerate(messages)
                    ])
                db.execute("UPDATE buyer_tg_offsets SET offset=max(offset,?) WHERE shop=?", (update_id + 1, self.shop))
        if callback:
            payload = {"callback_query_id": query["id"]}
            if not reply:
                payload["text"] = UNAVAILABLE
            try:
                self.transport("answerCallbackQuery", payload)
            except TelegramError:
                logging.getLogger(__name__).warning(UPDATE_ERROR)

    def poll_once(self):
        self._flush()
        if self.stopping.is_set():
            return
        with self.store.db() as db:
            offset = db.execute("SELECT offset FROM buyer_tg_offsets WHERE shop=?", (self.shop,)).fetchone()[0]
        updates = self.transport("getUpdates", {
            "offset": offset, "allowed_updates": ["message", "callback_query"], "timeout": 25,
        })
        if not isinstance(updates, list):
            raise TelegramError("Telegram не принял запрос")
        accepted = [item for item in updates if isinstance(item, dict)
                    and type(item.get("update_id")) is int and 0 <= item["update_id"] < 2**63 - 1]
        for update in sorted(accepted, key=lambda item: item["update_id"]):
            if self.stopping.is_set():
                return
            if update["update_id"] < offset:
                continue
            self._handle(update)
            offset = update["update_id"] + 1
            self._flush()

    async def run(self):
        self.stopping.clear()
        logger = logging.getLogger(__name__)
        while True:
            tick = asyncio.create_task(asyncio.to_thread(self.poll_once))
            try:
                await asyncio.shield(tick)
            except asyncio.CancelledError:
                self.stopping.set()
                with suppress(Exception):
                    await tick
                raise
            except Exception:
                logger.warning(UPDATE_ERROR)
                await asyncio.sleep(5)
