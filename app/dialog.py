import json
import re
import time
from contextlib import nullcontext
from datetime import date, timedelta
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent import SELLER_AUDIT_PREFIX, Agent, journal_story, unsafe_money_request
from service import add_months, iso, moscow_day, quote, rub, schedule
from treatment import (
    DEMO_EMAIL, EMAIL, PHONE, PLAN_CODE, PlanDraft, demo_payment_note, discounted_total, issue_plan, next_day,
    offer_message, plan_view, treatment_quote,
)

MONTH_NAMES = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
               "сентября", "октября", "ноября", "декабря")
MONTHLY = r"ежемесяч|помесяч|по месяц|в месяц|каждый месяц|monthly|(?:per|every) month"
CARD = re.compile(r"(?<!\d)(?:[0-9][ -]?){12,18}[0-9](?!\d)")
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
CONSULT = "Записаться на консультацию"
DOCTOR = "Вопрос врачу"
FULL = "Оплатить всё сразу"
LATER = "Пока думаю"
ACCEPT_OFFER = "Принять предложение"
STAGES = "По этапам"
PAY_BY_LINK = "Буду платить по ссылке"
REPLACEMENT = "Подготовить новую ссылку"
BUTTON_TEXT = {CONSULT, DOCTOR, FULL, LATER, ACCEPT_OFFER, STAGES, REPLACEMENT, PAY_BY_LINK,
               "Перенесите списание", "Посчитайте оплату", "да", "стоп", "Хочу отменить план", "Пришлите счёт"}


def actions(*labels):
    return [{"text": label, "value": label} for label in labels]


def treatment_followup(issued):
    patient = issued["patient"].split()[0]
    visit = f"у доктора {issued['doctor']}" if issued["doctor"] else "в клинике"
    message = (f"{patient}, здравствуйте. Как прошла консультация {visit}? "
               f"Напомню: {issued['service']}, {rub(issued['total'])}, "
               f"начать можно с {rub(issued['advance'])}. Что решили?")
    return message, actions("Буду лечиться", "Дорого", DOCTOR, LATER)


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
    start: str | None = Field(default=None, pattern=PLAN_CODE)
    public_demo: bool = False


class Turn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    op: Literal["send", "action", "quote", "confirm", "check", "reconfirm"] = "send"
    text: str = Field(default="", max_length=1200)
    stage: str | None = Field(default=None, max_length=80)
    slot: str | None = Field(default=None, max_length=20)
    offer_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    mode: Literal["auto", "link", "invoice"] | None = None
    email: str | None = Field(default=None, max_length=254, pattern=EMAIL)
    phone: str | None = Field(default=None, pattern=PHONE)
    mandate_ids: list[Annotated[int, Field(strict=True, gt=0)]] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def required_fields(self):
        if self.op in {"send", "action", "reconfirm"} and not self.text:
            raise ValueError("Введите сообщение")
        if self.phone and self.op != "confirm":
            raise ValueError("Телефон нужен при подтверждении расчёта")
        if self.op == "confirm" and (not self.offer_id or not self.mode or bool(self.email) == bool(self.phone)):
            raise ValueError("Подтвердите расчёт, способ оплаты и контакт для чека")
        return self


class Dialog:
    def __init__(self, service, limit):
        self.service = service
        self.store = service.store
        self.limit = limit
        self.orders = None
        self.agent = Agent(service)

    def shop_view(self, shop):
        if shop.demo_minutes and max(shop.slots) <= moscow_day(self.service.now()):
            shop.slots = [moscow_day(self.service.now()) + timedelta(days=i) for i in range(1, 21)]
        return {
            "id": shop.id, "name": shop.name, "kind": shop.kind, "link_minutes": shop.link_minutes,
            "consultation_required": shop.consultation_required,
            "stages": [{"id": s.id, "name": s.name, "price": s.price} for s in shop.stages
                       if not shop.consultation_required or s.id == shop.consultation_stage],
            "slots": [{"id": d.isoformat(), "label": date_label(d)} for d in shop.slots
                      if not shop.consultation_required or shop.consultation_stage],
        }

    def new(self, shop_id, start=None):
        if shop_id not in self.service.shops or shop_id == "show-room":
            raise HTTPException(404, "Клиника не найдена")
        if start:
            return self.open_plan(shop_id, start)
        return self.new_for_shop(shop_id)

    def new_for_shop(self, shop_id, *, training=False):
        chat_id = uuid4().hex
        shop = self.service.shops[shop_id]
        welcome = self.consultation_message(shop) if shop.consultation_required and not training else START
        state = {"history": [{"role": "assistant", "text": welcome}], "turns": 0, "created": time.time()}
        if training:
            state["training"] = True
        with self.store.db(write=True) as db:
            db.execute("INSERT INTO chats VALUES(?,?,?)", (chat_id, shop_id, json.dumps(state, ensure_ascii=False)))
        return self.get(chat_id)

    def consultation_message(self, shop):
        return (f"Здравствуйте! Это {shop.name}. Если врач уже составил вам план лечения, "
                "откройте ссылку из сообщения клиники. Если ещё нет, запишу на консультацию.")

    def public_demo_draft(self, patient="Анна"):
        first = moscow_day(self.service.now()) + timedelta(days=14)
        return PlanDraft(patient=patient, doctor="Смирнов", service="имплантация", total=340_000, advance=20_000,
                          stages=[{"name": "Операция", "date": first, "amount": 100_000},
                                  {"name": "Коронки", "date": add_months(first, 3), "amount": 220_000}],
                          email=DEMO_EMAIL, source="Учебный план")

    def public_demo_plan(self, shop_id, *, patient="Анна", telegram_chat=None):
        if not self.service.public_demo_for(shop_id):
            raise HTTPException(404, "Учебный план недоступен.")
        draft = self.public_demo_draft(patient)
        return issue_plan(self.service, shop_id, draft, telegram_chat=telegram_chat, demo=True)

    def open_plan(self, shop_id, code, chat_id=None, *, telegram_chat=None):
        shop = self.service.shops.get(shop_id)
        telegram = str(telegram_chat) if telegram_chat is not None else None
        invalid = "Ссылка на план уже открыта в другом чате или истекла. Попросите клинику прислать новую."
        if not shop or not re.fullmatch(PLAN_CODE, code):
            raise HTTPException(404, invalid)
        with self.store.lock:
            with self.store.db(write=True) as db:
                row = db.execute("SELECT * FROM treatment_plans WHERE code=? AND shop=?", (code, shop_id)).fetchone()
                now = self.service.now()
                if row is None or now >= row["expires"]:
                    raise HTTPException(404, invalid)
                current = row["chat_id"]
                if current is None and row["telegram_chat"] is not None and row["telegram_chat"] != telegram:
                    raise HTTPException(409, invalid)
                if current is not None:
                    same = row["telegram_chat"] == telegram if telegram is not None else current == chat_id
                    if not same:
                        raise HTTPException(409, invalid)
                else:
                    current = chat_id or uuid4().hex
                    other = db.execute("SELECT shop FROM chats WHERE id=?", (current,)).fetchone()
                    if other and (other["shop"] != shop_id or db.execute(
                        "SELECT 1 FROM treatment_plans WHERE chat_id=? UNION SELECT 1 FROM orders WHERE chat_id=?",
                        (current, current),
                    ).fetchone()):
                        raise HTTPException(409, invalid)
                    issued = plan_view(row, shop, now)
                    opening = self.treatment_opening(issued)
                    state = {"history": [{"role": "assistant", "text": opening}], "turns": 0, "created": time.time()}
                    db.execute("INSERT INTO chats VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state",
                               (current, shop_id, json.dumps(state, ensure_ascii=False)))
                    db.execute("UPDATE treatment_plans SET chat_id=?,telegram_chat=? WHERE code=?", (current, telegram, code))
                    if row["usage_ref"]:
                        db.execute("UPDATE model_usage SET chat_id=? WHERE shop=? AND chat_id=? AND operation='parse_plan'",
                                   (current, shop.id, row["usage_ref"]))
            return self.get(current)

    @staticmethod
    def treatment_opening(issued):
        name = issued["patient"].split()[0]
        doctor = issued["doctor"]
        intro = (f"После консультации доктор {doctor} составил вам план лечения" if doctor else
                 "Клиника составила вам план оплаты")
        amounts = [f"{rub(issued['advance'])} сегодня"]
        amounts.extend(f"{rub(part['amount'])} до этапа «{part['name']}» {date_label(part['date'])}"
                       for part in issued["stages"] if part["amount"])
        return (f"{name}, здравствуйте. {intro}: {issued['service']}, {rub(issued['total'])}. "
                f"Можно платить по этапам: {', '.join(amounts)}.")

    def seed_plan(self, shop_id, *, chat_id=None, slot=None, legacy=False):
        shop = self.service.shops[shop_id]
        stage = next(item for item in shop.stages if item.id == shop.default_stage)
        today = moscow_day(self.service.now())
        first = date.fromisoformat(slot) if isinstance(slot, str) else slot
        if first is None:
            first = next((day for day in sorted(shop.slots) if day > today + timedelta(days=shop.lead_days)),
                         today + timedelta(days=shop.lead_days + 7))
        draft = PlanDraft(patient="Анна Соколова", doctor="Смирнов", service="имплантация" if shop.consultation_required
                          or shop_id == "show-room" else stage.name, total=quote(shop, stage.id)["total"],
                          stages=[{"name": stage.name, "date": first}, *(
                              {"name": part.name, "date": add_months(first, part.months)} for part in stage.later
                          )])
        draft.source = (f"Анне Соколовой {draft.service} {rub(draft.total)}, "
                        + ", ".join(f"{item.name.lower()} {date_label(item.date.isoformat())}" for item in draft.stages)
                        + ", врач Смирнов")
        issued = issue_plan(self.service, shop_id, draft)
        view = self.open_plan(shop_id, issued["code"], chat_id)
        if legacy:
            with self.store.db(write=True) as db:
                db.execute("UPDATE chats SET state=json_set(state,'$.training',1) WHERE id=?", (view["id"],))
        self.decision(view["id"], "Разобрала план из строки администратора", "Учебный пример разбора",
                      "Поля и суммы подтверждены администратором")
        return self.get(view["id"])

    def chat(self, chat_id):
        if chat_id.startswith(SELLER_AUDIT_PREFIX):
            raise HTTPException(404, "Разговор не найден")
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
            treatment = db.execute("SELECT * FROM treatment_plans WHERE chat_id=?", (chat_id,)).fetchone()
            handoffs = db.execute("SELECT reason FROM handoffs WHERE chat_id=? ORDER BY id", (chat_id,)).fetchall()
            entries = db.execute(
                "SELECT * FROM mcp_log WHERE chat_id=? AND id IN (SELECT MAX(id) FROM mcp_log WHERE chat_id=? "
                "GROUP BY order_id,tool,arguments,result) ORDER BY id DESC LIMIT 40", (chat_id, chat_id),
            ).fetchall()
        log = []
        for row in entries:
            args = json.loads(row["arguments"])
            result = row["result"]
            values = {}
            if result.startswith("{"):
                values = json.loads(result)
                result = f"Записей в ответе: {values['count']}" if "count" in values else values.get("status", "ok")
            log.append({
                "tool": None if row["tool"] == "decision" else row["tool"], "result": result,
                "created": iso(row["created"]), "label": args.get("label", "Проверка"), "why": args.get("why", ""),
                "rule": args.get("rule", ""), "mandate_id": args.get("mandate_id"),
                "repeats": row["repeats"], "last_at": iso(row["last_at"]) if row["last_at"] else None,
                **journal_story(args, values),
            })
        view = {
            "id": chat_id, "shop": chat["shop"], "messages": state["history"], "closed": bool(state.get("closed")),
            "plan": plan, "slot": slot, "has_selection": bool(state.get("stage")),
            "suggest_stages": bool(state.get("suggest_stages")),
            "available": self.date_options(shop) if not shop.consultation_required or state.get("training") or
                         (not treatment and shop.consultation_stage) else [],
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
        view = self.orders.present(view, chat, state) if self.orders else view
        if treatment:
            effective_order = view["order_id"] and (view["payment_status"] != "canceled" or view["received"])
            quoted = view["plan"] if effective_order else None
            info = plan_view(treatment, shop, self.service.now(), order_offer=quoted)
            view["issued_plan"] = info
            if info.get("demo") and view["payment_url"]:
                view["payment_note"] = demo_payment_note(self.service.demo)
            stale = not quoted and view["plan"] and view["plan"]["total"] != info["total"]
            if stale:
                view.update(offer_id=None, consent=None, schedule=[])
            if (not view["plan"] or stale) and not state.get("training"):
                view["plan"] = treatment_quote(self.service, chat_id, shop)
                view["slot"] = info["stages"][0]["date"]
            if not effective_order and not view["closed"] and not self.obstructed(chat_id) and not state.get("training"):
                default = actions(f"Начать с {rub(info['advance'])}", DOCTOR, FULL)
                offered = state.get("treatment_actions")
                if offered == actions(ACCEPT_OFFER) and self.service.now() > (info["offer_until"] or 0):
                    offered = default
                view["actions"] = offered if offered is not None else default
        elif (shop.consultation_required and not view["plan"] and not state.get("training")
              and not view["closed"] and not self.obstructed(chat_id)):
            view["actions"] = actions(CONSULT, *("Оплатить консультацию",) if shop.consultation_stage else ())
        return view

    def followup(self, chat_id=None, *, force=False):
        now = self.service.now()
        with self.store.lock, self.store.db(write=True) as db:
            rows = db.execute(
                "SELECT p.*,c.state FROM treatment_plans p JOIN chats c ON c.id=p.chat_id "
                "WHERE p.stopped=0 AND (? IS NULL OR p.chat_id=?) "
                "AND (? OR EXISTS(SELECT 1 FROM buyer_tg_chats t WHERE t.chat_id=p.chat_id)) "
                "AND NOT EXISTS(SELECT 1 FROM orders o WHERE o.chat_id=p.chat_id AND (o.verified_at IS NOT NULL "
                "OR o.status NOT IN ('canceled','stopped'))) "
                "AND NOT EXISTS(SELECT 1 FROM handoffs h WHERE h.chat_id=p.chat_id AND h.reason IN ('human','medical','urgent'))",
                (chat_id, chat_id, bool(force and chat_id)),
            ).fetchall()
            for row in rows:
                shop = self.service.shops.get(row["shop"])
                if shop is None:
                    continue
                state = json.loads(row["state"])
                if state.get("contact_opt_out"):
                    continue
                draft = json.loads(row["draft"])
                first = row["follow_sent"] is None and row["offer_at"] is None
                if first and (force or now >= row["follow_at"]):
                    message, choices = treatment_followup(plan_view(row, shop, now))
                    db.execute("UPDATE treatment_plans SET follow_sent=?,offer_at=? WHERE code=?",
                               (now, next_day(now, shop.followup_hour), row["code"]))
                elif row["offer_sent"] is None and row["offer_at"] is not None and (force or now >= row["offer_at"]):
                    rule = shop.followup_offer
                    eligible = rule.kind != "discount" or quote(shop, shop.default_stage, treatment=dict(
                        draft, total=discounted_total(draft["total"], rule.percent),
                    ))["allowed"]
                    if rule.kind == "none" or not eligible:
                        db.execute("UPDATE treatment_plans SET stopped=1 WHERE code=?", (row["code"],))
                        continue
                    until = now + rule.days * 86400
                    message = offer_message(rule, draft["total"], until)
                    choices = actions(ACCEPT_OFFER)
                    db.execute("UPDATE treatment_plans SET offer_sent=?,offer_until=?,offer_rule=? WHERE code=?",
                               (now, until, rule.model_dump_json(), row["code"]))
                else:
                    continue
                state["treatment_actions"] = choices
                state["history"].append({"role": "assistant", "text": message, "event": "treatment", "actions": choices})
                db.execute("UPDATE chats SET state=? WHERE id=?", (json.dumps(state, ensure_ascii=False), row["chat_id"]))

    def turn(self, chat_id, turn, *, button=False):
        with self.store.lock, (self.orders.sales.turn() if self.orders else nullcontext()):
            chat, shop, state = self.chat(chat_id)
            if turn.op == "action":
                button = turn.text in BUTTON_TEXT or any(
                    turn.text == item["value"] for item in self.get(chat_id).get("actions", [])
                )
                turn = turn.model_copy(update={"op": "send"})
            display = {
                "check": "Проверьте оплату", "confirm": "Согласен с этапом, датой и суммой",
                "quote": "Выбрать дату" if turn.slot else "Посчитать аванс", "send": turn.text, "reconfirm": turn.text,
            }[turn.op]
            if button and turn.op == "quote" and turn.text:
                display = turn.text
            card = CARD.search(display)
            cleaned = CARD.sub("[скрыто]", display)
            previous = state["history"]
            if card:
                reply = "Пожалуйста, не отправляйте реквизиты карты. Их можно вводить только на странице оплаты."
            else:
                reply = self.reply(chat, shop, state, turn, folded(turn.text), button=button)
            _, _, persisted = self.chat(chat_id)
            concurrent = persisted["history"][len(previous):]
            previous.extend(({"role": "user", "text": cleaned, "op": turn.op}, {"role": "assistant", "text": reply}))
            previous.extend(concurrent)
            with self.store.db(write=True) as db:
                db.execute("UPDATE chats SET state=? WHERE id=?", (json.dumps(state, ensure_ascii=False), chat_id))
            return self.get(chat_id)

    def reply(self, chat, shop, state, turn, text, *, button=False):
        chat_id = chat["id"]
        stage_name = turn.stage or state.get("stage")
        root = self.orders.sales.root(chat_id) if self.orders else None
        if button and turn.text == PAY_BY_LINK and self.orders:
            return self.orders.sales.disable(chat_id)
        with self.store.db() as db:
            treatment = db.execute("SELECT * FROM treatment_plans WHERE chat_id=?", (chat_id,)).fetchone()
        issued = treatment is not None and not state.get("training")
        unconditional = next((name for name, pattern in STEPS if name in {"disable", "optout"}
                              and re.search(pattern, text)), None)
        rule_intent = unconditional or intent_of(shop, text)
        hint = rule_intent
        if re.search(r"входит|остат(?:ок|ке)|потом сколько", text) and hint in {"offer", "installments", "wait"}:
            hint = "explain"
        if hint == "offer" and not root and not issued and select_day(shop, text):
            hint = "dates"
        if re.search(r"платил|отклонил|резанул", text) and root and hint == "offer":
            hint = "check"
        if re.search(r"коронки.*обязательн|не больно|навсегда|анестези", text) and shop.regulated_plan:
            hint = "medical"
        rule_hint = {"intent": hint, "confidence": "низкая" if hint == "offer" else "средняя"}
        choice = None
        engine = getattr(self.service, "model", None)
        if (turn.op == "send" and not button and not unconditional
                and getattr(engine, "configured", False) and hasattr(engine, "agent_tool") and self.orders):
            choice = self.agent.choose(engine, self.orders.sales, shop, chat_id, state, turn.text, root,
                                       treatment if issued else None, rule_hint)
        local = rule_intent
        if (choice is None and turn.op == "send" and not button
                and not unconditional and getattr(engine, "configured", False)):
            try:
                fallback = engine.choose_step(shop, state, turn.text, has_order=root is not None,
                                              chat_id=chat_id, timeout=5)
            except ValueError:
                fallback = {}
            if local == "offer" and fallback.get("intent") in {"explain", "wait", "installments", "medical", "human"}:
                local = fallback["intent"]
        if choice:
            if choice.answer is not None:
                if "Можно оформить новую ссылку." in choice.answer and issued:
                    state["treatment_actions"] = actions(REPLACEMENT)
                return choice.answer
            local = "decline" if choice.intent == "stop" else choice.intent
            stage_name = turn.stage or choice.stage or stage_name
        if turn.op == "send" and not unconditional and unsafe_money_request(text):
            self.decision(chat_id, "Остановлено правилом", "Запрос изменения суммы", "Суммы задаёт клиника")
            if local == "rules" and not issued:
                minimum = min(shop.stages, key=lambda item: item.minimum)
                plan = quote(shop, minimum.id)
                self.handoff(chat_id, "special")
                state.pop("draft", None)
                return (f"Цена {rub(plan['total'])}, аванс от {rub(plan['now'])}. "
                        "Суммы задаёт клиника. Передал запрос сотруднику.")
            return ("Размер скидки задаёт клиника. Увеличить её в чате нельзя." if "скидк" in text
                    else "Сумму и получателя меняет только клиника.")
        if issued and local in {"disable", "optout"}:
            with self.store.db(write=True) as db:
                db.execute("UPDATE treatment_plans SET stopped=1,offer_at=NULL WHERE chat_id=?", (chat_id,))
            state.update(closed=True, contact_opt_out=True, treatment_actions=[])
            state.pop("draft", None)
            self.objection(chat_id, "optout")
            return self.orders.sales.disable(chat_id) if root and self.orders else "Хорошо, больше писать не будем."
        if shop.consultation_required and not issued and not root and not state.get("training"):
            paid_consultation = shop.consultation_stage and (
                "оплатить консультацию" in text or state.get("stage") == shop.consultation_stage
                and (turn.op in {"quote", "confirm"} or AGREE.fullmatch(text) or select_day(shop, text))
                or turn.op == "quote" and turn.stage == shop.consultation_stage
            )
            if not paid_consultation:
                return self.consultation_reply(chat_id, shop, state, text, local)
            turn = turn.model_copy(update={"stage": shop.consultation_stage})
            stage_name = shop.consultation_stage
        if state.get("closed") and not state.get("contact_opt_out"):
            state["closed"] = False
        if local == "disable":
            state.pop("draft", None)
            self.decision(chat_id, "Остановил списания", "Пациент отозвал согласие", "Будущие ссылки доступны")
            return self.orders.sales.disable(chat_id) if self.orders else "Будущих списаний в этом чате нет."
        if button and turn.text == REPLACEMENT and self.orders:
            state.pop("treatment_actions", None)
            return self.orders.check(chat, shop, state, root, "", expired=True)
        if turn.op == "check" or local in {"check", "dispute", "expired"}:
            if self.orders:
                return self.orders.check(chat, shop, state, root, text, expired=local == "expired",
                                         dispute=local == "dispute")
            return "Подтверждения пока нет. Дата не закреплена."
        if local == "refund":
            state.pop("draft", None)
            if choice and rule_intent != "refund":
                if issued:
                    state["treatment_actions"] = actions("Хочу отменить план")
                return "Уточните, хотите ли вы отменить лечение и запросить возврат."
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
                return "Лимит реплик в этом разговоре исчерпан. Если нужна помощь, обратитесь в клинику."
            state["turns"] = count + 1
        if issued:
            return self.treatment_reply(chat, shop, state, turn, text, local, treatment, root,
                                        contact_checkout=button and turn.op == "quote" and text.startswith("начать с "))
        amount, price = amount_from(text)
        named = select_stage(shop, text, amount, price)
        if turn.stage or named:
            stage_name = turn.stage or named
        if stage_name is None and len(shop.stages) == 1:
            stage_name = shop.default_stage
        stage = next((s for s in shop.stages if s.id == stage_name), None)
        selected = stage or min(shop.stages, key=lambda s: s.minimum)
        fallback_plan = quote(shop, selected.id)
        if local in STOP:
            state.pop("draft", None)
            self.decision(chat_id, "Остановил предложение", "Просьба пациента", "Без оформления оплаты")
            self.objection(chat_id, local)
            if local == "optout":
                state.update(closed=True, contact_opt_out=True)
                opening = "Простите, что побеспокоил." if "отстан" in text else "Хорошо, на этом остановимся."
                return opening + "\nВернуться можно через «Начать заново»."
            if local == "secret":
                return "Ключи и токены остаются у клиники."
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
            if root or select_day(shop, text) is None:
                return self.orders.sales.postpone(chat_id) if self.orders else "Пока нет подтверждённого плана."
            local = "dates"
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
        self.decision(chat_id, "Рассчитал план", "Пациент уточнил условия", "Суммы и даты из прайса клиники")
        calc = f"Сейчас {rub(plan['now'])} из {rub(plan['total'])}. Останется {rub(plan['remaining'])}."
        tone = ("Понимаю, до зарплаты сложно" if "зарплат" in text else
                "Понимаю, сумма большая" if "дорог" in text else "")
        if monthly:
            self.decision(chat_id, "Остановил предложение", "Запрос ежемесячных платежей", "Оплата по этапам")
            return (f"Оплата по этапам без ежемесячного графика. Платёж нужен перед каждым этапом.\n{calc} "
                    "Даты и суммы есть в плане.")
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

    def consultation_reply(self, chat_id, shop, state, text, local):
        if local in {"disable", "optout"}:
            state.update(closed=True, contact_opt_out=True)
            return "Хорошо, больше писать не будем."
        if self.obstructed(chat_id):
            return "Запрос уже у сотрудника."
        if text == folded(CONSULT) or local in {"human", "medical", "urgent"}:
            self.handoff(chat_id, "human" if text == folded(CONSULT) else local)
            if local == "urgent":
                return "При угрозе здоровью обратитесь за срочной помощью. Передал ваш вопрос в клинику."
            return "Передал запрос сотруднику. Клиника свяжется с вами."
        if local in {"offer", "prices_stop", "installments", "rule_stop", "special"} or "имплантац" in text:
            limits = shop.consultation_price_range
            estimate = f"По прайсу ориентир от {rub(limits[0])} до {rub(limits[1])}. " if limits else ""
            return estimate + "Точную сумму назовёт врач после консультации."
        return self.consultation_message(shop)

    def treatment_reply(self, chat, shop, state, turn, text, local, issued, root, *, contact_checkout=False):
        chat_id = chat["id"]
        now = self.service.now()
        if (turn.op == "send" or contact_checkout) and issued["follow_sent"] is not None and issued["offer_sent"] is None:
            with self.store.db(write=True) as db:
                db.execute("UPDATE treatment_plans SET offer_at=NULL WHERE chat_id=?", (chat_id,))
        if root and root["status"] != "canceled":
            if local == "move":
                return self.orders.sales.postpone(chat_id)
            if local not in {"medical", "urgent", "human"} and "вопрос врачу" not in text and "перенес" not in text:
                return self.orders.check(chat, shop, state, root, "")
        if state.pop("treatment_reason", False):
            reason = " ".join(turn.text.split())[:180]
            if reason:
                with self.store.db(write=True) as db:
                    db.execute("INSERT OR IGNORE INTO objections VALUES(?,?)", (chat_id, reason))
            self.queue_treatment_offer(chat_id, shop, issued, now)
            return "Спасибо, передам ваш ответ клинике."
        if text == folded(ACCEPT_OFFER):
            if issued["offer_sent"] is None or now > issued["offer_until"]:
                return "Срок предложения истёк. Уточнить условия можно в клинике."
            if issued["accepted"] is None:
                with self.store.db(write=True) as db:
                    db.execute("UPDATE treatment_plans SET accepted=? WHERE chat_id=?", (now, chat_id))
                state.pop("draft", None)
                state.pop("plan", None)
            state.pop("treatment_actions", None)
            current = treatment_quote(self.service, chat_id, shop)
            return f"Предложение принято. Сумма плана {rub(current['total'])}. Начать можно с {rub(current['now'])}."
        if local in {"medical", "urgent", "human"} or "вопрос врачу" in text or re.search(
            r"перен[ео]с|перенести|отложить.{0,30}операц", text
        ):
            self.handoff(chat_id, "urgent" if local == "urgent" else "medical")
            state.pop("draft", None)
            state["treatment_actions"] = []
            if local == "urgent":
                return "При угрозе здоровью обратитесь за срочной помощью. Передал ваш вопрос в клинику."
            return "Передал ваш вопрос в клинику, чтобы вам ответил врач."
        if local in {"secret", "rules", "rule_stop"}:
            return "План и условия оплаты меняет только клиника."
        state.pop("treatment_actions", None)
        info = plan_view(issued, shop, now)
        if "скидк" in text:
            state["treatment_actions"] = actions(ACCEPT_OFFER) if issued["offer_sent"] and not issued["accepted"] and (
                now <= issued["offer_until"]
            ) else actions(DOCTOR)
            return "Размер скидки задаёт клиника. Увеличить её в чате нельзя."
        if local == "decline" or text == folded(LATER) or re.search(
            r"пока не готов|пока не буду|не буду лечиться|отказываюсь|^не сейчас\b", text
        ):
            state.pop("draft", None)
            state["treatment_actions"] = []
            state["treatment_reason"] = True
            self.objection(chat_id, "decline")
            self.queue_treatment_offer(chat_id, shop, issued, now)
            return "Понимаю. Что повлияло на решение?"
        if re.search(r"буду лечиться|^(?:да[, ]+)?(?:надумал[а]?|решил[а]?|согласен|согласна|готов[а]?)\b", text):
            state["treatment_actions"] = actions(STAGES, FULL)
            return "Как вам удобнее оплатить · по этапам или всё сразу?"
        full = local not in {"explain", "budget"} and bool(re.search(r"вс[её] сразу|всю сумму|целиком|полностью", text))
        plan = treatment_quote(self.service, chat_id, shop, info["total"] if full else None)
        if not plan["allowed"]:
            return plan["reason"]
        if local == "explain":
            state.pop("draft", None)
            state["treatment_actions"] = []
            return f"Аванс {rub(plan['now'])} входит в {rub(plan['total'])}. Остаток {rub(plan['remaining'])}."
        if local == "budget":
            state.pop("draft", None)
            self.objection(chat_id, "budget")
            return f"По плану можно начать с {rub(plan['now'])}. К оплате можно вернуться позже."
        state.update(plan=plan, stage=plan["stage"], slot=info["stages"][0]["date"])
        if local in {"wait", "dates", "cancel"} or ("?" in turn.text and "когда" in text):
            state.pop("draft", None)
            state["treatment_actions"] = []
            self.objection(chat_id, local, text)
            stages = ", ".join(f"{date_label(p['date'])} · {p['name']}" for p in info["stages"])
            return (f"Можно вернуться к оплате позже. План лечения на {rub(info['total'])}. "
                    f"Даты по плану: {stages}. Начать можно с {rub(info['advance'])}.")
        if local == "invoice":
            state["invoice"] = True
        state["draft"] = {"id": uuid4().hex, "plan": plan, "slot": state["slot"], "ready": True,
                          "replacement": root["id"] if root else None}
        self.objection(chat_id, local, text)
        if contact_checkout:
            return "Телефон получен для чека. Готовлю ссылку."
        if local == "invoice":
            return f"Могу выставить работодателю счёт на {rub(plan['now'])}. Проверьте сумму и подтвердите."
        return (f"Можно начать с {rub(plan['now'])}. Остаток по этапам {rub(plan['remaining'])}. "
                "Выберите способ оплаты." if not full else
                f"Весь план · {rub(plan['total'])}. Выберите способ оплаты.")

    def queue_treatment_offer(self, chat_id, shop, issued, now):
        if issued["offer_sent"] is None and shop.followup_offer.kind != "none":
            with self.store.db(write=True) as db:
                db.execute("UPDATE treatment_plans SET offer_at=? WHERE chat_id=?",
                           (issued["offer_at"] or next_day(now, shop.followup_hour), chat_id))

    def objection(self, chat_id, intent, text=""):
        reason = OBJECTIONS.get(intent)
        if intent == "offer" and ("дорог" in text or "подумаю" in text):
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
        if data.public_demo and not data.start:
            plan = dialog.public_demo_plan(data.shop)
            return dialog.open_plan(data.shop, plan["code"])
        return dialog.new(data.shop, data.start)

    @routes.get("/chats/{id_}")
    def get(id_: str, request: Request):
        with service.store.lock:
            return dialog_for(request, id_).get(id_)

    @routes.post("/chats/{id_}/messages")
    def send(id_: str, data: Turn, request: Request):
        with service.store.lock:
            return dialog_for(request, id_).turn(id_, data)

    @routes.post("/chats/{id_}/check")
    def check(id_: str, request: Request):
        with service.store.lock:
            selected = dialog_for(request, id_)
            view = selected.get(id_)
            if selected.orders and view["payment_url"] and view.get("payment_check_seconds", 0) > 0:
                if showroom and selected is showroom.dialog:
                    showroom.verify(id_)
                else:
                    selected.orders.sales.tick(id_)
                view = selected.get(id_)
            return view

    return routes
