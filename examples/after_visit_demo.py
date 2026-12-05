#!/usr/bin/env python3
"""Rehearse the handoff from a synthetic clinic visit to a local payment agent."""

import argparse
import hashlib
import json
import os
import secrets
import shlex
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

import httpx


CLINIC_APP = Path(__file__).resolve().parents[1] / "app"
CLINIC_ID = "atlas"
SHOP = "quiet"
PHONE = "+7 900 000-14-35"
API = f"/api/clinics/{CLINIC_ID}"


class DemoError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise DemoError(message)


def bound_port(stack):
    listener = stack.enter_context(socket.socket())
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    return listener, f"http://127.0.0.1:{listener.getsockname()[1]}"


def stop(server):
    if server.poll() is None:
        server.terminate()
        try:
            server.wait(timeout=8)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()


def local_environment(**settings):
    environment = {
        key: os.environ[key]
        for key in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT")
        if key in os.environ
    }
    environment.update(PYTHON_DOTENV_DISABLED="1", PYTHONDONTWRITEBYTECODE="1", **settings)
    return environment


def launch(stack, client, app_dir, listener, origin, environment, name, python):
    inherited_socket = listener.fileno()
    server = subprocess.Popen(
        [python, "-m", "uvicorn", "main:app_factory", "--factory", "--fd", str(inherited_socket),
         "--no-access-log", "--log-level", "critical"],
        cwd=app_dir, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, pass_fds=(inherited_socket,),
    )
    stack.callback(stop, server)
    listener.close()
    deadline = time.monotonic() + 15
    while server.poll() is None and time.monotonic() < deadline:
        try:
            if client.get(origin + "/health", timeout=0.5).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    raise DemoError(f"Не запустилось приложение «{name}». Проверьте путь и зависимости Python.")


def api(client, method, url, expected=200, **options):
    try:
        response = client.request(method, url, **options)
    except httpx.TransportError:
        raise DemoError(f"Локальное приложение не ответило на {method}.") from None
    require(response.status_code == expected,
            f"{method}: локальное приложение вернуло HTTP {response.status_code}, ожидали {expected}.")
    return response.json()


def signed_in(client, origin, database, phone):
    from identity import IdentityStore
    from phone_auth import PhoneAuth

    url = origin + API
    token = api(client, "POST", url + "/sessions", expected=201)["token"]
    auth = {"Authorization": f"Bearer {token}"}
    challenge = api(client, "POST", url + "/phone/challenge", headers=auth,
                    json={"phone": phone})["challenge_id"]
    code = PhoneAuth(database).local_code(challenge)
    verified = api(client, "POST", url + "/phone/verify", headers=auth,
                   json={"challenge_id": challenge, "code": code})["token"]
    # Clear the automated login's cooldown in the temporary fixture only.
    # The presenter can now use the ordinary phone login immediately.
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("DELETE FROM phone_challenges WHERE id=? AND used=1", (challenge,))
    return IdentityStore(database).web_patient(CLINIC_ID, verified), {"Authorization": f"Bearer {verified}"}


def completed_visit(database, patient):
    from clinic_assistant import ClinicAssistant, MOSCOW
    from settings import PROFILES
    from treatment_plans import approve_plan, demo_plan, initialize

    now = datetime.now(MOSCOW)
    assistant = ClinicAssistant(database, PROFILES, clock=lambda: now - timedelta(days=2))
    try:
        offers = assistant.reply(CLINIC_ID, patient, "service:surgeon")
        selected = next(entry["value"] for entry in offers["actions"] if entry["value"].startswith("b:"))
        assistant.reply(CLINIC_ID, patient, selected)
        visit, = assistant.appointments(CLINIC_ID, patient)
        assistant.reply(CLINIC_ID, patient, f"confirm:{visit['id']}:{visit['revision']}")
        require(assistant.appointments(CLINIC_ID, patient)[0]["visit_status"] == "confirmed",
                "Не удалось создать подтверждённую запись в учебной базе.")
    finally:
        assistant.close()
    with closing(sqlite3.connect(database)) as db:
        initialize(db)
        approve_plan(db, CLINIC_ID, visit["id"], 1, **demo_plan(), is_demo=True)

    completed = datetime.fromisoformat(visit["starts_at"]) + timedelta(hours=1)
    return {
        "visit_id": visit["id"], "version": 1, "patient_id": patient,
        "patient_name": "Анна Соколова", "completed_at": completed.isoformat(), "confirmed": True,
        "advance_kopecks": 2_000_000,
        "stages": [
            {"position": 1, "date": (now + timedelta(days=30)).date().isoformat(),
             "amount_kopecks": 10_000_000},
            {"position": 2, "date": (now + timedelta(days=120)).date().isoformat(),
             "amount_kopecks": 22_000_000},
        ],
        "follow_up_at": (now - timedelta(minutes=1)).isoformat(),
    }


def embedded_chat(client, payment, embed_url):
    require(embed_url, "Кабинет не открыл встроенный чат.")
    embed = urlsplit(embed_url)
    require(f"{embed.scheme}://{embed.netloc}" == payment and embed.path == "/embed",
            "Кабинет вернул другой адрес встроенного чата.")
    require(client.get(embed_url).status_code == 200, "Встроенный чат недоступен.")
    chat_id = parse_qs(embed.query).get("chat", [None])[0]
    require(chat_id, "Встроенный чат не получил привязанный диалог.")
    return chat_id


def open_plan(client, clinic, payment, access, event, *, stage_balances=(100_000, 220_000)):
    visit, version = event["visit_id"], event["version"]
    path = f"{clinic}{API}/after-visit/{visit}/{version}/web"
    opened = api(client, "POST", path, headers=access)
    require(api(client, "POST", path, headers=access) == opened, "Повторный вход изменил диалог.")
    chat_id = embedded_chat(client, payment, opened["embed_url"])
    state = api(client, "GET", f"{payment}/api/chats/{chat_id}")
    plan = state["issued_plan"]
    require(plan["total"] == 340_000 and plan["advance"] == 20_000
            and tuple(part["amount"] for part in plan["stages"]) == stage_balances,
            "График платёжного сервиса отличается от утверждённых сумм.")
    return chat_id


def pay_in_telegram(client, payment, chat_id, payment_db, adapter, telegram_id, messages):
    with closing(sqlite3.connect(payment_db)) as db:
        require(db.execute("SELECT COUNT(*) FROM treatment_plans WHERE shop=? AND chat_id=?", (SHOP, chat_id))
                .fetchone()[0] == 1,
                "Событие создало больше одного плана.")
        require(db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0,
                "Платёж появился до согласия пациента.")
    for update_id, label in ((6, "Начать с 20 000 ₽"), (7, "Оплатить без сохранения карты")):
        button = next((item for item in telegram_buttons(messages) if item["text"] == label), {})
        require(button.get("callback_data"), f"В боте нет кнопки «{label}».")
        messages = deliver_update(adapter, telegram_update(update_id, telegram_id, callback=button["callback_data"]))
        expect_orders(payment_db, [])
    require(any(button.get("request_contact") for button in telegram_buttons(messages)),
            "После выбора оплаты без сохранения карты бот должен запросить контакт для чека.")
    require("способ оплаты сохранять не нужно" in telegram_text(messages),
            "Бот должен явно подтвердить выбранную оплату без сохранения карты.")
    contact = telegram_update(8, telegram_id, contact={
        "phone_number": "+79000001437", "user_id": telegram_id, "first_name": "Учебный пациент",
    })
    messages = deliver_update(adapter, contact)
    require(deliver_update(adapter, contact) == [], "Повтор контакта повторно запустил оплату.")
    links = [item["url"] for message in messages for item in message.get("entities", [])
             if item.get("type") == "text_link" and item.get("url")]
    links.extend(button["url"] for button in telegram_buttons(messages) if button.get("url"))
    chat_url = f"{payment}/api/chats/{chat_id}"
    pending = api(client, "GET", chat_url)
    expected_path = urlsplit(pending.get("payment_url") or "").path
    links = [urlsplit(link) for link in links if link.startswith(payment + "/")]
    link = next((item for item in links if item.path == expected_path and item.path.startswith("/demo/checkout/")), None)
    require(link is not None, "Бот не прислал ссылку на учебную оплату текущего аванса.")
    path = link.path + ("?" + link.query if link.query else "")
    page = client.get(payment + path)
    require(page.status_code == 200 and 'name="card"' in page.text,
            "Ссылка из бота не открыла учебную форму оплаты.")
    pending = {**pending, "payment_url": path}
    message_url = chat_url + "/messages"
    receipt = checkout_stage(client, payment, message_url, pending, received=20_000)
    expect_orders(payment_db, [(20_000, "succeeded", 1), (100_000, "scheduled", 0), (220_000, "scheduled", 0)])
    with closing(sqlite3.connect(payment_db)) as db:
        mode = db.execute("SELECT p.first_mode,p.automatic,p.method_id FROM plans p "
                          "JOIN orders o ON o.id=p.id WHERE o.chat_id=?", (chat_id,)).fetchone()
        require(mode == ("first", 0, None), "Оплата без сохранения карты включила автоматические списания.")
    return receipt


def checkout_stage(client, payment, message_url, state, *, received, previous_receipts=()):
    link = state["payment_url"]
    require(link and link.startswith("/demo/checkout/") and not urlsplit(link).netloc,
            "Ожидалась локальная учебная форма оплаты.")
    checkout = client.post(payment + link, data={"card": "4444"})
    require(checkout.status_code == 303, "Учебная форма не приняла платёж.")
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        state = api(client, "POST", message_url, json={"op": "check"})
        receipts = {item["number"] for item in state.get("receipts", [])
                    if item["status"] == "succeeded" and item["number"] and not item["refund_id"]}
        new_receipts = receipts - set(previous_receipts)
        if state.get("received") == received and len(new_receipts) == 1:
            require(set(previous_receipts) <= receipts, "В кабинете потерялся чек за предыдущий платёж.")
            return new_receipts.pop()
        time.sleep(0.25)
    raise DemoError(f"Учебная касса не подтвердила итог {received:,} ₽ и новый чек.".replace(",", " "))


def expect_orders(database, expected):
    with closing(sqlite3.connect(database)) as db:
        orders = db.execute("SELECT amount, status, verified_at IS NOT NULL FROM orders ORDER BY amount").fetchall()
    require(orders == expected, "В заказе некорректное число оплат или этапов.")


def pay_scheduled_stage(client, payment, chat_url, seller_auth, previous_receipts, *, amount, received):
    state = api(client, "GET", chat_url)
    part = next((item for item in state["schedule"] if item["status"] == "scheduled"), None)
    require(part and part["amount"] == amount and not state["payment_url"],
            "После оплаты должна ожидаться следующая часть по утверждённому графику.")
    api(client, "POST", f"{payment}/api/seller/approvals/{part['id']}", auth=seller_auth, json={"kind": "stage"})
    clock = api(client, "POST", payment + "/api/seller/time", auth=seller_auth,
                json={"to": "due", "plan": state["order_id"]})
    published = api(client, "GET", chat_url)
    require((published.get("payment_part") or {}).get("id") == part["id"] and published["payment_url"],
            "После подтверждения этапа не появилась ссылка на ожидаемую сумму.")
    receipt = checkout_stage(client, payment, chat_url + "/messages", published,
                             received=received, previous_receipts=previous_receipts)
    return clock["now"], receipt


class RehearsalBotAPI:
    bot_id = "1"

    def __init__(self):
        self.sent = []

    def call(self, method, payload):
        if method == "sendMessage":
            self.sent.append(payload)
            return {"message_id": len(self.sent)}
        if method == "answerCallbackQuery":
            return True
        if method == "getUpdates":
            return []
        raise AssertionError(method)


def telegram_update(update_id, sender, *, text=None, callback=None, contact=None):
    account = {"id": sender, "is_bot": False}
    message = {"message_id": update_id, "chat": {"id": sender, "type": "private"}}
    if callback is not None:
        return {"update_id": update_id, "callback_query": {
            "id": str(update_id), "from": account, "message": message, "data": callback,
        }}
    if contact is not None:
        return {"update_id": update_id, "message": {**message, "from": account, "contact": contact}}
    return {"update_id": update_id, "message": {**message, "from": account, "text": text}}


def deliver_update(adapter, update):
    start = len(adapter.api.sent)
    adapter.handle_update(update)
    adapter.flush()
    return adapter.api.sent[start:]


def telegram_buttons(messages):
    return [button for message in messages for key in ("inline_keyboard", "keyboard")
            for row in message.get("reply_markup", {}).get(key, []) for button in row]


def telegram_text(messages):
    return " ".join(" ".join(message["text"].split()) for message in messages).casefold()


def notifications(adapter, clock):
    clock[0] += 61
    start = len(adapter.api.sent)
    adapter.queue_reminders()
    adapter.flush()
    return adapter.api.sent[start:]


def restarted_adapter(adapter, clock):
    return type(adapter)(
        adapter.clinic, adapter.assistant, adapter.identities,
        type(adapter.store)(adapter.store.path, adapter.store.scope), adapter.api,
        after_visit=adapter.after_visit, clock=lambda: clock[0],
    )


def check_receipt_notification(adapter, clock, telegram_id, receipt, amount):
    sent = notifications(adapter, clock)
    amount_text = f"{amount:,} ₽".replace(",", " ")
    require(len(sent) == 1 and str(sent[0]["chat_id"]) == str(telegram_id)
            and amount_text in telegram_text(sent) and f"чек № {receipt}".casefold() in telegram_text(sent),
            "После сверки бот должен сам прислать владельцу сумму и новый чек.")
    require(notifications(adapter, clock) == [], "Повторный опрос продублировал чек.")
    require(notifications(restarted_adapter(adapter, clock), clock) == [],
            "Перезапуск бота повторно отправил ранее доставленный чек.")


def check_silent_patient(client, clinic, payment, config, clinic_db, payment_db, event_auth, seller_auth):
    from after_visit import AfterVisit
    from clinic_assistant import ClinicAssistant
    from identity import IdentityStore
    from settings import PROFILES
    from telegram_bot import TelegramAdapter, TelegramStore

    telegram_id = 81435003
    identity = IdentityStore(clinic_db)
    patient = identity.telegram_patient(CLINIC_ID, str(telegram_id))
    event = completed_visit(clinic_db, patient)
    api(client, "POST", clinic + API + "/after-visit/events", headers=event_auth, json=event)
    transport = RehearsalBotAPI()
    clock = [time.monotonic()]
    with closing(ClinicAssistant(clinic_db, PROFILES)) as assistant:
        adapter = TelegramAdapter(
            CLINIC_ID, assistant, identity, TelegramStore(clinic_db, f"{transport.bot_id}:{CLINIC_ID}"),
            transport, after_visit=AfterVisit(clinic_db, configs=config, client=client), clock=lambda: clock[0],
        )
        first = notifications(adapter, clock)
        require(len(first) == 1 and str(first[0]["chat_id"]) == str(telegram_id)
                and "как прошла консультация" in telegram_text(first),
                "Молчавший пациент должен сначала получить одно сообщение после консультации.")
        require(notifications(adapter, clock) == [], "Первое уведомление пришло повторно.")
        # The teaching clock advances to 10:00 Moscow. Two steps cross the
        # clinic's offer hour on the day after the initial notification.
        for _ in range(2):
            now = api(client, "POST", payment + "/api/seller/time", auth=seller_auth,
                      json={"to": "tomorrow"})["now"]
        adapter.after_visit = AfterVisit(clinic_db, configs=config, client=client,
                                        clock=lambda: datetime.fromtimestamp(now, timezone.utc))
        offer = notifications(adapter, clock)
        require(len(offer) == 1 and str(offer[0]["chat_id"]) == str(telegram_id)
                and "306 000 ₽" in telegram_text(offer) and "340 000 ₽" in telegram_text(offer),
                "После молчания бот должен отправить одно предложение с утверждённой скидкой 10%.")
        require(any(button.get("callback_data") for button in telegram_buttons(offer)),
                "Предложение должно давать возможность ответить в том же боте.")
        require(notifications(adapter, clock) == [], "Повторный опрос продублировал предложение.")
        require(notifications(restarted_adapter(adapter, clock), clock) == [],
                "Перезапуск бота повторно отправил предложение молчавшему пациенту.")
        now = api(client, "POST", payment + "/api/seller/time", auth=seller_auth,
                  json={"to": "tomorrow"})["now"]
        require(notifications(adapter, clock) == [], "На следующий день бот снова отправил предложение.")
    with closing(sqlite3.connect(payment_db)) as db:
        plan = db.execute("SELECT chat_id FROM treatment_plans WHERE shop=? AND telegram_chat=?",
                          (SHOP, str(telegram_id))).fetchone()
        require(plan == (None,), "Опрос уведомлений открыл разговор за молчавшего пациента.")
        require(db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0,
                "Предложение после молчания создало платёж до согласия пациента.")
    print("passed · после полного молчания одно предложение клиники, повтор и перезапуск без дублей")


def check_telegram(client, clinic, payment, config, clinic_db, payment_db, event_auth, seller_auth):
    from after_visit import AfterVisit
    from clinic_assistant import ClinicAssistant
    from identity import IdentityStore
    from settings import PROFILES
    from telegram_bot import TelegramAdapter, TelegramStore

    owner_tg, stranger_tg = 81435001, 81435002
    owner, access = signed_in(client, clinic, clinic_db, "+7 900 000-14-37")
    identity = IdentityStore(clinic_db)
    stranger = identity.telegram_patient(CLINIC_ID, str(stranger_tg))
    transport = RehearsalBotAPI()
    store = TelegramStore(clinic_db, f"{transport.bot_id}:{CLINIC_ID}")
    assistant = ClinicAssistant(clinic_db, PROFILES)
    clock = [time.monotonic()]
    with closing(assistant):
        adapter = TelegramAdapter(CLINIC_ID, assistant, identity, store, transport,
                                  after_visit=AfterVisit(clinic_db, configs=config, client=client),
                                  clock=lambda: clock[0])
        invitation = api(client, "POST", clinic + API + "/link", headers=access)["code"]
        deliver_update(adapter, telegram_update(1, owner_tg, text="/start " + invitation))
        require(identity.lookup_telegram(CLINIC_ID, str(owner_tg)) == owner,
                "Telegram связался с другим профилем.")
        deliver_update(adapter, telegram_update(2, stranger_tg, text="/start " + invitation))
        require(identity.lookup_telegram(CLINIC_ID, str(stranger_tg)) == stranger,
                "Чужой Telegram смог занять связанную учётную запись.")

        event = completed_visit(clinic_db, owner)
        path = clinic + API + "/after-visit"
        api(client, "POST", path + "/events", headers=event_auth, json=event)
        received = api(client, "GET", path, headers=access)["followups"]
        require(len(received) == 1 and received[0]["visit_id"] == event["visit_id"]
                and received[0]["native_telegram"] is True,
                "Связанный профиль не получил уведомление для бота АТЛАС.")
        start = len(transport.sent)
        for _ in range(2):
            adapter.queue_reminders()
            adapter.flush()
        notices = transport.sent[start:]
        require(len(notices) == 1 and str(notices[0]["chat_id"]) == str(owner_tg),
                "Бот АТЛАС должен отправить одно уведомление владельцу.")
        button = next((item for item in telegram_buttons(notices)
                       if item["text"] == "Ответить куратору"), {})
        callback = button.get("callback_data")
        require(callback and not button.get("url"),
                "Уведомление должно открывать куратора в боте АТЛАС.")

        rejected = deliver_update(adapter, telegram_update(3, stranger_tg, callback=callback))
        require("340 000" not in telegram_text(rejected), "Бот показал план чужому аккаунту.")
        first_answer = "340 тысяч сразу не потяну. Сколько нужно сейчас, чтобы оставить дату?"
        opening_update = telegram_update(4, owner_tg, text=first_answer)
        opened = deliver_update(adapter, opening_update)
        require("что останавливает" in telegram_text(opened),
                "Безмодельный куратор должен уточнить причину и сохранить свободный ответ пациента.")
        require(deliver_update(adapter, opening_update) == [],
                "Бот дважды обработал свободный ответ на первое уведомление.")
        # This rehearsal deliberately disables the LLM. Follow its clarifying
        # question as a patient; semantic recognition needs a separate live check.
        clarified = deliver_update(adapter, telegram_update(5, owner_tg, text="Дорого"))
        require("20 000" in telegram_text(clarified),
                "После уточнения причины куратор должен назвать первый платёж 20 000 ₽.")

        chat_id = open_plan(client, clinic, payment, access, event)
        chat_url = f"{payment}/api/chats/{chat_id}"
        history = api(client, "GET", chat_url)["messages"]
        require(sum(message["role"] == "user" and message["text"] == first_answer for message in history) == 1,
                "Первый ответ Telegram должен сохраниться один раз в общей истории кабинета.")
        require(sum(message["role"] == "user" and message["text"] == "Дорого" for message in history) == 1,
                "Уточнение пациента должно сохраниться в том же разговоре.")
        receipt = pay_in_telegram(client, payment, chat_id, payment_db, adapter, owner_tg, clarified)
        check_receipt_notification(adapter, clock, owner_tg, receipt, 20_000)
        question = "За что у меня списали деньги?"
        update = telegram_update(9, owner_tg, text=question)
        answer = telegram_text(deliver_update(adapter, update))
        require(all(fragment in answer for fragment in ("20 000 ₽", "аванс", "операци", "имплантаци")),
                "Ответ бота о списании должен назвать сумму, аванс и конкретный этап.")
        require(f"чек № {receipt}".casefold() in answer,
                "Ответ бота о списании должен назвать тот же номер чека, что и кабинет.")
        require(deliver_update(adapter, update) == [], "Один Telegram-апдейт обработан дважды.")

        state = api(client, "GET", chat_url)
        history = state["messages"]
        require(sum(message["role"] == "user" and message["text"] == question for message in history) == 1,
                "Реплика Telegram не сохранилась один раз в общей истории.")
        require(state["received"] == 20_000, "Вопрос о платеже изменил сумму оплаты.")
        menu = deliver_update(adapter, telegram_update(10, owner_tg, text="В начало"))
        require(any("мои записи" in button["text"].casefold() for button in telegram_buttons(menu)),
                "Бот не вернул пациента в главное меню.")
        deliver_update(adapter, telegram_update(11, owner_tg, text="Какие услуги есть в клинике?"))
        require(api(client, "GET", chat_url)["messages"] == history,
                "После возврата в меню бот продолжил писать в платёжный чат.")

        now, second_receipt = pay_scheduled_stage(
            client, payment, chat_url, seller_auth, [receipt], amount=100_000, received=120_000,
        )
        require(now >= datetime.now().timestamp() + 14 * 86400,
                "Учебная перемотка не пересекла 14-дневный срок ссылки на план.")
        require(open_plan(client, clinic, payment, access, event, stage_balances=(0, 220_000)) == chat_id,
                "После оплаты этапа кабинет открыл другой диалог.")
        # The clinic server has no demo clock endpoint. Verify the same cabinet
        # domain handler and Telegram adapter with its injectable test clock.
        advanced = AfterVisit(clinic_db, configs=config, client=client,
                              clock=lambda: datetime.fromtimestamp(now, timezone.utc))
        reopened = advanced.open_web(CLINIC_ID, owner, event["visit_id"], event["version"])
        require(embedded_chat(client, payment, reopened["embed_url"]) == chat_id,
                "Клиника потеряла оплаченную историю после истечения ссылки.")
        adapter.after_visit = advanced
        check_receipt_notification(adapter, clock, owner_tg, second_receipt, 100_000)
        deliver_update(adapter, telegram_update(12, owner_tg, callback=callback))
        question = "За что списали 100 тысяч?"
        update = telegram_update(13, owner_tg, text=question)
        answer = telegram_text(deliver_update(adapter, update))
        require(all(fragment in answer for fragment in
                    ("100 000 ₽", "операци", "имплантаци", f"чек № {second_receipt}".casefold())),
                "Telegram не назвал сумму, этап и номер чека именно второй оплаты.")
        require("20 000 ₽" not in answer and f"чек № {receipt}".casefold() not in answer,
                "Бот перепутал второй платёж с авансом.")
        require(deliver_update(adapter, update) == [], "Telegram повторно обработал вопрос о втором платеже.")
        state = api(client, "GET", chat_url)
        require(state["received"] == 120_000 and state["plan"]["remaining"] == 220_000,
                "После второго платежа должно быть получено 120 000 ₽, остаток 220 000 ₽.")
        require(sum(message["role"] == "user" and message["text"] == question for message in state["messages"]) == 1,
                "Повтор вопроса о втором платеже создал дубликат в общей истории.")
        again = telegram_text(deliver_update(adapter, telegram_update(14, owner_tg, text=question)))
        require(f"чек № {second_receipt}".casefold() in again,
                "При новом вопросе бот не повторил номер чека второй оплаты.")

        question = "За что у меня два платежа?"
        update = telegram_update(15, owner_tg, text=question)
        answer = telegram_text(deliver_update(adapter, update))
        require(all(fragment in answer for fragment in (
            "20 000 ₽", "аванс", "100 000 ₽", "операци", "имплантаци", "220 000 ₽",
            f"чек № {receipt}".casefold(), f"чек № {second_receipt}".casefold(),
        )), "Ответ о двух платежах должен объяснить аванс и операцию, показать оба чека и остаток.")
        require(deliver_update(adapter, update) == [], "Бот повторно обработал вопрос о двух платежах.")
        state = api(client, "GET", chat_url)
        require(state["received"] == 120_000 and state["plan"]["remaining"] == 220_000,
                "Вопрос о двух платежах изменил суммы плана.")
        require(sum(message["role"] == "user" and message["text"] == question for message in state["messages"]) == 1,
                "Вопрос о двух платежах потерялся или продублировался в общей истории.")
        expect_orders(payment_db, [(20_000, "succeeded", 1), (100_000, "succeeded", 1), (220_000, "scheduled", 0)])
        with closing(sqlite3.connect(payment_db)) as db:
            require(db.execute("SELECT COUNT(*) FROM demo_operations WHERE kind='payment'").fetchone()[0] == 2,
                    "Вопрос о двух платежах создал новую оплату.")

        now, third_receipt = pay_scheduled_stage(
            client, payment, chat_url, seller_auth, [receipt, second_receipt],
            amount=220_000, received=340_000,
        )
        adapter.after_visit = AfterVisit(clinic_db, configs=config, client=client,
                                        clock=lambda: datetime.fromtimestamp(now, timezone.utc))
        check_receipt_notification(adapter, clock, owner_tg, third_receipt, 220_000)
        reopened = adapter.after_visit.open_web(CLINIC_ID, owner, event["visit_id"], event["version"])
        require(embedded_chat(client, payment, reopened["embed_url"]) == chat_id,
                "После полной оплаты кабинет потерял общий диалог.")
        question = "За что списали 220 тысяч?"
        answer = telegram_text(deliver_update(adapter, telegram_update(16, owner_tg, text=question)))
        require(all(fragment in answer for fragment in
                    ("220 000 ₽", "корон", f"чек № {third_receipt}".casefold())),
                "Бот не назвал коронки и номер чека последнего платежа.")
        state = api(client, "GET", chat_url)
        require(state["received"] == 340_000 and state["plan"]["remaining"] == 0,
                "После последнего платежа кабинет должен показывать 340 000 ₽ и нулевой остаток.")

    expect_orders(payment_db, [(20_000, "succeeded", 1), (100_000, "succeeded", 1), (220_000, "succeeded", 1)])
    with closing(sqlite3.connect(payment_db)) as db:
        plan = db.execute("SELECT telegram_chat FROM treatment_plans WHERE shop=? AND chat_id=?",
                          (SHOP, chat_id)).fetchone()
        require(plan == (str(owner_tg),), "План потерял связь с владельцем или разговором кабинета.")
        chats = db.execute("SELECT telegram_chat,chat_id FROM buyer_tg_chats WHERE shop=?",
                           (SHOP,)).fetchall()
        require(chats == [(owner_tg, chat_id)], "Telegram открыл другой чат или принял чужой аккаунт.")
        require(db.execute("SELECT COUNT(*) FROM demo_operations WHERE kind='payment'").fetchone()[0] == 3,
                "Вопрос о платеже или повторная доставка создали лишнюю операцию.")
    print("passed · бот АТЛАС, свободный ответ после уведомления, чужой аккаунт отклонён, общая история")
    print("passed · аванс 20 000 ₽ через кнопки АТЛАС без сохранения карты, контакт, оплата и чек")
    print("passed · после перемотки кабинет и Telegram открыли прежнюю историю, этап 100 000 ₽ оплачен")
    print("passed · бот объяснил оба платежа и назвал оба чека, получено 120 000 ₽, остаток 220 000 ₽")
    print("passed · коронки оплачены на 220 000 ₽, три чека, получено 340 000 ₽, остаток 0 ₽")
    print("passed · все три чека доставлены без входящей реплики, повтор и перезапуск без дублей")


def rehearse(args, stack, client, directory):
    clinic_db = directory / "clinic.sqlite3"
    payment_db = directory / "payment.sqlite3"
    payment_socket, payment = bound_port(stack)
    clinic_socket, clinic = bound_port(stack)
    plan_key, event_key = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    seller_password = secrets.token_urlsafe(32)
    payment_environment = local_environment(**{
        "DATABASE_PATH": str(payment_db),
        "PUBLIC_BASE_URL": payment,
        "PORT": str(urlsplit(payment).port),
        "SELLER_PASSWORD": seller_password,
        "YOOKASSA_DEMO": "1",
        "YOOKASSA_TEST_SHOW": "0",
        "YOOKASSA_MCP_SHOP": SHOP,
        "YOOKASSA_MCP_URL": payment + "/demo/mcp",
        "PRIMARY_CLINIC_PLAN_KEY_SHA256": hashlib.sha256(plan_key.encode()).hexdigest(),
        "PRIMARY_CLINIC_NAME": "АТЛАС",
        "LLM_DAILY_BUDGET_RUB": "0",
    })
    launch(stack, client, args.payment_app, payment_socket, payment,
           payment_environment, "Первый шаг", args.payment_python)
    shops = api(client, "GET", payment + "/api/shops")["shops"]
    require(any(shop["id"] == SHOP and shop["name"] == "АТЛАС" for shop in shops),
            "Платёжный чат должен показывать название клиники АТЛАС.")
    integration = client.get(payment + "/api/clinic-integration", headers={"X-Seller-Key": plan_key})
    require(integration.status_code == 200,
            "Каталог --payment-app должен содержать версию «Первого шага» с интеграцией клиники.")
    capabilities = integration.json()
    require(capabilities.get("shop") == SHOP and capabilities.get("sandbox") is True
            and capabilities.get("clinic_followup") is True,
            "Платёжное приложение не подтвердило учебный магазин для сопровождения клиники.")
    if args.check:
        require(all(capabilities.get(item) is True for item in
                    ("verified_telegram_chat", "clinic_web_chat", "native_telegram", "native_notifications")),
                "Платёжное приложение не подтвердило общий чат кабинета и бота АТЛАС.")
    config = {CLINIC_ID: {
        "base_url": payment, "shop": SHOP, "plan_key": plan_key, "event_key": event_key,
    }}
    clinic_environment = local_environment(**{
        "CLINIC_DB_PATH": str(clinic_db),
        "FIRST_STEP_CLINICS": json.dumps(config),
    })
    launch(stack, client, CLINIC_APP, clinic_socket, clinic, clinic_environment, "АТЛАС", sys.executable)
    patient, access = signed_in(client, clinic, clinic_db, PHONE)
    event = completed_visit(clinic_db, patient)
    path = clinic + API + "/after-visit"
    require(api(client, "GET", path, headers=access)["followups"] == [],
            "Уведомление появилось до подтверждения завершённого визита.")
    if args.check:
        api(client, "POST", path + "/events", expected=401, json=event)
    event_auth = {"X-Clinic-Event-Key": event_key}
    first = api(client, "POST", path + "/events", headers=event_auth, json=event)
    require(first["status"] == "scheduled", "Событие не поставлено в расписание.")
    require(api(client, "POST", path + "/events", headers=event_auth, json=event) == first,
            "Повтор события изменил расписание.")
    followups = api(client, "GET", path, headers=access)["followups"]
    require(len(followups) == 1 and followups[0]["visit_id"] == event["visit_id"],
            "Пациент должен получить одно уведомление о своём плане.")
    if args.check:
        _, stranger_access = signed_in(client, clinic, clinic_db, "+7 900 000-14-36")
        require(api(client, "GET", path, headers=stranger_access)["followups"] == [],
                "Другому пациенту вернулся чужой план.")
        web = f"{path}/{event['visit_id']}/{event['version']}/web"
        api(client, "POST", web, expected=401)
        api(client, "POST", web, expected=404, headers=stranger_access)
        require(followups[0].get("native_telegram") is not True,
                "Пациенту без Telegram предложено открыть план в боте.")
        open_plan(client, clinic, payment, access, event)
        print("passed · событие МИС, одно уведомление, доступ владельца, нативный чат кабинета")
        check_silent_patient(client, clinic, payment, config, clinic_db, payment_db,
                             event_auth, ("seller", seller_password))
        check_telegram(client, clinic, payment, config, clinic_db, payment_db, event_auth, ("seller", seller_password))
        return
    print(f"Кабинет АТЛАС: {clinic}/cabinet?clinic=atlas", flush=True)
    print(f"Нажмите «Войти», укажите учебный телефон {PHONE} и нажмите «Получить код».", flush=True)
    print("Скопируйте «Идентификатор запроса» в этот терминал и нажмите Enter.", flush=True)
    print("Введите полученные 6 цифр в поле «Код из терминала» и нажмите «Войти».", flush=True)
    print("Нажмите «Ответить куратору», выберите первый платёж и оплатите учебной картой 4444.", flush=True)
    print("Вернитесь в чат за чеком. Ctrl+C завершает репетицию.",
          flush=True)
    from phone_auth import PhoneAuth
    phones = PhoneAuth(clinic_db)
    for line in sys.stdin:
        challenge = line.strip()
        if challenge:
            try:
                print("Учебный код", phones.local_code(challenge), flush=True)
            except ValueError:
                print("Идентификатор недействителен. Запросите новый код в кабинете.", flush=True)
    # A supervised run can keep stdin closed and read codes in a separate terminal.
    code_script = shlex.quote(str(CLINIC_APP / "phone_auth.py"))
    print(f"PYTHON_DOTENV_DISABLED=1 CLINIC_DB_PATH={shlex.quote(str(clinic_db))} {shlex.quote(sys.executable)} "
          f"{code_script} --code CHALLENGE_ID", flush=True)
    while True:
        time.sleep(60)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payment-app", type=Path, required=True, help="каталог app платёжного checkout с интеграцией клиники")
    parser.add_argument("--payment-python", default=sys.executable, help="Python с зависимостями «Первого шага»")
    parser.add_argument("--check", action="store_true", help="проверить оплату и связанный Telegram, затем остановить приложения")
    args = parser.parse_args()
    args.payment_app = args.payment_app.resolve()
    if not all((args.payment_app / file).is_file() for file in ("main.py", "seller.py", "demo.py")):
        parser.error("--payment-app должен указывать на каталог app платёжного checkout")
    sys.path.insert(0, str(CLINIC_APP))
    try:
        with ExitStack() as stack:
            directory = Path(stack.enter_context(TemporaryDirectory(prefix="after-visit-demo-")))
            client = stack.enter_context(httpx.Client(trust_env=False, timeout=10, follow_redirects=False))
            rehearse(args, stack, client, directory)
    except DemoError as error:
        parser.exit(1, f"failed · {error}\n")
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
