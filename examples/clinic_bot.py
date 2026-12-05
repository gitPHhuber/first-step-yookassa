"""Демо-бот клиники доктора Смирнова. Запуск: app/.venv/bin/python examples/clinic_bot.py."""

import argparse
import os
import re
from pathlib import Path

import httpx

MENU = {
    "Записаться": "Запись в клинику доктора Смирнова.\nПозвоните в регистратуру: +7 000 000-00-00.\nПн–сб, 09:00–19:00.",
    "Врачи": "Ведём приём по записи.\nТерапевт, хирург и врач реабилитации.\nРасписание уточнит регистратура.",
    "Адрес": "Клиника доктора Смирнова.\nУчебный адрес: Береговая улица, 10.\nВход с улицы, ориентир — вывеска клиники.",
}
START = re.compile(r"^/start(?:@[A-Za-z0-9_]{5,32})?\s+([A-Za-z0-9_-]{1,64})$")


def keyboard(rows):
    return {"inline_keyboard": [[
        {"text": button["text"], "callback_data": button["callback"]} if "callback" in button else button
        for button in row
    ] for row in rows]}


def handle(update, telegram, service, mini_app):
    query = update.get("callback_query")
    message = query.get("message", {}) if query else update.get("message", {})
    chat = message.get("chat", {})
    if chat.get("type") != "private":
        return
    chat_id = chat["id"]

    def send(text, markup=None, entities=None):
        data = {"chat_id": chat_id, "text": text}
        if markup:
            data["reply_markup"] = markup
        if entities:
            data["entities"] = entities
        telegram("sendMessage", data)

    if query:
        if query["from"]["id"] != chat_id:
            return
        telegram("answerCallbackQuery", {"callback_query_id": query["id"]})
        data = {"callback": query["data"]}
    elif contact := message.get("contact"):
        phone = contact.get("phone_number", "")
        if (message.get("from", {}).get("id") != chat_id or contact.get("user_id") != chat_id
                or not re.fullmatch(r"\+?[1-9][0-9]{6,14}", phone)):
            return
        data = {"phone": "+" + phone.lstrip("+")}
    else:
        text = message.get("text", "").strip()
        if text == "/menu":
            send("Здравствуйте! Чем помочь?", {"resize_keyboard": True, "keyboard": [
                [{"text": title} for title in MENU],
                [{"text": "Оплата по частям", "web_app": {"url": mini_app}}],
            ]})
            return
        if text in MENU:
            send(MENU[text])
            return
        if not text:
            return
        start = START.fullmatch(text)
        data = {"start": start.group(1)} if start else {"text": text}
        if start or text == "/start":
            data["first_name"] = message.get("from", {}).get("first_name")

    try:
        response = service.post("/api/bot/turn", json={"chat_id": str(chat_id), **data})
        result = response.json()
        if response.is_error:
            send(result.get("detail", "Попробуйте ещё раз."))
            return
        for answer in result["messages"]:
            markup = None
            if answer.get("buttons"):
                markup = keyboard(answer["buttons"])
            elif answer.get("contact_button"):
                markup = {"keyboard": [[{"text": answer["contact_button"], "request_contact": True}]],
                          "resize_keyboard": True, "one_time_keyboard": True}
            elif answer.get("remove_keyboard"):
                markup = {"remove_keyboard": True}
            send(answer["text"], markup, answer.get("entities"))
    except (httpx.HTTPError, ValueError):
        send("Помощник временно недоступен. Попробуйте ещё раз.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--set-menu", action="store_true", help="Установить кнопку Mini App в меню бота")
    args = parser.parse_args()
    token = os.getenv("CLINIC_BOT_TOKEN", "").strip()
    if not token:
        path = Path.home() / "yk-tg-bot-token.txt"
        token = path.read_text().strip() if path.is_file() else ""
    base = os.getenv("CLINIC_SERVICE_URL", "").rstrip("/")
    key = os.getenv("CLINIC_SHOP_KEY", "")
    mini_app = os.getenv("CLINIC_MINI_APP_URL") or base + "/tg?shop=quiet"
    if (not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token)
            or not base.startswith(("http://", "https://")) or not key or not mini_app.startswith("https://")):
        parser.exit(2, "Задайте токен, CLINIC_SERVICE_URL, CLINIC_SHOP_KEY и HTTPS-адрес мини-приложения.\n")

    with (httpx.Client(base_url="https://api.telegram.org/bot" + token + "/", timeout=35) as bot,
          httpx.Client(base_url=base, headers={"Authorization": "Bearer " + key}, timeout=25) as service):
        def telegram(method, data):
            try:
                reply = bot.post(method, json=data)
                result = reply.json()
            except (httpx.HTTPError, ValueError):
                raise RuntimeError(f"Вызов Telegram {method} не выполнен.") from None
            if reply.is_error or not result.get("ok"):
                raise RuntimeError(f"Telegram отклонил {method} (HTTP {reply.status_code}).")
            return result["result"]

        try:
            profile = telegram("getMe", {})
            print("Бот: @" + profile["username"], flush=True)
            if args.set_menu:
                telegram("setChatMenuButton", {"menu_button": {
                    "type": "web_app", "text": "Мой план", "web_app": {"url": mini_app},
                }})
            offset = 0
            while True:
                updates = telegram("getUpdates", {
                    "offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"],
                })
                for update in updates:
                    handle(update, telegram, service, mini_app)
                    offset = update["update_id"] + 1
        except KeyboardInterrupt:
            return
        except RuntimeError as error:
            parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
