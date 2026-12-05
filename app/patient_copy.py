import re
from datetime import date, datetime

from service import moscow_day, rub, schedule

MONTH_NAMES = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
               "сентября", "октября", "ноября", "декабря")
MODEL_OPENERS = (
    "Понимаю, сумма большая.", "Понимаю, хочется всё обдумать.", "Понимаю, это серьёзное решение.",
    "Понимаю, хочется уложиться в бюджет.", "Понимаю, важно обсудить это с близкими.",
    "Понимаю, удобнее начать с меньшей суммы.", "Понимаю, с такой суммой легко растеряться.",
)
FORBIDDEN = re.compile(
    r"скидк|гаранти|рассроч|кредит|токен|\bбронь\b|транзакц|[;·]|"
    r"остаток за этап|этап [«„\"]операци|подтвердите способ оплаты|требуют отдельного согласия|плат[её]ж провед[её]н",
    re.I,
)
NO_PAYMENT = ("В ЮKassa оплаты по вашему плану не вижу.\n"
              "Если деньги списались, передайте вопрос администратору. Он попросит снимок из банка.")
CONTACT_QUESTION = "Куда прислать чек? Нажмите «Отправить мой номер»."
LINK_ONLY = "Хорошо. Перед каждой оплатой пришлю ссылку сюда."


def model_opener(value):
    # Accept only reviewed wording so even a promise without digits cannot enter patient copy.
    if not isinstance(value, str) or len(value) > 140 or any(c.isnumeric() for c in value) or FORBIDDEN.search(value):
        return None
    return value if value in MODEL_OPENERS else None


def date_label(day: str | date) -> str:
    if isinstance(day, str):
        day = date.fromisoformat(day)
    return f"{day.day} {MONTH_NAMES[day.month - 1]}"


def patient_greeting(patient):
    names = (patient or "").split()
    return f"{names[0]}, здравствуйте." if names else "Здравствуйте."


def decline_summary(patient, treatment, amount, stamp, waiting_for_link):
    who = (patient or "").strip() or f"Пациент без имени, {treatment or 'лечение'}"
    text = f"{who}, {rub(amount)}, {date_label(moscow_day(stamp))}: банк отказал"
    return text + ", ждём оплату по ссылке" if waiting_for_link else text


def stage_words(name):
    words = {
        "операция": ("операцию", "перед операцией", "Операция", "закреплена", "подтверждена"),
        "коронки": ("установку коронок", "перед коронками", "Установка коронок", "закреплена", "подтверждена"),
        "диагностика": ("диагностику", "перед диагностикой", "Диагностика", "закреплена", "подтверждена"),
    }
    name = " ".join(name.split())
    if procedure := re.fullmatch(r"процедура (\d+)", name, re.I):
        number = procedure[1]
        return (f"процедуру № {number}", f"перед процедурой № {number}", f"Процедура № {number}",
                "закреплена", "подтверждена")
    return words.get(name.lower(), (f"визит «{name}»", f"перед визитом «{name}»", f"Визит «{name}»",
                                    "закреплён", "подтверждён"))


def plan_lines(plan, shop, now):
    first = plan["parts"][0]
    visit = stage_words(first["name"])[0]
    lines = [f"Сейчас {rub(plan['now'])}. Это закрепит {visit} на {date_label(first['date'])}."]
    if first["name"].casefold() == "диагностика":
        lines[0] = f"Сейчас {rub(plan['now'])} за диагностику. Дата {date_label(first['date'])} будет за вами."
    payments = schedule(shop, plan, date.fromisoformat(first["date"]), now)
    if len(payments) > 1 and len({part["amount"] for part in payments}) == 1 and all(
        re.fullmatch(r"процедура \d+", plan["parts"][part["stage_index"]]["name"], re.I) and not part["split"]
        for part in payments
    ):
        dates = ", ".join(date_label(moscow_day(part["due"])) for part in payments)
        lines.append(f"По {rub(payments[0]['amount'])} перед каждой процедурой, до {dates}.")
        return lines
    later = [f"{rub(part['amount'])} до {date_label(moscow_day(part['due']))}, "
             f"{stage_words(plan['parts'][part['stage_index']]['name'])[1]}"
             for part in payments]
    if later:
        lines.append(". ".join(later) + ".")
    return lines


def plan_opening(issued, plan, shop, now, *, tail=None):
    intro = f"Доктор {issued['doctor']} составил вам план лечения" if issued.get("doctor") else "Клиника составила вам план"
    lines = [f"{patient_greeting(issued.get('patient'))} {intro}: {issued['service']}, {rub(issued['total'])}."]
    if plan["now"] < plan["total"]:
        lines.append("Платить всё сразу не нужно.")
    return "\n".join([*lines, *plan_lines(plan, shop, now), tail or f"Начнём с {rub(plan['now'])}?"])


def payment_link_text(plan, note=None):
    amount = rub(plan["now"])
    if plan["now"] == plan["total"]:
        visits = "обе даты" if len(plan["parts"]) == 2 else "даты по плану" if len(plan["parts"]) > 1 else "дату визита"
        lines = [f"Вся сумма {amount}. После оплаты закреплю {visits} и пришлю чек."]
    else:
        first = plan["parts"][0]
        visit = stage_words(first["name"])[0]
        lines = [f"Первый шаг: {amount}. После оплаты закреплю {visit} на {date_label(first['date'])} и пришлю чек."]
    return "\n".join([*lines, note, f"Оплатить {amount}"] if note else [*lines, f"Оплатить {amount}"])


def consent_text(mandates):
    amounts = [f"{rub(m['amount'])} {date_label(moscow_day(datetime.fromisoformat(m['due']).timestamp()))}"
               for m in mandates]
    dates = " и ".join(filter(None, (", ".join(amounts[:-1]), amounts[-1])))
    lines = [f"Могу списывать с этой карты {dates}.", "За день предупрежу. Отменить можно словом «стоп»."]
    if any(m["requires_reply"] for m in mandates):
        lines.append("Перед крупной оплатой спрошу, всё ли в силе.")
    lines.append("Списывать по плану?")
    return "\n".join(lines)


def payment_received(amount, slot, name=None, *, confirmed=False, receipt=None):
    text = f"Оплата {rub(amount)} получена"
    if receipt:
        text += f", чек № {receipt}"
    if name:
        _, _, visit, booked, ready = stage_words(name)
        status = ready if confirmed else f"{booked} за вами"
        return f"{text}.\n{visit} {date_label(slot)} {status}."
    return text + "."


def refund_received(amount, last4=None):
    card = f" на карту •{last4}" if last4 and re.fullmatch(r"[0-9]{4}", last4) else ""
    return f"Клиника вернула {amount}{card}.\nБанк зачисляет деньги от нескольких минут до 7 дней."
