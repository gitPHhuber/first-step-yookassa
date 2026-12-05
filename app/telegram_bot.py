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
from datetime import datetime
import fcntl
from ipaddress import ip_address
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
from typing import Any, Callable, Protocol
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from clinic_assistant import CHAT_COMMANDS
from patient_text import closing_intent, is_schedule
from telegram_navigation import (
    AFTER_VISIT_ACTION, GUEST_ACTIONS, TEXT_NAVIGATION, button_label, keyboard_reply, navigation_reply,
    normalize_button_text, welcome_reply,
)


KEYBOARD_VERSION = 2
LOGIN_DELIVERY = "telegramLogin"
AFTER_VISIT_DELIVERY = "afterVisit"
AFTER_VISIT_TURN = "afterVisitTurn"
AFTER_VISIT_REPLY = "afterVisitReply"
AFTER_VISIT_NOTIFICATION = "afterVisitNotification"
NOTIFICATION_POLL_INTERVAL = 60
AFTER_VISIT_CALLBACK = re.compile(r"av:([a-f0-9]{32}):([1-9][0-9]{0,18})")
LOGIN_UNAVAILABLE = (
    "Для входа через Telegram сначала создайте профиль кнопкой «Начать в Telegram» "
    "или свяжите Telegram в личном кабинете на сайте клиники."
)
GUEST_ENTRY_TEXT = (
    "Здравствуйте! Здесь можно записаться в клинику и посмотреть план лечения.\n\n"
    "Впервые у нас? Нажмите «Начать в Telegram».\n"
    "Есть профиль на сайте? Выберите «У меня уже есть кабинет».\n\n"
    "Оплата на стенде учебная, без списания денег."
)


def _guest_entry(*, linking: bool = False) -> dict[str, Any]:
    if linking:
        return {
            "text": (
                "Откройте личный кабинет на сайте клиники и нажмите «Связать Telegram». "
                "Перейдите по ссылке обратно в бот.\n\n"
                "После привязки у вас будет один профиль. Записи, новые планы лечения и чеки по ним "
                "будут доступны и здесь, и в личном кабинете."
            ),
            "actions": [{"label": "Назад", "value": "telegram:welcome"}],
            "guest_link_help": True,
        }
    return {"text": GUEST_ENTRY_TEXT, "guest_entry": True}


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

    def telegram_login_code(self, clinic: str, telegram_id: str) -> str: ...


class AfterVisitSource(Protocol):
    def enabled(self, clinic: str) -> bool: ...

    def due(self, clinic: str, patient: str) -> list[dict[str, Any]]: ...

    def telegram_turn(
        self, clinic: str, patient: str, visit_id: str, version: int,
        telegram_id: str, update_id: int, *, text: str | None = None,
        callback: str | None = None, phone: str | None = None, select_plan: bool = False,
    ) -> list[dict[str, Any]]: ...

    def telegram_notifications(
        self, clinic: str, patient: str, visit_id: str, version: int, telegram_id: str,
    ) -> list[dict[str, str]]: ...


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
        self.followup_path = self.path.with_name(self.path.name + ".telegram-followups.sqlite3")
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

    def has_keyboard(self, telegram_id: str, patient: str | None, version: int = KEYBOARD_VERSION) -> bool:
        with self.connection() as connection:
            row = connection.execute(
                """SELECT event_id FROM telegram_deliveries
                   WHERE scope = ? AND patient IS ? AND event_id LIKE ?
                     AND status IN ('pending', 'sent') ORDER BY rowid DESC LIMIT 1""",
                (self.scope, patient, f"keyboard:v%:{telegram_id}:%"),
            ).fetchone()
        return row is not None and row["event_id"].startswith(f"keyboard:v{version}:{telegram_id}:")

    def action(self, token: str, telegram_id: str, patient: str | None) -> str | None:
        with self.connection() as connection:
            row = connection.execute(
                """SELECT value FROM telegram_actions
                   WHERE scope = ? AND token = ? AND telegram_id = ? AND patient = ?""",
                (self.scope, token, telegram_id, patient or ""),
            ).fetchone()
        return row[0] if row else None

    @contextmanager
    def followup_connection(self):
        descriptor = os.open(self.followup_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        connection = sqlite3.connect(self.followup_path, timeout=15)
        try:
            with connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS active_followups (
                       scope TEXT NOT NULL, telegram_id TEXT NOT NULL,
                       patient TEXT NOT NULL, ref TEXT NOT NULL,
                       PRIMARY KEY (scope, telegram_id))"""
                )
                yield connection
        finally:
            connection.close()

    def active_followup(self, telegram_id: str, patient: str) -> str | None:
        if not self.followup_path.exists():
            return None
        with self.followup_connection() as connection:
            row = connection.execute(
                "SELECT ref FROM active_followups WHERE scope = ? AND telegram_id = ? AND patient = ?",
                (self.scope, telegram_id, patient),
            ).fetchone()
        return row[0] if row else None

    def set_followup(self, telegram_id: str, patient: str, ref: str | None) -> None:
        if ref is None and not self.followup_path.exists():
            return
        with self.followup_connection() as connection:
            if ref is None:
                connection.execute(
                    "DELETE FROM active_followups WHERE scope = ? AND telegram_id = ? AND patient = ?",
                    (self.scope, telegram_id, patient),
                )
            else:
                connection.execute(
                    """INSERT INTO active_followups VALUES (?, ?, ?, ?)
                       ON CONFLICT(scope, telegram_id) DO UPDATE SET patient = excluded.patient, ref = excluded.ref""",
                    (self.scope, telegram_id, patient, ref),
                )

    def back_action(self, telegram_id: str, patient: str) -> str:
        with self.connection() as connection:
            row = connection.execute(
                """SELECT requests FROM telegram_deliveries
                   WHERE scope = ? AND patient = ? AND reminder_id IS NULL
                     AND event_id LIKE 'update:%'
                   ORDER BY rowid DESC LIMIT 1""",
                (self.scope, patient),
            ).fetchone()
        if row:
            for method, payload in reversed(json.loads(row["requests"])):
                if method != "sendMessage" or payload["chat_id"] != telegram_id:
                    continue
                for buttons in payload.get("reply_markup", {}).get("inline_keyboard", []):
                    for button in buttons:
                        if "callback_data" in button and normalize_button_text(button["text"]) == "назад":
                            return self.action(button["callback_data"], telegram_id, patient) or "start"
        return "start"

    def delivered_followups(self, telegram_id: str, patient: str) -> set[str]:
        with self.connection() as connection:
            rows = connection.execute(
                """SELECT requests FROM telegram_deliveries
                   WHERE scope = ? AND patient = ? AND status = 'sent'
                     AND (event_id LIKE 'after-visit:%' OR event_id LIKE 'native-notice:%')
                     AND rowid > COALESCE((
                         SELECT MAX(rowid) FROM telegram_deliveries
                         WHERE scope = ? AND patient = ? AND event_id LIKE 'update:%'
                     ), 0)""",
                (self.scope, patient, self.scope, patient),
            ).fetchall()
        # A foreground response consumes the invitation. Explicit menu/back exits
        # therefore survive restarts; a new background invitation can enable it again.
        return {
            payload["ref"] for row in rows for method, payload in json.loads(row["requests"])
            if method in {AFTER_VISIT_DELIVERY, AFTER_VISIT_NOTIFICATION}
            and payload.get("chat_id") == telegram_id and payload.get("ref") is not None
        }

    def clinic_flow_active(self, telegram_id: str, patient: str) -> bool:
        # A background invitation must not take over a booking/payment selection.
        # Consult the last foreground keyboard, not later background deliveries.
        with self.connection() as connection:
            row = connection.execute(
                """SELECT requests FROM telegram_deliveries
                   WHERE scope = ? AND patient = ? AND event_id LIKE 'update:%'
                   ORDER BY rowid DESC LIMIT 1""",
                (self.scope, patient),
            ).fetchone()
            if row is None:
                return False
            for method, payload in json.loads(row["requests"]):
                if method != "sendMessage" or payload.get("chat_id") != telegram_id:
                    continue
                for buttons in payload.get("reply_markup", {}).get("inline_keyboard", []):
                    for button in buttons:
                        action = connection.execute(
                            """SELECT value FROM telegram_actions
                               WHERE scope = ? AND telegram_id = ? AND patient = ? AND token = ?""",
                            (self.scope, telegram_id, patient, button.get("callback_data")),
                        ).fetchone()
                        if action and action[0].startswith((
                            "service:", "b:", "s:", "reslot:", "visit:", "cancel:", "move:",
                            "agree:", "demo:", "pay:", "plan:", "plan_stage:", "plan_payment:",
                        )):
                            return True
        return False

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
        url_button: dict[str, str] | None = None,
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
            if reply is not None and telegram_id is not None and reply.get("telegram_login"):
                requests.append([LOGIN_DELIVERY, {"chat_id": telegram_id}])
            elif reply is not None and "followup_turn" in reply:
                requests.append([AFTER_VISIT_TURN, {
                    "chat_id": telegram_id, "ref": reply["followup_turn"], "update_id": update_id,
                    "turn": reply["turn"],
                }])
            elif reply is not None and telegram_id is not None and "after_visit" in reply:
                requests.append([AFTER_VISIT_DELIVERY, {
                    "chat_id": telegram_id, "ref": reply["after_visit"],
                }])
            elif reply is not None and telegram_id is not None and "native_notification" in reply:
                requests.append([AFTER_VISIT_NOTIFICATION, {
                    "chat_id": telegram_id, "ref": reply["ref"],
                    "notification_id": reply["native_notification"],
                }])
            elif reply is not None and telegram_id is not None:
                text = str(reply["text"])
                if not text:
                    raise ValueError("Assistant reply must contain text")
                # 2000 Unicode scalars also fit Telegram's 4096 UTF-16 unit limit.
                for start in range(0, len(text), 2000):
                    requests.append(
                        ["sendMessage", {"chat_id": telegram_id, "text": text[start:start + 2000]}]
                    )
                keyboard = []
                previous_row = None
                for action in reply.get("actions", []):
                    token = "a:" + secrets.token_urlsafe(18)
                    connection.execute(
                        "INSERT INTO telegram_actions VALUES (?, ?, ?, ?, ?)",
                        (self.scope, token, telegram_id, patient or "", action["value"]),
                    )
                    button = {"text": button_label(action["label"], action["value"]), "callback_data": token}
                    row = action.get("row")
                    if row and row == previous_row and len(keyboard[-1]) < 2:
                        keyboard[-1].append(button)
                    else:
                        keyboard.append([button])
                    previous_row = row
                if url_button:
                    keyboard.insert(0, [url_button])
                if keyboard:
                    requests[-1][1]["reply_markup"] = {"inline_keyboard": keyboard}
                elif reply.get("reply_keyboard"):
                    requests[-1][1]["reply_markup"] = reply["reply_keyboard"]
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

    def resolve_followup(self, event_id: str, requests: list, position: int,
                         telegram_id: str, patient: str, ref: str | None, replies: list[dict]) -> None:
        """Store only rendered replies before delivery so a send retry never reruns a turn."""
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for reply in replies:
                rows = reply.get("reply_markup", {}).get("inline_keyboard", [])
                for row in rows:
                    for button in row:
                        if not re.fullmatch(r"[a-f0-9]{32}", button.get("callback_data", "")):
                            continue
                        upstream = button["callback_data"]
                        token = "a:" + secrets.token_urlsafe(18)
                        connection.execute(
                            "INSERT INTO telegram_actions VALUES (?, ?, ?, ?, ?)",
                            (self.scope, token, telegram_id, patient, f"ft:{ref}:{upstream}"),
                        )
                        button["callback_data"] = token
            requests[position:position + 1] = [
                [AFTER_VISIT_REPLY, {"chat_id": telegram_id, "ref": ref, "body": reply}] for reply in replies
            ]
            status = "pending" if position < len(requests) else "sent"
            connection.execute(
                """UPDATE telegram_deliveries SET requests = ?, status = ?
                   WHERE scope = ? AND event_id = ?""",
                (json.dumps(requests, ensure_ascii=False), status, self.scope, event_id),
            )


class TelegramAdapter:
    def __init__(
        self,
        clinic: str,
        assistant: Assistant,
        identities: Identities,
        store: TelegramStore,
        api: TelegramAPI,
        after_visit: AfterVisitSource | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        cabinet_origin: str = "",
    ):
        self.clinic = clinic
        self.assistant = assistant
        self.identities = identities
        self.store = store
        self.api = api
        self.after_visit = after_visit
        self.clock = clock
        self._cabinet_url_button = self._website_cabinet_button(cabinet_origin)
        self._notification_poll_at: dict[tuple[str, str, str], float] = {}
        self._notification_retry_at: dict[str, float] = {}

    def _website_cabinet_button(self, origin: str) -> dict[str, str] | None:
        origin = origin.strip()
        if not origin or any(char.isspace() for char in origin) or any(char in origin for char in "\\?#"):
            return None
        try:
            target = urlsplit(origin)
            host = (target.hostname or "").rstrip(".")
            port = target.port
        except ValueError:
            return None
        if (target.scheme != "https" or not host or target.path not in {"", "/"}
                or target.username is not None or target.password is not None or port == 0):
            return None
        try:
            address = ip_address(host)
            public_host = address.is_global and not address.is_multicast
        except ValueError:
            domain, dot, suffix = host.rpartition(".")
            public_host = (
                bool(domain and dot and suffix and not suffix.isdecimal())
                and suffix not in {"local", "localhost", "internal"}
            )
        if not public_host:
            return None
        label = "Открыть кабинет АТЛАС" if self.clinic == "atlas" else "Открыть кабинет"
        query = urlencode({"clinic": self.clinic})
        return {"text": label, "url": f"https://{target.netloc}/cabinet?{query}"}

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
        text = message.get("text", "")
        parts = text.strip().split(maxsplit=1) if isinstance(text, str) else []
        private_command = parts[0].split("@", 1)[0].casefold() if parts and callback is None else ""
        previous_patient = self.identities.lookup_telegram(self.clinic, telegram_id)
        had_followup = previous_patient is not None and self.store.active_followup(telegram_id, previous_patient)
        patient, command, error = self._command(telegram_id, message, callback)
        reply = error
        if reply is None:
            if command == "after_visit":
                reply = {"after_visit": None}
            else:
                reply = self.assistant.reply(
                    self.clinic, patient, command,
                    request_id=f"telegram:{self.api.bot_id}:{update_id}",
                )
                if command == "resume" and private_command == "/start" and len(parts) == 2:
                    reply = {**reply, "text": f"Telegram связан с личным кабинетом.\n\n{reply['text']}"}
        after_visit_enabled = self.after_visit is not None and self.after_visit.enabled(self.clinic)
        if patient is not None and not any(
            key in reply for key in ("telegram_login", "after_visit", "followup_turn")
        ):
            reply = navigation_reply(reply, command)
            if command == "start":
                reply["actions"].append({"label": "Войти на сайт", "value": "site_login"})
                if after_visit_enabled:
                    label, action = AFTER_VISIT_ACTION
                    reply["actions"].append({"label": label, "value": action})
        # A separate durable message preserves both the always-visible menu and
        # the context-specific inline actions. Only foreground private updates
        # can install it; background reminders never open or replace keyboards.
        keyboard_patient = patient or self.identities.lookup_telegram(self.clinic, telegram_id)
        keyboard_version = KEYBOARD_VERSION + int(after_visit_enabled and keyboard_patient is not None)
        keyboard_event = f"keyboard:v{keyboard_version}:{telegram_id}:{update_id}"
        explicit_restore = private_command in {"/start", "/menu"}
        if (
            explicit_restore or bool(had_followup and not self.store.active_followup(telegram_id, previous_patient))
            or self.store.contains(keyboard_event)
            or not self.store.has_keyboard(telegram_id, keyboard_patient, keyboard_version)
        ):
            # If the process stopped after preparing this event, reusing its
            # id also keeps the callback ACK here instead of duplicating it.
            keyboard = keyboard_reply(
                authenticated=keyboard_patient is not None, after_visit_enabled=after_visit_enabled,
            )
            if reply.get("guest_entry"):
                # The guest welcome has no contextual actions and can carry the permanent menu itself.
                keyboard["text"] = reply["text"]
                reply = None
            self.store.prepare(keyboard_event, telegram_id, keyboard_patient, keyboard, callback_id=callback_id)
            callback_id = None
        self.store.prepare(
            event_id, telegram_id, patient, reply,
            update_id=update_id, callback_id=callback_id,
            url_button=self._cabinet_url_button if reply and reply.get("guest_link_help") else None,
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
                    "actions": [{"label": "Назад", "value": "telegram:welcome"}],
                }
            return patient, "resume", None
        patient = self.identities.lookup_telegram(self.clinic, telegram_id)
        active = self.store.active_followup(telegram_id, patient) if patient is not None else None
        if callback is None and command == "/login" and len(parts) == 1:
            if patient is None:
                reply = welcome_reply()
                reply["text"] = LOGIN_UNAVAILABLE
                return None, "", reply
            return patient, "", {"telegram_login": True}
        if isinstance(callback, dict):
            token = callback.get("data")
            selected = AFTER_VISIT_CALLBACK.fullmatch(token) if isinstance(token, str) else None
            if patient is not None and selected is not None:
                # Check the owner and current version again when executing the turn.
                return patient, "", {"followup_turn": ":".join(selected.groups()), "turn": {}}
            if patient is not None and token == "av:cabinet":
                self.store.set_followup(telegram_id, patient, None)
                return patient, "", {"telegram_login": True}
            if patient is not None and token == "av:menu":
                self.store.set_followup(telegram_id, patient, None)
                return patient, "after_visit", None
            action = self.store.action(token, telegram_id, patient) if isinstance(token, str) else None
            if action is None and patient is not None and isinstance(token, str):
                guest_action = self.store.action(token, telegram_id, None)
                if guest_action in GUEST_ACTIONS:
                    action = guest_action
            if action == "telegram:register":
                patient = patient or self.identities.telegram_patient(self.clinic, telegram_id)
                return patient, "start", None
            if action in {"telegram:link", "telegram:welcome"}:
                if patient is not None:
                    return patient, "start", None
                return None, "", _guest_entry(linking=action == "telegram:link")
            if patient is not None and action == "site_login":
                return patient, "", {"telegram_login": True}
            if patient is not None and action is not None:
                if action.startswith("fq:"):
                    visit_id, version, question = action[3:].split(":", 2)
                    ref = f"{visit_id}:{version}"
                    self.store.set_followup(telegram_id, patient, ref)
                    return patient, "", {"followup_turn": ref, "turn": {"text": question, "select_plan": True}}
                if action.startswith("ft:"):
                    ref, _, value = action[3:].rpartition(":")
                    if active == ref:
                        return patient, "", {"followup_turn": ref, "turn": {"callback": value}}
                    return patient, "", {
                        "text": "Эта кнопка относится к другому разговору. Откройте актуальный план у куратора.",
                        "actions": [{"label": AFTER_VISIT_ACTION[0], "value": AFTER_VISIT_ACTION[1]}],
                    }
                self.store.set_followup(telegram_id, patient, None)
                return patient, action, None
            if patient is not None:
                return patient, "", {
                    "text": "Эта кнопка недоступна. Откройте актуальные записи.",
                    "actions": [{"label": "Мои записи", "value": "visits"}],
                }
            return None, "", _guest_entry()
        normalized = normalize_button_text(text)
        if patient is None:
            closing = closing_intent(text)
            if closing is not None:
                reply = welcome_reply()
                reply["text"] = (
                    "Хорошо, можно вернуться к этому позже. До свидания! Всего доброго."
                    if closing == "defer" else "До свидания! Всего доброго."
                )
                return None, "", reply
            if normalized in {"начать", "начать в telegram"} or (command == "/register" and len(parts) == 1):
                patient = self.identities.telegram_patient(self.clinic, telegram_id)
                return patient, "start", None
            return None, "", _guest_entry(linking=normalized == "у меня уже есть кабинет")
        if normalized in TEXT_NAVIGATION:
            self.store.set_followup(telegram_id, patient, None)
            return patient, TEXT_NAVIGATION[normalized], None
        if command in {"/start", "/menu"} and len(parts) == 1:
            self.store.set_followup(telegram_id, patient, None)
            return patient, "start", None
        if normalized == "назад":
            if active is not None:
                self.store.set_followup(telegram_id, patient, None)
                return patient, "after_visit", None
            return patient, self.store.back_action(telegram_id, patient), None
        if len(parts) == 1 and command in CHAT_COMMANDS:
            self.store.set_followup(telegram_id, patient, None)
            return patient, CHAT_COMMANDS[command], None
        if active is None:
            implicit = self._implicit_followup(telegram_id, patient, text)
            if implicit is not None:
                return patient, "", implicit
        if active is not None:
            contact = message.get("contact")
            if isinstance(contact, dict):
                phone = re.sub(r"[ ()-]", "", str(contact.get("phone_number", "")))
                if contact.get("user_id") == int(telegram_id) and re.fullmatch(r"\+?[1-9][0-9]{9,14}", phone):
                    return patient, "", {"followup_turn": active, "turn": {"phone": "+" + phone.lstrip("+")}}
                return patient, "", {"text": "Используйте кнопку «Отправить мой номер» для своего номера."}
            if text.strip() and len(text.strip()) <= 1200:
                return patient, "", {"followup_turn": active, "turn": {"text": text.strip()}}
            return patient, "", {"text": "Напишите куратору текстом до 1200 символов или выберите действие."}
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
        return patient, text, None

    def _implicit_followup(self, telegram_id: str, patient: str, text: str) -> dict | None:
        # Resolve context only from this patient's delivered, still-current plans.
        # Once selected, the agent receives the original message without parsing it here.
        normalized = text.casefold().replace("ё", "е")
        if (not text.strip() or len(text.strip()) > 1200 or closing_intent(text) is not None
                or is_schedule(normalized)
                or re.search(r"\b(?:запис\w*|отмен\w*|перенос\w*|перенес\w*)\b", normalized)
                or self.store.clinic_flow_active(telegram_id, patient)):
            return None
        delivered = self.store.delivered_followups(telegram_id, patient)
        plans = [plan for plan in self._followups(patient, None)
                 if plan.get("native_telegram") is True
                 and f"{plan['visit_id']}:{plan['version']}" in delivered]
        if len(plans) == 1:
            ref = f"{plans[0]['visit_id']}:{plans[0]['version']}"
            self.store.set_followup(telegram_id, patient, ref)
            return {"followup_turn": ref, "turn": {"text": text.strip()}}
        if plans:
            return {
                "text": "К какому плану относится ваш вопрос? Выберите план, и я передам вопрос куратору.",
                "actions": [{
                    "label": self._plan_button_label(plan, index),
                    "value": f"fq:{plan['visit_id']}:{plan['version']}:{text.strip()}",
                } for index, plan in enumerate(plans[:8], start=1)],
            }
        return None

    def queue_reminders(self) -> None:
        active_notification_keys = set()
        for telegram_id, patient in self.identities.telegram_accounts(self.clinic):
            for reminder in self.assistant.due_reminders(self.clinic, patient):
                reminder_id = str(reminder["id"])
                self.store.prepare(
                    f"reminder:{patient}:{reminder_id}", telegram_id, patient,
                    navigation_reply(reminder, "reminder"),
                    reminder_id=reminder_id,
                )
            if self.after_visit is not None and self.after_visit.enabled(self.clinic):
                for followup in self.after_visit.due(self.clinic, patient):
                    ref = f"{followup['visit_id']}:{followup['version']}"
                    if followup.get("notify") is not False:
                        self.store.prepare(
                            f"after-visit:{patient}:{ref}", telegram_id, patient,
                            {"after_visit": ref},
                        )
                    if followup.get("native_telegram") is True:
                        key = (patient, telegram_id, ref)
                        active_notification_keys.add(key)
                        self._queue_native_notifications(telegram_id, patient, followup, key)
        self._notification_poll_at = {
            key: due for key, due in self._notification_poll_at.items() if key in active_notification_keys
        }

    def _queue_native_notifications(self, telegram_id: str, patient: str, plan: dict,
                                    key: tuple[str, str, str]) -> None:
        from after_visit import AfterVisitError

        source = getattr(self.after_visit, "telegram_notifications", None)
        if source is None or self.clock() < self._notification_poll_at.get(key, 0):
            return
        self._notification_poll_at[key] = self.clock() + NOTIFICATION_POLL_INTERVAL
        if self.identities.lookup_telegram(self.clinic, telegram_id) != patient:
            return
        try:
            notifications = source(self.clinic, patient, plan["visit_id"], plan["version"], telegram_id)
        except AfterVisitError:
            # A failed read is retried at the next poll without blocking other patients.
            return
        for notification in notifications:
            self.store.prepare(
                f"native-notice:{patient}:{telegram_id}:{key[2]}:{notification['id']}",
                telegram_id, patient,
                {"native_notification": notification["id"], "ref": key[2]},
            )

    def _native_notification_message(self, patient: str, request: dict, cache: dict) -> dict | None:
        from after_visit import AfterVisitError

        telegram_id, ref = request["chat_id"], request["ref"]
        source = getattr(self.after_visit, "telegram_notifications", None)
        if source is None or self.identities.lookup_telegram(self.clinic, telegram_id) != patient:
            return None
        plans = self._followups(patient, ref)
        if not plans or plans[0].get("native_telegram") is not True:
            return None
        plan = plans[0]
        key = (patient, telegram_id, ref)
        if key not in cache:
            try:
                cache[key] = {
                    item["id"]: item for item in
                    source(self.clinic, patient, plan["visit_id"], plan["version"], telegram_id)
                }
            except AfterVisitError as error:
                cache[key] = error
        notifications = cache[key]
        if isinstance(notifications, AfterVisitError):
            raise notifications
        notification = notifications.get(request["notification_id"])
        # Revalidate after the remote read because ownership or the plan may have changed meanwhile.
        if (notification is None or self.identities.lookup_telegram(self.clinic, telegram_id) != patient
                or not any(item.get("native_telegram") is True for item in self._followups(patient, ref))):
            return None
        return {
            "chat_id": telegram_id, "text": notification["text"],
            "reply_markup": {"inline_keyboard": [[
                {"text": "Ответить куратору", "callback_data": f"av:{ref}"},
            ]]},
        }

    def _followups(self, patient: str, ref: str | None) -> list[dict]:
        followups = (
            self.after_visit.due(self.clinic, patient)
            if self.after_visit is not None and self.after_visit.enabled(self.clinic)
            else []
        )
        if ref is not None:
            followups = [item for item in followups if f"{item['visit_id']}:{item['version']}" == ref]
        return followups

    @staticmethod
    def _cabinet_button() -> dict:
        return {"text": "Войти в свой кабинет", "callback_data": "av:cabinet"}

    @staticmethod
    def _plan_button_label(plan: dict, index: int) -> str:
        title = plan.get("plan_title")
        if not title:
            return f"Ответить по плану {index}"
        starts_at = plan.get("visit_starts_at")
        if isinstance(starts_at, str):
            try:
                date = datetime.fromisoformat(starts_at).strftime("%d.%m")
            except ValueError:
                pass
            else:
                return f"{index}. {date} · {title[:35]}"
        return f"{index}. {title[:42]}"

    def _after_visit_message(self, telegram_id: str, patient: str, ref: str | None) -> dict | None:
        if self.identities.lookup_telegram(self.clinic, telegram_id) != patient:
            return None
        followups = self._followups(patient, ref)
        if not followups:
            if ref is None:
                return {"chat_id": telegram_id, "text": "Здесь появится сообщение куратора после консультации."}
            return None
        buttons = []
        native_plans = [item for item in followups if item.get("native_telegram") is True]
        for index, followup in enumerate(native_plans[:8], start=1):
            label = "Ответить куратору" if len(native_plans) == 1 else self._plan_button_label(followup, index)
            reference = f"av:{followup['visit_id']}:{followup['version']}"
            buttons.append([{"text": label, "callback_data": reference}])
        more_in_cabinet = len(buttons) != len(followups)
        if more_in_cabinet:
            buttons.append([self._cabinet_button()])
        if not native_plans:
            text = "Ваш план после консультации доступен в личном кабинете на сайте клиники."
        elif len(followups) == 1:
            text = followups[0]["message"]
        else:
            text = "Выберите план для разговора с куратором."
            if more_in_cabinet:
                text += " Остальные планы доступны в личном кабинете."
        return {
            "chat_id": telegram_id,
            "text": text,
            "reply_markup": {"inline_keyboard": buttons},
        }

    def _followup_turn(self, patient: str, request: dict) -> tuple[list[dict], str | None]:
        from after_visit import AfterVisitError

        telegram_id, ref, turn = request["chat_id"], request["ref"], request["turn"]
        if self.identities.lookup_telegram(self.clinic, telegram_id) != patient:
            return [], None
        current = self._followups(patient, ref)
        if not current or current[0].get("native_telegram") is not True:
            self.store.set_followup(telegram_id, patient, None)
            return [{
                "chat_id": telegram_id,
                "text": "Этот план сейчас недоступен в Telegram. Откройте актуальный план в своём личном кабинете.",
                "reply_markup": {"inline_keyboard": [[self._cabinet_button()]]},
            }], None
        if turn and self.store.active_followup(telegram_id, patient) != ref:
            return [{"chat_id": telegram_id, "text": "Откройте актуальный план через меню куратора."}], None
        plan = current[0]
        if not turn:
            self.store.set_followup(telegram_id, patient, ref)
        try:
            messages = self.after_visit.telegram_turn(
                self.clinic, patient, plan["visit_id"], plan["version"], telegram_id, request["update_id"], **turn,
            )
        except AfterVisitError as error:
            text = error.detail
            if error.status_code >= 500:
                # The request may already have completed. Ask to inspect the plan before any retry.
                text = (
                    "Куратор пока не подтвердил результат. Чтобы проверить платёж, напишите «Проверьте оплату» "
                    "или откройте свой кабинет. Дождитесь статуса перед повторной оплатой."
                )
            elif error.status_code in {404, 409}:
                self.store.set_followup(telegram_id, patient, None)
            return [{
                "chat_id": telegram_id, "text": text,
                "reply_markup": {"inline_keyboard": [[self._cabinet_button()]]},
            }], None
        return [self._followup_reply(telegram_id, message) for message in messages], ref

    @staticmethod
    def _allowed_followup_link(value: Any) -> bool:
        if not isinstance(value, str) or any(character in value for character in "\r\n\t\\"):
            return False
        try:
            target = urlsplit(value)
            host = (target.hostname or "").rstrip(".")
        except ValueError:
            return False
        return (
            (target.scheme == "https" or (target.scheme == "http" and host in {"127.0.0.1", "localhost"}))
            and bool(host) and target.username is None and target.password is None
            and not any(host == name or host.endswith("." + name)
                        for name in ("t.me", "telegram.me", "telegram.dog"))
            and "start" not in parse_qs(target.query, keep_blank_values=True)
        )

    def _followup_reply(self, telegram_id: str, message: dict) -> dict:
        text = message["text"]
        payload = {"chat_id": telegram_id, "text": text[:2000] or "Откройте свой план, чтобы продолжить."}
        buttons = []
        rows = message.get("buttons")
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, list):
                continue
            converted = []
            for button in row:
                if not isinstance(button, dict) or not isinstance(button.get("text"), str) or not button["text"]:
                    continue
                url, callback = button.get("url"), button.get("callback")
                if self._allowed_followup_link(url):
                    converted.append({"text": button["text"], "url": url})
                elif isinstance(callback, str) and re.fullmatch(r"[a-f0-9]{32}", callback):
                    converted.append({"text": button["text"], "callback_data": callback})
            if converted:
                buttons.append(converted)
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        elif isinstance(message.get("contact_button"), str) and message["contact_button"]:
            payload["reply_markup"] = {
                "keyboard": [
                    [{"text": message["contact_button"], "request_contact": True}],
                    [{"text": button_label("Назад", "")}, {"text": button_label("В начало", "start")}],
                ],
                "resize_keyboard": True, "one_time_keyboard": True,
            }
        elif message.get("remove_keyboard"):
            payload["reply_markup"] = keyboard_reply(
                authenticated=True, after_visit_enabled=True,
            )["reply_keyboard"]
        if "reply_markup" not in payload or "inline_keyboard" in payload["reply_markup"]:
            payload["reply_markup"] = {"inline_keyboard": [
                *buttons, [{"text": button_label("Назад", ""), "callback_data": "av:menu"}],
            ]}
        raw_entities = message.get("entities")
        if len(text) <= 2000 and isinstance(raw_entities, list):
            entities = [item for item in raw_entities if isinstance(item, dict)
                        and item.get("type") == "text_link" and self._allowed_followup_link(item.get("url"))]
            if entities:
                payload["entities"] = entities
        return payload

    def flush(self) -> None:
        from after_visit import AfterVisitError

        notifications = {}
        for delivery in self.store.pending():
            event_id = delivery["event_id"]
            if self.clock() < self._notification_retry_at.get(event_id, 0):
                continue
            if delivery["reminder_id"]:
                current = self.assistant.due_reminders(self.clinic, delivery["patient"])
                if all(str(reminder["id"]) != delivery["reminder_id"] for reminder in current):
                    self.store.progress(event_id, delivery["position"], "superseded")
                    continue
            requests = json.loads(delivery["requests"])
            position = delivery["position"]
            while position < len(requests):
                method, payload = requests[position]
                if method == LOGIN_DELIVERY:
                    method = "sendMessage"
                    payload = self._login_message(payload["chat_id"], delivery["patient"])
                elif method == AFTER_VISIT_DELIVERY:
                    method = "sendMessage"
                    payload = self._after_visit_message(
                        payload["chat_id"], delivery["patient"], payload["ref"],
                    )
                    if payload is None:
                        self.store.progress(event_id, position, "superseded")
                        break
                elif method == AFTER_VISIT_TURN:
                    replies, ref = self._followup_turn(delivery["patient"], payload)
                    self.store.resolve_followup(
                        event_id, requests, position, payload["chat_id"], delivery["patient"], ref, replies,
                    )
                    continue
                elif method == AFTER_VISIT_REPLY:
                    patient, ref = delivery["patient"], payload["ref"]
                    current = self._followups(patient, ref) if ref is not None else []
                    if (self.identities.lookup_telegram(self.clinic, payload["chat_id"]) != patient
                            or (ref is not None and not any(item.get("native_telegram") is True for item in current))):
                        self.store.progress(event_id, position, "superseded")
                        break
                    method, payload = "sendMessage", payload["body"]
                elif method == AFTER_VISIT_NOTIFICATION:
                    try:
                        payload = self._native_notification_message(delivery["patient"], payload, notifications)
                    except AfterVisitError as error:
                        if error.status_code not in {404, 409}:
                            self._notification_retry_at[event_id] = self.clock() + NOTIFICATION_POLL_INTERVAL
                            break
                        payload = None
                    self._notification_retry_at.pop(event_id, None)
                    if payload is None:
                        self.store.progress(event_id, position, "superseded")
                        break
                    method = "sendMessage"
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
                position += 1
                status = "sent" if position == len(requests) else "pending"
                self.store.progress(event_id, position, status)

    def _login_message(self, telegram_id: str, patient: str) -> dict[str, Any]:
        # Generate the code at delivery time so the outbox never holds a credential.
        text = LOGIN_UNAVAILABLE
        if self.identities.lookup_telegram(self.clinic, telegram_id) == patient:
            try:
                code = self.identities.telegram_login_code(self.clinic, telegram_id)
            except ValueError:
                pass
            else:
                text = (
                    "Откройте личный кабинет на сайте клиники и выберите вкладку «Telegram». "
                    "Вставьте одноразовый код и нажмите «Войти через Telegram». "
                    "Никому не сообщайте код.\n\n"
                    f"{code}"
                )
        payload = {"chat_id": telegram_id, "text": text}
        if self._cabinet_url_button:
            payload["reply_markup"] = {"inline_keyboard": [[self._cabinet_url_button]]}
        return payload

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
            command = TEXT_NAVIGATION.get(normalize_button_text(command), CHAT_COMMANDS.get(command, command))
            reply = navigation_reply(assistant.reply(clinic, patient, command), command)
            print(reply["text"])
            actions = reply.get("actions", [])
            for number, action in enumerate(actions, 1):
                print(f"{number}. {button_label(action['label'], action['value'])}")
            try:
                command = input("> ").strip()
            except EOFError:
                break
            if command == "/exit":
                break
            if normalize_button_text(command) == "назад":
                command = next((action["value"] for action in actions if action["label"] == "Назад"), "start")
            if re.fullmatch(r"[0-9]{1,3}", command) and 1 <= int(command) <= len(actions):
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
    from after_visit import AfterVisit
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
        adapter = TelegramAdapter(
            clinic, assistant, identities, store, api, after_visit=AfterVisit(path),
            cabinet_origin=os.environ.get("CLINIC_PUBLIC_ORIGIN", ""),
        )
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
