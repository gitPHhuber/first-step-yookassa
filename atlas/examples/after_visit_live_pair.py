#!/usr/bin/env python3
"""Supervised two-payment rehearsal against the hackathon MCP, never production.

Default / --check / --preflight only validates local configuration; no processes,
network, model calls or payments are started. Credentials come ONLY from the
caller's environment, never a dotenv file. A real run requires --live and a TTY.

Run with the clinic's Python and --payment-app /path/to/payment/app. Optionally
set --payment-python. --first-text, --second-text and --receipt-text accept the
operator's own patient phrases. The operator confirms each exact amount and
completes the genuine hosted checkout with the hackathon TEST card. This script
never fills the card form or simulates its success. A private loopback page shows
the checkout link without printing its bearer URL. Telegram uses the actual
ATLAS adapter with an in-memory transport: no messages to real users are sent.

Ctrl+C stops all owned processes. The private temporary run directory survives;
--live --resume DIR continues with the SAME databases, ports and request ledger.
Uncertain model turns / payment creation are not automatically repeated. Do not
start a fresh run to recover an uncertain operation. No automatic card mandate
is created; the third (220,000 RUB) stage stays unconfirmed. The second due date
is brought forward using the ordinary seller API, only in this isolated plan.
This verifies two payments, not automatic debits or real Telegram delivery.
"""

import argparse
import fcntl
import hashlib
import html
import json
import os
import re
import secrets
import socket
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, closing
from datetime import datetime
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from after_visit_demo import (
    API, CLINIC_APP, CLINIC_ID, PHONE, SHOP, DemoError, RehearsalBotAPI, api,
    completed_visit, deliver_update, embedded_chat, launch, local_environment,
    require, signed_in, telegram_buttons, telegram_text, telegram_update,
)


MCP_URL = "https://mcp.yookassa.ru/hackathon"
TEST_SHOP = "1548793"
MODEL_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
AMOUNTS = (20_000, 100_000)
MAX_CALLS = 6
BUDGET_RUB = Decimal("2")
TELEGRAM_ID = 81435001  # A synthetic identity, never an actual Telegram target.
MODEL_ENV = ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_PROXY", "LLM_USD_RUB",
             "LLM_INPUT_USD_PER_M", "LLM_OUTPUT_USD_PER_M", "LLM_CACHED_USD_PER_M")


def configured_environment(source):
    """Allowlist configuration without printing or persisting any credential."""
    required = ("YOOKASSA_MCP_URL", "YOOKASSA_MCP_TOKEN", "YOOKASSA_SHOP_ID",
                "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL",
                "LLM_INPUT_USD_PER_M", "LLM_OUTPUT_USD_PER_M")
    missing = [key for key in required if not source.get(key, "").strip()]
    require(not missing, "Не заданы переменные: " + ", ".join(missing))
    require(source["YOOKASSA_MCP_URL"] == MCP_URL,
            "Разрешён только точный endpoint MCP хакатона.")
    require(source["YOOKASSA_SHOP_ID"] == TEST_SHOP,
            "Разрешён только выделенный тестовый магазин хакатона.")
    require(source["LLM_BASE_URL"].rstrip("/") == MODEL_URL,
            "Для этой проверки разрешён только официальный совместимый endpoint Gemini.")
    for key in ("LLM_INPUT_USD_PER_M", "LLM_OUTPUT_USD_PER_M", "LLM_USD_RUB"):
        try:
            number = Decimal(source.get(key) or "100")
            require(number.is_finite() and number > 0, f"Нужна положительная ставка {key}.")
        except InvalidOperation:
            raise DemoError(f"Некорректная ставка {key}.") from None
    if source.get("LLM_CACHED_USD_PER_M"):
        try:
            cached = Decimal(source["LLM_CACHED_USD_PER_M"])
            require(cached.is_finite() and cached >= 0, "Нужна конечная неотрицательная ставка кеша.")
        except InvalidOperation:
            raise DemoError("Некорректная ставка кеша.") from None
    result = {key: source[key] for key in (*required, *MODEL_ENV) if source.get(key)}
    # No REST secret, Telegram tokens, inherited database paths or public origin.
    result.update(YOOKASSA_DEMO="0", YOOKASSA_TEST_SHOW="1", YOOKASSA_MCP_SHOP=SHOP,
                  PRIMARY_CLINIC_NAME="АТЛАС", LLM_DAILY_SHOP_CALLS=str(MAX_CALLS))
    return result


def valid_phrase(text, environment):
    require(5 <= len(text.strip()) <= 500 and not re.search(r"https?://|t\.me/", text, re.I),
            "Реплика: 5–500 знаков, без ссылок.")
    for key in ("YOOKASSA_MCP_TOKEN", "LLM_API_KEY", "LLM_PROXY"):
        value = environment.get(key, "")
        require(not value or value not in text, "Реплика не должна содержать настройки доступа.")
    require(not re.search(r"(?<!\d)(?:\d[ -]?){12,19}(?!\d)", text),
            "Номер карты вводится только на странице ЮKassa, не в реплику модели.")
    return text.strip()


def rows(database, query, parameters=()):
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(query, parameters)]


def usage(database):
    if not database.exists():
        return 0, Decimal(0)
    entries = rows(database, "SELECT cost_rub,reserved_microrub FROM model_usage")
    # Missing usage / interrupted requests retain their reservation; never pretend
    # they were free or reset counters on a resumed run (including across midnight).
    charged = sum((Decimal(row["cost_rub"]) if row["cost_rub"] is not None
                   else Decimal(row["reserved_microrub"]) / 1_000_000 for row in entries), Decimal(0))
    return len(entries), charged


def remaining_limits(database):
    calls, charged = usage(database)
    require(calls <= MAX_CALLS and charged <= BUDGET_RUB, "Превышен бюджет изолированного прогона.")
    # max_calls=0 means unlimited in the application, hence a positive cap and a
    # zero money budget when no calls remain. Existing daily spend can make this
    # conservative on resume, which is preferable to resetting the real budget.
    return {"LLM_MAX_CALLS": str(max(1, MAX_CALLS - calls)),
            "LLM_DAILY_BUDGET_RUB": str(max(Decimal(0), BUDGET_RUB - charged)
                                        if calls < MAX_CALLS else Decimal(0))}


def safety_snapshot(database):
    orders = rows(database, "SELECT id,chat_id,shop,amount,status,verified_at FROM orders")
    require(not orders or sorted(row["amount"] for row in orders) == [20_000, 100_000, 220_000],
            "В изолированной базе должен быть только исходный план 20/100/220 тыс. ₽.")
    require(all(row["shop"] == SHOP for row in orders)
            and len({row["chat_id"] for row in orders}) <= 1, "Обнаружен посторонний план.")
    attempts = rows(database, "SELECT a.mode,a.status,a.mandate_id,o.amount FROM attempts a "
                    "JOIN orders o ON o.id=a.order_id")
    require(len(attempts) <= 2 and len({row["amount"] for row in attempts}) == len(attempts)
            and all(row["amount"] in AMOUNTS and row["mode"] in {"first", "link"}
                    and row["mandate_id"] is None for row in attempts),
            "Допускаются только две разные попытки на 20 000 и 100 000 ₽ по ссылке.")
    require(not rows(database, "SELECT id FROM plans WHERE automatic<>0 OR method_id IS NOT NULL")
            and not rows(database, "SELECT id FROM mandates")
            and not rows(database, "SELECT id FROM refunds"), "В прогоне запрещены автосписания и возвраты.")
    require(not rows(database, "SELECT i.id FROM installments i JOIN orders o ON o.id=i.id "
                     "WHERE o.amount=220000 AND (i.stage_confirmed<>0 OR o.status<>'scheduled' "
                     "OR o.verified_at IS NOT NULL)"), "Третий этап не должен быть разрешён или оплачен.")
    require(not rows(database, "SELECT id FROM mcp_log WHERE tool IN ('create_refund','create_invoice')"),
            "Обнаружено денежное действие вне сценария.")
    return {row["amount"] for row in orders if row["verified_at"] is not None}


def agent_cursor(database):
    return {"log": rows(database, "SELECT COALESCE(MAX(id),0) AS n FROM mcp_log")[0]["n"],
            "usage": rows(database, "SELECT COALESCE(MAX(id),0) AS n FROM model_usage")[0]["n"]}


def agent_evidence(database, cursor):
    turns = rows(database, "SELECT arguments,result FROM mcp_log WHERE tool='agent_turn' AND id>?",
                 (cursor["log"],))
    calls = rows(database, "SELECT status,operation FROM model_usage WHERE id>?", (cursor["usage"],))
    routed = []
    for turn in turns:
        args, result = json.loads(turn["arguments"]), json.loads(turn["result"])
        routed.append(args.get("source") == "model" and args.get("fallback") is False
                      and result.get("status") == "finished")
    actual = [call for call in calls if call["operation"] == "agent_tool" and call["status"] == "ok"]
    return {"status": "passed" if routed == [True] and actual
            and all(call["status"] == "ok" for call in calls) else "inconclusive",
            "agent_turns": len(turns), "finished_without_fallback": sum(routed),
            "successful_agent_model_calls": len(actual), "all_model_calls": len(calls)}


class Run:
    def __init__(self, directory, state):
        self.directory, self.state = directory, state

    def save(self):
        temporary = self.directory / "run.json.new"
        temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(temporary, 0o600)
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        temporary.replace(self.directory / "run.json")

    def update(self, **values):
        self.state.update(values)
        self.save()

    def update_id(self):
        value = self.state.get("update_id", 0) + 1
        self.update(update_id=value)
        return value


def reserve(stack, port=0):
    listener = stack.enter_context(socket.socket())
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", port))
    listener.listen()
    return listener, f"http://127.0.0.1:{listener.getsockname()[1]}"


def run_directory(args, stack):
    if args.resume:
        directory = args.resume.absolute()
        require(directory == directory.resolve() and directory.is_dir()
                and directory.stat().st_uid == os.getuid()
                and stat.S_IMODE(directory.stat().st_mode) & 0o077 == 0,
                "Продолжать можно только собственный закрытый каталог прогона без симлинков.")
        state = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        require(state.get("kind") == "atlas-live-pair-v1"
                and state.get("payment_app") == str(args.payment_app), "Каталог принадлежит другому прогону.")
    else:
        directory = Path(tempfile.mkdtemp(prefix="atlas-live-pair-"))
        state = {"kind": "atlas-live-pair-v1", "payment_app": str(args.payment_app), "agent_checks": {}}
    lock = stack.enter_context((directory / "controller.lock").open("a"))
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise DemoError("Этот прогон уже управляется другим процессом.") from None
    run = Run(directory, state)
    run.save()
    print(f"Изолированный каталог для продолжения: {directory}", flush=True)
    return run


class CheckoutPage:
    """Only a loopback link, no redirect, card submission, credentials or logs."""
    def __init__(self, stack):
        page = self
        self.url = None
        self.amount = None

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/" or not page.url:
                    self.send_error(404)
                    return
                body = ("<!doctype html><meta charset=utf-8><title>АТЛАС · тестовая оплата</title>"
                        "<h1>Только тестовый магазин ЮKassa</h1>"
                        f"<p>Сумма: {page.amount:,} ₽. Откройте страницу и проверьте пометку тестового платежа.</p>"
                        f'<a rel="noreferrer" href="{html.escape(page.url, quote=True)}">Перейти к оплате</a>'
                        "<p>Используйте тестовую карту хакатона. Скрипт не подтверждает платёж за пациента.</p>").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(server.server_close)
        stack.callback(thread.join, 2)
        stack.callback(server.shutdown)

    def show(self, state, amount):
        target = urlsplit(state.get("payment_url") or "")
        require((state.get("payment_part") or {}).get("amount") == amount,
                "Ссылка относится к другой сумме.")
        host = target.hostname or ""
        require(target.scheme == "https" and target.username is None and target.password is None
                and target.port in (None, 443)
                and any(host == root or host.endswith("." + root) for root in ("yookassa.ru", "yoomoney.ru")),
                "Получен неожиданный адрес checkout; автоматический обход запрещён.")
        self.url, self.amount = state["payment_url"], amount
        print(f"Откройте {self.origin}/ — настоящая тестовая страница на {amount:,} ₽. "
              "Проверьте сумму и тестовый режим, подтвердите оплату в браузере.", flush=True)


def approve(amount, explanation):
    print(explanation, flush=True)
    require(input(f"Для подтверждения тестового шага введите {amount}: ").strip() == str(amount),
            "Шаг не подтверждён. Состояние сохранено, новой попытки не будет.")


def wait_state(client, chat_url, database, predicate, *, seconds=120):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        safety_snapshot(database)
        state = api(client, "GET", chat_url)
        if predicate(state):
            return state
        time.sleep(2)
    raise DemoError("Ожидание завершилось без подтверждённого результата. Продолжайте тот же --resume; "
                    "новую оплату вместо неизвестной создавать нельзя.")


def payment_receipts(database):
    return {row["amount"]: row["number"] for row in rows(database,
        "SELECT o.amount,r.number FROM receipts r JOIN orders o ON o.id=r.order_id "
        "WHERE o.verified_at IS NOT NULL AND r.refund_id IS NULL AND r.status='succeeded' AND r.number IS NOT NULL")}


def native_chat(database):
    plans = rows(database, "SELECT chat_id FROM treatment_plans WHERE shop=? AND telegram_chat=?",
                 (SHOP, str(TELEGRAM_ID)))
    require(len(plans) == 1, "Нативный канал должен быть привязан к одному плану.")
    return plans[0]["chat_id"]


def native_button(messages, label):
    buttons = [button for button in telegram_buttons(messages) if button.get("text") == label]
    require(len(buttons) == 1 and buttons[0].get("callback_data") and not buttons[0].get("url"),
            "В текущей сборке нет ожидаемого безопасного шага Telegram: " + label)
    return buttons[0]["callback_data"]


def receipt_pattern(number):
    # A short receipt number must not match an amount, date or another receipt.
    return (r"\b(?:чек(?:а|и|ов)?\s*(?:№|номер)?|номер\s+чека)\s*[:№]?\s*"
            + re.escape(str(number).casefold()) + r"(?![\w/-]|\.\d)")


def amount_pattern(value):
    # Text is whitespace-normalized: neither 120 000 nor 1 020 000 is 20 000.
    return (r"(?<![\d.,])(?<!\d )" + f"{value:,}".replace(",", " ")
            + r"(?:[,.]00)?\s*(?:₽|руб\b)")


def paired_receipts(answer, receipts):
    if not all(value in receipts for value in AMOUNTS):
        return False
    amounts = {value: amount_pattern(value) for value in AMOUNTS}
    receipt_tokens = {value: receipt_pattern(receipts[value]) for value in AMOUNTS}
    # Support either "amount ... receipt" or "receipt ... amount", including
    # separate sentences, but do not accept two numbers assigned to wrong sums.
    for leading, trailing in ((amounts, receipt_tokens), (receipt_tokens, amounts)):
        matches = list(re.finditer("|".join(leading.values()), answer))
        blocks = [answer[item.start():matches[index + 1].start() if index + 1 < len(matches) else len(answer)]
                  for index, item in enumerate(matches)]
        if all(any(re.match(leading[value], block) and re.search(trailing[value], block)
                   for block in blocks) for value in AMOUNTS):
            return True
    return False


def answer_evidence(messages, offset, text, label, amount, receipts):
    recent = messages[offset:]
    indices = [index for index, message in enumerate(recent)
               if message["role"] == "user" and message["text"] == text]
    require(len(indices) == 1,
            "Свободная реплика должна сохраниться один раз в общей истории; при resume используйте те же реплики.")
    # A first native turn creates a welcome quote BEFORE the user's text. That
    # quote (or a previous payment reminder) cannot prove a correct new answer.
    answer = re.sub(r"\s+", " ", " ".join(message["text"] for message in recent[indices[0] + 1:]
                                         if message["role"] == "assistant").casefold())
    checks = {"expected_amount_in_answer": bool(re.search(amount_pattern(amount), answer))}
    if label == "second":
        checks["current_operation_explained"] = "операци" in answer
    if label == "receipt":
        receipt = receipts.get(100_000)
        checks["correct_receipt_and_stage"] = bool(receipt and re.search(receipt_pattern(receipt), answer)
                                                  and "операци" in answer)
        if re.search(r"два\s+плат|дв[ае]\s+оплат|оба\s+(?:плат|чек)", text, re.I):
            checks["both_receipts_explained"] = paired_receipts(answer, receipts)
    return checks


def live(args, environment, stack):
    from after_visit import AfterVisit
    from clinic_assistant import ClinicAssistant
    from identity import IdentityStore
    from settings import PROFILES
    from telegram_bot import TelegramAdapter, TelegramStore

    run = run_directory(args, stack)
    clinic_db, payment_db = run.directory / "clinic.sqlite3", run.directory / "payment.sqlite3"
    if payment_db.exists():
        safety_snapshot(payment_db)
    payment_socket, payment = reserve(stack, run.state.get("payment_port", 0))
    clinic_socket, clinic = reserve(stack, run.state.get("clinic_port", 0))
    run.update(payment_port=urlsplit(payment).port, clinic_port=urlsplit(clinic).port)
    client = stack.enter_context(httpx.Client(trust_env=False, timeout=70, follow_redirects=False))
    plan_key, event_key, password = (secrets.token_urlsafe(32) for _ in range(3))
    payment_env = local_environment(**environment, **remaining_limits(payment_db),
        DATABASE_PATH=str(payment_db), PUBLIC_BASE_URL=payment, SELLER_PASSWORD=password,
        PRIMARY_CLINIC_PLAN_KEY_SHA256=hashlib.sha256(plan_key.encode()).hexdigest())
    launch(stack, client, args.payment_app, payment_socket, payment, payment_env,
           "Первый шаг", args.payment_python)
    config = {CLINIC_ID: {"base_url": payment, "shop": SHOP, "plan_key": plan_key, "event_key": event_key}}
    launch(stack, client, CLINIC_APP, clinic_socket, clinic,
           local_environment(CLINIC_DB_PATH=str(clinic_db), FIRST_STEP_CLINICS=json.dumps(config)),
           "АТЛАС", sys.executable)
    capabilities = api(client, "GET", payment + "/api/clinic-integration", headers={"X-Seller-Key": plan_key})
    require(capabilities.get("shop") == SHOP and all(capabilities.get(key) is True for key in
            ("sandbox", "clinic_followup", "clinic_web_chat", "native_telegram", "native_notifications")),
            "Сервис не подтвердил учебный магазин и оба канала АТЛАС.")
    require(any(shop["id"] == SHOP and shop["name"] == "АТЛАС"
                for shop in api(client, "GET", payment + "/api/shops")["shops"]), "Неверное имя клиники.")
    patient, access = signed_in(client, clinic, clinic_db, PHONE)
    identities = IdentityStore(clinic_db)
    assistant = stack.enter_context(closing(ClinicAssistant(clinic_db, PROFILES)))
    clock = [time.monotonic()]
    adapter = TelegramAdapter(CLINIC_ID, assistant, identities,
        TelegramStore(clinic_db, f"1:{CLINIC_ID}"), RehearsalBotAPI(),
        after_visit=AfterVisit(clinic_db, configs=config, client=client), clock=lambda: clock[0])

    def native(*, text=None, callback=None):
        return deliver_update(adapter, telegram_update(run.update_id(), TELEGRAM_ID, text=text, callback=callback))

    if identities.lookup_telegram(CLINIC_ID, str(TELEGRAM_ID)) is None:
        invitation = api(client, "POST", clinic + API + "/link", headers=access)["code"]
        native(text="/start " + invitation)
    require(identities.lookup_telegram(CLINIC_ID, str(TELEGRAM_ID)) == patient, "Связался другой пациент.")
    if "event" not in run.state:
        run.update(event=completed_visit(clinic_db, patient))
    event = run.state["event"]
    api(client, "POST", clinic + API + "/after-visit/events", headers={"X-Clinic-Event-Key": event_key}, json=event)
    callback = f"av:{event['visit_id']}:{event['version']}"
    # Deliver the actual invitation through the in-memory Telegram transport.
    # Do NOT open its callback or the web chat before the first free-form reply:
    # this exercises the product's reply-to-an-invitation routing, not a shortcut.
    adapter.queue_reminders()
    adapter.flush()
    chat_id = native_chat(payment_db)
    chat_url = f"{payment}/api/chats/{chat_id}" if chat_id else None
    page = CheckoutPage(stack)
    seller = ("seller", password)

    def free_turn(label, text, channel, amount):
        nonlocal chat_id, chat_url
        checks = run.state["agent_checks"]
        if checks.get(label, {}).get("status") == "passed":
            return []
        cursor = run.state.get(label + "_started")
        messages = []
        if cursor is None:
            count, spent = usage(payment_db)
            require(count < MAX_CALLS and spent < BUDGET_RUB,
                    "Бюджет исчерпан; очередная свободная реплика not_run. Счётчик не сбрасываем.")
            cursor = agent_cursor(payment_db)
            cursor["messages"] = len(api(client, "GET", chat_url)["messages"]) if chat_url else 0
            run.update(**{label + "_started": cursor})  # Before egress, including an uncertain response.
            if channel == "telegram":
                messages = native(text=text)
            else:
                require(chat_url, "Кабинет не связан с нативным разговором Telegram.")
                api(client, "POST", chat_url + "/messages", json={"op": "send", "text": text})
        chat_id = native_chat(payment_db)
        require(chat_id, "Свободная реплика Telegram не открыла диалог утверждённого плана.")
        chat_url = f"{payment}/api/chats/{chat_id}"
        evidence = agent_evidence(payment_db, cursor)
        state = api(client, "GET", chat_url)
        answers = answer_evidence(state["messages"], cursor["messages"], text, label, amount,
                                  payment_receipts(payment_db))
        evidence.update(answers)
        if not all(answers.values()):
            evidence["status"] = "inconclusive"
        checks[label] = evidence
        run.save()
        safety_snapshot(payment_db)
        require(evidence["status"] == "passed", "Свободная реплика не доказала корректный ответ реальной модели. "
                "Остановлено без повтора; см. agent_checks в run.json (без ключей и текста пациента).")
        print(f"passed · {label}: реальный ход модели, сумма верна, fallback отсутствует", flush=True)
        return messages

    first_reply = free_turn("first", args.first_text, "telegram", 20_000)
    state = api(client, "GET", chat_url)
    require(state["issued_plan"]["total"] == 340_000 and state["issued_plan"]["advance"] == 20_000,
            "Нативный диалог получил другой утверждённый план.")
    if not state["order_id"]:
        require(not run.state.get("first_confirm_started"),
                "Подтверждение уже отправлялось, но заказ не найден. Нужна ручная сверка, без новой попытки.")
        # A resumed run can reopen its existing native UI, but never repeats the
        # free phrase or a confirm that may already have reached the provider.
        buttons = first_reply or native(callback=callback)
        begin = native_button(buttons, "Начать с 20 000 ₽")
        approve(20_000, "Аванс за первый этап плана АТЛАС. Только ссылка, без сохранения карты и автосписаний.")
        choice = native(callback=begin)
        one_off = native_button(choice, "Оплатить без сохранения карты")
        contact = native(callback=one_off)
        require("чек" in telegram_text(contact), "Telegram не запросил контакт для чека разовой оплаты.")
        quote = api(client, "GET", chat_url)
        require(quote["offer_id"] and quote["plan"]["now"] == 20_000,
                "Нет утверждённого аванса 20 000 ₽.")
        run.update(first_confirm_started=True)
        native(text="buyer@example.test")
        safety_snapshot(payment_db)

    def complete_payment(amount, total):
        if amount not in safety_snapshot(payment_db):
            state = wait_state(client, chat_url, payment_db,
                               lambda view: bool(view["payment_url"]) or view["received"] >= total)
            if state["received"] < total:
                page.show(state, amount)
        wait_state(client, chat_url, payment_db,
                   lambda view: view["received"] >= total and amount in payment_receipts(payment_db), seconds=1200)
        page.url = None
        clock[0] += 61
        adapter.queue_reminders()
        adapter.flush()
        print(f"passed · ЮKassa подтвердила {amount:,} ₽ и зарегистрированный чек", flush=True)

    if safety_snapshot(payment_db) != set(AMOUNTS):
        complete_payment(20_000, 20_000)
    # Open the actual clinic cabinet bridge only AFTER the first native payment.
    # This works for a completed run too; remaining balances are not assumed new.
    web_path = f"{clinic}{API}/after-visit/{event['visit_id']}/{event['version']}/web"
    web = api(client, "POST", web_path, headers=access)
    require(embedded_chat(client, payment, web["embed_url"]) == chat_id,
            "Кабинет открыл другой диалог вместо диалога Telegram.")
    state = api(client, "GET", chat_url)
    if 100_000 not in safety_snapshot(payment_db):
        part = next((part for part in state["schedule"] if part["amount"] == 100_000), None)
        require(part is not None, "Не найден второй этап 100 000 ₽.")
        if not run.state.get("second_due"):
            approve(100_000, "Учебная подготовка операции: перенести срок второй части на сейчас и подтвердить этап. "
                    "Сумма и дата лечения сохраняются; деньги подтверждаются отдельно на странице ЮKassa.")
            run.update(second_due=time.time() + 15)
        if part["status"] == "scheduled":
            applied = abs(datetime.fromisoformat(part["due_at"]).timestamp()
                          - run.state["second_due"]) < 2
            if not applied:
                # After a crash before the local amend, a fresh future time is safe:
                # there is still no attempt, and changing a schedule moves no money.
                if run.state["second_due"] <= time.time():
                    run.update(second_due=time.time() + 15)
                api(client, "POST", f"{payment}/api/seller/installments/{part['id']}/amend", auth=seller,
                    json={"amount": 100_000, "due": run.state["second_due"], "service_day": part["service_day"]})
            api(client, "POST", f"{payment}/api/seller/approvals/{part['id']}", auth=seller, json={"kind": "stage"})
        state = wait_state(client, chat_url, payment_db,
                           lambda view: bool(view["payment_url"]) or view["received"] >= 120_000)
        require(state["received"] < 120_000 or run.state.get("second_started"),
                "Второй платёж уже оплачен без зафиксированной свободной реплики; сценарий не доказан.")
        free_turn("second", args.second_text, "web", 100_000)
        if state["received"] < 120_000:
            approve(100_000, "Пациент согласен оплатить оставшиеся 100 000 ₽ за операцию по отдельной ссылке. "
                    "Карту пациент выбирает на странице ЮKassa.")
        complete_payment(100_000, 120_000)
    elif run.state.get("second_started"):
        free_turn("second", args.second_text, "web", 100_000)  # Recover evidence, never resend.
    require(run.state["agent_checks"].get("second", {}).get("status") == "passed",
            "Оплата есть, но свободная реплика перед вторым платежом не проверена.")
    free_turn("receipt", args.receipt_text, "telegram", 100_000)
    state = api(client, "GET", chat_url)
    receipts = payment_receipts(payment_db)
    notices = adapter.after_visit.telegram_notifications(CLINIC_ID, patient, event["visit_id"], event["version"],
                                                         str(TELEGRAM_ID))
    native_state = telegram_text(native(callback=callback))
    require(safety_snapshot(payment_db) == set(AMOUNTS) and set(receipts) == set(AMOUNTS)
            and len(set(receipts.values())) == 2, "Не подтверждены ровно два разных платежа и два чека.")
    require(state["received"] == 120_000 and state["plan"]["remaining"] == 220_000
            and "120 000" in native_state and "220 000" in native_state, "Остатки каналов отличаются.")
    for amount, number in receipts.items():
        require(any(row["number"] == number and row["status"] == "succeeded" for row in state["receipts"])
                and any(re.search(receipt_pattern(number), notice["text"].casefold())
                        and re.search(amount_pattern(amount), re.sub(r"\s+", " ", notice["text"].casefold()))
                        for notice in notices), "Кабинет и контракт уведомлений бота показывают разные чеки.")
    calls, spent = usage(payment_db)
    require(calls <= MAX_CALLS and spent <= BUDGET_RUB, "Превышен лимит модели.")
    evidence = {"status": "passed", "payments_rub": list(AMOUNTS), "received_rub": 120_000,
                "remaining_rub": 220_000, "receipts": [{"amount_rub": amount, "number": number}
                                                       for amount, number in receipts.items()],
                "agent_checks": run.state["agent_checks"], "model_calls": calls, "model_cost_rub": str(spent),
                "web_and_native_telegram_contract": "passed", "actual_telegram_delivery": "not_run",
                "telegram_transport": "in_memory", "different_cards": "not_run",
                "automatic_debits": "not_run", "third_payment": "not_run", "public_deployment": "not_run"}
    (run.directory / "evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"passed · два платежа, два чека, единая история/остаток; модель: {calls} вызовов, {spent} ₽. "
          "Реальная доставка Telegram не проверялась.", flush=True)
    print(f"Санитизированный результат: {run.directory / 'evidence.json'}", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--payment-app", type=Path, required=True)
    parser.add_argument("--payment-python", default=sys.executable)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preflight", "--check", action="store_true", help="только локальные проверки (по умолчанию)")
    mode.add_argument("--live", action="store_true", help="реальный MCP и платная модель; checkout подтверждает оператор")
    parser.add_argument("--resume", type=Path, help="продолжить прежний приватный run-dir, без повторных оплат")
    parser.add_argument("--first-text", default="340 тысяч сразу не потяну. Сколько нужно сейчас, чтобы оставить дату?")
    parser.add_argument("--second-text", default="Аванс я уже внёс. Сколько ещё за операцию? Хочу оплатить другой картой.")
    parser.add_argument("--receipt-text", default="За что списали 100 тысяч?")
    args = parser.parse_args(argv)
    args.payment_app = args.payment_app.resolve()
    try:
        require(all((args.payment_app / file).is_file() for file in ("main.py", "seller.py", "agent.py", "model.py")),
                "--payment-app должен указывать на платёжный сервис Ильи.")
        environment = configured_environment(os.environ)
        for key in ("first_text", "second_text", "receipt_text"):
            setattr(args, key, valid_phrase(getattr(args, key), environment))
        if not args.live:
            print("passed · локальная конфигурация: MCP хакатона, указанный тестовый магазин, Gemini, "
                  "6 вызовов / 2 ₽. Сетевые доступы, соответствие токена магазину и checkout: not_run.")
            return 0
        require(sys.stdin.isatty(), "--live требует интерактивного терминала для подтверждений пациента.")
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"
        os.umask(0o077)
        sys.path.insert(0, str(CLINIC_APP))
        with ExitStack() as stack:
            live(args, environment, stack)
        return 0
    except (DemoError, OSError, ValueError, sqlite3.Error, httpx.HTTPError) as error:
        # Do not print arbitrary exception strings: they may contain an access URL.
        message = str(error) if isinstance(error, DemoError) else "Локальная ошибка; сохраните run-dir для проверки."
        print(f"inconclusive · {message}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("Остановлено. Процессы закрыты, база сохранена. Продолжение только через --resume прежнего каталога.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
