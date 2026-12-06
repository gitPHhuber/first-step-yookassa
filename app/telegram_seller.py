import asyncio
import json
import logging
import re
from contextlib import suppress
from datetime import datetime, time
from http.client import HTTPException as TransportError
from http.client import HTTPSConnection
from secrets import token_urlsafe
from threading import Event
from urllib.parse import urlencode

from fastapi import HTTPException

from plan_media import MEDIA_LIMIT, VOICE_SECONDS, accepts_plan_media, parse_plan_media
from sales import handoff_version
from service import DAY, MOSCOW, Store, moscow_day, rub
from treatment import PlanDraft, draft_preview, issue_plan, parse_plan, validate_draft

SCENE = "show-room"
CALLBACK = re.compile(r"refund:([a-f0-9]{32}):([1-9][0-9]{0,11})")
ASSISTANT_CALLBACK = re.compile(r"ask-refund:([a-f0-9]{32})")
PLAN_CALLBACK = re.compile(r"plan:([A-Za-z0-9_-]{32})")
INVALID_CONFIRMATION = "Это подтверждение недоступно."
UPDATE_ERROR = "Уведомления Telegram не отправлены. Следующая попытка позже."
REFUND_LABELS = {
    "proposed": "Ждёт подтверждения возврат",
    "succeeded": "Проведён возврат",
    "pending": "Обрабатывается возврат",
    "canceled": "ЮKassa отменила возврат",
    "obsolete": "Нужно заново сверить возврат",
}
CALLBACK_RESPONSES = {
    "succeeded": "Возврат проведён.",
    "canceled": "Возврат отменён. Подробности в кабинете.",
    "obsolete": "Расчёт возврата обновился. Проверьте сумму в кабинете.",
}


def seller_destinations(shops, configured: dict) -> dict[str, int]:
    return {
        shop_id: int(chat)
        for shop_id, shop in shops.items()
        if shop_id != SCENE and (chat := configured.get(shop_id, shop.telegram_chat_id))
    }


def _rubles(cents: int) -> str:
    whole, fraction = divmod(cents, 100)
    amount = rub(whole).removesuffix(" ₽")
    return f"{amount},{fraction:02d} ₽" if fraction else f"{amount} ₽"


def seller_notifications(store: Store, now: float, shop: str | None = None, *, refunds, approvals, reason_text) -> dict:
    if shop == SCENE:
        return {"summary": None, "notifications": []}
    day = moscow_day(now)
    start = datetime.combine(day, time(), MOSCOW).timestamp()
    previous = datetime.combine(day - DAY, time(), MOSCOW).timestamp()
    tomorrow = datetime.combine(day + DAY, time(), MOSCOW).timestamp()
    params = {"shop": shop, "start": start, "previous": previous, "tomorrow": tomorrow}
    scope = "o.shop <> 'show-room' AND (:shop IS NULL OR o.shop = :shop)"
    with store.db() as db:
        stats = db.execute(f"""
            SELECT
              (SELECT COALESCE(SUM(o.amount),0) FROM orders o
               WHERE {scope} AND o.verified_at >= :previous AND o.verified_at < :start) AS received,
              (SELECT COALESCE(SUM(r.amount),0) FROM refunds r JOIN orders o ON o.id=r.order_id
               WHERE {scope} AND r.status='succeeded' AND r.approved_at >= :previous
                 AND r.approved_at < :start) AS returned_cents,
              (SELECT COUNT(*) FROM attempts a JOIN orders o ON o.id=a.order_id
               WHERE {scope} AND a.status='canceled' AND a.mode IN ('auto','retry')
                 AND a.created >= :previous AND a.created < :start) AS refusals,
              (SELECT COALESCE(SUM(o.amount),0) FROM orders o JOIN installments i ON i.id=o.id
               JOIN plans p ON p.id=i.plan_id JOIN bookings b ON b.order_id=p.id
               WHERE {scope} AND p.status='active' AND o.verified_at IS NULL
                 AND i.due >= :start AND i.due < :tomorrow) AS waiting
        """, params).fetchone()
        handoffs = db.execute("""
            SELECT h.id,h.reason,h.created,h.detail,h.reviewed_at,c.shop FROM handoffs h JOIN chats c ON c.id=h.chat_id
            WHERE c.shop <> 'show-room' AND (:shop IS NULL OR c.shop=:shop)
        """, params).fetchall()
        refund_times = {
            row["id"]: (row["shop"], row["created"]) for row in db.execute(f"""
                SELECT r.id,o.shop,COALESCE(
                    r.approved_at,
                    (SELECT MAX(h.created) FROM handoffs h WHERE h.chat_id=o.chat_id AND h.reason='refund'),
                    o.created
                ) AS created
                FROM refunds r JOIN orders o ON o.id=r.order_id WHERE {scope}
            """, params)
        }

    received, returned_cents, refusals, waiting = stats
    refunds = [item for item in refunds if item["id"] in refund_times]
    count = len(approvals) + sum(item["status"] == "proposed" for item in refunds)
    summary = {
        "day": day.isoformat(), "received": received, "returned": returned_cents / 100,
        "waiting": waiting, "refusals": refusals, "approvals": count,
    }
    text = (
        f"Вчера получили {rub(received)}, вернули {_rubles(returned_cents)}. "
        f"Банк отклонил списаний: {refusals}. Сегодня ждём {rub(waiting)}. Ждут подтверждения: {count}."
    )
    notifications = [{
        "id": f"summary:{day.isoformat()}", "shop": shop, "kind": "summary", "text": text,
        "created": datetime.combine(day, time(9), MOSCOW).timestamp(),
    }]
    for item in handoffs:
        medical = item["reason"] in {"medical", "urgent"}
        if medical and item["reviewed_at"] is not None:
            continue
        event_id = f"handoff:{item['id']}"
        if medical:
            event_id += ":" + handoff_version(item)
        notifications.append({
            "id": event_id, "shop": item["shop"], "kind": "handoff", "created": item["created"],
            "text": reason_text(item["reason"]) + (". Прочитайте вопрос в очереди кабинета." if medical else ""),
        })
    for item in refunds:
        refund_id, status, amount = item["id"], item["status"], item["amount"]
        if status not in REFUND_LABELS:
            continue
        shop_id, created = refund_times[refund_id]
        event_id = f"refund:{refund_id}:{status}"
        text = f"{REFUND_LABELS[status]} {_rubles(amount)}."
        if item.get("duplicate"):
            text = f"Повторная оплата. {text}"
        event = {"id": event_id, "shop": shop_id, "kind": "refund", "created": created, "text": text}
        if status == "proposed":
            event["id"] = f"{event_id}:{amount}"
            if item.get("expenses") != []:
                event["text"] = "Возврат ждёт проверки расходов в кабинете."
            elif amount > 0:
                event.update(refund_id=refund_id, amount=amount)
        notifications.append(event)

    return {"summary": summary, "notifications": sorted(notifications, key=lambda event: -event["created"])}


class TelegramError(Exception):
    pass


class TelegramTransport:
    def __init__(self, token: str, *, timeout: float = 14):
        if not re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]+", token):
            raise TelegramError("Укажите токен Telegram")
        self._token = token
        self._timeout = timeout

    def __call__(self, method: str, payload: dict):
        connection = HTTPSConnection("api.telegram.org", timeout=self._timeout)
        try:
            connection.request(
                "POST", f"/bot{self._token}/{method}", json.dumps(payload).encode(),
                {"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            result = json.loads(response.read())
            if response.status != 200 or not isinstance(result, dict) or result.get("ok") is not True:
                raise TelegramError("Telegram не принял запрос")
            return result.get("result")
        except (OSError, TransportError, ValueError):
            raise TelegramError("Telegram не принял запрос") from None
        finally:
            connection.close()

    def download_voice(self, file_id):
        info = self("getFile", {"file_id": file_id})
        path = info.get("file_path") if isinstance(info, dict) else None
        if not isinstance(path, str) or not re.fullmatch(r"voice/[A-Za-z0-9_-]+\.(?:oga|ogg|opus)", path):
            raise TelegramError("Голосовое сообщение недоступно")
        connection = HTTPSConnection("api.telegram.org", timeout=self._timeout)
        try:
            connection.request("GET", f"/file/bot{self._token}/{path}")
            response = connection.getresponse()
            content = response.read(MEDIA_LIMIT + 1)
            if response.status != 200 or not content or len(content) > MEDIA_LIMIT:
                raise TelegramError("Голосовое сообщение недоступно")
            return content
        except (OSError, TransportError, ValueError):
            raise TelegramError("Голосовое сообщение недоступно") from None
        finally:
            connection.close()


class TelegramSeller:
    def __init__(self, store: Store, destinations, notifications, approve, transport, now,
                 *, plan_service=None, plan_origin="", assistant=None):
        self.store = store
        self.destinations = destinations
        self.notifications = notifications
        self.approve = approve
        self.transport = transport
        self.now = now
        self.plan_service = plan_service
        self.plan_origin = plan_origin
        self.assistant = assistant
        self.stopping = Event()

    def initialize(self):
        with self.store.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS seller_tg_deliveries (
                    shop TEXT NOT NULL, chat TEXT NOT NULL, event TEXT NOT NULL, message_id INTEGER NOT NULL,
                    callback_issued INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (shop, chat, event)
                );
                CREATE TABLE IF NOT EXISTS seller_tg_updates (
                    id INTEGER PRIMARY KEY CHECK (id=1), offset INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS seller_tg_treatment_drafts (
                    code TEXT PRIMARY KEY, shop TEXT NOT NULL, chat INTEGER NOT NULL,
                    update_id INTEGER UNIQUE NOT NULL, preview_id INTEGER, draft TEXT NOT NULL, created REAL NOT NULL
                );
                INSERT OR IGNORE INTO seller_tg_updates(id, offset) VALUES (1, 0);
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(seller_tg_deliveries)")}
            if "callback_issued" not in columns:
                db.execute("ALTER TABLE seller_tg_deliveries ADD COLUMN callback_issued INTEGER NOT NULL DEFAULT 0")

    def poll_once(self):
        shops = {shop: chat for shop, chat in self.destinations().items() if shop != SCENE}
        if not shops:
            return

        now = self.now()
        logger = logging.getLogger(__name__)
        for shop, chat in shops.items():
            if self.stopping.is_set():
                return
            try:
                self._send(shop, chat, now)
            except TelegramError:
                logger.warning(UPDATE_ERROR)

        if self.stopping.is_set():
            return
        with self.store.db() as db:
            offset = db.execute("SELECT offset FROM seller_tg_updates WHERE id=1").fetchone()[0]
        allowed = ["callback_query", "message"] if self.plan_service or self.assistant else ["callback_query"]
        updates = self.transport("getUpdates", {"offset": offset, "allowed_updates": allowed,
                                                 "limit": 10, "timeout": 10})
        if not isinstance(updates, list):
            raise TelegramError("Telegram не принял запрос")
        updates = [item for item in updates if isinstance(item, dict) and type(item.get("update_id")) is int]
        for update in sorted(updates, key=lambda item: item["update_id"]):
            if self.stopping.is_set():
                return
            if update["update_id"] < offset:
                continue
            callback = update.get("callback_query")
            if isinstance(message := update.get("message"), dict):
                if self.plan_service:
                    self._preview_plan(message, update["update_id"], shops)
                if self.assistant:
                    self._ask_assistant(message, shops)
            data = str(callback.get("data", "")) if isinstance(callback, dict) else ""
            if self.plan_service and (match := PLAN_CALLBACK.fullmatch(data)):
                answer = self._confirm_plan(callback, match[1])
            elif self.assistant and (match := ASSISTANT_CALLBACK.fullmatch(data)):
                answer = self._confirm_assistant(callback, match[1])
            else:
                answer = self._approve_callback(callback)
            offset = update["update_id"] + 1
            with self.store.db(write=True) as db:
                db.execute("UPDATE seller_tg_updates SET offset=max(offset,?) WHERE id=1", (offset,))
            if isinstance(callback, dict) and isinstance(callback.get("id"), str) and callback["id"]:
                try:
                    self.transport("answerCallbackQuery", {"callback_query_id": callback["id"], "text": answer})
                except TelegramError:
                    logger.warning(UPDATE_ERROR)

    @staticmethod
    def _private_seller(message, shops):
        chat, author = message.get("chat"), message.get("from")
        if not isinstance(chat, dict) or chat.get("type") != "private" or type(chat.get("id")) is not int:
            return None, []
        recipient = chat["id"]
        if not isinstance(author, dict) or type(author.get("id")) is not int or author["id"] != recipient:
            return None, []
        return recipient, [shop for shop, identity in shops.items() if shop != SCENE and identity == recipient]

    def _ask_assistant(self, message, shops):
        raw = message.get("text")
        if not isinstance(raw, str) or not (text := raw.strip()) or text.startswith("/"):
            return
        recipient, selected = self._private_seller(message, shops)
        if not selected:
            return
        if len(selected) != 1 or len(text) > 1200:
            detail = ("Выберите магазин в кабинете и задайте вопрос там." if len(selected) != 1
                      else "Сократите вопрос до 1200 знаков.")
            self.transport("sendMessage", {"chat_id": recipient, "text": detail})
            return
        shop = self.assistant.service.shops[selected[0]]
        reply = self.assistant.ask(shop, text, telegram_chat=recipient)
        payload = {"chat_id": recipient, "text": reply["text"]}
        token = reply.get("refund")
        if token:
            payload["reply_markup"] = {"inline_keyboard": [[
                {"text": "Подтвердить возврат", "callback_data": f"ask-refund:{token}"},
            ]]}
        sent = self.transport("sendMessage", payload)
        if token:
            if not isinstance(sent, dict) or type(sent.get("message_id")) is not int or sent["message_id"] <= 0:
                raise TelegramError(UPDATE_ERROR)
            self.assistant.bind_telegram(shop.id, token, recipient, sent["message_id"])

    def _confirm_assistant(self, callback, token):
        message = callback.get("message")
        if not isinstance(callback.get("id"), str) or not callback["id"] or not isinstance(message, dict):
            return INVALID_CONFIRMATION
        message_id = message.get("message_id")
        recipient, selected = self._private_seller(
            {"chat": message.get("chat"), "from": callback.get("from")}, self.destinations(),
        )
        if type(message_id) is not int or len(selected) != 1:
            return INVALID_CONFIRMATION
        try:
            status = self.assistant.approve(selected[0], token, telegram_chat=recipient, message_id=message_id)
        except HTTPException as error:
            return str(error.detail)
        return CALLBACK_RESPONSES.get(status, "Возврат в обработке. Статус можно увидеть в кабинете.")

    def _preview_plan(self, message, update_id, shops):
        chat = message.get("chat")
        author = message.get("from")
        text = message.get("text")
        voice = message.get("voice")
        if not isinstance(chat, dict) or chat.get("type") != "private" or type(chat.get("id")) is not int:
            return
        recipient = chat["id"]
        if not isinstance(author, dict) or author.get("id") != recipient:
            return
        if not isinstance(voice, dict) and (not isinstance(text, str) or not text.startswith("/plan ")):
            return
        selected = [shop for shop, identity in shops.items() if identity == recipient]
        if not selected:
            return
        if len(selected) != 1:
            self.transport("sendMessage", {"chat_id": recipient, "text": "Выберите магазин в кабинете и выдайте план там."})
            return
        shop = self.plan_service.shops[selected[0]]
        now = self.now()
        with self.store.db() as db:
            found = db.execute("SELECT * FROM seller_tg_treatment_drafts WHERE update_id=? AND shop=? AND chat=?",
                               (update_id, shop.id, recipient)).fetchone()
        if found and found["preview_id"]:
            return
        if found:
            code, draft = found["code"], PlanDraft.model_validate_json(found["draft"])
        else:
            model = self.plan_service.model
            if not model.configured:
                self.transport("sendMessage", {"chat_id": recipient, "text": "Подключите модель или заполните план в кабинете."})
                return
            try:
                if isinstance(voice, dict):
                    draft = self._voice_plan(model, shop, voice)
                else:
                    draft = draft_preview(shop, parse_plan(model, shop, text.removeprefix("/plan ").strip()))
                validate_draft(shop, draft, now)
            except (TelegramError, ValueError) as error:
                self.transport("sendMessage", {"chat_id": recipient, "text": str(error)})
                return
            code = token_urlsafe(24)
            with self.store.db(write=True) as db:
                db.execute("DELETE FROM seller_tg_treatment_drafts WHERE created<?", (now - 86400,))
                db.execute(
                    "INSERT INTO seller_tg_treatment_drafts(code,shop,chat,update_id,draft,created) VALUES(?,?,?,?,?,?)",
                    (code, shop.id, recipient, update_id, draft.model_dump_json(), now),
                )
        draft = draft_preview(shop, draft)
        lines = [draft.patient, draft.doctor, draft.service, rub(draft.total), f"Первый платёж · {rub(draft.advance)}"]
        lines.extend(f"{stage.name} · {stage.date:%d.%m.%Y} · {rub(stage.amount)}" for stage in draft.stages)
        preview = self.transport("sendMessage", {
            "chat_id": recipient, "text": "\n".join(filter(None, lines)),
            "reply_markup": {"inline_keyboard": [[{"text": "Подтвердить план", "callback_data": f"plan:{code}"}]]},
        })
        if not isinstance(preview, dict) or type(preview.get("message_id")) is not int:
            raise TelegramError(UPDATE_ERROR)
        with self.store.db(write=True) as db:
            db.execute("UPDATE seller_tg_treatment_drafts SET preview_id=? WHERE code=?", (preview["message_id"], code))

    def _voice_plan(self, model, shop, voice):
        if not accepts_plan_media(model):
            raise ValueError("Голос для плана недоступен. Пришлите /plan и строку плана.")
        duration, file_id = voice.get("duration"), voice.get("file_id")
        size = voice.get("file_size", 0)
        if (type(duration) is not int or not 1 <= duration <= VOICE_SECONDS
                or type(size) is not int or not 0 <= size <= MEDIA_LIMIT
                or not isinstance(file_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", file_id)):
            raise ValueError("Пришлите голосовое сообщение до минуты и 4 МБ.")
        content = self.transport.download_voice(file_id)
        return draft_preview(shop, parse_plan_media(model, shop, "audio/ogg", content))

    def _confirm_plan(self, callback, code):
        message = callback.get("message")
        author = callback.get("from")
        if not isinstance(message, dict) or not isinstance(author, dict):
            return INVALID_CONFIRMATION
        chat = message.get("chat")
        if not isinstance(chat, dict) or chat.get("type") != "private" or author.get("id") != chat.get("id"):
            return INVALID_CONFIRMATION
        with self.store.db() as db:
            row = db.execute(
                "SELECT * FROM seller_tg_treatment_drafts WHERE code=? AND chat=? AND preview_id=? AND created>=?",
                (code, chat.get("id"), message.get("message_id"), self.now() - 86400),
            ).fetchone()
        if not row or self.destinations().get(row["shop"]) != row["chat"]:
            return INVALID_CONFIRMATION
        try:
            plan = issue_plan(self.plan_service, row["shop"], PlanDraft.model_validate_json(row["draft"]), code=code)
        except ValueError as error:
            return str(error)
        lines = ["План выдан. Личная ссылка действует 14 дней."]
        username = getattr(self.plan_service, "buyer_username", lambda _: None)(row["shop"])
        if username:
            lines.append(f"https://t.me/{username}?start={plan['code']}")
        if self.plan_origin.startswith("https://"):
            lines.append(f"{self.plan_origin}/?{urlencode({'shop': row['shop'], 'start': plan['code']})}")
        if len(lines) == 1:
            lines.append("Ссылка доступна в кабинете клиники.")
        response = self.transport("sendMessage", {
            "chat_id": row["chat"], "text": "\n".join(lines), "link_preview_options": {"is_disabled": True},
        })
        if not isinstance(response, dict) or type(response.get("message_id")) is not int:
            raise TelegramError(UPDATE_ERROR)
        with self.store.db(write=True) as db:
            db.execute("DELETE FROM seller_tg_treatment_drafts WHERE code=?", (code,))
        return "План выдан."

    def _send(self, shop: str, chat: int, now: float):
        with self.store.db() as db:
            sent = {row["event"] for row in db.execute(
                "SELECT event FROM seller_tg_deliveries WHERE shop=? AND chat=?", (shop, str(chat)),
            )}
        events = (event for event in self.notifications(shop) if event["shop"] == shop and event["created"] <= now)
        remaining = 5
        for event in events:
            if self.stopping.is_set():
                return
            if event["id"] in sent:
                continue
            payload = {"chat_id": chat, "text": event["text"]}
            if "refund_id" in event and "amount" in event:
                data = f"refund:{event['refund_id']}:{event['amount']}"
                expected = f"refund:{event['refund_id']}:proposed:{event['amount']}"
                if event["kind"] == "refund" and event["id"] == expected and CALLBACK.fullmatch(data):
                    payload["reply_markup"] = {"inline_keyboard": [[{"text": "Подтвердить", "callback_data": data}]]}
            message = self.transport("sendMessage", payload)
            if not isinstance(message, dict) or type(message.get("message_id")) is not int or message["message_id"] <= 0:
                raise TelegramError("Telegram не принял запрос")
            with self.store.db(write=True) as db:
                db.execute(
                    """INSERT OR IGNORE INTO seller_tg_deliveries(shop,chat,event,message_id,callback_issued)
                       VALUES(?,?,?,?,?)""",
                    (shop, str(chat), event["id"], message["message_id"], "reply_markup" in payload),
                )
            sent.add(event["id"])
            remaining -= 1
            if remaining == 0:
                break

    def _approve_callback(self, callback) -> str:
        if not isinstance(callback, dict) or not isinstance(callback.get("id"), str) or not callback["id"]:
            return INVALID_CONFIRMATION
        data = callback.get("data")
        match = CALLBACK.fullmatch(data) if isinstance(data, str) else None
        message = callback.get("message")
        if not match or not isinstance(message, dict) or type(message.get("message_id")) is not int:
            return INVALID_CONFIRMATION
        chat = message.get("chat")
        if not isinstance(chat, dict) or type(chat.get("id")) is not int:
            return INVALID_CONFIRMATION
        refund_id, cents = match.groups()
        with self.store.db() as db:
            deliveries = db.execute(
                """SELECT shop FROM seller_tg_deliveries
                   WHERE chat=? AND event=? AND message_id=? AND callback_issued=1""",
                (str(chat["id"]), f"refund:{refund_id}:proposed:{cents}", message["message_id"]),
            ).fetchall()
        shops = self.destinations()
        for delivery in deliveries:
            shop = delivery["shop"]
            if shop != SCENE and shops.get(shop) == chat["id"]:
                try:
                    status = self.approve(shop, refund_id, int(cents))
                except HTTPException as error:
                    return str(error.detail)
                return CALLBACK_RESPONSES.get(status, "Возврат в обработке. Статус можно увидеть в кабинете.")
        return INVALID_CONFIRMATION

    async def run(self):
        logger = logging.getLogger(__name__)
        self.stopping.clear()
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
