import asyncio
import json
import logging
import re
from contextlib import suppress
from datetime import date, datetime
from threading import Event, Lock
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError

from dialog import CONSULT, DOCTOR, FULL, STAGES, Turn, date_label, treatment_followup
from service import moscow_day, rub, schedule
from treatment import EMAIL, PHONE
from telegram_seller import TelegramError

UNAVAILABLE = "Эта кнопка устарела. Напишите в чат, чтобы обновить условия."
UPDATE_ERROR = "Чат Telegram не ответил. Следующая попытка позже."
DEMO_WELCOME = (
    "Здравствуйте! Это учебная клиника «Стоматология доктора Смирнова». "
    "Так работает помощник по оплате лечения в боте настоящей клиники.\n\n"
    "Представьте: вы были на консультации, врач составил план лечения на 340 000 ₽. "
    "Нажмите кнопку, и я пришлю этот план так, как его получает пациент."
)
DEMO_DESCRIPTION = "Помощник по оплате лечения. Учебная клиника для хакатона ЮKassa, деньги не списываются"
DEMO_TIP = ("Можно отвечать своими словами, например: „дорого, я подумаю“ "
            "или „а можно начать с десяти тысяч?“")
CONTACT_QUESTION = "Куда прислать чек? Нажмите кнопку внизу, номер подставится сам. Или напишите почту"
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


def stage_words(name):
    words = {
        "операция": ("операцию", "операцией", "Операция", "закреплена"),
        "коронки": ("коронки", "коронками", "Коронки", "закреплены"),
    }
    return words.get(name.lower(), (f"этап «{name.lower()}»", f"этапом «{name.lower()}»",
                                    f"Этап «{name.lower()}»", "закреплён"))


def plan_opening(view, shop, now):
    issued, plan = view["issued_plan"], view["plan"]
    stage = stage_words(issued["stages"][0]["name"])[0]
    intro = f"Доктор {issued['doctor']} составил вам план лечения" if issued["doctor"] else "Клиника составила вам план"
    lines = [
        f"{issued['patient'].split()[0]}, здравствуйте. {intro}: {issued['service']}, {rub(issued['total'])}.",
        "",
        "Шаг это часть оплаты перед своим этапом лечения. Первый шаг небольшой и закрепляет дату",
        f"1. Первый платёж {rub(plan['now'])} закрепляет {stage} на {date_label(view['slot'])}",
    ]
    for number, part in enumerate(schedule(shop, plan, date.fromisoformat(view["slot"]), now), 2):
        before = stage_words(issued["stages"][part["stage_index"]]["name"])[1]
        lines.append(f"{number}. {rub(part['amount'])} до {date_label(moscow_day(part['due']))}, перед {before}")
    return "\n".join(lines)


def callback_message(chat, chat_id, text, rows):
    actions, buttons = [], []
    for row in rows:
        buttons.append([])
        for label, turn in row:
            code = uuid4().hex
            actions.append((code, json.dumps(turn, ensure_ascii=False)))
            buttons[-1].append({"text": label, "callback": code})
    return chat, chat_id, [{"text": text, "buttons": buttons}], actions, []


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

    def bind(self, db, chat, chat_id, *, keep_demo=False):
        db.execute("DELETE FROM buyer_tg_callbacks WHERE shop=? AND telegram_chat=? "
                   "AND (NOT ? OR json_extract(turn,'$.op')!='demo_plan')", (self.shop, chat, keep_demo))
        db.execute("INSERT OR REPLACE INTO buyer_tg_chats VALUES(?,?,?,NULL)", (self.shop, chat, chat_id))

    def start(self, chat, code=None, *, first_name=None):
        service = self.dialog.service
        demo = code in (None, "demo") and service.public_demo_for(self.shop)
        view = (self.dialog.open_plan(self.shop, code, telegram_chat=chat)
                if code and not demo else self.dialog.new(self.shop))
        with self.store.db(write=True) as db:
            self.bind(db, chat, view["id"])
        if demo:
            return callback_message(chat, view["id"], DEMO_WELCOME, [
                [("Получить учебный план", {"op": "demo_plan", "patient": first_name})],
                [(CONSULT, {"op": "send", "text": CONSULT})],
            ])
        return self._reply(chat, view, None, opening=True)

    def demo_plan(self, chat, patient):
        patient = (" ".join((patient or "").split())[:100] or "Анна")
        if re.search(r"\d{12}|(?:\d[ -]?){13}", patient):
            patient = "Анна"
        issued = self.dialog.public_demo_plan(self.shop, patient=patient, telegram_chat=str(chat))
        view = self.dialog.open_plan(self.shop, issued["code"], telegram_chat=chat)
        with self.store.db(write=True) as db:
            self.bind(db, chat, view["id"], keep_demo=True)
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
        if opening and issued and not view["order_id"] and view.get("actions"):
            service = self.dialog.service
            text = plan_opening(view, service.shops[self.shop], service.now())
            advance = f"Начать с {rub(view['plan']['now'])}"
            rows = [
                [(advance, {"op": "pay", "text": advance})],
                [(DOCTOR, {"op": "send", "text": DOCTOR}), (FULL, {"op": "pay", "text": FULL})],
            ]
            if issued.get("demo"):
                rows.append([("Показать, что придёт завтра", {"op": "demo_tomorrow"})])
            reply = callback_message(chat, view["id"], text, rows)
            reply[4].append("history:0")
            if issued.get("demo"):
                message = reply[2][0]
                message["entities"] = [{"type": "italic", "offset": len((text + "\n\n").encode("utf-16-le")) // 2,
                                        "length": len(DEMO_TIP.encode("utf-16-le")) // 2}]
                message["text"] += "\n\n" + DEMO_TIP
            return reply
        if opening and history:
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
                elif compact and view["payment_url"] and not view["received"] and text.startswith("Вот ссылка на "):
                    if event not in seen:
                        events.append(event)
                elif compact and view["booking"] and event not in seen and headline.startswith("Оплата ") and (
                    headline.endswith(" прошла.")
                ):
                    stage, agreement = stage_words(issued["stages"][0]["name"])[2:]
                    paid_notice = (headline.removesuffix(" прошла.") + " получена. "
                                   f"{stage} {date_label(view['booking'])} {agreement} за вами.")
                    texts.append(paid_notice)
                    link_notice = "Следующие части можно оплатить по ссылкам."
                    if text.endswith(link_notice):
                        texts.append(link_notice)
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

        if not view["closed"]:
            if not outgoing and view["plan"] and (view["suggest_dates"] or view["offer_id"]) and skip_history is None:
                texts.append("\n".join(plan_lines(view)))
            for action in view.get("actions", []):
                value = action["value"]
                op = "pay" if compact and (value.startswith("Начать с ") or value in {FULL, STAGES}) else "send"
                button(action["text"], op=op, text=value)
            if compact and [row[0]["text"] for row in keys] == ["Буду лечиться", "Дорого", DOCTOR, "Пока думаю"]:
                keys = [keys[0] + keys[1], keys[2] + keys[3]]
            if view["suggest_stages"]:
                for stage in self.dialog.service.shops[self.shop].stages:
                    button(stage.name, op="quote", stage=stage.id)
            if view["suggest_dates"]:
                for slot in view["available"]:
                    if slot["free"]:
                        button(slot["label"], op="quote", stage=view["plan"]["stage"], slot=slot["id"])
            if view["offer_id"] and not outgoing and (not compact or view["invoice_requested"]):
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
                    elif compact and not view["received"]:
                        amount = rub(view["payment_part"]["amount"])
                        stage = stage_words(issued["stages"][0]["name"])[0]
                        title = "Весь план" if view["payment_part"]["amount"] == issued["total"] else "Первый платёж"
                        text = (f"{title}: {amount}. После оплаты закреплю {stage} "
                                f"на {date_label(view['slot'])} и пришлю чек")
                        if view.get("payment_note"):
                            text += "\n" + view["payment_note"]
                        texts.append(text)
                    elif not texts:
                        texts.append(f"Готова ссылка на {rub(view['payment_part']['amount'])}.")
                    if compact and not view["received"] and self.dialog.service.demo and payment.startswith("/demo/checkout/"):
                        url += "?presentation=1"
                    label = f"Оплатить {rub(view['payment_part']['amount'])}" if compact else "Оплатить"
                    keys.append([{"text": "Запасная ссылка" if fallback else label, "url": url}])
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
            if show_consent:
                events.extend(f"mandate:{mandate['id']}" for mandate in pending)
                amounts = [f"{rub(m['amount'])} {date_label(moscow_day(datetime.fromisoformat(m['due']).timestamp()))}"
                           for m in pending]
                dates = ", ".join(amounts[:-1]) + " и " + amounts[-1] if len(amounts) > 1 else amounts[0]
                text = (f"Следующие части могу списывать с этой карты сам, за день предупрежу: {dates}. "
                        "Отменить можно словом „стоп“.")
                if any(m["requires_reply"] for m in pending):
                    text += " Для крупных платежей попрошу подтвердить списание в напоминании."
                agree = action_code({"op": "send", "text": "Да", "mandate_ids": [m["id"] for m in pending]})
                decline = action_code({"op": "pay_by_link"})
                payloads.append({"text": text, "buttons": [
                    [{"text": "Да, списывайте по плану", "callback": agree}],
                    [{"text": "Буду платить по ссылке", "callback": decline}],
                ]})
            return chat, view["id"], payloads, actions if payloads else [], events
        payloads = [{"text": part} for part in message_chunks("\n\n".join(filter(None, texts)))]
        if keys and payloads:
            payloads[-1]["buttons"] = keys
        return chat, view["id"], payloads, actions if payloads else [], events

    def respond(self, chat, text, *, first_name=None):
        if start := START.fullmatch(text):
            return self.start(chat, start.group(1), first_name=first_name)
        chat_id, email = self.link_chat(chat)
        if len(text) > 1200:
            return chat, chat_id, [{"text": "Сообщение длиннее 1200 знаков. Сократите его."}], [], []
        with self.dialog.service.chat_time(chat_id):
            if len(text) <= 254 and re.fullmatch(EMAIL, text):
                if contact := self.contact_checkout(chat, email=text):
                    return contact
                state = self.dialog.get(chat_id)
                if state["offer_id"] and (not state.get("issued_plan") or state["invoice_requested"]):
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
        match data["op"]:
            case "demo_plan":
                return self.demo_plan(chat, data["patient"])
            case "demo_tomorrow":
                view = self.dialog.get(row["chat_id"])
                if not view.get("issued_plan", {}).get("demo"):
                    return None
                text, choices = treatment_followup(view["issued_plan"])
                buttons = [(choice["text"], {"op": "send", "text": choice["value"], "preview": True})
                           for choice in choices]
                reply = callback_message(chat, view["id"], text, [buttons[:2], buttons[2:]])
                reply[4].append("demo:preview")
                return reply
            case "pay":
                return self.prepare_checkout(chat, row["chat_id"], data["text"])
            case "pay_by_link":
                text = self.dialog.orders.sales.disable(row["chat_id"])
                return chat, row["chat_id"], [{"text": text}], [], []
            case "contact":
                return None
        with self.dialog.service.chat_time(row["chat_id"]):
            data.pop("preview", None)
            view = self.dialog.turn(row["chat_id"], Turn.model_validate(data), button=True)
        if view["order_id"] and data["op"] == "confirm":
            self._clear_email(chat)
            email = None
        return self._reply(chat, view, email)

    def prepare_checkout(self, chat, chat_id, text):
        with self.dialog.service.chat_time(chat_id):
            view = self.dialog.turn(chat_id, Turn(op="quote", text=text), button=True)
            if not view["offer_id"]:
                return self._reply(chat, view, None)
            with self.store.db() as db:
                row = db.execute("SELECT draft FROM treatment_plans WHERE chat_id=?", (chat_id,)).fetchone()
            contact = json.loads(row["draft"])
            if contact.get("email") or contact.get("phone"):
                return self.checkout(chat, view, email=contact.get("email"),
                                     phone=None if contact.get("email") else contact.get("phone"))
        code = uuid4().hex
        pending = json.dumps({"op": "contact", "offer_id": view["offer_id"]})
        events = [f"history:{len(view['messages']) - 1}"]
        return chat, chat_id, [{"text": CONTACT_QUESTION, "contact_button": "Отправить мой номер"}], [(code, pending)], events

    def share_contact(self, chat, phone):
        if type(chat) is int and re.fullmatch(PHONE, phone):
            return self.contact_checkout(chat, phone=phone)
        return None

    def contact_checkout(self, chat, *, email=None, phone=None):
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
            if not view["offer_id"] or view["offer_id"] != action.get("offer_id") or view["closed"]:
                return None
            return self.checkout(chat, view, email=email, phone=phone, remove_keyboard=True)

    def checkout(self, chat, view, *, email=None, phone=None, remove_keyboard=False):
        skip = len(view["messages"]) - 1
        mode = "auto" if view["consent"]["auto"] and "auto" in self.dialog.orders.sales.first_modes else "link"
        turn = Turn(op="confirm", mode=mode, offer_id=view["offer_id"], email=email, phone=phone)
        view = self.dialog.turn(view["id"], turn, button=True)
        reply = self._reply(chat, view, None, skip_history=skip if view["payment_url"] else None)
        if remove_keyboard:
            reply[2].insert(0, {"text": "Контакт для чека получен.", "remove_keyboard": True})
        return reply

    def save_reply(self, db, reply, *, replace=True):
        chat, chat_id, _, actions, events = reply
        if replace and chat_id:
            if "demo:preview" in events:
                db.execute("DELETE FROM buyer_tg_callbacks WHERE shop=? AND telegram_chat=? AND json_extract(turn,'$.preview')",
                           (self.shop, chat))
            else:
                db.execute("DELETE FROM buyer_tg_callbacks WHERE shop=? AND telegram_chat=? "
                           "AND json_extract(turn,'$.op')!='demo_plan'", (self.shop, chat))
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

    def configure_demo_profile(self):
        self.transport("setChatMenuButton", {"menu_button": {
            "type": "web_app", "text": "Мой план", "web_app": {"url": self.origin.rstrip("/") + "/tg?shop=quiet"},
        }})
        self.transport("setMyDescription", {"description": DEMO_DESCRIPTION})
        self.transport("setMyShortDescription", {"short_description": DEMO_DESCRIPTION})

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
        first_name = message["chat"].get("first_name")
        if not isinstance(first_name, str) and isinstance(message.get("from"), dict):
            first_name = message["from"].get("first_name")
        return (self.respond(chat, text.strip(), first_name=first_name if isinstance(first_name, str) else None)
                if isinstance(text, str) and text.strip() else None)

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
            if message.get("entities"):
                payload["entities"] = message["entities"]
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
