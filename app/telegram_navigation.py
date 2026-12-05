"""Telegram presentation helpers shared with the local conversation rehearsal."""

from __future__ import annotations

import re
from typing import Any


GUEST_ACTIONS = {
    "telegram:register", "telegram:link", "telegram:welcome",
}
TEXT_NAVIGATION = {
    "начать": "start", "начать в telegram": "start", "в начало": "start", "главное меню": "start",
    "у меня уже есть кабинет": "start",
    "меню": "start", "/menu": "start", "записаться": "book",
    "мои записи": "visits", "цены": "prices", "план лечения": "plans",
}


def keyboard_reply(*, authenticated: bool) -> dict[str, Any]:
    """The native keyboard lives below the input, separately from inline actions."""
    labels = (
        [["Записаться", "Мои записи"], ["План лечения", "В начало"]]
        if authenticated else [["Начать в Telegram"], ["У меня уже есть кабинет"]]
    )
    return {
        "text": "Можно писать своими словами. Быстрые действия — под строкой сообщения.",
        "reply_keyboard": {
            "keyboard": [[{"text": label} for label in row] for row in labels],
            "is_persistent": True,
            "resize_keyboard": True,
            "one_time_keyboard": False,
            "input_field_placeholder": "Напишите вопрос или выберите действие",
        },
    }


def welcome_reply(*, linking: bool = False) -> dict[str, Any]:
    if linking:
        return {
            "text": (
                "Откройте личный кабинет на сайте клиники и нажмите «Связать Telegram». "
                "Перейдите в бот по полученной ссылке — ваши записи появятся здесь.\n\n"
                "Если вы впервые обращаетесь в клинику, можно начать в Telegram."
            ),
            "actions": [
                {"label": "Начать в Telegram", "value": "telegram:register"},
                {"label": "Назад", "value": "telegram:welcome"},
            ],
        }
    return {
        "text": (
            "Здравствуйте! Помогу выбрать врача, узнать цены, записаться и подготовиться к приёму. "
            "Можно выбирать кнопки или писать своими словами.\n\n"
            "Если у вас есть кабинет на сайте, выберите «У меня уже есть кабинет», "
            "чтобы видеть здесь свои записи. Для первого обращения нажмите «Начать в Telegram».\n"
            "Оплата на стенде учебная, без списания денег."
        ),
        "actions": [
            {"label": "Начать в Telegram", "value": "telegram:register"},
            {"label": "У меня уже есть кабинет", "value": "telegram:link"},
        ],
    }


def _back_target(reply: dict[str, Any], command: str) -> str:
    """Use explicit screen targets so old Back buttons never repeat mutations."""
    values = [action["value"] for action in reply.get("actions", [])]
    if any(value.startswith("b:") for value in values):
        return "doctors"
    for value in values:
        if value.startswith(("reslot:", "cancel:")):
            return "visit:" + value.split(":")[1]
    parts = command.split(":")
    # Plan actions carry the current owned plan even when the answer followed
    # free text. Back only opens screens; it never repeats a payment action.
    plan_links = {value for value in values if re.fullmatch(r"plan:[a-f0-9]{32}", value)}
    if command == "plans":
        return "start"
    if any(value.startswith("plan_stage:") for value in values):
        return "plans"
    if len(plan_links) == 1 and "plans" in values:
        return plan_links.pop()
    if plan_links:
        return "start"
    if parts[0] in {"plan", "plan_stage", "plan_payment"}:
        return "plans"
    if parts[0] == "pricecat" and len(parts) == 3 and all(re.fullmatch(r"[0-9]{1,3}", part) for part in parts[1:]):
        page = int(parts[2])
        return f"pricecat:{parts[1]}:{page - 1}" if page else "prices"
    if parts[0] == "history" and len(parts) == 2 and re.fullmatch(r"[0-9]{1,6}", parts[1]):
        page = int(parts[1])
        return f"history:{page - 1}" if page else "visits"
    if command in {"book", "doctors", "prices", "visits", "plans", "help", "first_visit", "payment_help", "confirmation_help"}:
        return "start"
    if command == "history" or parts[0] == "visit":
        return "visits"
    visits = {value for value in values if value.startswith("visit:")}
    if len(visits) == 1:
        return visits.pop()
    if any(value.startswith(("pay:", "confirm:", "decline:")) for value in values):
        return f"visit:{reply['appointment_id']}" if reply.get("appointment_id") else "visits"
    if parts[0] == "service_info" and len(parts) == 2:
        target = f"service:{parts[1]}"
        return target if target in values else "doctors"
    if parts[0] in {"service", "s"}:
        return "doctors"
    if any(value.startswith("pricecat:") for value in values):
        return "prices" if command != "prices" else "start"
    return "start"


def navigation_reply(reply: dict[str, Any], command: str = "") -> dict[str, Any]:
    """Append compact, read-only navigation without altering domain actions."""
    result = {**reply, "actions": [dict(action) for action in reply.get("actions", [])]}
    actions = result["actions"]
    values = {action["value"] for action in actions}
    for label, value in (("Записаться", "book"), ("Мои записи", "visits")):
        if value not in values:
            actions.append({"label": label, "value": value, "row": "shortcuts"})
    if command != "start":
        actions.append({"label": "Назад", "value": _back_target(reply, command), "row": "navigation"})
        actions.append({"label": "В начало", "value": "start", "row": "navigation"})
    return result
