import asyncio
import json
import logging
import re
from contextlib import suppress
from threading import Event, Lock
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError

from dialog import EMAIL, PHONE, Turn, date_label
from service import rub
from telegram_seller import TelegramError

UNAVAILABLE = "Эта кнопка устарела. Напишите в чат, чтобы обновить условия."
UPDATE_ERROR = "Чат Telegram не ответил. Следующая попытка позже."
MODES = {"link": "По ссылке", "auto": "С сохранением карты", "invoice": "По счёту"}
START = re.compile(r"^/start(?:@[A-Za-z0-9_]{5,32})?(?:\s+([A-Za-z0-9_-]{1,64}))?$")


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


class TelegramDialog:
    def __init__(self, dialog, shop_id, origin):
        self.dialog = dialog
        self.store = dialog.store
        self.shop = shop_id
        self.origin = origin

    def link_chat(self, chat):
        with self.store.db() as db:
            row = db.execute(
                "SELECT chat_id,email FROM buyer_tg_chats WHERE shop=? AND telegram_chat=?", (self.shop, chat),
            ).fetchone()
        if row:
            return row["chat_id"], row["email"]
        chat_id = self.dialog.new(self.shop)["id"]
        with self.store.db(write=True) as db:
            self.bind(db, chat, chat_id)
        return chat_id, None

    def bind(self, db, chat, chat_id):
        db.execute("DELETE FROM buyer_tg_callbacks WHERE shop=? AND telegram_chat=?", (self.shop, chat))
        db.execute("INSERT OR REPLACE INTO buyer_tg_chats VALUES(?,?,?,NULL)", (self.shop, chat, chat_id))

    def start(self, chat, code=None):
        view = (self.dialog.open_plan(self.shop, code, telegram_chat=chat) if code else self.dialog.new(self.shop))
        with self.store.db(write=True) as db:
            self.bind(db, chat, view["id"])
        return self._reply(chat, view, None, opening=True)

    def _reply(self, chat, view, email, *, outgoing=False, opening=False, skip_history=None):
        with self.store.db() as db:
            seen = {row["event"] for row in db.execute(
                "SELECT event FROM buyer_tg_events WHERE chat_id=?", (view["id"],),
            )}
        texts, events = [], []

        def append(event, text):
            if event not in seen:
                texts.append(text)
                events.append(event)

        history = view["messages"]
        issued = view.get("issued_plan")
        compact = bool(issued)
        pending = [m for m in view["mandates"] if m["status"] == "pending"]
        show_consent = compact and not view["closed"] and pending and (
            opening or any(f"mandate:{m['id']}" not in seen for m in pending)
        )
        paid_notice = None
        if opening and history:
            if issued:
                texts.append(f"{issued['patient'].split()[0]}, здравствуйте.\n"
                             f"{issued['service'].capitalize()} · {rub(issued['total'])}.\n"
                             f"Первый этап · {date_label(issued['stages'][0]['date'])}.")
            else:
                texts.append(history[0]["text"])
            if "history:0" not in seen:
                events.append("history:0")
        for index, message in enumerate(history):
            if message["role"] == "assistant" and not (opening and index == 0):
                event = f"history:{index}"
                text = message["text"]
                headline = text.split("\n", 1)[0]
                if event not in seen and index == skip_history:
                    events.append(event)
                elif (show_consent and event not in seen and headline.startswith(("Оплата ", "Доплата "))
                      and headline.endswith(" прошла.")):
                    paid_notice = headline
                    events.append(event)
                else:
                    append(event, text)
        actions, keys = [], []

        def action_code(turn):
            code = uuid4().hex
            actions.append((code, json.dumps(turn, ensure_ascii=False)))
            return code

        def button(label, **turn):
            keys.append([{"text": label[:60], "callback": action_code(turn)}])

        contact_button = None
        if not view["closed"]:
            if not outgoing and view["plan"] and (view["suggest_dates"] or view["offer_id"]) and skip_history is None:
                texts.append("\n".join(plan_lines(view)))
            for action in view.get("actions", []):
                if (compact and type(chat) is int and not view["offer_id"] and (opening or texts)
                        and action["value"].startswith("Начать с ")):
                    contact_button = action["text"] + " · Поделиться контактом"
                    action_code({"op": "contact", "text": action["value"], "amount": view["plan"]["now"],
                                 "slot": view["slot"]})
                    continue
                button(action["text"], op="send", text=action["value"])
            if view["suggest_stages"]:
                for stage in self.dialog.service.shops[self.shop].stages:
                    button(stage.name, op="quote", stage=stage.id)
            if view["suggest_dates"]:
                for slot in view["available"]:
                    if slot["free"]:
                        button(slot["label"], op="quote", stage=view["plan"]["stage"], slot=slot["id"])
            if view["offer_id"] and not outgoing:
                if email:
                    for mode, label in MODES.items():
                        consent = view["consent"].get(mode)
                        if consent and (mode != "invoice" or view["invoice_requested"]):
                            texts.append(label + "\n" + consent)
                            button(f"Согласен · {label.lower()}", op="confirm", mode=mode, offer_id=view["offer_id"])
                else:
                    texts.append("Пришлите адрес почты для чека. Затем подтвердите способ оплаты кнопкой.")
            if pending and not compact:
                for mandate in pending:
                    append(f"mandate:{mandate['id']}", mandate["text"])
                button("Подтвердить разрешения", op="send", text="Да",
                       mandate_ids=[mandate["id"] for mandate in pending])
            for mandate in view["mandates"]:
                if mandate["status"] == "active" and mandate["reminded"] and mandate["requires_reply"]:
                    append(f"reconfirm:{mandate['id']}", mandate["text"])
                    button(mandate["reconfirm_text"], op="reconfirm", text=mandate["reconfirm_text"],
                           mandate_ids=[mandate["id"]])
            payment = view["payment_url"]
            if payment and f"payment:{payment}" not in seen:
                events.append(f"payment:{payment}")
                url = payment_link(self.origin, payment)
                paused = {mandate["part"] for mandate in view["mandates"] if mandate["status"] == "paused"}
                next_part = next((part for part in view["schedule"] if part["status"] != "succeeded"), None)
                fallback = next_part and next_part.get("id") in paused
                if url:
                    if fallback:
                        decline = "Банк не провёл списание."
                        if any(text.startswith(decline) for text in texts):
                            texts = [text.replace(decline, "Банк отклонил списание.", 1)
                                     if text.startswith(decline) else text for text in texts]
                        else:
                            texts.append("Банк отклонил списание. Можно оплатить по запасной ссылке.")
                    elif not texts:
                        texts.append(f"Готова ссылка на {rub(view['payment_part']['amount'])}.")
                    if compact and not view["received"] and self.dialog.service.demo and payment.startswith("/demo/checkout/"):
                        url += "?presentation=1"
                    keys.append([{"text": "Запасная ссылка" if fallback else "Оплатить", "url": url}])
                else:
                    texts.append("Откройте веб-чат, чтобы перейти к оплате.")
            if view["order_id"] and not compact:
                button("Проверить оплату", op="check")
        receipts = [row for row in view["receipts"] if row["status"] == "succeeded" and row["number"]
                    and f"receipt:{row['id']}" not in seen]
        receipt_text = ""
        if receipts:
            events.extend(f"receipt:{row['id']}" for row in receipts)
            receipt_text = "Чеки: " + ", ".join(row["number"] for row in receipts)
            if not show_consent:
                texts.append(receipt_text)
        if compact:
            payloads = []
            for text in filter(None, texts):
                for chunk in message_chunks(text):
                    lines = chunk.splitlines()
                    payloads.extend({"text": "\n".join(lines[i:i + 3])} for i in range(0, len(lines), 3))
            if payloads and keys:
                payloads[-1]["buttons"] = keys[:3]
                for index in range(3, len(keys), 3):
                    payloads.append({"text": "Можно также выбрать:", "buttons": keys[index:index + 3]})
            if contact_button:
                payloads.append({"text": "Поделитесь телефоном для чека, чтобы получить ссылку.\n"
                                         "Будущие списания требуют отдельного согласия.",
                                 "contact_button": contact_button})
            if show_consent:
                for mandate in pending:
                    payloads.append({"text": mandate["text"]})
                    events.append(f"mandate:{mandate['id']}")
                headline = paid_notice or f"Оплата {rub(view['plan']['now'])} подтверждена."
                booking = f"Место на {date_label(view['booking'])} за вами." if view["booking"] else None
                code = action_code({"op": "send", "text": "Согласна", "mandate_ids": [m["id"] for m in pending]})
                payloads.append({"text": "\n".join(filter(None, (headline, booking, receipt_text))),
                                 "buttons": [[{"text": "Согласна на следующие списания", "callback": code}]]})
            return chat, view["id"], payloads, actions if payloads else [], events
        payloads = [{"text": part} for part in message_chunks("\n\n".join(filter(None, texts)))]
        if keys and payloads:
            payloads[-1]["buttons"] = keys
        return chat, view["id"], payloads, actions if payloads else [], events

    def respond(self, chat, text):
        if start := START.fullmatch(text):
            return self.start(chat, start.group(1))
        chat_id, email = self.link_chat(chat)
        if len(text) > 1200:
            return chat, chat_id, [{"text": "Сообщение длиннее 1200 знаков. Сократите его."}], [], []
        with self.dialog.service.chat_time(chat_id):
            if len(text) <= 254 and re.fullmatch(EMAIL, text):
                state = self.dialog.get(chat_id)
                if state["offer_id"]:
                    email = text
                    with self.store.db(write=True) as db:
                        db.execute("UPDATE buyer_tg_chats SET email=? WHERE shop=? AND telegram_chat=?",
                                   (email, self.shop, chat))
                    return self._reply(chat, state, email)
                turn = Turn(text="Как указать почту для чека?")
            else:
                turn = Turn(text=text)
            view = self.dialog.turn(chat_id, turn)
        if view["closed"]:
            self._clear_email(chat)
            email = None
        return self._reply(chat, view, email)

    def _clear_email(self, chat):
        with self.store.db(write=True) as db:
            db.execute("UPDATE buyer_tg_chats SET email=NULL WHERE shop=? AND telegram_chat=?", (self.shop, chat))

    def click(self, chat, code, message_id=None):
        with self.store.db() as db:
            row = db.execute(
                """SELECT c.chat_id,c.email,b.turn FROM buyer_tg_callbacks b JOIN buyer_tg_chats c
                   USING(shop,telegram_chat) WHERE b.code=? AND b.shop=? AND b.telegram_chat=? AND b.message_id IS ?""",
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
        if data["op"] == "contact":
            return None
        with self.dialog.service.chat_time(row["chat_id"]):
            view = self.dialog.turn(row["chat_id"], Turn.model_validate(data), button=True)
        if view["order_id"] and data["op"] == "confirm":
            self._clear_email(chat)
            email = None
        return self._reply(chat, view, email)

    def share_contact(self, chat, phone):
        if type(chat) is not int or not re.fullmatch(PHONE, phone):
            return None
        with self.store.db() as db:
            row = db.execute(
                "SELECT c.chat_id,b.turn FROM buyer_tg_callbacks b JOIN buyer_tg_chats c USING(shop,telegram_chat) "
                "WHERE b.shop=? AND b.telegram_chat=? AND json_extract(b.turn,'$.op')='contact' "
                "ORDER BY b.rowid DESC LIMIT 1", (self.shop, chat),
            ).fetchone()
        if not row:
            return None
        chat_id, action = row["chat_id"], json.loads(row["turn"])
        with self.dialog.service.chat_time(chat_id):
            view = self.dialog.get(chat_id)
            if (not view.get("issued_plan") or view["closed"] or view["offer_id"] or view["order_id"]
                    or view["plan"]["now"] != action["amount"] or view["slot"] != action["slot"]
                    or not any(a["value"] == action["text"] for a in view.get("actions", []))):
                return None
            view = self.dialog.turn(chat_id, Turn(op="quote", text=action["text"]), button=True)
            skip = None
            if view["offer_id"]:
                skip = len(view["messages"]) - 1
                mode = "auto" if view["consent"]["auto"] and "auto" in self.dialog.orders.sales.first_modes else "link"
                turn = Turn(op="confirm", mode=mode, offer_id=view["offer_id"], phone=phone)
                view = self.dialog.turn(chat_id, turn, button=True)
        reply = self._reply(chat, view, None, skip_history=skip)
        reply[2].insert(0, {"text": "Телефон получен для чека.", "remove_keyboard": True})
        return reply

    def save_reply(self, db, reply, *, replace=True):
        chat, chat_id, _, actions, events = reply
        if replace and chat_id:
            db.execute("DELETE FROM buyer_tg_callbacks WHERE shop=? AND telegram_chat=?", (self.shop, chat))
        db.executemany(
            "INSERT INTO buyer_tg_callbacks(code,shop,telegram_chat,turn) VALUES(?,?,?,?)",
            [(code, self.shop, chat, turn) for code, turn in actions],
        )
        db.executemany("INSERT OR IGNORE INTO buyer_tg_events VALUES(?,?)",
                       [(chat_id, event) for event in events])


def inline_keyboard(buttons):
    return [[{"text": button["text"], "callback_data": button["callback"]} if "callback" in button else button
             for button in row] for row in buttons]


class TelegramBuyer(TelegramDialog):
    def __init__(self, dialog, shop_id, origin, transport, *, managed=True):
        super().__init__(dialog, shop_id, origin)
        self.transport = transport
        self.managed = managed
        self.stopping = Event()
        self.delivery_lock = Lock()

    def initialize(self):
        with self.store.db(write=True) as db:
            db.execute("INSERT OR IGNORE INTO buyer_tg_offsets VALUES (?,0)", (self.shop,))

    def _respond(self, message):
        if not isinstance(message, dict):
            return None
        chat = private_chat(message.get("chat"))
        if chat is None:
            return None
        contact = message.get("contact")
        if isinstance(contact, dict):
            sender, raw = message.get("from"), contact.get("phone_number")
            if (isinstance(sender, dict) and type(sender.get("id")) is int and sender["id"] == chat
                    and type(contact.get("user_id")) is int and contact["user_id"] == chat and isinstance(raw, str)):
                return self.share_contact(chat, raw if raw.startswith("+") else "+" + raw)
            return None
        text = message.get("text")
        return self.respond(chat, text.strip()) if isinstance(text, str) and text.strip() else None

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
        return self.click(chat, code, message_id)

    def _flush(self):
        with self.delivery_lock:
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
                    if self.managed:
                        db.executemany("UPDATE buyer_tg_callbacks SET message_id=? WHERE shop=? AND code=?", [
                            (sent["message_id"], self.shop, button["callback_data"])
                            for buttons in keyboard for button in buttons if "callback_data" in button
                        ])
                    db.execute("DELETE FROM buyer_tg_outbox WHERE shop=? AND update_id=? AND seq=?",
                               (self.shop, row["update_id"], row["seq"]))

    def _queue(self, db, chat, messages, update_id=None):
        if update_id is None:
            update_id = db.execute(
                "SELECT COALESCE(MAX(update_id),-9223372036854775808)+1 FROM buyer_tg_outbox "
                "WHERE shop=? AND update_id<0", (self.shop,),
            ).fetchone()[0]
        for seq, message in enumerate(messages):
            payload = {"chat_id": chat, "text": message["text"]}
            if message.get("buttons"):
                payload["reply_markup"] = {"inline_keyboard": inline_keyboard(message["buttons"])}
            elif message.get("contact_button"):
                payload["reply_markup"] = {"keyboard": [[{"text": message["contact_button"], "request_contact": True}]],
                                           "resize_keyboard": True, "one_time_keyboard": True}
            elif message.get("remove_keyboard"):
                payload["reply_markup"] = {"remove_keyboard": True}
            db.execute("INSERT INTO buyer_tg_outbox VALUES(?,?,?,?)",
                       (self.shop, update_id, seq, json.dumps(payload, ensure_ascii=False)))

    def notify(self, chat_id=None):
        with self.store.lock:
            with self.store.db() as db:
                recipients = db.execute(
                    "SELECT telegram_chat,chat_id,email FROM buyer_tg_chats "
                    "WHERE shop=? AND typeof(telegram_chat)='integer' AND (? IS NULL OR chat_id=?)",
                    (self.shop, chat_id, chat_id),
                ).fetchall()
            for row in recipients:
                local_chat = row["chat_id"]
                with self.dialog.service.chat_time(local_chat):
                    view = self.dialog.get(local_chat)
                    reply = self._reply(row["telegram_chat"], view, row["email"], outgoing=True)
                if reply[2]:
                    with self.store.db(write=True) as db:
                        self.save_reply(db, reply, replace=False)
                        self._queue(db, reply[0], reply[2])
        self._flush()

    def send_issued_plan(self, chat, text, url, *, code=None):
        with self.store.db(write=True) as db:
            known = db.execute("SELECT 1 FROM buyer_tg_chats WHERE shop=? AND telegram_chat=?",
                               (self.shop, chat)).fetchone()
            if type(chat) is not int or not known:
                raise ValueError("Чат пациента в Telegram ещё неизвестен")
            if code is not None:
                plan = db.execute("SELECT telegram_queued FROM treatment_plans WHERE shop=? AND code=? AND telegram_chat=?",
                                  (self.shop, code, str(chat))).fetchone()
                if plan is None:
                    raise ValueError("Личная ссылка больше не доступна для этого чата")
                if plan["telegram_queued"] is not None:
                    return
                db.execute("UPDATE treatment_plans SET telegram_queued=? WHERE code=?", (self.dialog.service.now(), code))
            self._queue(db, chat, [{"text": text, "buttons": [[{"text": "Открыть план", "url": url}]]}])

    def _handle(self, update):
        update_id = update["update_id"]
        query = update.get("callback_query")
        callback = isinstance(query, dict) and isinstance(query.get("id"), str) and bool(query["id"])
        with self.store.lock:
            try:
                reply = self._click(query) if callback else self._respond(update.get("message"))
            except HTTPException as error:
                message = update.get("message")
                chat = private_chat(message.get("chat")) if isinstance(message, dict) else None
                reply = (chat, None, [{"text": error.detail}], [], []) if chat and not callback else None
            except ValidationError:
                reply = None
            with self.store.db(write=True) as db:
                if reply:
                    chat, _, messages, _, _ = reply
                    self.save_reply(db, reply)
                    self._queue(db, chat, messages, update_id)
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
