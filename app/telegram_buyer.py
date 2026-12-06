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

from clinic_notices import direct_notice_id, direct_recipient
from dialog import ACCEPT_OFFER, DEMO_PREVIEWS, DOCTOR, FULL, PAY_BY_LINK, Turn, date_label, payment_action
from patient_copy import CONTACT_QUESTION, plan_opening
from service import rub
from treatment import DEMO_EXAMPLES, DEMO_WELCOME, EMAIL, PHONE
from telegram_format import render as telegram_html
from telegram_seller import TelegramError

UNAVAILABLE = "Эта кнопка устарела. Напишите в чат, чтобы обновить условия."
UPDATE_ERROR = "Чат Telegram не ответил. Следующая попытка позже."
DEMO_NAME = "Клиника доктора Смирнова"
DEMO_DESCRIPTION = f"{DEMO_NAME}. Учебный помощник по оплате лечения для хакатона ЮKassa, деньги не списываются"
DEMO_TIP = ("Можно отвечать своими словами, например: „дорого, я подумаю“ "
            "или „а можно начать с десяти тысяч?“")
MODES = {"link": "По ссылке", "auto": "С сохранением карты", "invoice": "По счёту"}
NATIVE_MODES = {"link": "Оплатить без сохранения карты", "auto": "Оплатить с сохранением карты"}
START = re.compile(r"^/start(?:@[A-Za-z0-9_]{5,32})?(?:\s+([A-Za-z0-9_-]{1,64}))?$")


def private_chat(chat):
    if isinstance(chat, dict) and chat.get("type") == "private":
        id_ = chat.get("id")
        if type(id_) is int and 0 < id_ <= 2**52 - 1:
            return id_
    return None


def payment_link(origin, value, *, local_demo=False):
    if not value or any(char.isspace() or ord(char) < 32 or char == "\\" for char in value):
        return None
    demo = bool(re.fullmatch(r"/demo/checkout/[a-f0-9]{32}", value))
    if demo:
        value = origin.rstrip("/") + value
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.hostname and url.username is None and url.password is None:
            return value
        if (demo and local_demo and url.scheme == "http" and url.hostname in {"127.0.0.1", "::1", "localhost"}
                and url.port and url.username is None and url.password is None):
            return value
    except ValueError:
        pass
    return None


def receipt_link(origin, document, *, local_demo=False):
    """Use only the application's unguessable, verified document capability."""
    value = (document or {}).get("url", "")
    if not isinstance(value, str) or not re.fullmatch(r"/receipts/[A-Za-z0-9_-]{32,256}", value):
        return None
    target = origin.rstrip("/") + value
    try:
        url = urlsplit(target)
        if url.username is not None or url.password is not None:
            return None
        if url.scheme == "https" and url.hostname:
            return target
        if local_demo and url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}:
            return target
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
    def __init__(self, dialog, shop_id, origin, *, native=False):
        self.dialog = dialog
        self.store = dialog.store
        self.shop = shop_id
        self.origin = origin
        self.native = native
        self.server_delivery = False

    def require_channel(self, *, code=None, chat_id=None):
        with self.store.db() as db:
            row = db.execute(
                "SELECT COALESCE(json_extract(draft,'$.clinic_native_telegram'),0) AS native "
                "FROM treatment_plans WHERE shop=? AND (code=? OR chat_id=?)", (self.shop, code, chat_id),
            ).fetchone()
        if (row is not None and bool(row["native"]) != self.native) or (row is None and self.native):
            raise HTTPException(404, "Откройте план в боте вашей клиники")

    def link_chat(self, chat):
        with self.store.db() as db:
            row = db.execute(
                "SELECT chat_id,email FROM buyer_tg_chats WHERE shop=? AND telegram_chat=?", (self.shop, chat),
            ).fetchone()
        if row:
            self.require_channel(chat_id=row["chat_id"])
            return row["chat_id"], row["email"]
        chat_id = self.dialog.new(self.shop)["id"]
        with self.store.db(write=True) as db:
            self.bind(db, chat, chat_id)
        return chat_id, None

    def bind(self, db, chat, chat_id, *, keep_demo=False):
        db.execute("DELETE FROM buyer_tg_callbacks WHERE shop=? AND telegram_chat=? "
                   "AND notice_id IS NULL "
                   "AND (chat_id IS NULL OR chat_id=? OR NOT EXISTS("
                   "SELECT 1 FROM treatment_plans p WHERE p.chat_id=buyer_tg_callbacks.chat_id "
                   "AND NOT COALESCE(json_extract(p.draft,'$.demo'),0))) "
                   "AND (NOT ? OR json_extract(turn,'$.op')!='demo_plan')", (self.shop, chat, chat_id, keep_demo))
        self._remember_direct_bindings(db, chat, chat_id)
        db.execute("INSERT OR REPLACE INTO buyer_tg_chats VALUES(?,?,?,NULL)", (self.shop, chat, chat_id))

    def _remember_direct_bindings(self, db, chat, chat_id):
        if type(chat) is not int or not 0 < chat < 2**52:
            return
        # Preserve the old proven channel before selection moves, including a
        # callback or entry into a native plan. Native plans retain their own bind.
        db.execute("UPDATE chats SET state=json_set(state,'$.telegram_recipient',?) WHERE shop=? AND "
                   "(id=? OR id=(SELECT chat_id FROM buyer_tg_chats WHERE shop=? AND telegram_chat=?)) "
                   "AND NOT EXISTS(SELECT 1 FROM treatment_plans p WHERE p.chat_id=chats.id AND p.shop=chats.shop "
                   "AND json_extract(p.draft,'$.clinic_native_telegram')=1)",
                   (chat, self.shop, None if self.native else chat_id, self.shop, chat))

    def start(self, chat, code=None, *, first_name=None):
        service = self.dialog.service
        demo = code in (None, "demo") and service.public_demo_for(self.shop)
        if code and not demo:
            self.require_channel(code=code)
        view = (self.dialog.open_plan(self.shop, code, telegram_chat=chat)
                if code and not demo else self.dialog.new(self.shop))
        with self.store.db(write=True) as db:
            self.bind(db, chat, view["id"])
        if demo:
            reply = callback_message(chat, view["id"], DEMO_WELCOME, [
                [(f"{name}, {rub(total)}", {"op": "demo_plan", "patient": first_name, "example": example})]
                for example, (name, total, _) in DEMO_EXAMPLES.items()
            ])
            # The demo welcome replaces the opening from the dialog history.
            reply[4].append("history:0")
            return reply
        return self._reply(chat, view, None, opening=True)

    def demo_plan(self, chat, patient, example):
        patient = (" ".join((patient or "").split())[:100] or "Анна")
        if re.search(r"\d{12}|(?:\d[ -]?){13}", patient):
            patient = "Анна"
        issued = self.dialog.public_demo_plan(self.shop, patient=patient, telegram_chat=str(chat), example=example)
        view = self.dialog.open_plan(self.shop, issued["code"], telegram_chat=chat, notify_opening=False)
        with self.store.db(write=True) as db:
            self.bind(db, chat, view["id"], keep_demo=True)
        # The demo starts the day after the consultation: the first message asks what the patient decided.
        with self.dialog.service.chat_time(view["id"]):
            view = self.dialog.turn(view["id"], Turn(op="preview", text="tomorrow"))
        return self._reply(chat, view, None)

    def _native_history_start(self, chat_id):
        return len(self.dialog.chat(chat_id)[2]["history"]) if self.native else None

    def _resume_text(self, view):
        plan = view["plan"]
        lines = [f"Ваш план: {view['issued_plan']['service']}.",
                 f"Оплачено {rub(view['received'])} из {rub(plan['total'])}."]
        if view["refunded"]:
            lines.append(f"Возвращено {rub(view['refunded'])}.")
        if view["plan_status"] == "canceled":
            lines.append("План отменён. Новых платежей по нему не ожидается.")
        elif view["plan_status"] == "cancel_requested":
            lines.append("Отмена плана у сотрудника клиники. Оплата приостановлена.")
        else:
            remaining = max(0, plan["total"] - view["received"])
            lines.append(f"Остаток по плану {rub(remaining)}." if remaining else "План полностью оплачен.")
            if view["payment_url"] and not view["closed"]:
                part = view["payment_part"]
                lines.append(f"К оплате сейчас: {part['name']}, {rub(part['amount'])}.")
        if view.get("patient_stopped"):
            lines.append("Напоминания отключены.")
        if view["order_id"]:
            # Receipt delivery can lag behind payment verification. Choose the most
            # recent payment first, never an old receipt that happened to arrive last.
            with self.store.db() as db:
                paid = db.execute(
                    "SELECT o.amount,COALESCE(i.name,json_extract(o.offer,'$.name')) AS name,r.number "
                    "FROM orders o LEFT JOIN installments i ON i.id=o.id "
                    "LEFT JOIN receipts r ON r.order_id=o.id AND r.refund_id IS NULL "
                    "AND r.status='succeeded' AND r.number IS NOT NULL "
                    "WHERE o.chat_id=? AND o.shop=? AND o.verified_at IS NOT NULL "
                    "AND (o.id=? OR i.plan_id=?) "
                    "ORDER BY o.verified_at DESC,o.rowid DESC,r.issued_at DESC,r.rowid DESC LIMIT 1",
                    (view["id"], self.shop, view["order_id"], view["order_id"]),
                ).fetchone()
            if paid:
                lines.append(f"Последняя оплата: {paid['name']}, {rub(paid['amount'])}.")
                lines.append(f"Чек № {paid['number']}." if paid["number"] else "Чек последней оплаты готовится.")
        lines.append("Полная история и чеки доступны в личном кабинете.")
        return "\n".join(lines)

    def _reply(self, chat, view, email, *, outgoing=False, opening=False, repeat_payment=False,
               history_start=None):
        with self.store.db() as db:
            seen = {row["event"] for row in db.execute(
                "SELECT event FROM buyer_tg_events WHERE chat_id=?", (view["id"],),
            )}
        texts, events, reminders, receipt_buttons = [], [], {}, []

        def receipt_button(text, document):
            url = receipt_link(self.origin, document, local_demo=self.native and self.dialog.service.demo)
            if url and not any(button["url"] == url for _, button in receipt_buttons):
                receipt_buttons.append((text, {"text": document["label"], "url": url}))

        def attach_receipts(payloads):
            for text, key in receipt_buttons:
                if payloads:
                    # Compact treatment chat has one payload per message; ordinary
                    # chat may combine messages. Keep the document next to its reply.
                    target = next((payload for payload in payloads if text in payload["text"]), payloads[-1])
                    target.setdefault("buttons", []).append([key])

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
        if opening and issued and len(history) == 1 and not view["order_id"] and view.get("actions"):
            service = self.dialog.service
            advance = f"Начать с {rub(view['plan']['now'])}"
            tip = DEMO_TIP + f" Начнём с {rub(view['plan']['now'])}?"
            text = (plan_opening(issued, view["plan"], service.shops[self.shop], service.now(), tail=tip)
                    if issued.get("demo") else history[0]["text"])
            rows = [[(advance, {"op": "pay", "text": advance})],
                    [(DOCTOR, {"op": "send", "text": DOCTOR}), (FULL, {"op": "send", "text": FULL})]]
            if self.native:
                rows = [[button] for row in rows for button in row]
            if preview := view.get("demo_preview"):
                rows.append([(DEMO_PREVIEWS[preview], {"op": "preview", "text": preview})])
            reply = callback_message(chat, view["id"], text, rows)
            reply[4].append("history:0")
            if issued.get("demo"):
                reply[2][0]["entities"] = [
                    {"type": "italic", "offset": len(text.removesuffix(tip).encode("utf-16-le")) // 2,
                     "length": len(DEMO_TIP.encode("utf-16-le")) // 2},
                ]
            return reply
        resume = self.native and issued and opening
        if resume:
            texts.append(self._resume_text(view))
        elif opening and history:
            texts.append(history[0]["text"])
            if "history:0" not in seen:
                events.append("history:0")
        for index, message in enumerate(history):
            if message["role"] == "assistant" and not (opening and index == 0):
                event = f"history:{index}"
                if message.get("event") == "telegram_reminder" and not self.server_delivery:
                    # Legacy HTTP clients do not own the server bot's reminders.
                    # Do not mark these seen until the durable sender queues them.
                    continue
                if self.native and (resume or message.get("payment_order")
                                    or history_start is not None and index < history_start):
                    # The clinic outbox owns unsolicited receipts. A native turn only
                    # answers this interaction; the full history remains in the web chat.
                    if event not in seen:
                        events.append(event)
                    continue
                text = message["text"]
                selected = len(texts)
                append(event, text)
                if len(texts) > selected and message.get("receipt_document"):
                    receipt_button(text, message["receipt_document"])
                if len(texts) > selected and message.get("event") == "telegram_reminder":
                    reminders[selected] = message
        if resume and history and "history:0" not in seen:
            events.append("history:0")
        actions, keys = [], []

        def action_code(turn):
            code = uuid4().hex
            actions.append((code, json.dumps(turn, ensure_ascii=False)))
            return code

        def button(label, **turn):
            keys.append([{"text": label[:60], "callback": action_code(turn)}])

        if not view["closed"]:
            if not outgoing and view["plan"] and (view["suggest_dates"] or view["offer_id"]) and not compact:
                texts.append("\n".join(plan_lines(view)))
            for action in view.get("actions", []):
                value = action["value"]
                op = "pay" if compact and payment_action(value) else "send"
                button(action["text"], op=op, text=value)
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
                    texts.append(CONTACT_QUESTION if compact else "Пришлите адрес почты для чека.")
            if pending and not compact:
                for mandate in pending:
                    append(f"mandate:{mandate['id']}", mandate["text"])
                button("Подтвердить разрешения", op="send", text="Да",
                       mandate_ids=[mandate["id"] for mandate in pending])
            for mandate in view["mandates"] if not compact else ():
                if mandate["status"] == "active" and mandate["reminded"] and mandate["requires_reply"]:
                    append(f"reconfirm:{mandate['id']}", mandate["text"])
                    button(mandate["reconfirm_text"], op="reconfirm", text=mandate["reconfirm_text"],
                           mandate_ids=[mandate["id"]])
            payment = view["payment_url"]
            if payment and (f"payment:{payment}" not in seen or self.native and (opening or repeat_payment)):
                events.append(f"payment:{payment}")
                url = payment_link(self.origin, payment, local_demo=self.native and self.dialog.service.demo)
                if url:
                    amount = rub(view["payment_part"]["amount"])
                    next_part = next((p for p in view["schedule"] if p["status"] != "succeeded"), None)
                    fallback = next_part and any(m["status"] == "paused" and m["part"] == next_part["id"]
                                                 for m in view["mandates"])
                    label = view.get("payment_button", "Запасная ссылка" if fallback else "Оплатить")
                    if fallback and not compact:
                        texts = [text.replace("Банк не провёл списание.", "Банк отклонил списание.", 1)
                                 for text in texts]
                    if not texts:
                        texts.append(f"Готова ссылка на {amount}.")
                    if compact and not view["received"] and self.dialog.service.demo and payment.startswith("/demo/checkout/"):
                        url += "?presentation=1"
                    keys.insert(0, [{"text": label, "url": url}])
                else:
                    texts.append("Откройте веб-чат, чтобы перейти к оплате.")
            if view["order_id"] and not compact:
                button("Проверить оплату", op="check")
        receipts = [row for row in view["receipts"] if not self.native and row["status"] == "succeeded" and row["number"]
                    and f"receipt:{row['id']}" not in seen]
        if receipts:
            events.extend(f"receipt:{row['id']}" for row in receipts)
            if not compact:
                texts.append("Чеки: " + ", ".join(row["number"] for row in receipts))
            for row in receipts if compact else ():
                if not any(f"чек № {row['number']}" in text.lower() for text in texts):
                    texts.append(f"Чек № {row['number']}.")
            for row in receipts:
                if row.get("document"):
                    receipt_button(next((text for text in texts if row["number"] in text), texts[-1]), row["document"])
        if compact:
            reminder = view.get("card_reminder")
            if reminder and texts and not view["closed"]:
                if reminder["requires_reply"]:
                    button("Хорошо", op="reconfirm", text=reminder["reconfirm_text"], mandate_ids=[reminder["id"]])
                else:
                    button("Хорошо", op="send", text="Хорошо")
                if not reminder["moved"]:
                    button("Перенести", op="send", text="Перенесите списание")
            payloads = self._message_payloads(chat, view, texts, reminders, compact=True)
            if payloads:
                keys = keys[:max(3, len(view.get("actions", [])))]
                if preview := view.get("demo_preview"):
                    button(DEMO_PREVIEWS[preview], op="preview", text=preview)
                if keys:
                    payloads[-1]["buttons"] = keys
            attach_receipts(payloads)
            if show_consent:
                events.extend(f"mandate:{mandate['id']}" for mandate in pending)
                agree = action_code({"op": "send", "text": "Да", "mandate_ids": [m["id"] for m in pending]})
                decline = action_code({"op": "send", "text": PAY_BY_LINK})
                payloads.append({"text": view["card_consent"], "buttons": [
                    [{"text": "Да, списывайте по плану", "callback": agree}],
                    [{"text": "Буду платить по ссылке", "callback": decline}],
                ]})
            return chat, view["id"], payloads, actions if payloads else [], events
        payloads = self._message_payloads(chat, view, texts, reminders)
        if keys and payloads:
            payloads[-1]["buttons"] = keys
        attach_receipts(payloads)
        return chat, view["id"], payloads, actions if payloads else [], events

    def _message_payloads(self, chat, view, texts, reminders, *, compact=False):
        recipient = None
        if reminders and self.server_delivery:
            with self.store.db() as db:
                recipient = direct_recipient(db, view["id"], self.shop)
        payloads, pending = [], []

        def flush():
            payloads.extend({"text": part} for part in message_chunks("\n\n".join(pending)))
            pending.clear()

        for index, text in enumerate(texts):
            if not text:
                continue
            if message := reminders.get(index):
                flush()
                if len(text) > 4096:
                    # A split notice is not proof of complete delivery.
                    payloads.extend({"text": part} for part in message_chunks(text))
                    continue
                payload = {"text": text}
                if recipient == chat and text == message["text"] and message.get("reminder_key"):
                    payload["_reminder_deliveries"] = [{
                        "event_id": direct_notice_id(self.shop, view["id"], message),
                        "chat_id": view["id"], "telegram_chat": chat,
                    }]
                payloads.append(payload)
            elif compact:
                payloads.append({"text": text})
            else:
                pending.append(text)
        flush()
        return payloads

    def respond(self, chat, text, *, first_name=None):
        if start := START.fullmatch(text):
            return self.start(chat, start.group(1), first_name=first_name)
        chat_id, email = self.link_chat(chat)
        if len(text) > 1200:
            return chat, chat_id, [{"text": "Сообщение длиннее 1200 знаков. Сократите его."}], [], []
        with self.dialog.service.chat_time(chat_id):
            if re.search(r"\bпочт[ауыуе]\b", text, re.I):
                view = self.dialog.get(chat_id)
                if self.native and view["offer_id"] and not view["closed"]:
                    pending = self._pending_contact(chat)
                    if pending and pending[0] == chat_id:
                        return self._native_contact_prompt(chat, view, pending[1], email_only=True)
                    return self._native_checkout_modes(chat, view)
                if view.get("patient_checkout"):
                    pending = json.dumps({"op": "contact", "offer_id": view["offer_id"]})
                    return chat, chat_id, [{"text": "Напишите адрес почты для чека."}], [(uuid4().hex, pending)], []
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
            history_start = self._native_history_start(chat_id)
            view = self.dialog.turn(chat_id, turn)
        if view["closed"]:
            self._clear_email(chat)
            email = None
        check_payment = bool(re.search(r"провер[ьи]|проверь|проверка.*оплат|где.*ссыл|ссылк.*оплат", text, re.I))
        return self._reply(chat, view, email, repeat_payment=check_payment, history_start=history_start)

    def _clear_email(self, chat):
        with self.store.db(write=True) as db:
            db.execute("UPDATE buyer_tg_chats SET email=NULL WHERE shop=? AND telegram_chat=?", (self.shop, chat))

    def click(self, chat, code, message_id=None):
        with self.store.db() as db:
            row = db.execute(
                """SELECT COALESCE(b.chat_id,c.chat_id) AS target,c.chat_id,c.email,b.turn
                   FROM buyer_tg_callbacks b JOIN buyer_tg_chats c
                   USING(shop,telegram_chat) WHERE b.code=? AND b.shop=? AND b.telegram_chat=? AND b.message_id IS ?""",
                (code, self.shop, chat, message_id),
            ).fetchone()
        if row is None:
            return None
        data = json.loads(row["turn"])
        email = row["email"]
        chat_id = row["target"]
        self.require_channel(chat_id=chat_id)
        if data["op"] != "demo_plan" and chat_id != row["chat_id"]:
            with self.store.db(write=True) as db:
                self._remember_direct_bindings(db, chat, chat_id)
                db.execute("UPDATE buyer_tg_chats SET chat_id=?,email=NULL WHERE shop=? AND telegram_chat=?",
                           (chat_id, self.shop, chat))
            email = None
        if data["op"] == "confirm":
            if email is None:
                return None
            data["email"] = email
        match data["op"]:
            case "demo_plan":
                return self.demo_plan(chat, data["patient"], data.get("example", "implant"))
            case "demo_tomorrow":
                data = {"op": "preview", "text": "tomorrow"}
            case "pay" if data["text"] != FULL:
                return self.prepare_checkout(chat, chat_id, data["text"])
            case "pay_by_link":
                data = {"op": "send", "text": PAY_BY_LINK}
            case "checkout_mode":
                if not self.native:
                    return None
                with self.dialog.service.chat_time(chat_id):
                    return self._native_contact_prompt(chat, self.dialog.get(chat_id), data)
            case "contact":
                return None
        if data["op"] == "pay":
            data["op"] = "send"
        with self.dialog.service.chat_time(chat_id):
            data.pop("preview", None)
            history_start = self._native_history_start(chat_id)
            view = self.dialog.turn(chat_id, Turn.model_validate(data), button=True)
        if view["order_id"] and data["op"] == "confirm":
            self._clear_email(chat)
            email = None
        return self._reply(chat, view, email, repeat_payment=data["op"] == "check", history_start=history_start)

    def prepare_checkout(self, chat, chat_id, text):
        with self.dialog.service.chat_time(chat_id):
            history_start = self._native_history_start(chat_id)
            # A pay turn can use the contact already stored in the treatment plan
            # and immediately create first_save. Native patients must choose first.
            view = self.dialog.turn(chat_id, Turn(op="action" if self.native else "pay", text=text), button=True)
            if (self.native and text == ACCEPT_OFFER and not view["offer_id"] and not view["order_id"]
                    and view.get("issued_plan", {}).get("offer_status") == "accepted"):
                advance = f"Начать с {rub(view['plan']['now'])}"
                view = self.dialog.turn(chat_id, Turn(op="send", text=advance), button=True)
            if self.native and view["offer_id"] and not view["closed"]:
                return self._native_checkout_modes(chat, view)
            if not view.get("patient_checkout"):
                return self._reply(chat, view, None, history_start=history_start)
        code = uuid4().hex
        pending = json.dumps({"op": "contact", "offer_id": view["offer_id"]})
        events = [f"history:{len(view['messages']) - 1}"]
        return chat, chat_id, [{"text": CONTACT_QUESTION, "contact_button": "Отправить мой номер"}], [(code, pending)], events

    def _native_checkout_modes(self, chat, view):
        rows = [[(label, {"op": "checkout_mode", "offer_id": view["offer_id"], "mode": mode,
                          "consent": view["consent"][mode]})]
                for mode, label in NATIVE_MODES.items()
                if mode in self.dialog.orders.sales.first_modes and (view.get("consent") or {}).get(mode)]
        if not rows:
            return self._reply(chat, view, None, history_start=len(view["messages"]))
        reply = callback_message(chat, view["id"],
                                 f"К оплате {rub(view['plan']['now'])}. Выберите способ оплаты:", rows)
        reply[4].append(f"history:{len(view['messages']) - 1}")
        return reply

    def _native_mode_current(self, view, action):
        mode = action.get("mode")
        return (mode in NATIVE_MODES and mode in self.dialog.orders.sales.first_modes
                and bool((view.get("consent") or {}).get(mode))
                and action.get("consent") == view["consent"][mode])

    def _native_contact_prompt(self, chat, view, action, *, email_only=False):
        if not view["offer_id"] or view["offer_id"] != action.get("offer_id") or view["closed"]:
            return None
        if not self._native_mode_current(view, action):
            # Older contact callbacks did not record a choice. They cannot imply
            # consent to save a card; show the current choices before proceeding.
            return self._native_checkout_modes(chat, view)
        prompt = "Напишите адрес почты для чека." if email_only else CONTACT_QUESTION
        message = {"text": action["consent"] + "\n\n" + prompt}
        if not email_only:
            message["contact_button"] = "Отправить мой номер"
        pending = json.dumps({"op": "contact", "offer_id": view["offer_id"],
                              "mode": action["mode"], "consent": action["consent"]}, ensure_ascii=False)
        return chat, view["id"], [message], [(uuid4().hex, pending)], []

    def share_contact(self, chat, phone):
        if type(chat) is int and re.fullmatch(PHONE, phone):
            return self.contact_checkout(chat, phone=phone)
        return None

    def _pending_contact(self, chat):
        with self.store.db() as db:
            row = db.execute(
                "SELECT c.chat_id,b.turn FROM buyer_tg_callbacks b JOIN buyer_tg_chats c USING(shop,telegram_chat) "
                "WHERE b.shop=? AND b.telegram_chat=? AND json_extract(b.turn,'$.op')='contact' "
                "AND (b.chat_id IS NULL OR b.chat_id=c.chat_id) "
                "ORDER BY b.rowid DESC LIMIT 1", (self.shop, chat),
            ).fetchone()
        if not row:
            return None
        return row["chat_id"], json.loads(row["turn"])

    def contact_checkout(self, chat, *, email=None, phone=None):
        pending = self._pending_contact(chat)
        if not pending:
            return None
        chat_id, action = pending
        self.require_channel(chat_id=chat_id)
        with self.dialog.service.chat_time(chat_id):
            view = self.dialog.get(chat_id)
            if not view["offer_id"] or view["offer_id"] != action.get("offer_id") or view["closed"]:
                return None
            if self.native and not self._native_mode_current(view, action):
                return self._native_checkout_modes(chat, view)
            mode = action["mode"] if self.native else view["patient_checkout"]
            turn = Turn(op="confirm", mode=mode, offer_id=view["offer_id"], email=email, phone=phone)
            reply = self._reply(chat, self.dialog.turn(chat_id, turn, button=True), None,
                                history_start=len(view["messages"]) if self.native else None)
            for message in reply[2]:
                button = next((b for row in message.get("buttons", []) for b in row if "url" in b), None)
                if button and message["text"].endswith(button["text"]):
                    message["entities"] = [{"type": "text_link", "url": button["url"],
                                            "offset": len(message["text"].removesuffix(button["text"]).encode("utf-16-le")) // 2,
                                            "length": len(button["text"].encode("utf-16-le")) // 2}]
                message.pop("buttons", None)
                message["remove_keyboard"] = True
            return reply

    def save_reply(self, db, reply, *, replace=True):
        chat, chat_id, _, actions, events = reply
        if replace and chat_id:
            db.execute("DELETE FROM buyer_tg_callbacks WHERE shop=? AND telegram_chat=? "
                       "AND (chat_id IS NULL OR chat_id=?) AND notice_id IS NULL "
                       "AND json_extract(turn,'$.op')!='demo_plan'",
                       (self.shop, chat, chat_id))
        db.executemany(
            "INSERT INTO buyer_tg_callbacks(code,shop,telegram_chat,turn,chat_id) VALUES(?,?,?,?,?)",
            [(code, self.shop, chat, turn, chat_id) for code, turn in actions],
        )
        db.executemany("INSERT OR IGNORE INTO buyer_tg_events VALUES(?,?)",
                       [(chat_id, event) for event in events])


def inline_keyboard(buttons):
    return [[{"text": button["text"], "callback_data": button["callback"]} if "callback" in button else button
             for button in row] for row in buttons]


class TelegramBuyer(TelegramDialog):
    def __init__(self, dialog, shop_id, origin, transport, *, managed=True):
        super().__init__(dialog, shop_id, origin)
        self.server_delivery = True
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
        self.transport("setMyName", {"name": DEMO_NAME})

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
                reminders = payload.pop("_reminder_deliveries", [])
                sent = self.transport("sendMessage", telegram_html(payload))
                if not isinstance(sent, dict) or type(sent.get("message_id")) is not int or sent["message_id"] <= 0:
                    raise TelegramError("Telegram не отправил сообщение")
                if reminders and (private_chat(sent.get("chat")) != payload["chat_id"]
                                  or any(r["telegram_chat"] != payload["chat_id"] for r in reminders)):
                    raise TelegramError("Telegram не подтвердил получателя напоминания")
                deliveries = []
                for reminder in reminders:
                    with self.dialog.service.chat_time(reminder["chat_id"]):
                        delivered = self.dialog.service.now()
                    deliveries.append((reminder["event_id"], self.shop, reminder["chat_id"],
                                       reminder["telegram_chat"], delivered, sent["message_id"]))
                keyboard = payload.get("reply_markup", {}).get("inline_keyboard", [])
                with self.store.db(write=True) as db:
                    db.executemany("INSERT OR IGNORE INTO buyer_tg_reminder_deliveries VALUES(?,?,?,?,?,?)", deliveries)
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
            if message.get("_reminder_deliveries"):
                payload["_reminder_deliveries"] = message["_reminder_deliveries"]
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
            if chat_id is None:
                self._resume_queued_plans()
            with self.store.db() as db:
                recipients = db.execute(
                    """SELECT telegram_chat,chat_id,email FROM buyer_tg_chats
                       WHERE shop=? AND typeof(telegram_chat)='integer' AND (? IS NULL OR chat_id=?)
                       AND NOT EXISTS(SELECT 1 FROM treatment_plans p WHERE p.chat_id=buyer_tg_chats.chat_id
                           AND COALESCE(json_extract(p.draft,'$.clinic_native_telegram'),0))
                       UNION ALL
                       SELECT t.telegram_chat,p.chat_id,NULL FROM treatment_plans p JOIN buyer_tg_chats t
                       ON p.shop=t.shop AND p.telegram_chat=CAST(t.telegram_chat AS TEXT)
                       WHERE p.shop=? AND typeof(t.telegram_chat)='integer' AND p.chat_id<>t.chat_id
                       AND (? IS NULL OR p.chat_id=?) AND NOT COALESCE(json_extract(p.draft,'$.demo'),0)
                       AND NOT COALESCE(json_extract(p.draft,'$.clinic_native_telegram'),0)
                       AND (p.expires>? OR p.telegram_queued IS NOT NULL OR EXISTS(
                           SELECT 1 FROM orders o WHERE o.chat_id=p.chat_id AND o.verified_at IS NOT NULL
                       ))""",
                    (self.shop, chat_id, chat_id, self.shop, chat_id, chat_id, self.dialog.service.now()),
                ).fetchall()
            for row in recipients:
                local_chat = row["chat_id"]
                with self.dialog.service.chat_time(local_chat):
                    view = self.dialog.get(local_chat)
                    if view.get("patient_stopped"):
                        continue
                    reply = self._reply(row["telegram_chat"], view, row["email"], outgoing=True)
                if reply[2]:
                    with self.store.db(write=True) as db:
                        self.save_reply(db, reply, replace=False)
                        self._queue(db, reply[0], reply[2])
        self._flush()

    def _resume_queued_plans(self):
        now = self.dialog.service.now()
        with self.store.db() as db:
            plans = db.execute(
                """SELECT p.code,t.telegram_chat FROM treatment_plans p JOIN buyer_tg_chats t
                   ON p.shop=t.shop AND p.telegram_chat=CAST(t.telegram_chat AS TEXT)
                   JOIN chats c ON c.id=t.chat_id
                   WHERE p.shop=? AND typeof(t.telegram_chat)='integer' AND p.chat_id IS NULL
                   AND p.telegram_queued IS NOT NULL AND p.follow_at<=? AND p.expires>? AND p.stopped=0
                   AND NOT COALESCE(json_extract(p.draft,'$.clinic_native_telegram'),0)
                   AND NOT COALESCE(json_extract(c.state,'$.contact_opt_out'),0)""",
                (self.shop, now, now),
            ).fetchall()
        for plan in plans:
            # Before full plan delivery, the outbox carried a link and no conversation had been opened.
            view = self.dialog.open_plan(self.shop, plan["code"], telegram_chat=plan["telegram_chat"])
            with self.store.db(write=True) as db:
                db.execute("INSERT OR IGNORE INTO buyer_tg_events VALUES(?, 'history:0')", (view["id"],))
            self.dialog.followup(view["id"])

    def send_issued_plan(self, chat, text, url, *, code=None):
        with self.store.lock:
            self._send_issued_plan(chat, text, url, code)

    def _send_issued_plan(self, chat, text, url, code):
        if code is not None:
            try:
                self.require_channel(code=code)
            except HTTPException as error:
                raise ValueError(error.detail) from None
        with self.store.db(write=True) as db:
            known = db.execute("SELECT 1 FROM buyer_tg_chats WHERE shop=? AND telegram_chat=?",
                               (self.shop, chat)).fetchone()
            if type(chat) is not int or not known:
                raise ValueError("Чат пациента в Telegram ещё неизвестен")
            if code is not None:
                plan = db.execute("SELECT telegram_queued FROM treatment_plans WHERE shop=? AND code=? "
                                  "AND (telegram_chat=? OR (telegram_chat IS NULL AND chat_id IS NULL))",
                                  (self.shop, code, str(chat))).fetchone()
                if plan is None:
                    raise ValueError("Личная ссылка больше не доступна для этого чата")
                if plan["telegram_queued"] is not None:
                    return
            else:
                self._queue(db, chat, [{"text": text, "buttons": [[{"text": "Открыть план", "url": url}]]}])
                return
        try:
            view = self.dialog.open_plan(self.shop, code, telegram_chat=chat)
        except HTTPException as error:
            raise ValueError(error.detail) from None
        reply = self._reply(chat, view, None, opening=True)
        with self.store.db(write=True) as db:
            # Keep the new plan selected for typed replies while older plan buttons retain their own chat.
            self.bind(db, chat, view["id"])
            self.save_reply(db, reply)
            self._queue(db, chat, reply[2])
            db.execute("UPDATE treatment_plans SET telegram_queued=? WHERE code=?", (self.dialog.service.now(), code))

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
