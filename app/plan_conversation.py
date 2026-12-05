"""Read-only conversation about a patient's doctor-approved treatment plans.

Both transports call ``plan_reply`` inside the assistant's existing transaction.
It returns None for unrelated messages and the usual text/actions otherwise.
Private ``_conversation`` metadata replaces the previous consultation context;
the caller must discard it when the patient leaves the plan conversation.
Every turn reads the current approved version. No action here creates a payment.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from patient_text import is_payment_status, normalize
from treatment_plans import get_plan, list_plans, patient_verified


PLAN_MENU = ("Мой план лечения", "plans")
PAYMENT_NOTICE = (
    "Учебная оплата этапов пока не подключена. "
    "Этот ответ не создаёт платёж. Оплата консультации оформляется отдельно."
)
PAYMENT_STATUS_NOTICE = (
    "Учёт оплаты этапов на стенде пока не ведётся. "
    "Я не могу подтвердить оплату или рассчитать остаток к оплате. "
    "Ниже — утверждённые цены."
)
_MENU_WORDS = {"plans", "/plans", "планы", "все планы", "мои планы", "мой план", "план лечения", "мой план лечения"}
_PLAN_ACTIONS = {"plan", "plan_stage", "plan_payment"}
_ORDINALS = ("перв", "втор", "трет", "четверт", "пят", "шест", "седьм", "восьм", "девят", "десят")
_FOLLOWUP_WORDS = {
    "а", "и", "у", "в", "на", "за", "по", "с", "что", "как", "это", "этот", "эта", "эту", "его", "ее",
    "этого", "этой", "там", "мне", "мой", "моя", "я", "ли", "бы", "да", "нет", "не", "хочу", "можно",
    "нужно", "надо", "давайте", "пожалуйста", "подскажите", "скажите", "покажите", "покажи", "расскажите",
    "расскажи", "все", "весь", "всю", "всего", "сразу", "сейчас", "потом", "пока", "будет", "готов",
    "готова", "уже", "сколько", "входит", "входят", "стоит", "стоят", "обойдется", "денег", "подробнее",
    "должен", "должна", "должны", "какой", "после", "до", "вчера", "сегодня", "ок", "окей", "хорошо",
    "во", "о", "об", "от", "для", "или", "но", "же", "со", "к", "вы", "какая", "какие", "еще", "меня", "есть",
}
_FOLLOWUP_STEMS = (
    "этап", "план", "стоим", "цен", "сумм", "общ", "итог", "включ", "состав", "детал", "подробн",
    "оплат", "оплачен", "заплат", "плат", "счет", "ссылк", "рассроч", "част", "дорог", "лечен", "полн",
    "долг", "задолж", "остат", "остал", "остан", "доплат", "внес", "перевел", "соглас", "подтвержд", "руб", "копе", "тыс",
    "подтверд", "прош", "провер", "статус", "получ", "списа", "подскаж", "объясн", "установ", "изготов",
    *_ORDINALS,
)
_NUMBERED_STAGE = (r"\bэтап\w*\s*(?:№\s*)?([0-9]{1,3})\b",
                   r"\b([0-9]{1,3})(?:[- ]?(?:й|ый|ой))?\s+этап\w*\b")


def is_plan_context(previous: dict | None) -> bool:
    """Whether the last receipt belongs to this flow, including a plan chooser."""
    context = (previous or {}).get("_conversation", {})
    return isinstance(context, dict) and (context.get("plan_flow") is True or bool(context.get("plan_id")))


def _reply(text: str, actions: list[tuple[str, str]], plan: dict | None = None,
           stage: dict | None = None) -> dict:
    # Deferred import shares the normal response format without an import cycle.
    from clinic_assistant import answer

    response = answer(text, actions)
    context = {"plan_flow": True}
    if plan is not None:
        context.update(plan_id=plan["id"], plan_version=plan["version"])
    if stage is not None:
        context["stage_number"] = stage["position"]
    response["_conversation"] = context
    return response


def _date(value: str, *, time: bool = False) -> str:
    local = datetime.fromisoformat(value).astimezone(ZoneInfo("Europe/Moscow"))
    return local.strftime("%d.%m.%Y в %H:%M" if time else "%d.%m.%Y")


def _heading(plan: dict) -> str:
    heading = (
        f"План лечения «{plan['title']}».\nВрач — {plan['doctor']}.\n"
        f"Приём {_date(plan['visit_starts_at'], time=True)}. "
        f"Версия {plan['version']}, утверждена {_date(plan['approved_at'])}."
    )
    if plan["is_demo"]:
        heading += "\nДемонстрационный план для показа."
    return heading


def _stage_actions(plan: dict) -> list[tuple[str, str]]:
    from clinic_assistant import rubles

    return [
        (f"Этап {stage['position']} · {rubles(stage['amount_kopecks'])}",
         f"plan_stage:{plan['id']}:{plan['version']}:{stage['position']}")
        for stage in plan["stages"]
    ]


def _overview(plan: dict, notice: str = "") -> dict:
    from clinic_assistant import rubles

    lines = [notice, _heading(plan)] if notice else [_heading(plan)]
    lines.extend(f"{stage['position']}. {stage['title']} — {rubles(stage['amount_kopecks'])}."
                 for stage in plan["stages"])
    lines.extend([
        f"Всего по плану — {rubles(plan['amount_kopecks'])}.",
        "Общая сумма включает все этапы. Выберите этап, чтобы увидеть его состав и отдельную стоимость.",
    ])
    return _reply("\n".join(lines), _stage_actions(plan) + [("Все планы", "plans")], plan)


def _stage_reply(plan: dict, stage: dict, *, payment: bool = False, notice: str = "") -> dict:
    from clinic_assistant import rubles

    text = (
        f"Этап {stage['position']}. {stage['title']}.\n"
        f"{stage['description'] or 'Состав этого этапа уточните у врача.'}\n"
        f"Сумма этапа — {rubles(stage['amount_kopecks'])}.\n"
        f"Всего по плану — {rubles(plan['amount_kopecks'])}.\n"
        f"{_heading(plan)}"
    )
    actions = []
    if payment:
        notice = notice or PAYMENT_NOTICE
    else:
        text += "\nОбщая сумма относится ко всему плану; сумма этапа — только к выбранному этапу."
        actions.append(("Об оплате этапа", f"plan_payment:{plan['id']}:{plan['version']}:{stage['position']}"))
    actions.extend([("К плану", f"plan:{plan['id']}"), ("Все планы", "plans")])
    if notice:
        text = notice + "\n\n" + text
    return _reply(text, actions, plan, stage)


def _no_plan() -> dict:
    return _reply(
        "У вас пока нет утверждённого плана лечения. После консультации врач определит этапы и их стоимость. "
        "Утверждённый план появится в кабинете и в этом чате.",
        [("Мои записи", "visits"), ("Записаться", "book")],
    )


def _choose_plan(plans: list[dict]) -> dict:
    if not plans:
        return _no_plan()
    if len(plans) == 1:
        return _overview(plans[0])
    return _reply(
        "У вас несколько утверждённых планов лечения. Выберите план по врачу и дате приёма, "
        "чтобы увидеть его этапы и суммы.",
        [(f"{plan['doctor']} · {_date(plan['visit_starts_at'], time=True)} · {plan['title']}",
          f"plan:{plan['id']}") for plan in plans],
    )


def _unavailable() -> dict:
    return _reply("Этот план сейчас недоступен. Откройте свои утверждённые планы.", [("Все планы", "plans")])


def _referential(text: str) -> bool:
    """Do not turn a named service's price into the selected stage's price."""
    words = re.findall(r"[а-яa-z0-9]+", text)
    return bool(words) and all(
        word in _FOLLOWUP_WORDS or word.isdecimal() or word.startswith(_FOLLOWUP_STEMS)
        for word in words
    )


def _stage_numbers(text: str) -> set[int]:
    text = _without_rejected_stage(text)
    numbers = {
        index for index, stem in enumerate(_ORDINALS, 1)
        if re.search(r"\b" + stem + r"[а-я]*\b", text)
    }
    for pattern in _NUMBERED_STAGE:
        numbers.update(int(value) for value in re.findall(pattern, text))
    bare = re.fullmatch(r"(?:а\s+)?(?:№\s*)?([0-9]{1,3})(?:[- ]?(?:й|ый|ой))?", text)
    if bare:
        numbers.add(int(bare[1]))
    return numbers


def _without_rejected_stage(text: str) -> str:
    number = r"(?:[0-9]{1,3}(?:[- ]?(?:й|ый|ой))?|(?:" + "|".join(_ORDINALS) + r")[а-я]*)"
    return re.sub(
        r"\bне\s+(?:этап\w*\s*)?" + number + r"(?:\s+этап\w*)?\s*,?\s*а\s+"
        r"(?=(?:этап\w*\s*)?" + number + r"\b)", "", text,
    )


def _whole_plan(text: str) -> bool:
    return bool(
        re.search(r"\b(?:всего|итог\w*|общ\w*|полн\w*)\b|\bвс[ею]\s+лечен\w*\b", text)
        or (re.search(r"\bплан\w*\b", text) and not re.search(r"\bэтап\w*\b", text))
    )


def _payment_accounting(text: str) -> bool:
    """Claims about paid amounts or debts require a ledger, not arithmetic on prices."""
    return is_payment_status(text) or bool(re.search(
        r"\b(?:должен|должна|должны|долг\w*|задолж\w*|остат\w*|остал\w*|остан\w*|доплат\w*|"
        r"оплатил\w*|оплачен\w*|заплатил\w*|внес\w*|перевел\w*)\b|"
        r"(?:оплат\w*|платеж\w*).*(?:подтверд\w*|подтвержд\w*|получ\w*)|"
        r"(?:прош\w*|подтверд\w*|подтвержд\w*|получ\w*).*(?:оплат\w*|платеж\w*)|"
        r"\bесть\b.*(?:оплат\w*|платеж\w*)|(?:оплат\w*|платеж\w*).*\bесть\b|"
        r"\bеще\b.*(?:оплат\w*|заплат\w*|плат\w*)|(?:оплат\w*|заплат\w*|плат\w*).*\bеще\b", text
    ))


def _quoted_amount(text: str) -> bool:
    # A numbered stage remains a selection; all other figures are untrusted prose.
    text = _without_rejected_stage(text)
    if re.fullmatch(r"(?:а\s+)?(?:№\s*)?[0-9]{1,2}(?:[- ]?(?:й|ый|ой))?", text):
        return False
    for pattern in _NUMBERED_STAGE:
        text = re.sub(pattern, "", text)
    return bool(re.search(r"[0-9]", text))


def _scope_clarification() -> dict:
    return _reply(
        "Вас интересует стоимость консультации, отдельного этапа или всего плана лечения?",
        [("Цены консультаций", "prices"), ("План и его этапы", "plans")],
    )


def _declined() -> dict:
    response = _reply(
        "Понял вас. Если появятся другие вопросы, напишите здесь или откройте меню.",
        [("В начало", "start"), ("Мои записи", "visits")],
    )
    response["_conversation"] = {}
    return response


def _treatment_matches(text: str, plan: dict, stage: dict | None, *, explicit_stage: bool) -> bool:
    """Only inherit a price when named treatment agrees with its source text.

    Reuse catalogue aliases and compare Russian word stems for inflections such
    as 'коронками' / 'коронки'. Unknown treatment words require clarification,
    including diseases that are not in the catalogue's alias list.
    """
    from clinic_assistant import PRICE_WORDS

    sources = [plan["doctor"]]
    if stage is None or explicit_stage:
        sources.append(plan["title"])
    for item in [stage] if stage else plan["stages"]:
        sources.extend((item["title"], item["description"]))
    source_words = re.findall(r"[а-яa-z0-9]+", normalize(" ".join(sources)))
    number_forms = (
        ("один", "одна", "одно", "одну", "одного", "одной", "одним"),
        ("два", "две", "двух", "двум", "двумя"),
        ("три", "трех", "трем", "тремя"),
        ("четыре", "четырех", "четырем", "четырьмя"),
    )

    def word_key(word: str) -> str:
        for forms in number_forms:
            if word in forms:
                return forms[0]
        for aliases in PRICE_WORDS.values():
            if word.startswith(aliases):
                return aliases[0]
        return word[:5] if len(word) >= 5 else word

    source_keys = {word_key(word) for word in source_words}
    return all(
        word in _FOLLOWUP_WORDS or word.isdecimal() or word.startswith(_FOLLOWUP_STEMS)
        or word_key(word) in source_keys
        for word in re.findall(r"[а-яa-z0-9]+", text)
    )


def _treatment_clarification(plan: dict) -> dict:
    return _reply(
        f"Уточните, речь об этапе плана «{plan['title']}» или о другой услуге. "
        "Не могу однозначно связать названное лечение с выбранным этапом. "
        "Откройте план, чтобы выбрать этап, или посмотрите услуги и цены.",
        [("Услуги и цены", "prices"), ("Открыть план", f"plan:{plan['id']}")], plan,
    )


def plan_reply(db: sqlite3.Connection, clinic: str, patient: str, text: str,
               previous: dict | None = None) -> dict | None:
    """Read this patient's latest plan; never mutate DB or initiate payments.

    ``previous`` is the full last receipt, not just its ``_conversation`` field.
    Auth belongs to the current clinic/patient, including for opaque action ids.
    Old stage buttons cannot silently target an updated stage or amount.
    """
    command = normalize(text)
    parts = command.split(":")
    structured = parts[0] in _PLAN_ACTIONS
    menu = command in _MENU_WORDS
    in_flow = is_plan_context(previous)
    consultation = bool(re.search(r"\b(?:консультаци\w*|прием\w*|визит\w*)\b", command))
    remaining = re.sub(
        r"\bне\s+(?:нужно|нужен|нужна|надо|хочу)\s+(?:лечен\w*|план\w*(?:\s+лечен\w*)?|этап\w*)", "", command,
    )
    if consultation and remaining != command and not re.search(r"\b(?:лечен|план|этап)\w*\b", remaining):
        return None
    explicit = bool(re.search(r"\bэтап\w*\b|\bплан\w*(?:\s+\w+)?\s+лечен\w*\b", command))
    total = _whole_plan(command)
    accounting = not structured and _payment_accounting(command)
    refusal = not structured and bool(re.search(r"\bне\s+(?:согласен|согласна|согласны|готов|готова|готовы|хочу|буду)\b", command))
    agreement = not (structured or refusal) and bool(re.search(r"\b(?:да|согласен|согласна|согласны|готов|готова|подтверждаю|ок|окей|хорошо)\b", command))
    quoted_amount = not structured and _quoted_amount(command)
    mixed = consultation and (
        explicit or (in_flow and bool(re.search(r"\bлечен\w*\b", command)))
    )
    followup = in_flow and _referential(command) and bool(
        _stage_numbers(command) or total or accounting or agreement or refusal or quoted_amount
        or re.search(r"\b(?:сколько|стоит|стоят|цен\w*|стоим\w*|сумм\w*|входит|включ\w*|состав\w*|"
                     r"подробн\w*|детал\w*|оплат\w*|заплат\w*|платеж\w*|счет\w*|ссылк\w*|рассроч\w*|дорог\w*)\b", command)
    )
    # Named remaining/paid questions still belong to the selected plan. Resolve
    # ownership and verify the treatment words below before quoting any price.
    if in_flow and accounting and not consultation:
        followup = True
    if not (structured or menu or explicit or followup or mixed):
        return None
    if not patient_verified(db, clinic, patient):
        return _reply(
            "Чтобы увидеть свой план лечения, подтвердите телефон в личном кабинете или подключите Telegram. "
            "После входа откройте «Мой план лечения».",
            [("В начало", "start")],
        )
    if menu:
        return _choose_plan(list_plans(db, clinic, patient))
    if mixed:
        return _scope_clarification()
    if refusal:
        return _declined()

    notices = []
    if accounting:
        notices.append(PAYMENT_STATUS_NOTICE)
    if quoted_amount:
        notices.append("Цены берутся из утверждённого врачом плана. Указанная в сообщении сумма их не меняет.")
    if agreement:
        notices.append("Согласие в чате не меняет утверждённые цены и не создаёт платёж.")
    notice = "\n".join(notices)

    context = (previous or {}).get("_conversation", {}) if in_flow else {}
    plan_id = context.get("plan_id")
    expected_version = context.get("plan_version")
    number = None
    payment = accounting or bool(re.search(r"\b(?:оплат\w*|заплат\w*|платеж\w*|счет\w*|ссылк\w*|рассроч\w*)\b", command))
    if structured:
        if not (len(parts) in (2, 4) and re.fullmatch(r"[a-f0-9]{32}", parts[1])):
            return _unavailable()
        plan_id = parts[1]
        if parts[0] == "plan":
            if len(parts) != 2:
                return _unavailable()
            plan = get_plan(db, clinic, patient, plan_id)
            return _overview(plan) if plan is not None else _unavailable()
        if len(parts) != 4 or not all(re.fullmatch(r"[1-9][0-9]{0,18}", part) for part in parts[2:]):
            return _unavailable()
        expected_version, number = int(parts[2]), int(parts[3])
        payment = parts[0] == "plan_payment"

    if plan_id:
        plan = get_plan(db, clinic, patient, plan_id)
        if plan is None:
            return _unavailable()
    else:
        plans = list_plans(db, clinic, patient)
        if len(plans) != 1:
            response = _choose_plan(plans)
            if notice:
                response["text"] = notice + "\n\n" + response["text"]
            return response
        plan = plans[0]

    numbers = _stage_numbers(command) if not structured else set()
    selected_number = next(iter(numbers)) if len(numbers) == 1 else None
    if selected_number is None and not numbers and not total:
        selected_number = context.get("stage_number")
    selected_stage = next((stage for stage in plan["stages"] if stage["position"] == selected_number), None)
    if not structured and not _treatment_matches(command, plan, selected_stage, explicit_stage=bool(numbers)):
        return _treatment_clarification(plan)
    if expected_version is not None and expected_version != plan["version"]:
        refreshed = "Врач обновил план. Сейчас действует новая утверждённая версия. Выберите этап заново."
        return _overview(plan, "\n".join(filter(None, (notice, refreshed))))

    if len(numbers) > 1:
        return _overview(plan, "\n".join(filter(None, (notice, "Выберите один этап, чтобы разобрать его состав и стоимость."))))
    if numbers:
        number = next(iter(numbers))
    if number is None and not total:
        number = context.get("stage_number")
    if number is not None:
        stage = next((stage for stage in plan["stages"] if stage["position"] == number), None)
        if stage is None:
            return _overview(plan, "\n".join(filter(None, (notice, "Такого этапа в текущем плане нет. Выберите этап из списка."))))
        return _stage_reply(plan, stage, payment=payment, notice=notice)
    if payment and not accounting:
        notice = "\n".join(filter(None, (notice, PAYMENT_NOTICE + " Выберите этап, чтобы уточнить его сумму.")))
    return _overview(plan, notice)
