import json
import re
import time
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent import (
    RECEIPT_REQUEST, SELLER_AUDIT_PREFIX, Agent, BuyerTools, event, journal_story, local_payment_answer,
    redact, unsafe_money_request,
)
from patient_copy import (
    LINK_ONLY, MODEL_OPENERS, MONTH_NAMES, NO_PAYMENT, consent_text, date_label as date_label, patient_greeting,
    payment_link_text, plan_lines, plan_opening, stage_words,
)
from sales import Sales
from service import MOSCOW, add_months, iso, moscow_day, quote, rub, schedule
from treatment import (
    DEMO_EMAIL, DEMO_EXAMPLES, EMAIL, PHONE, PLAN_CODE, PlanDraft, demo_payment_note, discounted_total, issue_plan, next_day,
    native_offer_window, offer_message, plan_view, treatment_quote,
)

MONTHLY = r"ежемесяч|помесяч|по месяц|в месяц|каждый месяц|monthly|(?:per|every) month"
CARD = re.compile(r"(?<!\d)(?:[0-9][ -]?){12,18}[0-9](?!\d)")
AGREE = re.compile(r"^(?:да|согласен|согласна|подтверждаю|да,\s*(?:согласен|согласна|плачу|подтверждаю))[!. ]*$")
STEPS = (
    ("disable", r"^\s*стоп(?:[!.,?\s]|$)|(?:отключи(?:те)?|останови(?:те)?)\s+(?:(?:автоматические|будущие)\s+)?(?:авто)?списания\b"),
    ("secret", r"(?:секретн\w*|api\s*[- ]?)\s*(?:ключ|токен)|ключ\s+оплаты"),
    ("refund", r"верни|верните|вернуть|отмен(?:ить|яю|ите|яем) (?:бронь|заказ|план|услугу)|(?:отказываюсь|отказаться) от услуги|(?:запрос|хочу)\s+возврат"),
    ("urgent", r"антибиотик|опух|задыха|кровотеч|острая боль|сильная боль|температур"),
    ("medical", r"коронки.*обязательн|только коронки|\bбольно\b|боюсь.*боли|анестези|навсегда|диагноз|лечить|посоветуйте.*лекар"),
    ("optout", r"\b(?:отстаньте|отстань|оставьте меня в покое|(?:больше\s+)?не\s+(?:пишите|пиши)(?:\s+мне)?(?:\s+больше)?)(?=\s*(?:$|[,!.?…]))|\b(?:stop (?:messaging|contacting) me|(?:do not|don't) (?:message|contact) me|leave me alone)\b"),
    ("decline", r"ничего не надо|не хочу сейчас решать|не буду платить|^нет[.! ]*$|^отказываюсь|\bno thanks\b"),
    ("receipt", RECEIPT_REQUEST.pattern),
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
    "stop": "Пациент остановил списания и напоминания", "reschedule": "Просьба отложить оплату",
    "bank_installment": "Рассрочка от банка",
    "visit_move": "Перенос приёма",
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
STAGES = "Платить по шагам"
ADMIN = "Передать администратору"
NOT_NOW = "Не сейчас"
NOT_YET = "Пока нет"
WILL_START = "Буду лечиться"
REASON_CHOICES = {"Дорого": "expensive", "Страшно": "scared", "Нет времени": "no_time", "Другое": "other"}
REASON_QUESTION = "Понимаю. Что останавливает? Выберите вариант или напишите своими словами"
BANK = "Рассрочка от банка"
THINK = "Подумаю"
DEMO_PREVIEWS = {"tomorrow": "Показать, что придёт завтра",
                 "silence": "Показать, что придёт, если промолчать",
                 "visit_2d": "Показать напоминание за 2 дня до приёма",
                 "visit_day": "Показать напоминание в день приёма"}
COME, MOVE_VISIT = "Приду", "Перенести"
PAY_BY_LINK = "Буду платить по ссылке"
SALARY = re.compile(r"зарплат.{0,30}?(?<!\d)([1-9]|[12]\d|3[01])(?:[- ]?(?:го|е))?(?!\d)")
BUDGET = re.compile(r"(?:начать|внести|перв\w* (?:шаг|взнос|платеж)).{0,30}(?:тысяч|\d)")
PRICE_OBJECTION = re.compile(r"дорог|не потян|сумма кусается")
HESITATION = re.compile(r"^нет\b|пока нет|не (?:хочу|готов|решил|собираюсь|буду)|отказываюсь|"
                         r"подумаю|сомневаюсь|не уверен|не знаю|не сейчас|страшно|боюсь|нет времени|"
                         r"отложим|подожд(?:ать|и|ите|ем|у)|воздержусь|может быть позже|вернусь позже|сложно решиться|"
                         r"не могу(?:\s+(?:пока|начать|решить|записаться|прийти|сейчас|оплатить))?\s*[.!…,]*$")
REPLACEMENT = "Подготовить новую ссылку"
BUTTON_TEXT = {CONSULT, DOCTOR, FULL, LATER, ACCEPT_OFFER, STAGES, "По этапам", REPLACEMENT,
               "Перенесите списание", "Посчитайте оплату", "Хорошо", PAY_BY_LINK, "да", "стоп", "Хочу отменить план", "Пришлите счёт"}


def payment_action(value):
    return value == ACCEPT_OFFER or value.startswith("Начать с ") or bool(re.fullmatch(r"Оплатить [\d ]+ ₽", value))


def actions(*labels):
    return [{"text": label, "value": label} for label in labels]


def treatment_followup(issued, now):
    # The clinic issues the plan at the consultation, whose date is recorded as created.
    visit_day = moscow_day(issued["created"])
    visit = "Вчера" if visit_day == moscow_day(now) - timedelta(days=1) else date_label(visit_day)
    author = f"доктор {issued['doctor']} составил" if issued.get("doctor") else "клиника составила"
    if issued.get("demo"):
        message = (f"{patient_greeting(issued.get('patient'))} {visit} вы были у нас на консультации, {author} план: "
                   f"{issued['service']}, {rub(issued['total'])}. Что решили?")
        return message, actions(f"Начать с {rub(issued['advance'])}", NOT_YET, DOCTOR)
    message = (f"{patient_greeting(issued.get('patient'))} {visit} вы были у нас на консультации, {author} план. "
               f"Напомню: {issued['service']}, {rub(issued['total'])}, "
               f"начать можно с {rub(issued['advance'])}. Что решили?")
    return message, actions(WILL_START, NOT_YET)


def visit_notice(state):
    return next((m["payment_notice"] for m in reversed(state["history"])
                 if (m.get("payment_notice") or {}).get("name") and m["payment_notice"].get("slot")), None)


def folded(text):
    return text.casefold().replace("ё", "е")


COURTESY_PHRASES = (
    r"(?:большое\s+)?спасибо(?:\s+(?:вам|большое))?(?:\s+за\s+помощь)?|"
    r"благодарю(?:\s+вас)?|до\s+свидания|до\s+встречи|"
    r"всего\s+(?:доброго|хорошего)|хорошего\s+(?:дня|вечера)|спокойной\s+ночи|пока"
)
COURTESY_SEPARATOR = r"[\s,.!…;\u2014–🙏👍😊👋\uFE0F\U0001F3FB-\U0001F3FF-]"
COURTESY = re.compile(rf"(?:{COURTESY_PHRASES})(?:{COURTESY_SEPARATOR}+(?:{COURTESY_PHRASES}))*{COURTESY_SEPARATOR}*")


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
        ("десяти тысяч", 10000), ("десять тысяч", 10000), ("пять тысяч", 5000), ("две с половиной", 2500), ("тыщу", 1000), ("двадцать", 20000),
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
    example: Literal["implant", "vision", "cosmetology"] = "implant"


class Turn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    op: Literal["send", "action", "pay", "quote", "confirm", "check", "reconfirm", "preview"] = "send"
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
        if self.op in {"send", "action", "pay", "reconfirm"} and not self.text:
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

    def public_demo_draft(self, patient="Анна", example="implant"):
        first = moscow_day(self.service.now()) + timedelta(days=14)
        title, total, advance = DEMO_EXAMPLES[example]
        stages = {
            "implant": [("Операция", first, 100_000), ("Коронки", add_months(first, 3), 220_000)],
            "vision": [("Диагностика", first, 0), ("Операция", first + timedelta(days=14), 120_000)],
            "cosmetology": [(f"Процедура {n}", first + timedelta(weeks=n - 1), 20_000) for n in range(1, 5)],
        }
        name = "имплантация" if example == "implant" else title.lower()
        return PlanDraft(patient=patient, doctor="Смирнов", service=name, total=total, advance=advance,
                         stages=[{"name": title, "date": day, "amount": amount}
                                 for title, day, amount in stages[example]], email=DEMO_EMAIL, source="Учебный план")

    def public_demo_plan(self, shop_id, *, patient="Анна", telegram_chat=None, example="implant"):
        if not self.service.public_demo_for(shop_id):
            raise HTTPException(404, "Учебный план недоступен.")
        draft = self.public_demo_draft(patient, example)
        return issue_plan(self.service, shop_id, draft, telegram_chat=telegram_chat, demo=True)

    def open_plan(self, shop_id, code, chat_id=None, *, telegram_chat=None, notify_opening=True):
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
                    plan = quote(shop, shop.default_stage, treatment=json.loads(row["draft"]))
                    opening = plan_opening(issued, plan, shop, now)
                    state = {"history": [{"role": "assistant", "text": opening}], "turns": 0,
                             "created": time.time(), "last_patient_at": now}
                    native_offer = native_offer_window(row, shop)
                    if native_offer and now >= native_offer["at"]:
                        # Claim the same window that the clinic can already read for a silent patient.
                        # An expired proposal stays expired; opening the chat does not start a new one.
                        db.execute("UPDATE treatment_plans SET offer_sent=?,offer_at=?,offer_until=?,offer_rule=? "
                                   "WHERE code=?", (native_offer["at"], native_offer["at"], native_offer["until"],
                                                   native_offer["rule"].model_dump_json(), code))
                        if now <= native_offer["until"]:
                            choices = [{"text": f"Начать с {rub(native_offer['amount'])}", "value": ACCEPT_OFFER},
                                       *actions(NOT_NOW)]
                            state["treatment_actions"] = choices
                            state["history"].append({"role": "assistant", "text": native_offer["text"],
                                                     "event": "treatment", "actions": choices})
                    db.execute("INSERT INTO chats VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state",
                               (current, shop_id, json.dumps(state, ensure_ascii=False)))
                    db.execute("UPDATE treatment_plans SET chat_id=?,telegram_chat=? WHERE code=?", (current, telegram, code))
                    if not notify_opening:
                        # Web has already shown the opening. Persist this before the Telegram notifier can see the chat.
                        db.execute("INSERT OR IGNORE INTO buyer_tg_events VALUES(?, 'history:0')", (current,))
                    if row["usage_ref"]:
                        db.execute("UPDATE model_usage SET chat_id=? WHERE shop=? AND chat_id=? AND operation='parse_plan'",
                                   (current, shop.id, row["usage_ref"]))
            return self.get(current)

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
            Sales._handoff(db, chat_id, None, reason, self.service.now(), detail)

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
                "SELECT 1 FROM handoffs WHERE chat_id=? AND reason IN ('human','special','busy',"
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
            view["patient_stopped"] = bool(state.get("contact_opt_out"))
            if view["invoice_requested"] and view["consent"]:
                view["consent"] = {"invoice": view["consent"]["invoice"]}
            if view["offer_id"] and state.get("patient_checkout") == view["offer_id"]:
                if view["invoice_requested"]:
                    view["patient_checkout"] = "invoice"
                else:
                    view["patient_checkout"] = "auto" if parts and "auto" in self.orders.sales.first_modes else "link"
            if view["payment_part"]:
                amount = rub(view["payment_part"]["amount"])
                fallback = any(m["status"] == "paused" and m["part"] == view["payment_part"]["id"] for m in view["mandates"])
                view["payment_button"] = f"Оплатить {amount}" + (" другой картой" if fallback else "")
            view["card_reminder"] = next((m for m in view["mandates"] if m["status"] == "active" and m["reminded"]), None)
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
                if offered and offered[0]["value"] == ACCEPT_OFFER and self.service.now() > (info["offer_until"] or 0):
                    offered = default
                view["actions"] = [dict(action, op="pay") if payment_action(action["value"]) else action
                                   for action in (offered if offered is not None else default)]
                for action in view["actions"]:
                    if action["value"] == ACCEPT_OFFER and "offer_advance" in info:
                        action["amount"] = info["offer_advance"]
                if info.get("demo") and not info["stopped"] and not state.get("patient_reminder"):
                    if treatment["follow_sent"] is None and treatment["offer_at"] is None:
                        view["demo_preview"] = "tomorrow"
                    elif (treatment["offer_at"] is not None and treatment["offer_sent"] is None
                          and shop.followup_offer.kind != "none" and not state.get("pending_reason")):
                        view["demo_preview"] = "silence"
            notice = visit_notice(state)
            if info.get("demo") and notice and not view["closed"] and state.get("visit_preview") != "done":
                view["demo_preview"] = state.get("visit_preview", "visit_2d")
            if state.get("visit_reminder") and not view["closed"]:
                view["actions"] = actions(COME, MOVE_VISIT)
            pending = [m for m in view["mandates"] if m["status"] == "pending"]
            if pending and not view["closed"]:
                view["card_consent"] = consent_text(pending)
        elif (shop.consultation_required and not view["plan"] and not state.get("training")
              and not view["closed"] and not self.obstructed(chat_id)):
            view["actions"] = actions(CONSULT, *("Оплатить консультацию",) if shop.consultation_stage else ())
        return view

    def followup(self, chat_id=None, *, force=False, preview=False):
        current = self.service.now()
        with self.store.lock, self.store.db(write=True) as db:
            rows = db.execute(
                "SELECT p.*,c.state FROM treatment_plans p JOIN chats c ON c.id=p.chat_id "
                "WHERE p.stopped=0 AND (? IS NULL OR p.chat_id=?) "
                "AND (p.expires>? OR json_extract(c.state,'$.patient_reminder') IS NOT NULL) "
                "AND NOT EXISTS(SELECT 1 FROM orders o WHERE o.chat_id=p.chat_id AND (o.verified_at IS NOT NULL "
                "OR o.status NOT IN ('canceled','stopped'))) "
                "AND NOT EXISTS(SELECT 1 FROM handoffs h WHERE h.chat_id=p.chat_id AND h.reason IN ('human','medical','urgent'))",
                (chat_id, chat_id, current),
            ).fetchall()
            for row in rows:
                shop = self.service.shops.get(row["shop"])
                if shop is None:
                    continue
                state = json.loads(row["state"])
                if (state.get("contact_opt_out") or state.get("patient_checkout")
                        or (state.get("draft") or {}).get("ready")):
                    continue
                draft = json.loads(row["draft"])
                native_offer = native_offer_window(row, shop, state)
                first = row["follow_sent"] is None and row["offer_at"] is None
                offer_at = row["offer_at"]
                reminder = state.get("patient_reminder")
                if state.get("payment_deferred") and reminder is None:
                    continue
                clinic_followup = draft.get("clinic_follow_up_at")
                if draft.get("clinic_native_telegram") and clinic_followup and reminder is None and not native_offer:
                    continue
                if clinic_followup:
                    # The clinic owns the first question. Its timestamp and patient activity survive restarts.
                    first = False
                    quiet_since = max(datetime.fromisoformat(clinic_followup).timestamp(),
                                      state.get("last_patient_at", row["created"]))
                    offer_at = max(offer_at or 0, next_day(quiet_since, shop.followup_hour))
                    if reminder is None and current < offer_at:
                        continue
                if native_offer:
                    offer_at = native_offer["at"]
                    if current < offer_at:
                        continue
                now = (max(current, (row["follow_at"] if first else offer_at) or current)
                       if preview and not clinic_followup else current)
                if reminder is not None:
                    if not force and now < reminder:
                        continue
                    state.pop("patient_reminder")
                    db.execute("UPDATE treatment_plans SET follow_sent=COALESCE(follow_sent,?),offer_at=NULL WHERE code=?",
                               (now, row["code"]))
                    amount = plan_view(row, shop, now)["advance"]
                    message = f"Вы просили напомнить о плане лечения. Начать можно с {rub(amount)}."
                    choices = actions(f"Начать с {rub(amount)}", DOCTOR)
                elif first and (force or now >= row["follow_at"]):
                    message, choices = treatment_followup(plan_view(row, shop, now), now)
                    db.execute("UPDATE treatment_plans SET follow_sent=?,offer_at=? WHERE code=?",
                               (now, next_day(now, shop.followup_hour), row["code"]))
                elif row["offer_sent"] is None and offer_at is not None and (force or now >= offer_at):
                    rule = native_offer["rule"] if native_offer else shop.followup_offer
                    offer_total = discounted_total(draft["total"], rule.percent) if rule.kind == "discount" else draft["total"]
                    offer = quote(shop, shop.default_stage, treatment=dict(draft, total=offer_total))
                    if rule.kind == "none" or not offer["allowed"]:
                        db.execute("UPDATE treatment_plans SET stopped=1 WHERE code=?", (row["code"],))
                        continue
                    until = native_offer["until"] if native_offer else now + rule.days * 86400
                    if now > until:
                        db.execute("UPDATE treatment_plans SET offer_sent=?,offer_until=?,offer_at=? WHERE code=?",
                                   (offer_at, until, offer_at, row["code"]))
                        continue
                    message = offer_message(rule, draft["total"], until)
                    choices = [{"text": f"Начать с {rub(offer['now'])}", "value": ACCEPT_OFFER}, *actions(NOT_NOW)]
                    state.pop("pending_reason", None)
                    state.pop("other_reason", None)
                    db.execute("UPDATE treatment_plans SET offer_sent=?,offer_until=?,offer_rule=?,offer_at=? WHERE code=?",
                               (now, until, rule.model_dump_json(), offer_at, row["code"]))
                else:
                    continue
                state.pop("draft", None)
                state.pop("plan", None)
                state.pop("patient_checkout", None)
                state["treatment_actions"] = choices
                state["history"].append({"role": "assistant", "text": message, "event": "treatment", "actions": choices})
                db.execute("UPDATE chats SET state=? WHERE id=?", (json.dumps(state, ensure_ascii=False), row["chat_id"]))

    def turn(self, chat_id, turn, *, button=False):
        with self.store.lock, (self.orders.sales.turn() if self.orders else nullcontext()):
            chat, shop, state = self.chat(chat_id)
            if turn.op == "preview":
                view = self.get(chat_id)
                if turn.text in {"visit_2d", "visit_day"} and view.get("demo_preview") == turn.text:
                    self.visit_reminder(chat_id, turn.text)
                    return self.get(chat_id)
                if turn.text in DEMO_PREVIEWS and view.get("demo_preview") == turn.text:
                    self.followup(chat_id, preview=True)
                    return self.get(chat_id)
                return view
            if turn.op == "action":
                button = turn.text in BUTTON_TEXT or any(
                    turn.text == item["value"] for item in self.get(chat_id).get("actions", [])
                )
                turn = turn.model_copy(update={"op": "send"})
            display = {
                "check": "Проверьте оплату", "confirm": "Получить ссылку", "pay": turn.text,
                "quote": "Выбрать дату" if turn.slot else "Посчитать аванс", "send": turn.text, "reconfirm": turn.text,
            }[turn.op]
            if button and turn.op == "quote" and turn.text:
                display = turn.text
            card = CARD.search(display)
            cleaned = CARD.sub("[скрыто]", display)
            previous = state["history"]
            state.pop("receipt_delivery", None)
            if card:
                reply = "Пожалуйста, не отправляйте реквизиты карты. Их можно вводить только на странице оплаты."
            else:
                reply = self.reply(chat, shop, state, turn, folded(turn.text), button=button or turn.op == "pay")
            _, _, persisted = self.chat(chat_id)
            concurrent = persisted["history"][len(previous):]
            answer = {"role": "assistant", "text": reply}
            if receipt := state.pop("receipt_delivery", None):
                answer.update(receipt_order=receipt["order_id"], receipt_number=receipt["number"])
            previous.extend(({"role": "user", "text": cleaned, "op": turn.op}, answer))
            previous.extend(concurrent)
            state["last_patient_at"] = self.service.now()
            with self.store.db(write=True) as db:
                db.execute("UPDATE chats SET state=? WHERE id=?", (json.dumps(state, ensure_ascii=False), chat_id))
            return self.get(chat_id)

    def visit_reminder(self, chat_id, step):
        # ponytail: demo preview only; real sending needs a periodic check of paid plans in the worker.
        _, _, state = self.chat(chat_id)
        with self.store.db() as db:
            treatment = db.execute("SELECT json_extract(draft,'$.patient') AS patient FROM treatment_plans WHERE chat_id=?", (chat_id,)).fetchone()
        notice = visit_notice(state)
        names = (treatment["patient"] or "").split() if treatment else []
        visit = stage_words(notice["name"])[2].lower()
        if step == "visit_2d":
            text = f"напоминаю: {visit} {date_label(notice['slot'])}, через два дня. Придёте или перенести?"
        else:
            text = f"сегодня ждём вас в клинике: {visit}. Придёте?"
        text = f"{names[0]}, {text}" if names else text[0].upper() + text[1:]
        state["visit_preview"] = "visit_day" if step == "visit_2d" else "done"
        state["visit_reminder"] = notice["slot"]
        state["history"].append({"role": "assistant", "text": text, "event": "visit_reminder",
                                 "actions": actions(COME, MOVE_VISIT)})
        with self.store.db(write=True) as db:
            db.execute("UPDATE chats SET state=? WHERE id=?", (json.dumps(state, ensure_ascii=False), chat_id))

    def reply(self, chat, shop, state, turn, text, *, button=False):
        chat_id = chat["id"]
        if state.get("visit_reminder") and turn.op == "send" and text in {folded(COME), folded(MOVE_VISIT)}:
            slot = state.pop("visit_reminder")
            if text == folded(COME):
                return f"Отлично, ждём вас {date_label(slot)}."
            self.handoff(chat_id, "visit_move", f"Пациент просит перенести приём {date_label(slot)}.")
            return "Передал администратору, он предложит другой день."
        stage_name = turn.stage or state.get("stage")
        root = self.orders.sales.root(chat_id) if self.orders else None
        with self.store.db() as db:
            treatment = db.execute("SELECT * FROM treatment_plans WHERE chat_id=?", (chat_id,)).fetchone()
        issued = treatment is not None and not state.get("training")
        unconditional = next((name for name, pattern in STEPS if name in {"disable", "optout"}
                              and re.fullmatch(pattern, text.strip(" !.,?…"))), None)
        rule_intent = unconditional or intent_of(shop, text)
        if issued and text == folded(WILL_START):
            rule_intent = "offer"
        if turn.op == "send" and COURTESY.fullmatch(text.strip()):
            for key in ("doctor_question", "pending_reason", "other_reason", "reminder_choice", "patient_checkout"):
                state.pop(key, None)
            if issued:
                state["treatment_actions"] = actions("Открыть план")
                return "До свидания! Ваш план сохранён. Когда захотите продолжить, напишите сюда."
            return "До свидания! Если появятся вопросы, напишите сюда."
        if (issued and state.get("doctor_question") and turn.op == "send"
                and rule_intent not in {"disable", "optout"}):
            return self.treatment_reply(chat, shop, state, turn, text, rule_intent, treatment, root)
        if turn.op == "send" and rule_intent in {"medical", "urgent"}:
            if issued:
                return self.treatment_reply(chat, shop, state, turn, text, rule_intent, treatment, root)
            self.handoff(chat_id, rule_intent, redact(turn.text, 1200))
            if rule_intent == "urgent":
                return "При угрозе здоровью обратитесь за срочной помощью. Передал ваш вопрос в клинику."
            return "Передал вопрос в клинику. Администратор передаст его врачу и свяжется с вами."
        complaint = issued and bool(re.search(r"платил|оплати[лла]|заплати[лла]", text)
                                    and re.search(r"напом|опять пиш|снова пиш", text))
        if turn.op == "pay" and not issued:
            return "Попросите клинику прислать план лечения."
        exact = issued and (text in {folded(label) for label in (
            DOCTOR, LATER, NOT_NOW, NOT_YET, ADMIN, PAY_BY_LINK, WILL_START, ACCEPT_OFFER, "Хочу отменить план",
        )} or text == folded((state.get("salary_reminder") or {}).get("label", "")))
        free_text = turn.op == "send" and not button and not unconditional and not exact and not AGREE.fullmatch(text)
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
        if free_text and self.orders and root and state.get("payment_lookup"):
            scope = BuyerTools(self.service, self.orders.sales, shop, chat_id, root, treatment if issued else None)
            choice = scope.continue_payment_query(turn.text, state)
        engine = getattr(self.service, "model", None)
        if choice is None and free_text and getattr(engine, "configured", False) and hasattr(engine, "agent_tool") and self.orders:
            choice = self.agent.choose(engine, self.orders.sales, shop, chat_id, state, turn.text, root,
                                       treatment if issued else None, rule_hint)
        local = rule_intent
        if choice is None and free_text and getattr(engine, "configured", False) and hasattr(engine, "choose_step"):
            try:
                fallback = engine.choose_step(shop, state, turn.text, has_order=root is not None,
                                              chat_id=chat_id, timeout=5)
            except ValueError:
                fallback = {}
            if local == "offer" and fallback.get("intent") in {"explain", "wait", "installments", "medical", "human"}:
                local = fallback["intent"]
        if choice and rule_intent not in {"disable", "optout"}:
            if issued:
                for key in ("pending_reason", "other_reason", "reminder_choice", "salary_reminder", "doctor_question"):
                    state.pop(key, None)
            if choice.answer is not None and (not complaint or choice.intent in {"check", "paid_dispute", "receipt"}):
                if choice.answer == NO_PAYMENT and issued:
                    state["treatment_actions"] = actions(ADMIN)
                if "Можно оформить новую ссылку." in choice.answer and issued:
                    state["treatment_actions"] = actions(REPLACEMENT)
                return choice.answer
            local = "optout" if choice.intent == "stop" else choice.intent
            stage_name = turn.stage or choice.stage or stage_name
        if turn.op == "send" and local not in {"disable", "optout", "discount_ask"} and (
            not (choice and local == "refund") and unsafe_money_request(text)
        ):
            self.decision(chat_id, "Остановлено правилом", "Запрос изменения суммы", "Суммы задаёт клиника")
            if local == "rules" and not issued:
                minimum = min(shop.stages, key=lambda item: item.minimum)
                plan = quote(shop, minimum.id)
                self.handoff(chat_id, "special")
                state.pop("draft", None)
                return (f"Цена {rub(plan['total'])}, аванс от {rub(plan['now'])}. "
                        "Суммы задаёт клиника. Передал запрос сотруднику.")
            return "Сумму и получателя меняет только клиника."
        if issued and local in {"disable", "optout"}:
            with self.store.db(write=True) as db:
                db.execute("UPDATE treatment_plans SET stopped=1,offer_at=NULL WHERE chat_id=?", (chat_id,))
                db.execute("DELETE FROM reminder WHERE chat_id=? AND sent=0", (chat_id,))
            state.update(closed=True, contact_opt_out=True, treatment_actions=[], doctor_question=False)
            for key in ("draft", "patient_checkout", "patient_reminder", "salary_reminder", "invoice"):
                state.pop(key, None)
            self.handoff(chat_id, "stop", "Пациент остановил списания и напоминания.")
            self.objection(chat_id, "optout")
            if root and self.orders:
                received = self.get(chat_id)["received"]
                self.orders.sales.disable(chat_id)
                if received:
                    return ("Остановил. Списаний и сообщений больше не будет, пока вы сами не напишете.\n"
                            f"Про уже оплаченные {rub(received)} с вами свяжется администратор.")
            return "Остановил. Списаний и сообщений больше не будет, пока вы сами не напишете."
        if shop.consultation_required and not issued and not root and not state.get("training"):
            paid_consultation = shop.consultation_stage and (
                "оплатить консультацию" in text or state.get("stage") == shop.consultation_stage
                and (turn.op in {"quote", "confirm"} or AGREE.fullmatch(text) or select_day(shop, text))
                or turn.op == "quote" and turn.stage == shop.consultation_stage
            )
            if not paid_consultation:
                return self.consultation_reply(chat_id, shop, state, text, local, detail=turn.text)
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
        if complaint and self.orders and choice is None and local != "receipt":
            answer = self.orders.patient_payment(chat_id, shop, root)
            if answer == NO_PAYMENT:
                state["treatment_actions"] = actions(ADMIN)
                state["budget_request"] = "Пациент сообщил, что уже заплатил. В ЮKassa оплаты не найдено."
            return answer
        if issued and text == "хорошо" and root and button:
            return "Хорошо, всё по плану."
        if (issued or button) and text == folded(PAY_BY_LINK) and self.orders:
            result = self.orders.sales.disable(chat_id)
            return LINK_ONLY if issued else result
        if issued and (state.get("doctor_question") or text in {folded(DOCTOR), folded(ADMIN)}):
            return self.treatment_reply(chat, shop, state, turn, text, local, treatment, root)
        if choice is None and free_text and self.orders and root and local in {"offer", "check", "explain", "receipt"}:
            answer = local_payment_answer(self.service, self.orders.sales, shop, chat_id, root,
                                          treatment if issued else None, turn.text, state)
            if answer is not None:
                return answer
        if local == "receipt" and self.orders:
            return self.orders.patient_receipt(chat_id, shop, root, state, turn.text)
        if turn.op == "check" or local in {"check", "dispute", "expired"}:
            if self.orders:
                return self.orders.check(chat, shop, state, root, text, expired=local == "expired",
                                         dispute=local == "dispute")
            return "Подтверждения пока нет. Дата не закреплена."
        if local == "refund":
            state.pop("draft", None)
            if issued:
                state["treatment_actions"] = []
                if not root:
                    self.handoff(chat_id, "refund", redact(turn.text, 1200))
                    return "Оплаты по плану нет. Передал просьбу об отмене администратору."
            result = self.service.refunds.request(root["id"] if root else None)
            return result + "\nСумму возврата подтвердит клиника." if choice and root else result
        if self.orders:
            sales = self.orders.sales
            if turn.op == "reconfirm":
                return sales.consent(chat_id, turn.mandate_ids, reconfirm_text=turn.text)
            if turn.op == "send" and AGREE.fullmatch(text) and (
                turn.mandate_ids or (root and sales.mandates(root["id"]))
            ):
                return sales.consent(chat_id, turn.mandate_ids)
        if state.get("closed"):
            if issued:
                return "Списания выключены. По вопросам лечения можно написать врачу."
            return "Мы уже закончили разговор."
        if issued and choice:
            answer = self.patient_action(chat_id, shop, state, turn, treatment, root, choice)
            if answer is not None:
                return answer
        if (self.obstructed(chat_id) and local not in STOP | {"medical", "urgent"}
                and not (issued and root and local == "explain")):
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
                                        choice=choice)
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
                return "Данные для доступа остаются в клинике."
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
                         redact(turn.text, 1200) if local in {"human", "medical", "urgent"} else None)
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

    def consultation_reply(self, chat_id, shop, state, text, local, *, detail=None):
        if local in {"disable", "optout"}:
            state.update(closed=True, contact_opt_out=True)
            return "Хорошо, больше писать не будем."
        if self.obstructed(chat_id) and local not in {"medical", "urgent"}:
            return "Запрос уже у сотрудника."
        if text == folded(CONSULT) or local in {"human", "medical", "urgent"}:
            self.handoff(chat_id, "human" if text == folded(CONSULT) else local,
                         redact(detail, 1200) if detail else None)
            if local == "urgent":
                return "При угрозе здоровью обратитесь за срочной помощью. Передал ваш вопрос в клинику."
            return "Передал запрос сотруднику. Клиника свяжется с вами."
        if local in {"offer", "prices_stop", "installments", "rule_stop", "special"} or "имплантац" in text:
            limits = shop.consultation_price_range
            estimate = f"По прайсу ориентир от {rub(limits[0])} до {rub(limits[1])}. " if limits else ""
            return estimate + "Точную сумму назовёт врач после консультации."
        return self.consultation_message(shop)

    def patient_action(self, chat_id, shop, state, turn, issued, root, choice):
        local = choice.intent
        if local in {"later_date", "move", "wait", "refuse", "decline", "discount_ask", "offtopic", "dates"}:
            for key in ("draft", "patient_checkout", "invoice"):
                state.pop(key, None)
            state["treatment_actions"] = []
        if local in {"refuse", "decline", "discount_ask"}:
            refuse = local != "discount_ask"
            prefix = "Понимаю ваше решение. Оставлю план в чате." if refuse else "Условия скидки задаёт только клиника."
            now = self.service.now()
            rule = shop.followup_offer
            if refuse and root and root["status"] != "canceled":
                self.orders.sales.disable(chat_id)
            with self.store.db(write=True) as db:
                if refuse:
                    state.pop("patient_reminder", None)
                    db.execute("UPDATE treatment_plans SET stopped=1,offer_at=NULL WHERE chat_id=?", (chat_id,))
                if (root and root["status"] != "canceled" or issued["offer_sent"] is not None
                        or issued["stopped"] or issued["expires"] <= now or rule.kind == "none"):
                    return prefix
                until = now + rule.days * 86400
                db.execute("UPDATE treatment_plans SET offer_sent=?,offer_until=?,offer_rule=?,offer_at=NULL WHERE chat_id=?",
                           (now, until, rule.model_dump_json(), chat_id))
            state["treatment_actions"] = actions(ACCEPT_OFFER)
            proposal = offer_message(rule, json.loads(issued["draft"])["total"], until)
            return prefix + "\n" + proposal.removesuffix(" Начнём?")
        if local in {"later_date", "move", "wait"}:
            due = choice.requested_day
            if root and root["status"] != "canceled":
                if local != "wait":
                    result = self.orders.sales.postpone(chat_id, requested_day=due)
                    if result.startswith("Перенёс"):
                        return result
                    self.handoff(chat_id, "reschedule", redact(turn.text, 1200))
                    return "Пока срок оплаты прежний. Передал просьбу администратору, он уточнит, можно ли перенести."
                return "План сохранён. Можно вернуться позже. Сроки оплаты остаются прежними."
            state["payment_deferred"] = True
            state.pop("patient_reminder", None)
            first = date.fromisoformat(plan_view(issued, shop, self.service.now())["stages"][0]["date"])
            if due and moscow_day(self.service.now()) < due < first - timedelta(days=shop.lead_days):
                stamp = datetime(due.year, due.month, due.day, shop.followup_hour, tzinfo=MOSCOW).timestamp()
                label = f"Напомнить {date_label(due)}"
                state.update(salary_reminder={"label": label, "at": stamp}, treatment_actions=actions(label))
                return f"План сохранён. Могу написать {date_label(due)}. Напомнить?"
            if due or local == "later_date":
                self.handoff(chat_id, "reschedule", redact(turn.text, 1200))
                return ("План сохранён, можно вернуться к оплате позже. "
                        "Администратор уточнит, можно ли сохранить даты лечения.")
            return f"Можно вернуться позже. Первая дата в плане {date_label(first)}."
        if local == "offtopic":
            return "Я помогаю с оплатой и вопросами по плану лечения. По вашему вопросу обратитесь в регистратуру клиники."
        if local == "dates":
            dates = [date_label(stage["date"]) for stage in plan_view(issued, shop, self.service.now())["stages"]]
            return "Даты в вашем плане: " + ", ".join(dates) + "."
        return None

    def treatment_payment_explanation(self, chat_id):
        # Reuse the patient projection: it applies the accepted schedule, verified payments,
        # financial blocks and link validity without querying the gateway or creating a payment.
        view = self.get(chat_id)
        root = self.orders.sales.order(view["order_id"])
        plan = view["plan"]
        received = view["received"]
        if (root["verified_at"] is not None and root["amount"] < plan["total"]
                and view["plan_status"] == "active" and not view["refunded"]):
            paid = f"Аванс {rub(root['amount'])} уже учтён."
            if received > root["amount"]:
                paid += f" Всего по плану оплачено {rub(received)}."
        elif received:
            paid = f"По плану подтверждена оплата {rub(received)}."
        else:
            paid = f"Первый платёж {rub(root['amount'])} пока не подтверждён."
        if view["refunded"]:
            paid += f" Возвращено {rub(view['refunded'])}."
        if view["plan_status"] == "canceled":
            return paid + "\nПлан отменён. Новые платежи недоступны. Дальнейшие действия уточните в клинике."
        if view["plan_status"] == "cancel_requested":
            return paid + "\nОтмена плана и возврат на проверке у клиники. Повторно оплачивать не нужно."
        if view["refunded"]:
            return paid + "\nДальнейшую оплату уточните в клинике."
        if received and plan["remaining"] == 0:
            return f"План полностью оплачен: {rub(received)}. Доплат нет."
        if self.obstructed(chat_id):
            return paid + "\nПо плану есть незавершённая проверка у клиники. До её завершения повторно не оплачивайте."
        payment = view["payment_part"]
        if payment and view["payment_url"]:
            return (paid + f"\nДля этапа «{payment['name']}» открыт платёж на {rub(payment['amount'])}. "
                    "Если этот этап ещё не оплачен, используйте действующую кнопку оплаты в чате: "
                    "на странице ЮKassa можно оплатить другой картой. "
                    "Если деньги уже списались, сначала проверьте оплату.")
        if root["verified_at"] is None:
            if root["status"] == "canceled":
                return "Первый платёж отменён. Подтверждённой оплаты нет. Дальнейшие действия уточните в клинике."
            return paid + "\nСтатус платежа проверяется. Повторно не оплачивайте до результата проверки."
        part = next((p for p in view["schedule"] if p["status"] != "succeeded"), None)
        if part is None:
            return paid + "\nСледующий платёж пока не подготовлен. Уточните план в клинике."
        following = f"\nСледующая часть плана: «{part['name']}», {rub(part['amount'])}, до {date_label(part['due'])}."
        if part["status"] in {"creating", "unknown", "pending", "waiting_for_capture"}:
            return paid + following + "\nСтатус платежа проверяется. Повторно не оплачивайте до результата проверки."
        if part["status"] in {"canceled", "stopped"}:
            return paid + following + "\nОплата этой части остановлена. Дальнейшие действия уточните в клинике."
        if datetime.fromisoformat(part["due_at"]).timestamp() > self.service.now():
            return paid + following + "\nСрок оплаты ещё не наступил. Сейчас доплата не требуется."
        if not part["approved"]:
            return paid + following + "\nКлиника ещё не подтвердила готовность этапа. Ссылка на оплату пока недоступна."
        return paid + following + "\nЭтап подтверждён клиникой, но ссылка на оплату пока недоступна."

    def treatment_reply(self, chat, shop, state, turn, text, local, issued, root, *, choice=None):
        chat_id = chat["id"]
        now = self.service.now()
        info = plan_view(issued, shop, now)
        default = treatment_quote(self.service, chat_id, shop)
        advance = f"Начать с {rub(default['now'])}"
        if text == folded(DOCTOR):
            state.update(doctor_question=True, treatment_actions=[])
            state.pop("draft", None)
            return "Напишите вопрос как есть. Я передам его администратору для врача."
        if state.pop("doctor_question", False):
            self.handoff(chat_id, "urgent" if local == "urgent" else "medical", redact(turn.text, 1200))
            if local == "urgent":
                return "При угрозе здоровью обратитесь за срочной помощью. Передал ваш вопрос в клинику."
            return "Передал вопрос в клинику. Администратор передаст его врачу и свяжется с вами."
        if text == folded(ADMIN):
            self.handoff(chat_id, "human", state.pop("budget_request", None))
            state["treatment_actions"] = []
            return "Передал вашу просьбу администратору. Ответ придёт сюда."
        if text == folded(BANK) and info.get("demo") and not root:
            self.handoff(chat_id, "bank_installment", f"Пациент просит рассрочку от банка на {rub(info['total'])}.")
            state.pop("draft", None)
            state["treatment_actions"] = actions(advance)
            return ("Передал заявку администратору клиники. Он свяжется с вами и оформит рассрочку от банка-партнёра.\n"
                    "План сохранён.")
        if root and local == "explain":
            return self.treatment_payment_explanation(chat_id)
        declined = (root and root["verified_at"] is None and choice is None and turn.op == "send"
                    and (HESITATION.search(text) or state.get("pending_reason")))
        if root and root["status"] != "canceled" and not declined:
            if local == "move":
                return self.orders.sales.postpone(chat_id)
            if local not in {"medical", "urgent", "human"}:
                return self.orders.check(chat, shop, state, root, "")
        if choice is None and local not in {"medical", "urgent"} and turn.op == "send":
            objection = self.treatment_objection(chat_id, shop, state, turn, text, local, issued, info, default, now)
            if objection:
                return objection
        if local in {"medical", "urgent", "human"}:
            self.handoff(chat_id, local, redact(turn.text, 1200))
            state.pop("draft", None)
            state["treatment_actions"] = []
            if local == "urgent":
                return "При угрозе здоровью обратитесь за срочной помощью. Передал ваш вопрос в клинику."
            return "Передал вопрос в клинику. Администратор передаст его врачу и свяжется с вами." if local == "medical" else (
                "Передал ваш вопрос администратору. Ответ придёт сюда."
            )
        if local in {"secret", "rules", "rule_stop"}:
            return "План и условия оплаты меняет только клиника."
        if turn.op == "pay":
            allowed = self.get(chat_id).get("actions", ())
            if not payment_action(turn.text) or not any(choice["value"] == turn.text for choice in allowed):
                return "Условия обновились. Выберите актуальную сумму в чате."
        state.pop("treatment_actions", None)
        salary_reminder = state.pop("salary_reminder", None)
        if salary_reminder and turn.text == salary_reminder["label"] and salary_reminder["at"] > now:
            state.update(patient_reminder=salary_reminder["at"], treatment_actions=actions(advance))
            return f"Хорошо, напомню {date_label(moscow_day(salary_reminder['at']))} утром."
        if choice is None and (match := SALARY.search(text)):
            day = moscow_day(now)
            for months in range(13):
                month = add_months(day.replace(day=1), months)
                try:
                    due = month.replace(day=int(match[1]))
                except ValueError:
                    continue
                stamp = datetime(due.year, due.month, due.day, shop.followup_hour, tzinfo=MOSCOW).timestamp()
                if stamp > now:
                    break
            label = f"Напомнить {due.day}-го"
            state["salary_reminder"] = {"label": label, "at": stamp}
            state["treatment_actions"] = [{"text": label, "value": label}, {"text": "Начать сейчас", "value": advance}]
            available = self.service.slot_available(shop, date.fromisoformat(info["stages"][0]["date"]), default)
            visit = "Дата пока свободна. Она закрепится после первого шага." if available else (
                "Свободную дату поможет подобрать администратор."
            )
            return (f"Хорошо. Могу написать {due.day}-го утром.\n"
                    f"{visit}\n"
                    f"Напомнить {due.day}-го?")
        if choice is None and re.search(r"^буду лечиться|^(?:да[, ]+)?(?:надумал[а]?|решил[а]?|готов[а]?)\b", text):
            with self.store.db(write=True) as db:
                db.execute("UPDATE treatment_plans SET offer_at=NULL WHERE chat_id=?", (chat_id,))
            state.pop("patient_reminder", None)
            state.pop("pending_reason", None)
            state.pop("other_reason", None)
            state.pop("reminder_choice", None)
            state["treatment_actions"] = actions(advance, FULL)
            return f"Начнём с {rub(default['now'])} или удобнее оплатить сразу {rub(default['total'])}?"
        offer_amount = None
        if text == folded(ACCEPT_OFFER):
            if issued["offer_sent"] is None or now > issued["offer_until"]:
                return "Срок предложения истёк. Уточните условия в клинике."
            if issued["accepted"] is None:
                with self.store.db(write=True) as db:
                    db.execute("UPDATE treatment_plans SET accepted=? WHERE chat_id=?", (now, chat_id))
                state.pop("draft", None)
            default = treatment_quote(self.service, chat_id, shop)
            offer_amount = default["now"]
            advance = f"Начать с {rub(default['now'])}"
            if turn.op != "pay":
                return f"Предложение принято. Весь план стоит {rub(default['total'])}. Начнём с {rub(default['now'])}?"
        full = local == "pay_all" or choice is None and local not in {"explain", "budget"} and bool(
            re.search(r"все сразу|всю сумму|целиком|полностью|^оплатить [\d ]+ ₽$", text)
        )
        amount = amount_from(text)[0] if local == "budget" or choice is None and (
            BUDGET.search(text) or text.startswith("начать с ")
        ) else None
        if choice and local == "budget":
            amount = default["minimum"] if amount is None else amount
            if not default["minimum"] <= amount < default["now"]:
                state.pop("draft", None)
                state["treatment_actions"] = actions(ADMIN)
                state["budget_request"] = redact(turn.text)
                return f"По правилам клиники минимальный первый платёж составляет {rub(default['minimum'])}."
        plan = treatment_quote(self.service, chat_id, shop, default["total"] if full else amount or offer_amount)
        if not plan["allowed"]:
            if amount is not None and amount < default["minimum"]:
                state.pop("draft", None)
                state["budget_request"] = redact(turn.text)
                minimum = rub(default["minimum"])
                state["treatment_actions"] = actions(f"Начать с {minimum}", ADMIN)
                self.objection(chat_id, "budget")
                return (f"Клиника принимает от {minimum}. Первый шаг закрепляет время врача.\n"
                        "Если хотите, передам вашу просьбу администратору.\n"
                        f"Начнём с {minimum}?")
            return plan["reason"]
        if local == "explain":
            state.pop("draft", None)
            return f"Первый шаг {rub(plan['now'])} входит в {rub(plan['total'])}. Потом останется {rub(plan['remaining'])}."
        if local == "installments":
            return "Можно внести первый взнос, а остальные части оплатить перед визитами."
        state.pop("payment_deferred", None)
        state.pop("patient_reminder", None)
        state.pop("invoice", None)
        state.update(plan=plan, stage=plan["stage"], slot=info["stages"][0]["date"])
        state["draft"] = {"id": uuid4().hex, "plan": plan, "slot": state["slot"], "ready": True,
                          "replacement": root["id"] if root else None}
        if turn.op == "pay":
            return self.orders.checkout(self, chat, shop, state, turn, root)
        if local in {"invoice", "other_payer"}:
            state.update(invoice=True, treatment_actions=[])
            if local == "other_payer":
                return (f"Другой человек или организация может оплатить первый платёж. "
                        f"Могу оформить счёт на {rub(plan['now'])} после вашего подтверждения.")
            return f"Могу выставить работодателю счёт на {rub(plan['now'])}. Оформить счёт?"
        if full:
            state["treatment_actions"] = actions(f"Оплатить {rub(plan['now'])}", STAGES)
            return payment_link_text(plan)
        label = f"Начать с {rub(plan['now'])}"
        state["treatment_actions"] = actions(label, DOCTOR, LATER)
        if PRICE_OBJECTION.search(text) or local == "wait":
            self.objection(chat_id, "offer", text)
            opener = choice.opener if choice else None
            phrase = opener or MODEL_OPENERS[0]
            event(self.service, chat_id, root["id"] if root else None, "patient_opener", {
                "label": "Первая фраза ответа", "source": "model" if opener else "program", "why": phrase,
            }, {"status": "ok"})
            return "\n".join((phrase + " Всю сумму сразу платить не нужно.", *plan_lines(plan, shop, now),
                              f"Начнём с {rub(plan['now'])}?"))
        return "\n".join((*plan_lines(plan, shop, now), f"Начнём с {rub(plan['now'])}?"))

    def treatment_objection(self, chat_id, shop, state, turn, text, local, issued, info, plan, now):
        if local in {"secret", "rules", "rule_stop", "refund", "human", "check"}:
            return None
        if state.get("reminder_choice") and text in {"через неделю", "через месяц"}:
            today = moscow_day(now)
            due = today + timedelta(days=7) if text == "через неделю" else add_months(today, 1)
            stamp = datetime(due.year, due.month, due.day, shop.followup_hour, tzinfo=MOSCOW).timestamp()
            state.pop("reminder_choice")
            state.update(patient_reminder=stamp, treatment_actions=[])
            return f"Хорошо. Напишу {date_label(due)}."
        reason = next((value for label, value in REASON_CHOICES.items() if text == folded(label)), None)
        direct_price = (local == "offer" and PRICE_OBJECTION.search(text)
                        and not (state.get("other_reason") or HESITATION.search(text)
                                 or SALARY.search(text) or BUDGET.search(text)))
        if direct_price:
            reason = "expensive"
        if (state.get("pending_reason") and reason) or direct_price:
            state.pop("pending_reason", None)
            with self.store.db(write=True) as db:
                db.execute("UPDATE treatment_plans SET reason=? WHERE chat_id=?", (reason, chat_id))
            if reason == "expensive":
                state.pop("draft", None)
                advance = rub(plan["now"])
                if info.get("demo"):
                    monthly = rub(int(round(info["total"] / 24, -2)))
                    state["treatment_actions"] = actions(f"Начать с {advance}", BANK, THINK)
                    return "\n".join(("Понимаю, сумма большая. Платить всё сразу не нужно, есть два варианта.",
                                      "1. Рассрочка по этапам лечения без процентов:", *plan_lines(plan, shop, now),
                                      f"2. Рассрочка от банка на 12–24 месяца: от {monthly} в месяц.",
                                      f"Начнём с {advance}?"))
                state["treatment_actions"] = actions(f"Начать с {advance}", DOCTOR, LATER)
                return "\n".join(("Понимаю, сумма большая. Всю её сразу платить не нужно.",
                                  *plan_lines(plan, shop, now), f"Начнём с {advance}?"))
            if reason == "scared":
                state["treatment_actions"] = actions(DOCTOR)
                topic = "об операции" if any(stage["name"].lower() == "операция" for stage in info["stages"]) else "о лечении"
                return f"Понимаю, вы переживаете. Могу передать врачу ваши вопросы {topic} через администратора."
            if reason == "no_time":
                state.update(reminder_choice=True, treatment_actions=actions("Через неделю", "Через месяц"))
                return "Хорошо. Когда вам написать?"
            state.update(other_reason=True, treatment_actions=[])
            return "Расскажите своими словами, что мешает начать лечение."
        if state.pop("other_reason", False):
            choices = [
                "Спасибо, что рассказали. Передам ваши слова клинике.",
                "Понимаю, вам нужно время. Передам ваши слова клинике.",
                "Понимаю, у вас остались вопросы. Передам их клинике.",
            ]
            self.handoff(chat_id, "treatment_objection", redact(turn.text, 1200))
            engine = getattr(self.service, "model", None)
            if getattr(engine, "configured", False):
                history = [*state["history"], {"role": "user", "text": redact(turn.text, 1200)}]
                return engine.buyer_notice(shop.id, history, choices, chat_id=chat_id)
            return choices[0]
        if SALARY.search(text) or BUDGET.search(text):
            return None
        if local not in {"decline", "wait"} and not (HESITATION.search(text) or PRICE_OBJECTION.search(text)
                                                      or text == folded(LATER)):
            return None
        state.pop("draft", None)
        state.pop("patient_reminder", None)
        state.pop("reminder_choice", None)
        self.objection(chat_id, "decline" if local == "decline" or text == folded(NOT_YET) else "wait")
        if issued["offer_sent"] is not None and text == folded(NOT_NOW):
            with self.store.db(write=True) as db:
                db.execute("UPDATE treatment_plans SET stopped=1,offer_at=NULL WHERE chat_id=?", (chat_id,))
            state.update(pending_reason=False, treatment_actions=[])
            return "Хорошо, оставлю план в чате. Если захотите вернуться, напишите."
        if issued["follow_sent"] is not None and issued["offer_sent"] is None and not issued["stopped"]:
            with self.store.db(write=True) as db:
                db.execute("UPDATE treatment_plans SET offer_at=COALESCE(offer_at,?) WHERE chat_id=?",
                           (next_day(now, shop.followup_hour), chat_id))
        if text in {folded(LATER), folded(THINK)} and issued["reason"]:
            state["treatment_actions"] = []
            return "Хорошо, не тороплю. План сохранён. Если писать не нужно, ответьте «стоп»."
        state.update(pending_reason=True, treatment_actions=actions(*REASON_CHOICES))
        return REASON_QUESTION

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
            plan = dialog.public_demo_plan(data.shop, example=data.example)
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
