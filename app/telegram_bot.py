"""Telegram transport for the shared clinic assistant.

Run ``python telegram_bot.py --demo`` for an isolated local rehearsal.
``--poll`` explicitly enables network requests with TELEGRAM_BOT_TOKEN.
One polling process owns a bot. Replies and delivery progress survive restarts.
Telegram sendMessage has no idempotency key, so a response lost after successful
delivery can result in a repeated message. Domain commands use request_id and
remain idempotent. Contract: https://core.telegram.org/bots/api
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import tempfile
import time
from typing import Any, Protocol

import httpx

from clinic_assistant import CHAT_COMMANDS


class Assistant(Protocol):
    def reply(
        self, clinic: str, patient: str, text: str, request_id: str | None = None
    ) -> dict[str, Any]: ...

    def due_reminders(self, clinic: str, patient: str) -> list[dict[str, Any]]: ...


class Identities(Protocol):
    def lookup_telegram(self, clinic: str, telegram_id: str) -> str | None: ...

    def telegram_patient(self, clinic: str, telegram_id: str) -> str: ...

    def redeem_link(self, clinic: str, telegram_id: str, code: str) -> str: ...

    def telegram_accounts(self, clinic: str) -> list[tuple[str, str]]: ...


class TelegramError(Exception):
    """An API failure whose message contains no request or response data."""

    def __init__(self, status: int = 0, retry_after: int = 5):
        super().__init__(f"Telegram API error ({status or 'transport'})")
        self.status = status
        self.retry_after = max(1, retry_after)


class TelegramAPI:
    def __init__(self, token: str, client: httpx.Client):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ValueError("Проверьте формат TELEGRAM_BOT_TOKEN.")
        self.bot_id = token.split(":", 1)[0]
        self._url = f"https://api.telegram.org/bot{token}/"
        self._client = client

    def call(self, method: str, payload: dict[str, Any]) -> Any:
        if method not in {"getUpdates", "sendMessage", "answerCallbackQuery"}:
            raise ValueError("Unsupported Telegram method")
        try:
            response = self._client.post(self._url + method, json=payload)
        except httpx.HTTPError:
            raise TelegramError() from None
        try:
            data = response.json()
        except ValueError:
            raise TelegramError(response.status_code if response.is_error else 0) from None
        if not isinstance(data, dict):
            raise TelegramError(response.status_code)
        if response.is_error or data.get("ok") is not True:
            parameters = data.get("parameters") or {}
            delay = parameters.get("retry_after", 5) if isinstance(parameters, dict) else 5
            status = data.get("error_code", response.status_code)
            raise TelegramError(
                status if isinstance(status, int) else response.status_code,
                delay if isinstance(delay, int) else 5,
            )
        return data.get("result")


class TelegramStore:
    """Small durable outbox and callback registry in the application database."""

    def __init__(self, path: Path | str, scope: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.scope = scope
        with self.connection() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS telegram_offsets (
                    scope TEXT PRIMARY KEY,
                    next_update INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS telegram_deliveries (
                    scope TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    requests TEXT NOT NULL,
                    position INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    patient TEXT,
                    reminder_id TEXT,
                    PRIMARY KEY (scope, event_id)
                );
                CREATE TABLE IF NOT EXISTS telegram_actions (
                    scope TEXT NOT NULL,
                    token TEXT NOT NULL,
                    telegram_id TEXT NOT NULL,
                    patient TEXT NOT NULL,
                    value TEXT NOT NULL,
                    PRIMARY KEY (scope, token)
                );
                """
            )

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def offset(self) -> int:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT next_update FROM telegram_offsets WHERE scope = ?", (self.scope,)
            ).fetchone()
        return row[0] if row else 0

    def contains(self, event_id: str) -> bool:
        with self.connection() as connection:
            return connection.execute(
                "SELECT 1 FROM telegram_deliveries WHERE scope = ? AND event_id = ?",
                (self.scope, event_id),
            ).fetchone() is not None

    def action(self, token: str, telegram_id: str, patient: str) -> str | None:
        with self.connection() as connection:
            row = connection.execute(
                """SELECT value FROM telegram_actions
                   WHERE scope = ? AND token = ? AND telegram_id = ? AND patient = ?""",
                (self.scope, token, telegram_id, patient),
            ).fetchone()
        return row[0] if row else None

    def prepare(
        self,
        event_id: str,
        telegram_id: str | None,
        patient: str | None,
        reply: dict[str, Any] | None,
        *,
        update_id: int | None = None,
        callback_id: str | None = None,
        reminder_id: str | None = None,
    ) -> None:
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM telegram_deliveries WHERE scope = ? AND event_id = ?",
                (self.scope, event_id),
            ).fetchone():
                return
            requests = []
            if callback_id:
                requests.append(["answerCallbackQuery", {"callback_query_id": callback_id}])
            if reply is not None and telegram_id is not None:
                text = str(reply["text"])
                if not text:
                    raise ValueError("Assistant reply must contain text")
                # 2000 Unicode scalars also fit Telegram's 4096 UTF-16 unit limit.
                for start in range(0, len(text), 2000):
                    requests.append(
                        ["sendMessage", {"chat_id": telegram_id, "text": text[start:start + 2000]}]
                    )
                keyboard = []
                for action in reply.get("actions", []):
                    token = "a:" + secrets.token_urlsafe(18)
                    connection.execute(
                        "INSERT INTO telegram_actions VALUES (?, ?, ?, ?, ?)",
                        (self.scope, token, telegram_id, patient, action["value"]),
                    )
                    keyboard.append([{"text": action["label"], "callback_data": token}])
                if keyboard:
                    requests[-1][1]["reply_markup"] = {"inline_keyboard": keyboard}
            status = "pending" if requests else "sent"
            connection.execute(
                """INSERT INTO telegram_deliveries
                   (scope, event_id, requests, status, patient, reminder_id)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (self.scope, event_id, json.dumps(requests, ensure_ascii=False), status, patient, reminder_id),
            )
            if update_id is not None:
                connection.execute(
                    """INSERT INTO telegram_offsets VALUES (?, ?)
                       ON CONFLICT(scope) DO UPDATE
                       SET next_update = MAX(next_update, excluded.next_update)""",
                    (self.scope, update_id + 1),
                )

    def pending(self) -> list[sqlite3.Row]:
        with self.connection() as connection:
            return connection.execute(
                """SELECT * FROM telegram_deliveries
                   WHERE scope = ? AND status = 'pending' ORDER BY rowid""",
                (self.scope,),
            ).fetchall()

    def progress(self, event_id: str, position: int, status: str) -> None:
        with self.connection() as connection:
            connection.execute(
                """UPDATE telegram_deliveries SET position = ?, status = ?
                   WHERE scope = ? AND event_id = ?""",
                (position, status, self.scope, event_id),
            )


class TelegramAdapter:
    def __init__(
        self,
        clinic: str,
        assistant: Assistant,
        identities: Identities,
        store: TelegramStore,
        api: TelegramAPI,
    ):
        self.clinic = clinic
        self.assistant = assistant
        self.identities = identities
        self.store = store
        self.api = api

    def handle_update(self, update: dict[str, Any]) -> None:
        update_id = update.get("update_id")
        if type(update_id) is not int or update_id < 0:
            return
        event_id = f"update:{update_id}"
        if self.store.contains(event_id):
            return
        callback = update.get("callback_query")
        message = callback.get("message", {}) if isinstance(callback, dict) else update.get("message", {})
        if not isinstance(message, dict):
            message = {}
        sender = callback.get("from", {}) if isinstance(callback, dict) else message.get("from", {})
        chat = message.get("chat", {})
        if not isinstance(sender, dict) or not isinstance(chat, dict):
            sender, chat = {}, {}
        sender_id = sender.get("id")
        private = (
            chat.get("type") == "private"
            and type(sender_id) is int
            and sender_id > 0
            and chat.get("id") == sender_id
            and not sender.get("is_bot", False)
        )
        if not private:
            self.store.prepare(event_id, None, None, None, update_id=update_id)
            return
        telegram_id = str(sender_id)
        callback_id = callback.get("id") if isinstance(callback, dict) else None
        patient, command, error = self._command(telegram_id, message, callback)
        reply = error
        if reply is None:
            reply = self.assistant.reply(
                self.clinic, patient, command,
                request_id=f"telegram:{self.api.bot_id}:{update_id}",
            )
        self.store.prepare(
            event_id, telegram_id, patient, reply,
            update_id=update_id, callback_id=callback_id,
        )

    def _command(self, telegram_id: str, message: dict, callback: Any):
        text = message.get("text", "")
        if not isinstance(text, str):
            text = ""
        parts = text.strip().split(maxsplit=1)
        command = parts[0].split("@", 1)[0].casefold() if parts else ""
        if callback is None and command == "/start" and len(parts) == 2:
            try:
                patient = self.identities.redeem_link(self.clinic, telegram_id, parts[1])
            except ValueError:
                return None, "", {
                    "text": "Ссылка привязки недоступна. Получите новую ссылку в личном кабинете.",
                    "actions": [],
                }
            return patient, "start", None
        patient = self.identities.lookup_telegram(self.clinic, telegram_id)
        if patient is None:
            if callback is None and (text.strip().casefold() == "начать" or (command == "/register" and len(parts) == 1)):
                patient = self.identities.telegram_patient(self.clinic, telegram_id)
                return patient, "start", None
            return None, "", {
                "text": (
                    "Здравствуйте! Я помогу выбрать врача, узнать цены и управлять записью. "
                    "Оплата в этом стенде учебная, без списания денег.\n"
                    "Если у вас уже есть кабинет на сайте, откройте его и нажмите «Связать Telegram»: "
                    "ссылка со /start привяжет бота к вашим записям.\n"
                    "Для отдельной регистрации через Telegram напишите «Начать» или /register. После входа справка доступна по /help."
                ),
                "actions": [],
            }
        if isinstance(callback, dict):
            token = callback.get("data")
            action = self.store.action(token, telegram_id, patient) if isinstance(token, str) else None
            if action is None:
                return patient, "", {
                    "text": "Эта кнопка недоступна. Откройте актуальные записи.",
                    "actions": [{"label": "Мои записи", "value": "visits"}],
                }
            return patient, action, None
        if text.strip().casefold() == "начать":
            return patient, "start", None
        if not text.strip():
            return patient, "", {
                "text": "Напишите вопрос текстом или выберите действие.",
                "actions": [{"label": "Мои записи", "value": "visits"}],
            }
        if len(text) > 2000:
            return patient, "", {
                "text": "Сократите сообщение до 2000 символов, пожалуйста.",
                "actions": [{"label": "Мои записи", "value": "visits"}],
            }
        if len(parts) == 1 and command in CHAT_COMMANDS:
            return patient, CHAT_COMMANDS[command], None
        return patient, text, None

    def queue_reminders(self) -> None:
        for telegram_id, patient in self.identities.telegram_accounts(self.clinic):
            for reminder in self.assistant.due_reminders(self.clinic, patient):
                reminder_id = str(reminder["id"])
                self.store.prepare(
                    f"reminder:{patient}:{reminder_id}", telegram_id, patient, reminder,
                    reminder_id=reminder_id,
                )

    def flush(self) -> None:
        for delivery in self.store.pending():
            event_id = delivery["event_id"]
            if delivery["reminder_id"]:
                current = self.assistant.due_reminders(self.clinic, delivery["patient"])
                if all(str(reminder["id"]) != delivery["reminder_id"] for reminder in current):
                    self.store.progress(event_id, delivery["position"], "superseded")
                    continue
            requests = json.loads(delivery["requests"])
            for position in range(delivery["position"], len(requests)):
                method, payload = requests[position]
                try:
                    self.api.call(method, payload)
                except TelegramError as error:
                    if method == "answerCallbackQuery" and error.status == 400:
                        # Old callback acknowledgements expire independently of commands.
                        pass
                    elif error.status in {400, 403, 404}:
                        self.store.progress(event_id, position, "failed")
                        break
                    else:
                        raise
                status = "sent" if position + 1 == len(requests) else "pending"
                self.store.progress(event_id, position + 1, status)

    def poll_once(self) -> None:
        self.flush()
        self.queue_reminders()
        self.flush()
        updates = self.api.call(
            "getUpdates",
            {"offset": self.store.offset(), "timeout": 25,
             "allowed_updates": ["message", "callback_query"]},
        )
        if not isinstance(updates, list):
            raise TelegramError()
        valid = [item for item in updates if isinstance(item, dict) and type(item.get("update_id")) is int]
        for update in sorted(valid, key=lambda item: item["update_id"]):
            self.handle_update(update)
            self.flush()


def rehearse(assistant_type: Any, profiles: Path, clinic: str) -> None:
    with tempfile.TemporaryDirectory(prefix="clinic-telegram-demo-") as temporary:
        assistant = assistant_type(Path(temporary) / "demo.db", profiles)
        patient = "local-telegram-rehearsal"
        command = "start"
        print("Локальная репетиция Telegram. Выберите номер кнопки или напишите сообщение. /exit завершает.")
        while True:
            reply = assistant.reply(clinic, patient, command)
            print(reply["text"])
            actions = reply.get("actions", [])
            for number, action in enumerate(actions, 1):
                print(f"{number}. {action['label']}")
            try:
                command = input("> ").strip()
            except EOFError:
                break
            if command == "/exit":
                break
            if command.isdigit() and 1 <= int(command) <= len(actions):
                command = actions[int(command) - 1]["value"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Telegram-канал ассистента клиники")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--demo", action="store_true", help="Локальная репетиция в терминале")
    modes.add_argument("--poll", action="store_true", help="Запуск подключённого Telegram-бота")
    arguments = parser.parse_args(argv)
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).with_name(".env"), override=False)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if arguments.poll and not token:
        print("Добавьте TELEGRAM_BOT_TOKEN в локальное окружение. Для репетиции используйте --demo.", file=sys.stderr)
        return 2
    from clinic_assistant import ClinicAssistant
    from identity import IdentityStore
    from settings import PROFILES, db_path

    clinic = os.environ.get("CLINIC_ID", "atlas")
    if arguments.demo:
        rehearse(ClinicAssistant, PROFILES, clinic)
        return 0
    # httpx INFO logging includes the URL, which contains Telegram credentials.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    path = db_path()
    assistant = ClinicAssistant(path, PROFILES)
    assistant.catalog(clinic)
    identities = IdentityStore(path)
    with httpx.Client(timeout=httpx.Timeout(35, connect=10)) as client:
        try:
            api = TelegramAPI(token, client)
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 2
        store = TelegramStore(path, f"{api.bot_id}:{clinic}")
        adapter = TelegramAdapter(clinic, assistant, identities, store, api)
        lock_path = Path(path).with_name(f"telegram-{api.bot_id}.lock")
        with lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Этот Telegram-бот уже запущен для данной базы.", file=sys.stderr)
                return 2
            print("Telegram-адаптер запущен. Для остановки нажмите Ctrl+C.")
            while True:
                try:
                    adapter.poll_once()
                except TelegramError as error:
                    if error.status in {401, 409}:
                        print("Проверьте токен и единственный процесс getUpdates для этого бота.", file=sys.stderr)
                        return 2
                    print("Telegram временно недоступен. Повтор запроса будет выполнен автоматически.", file=sys.stderr)
                    retry_at = time.monotonic() + error.retry_after
                    while time.monotonic() < retry_at:
                        time.sleep(max(0, min(retry_at - time.monotonic(), 60)))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Telegram-адаптер остановлен.")
