#!/usr/bin/env python3
"""One real test patient, the existing ATLAS bot, and a browser on this computer.

Default / --preflight / --check: local checks only, no keys required and no network.
--live: exclusive Telegram cutover, a private loopback pairing page, then the normal
ATLAS cabinet and Telegram adapter. Configuration is an allowlist from the process
environment or an explicitly named 0600 JSON --config; dotenv is never loaded.
--live --local-checkout keeps real Telegram but uses only the local teaching MCP
and checkout, with no external payment provider or model. Only the bot token is
required. A run cannot switch between local and external checkout on resume.

Run with app/.venv/bin/python and --payment-app ../first-step-payment-purpose/app.
The operator types CUTOVER @UKassaHAKATON_bot, then confirms PATIENT <numeric ID>
after the patient sends the page's one-time /verify challenge to that actual bot.
Only then are the fixture, reminders, payment service and cabinet made available.
In the bot use /login; enter its code in the cabinet's Telegram tab on this computer.
Commands in the terminal: status, release 100000, verify, stop. The patient chooses
the first 20,000 RUB payment in the normal UI and completes both hosted TEST
checkouts. release 100000 confirms and brings forward only the second instalment,
after a verified first payment and receipt. There is no automatic card debit.

Ctrl+C/stop closes owned servers. --live --resume DIR keeps the same databases,
ports, Telegram offset, patient, payment attempts and model budget. Never start a
fresh run to recover an uncertain payment. The private directory survives stopping.
getUpdates has ONE queue per bot, not per patient: stop the old poller before
cutover. A foreign update stops this runner before acknowledging that update;
it is never dropped or answered. Do not run both pollers together.
"""

import argparse
import fcntl
import hashlib
import html
import json
import os
import re
import secrets
import select
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import httpx

import after_visit_live_pair as pair
from after_visit_demo import (
    API, CLINIC_APP, CLINIC_ID, SHOP, DemoError, api, completed_visit,
    launch, local_environment, require,
)


BOT = "UKassaHAKATON_bot"
KIND = "atlas-local-patient-v1"
REQUIRED = ("TELEGRAM_BOT_TOKEN", "YOOKASSA_MCP_TOKEN", "LLM_API_KEY", "LLM_MODEL",
            "LLM_INPUT_USD_PER_M", "LLM_OUTPUT_USD_PER_M")
DEFAULTS = {"YOOKASSA_MCP_URL": pair.MCP_URL, "YOOKASSA_SHOP_ID": pair.TEST_SHOP,
            "LLM_BASE_URL": pair.MODEL_URL}
CONFIG_KEYS = set(REQUIRED) | set(DEFAULTS) | set(pair.MODEL_ENV)


def private_file(path):
    path = path.absolute()
    require(path == path.resolve() and path.is_file(), "Нужен обычный файл без симлинков.")
    info = path.stat()
    require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) & 0o077 == 0,
            "Файл должен принадлежать текущему пользователю и иметь права 0600.")
    return path


def configuration(environ, path=None, *, local_checkout=False):
    values = {**DEFAULTS, **{key: environ[key] for key in CONFIG_KEYS if environ.get(key)}}
    if path:
        path = private_file(path)
        require(path.stat().st_size <= 16_384, "Слишком большой файл конфигурации.")
        supplied = json.loads(path.read_text(encoding="utf-8"))
        require(isinstance(supplied, dict) and set(supplied) <= CONFIG_KEYS
                and all(isinstance(value, str) for value in supplied.values()),
                "JSON конфигурации принимает только перечисленные параметры доступа и модели.")
        values.update(supplied)
    for key, expected in DEFAULTS.items():
        require(values[key].rstrip("/") == expected if key == "LLM_BASE_URL" else values[key] == expected,
                f"Недопустимый адрес или магазин в {key}.")
    token = values.get("TELEGRAM_BOT_TOKEN", "")
    require(not token or re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token),
            "Проверьте формат TELEGRAM_BOT_TOKEN.")
    required = ("TELEGRAM_BOT_TOKEN",) if local_checkout else REQUIRED
    missing = [key for key in required if not values.get(key, "").strip()]
    if not missing and not local_checkout:
        pair.configured_environment(values)
    return values, missing


def open_run(args, stack, bot_id):
    if args.resume:
        directory = args.resume.absolute()
        require(directory == directory.resolve() and directory.is_dir()
                and directory.stat().st_uid == os.getuid()
                and stat.S_IMODE(directory.stat().st_mode) & 0o077 == 0,
                "Нужен собственный каталог прогона с правами 0700, без симлинков.")
        state = json.loads(private_file(directory / "run.json").read_text(encoding="utf-8"))
        require(state.get("kind") == KIND and state.get("payment_app") == str(args.payment_app)
                and state.get("bot_id") == bot_id
                and state.get("local_checkout") is args.local_checkout,
                "Каталог принадлежит другому сценарию, боту или режиму кассы.")
        # A resume must never create replacement databases after an accidental move.
        if state.get("initialized"):
            for name in ("clinic.sqlite3", "payment.sqlite3"):
                private_file(directory / name)
    else:
        directory = Path(tempfile.mkdtemp(prefix="atlas-local-patient-"))
        state = {"kind": KIND, "payment_app": str(args.payment_app), "bot_id": bot_id,
                 "offset": 0, "telegram_sends": 0, "local_checkout": args.local_checkout}
    lock_path = directory / "controller.lock"
    require(not lock_path.is_symlink(), "Файл блокировки не должен быть симлинком.")
    lock = stack.enter_context(lock_path.open("a"))
    os.chmod(lock_path, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise DemoError("Этот прогон уже запущен.") from None
    run = pair.Run(directory, state)
    run.save()
    print(f"Каталог продолжения: {directory}", flush=True)
    return run


class PairingPage:
    """The challenge exists only in memory and on a no-store loopback page."""

    def __init__(self, stack):
        self.challenge = secrets.token_urlsafe(32)
        self.deadline = time.monotonic() + 600
        self.cabinet = None
        self.path = "/" + secrets.token_urlsafe(24)
        page = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != page.path or self.headers.get("Host") != page.host:
                    self.send_error(404)
                    return
                if page.cabinet:
                    body = ('<h1>Telegram подтверждён</h1><p>В боте отправьте /login. '
                            'Код из бота введите во вкладке Telegram в кабинете.</p>'
                            f'<p><a href="{html.escape(page.cabinet, quote=True)}">Открыть кабинет АТЛАС</a></p>'
                            '<p>Этот адрес работает только на этом компьютере.</p>')
                elif page.challenge and time.monotonic() < page.deadline:
                    command = html.escape("/verify " + page.challenge)
                    body = ('<h1>Подключить тестового пациента</h1><p>Откройте '
                            f'<a href="https://t.me/{BOT}" rel="noreferrer">@{BOT}</a> '
                            'и отправьте эту строку. Код действует 10 минут.</p>'
                            f'<p><input aria-label="Команда для бота" readonly value="{command}" '
                            'style="width:100%;font-size:18px"></p>'
                            '<p>После подтверждения оператором обновите эту страницу.</p>')
                else:
                    body = '<h1>Подтверждение ожидается или срок кода истёк</h1><p>Обратитесь к оператору.</p>'
                data = ('<!doctype html><html lang="ru"><meta charset="utf-8">'
                        '<meta name="viewport" content="width=device-width,initial-scale=1">'
                        '<title>АТЛАС — тестовый пациент</title>'
                        '<body style="max-width:680px;margin:60px auto;padding:24px;font-family:sans-serif">'
                        + body + '</body></html>').encode()
                self.send_response(200)
                for key, value in (("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store"),
                                   ("Referrer-Policy", "no-referrer"), ("X-Frame-Options", "DENY"),
                                   ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"),
                                   ("Content-Length", str(len(data)))):
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{server.server_port}"
        self.url = "http://" + self.host + self.path
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(server.server_close)
        stack.callback(thread.join, 2)
        stack.callback(server.shutdown)


def private_sender(update):
    if not isinstance(update, dict) or type(update.get("update_id")) is not int or update["update_id"] < 0:
        return None
    callback = update.get("callback_query")
    message = callback.get("message", {}) if isinstance(callback, dict) else update.get("message", {})
    if not isinstance(message, dict):
        return None
    sender = callback.get("from", {}) if isinstance(callback, dict) else message.get("from", {})
    chat = message.get("chat", {})
    if not isinstance(sender, dict) or not isinstance(chat, dict):
        return None
    ident = sender.get("id")
    if (type(ident) is int and ident > 0 and chat.get("type") == "private"
            and type(chat.get("id")) is int and chat["id"] == ident and not sender.get("is_bot", False)):
        return str(ident)
    return None


def telegram_metadata(token, client, method):
    require(method in {"getMe", "getWebhookInfo"}, "Недопустимый метод проверки бота.")
    try:
        response = client.post(f"https://api.telegram.org/bot{token}/{method}", json={})
        body = response.json()
        require(response.status_code == 200 and isinstance(body, dict) and body.get("ok") is True,
                "Telegram не подтвердил параметры бота.")
        return body["result"]
    except (httpx.HTTPError, ValueError, KeyError):
        raise DemoError("Не удалось проверить Telegram; токен и URL не выводятся.") from None


def fetch_updates(bot, run):
    # No allowed_updates change: a cutover must not modify the old poller's filter.
    updates = bot.call("getUpdates", {"offset": run.state["offset"], "timeout": 1, "limit": 20})
    require(isinstance(updates, list) and all(isinstance(item, dict)
            and type(item.get("update_id")) is int for item in updates), "Некорректный ответ getUpdates.")
    return sorted(updates, key=lambda item: item["update_id"])


def handoff_offset(bot, run):
    """Acknowledge only already handled updates before the old poller resumes."""
    if not run.state.get("offset"):
        return
    try:
        updates = bot.call("getUpdates", {"offset": run.state["offset"], "timeout": 0, "limit": 1})
        require(isinstance(updates, list), "Не подтверждена передача очереди.")
        # Returned updates are intentionally neither processed nor acknowledged.
        run.update(telegram_handoff="passed")
        print("passed · Telegram подтвердил обработанный offset; оставшиеся updates сохранены в очереди.", flush=True)
    except Exception:
        run.update(telegram_handoff="inconclusive")
        print("inconclusive · Финальный ACK Telegram недоступен. До возврата старого poller сверьте "
              "сохранённый offset: уже обработанные updates могут повториться.", file=sys.stderr, flush=True)


def bind_patient(bot, run, page, confirm=input):
    if run.state.get("telegram_id"):
        page.challenge = None
        return run.state["telegram_id"]
    print(f"Пациент открывает на этом компьютере: {page.url}", flush=True)
    print(f"Скопируйте /verify из страницы в @{BOT}; затем оператор подтвердит numeric ID.", flush=True)
    while time.monotonic() < page.deadline:
        for update in fetch_updates(bot, run):
            if update["update_id"] < run.state["offset"]:
                continue
            ident = private_sender(update)
            message = update.get("message", {})
            text = message.get("text", "") if isinstance(message, dict) else ""
            accepted = (ident is not None and "callback_query" not in update and isinstance(text, str)
                        and time.monotonic() < page.deadline
                        and secrets.compare_digest(text.strip().encode(), ("/verify " + page.challenge).encode()))
            require(accepted, "В очереди есть постороннее обновление. Оно не подтверждено и не обработано; "
                    "остановите прогон и согласуйте очередь с прежним владельцем poller.")
            require(confirm(f"Получен private update от Telegram ID {ident}. Введите PATIENT {ident}: ").strip()
                    == f"PATIENT {ident}", "Пациент не подтверждён; сообщения и платежи не запускались.")
            # Persist the owner and cursor atomically before any reminder or link.
            run.update(telegram_id=ident, offset=update["update_id"] + 1, identity_verified=True)
            page.challenge = None
            return ident
    raise DemoError("Одноразовый challenge истёк. Запустите --resume для нового кода.")


class ScopedBotAPI:
    def __init__(self, delegate, run):
        self.delegate, self.run, self.bot_id = delegate, run, delegate.bot_id
        self.callback_ids = set()

    def call(self, method, payload):
        require(self.run.state.get("identity_verified") is True, "Telegram ID ещё не подтверждён.")
        if method == "sendMessage":
            require(str(payload.get("chat_id")) == self.run.state["telegram_id"],
                    "Попытка отправить сообщение другому пациенту.")
        elif method == "answerCallbackQuery":
            # An old ACK can expire after restart; it carries no patient content.
            if payload.get("callback_query_id") not in self.callback_ids:
                return True
        else:
            raise DemoError("Транспорт пациента разрешает только ответ и callback ACK.")
        result = self.delegate.call(method, payload)
        if method == "sendMessage":
            self.run.update(telegram_sends=self.run.state.get("telegram_sends", 0) + 1)
        return result


def install_guards(database, telegram_id):
    """Fail before Sales writes an attempt (and therefore before its MCP call).

    These triggers belong only to this new isolated rehearsal DB, never a service
    database. Keeping them in SQLite also protects UI/worker paths and restarts.
    """
    require(isinstance(telegram_id, str) and re.fullmatch(r"[1-9][0-9]{0,15}", telegram_id),
            "Для защиты базы нужен подтверждённый Telegram ID.")
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS patient_run_gate (id INTEGER PRIMARY KEY CHECK(id=1), "
                   "released INTEGER NOT NULL, telegram_id TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO patient_run_gate VALUES(1,0,?)", (telegram_id,))
        require(db.execute("SELECT telegram_id FROM patient_run_gate WHERE id=1").fetchone()[0] == telegram_id,
                "База предназначена другому пациенту.")
        db.commit()
        db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TRIGGER IF NOT EXISTS patient_one_plan BEFORE INSERT ON treatment_plans
              WHEN EXISTS(SELECT 1 FROM treatment_plans WHERE code<>NEW.code) OR NEW.shop<>'quiet'
                OR COALESCE(NEW.telegram_chat,'')<>(SELECT telegram_id FROM patient_run_gate WHERE id=1)
                OR NOT json_valid(NEW.draft)
                OR COALESCE(json_extract(NEW.draft,'$.clinic_telegram_bound'),0)<>1
                OR COALESCE(json_extract(NEW.draft,'$.clinic_native_telegram'),0)<>1
                OR COALESCE(json_extract(NEW.draft,'$.total'),0)<>340000
                OR COALESCE(json_extract(NEW.draft,'$.advance'),0)<>20000
              BEGIN SELECT RAISE(ABORT,'patient run: one bound clinic plan'); END;
            CREATE TRIGGER IF NOT EXISTS patient_plan_owner BEFORE UPDATE OF telegram_chat,shop,draft ON treatment_plans
              WHEN NEW.telegram_chat IS NOT OLD.telegram_chat OR NEW.shop<>OLD.shop OR NEW.draft<>OLD.draft
              BEGIN SELECT RAISE(ABORT,'patient run: immutable clinic plan'); END;
            CREATE TRIGGER IF NOT EXISTS patient_plan_chat BEFORE UPDATE OF chat_id ON treatment_plans
              WHEN OLD.chat_id IS NOT NULL AND NEW.chat_id IS NOT OLD.chat_id
              BEGIN SELECT RAISE(ABORT,'patient run: immutable shared chat'); END;
            CREATE TRIGGER IF NOT EXISTS patient_orders BEFORE INSERT ON orders
              WHEN NEW.shop<>'quiet' OR NEW.currency<>'RUB' OR NEW.amount NOT IN (20000,100000,220000)
                OR EXISTS(SELECT 1 FROM orders WHERE amount=NEW.amount OR chat_id<>NEW.chat_id)
                OR NOT EXISTS(SELECT 1 FROM treatment_plans p JOIN patient_run_gate g ON g.id=1
                  WHERE p.chat_id=NEW.chat_id AND p.telegram_chat=g.telegram_id AND p.shop=NEW.shop
                    AND json_extract(p.draft,'$.clinic_telegram_bound')=1)
              BEGIN SELECT RAISE(ABORT,'patient run: fixed orders'); END;
            CREATE TRIGGER IF NOT EXISTS patient_order_identity BEFORE UPDATE OF amount,shop,chat_id,currency ON orders
              WHEN NEW.amount<>OLD.amount OR NEW.shop<>OLD.shop OR NEW.chat_id<>OLD.chat_id OR NEW.currency<>OLD.currency
              BEGIN SELECT RAISE(ABORT,'patient run: immutable order'); END;
            CREATE TRIGGER IF NOT EXISTS patient_attempt BEFORE INSERT ON attempts
              WHEN NEW.mode NOT IN ('first','link') OR NEW.mandate_id IS NOT NULL
                OR NOT EXISTS(SELECT 1 FROM orders o JOIN treatment_plans p ON p.chat_id=o.chat_id
                  JOIN patient_run_gate g ON g.id=1 JOIN plans root ON root.id=(
                    SELECT id FROM orders WHERE amount=20000 AND chat_id=o.chat_id)
                  WHERE o.id=NEW.order_id AND o.amount IN (20000,100000) AND o.shop=p.shop
                    AND p.telegram_chat=g.telegram_id AND json_extract(p.draft,'$.clinic_telegram_bound')=1
                    AND root.automatic=0 AND root.method_id IS NULL AND root.first_mode='first'
                    AND ((o.amount=20000 AND NEW.mode='first') OR (o.amount=100000 AND NEW.mode='link')))
                OR EXISTS(SELECT 1 FROM attempts WHERE order_id=NEW.order_id)
                OR ((SELECT amount FROM orders WHERE id=NEW.order_id)=100000 AND
                  ((SELECT released FROM patient_run_gate WHERE id=1)<>1 OR NOT EXISTS(
                    SELECT 1 FROM orders o JOIN receipts r ON r.order_id=o.id WHERE o.amount=20000
                      AND o.verified_at IS NOT NULL AND r.status='succeeded' AND r.refund_id IS NULL AND r.number IS NOT NULL)))
              BEGIN SELECT RAISE(ABORT,'patient run: payment outside approved pair'); END;
            CREATE TRIGGER IF NOT EXISTS patient_stage BEFORE UPDATE OF stage_confirmed ON installments
              WHEN NEW.stage_confirmed<>0 AND ((SELECT amount FROM orders WHERE id=NEW.id)<>100000
                OR (SELECT released FROM patient_run_gate WHERE id=1)<>1)
              BEGIN SELECT RAISE(ABORT,'patient run: stage not released'); END;
            CREATE TRIGGER IF NOT EXISTS patient_initial_stage BEFORE INSERT ON installments
              WHEN NEW.stage_confirmed<>0
              BEGIN SELECT RAISE(ABORT,'patient run: unapproved stage'); END;
            CREATE TRIGGER IF NOT EXISTS patient_mandate BEFORE INSERT ON mandates
              BEGIN SELECT RAISE(ABORT,'patient run: no automatic debit'); END;
            CREATE TRIGGER IF NOT EXISTS patient_refund BEFORE INSERT ON refunds
              BEGIN SELECT RAISE(ABORT,'patient run: no refunds'); END;
            COMMIT;
        """)


def chat_id(database, telegram_id):
    plans = pair.rows(database, "SELECT chat_id,telegram_chat,shop FROM treatment_plans")
    require(len(plans) <= 1 and all(row["shop"] == SHOP and row["telegram_chat"] == telegram_id for row in plans),
            "План привязан к другому пациенту или магазину.")
    return plans[0]["chat_id"] if plans else None


def release_second(run, client, payment, seller, database, telegram_id):
    require(run.state.get("identity_verified") is True and run.state.get("telegram_id") == telegram_id,
            "Сначала подтвердите пациента.")
    paid = pair.safety_snapshot(database)
    if 20_000 not in paid or 20_000 not in pair.payment_receipts(database):
        print("not_run · 100 000 ₽ можно открыть только после verified 20 000 ₽ и зарегистрированного чека. "
              "Дождитесь чека и повторите команду.", flush=True)
        return
    if 100_000 in paid:
        print("100 000 ₽ уже подтверждены; повторной оплаты нет.", flush=True)
        return
    selected = chat_id(database, telegram_id)
    require(selected, "Нет общего диалога пациента.")
    view = api(client, "GET", f"{payment}/api/chats/{selected}")
    part = next((item for item in view["schedule"] if item["amount"] == 100_000), None)
    require(part is not None, "Не найден оставшийся платёж 100 000 ₽.")
    # This durable authorization is written BEFORE amend/approval. Repeating the
    # operator command reconciles those idempotent API steps, never creates a new order.
    if not run.state.get("second_release"):
        run.update(second_release=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE patient_run_gate SET released=1 WHERE id=1")
    if part["status"] == "scheduled":
        if not run.state.get("second_due"):
            run.update(second_due=time.time() + 10)
        applied = abs(datetime.fromisoformat(part["due_at"]).timestamp() - run.state["second_due"]) < 2
        if not applied:
            if run.state["second_due"] <= time.time():
                run.update(second_due=time.time() + 10)
            api(client, "POST", f"{payment}/api/seller/installments/{part['id']}/amend", auth=seller,
                json={"amount": 100_000, "due": run.state["second_due"], "service_day": part["service_day"]})
        api(client, "POST", f"{payment}/api/seller/approvals/{part['id']}", auth=seller, json={"kind": "stage"})
    print("Разрешена одна доплата 100 000 ₽. Пациент сам открывает ссылку и подтверждает тестовую кассу.", flush=True)


def poll_patient(bot, run, adapter):
    adapter.flush()
    adapter.queue_reminders()
    adapter.flush()
    for update in fetch_updates(bot, run):
        if update["update_id"] < run.state["offset"]:
            continue
        require(private_sender(update) == run.state["telegram_id"],
                "Посторонний update оставлен в очереди без ответа и подтверждения. Прогон остановлен.")
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            adapter.api.callback_ids.add(callback.get("id"))
        # prepare() durably stores this command and its outbox. Move the cursor
        # before transport delivery so a send failure cannot hand the command to
        # the old poller; --resume flushes the same outbox without another turn.
        adapter.handle_update(update)
        run.update(offset=update["update_id"] + 1)
        adapter.flush()


def delivery_status(store):
    counts = {row["status"]: row["n"] for row in pair.rows(store.path,
        "SELECT status,COUNT(*) AS n FROM telegram_deliveries WHERE scope=? GROUP BY status", (store.scope,))}
    status = ("failed" if counts.get("failed") else "inconclusive" if counts.get("pending")
              else "passed" if counts.get("sent") else "not_run")
    return status, counts


def evidence(run, client, payment, database, adapter, *, final=False):
    paid = pair.safety_snapshot(database)
    receipts = pair.payment_receipts(database)
    selected = chat_id(database, run.state["telegram_id"])
    view = api(client, "GET", f"{payment}/api/chats/{selected}") if selected else None
    calls, cost = pair.usage(database)
    require(calls <= pair.MAX_CALLS and cost <= pair.BUDGET_RUB, "Превышен лимит модели.")
    pair_ok = (paid == set(pair.AMOUNTS) and set(receipts) == set(pair.AMOUNTS)
               and len(set(receipts.values())) == 2 and view is not None
               and view["received"] == 120_000 and view["plan"]["remaining"] == 220_000
               and all(any(item["number"] == number and item["status"] == "succeeded"
                           for item in view["receipts"]) for number in receipts.values()))
    events = pair.rows(database, "SELECT arguments,result FROM mcp_log WHERE tool='agent_turn'")
    real_turns = sum(json.loads(row["arguments"]).get("source") == "model"
                     and json.loads(row["arguments"]).get("fallback") is False
                     and json.loads(row["result"]).get("status") == "finished" for row in events)
    delivery, delivery_counts = delivery_status(adapter.store)
    report = {"status": "passed" if pair_ok and delivery == "passed" else "inconclusive", "payments_rub": sorted(paid),
              "received_rub": view["received"] if view else 0,
              "remaining_rub": view["plan"]["remaining"] if view and view.get("plan") else None,
              "receipts": [{"amount_rub": amount, "number": number} for amount, number in receipts.items()],
              "telegram_identity": "passed", "telegram_api_sends": run.state.get("telegram_sends", 0),
              "telegram_outbox": delivery, "telegram_delivery_counts": delivery_counts,
              "checkout": "local_teaching" if run.state["local_checkout"] else "hackathon_test_shop",
              "external_payments": "not_run" if run.state["local_checkout"] else
                  ("passed" if pair_ok else "inconclusive"),
              "actual_device_display": "not_run", "model_calls": calls, "model_cost_rub": str(cost),
              "model_finished_turns": real_turns, "model_quality": "not_run",
              "browser_manual_check": "not_run", "automatic_debits": "not_run", "third_payment": "not_run"}
    target = run.directory / "evidence.json"
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(target, 0o600)
    print(f"{report['status']} · получено {report['received_rub']} ₽; чеков {len(receipts)}; "
          f"модель {calls}/{pair.MAX_CALLS}, {cost}/{pair.BUDGET_RUB} ₽. {target}", flush=True)
    if final:
        require(pair_ok, "Два платежа и два чека ещё не подтверждены. Проверка сохранена.")
    return report


def live(args, values, stack):
    from after_visit import AfterVisit
    from clinic_assistant import ClinicAssistant
    from identity import IdentityStore
    from settings import PROFILES
    from telegram_bot import TelegramAPI, TelegramAdapter, TelegramStore

    scope = ("Локальная учебная касса; внешние MCP, платежи и модель отключены." if args.local_checkout else
             f"Тестовый магазин {pair.TEST_SHOP}; Gemini максимум 6 вызовов / 2 ₽.")
    print(f"{scope} Суммы: 20 000 + 100 000 ₽.\n"
          "Старый poller должен быть остановлен. getUpdates общий для всего бота; чужой update остановит прогон.", flush=True)
    require(input(f"Для временного переключения введите CUTOVER @{BOT}: ").strip() == f"CUTOVER @{BOT}",
            "Переключение не подтверждено; сеть не запускалась.")
    telegram_client = stack.enter_context(httpx.Client(trust_env=False, timeout=35, follow_redirects=False))
    token = values["TELEGRAM_BOT_TOKEN"]
    bot = TelegramAPI(token, telegram_client)
    metadata = telegram_metadata(token, telegram_client, "getMe")
    require(isinstance(metadata, dict) and metadata.get("username", "").casefold() == BOT.casefold()
            and str(metadata.get("id")) == bot.bot_id, "Токен принадлежит другому боту.")
    webhook = telegram_metadata(token, telegram_client, "getWebhookInfo")
    require(isinstance(webhook, dict) and not webhook.get("url"),
            "У бота активен webhook. Скрипт его не удаляет; согласуйте переключение отдельно.")
    run = open_run(args, stack, bot.bot_id)
    stack.callback(handoff_offset, bot, run)
    page = PairingPage(stack)
    telegram_id = bind_patient(bot, run, page)
    clinic_db, payment_db = run.directory / "clinic.sqlite3", run.directory / "payment.sqlite3"
    if payment_db.exists():
        pair.safety_snapshot(payment_db)
    else:
        # Apply the service's own baseline schema before exposing any HTTP route.
        # Its normal startup still applies its normal migrations afterwards.
        with closing(sqlite3.connect(payment_db)) as db:
            db.executescript((args.payment_app / "schema.sql").read_text(encoding="utf-8"))
        os.chmod(payment_db, 0o600)
    install_guards(payment_db, telegram_id)
    payment_socket, payment = pair.reserve(stack, run.state.get("payment_port", 0))
    clinic_socket, clinic = pair.reserve(stack, run.state.get("clinic_port", 0))
    run.update(payment_port=urlsplit(payment).port, clinic_port=urlsplit(clinic).port)
    client = stack.enter_context(httpx.Client(trust_env=False, timeout=70, follow_redirects=False))
    plan_key, event_key, password = (secrets.token_urlsafe(32) for _ in range(3))
    environment = ({"YOOKASSA_DEMO": "1", "YOOKASSA_TEST_SHOW": "0", "YOOKASSA_MCP_SHOP": SHOP,
                    "YOOKASSA_MCP_URL": payment + "/demo/mcp", "PRIMARY_CLINIC_NAME": "АТЛАС"}
                   if args.local_checkout else pair.configured_environment(values))
    launch(stack, client, args.payment_app, payment_socket, payment,
           local_environment(**environment, **pair.remaining_limits(payment_db), DATABASE_PATH=str(payment_db),
               PUBLIC_BASE_URL=payment, SELLER_PASSWORD=password,
               PRIMARY_CLINIC_PLAN_KEY_SHA256=hashlib.sha256(plan_key.encode()).hexdigest()),
           "Первый шаг", args.payment_python)
    config = {CLINIC_ID: {"base_url": payment, "shop": SHOP, "plan_key": plan_key, "event_key": event_key}}
    launch(stack, client, CLINIC_APP, clinic_socket, clinic,
           local_environment(CLINIC_DB_PATH=str(clinic_db), FIRST_STEP_CLINICS=json.dumps(config),
                             TELEGRAM_BOT_USERNAME=BOT), "АТЛАС", sys.executable)
    capabilities = api(client, "GET", payment + "/api/clinic-integration", headers={"X-Seller-Key": plan_key})
    require(capabilities.get("shop") == SHOP and all(capabilities.get(key) is True for key in
            ("sandbox", "clinic_followup", "clinic_web_chat", "native_telegram", "native_notifications")),
            "Сервис не подтвердил тестовый магазин и оба канала АТЛАС.")
    identities = IdentityStore(clinic_db)
    patient = identities.telegram_patient(CLINIC_ID, telegram_id)
    require(identities.telegram_accounts(CLINIC_ID) == [(telegram_id, patient)], "В базе появился другой пациент.")
    assistant = stack.enter_context(closing(ClinicAssistant(clinic_db, PROFILES)))
    adapter = TelegramAdapter(CLINIC_ID, assistant, identities,
        TelegramStore(clinic_db, f"{bot.bot_id}:{CLINIC_ID}"), ScopedBotAPI(bot, run),
        after_visit=AfterVisit(clinic_db, configs=config, client=client))
    if "event" not in run.state:
        # A crash while preparing this synthetic visit must not duplicate it.
        require(not run.state.get("event_started"), "Создание визита прервано. Нужна локальная сверка базы.")
        run.update(event_started=True)
        run.update(event=completed_visit(clinic_db, patient))
    api(client, "POST", clinic + API + "/after-visit/events", headers={"X-Clinic-Event-Key": event_key},
        json=run.state["event"])
    run.update(initialized=True)
    page.cabinet = clinic + "/cabinet?clinic=atlas&section=plans"
    print(f"Кабинет на этом компьютере: {page.cabinet}\nВ боте /login → вкладка Telegram в кабинете.\n"
          "Первый платёж 20 000 ₽ выбирает пациент. Карта и её подтверждение — только в тестовой кассе.\n"
          "Оператор: status | release 100000 | verify | stop", flush=True)
    # Run through the normal delivery/native-turn paths. No fabricated Telegram
    # updates, receipt contacts, patient free text, checkout requests or successes.
    while True:
        poll_patient(bot, run, adapter)
        pair.safety_snapshot(payment_db)
        if select.select([sys.stdin], [], [], 0)[0]:
            command = sys.stdin.readline().strip()
            if command == "stop" or not command:
                evidence(run, client, payment, payment_db, adapter)
                return
            if command == "release 100000":
                release_second(run, client, payment, ("seller", password), payment_db, telegram_id)
            elif command in {"status", "verify"}:
                # Not-yet-paid is a status, not a reason to interrupt the patient.
                evidence(run, client, payment, payment_db, adapter)
            else:
                print("Команды: status | release 100000 | verify | stop", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--payment-app", type=Path, required=True)
    parser.add_argument("--payment-python", default=sys.executable)
    parser.add_argument("--config", type=Path, help="явно выбранный JSON с правами 0600, не dotenv")
    parser.add_argument("--resume", type=Path)
    parser.add_argument("--local-checkout", action="store_true", help="реальный Telegram, локальная касса без модели/MCP")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preflight", "--check", action="store_true")
    mode.add_argument("--live", "--ready", action="store_true")
    args = parser.parse_args(argv)
    args.payment_app = args.payment_app.resolve()
    try:
        require(all((args.payment_app / name).is_file() for name in ("main.py", "seller.py", "agent.py", "model.py", "schema.sql")),
                "--payment-app должен указывать на платёжный сервис.")
        values, missing = configuration(os.environ, args.config, local_checkout=args.local_checkout)
        if not args.live:
            print("passed · локальные файлы и разрешённые цели; сеть, Telegram и checkout: not_run.")
            print("Для --live не заданы: " + ", ".join(missing) if missing else
                  "passed · параметры live заданы; соответствие токенов сервисам: not_run.")
            print("Оплаты: 20 000 + 100 000 ₽. " + ("Локальная касса; внешняя модель и MCP отключены."
                  if args.local_checkout else "Бюджет: 6 вызовов / 2 ₽; только тестовый магазин."))
            return 0
        require(not missing, "Для --live не заданы: " + ", ".join(missing))
        require(sys.stdin.isatty(), "--live требует интерактивного терминала оператора.")
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"
        os.umask(0o077)
        sys.path.insert(0, str(CLINIC_APP))
        with ExitStack() as stack:
            live(args, values, stack)
        return 0
    except (DemoError, OSError, ValueError, sqlite3.Error, httpx.HTTPError) as error:
        message = str(error) if isinstance(error, DemoError) else "Локальная ошибка; сохраните каталог для сверки."
        print(f"inconclusive · {message}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("Остановлено. Серверы закрыты; продолжение только через --live --resume прежнего каталога.")
        return 130
    except Exception:
        # Telegram and dependency exceptions must never print credential-bearing
        # request URLs or a traceback. The same run remains available for review.
        print("inconclusive · Ошибка транспорта или сервиса. Серверы закрыты; используйте прежний --resume.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
