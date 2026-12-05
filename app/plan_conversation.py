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

from patient_text import normalize
from treatment_plans import get_plan, list_plans, patient_verified


PLAN_MENU = ("Мой план лечения", "plans")
PAYMENT_NOTICE = (
    "Учебная оплата этапов пока не подключена. "
    "Этот ответ не создаёт платёж. Оплата консультации оформляется отдельно."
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
}
_FOLLOWUP_STEMS = (
    "этап", "план", "стоим", "цен", "сумм", "общ", "итог", "включ", "состав", "детал", "подробн",
    "оплат", "заплат", "платеж", "счет", "ссылк", "рассроч", "част", "дорог", *_ORDINALS,
)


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


def _stage_reply(plan: dict, stage: dict, *, payment: bool = False) -> dict:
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
        text += "\n\n" + PAYMENT_NOTICE
    else:
        text += "\nОбщая сумма относится ко всему плану; сумма этапа — только к выбранному этапу."
        actions.append(("Об оплате этапа", f"plan_payment:{plan['id']}:{plan['version']}:{stage['position']}"))
    actions.extend([("К плану", f"plan:{plan['id']}"), ("Все планы", "plans")])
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
    numbers = {
        index for index, stem in enumerate(_ORDINALS, 1)
        if re.search(r"\b" + stem + r"[а-я]*\b", text)
    }
    for pattern in (r"\bэтап\w*\s*(?:№\s*)?([0-9]{1,3})\b",
                    r"\b([0-9]{1,3})(?:[- ]?(?:й|ый|ой))?\s+этап\w*\b"):
        numbers.update(int(value) for value in re.findall(pattern, text))
    bare = re.fullmatch(r"(?:а\s+)?(?:№\s*)?([0-9]{1,3})(?:[- ]?(?:й|ый|ой))?", text)
    if bare:
        numbers.add(int(bare[1]))
    return numbers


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
    explicit = bool(re.search(r"\bэтап\w*\b|\bплан\w*(?:\s+\w+)?\s+лечен\w*\b", command))
    followup = in_flow and _referential(command) and bool(
        _stage_numbers(command)
        or re.search(r"\b(?:сколько|стоит|стоят|цен\w*|стоим\w*|сумм\w*|входит|включ\w*|состав\w*|"
                     r"подробн\w*|детал\w*|оплат\w*|заплат\w*|платеж\w*|счет\w*|ссылк\w*|рассроч\w*|дорог\w*)\b", command)
    )
    if not (structured or menu or explicit or followup):
        return None
    if not patient_verified(db, clinic, patient):
        return _reply(
            "Чтобы увидеть свой план лечения, подтвердите телефон в личном кабинете или подключите Telegram. "
            "После входа откройте «Мой план лечения».",
            [("В начало", "start")],
        )
    if menu:
        return _choose_plan(list_plans(db, clinic, patient))

    context = (previous or {}).get("_conversation", {}) if in_flow else {}
    plan_id = context.get("plan_id")
    expected_version = context.get("plan_version")
    number = None
    payment = bool(re.search(r"\b(?:оплат\w*|заплат\w*|платеж\w*|счет\w*|ссылк\w*|рассроч\w*)\b", command))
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
            return _choose_plan(plans)
        plan = plans[0]
    if expected_version is not None and expected_version != plan["version"]:
        return _overview(plan, "Врач обновил план. Сейчас действует новая утверждённая версия. Выберите этап заново.")

    numbers = _stage_numbers(command) if not structured else set()
    if len(numbers) > 1:
        return _overview(plan, "Выберите один этап, чтобы разобрать его состав и стоимость.")
    if numbers:
        number = next(iter(numbers))
    total = bool(re.search(r"\b(?:всего|общ\w*|итог\w*)\b", command)) or (
        bool(re.search(r"\bплан\w*\b", command)) and not re.search(r"\bэтап\w*\b", command)
    )
    if number is None and not total:
        number = context.get("stage_number")
    if number is not None:
        stage = next((stage for stage in plan["stages"] if stage["position"] == number), None)
        if stage is None:
            return _overview(plan, "Такого этапа в текущем плане нет. Выберите этап из списка.")
        return _stage_reply(plan, stage, payment=payment)
    notice = PAYMENT_NOTICE + " Выберите этап, чтобы уточнить его сумму." if payment else ""
    return _overview(plan, notice)
