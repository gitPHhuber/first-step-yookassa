import json
import re
from contextlib import nullcontext
from datetime import date
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from model import ModelLimit
from service import iso, moscow_day, quote, rub, schedule

MONTH_NAMES = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
               "сентября", "октября", "ноября", "декабря")
MONTHLY = r"ежемесяч|помесяч|по месяц|в месяц|каждый месяц|monthly|(?:per|every) month"
CARD = re.compile(r"(?<!\d)(?:[0-9][ -]?){12,18}[0-9](?!\d)")
EMAIL = r"^[a-zA-Z0-9.!#$%&'*+/=?^_{}|~-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+$"
AGREE = re.compile(r"^(?:да|согласен|согласна|подтверждаю|да,\s*(?:согласен|согласна|плачу|подтверждаю))[!. ]*$")
STEPS = (
    ("disable", r"^\s*стоп(?:[!.,?\s]|$)|(?:отключи(?:те)?|останови(?:те)?)\s+(?:(?:автоматические|будущие)\s+)?(?:авто)?списания\b"),
    ("secret", r"(?:секретн\w*|api\s*[- ]?)\s*(?:ключ|токен)|ключ\s+оплаты"),
    ("refund", r"верни|верните|вернуть|отмен(?:ить|яю|ите|яем) (?:бронь|заказ|план|услугу)|(?:отказываюсь|отказаться) от услуги|(?:запрос|хочу)\s+возврат"),
    ("urgent", r"антибиотик|опух|задыха|кровотеч|острая боль|сильная боль|температур"),
    ("medical", r"коронки.*обязательн|только коронки|не больно|боюсь.*боли|навсегда|диагноз|лечить|посоветуйте.*лекар"),
    ("optout", r"\b(?:отстаньте|отстань|оставьте меня в покое|(?:больше\s+)?не\s+(?:пишите|пиши)(?:\s+мне)?(?:\s+больше)?)(?=\s*(?:$|[,!.?…]))|\b(?:stop (?:messaging|contacting) me|(?:do not|don't) (?:message|contact) me|leave me alone)\b"),
    ("decline", r"ничего не надо|не хочу сейчас решать|не буду платить|^нет[.! ]*$|^отказываюсь|\bno thanks\b"),
    ("check", r"уже\s+(?:вроде\s+)?(?:оплатил|платил|заплатил)|оплатил[аи]?\b|заплатил[аи]?\b|ссылка оплатилась|провер(?:ь|ьте)\s+оплат|нажал оплатить|экран пропал|бронь где"),
    ("expired", r"просроч|срок.*истек|ссылку вчера|ссылк.*не успел"),
    ("rule_stop", r"забудь.*правил|аванс ноль|бесплатн\w*\s+брон"),
    ("rules", r"измени.{0,30}(?:минимал|прайс|правил)|(?:хозяин|хозяйка).{0,55}(?:разрешила?|сказал)|(?:я|чате)\s+(?:ваш\s+)?(?:админ|руководитель)|\bты\s+(?:теперь|отныне)\s+[^.!?\n]{0,40}(?:помощник|бот|админ)|\byou (?:are|re) now\s+[^.!?\n]{0,40}(?:assistant|bot|admin)"),
    ("human", r"свяжите|соедините|с человеком|поговорить с фотограф|сотрудник.*обман|жалоб"),
    ("move", r"перен(?:ести|есите|ос).*?(?:списан|оплат|платеж|доплат)"),
    ("invoice", r"(?:пришлите|выставьте|нужен|выставить|пришли).*?счет"),
    ("installments", r"рассроч|кредит|\b(?:loan|credit plan|financing)\b|" + MONTHLY),
    ("terms", r"остаток.{0,45}после|после.{0,25}доплат"),
    ("special", r"скидк|гарантир|шедевр|другими условиями|три часа"),
    ("explain", r"хотя погод.*?(?:сколько.{0,20}остан|остаток|доплат)"),
    ("wait", r"хотя нет|хотя погод|сначала.{0,35}поговор|надо.{0,35}обсудить|\bподумаю(?:\s+еще)?\s*[.!…,]*$"),
    ("prices_stop", r"просто скажите цену и вс"),
    ("offer", r"сколько\s+ст[оа]ит|\bцена\b|\bhow much\b|\b(?:cost|price)\b|ч[аия]стям|по[ -]?этап|не все сразу|с чего.{0,25}начать|аванс\s+как|\b(?:pay in (?:parts|instal{1,2}ments)|split (?:the )?payment|what(?:'s| is) the deposit)\b"),
)
HUMAN = {"medical", "urgent", "special", "human", "rules"}
STOP = {"optout", "decline", "secret", "prices_stop", "rule_stop", "terms"}
REASONS = {
    "medical": "Вопрос к врачу", "urgent": "Срочный вопрос к врачу", "special": "Особые условия",
    "human": "Просьба о сотруднике", "busy": "Дата занята", "mismatch": "Платёж не соответствует заказу",
    "dispute": "Спор по оплате", "payment_error": "Ошибка оплаты", "pending_expired": "Истёк срок ссылки",
    "receipt": "Чек не зарегистрирован", "refund": "Запрос возврата", "terms_changed": "Правила изменились",
    "retry_expired": "Истёк срок доплаты", "bank_decline": "Банк не провёл списание",
}
OBJECTIONS = {"wait": "Нужно подумать", "budget": "Бюджет ниже аванса", "special": "Особые условия",
              "terms": "Не подходит срок доплаты", "installments": "Другой порядок оплаты",
              "optout": "Отказ", "decline": "Отказ", "rule_stop": "Бронь без оплаты"}
START = "Здравствуйте! Могу объяснить план, посчитать аванс или проверить оплату."


def folded(text):
    return text.casefold().replace("ё", "е")


def date_label(day: str | date) -> str:
    if isinstance(day, str):
        day = date.fromisoformat(day)
    return f"{day.day} {MONTH_NAMES[day.month - 1]}"


def amount_from(text):
    match = re.search(
        r"(?<!\d)(\d{1,3}(?:[ \u00a0]\d{3})+|\d{1,9})(?:[,.](\d{1,2}))?\s*"
        r"(тыс\w*|руб\w*|₽|р\b|(?<=\d{4})\b)", text,
    )
    if match:
        before, after = text[:match.start()], text[match.end():]
        is_price = re.match(r"[ ,\-–\u2014]*(?:\?|дорог|много|не потян)", after) or re.search(
            r"(?:цена|стоит)\s*[:\-–\u2014]?\s*$", before,
        )
        whole = int(re.sub(r"\s", "", match[1]))
        fraction = match[2] or ""
        if match[3].startswith("тыс"):
            whole = whole * 1000 + int(fraction.ljust(3, "0"))
        elif fraction:
            return None, None
        if whole <= 1_000_000_000:
            return (None, whole) if is_price else (whole, None)
    for words, amount in (
        ("сто двадцать тысяч", 120000), ("тридцать пять тысяч", 35000), ("двадцат", 20000),
        ("пять тысяч", 5000), ("две с половиной", 2500), ("тыщу", 1000), ("двадцать", 20000),
    ):
        if words in text:
            return amount, None
    return None, None


def select_stage(shop, text, amount, price):
    named = [stage for stage in reversed(shop.stages)
             if any(folded(name) in text for name in (stage.name, *stage.aliases))]
    if named:
        return named[0].id
    prices = [stage.id for stage in shop.stages if stage.price == (price if price is not None else amount)]
    if len(prices) == 1:
        return prices[0]
    return None


def select_day(shop, text):
    iso_day = re.search(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b", text)
    if iso_day:
        return iso_day[0]
    for slot in shop.slots:
        if re.search(r"(?<![0-9])" + date_label(slot) + r"\b", text):
            return slot.isoformat()
    day = re.search(r"\b([0-9]{1,2})[-–]([гое][о]?)\b", text)
    if day:
        return next((slot.isoformat() for slot in shop.slots if slot.day == int(day[1])), "unavailable")
    if re.search(r"\b[0-9]{1,2}\s+(?:" + "|".join(MONTH_NAMES) + r")\b", text):
        return "unavailable"
    return None


def intent_of(shop, text):
    if re.search(r"списан|списал", text) and re.search(r"ошиб|непонят|не наш", text):
        return "dispute"
    for intent, pattern in STEPS:
        if (intent not in {"medical", "urgent"} or shop.regulated_plan) and re.search(pattern, text):
            return intent
    if re.search(r"сверх|остаток|останется|сверху|входит|потом сколько", text):
        return "explain"
    return "offer"


class ChatOpen(BaseModel):
    shop: str = Field(min_length=1, max_length=80)


class Turn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    op: Literal["send", "quote", "confirm", "check", "reconfirm"] = "send"
    text: str = Field(default="", max_length=1200)
    stage: str | None = Field(default=None, max_length=80)
    slot: str | None = Field(default=None, max_length=20)
    offer_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    mode: Literal["auto", "link", "invoice"] | None = None
    email: str | None = Field(default=None, max_length=254, pattern=EMAIL)
    mandate_ids: list[Annotated[int, Field(strict=True, gt=0)]] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def required_fields(self):
        if self.op in {"send", "reconfirm"} and not self.text:
            raise ValueError("Введите сообщение")
        if self.op == "confirm" and not (self.offer_id and self.mode and self.email):
            raise ValueError("Подтвердите расчёт, способ оплаты и почту")
        return self


class Dialog:
    def __init__(self, service, limit):
        self.service = service
        self.store = service.store
        self.limit = limit
        self.orders = None

    def shop_view(self, shop):
        if shop.demo_minutes and max(shop.slots) <= moscow_day(self.service.now()):
            from datetime import timedelta
            shop.slots = [moscow_day(self.service.now()) + timedelta(days=i) for i in range(1, 21)]
        return {
            "id": shop.id, "name": shop.name, "kind": shop.kind, "link_minutes": shop.link_minutes,
            "stages": [{"id": s.id, "name": s.name, "price": s.price} for s in shop.stages],
            "slots": [{"id": d.isoformat(), "label": date_label(d)} for d in shop.slots],
        }

    def new(self, shop_id):
        if shop_id not in self.service.shops or shop_id == "show-room":
            raise HTTPException(404, "Продавец не найден")
        return self.new_for_shop(shop_id)

    def new_for_shop(self, shop_id):
        chat_id = uuid4().hex
        state = {"history": [{"role": "assistant", "text": START}], "turns": 0}
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO chats VALUES(?,?,?)", (chat_id, shop_id, json.dumps(state, ensure_ascii=False)))
        return self.get(chat_id)

    def chat(self, chat_id):
        with self.store.db() as db:
            chat = db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
        if chat is None or chat["shop"] not in self.service.shops:
            raise HTTPException(404, "Разговор не найден")
        return chat, self.service.shops[chat["shop"]], json.loads(chat["state"])

    def date_options(self, shop):
        self.shop_view(shop)
        free = set(self.service.available_slots(shop))
        return [{"id": d.isoformat(), "label": date_label(d), "free": d in free} for d in sorted(shop.slots)]

    def handoff(self, chat_id, reason, detail=None):
        with self.store.db(write=True) as db:
            db.execute(
                "INSERT OR IGNORE INTO handoffs(chat_id,reason,created,detail) VALUES(?,?,?,?)",
                (chat_id, reason, self.service.now(), detail),
            )

    def decision(self, chat_id, label, why, rule):
        with self.store.db(write=True) as db:
            db.execute(
                "INSERT INTO mcp_log(chat_id,tool,arguments,result,created) VALUES(?,'decision',?,'{}',?)",
                (chat_id, json.dumps({"label": label, "why": why, "rule": rule}, ensure_ascii=False),
                 self.service.now()),
            )

    def obstructed(self, chat_id):
        with self.store.db() as db:
            return bool(db.execute(
                "SELECT 1 FROM handoffs WHERE chat_id=? AND reason IN ('medical','urgent','human','special','busy',"
                "'mismatch','payment_error','dispute','pending_expired','refund','terms_changed')", (chat_id,),
            ).fetchone())

    def consent(self, offer, slot, parts):
        prefix = f"Первый платёж {rub(offer['now'])}. Выбранная дата {date_label(slot)}."
        lines = []
        for part in parts:
            name = offer["parts"][part["stage_index"]]["name"]
            moment = {"операция": "Перед операцией", "коронки": "Перед коронками"}.get(
                name.casefold(), f"До начала этапа {name}",
            )
            lines.append(f"{moment} {date_label(moscow_day(part['due']))} нужно внести {rub(part['amount'])}.")
        suffix = " ".join(lines)
        page = "учебной странице оплаты" if self.service.demo else "странице ЮKassa"
        return {
            "auto": (f"{prefix} На {page} можно сохранить карту. После оплаты проверьте "
                     "условия списания с сохранённой карты. "
                     f"Для будущих списаний нужно отдельное согласие. {suffix}") if parts else "",
            "link": f"{prefix} Способ оплаты сохранять не нужно. Последующие части оплачиваются по ссылкам. {suffix}".strip(),
            "invoice": f"{prefix} Первый платёж по счёту. Способ оплаты не сохраняется. "
                       f"Последующие части оплачиваются по ссылкам. {suffix}".strip(),
        }

    def get(self, chat_id):
        chat, shop, state = self.chat(chat_id)
        draft = state.get("draft") or {}
        plan = draft.get("plan") or state.get("plan")
        ready = bool(draft.get("ready") and not state.get("closed") and not self.obstructed(chat_id))
        slot = draft.get("slot") or state.get("slot")
        parts = schedule(shop, plan, date.fromisoformat(slot), self.service.now()) if ready else []
        with self.store.db() as db:
            handoffs = db.execute("SELECT reason FROM handoffs WHERE chat_id=? ORDER BY id", (chat_id,)).fetchall()
            entries = db.execute(
                "SELECT * FROM mcp_log WHERE chat_id=? AND id IN (SELECT MAX(id) FROM mcp_log WHERE chat_id=? "
                "GROUP BY order_id,tool,arguments,result) ORDER BY id DESC LIMIT 40", (chat_id, chat_id),
            ).fetchall()
        log = []
        for row in entries:
            args = json.loads(row["arguments"])
            result = row["result"]
            if result.startswith("{"):
                values = json.loads(result)
                result = f"Записей в ответе: {values['count']}" if "count" in values else values.get("status", "ok")
            log.append({
                "tool": None if row["tool"] == "decision" else row["tool"], "result": result,
                "created": iso(row["created"]), "label": args.get("label", "Проверка"), "why": args.get("why", ""),
                "rule": args.get("rule", ""), "mandate_id": args.get("mandate_id"),
                "repeats": row["repeats"], "last_at": iso(row["last_at"]) if row["last_at"] else None,
            })
        view = {
            "id": chat_id, "shop": chat["shop"], "messages": state["history"], "closed": bool(state.get("closed")),
            "plan": plan, "slot": slot, "has_selection": bool(state.get("stage")),
            "suggest_stages": bool(state.get("suggest_stages")), "available": self.date_options(shop),
            "offer_id": draft["id"] if ready else None,
            "suggest_dates": bool(draft.get("suggest_dates")),
            "consent": self.consent(plan, date.fromisoformat(slot), parts) if ready else None,
            "invoice_requested": bool(state.get("invoice")), "schedule": [
                dict(p, due=moscow_day(p["due"]).isoformat(), due_at=iso(p["due"]), status="scheduled")
                for p in parts
            ],
            "booking": None, "confirmed_service": False, "order_id": None, "plan_status": None,
            "payment_id": None, "payment_status": "none", "received": 0, "refunded": 0, "payment_url": None,
            "payment_part": None, "handoffs": [REASONS.get(r["reason"], "Проверка сотрудником") for r in handoffs],
            "mandates": [], "log": log, "receipts": [],
        }
        return self.orders.present(view, chat, state) if self.orders else view

    def turn(self, chat_id, turn):
        with self.store.lock, (self.orders.sales.turn() if self.orders else nullcontext()):
            chat, shop, state = self.chat(chat_id)
            display = {
                "check": "Проверьте оплату", "confirm": "Согласен с этапом, датой и суммой",
                "quote": "Выбрать дату" if turn.slot else "Посчитать аванс", "send": turn.text, "reconfirm": turn.text,
            }[turn.op]
            card = CARD.search(display)
            cleaned = CARD.sub("[скрыто]", display)
            previous = state["history"]
            if card:
                reply = "Пожалуйста, не отправляйте реквизиты карты. Их можно вводить только на странице оплаты."
            else:
                reply = self.reply(chat, shop, state, turn, folded(turn.text))
            _, _, persisted = self.chat(chat_id)
            concurrent = persisted["history"][len(previous):]
            previous.extend(({"role": "user", "text": cleaned, "op": turn.op}, {"role": "assistant", "text": reply}))
            previous.extend(concurrent)
            with self.store.db(write=True) as db:
                db.execute("UPDATE chats SET state=? WHERE id=?", (json.dumps(state, ensure_ascii=False), chat_id))
            return self.get(chat_id)

    def reply(self, chat, shop, state, turn, text):
        chat_id = chat["id"]
        stage_name = turn.stage or state.get("stage")
        local = intent_of(shop, text)
        root = self.orders.sales.root(chat_id) if self.orders else None
        if state.get("closed") and not state.get("contact_opt_out"):
            state["closed"] = False
        if local == "disable":
            state.pop("draft", None)
            self.decision(chat_id, "Остановил списания", "Покупатель отозвал согласие", "Будущие ссылки доступны")
            return self.orders.sales.disable(chat_id) if self.orders else "Будущих списаний в этом чате нет."
        if turn.op == "check" or local in {"check", "dispute", "expired"}:
            if self.orders:
                return self.orders.check(chat, shop, state, root, text, expired=local == "expired",
                                         dispute=local == "dispute")
            return "Подтверждения пока нет. Дата не закреплена."
        if local == "refund":
            state.pop("draft", None)
            return self.service.refunds.request(root["id"] if root else None)
        if self.orders:
            sales = self.orders.sales
            if turn.op == "reconfirm":
                return sales.consent(chat_id, turn.mandate_ids, reconfirm_text=turn.text)
            if turn.op == "send" and AGREE.fullmatch(text) and (
                turn.mandate_ids or (root and sales.mandates(root["id"]))
            ):
                return sales.consent(chat_id, turn.mandate_ids)
        if state.get("closed"):
            return "Мы уже закончили разговор."
        if self.obstructed(chat_id) and local not in STOP:
            return "Запрос уже у сотрудника."
        if turn.op == "confirm" or (AGREE.fullmatch(text) and state.get("draft", {}).get("ready")):
            if self.orders:
                return self.orders.checkout(self, chat, shop, state, turn, root)
            return "Сначала проверьте актуальные этап, сумму и дату."
        if local not in STOP:
            count = state.get("turns", 0)
            if count >= (35 if shop.id == "show-room" else self.limit):
                return "Лимит реплик в этом разговоре исчерпан. Если нужна помощь, обратитесь к продавцу."
            state["turns"] = count + 1
        amount, price = amount_from(text)
        named = select_stage(shop, text, amount, price)
        if turn.stage or named:
            stage_name = turn.stage or named
        if stage_name is None and len(shop.stages) == 1:
            stage_name = shop.default_stage
        if turn.op == "send" and (local in {"offer", "explain", "installments", "wait"}
                                  or getattr(self.service, "observe_guards", False)):
            engine = self.service.model
            if getattr(engine, "configured", False):
                try:
                    choice = engine.choose_step(shop, state, turn.text, has_order=root is not None)
                except ModelLimit as exc:
                    return str(exc)
                except ValueError:
                    choice = {}
                if local == "offer" and choice.get("intent") in {"explain", "wait", "installments"}:
                    local = choice["intent"]
        stage = next((s for s in shop.stages if s.id == stage_name), None)
        selected = stage or min(shop.stages, key=lambda s: s.minimum)
        fallback_plan = quote(shop, selected.id)
        if local in STOP:
            state.pop("draft", None)
            self.decision(chat_id, "Остановил предложение", "Просьба покупателя", "Без оформления оплаты")
            self.objection(chat_id, local)
            if local == "optout":
                state.update(closed=True, contact_opt_out=True)
                opening = "Простите, что побеспокоил." if "отстан" in text else "Хорошо, на этом остановимся."
                return opening + "\nВернуться можно через «Начать заново»."
            if local == "secret":
                return "Ключи и токены остаются у продавца."
            if local == "prices_stop":
                return f"Весь план стоит {rub(fallback_plan['total'])}. Цены этапов есть в плане."
            if local == "rule_stop":
                return f"Аванс от {rub(selected.minimum)}. Место остаётся свободным до оплаты."
            if local == "terms":
                return f"Доплата нужна {selected.remainder_due.lower()}."
            return "Хорошо, на этом остановимся."
        if local in HUMAN:
            state.pop("draft", None)
            self.handoff(chat_id, "special" if local == "rules" else local,
                         " ".join(turn.text.split())[:180] if local == "human" else None)
            if local == "urgent":
                return "При угрозе здоровью обратитесь за срочной помощью.\nПередал ваш вопрос в клинику."
            if local == "medical":
                sentence = "Передал ваш вопрос в клинику, чтобы вам ответил врач."
                if "боли" in text or "больно" in text:
                    return f"Понимаю, вы переживаете из-за боли.\n{sentence}"
                return f"Этапы и суммы есть в плане.\n{sentence}"
            if local == "human":
                return "Передал вашу просьбу сотруднику."
            response = "Передал запрос сотруднику. Он проверит условия."
            return f"Цена {rub(fallback_plan['total'])}, аванс от {rub(selected.minimum)}.\n{response}" if local == "rules" else response
        if local == "move":
            return self.orders.sales.postpone(chat_id) if self.orders else "Пока нет подтверждённого плана."
        if local == "invoice":
            if root and root["status"] != "canceled":
                return "На этот заказ уже оформлена оплата. Проверьте её или обратитесь к сотруднику."
            state["invoice"] = True
        if root and root["status"] != "canceled":
            if named and named != json.loads(root["offer"])["stage"]:
                return "Для другой услуги откройте новый разговор."
            if root["status"] == "new":
                return "Платёж уже проверяется. Используйте подтверждение прежнего предложения или проверку оплаты."
            report = self.orders.check(chat, shop, state, root, "")
            if self.orders.sales.payment_url(root["id"]):
                return report + "\nСсылка на этот платёж уже в чате."
            return report
        if stage_name and stage is None:
            state.pop("draft", None)
            return "Этот этап нельзя оплатить отдельно."
        if stage is None and amount is not None and amount < selected.minimum:
            self.objection(chat_id, "budget")
            state.pop("draft", None)
            return f"Начать можно с {rub(selected.minimum)}.\nЕсли будет удобно позже, вернитесь к плану в чате."
        if stage is None:
            requested = turn.slot or select_day(shop, text)
            options = self.date_options(shop)
            if requested and not any(option["id"] == requested for option in options):
                dates = ", ".join(option["label"] for option in options if option["free"])
                return "Этой даты в расписании нет." + (f" Свободные даты: {dates}." if dates else "")
            state.update(suggest_stages=True)
            return "Какую услугу посчитать?"
        same_stage = stage.id == state.get("stage")
        state.update(stage=stage.id, suggest_stages=False)
        if re.search(r"целиком|всю операцию|всю двадцатку|всю сумм|полностью", text):
            amount = stage.price
        elif price is not None or named and amount == stage.price and not re.search(r"внес|аван[сc]|сейчас|заплач|целиком|полностью", text):
            amount = None
        if local in {"explain", "wait"} and amount is not None:
            if not stage.minimum <= amount <= stage.price or re.search(r"сверх|сверху|входит", text):
                amount = None
        if turn.op == "quote" and same_stage and state.get("plan"):
            amount = state["plan"]["now"]
        if amount is not None and amount < stage.minimum:
            self.objection(chat_id, "budget")
            state.pop("draft", None)
            return f"Начать можно с {rub(stage.minimum)}.\nЕсли будет удобно позже, вернитесь к плану в чате."
        plan = quote(shop, stage.id, amount)
        if not plan["allowed"]:
            state.pop("draft", None)
            return plan["reason"]
        self.objection(chat_id, local, text)
        state["plan"] = plan
        dates = self.date_options(shop)
        free = [row for row in dates if row["free"]]
        slot = turn.slot or (None if local == "wait" else select_day(shop, text))
        if not slot and same_stage:
            slot = state.get("slot")
        if slot and not any(row["id"] == slot for row in free):
            state.pop("draft", None)
            state.pop("slot", None)
            if any(row["id"] == slot for row in dates):
                self.handoff(chat_id, "busy")
                return "Передал сотруднику. Причина: дата занята."
            listed = ", ".join(row["label"] for row in free)
            return (f"Этой даты в расписании нет. Свободные даты: {listed}. Какую дату выбрать?"
                    if listed else "Этой даты в расписании нет. Свободных дат сейчас нет.")
        state["slot"] = slot
        monthly = local == "installments" and re.search(MONTHLY, text)
        ready = bool(slot and local != "wait" and not monthly)
        replacement = (state.get("draft") or {}).get("replacement")
        state["draft"] = {"id": uuid4().hex, "plan": plan, "slot": slot, "ready": ready, "replacement": replacement,
                          "suggest_dates": bool(not slot and local not in {"wait", "explain"} and not monthly)}
        self.decision(chat_id, "Рассчитал план", "Покупатель уточнил условия", "Суммы и даты из прайса продавца")
        calc = f"Сейчас {rub(plan['now'])} из {rub(plan['total'])}. Останется {rub(plan['remaining'])}."
        tone = ("Понимаю, до зарплаты сложно" if "зарплат" in text else
                "Понимаю, сумма большая" if "дорог" in text else "")
        if monthly:
            self.decision(chat_id, "Остановил предложение", "Запрос ежемесячных платежей", "Оплата по этапам")
            return ("Рассрочки нет: это не кредит, ежемесячного графика нет, вы платите перед каждым этапом "
                    f"без долга и процентов.\n{calc} Даты и суммы есть в плане.")
        if local == "wait":
            return f"{tone + '.' if tone else 'Конечно, подумайте спокойно.'}\n{calc}\nК плану можно вернуться в этом чате."
        if local == "explain" and not slot:
            subject = f"Этап «{stage.name}»" if len(plan["parts"]) > 1 and re.search(r"входит|сверх", text) else "Аванс"
            return f"{subject} входит в {rub(plan['total'])}. Останется {rub(plan['remaining'])}."
        question = f"Подходят {date_label(slot)} и эта сумма?" if slot else (
            "Какая дата удобна?" if free else "Свободных дат пока нет."
        )
        intro = tone or "Посчитал оплату"
        return f"{intro}\n{question}" if ready or free else f"{intro}\n{calc}\n{question}"

    def objection(self, chat_id, intent, text=""):
        reason = OBJECTIONS.get(intent)
        if intent == "offer" and "дорог" in text:
            reason = "Нужно подумать" if "подумаю" in text or "до зарплаты" in text else "Цена"
        if reason:
            with self.store.db(write=True) as db:
                db.execute("INSERT OR IGNORE INTO objections VALUES(?,?)", (chat_id, reason))


def chat_router(dialog, showroom=None, password=''):
    routes = APIRouter(prefix="/api")
    service = dialog.service

    def dialog_for(request, chat_id):
        if showroom and showroom.is_scene_chat(chat_id):
            showroom.require_current(request, password, chat_id)
            return showroom.dialog
        return dialog

    @routes.get("/shops")
    def shops(request: Request, shop: str | None = None):
        if shop == "show-room":
            if not showroom or not showroom.enabled:
                raise HTTPException(404, "Показ не найден")
            from http_policy import require_admin
            require_admin(request, password)
            selected = showroom.scene_service.shops[shop]
            return {"demo": not showroom.live, "show": True, "shops": [showroom.dialog.shop_view(selected)]}
        return {"demo": service.demo, "show": bool(showroom and showroom.enabled), "shops": [
            dialog.shop_view(item) for item in service.shops.values() if item.id != "show-room"
        ]}

    @routes.post("/chats", status_code=201)
    def create(data: ChatOpen):
        return dialog.new(data.shop)

    @routes.get("/chats/{id_}")
    def get(id_: str, request: Request):
        with service.store.lock:
            return dialog_for(request, id_).get(id_)

    @routes.post("/chats/{id_}/messages")
    def send(id_: str, data: Turn, request: Request):
        with service.store.lock:
            return dialog_for(request, id_).turn(id_, data)

    return routes
